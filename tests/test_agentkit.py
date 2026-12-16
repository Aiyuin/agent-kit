from datetime import datetime
import io
import json
import os
from pathlib import Path
import signal
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, call, patch

from agentkit import (
    AgentKit, Conflict, DEFAULT_SETTINGS, KitError, APPLIED, CHANGES, FAILED, PASSED, REVIEW, RUNNING, UNSENT,
    codex_rate_limits, format_inbox, init_project, parse_agy_usage, read_json, write_json,
    Notifier, _step_followup_prefix, clean_text, mac_notify,
)
from agentkit_ui import Handler, LocalServer


FAKE_EXECUTOR = """
from pathlib import Path
import json
import os
import sys
import time

args = sys.argv[1:]
if args == ['usage']:
    custom = os.environ.get('FAKE_AGY_USAGE')
    if custom is not None:
        print(custom)
    else:
        print('offline fake usage')
    raise SystemExit(int(os.environ.get('FAKE_AGY_USAGE_RC', '0')))

instruction = Path('task.md').read_text(encoding='utf-8')
Path('log/fake-argv.json').write_text(json.dumps(args), encoding='utf-8')
Path('log/fake-env.txt').write_text(os.environ.get('AGENTKIT_FAKE_PROXY', ''), encoding='utf-8')
is_review = '审查 ' in instruction
worker_bin = Path(sys.argv[0]).name
if 'FAKE SLOW' in instruction:
    print('fake process started', flush=True)
    time.sleep(30)
if 'FAKE SILENT' in instruction:
    raise SystemExit(0)
if 'FAKE ERROR' in instruction:
    raise SystemExit(7)
if 'FAKE QUOTA' in instruction and 'FAKE QUOTA ONCE' not in instruction:
    print('ERROR: You hit your usage limit.', flush=True)
    raise SystemExit(1)
if 'FAKE CODEX QUOTA' in instruction and worker_bin == 'fake-codex' and not is_review:
    print('ERROR: You hit your usage limit.', flush=True)
    raise SystemExit(1)
if 'FAKE QUOTA ONCE' in instruction or ('FAKE REVIEW QUOTA ONCE' in instruction and is_review):
    marker = Path('log/quota-once.flag')
    if not marker.exists():
        marker.write_text('1', encoding='utf-8')
        print('ERROR: You hit your usage limit.', flush=True)
        raise SystemExit(1)
if 'FAKE REVIEW QUOTA ALWAYS' in instruction and is_review:
    print('ERROR: You hit your usage limit.', flush=True)
    raise SystemExit(1)
if 'FAKE PATCH' in instruction and not is_review:
    Path('out/资料/初稿.md').write_text('新版\\n', encoding='utf-8')
    Path('out/新稿.md').write_text('新稿\\n', encoding='utf-8')
if 'FAKE READONLY STATUS' in instruction:
    Path('STATUS').chmod(0o444)
if 'FAKE INVALID OUTPUT' in instruction:
    Path('summary.md').symlink_to('task.md')
    log = next(Path('log').glob('*.log'))
    log.rename(log.with_suffix('.retained'))
    log.symlink_to('fake-argv.json')
    raise SystemExit(0)
if 'FAKE LATE LIMIT' in instruction:
    Path('summary.md').write_text('完成\\n已交付\\n', encoding='utf-8')
    print('ERROR: You hit your usage limit.', flush=True)
    raise SystemExit(1)
if is_review and 'FAKE REVIEW MINOR' in instruction:
    verdict = '小修后通过\\n- 补边界检查\\n'
elif is_review:
    verdict = '通过\\n'
else:
    verdict = '已交付\\n'
Path('summary.md').write_text('完成\\n' + verdict, encoding='utf-8')
Path('report.md').write_text('测试报告\\n', encoding='utf-8')
print('fake worker finished', flush=True)
"""


class MemoryHandler(Handler):
    """Exercise HTTP parsing and routing without a listening socket."""
    def setup(self):
        self.rfile = io.BytesIO(self.request)
        self.wfile = io.BytesIO()

    def finish(self):
        self.raw = self.wfile.getvalue()


class KitTest(unittest.TestCase):
    def setUp(self):
        # Retain fixtures when a parent is supplied, for an inspectable offline run.
        parent = os.environ.get("AGENTKIT_TEST_TMP")
        if parent:
            directory = Path(tempfile.mkdtemp(dir=parent, prefix="agent-kit-"))
        else:
            temporary = tempfile.TemporaryDirectory(prefix="agent-kit-")
            self.addCleanup(temporary.cleanup)
            directory = Path(temporary.name)
        self.root = directory.resolve() / "示例 项目"
        self.kit = init_project(self.root)
        cfg = read_json(self.kit.config_path)
        for worker in ("codex", "agy", "claude"):
            fake = directory / f"fake-{worker}"
            fake.write_text("#!" + sys.executable + "\n" + FAKE_EXECUTOR, encoding="utf-8")
            fake.chmod(0o700)
            cfg["executables"][worker] = str(fake)
        cfg["protected_dirs"] = ["冻结", "archive"]
        self.codex_home = directory / "codex-home"
        cfg["codex_home"] = str(self.codex_home)
        cfg["agy_permissions"] = {"allow": ["mcp(zotero/zotero_search_items)"],
                                  "deny": ["mcp(zotero/zotero_manage_note)"]}
        write_json(self.kit.config_path, cfg)
        self.kit = AgentKit.discover(self.root)

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def wait(self, name):
        deadline = time.monotonic() + 8
        folder = self.kit.tasks / name
        while time.monotonic() < deadline:
            with self.kit.locked():
                record = self.kit._record(folder)
            if record.get("state") in ("finished", "failed") and not self.kit._busy(folder):
                return record
            time.sleep(0.035)
        self.fail("派发超时：" + str(folder))

    def row(self, name):
        return next(row for row in self.kit.status() if row["name"] == name)

    def test_init_preserves_existing_files(self):
        guide = self.write("agents/README.md", "原协作说明")
        instructions = self.write("AGENTS.md", "原项目说明")
        config = self.kit.config_path.read_bytes()
        init_project(self.root)
        self.assertEqual(guide.read_text(encoding="utf-8"), "原协作说明")
        self.assertEqual(instructions.read_text(encoding="utf-8"), "原项目说明")
        self.assertEqual(self.kit.config_path.read_bytes(), config)

    def test_dispatch_codex_finish_snapshot_diff_and_audit(self):
        formal = self.write("资料/初稿.md", "派发前\n")
        task = self.kit.new("T001_协作", "codex", ["资料/初稿.md", "新稿.md"], body="FAKE PATCH")
        dispatched = self.kit.run(task.name)
        self.assertGreater(dispatched["pid"], 0)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        self.assertEqual(self.row(task.name)["status"], REVIEW)
        self.assertEqual((task / "base/资料/初稿.md").read_bytes(), formal.read_bytes())
        self.assertEqual((task / "out/资料/初稿.md").read_text(), "新版\n")
        changes = (task / "changes.diff").read_text()
        self.assertIn("-派发前\n+新版\n", changes)
        self.assertIn("--- /dev/null\n+++ out/新稿.md\n", changes)
        args = json.loads((task / "log/fake-argv.json").read_text())
        self.assertEqual(args[:3], ["exec", "--skip-git-repo-check", "-m"])
        self.assertEqual(args[3], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="xhigh"', args)
        self.assertEqual(args[args.index("-s") + 1], "workspace-write")
        self.assertEqual(args[args.index("-C") + 1], str(task))
        self.assertIn("fake worker finished", self.kit.detail(task.name)["log"])
        log = (self.kit.agents / "log.tsv").read_text(encoding="utf-8")
        self.assertIn("\tT001_协作\trun\t", log)
        self.assertIn("\tT001_协作\tcodex\trc=0\t完成\t", log)

    def test_agy_settings_and_dispatch(self):
        task = self.kit.new("任务甲", "agy")
        other = self.kit.new("任务乙", "codex")
        self.kit.run(task.name, model="gemini-4-neon-medium")
        self.assertEqual(self.wait(task.name)["state"], "finished")
        control = self.kit.state / task.name
        settings = read_json(control / "agy_settings.json")
        self.assertTrue((control / ".run.lock").is_file())
        self.assertFalse((task / "log/.run.lock").exists())
        self.assertFalse((task / "log/agy_settings.json").exists())
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertEqual(settings["toolPermission"], "request-review")
        rules = settings["permissions"]
        self.assertIn(f"write_file({task})", rules["allow"])
        self.assertIn(f"read_file({self.root})", rules["allow"])
        self.assertIn("mcp(zotero/zotero_search_items)", rules["allow"])
        for entry in ("command(*)", "execute_url(*)", "mcp(zotero/zotero_manage_note)",
                      f"write_file({other})", f"write_file({self.kit.root / '冻结'})",
                      f"write_file({Path(__file__).resolve().parents[1]})"):
            self.assertIn(entry, rules["deny"])
        args = json.loads((task / "log/fake-argv.json").read_text())
        self.assertEqual(args[0], "-p")
        self.assertEqual(args[args.index("--settings") + 1], str(control / "agy_settings.json"))
        self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-medium")
        self.assertEqual(self.kit.usage()["output"].strip(), "offline fake usage")
        audit = (self.kit.agents / "log.tsv").read_text()
        self.assertRegex(audit, rf"(?m)\t{task.name}\trun\tagy\t[^\n]+\tallow_commands=false$")

    def test_agy_fixed_denials_before_state_and_locks_exist(self):
        self.kit.state.rename(self.kit.agents / "retained-state")
        (self.kit.agents / "log.tsv").rename(self.kit.agents / "retained-audit.tsv")
        task = self.write("agents/tasks/T013/task.md", "# 迁移任务\n").parent
        protected = (self.kit.state, self.kit.agents / ".agentkit.lock", self.kit.agents / "log.tsv",
                     self.kit.state / task.name / ".run.lock", task / "log/.run.lock")
        for path in protected:
            self.assertFalse(path.exists())
        for allow_commands in (False, True):
            settings = self.kit.agy_settings(task.name, allow_commands)
            for path in protected:
                self.assertIn(f"write_file({path})", settings["permissions"]["deny"])

    def test_cli_agy_command_option_preserves_other_rules(self):
        cfg = read_json(self.kit.config_path)
        cfg["agy_permissions"]["deny"].append("command(*)")
        cfg["agy_permissions"]["deny"].append("command(blocked-example)")
        write_json(self.kit.config_path, cfg)
        self.kit = AgentKit.discover(self.root)
        task = self.kit.new("T014", "agy")
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        subprocess.run([str(entry), "--project", str(self.root), "run", task.name, "--allow-commands"],
                       check=True, capture_output=True)
        self.assertTrue(self.wait(task.name)["allow_commands"])
        settings = read_json(self.kit.state / task.name / "agy_settings.json")
        default = self.kit.agy_settings(task.name)
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        self.assertEqual(settings["permissions"]["allow"], default["permissions"]["allow"])
        self.assertEqual(settings["permissions"]["deny"], [entry for entry in default["permissions"]["deny"]
                                                          if entry != "command(*)"])
        audit = (self.kit.agents / "log.tsv").read_text()
        self.assertRegex(audit, rf"(?m)\t{task.name}\trun\tagy\t[^\n]+\tallow_commands=true$")

    def test_readonly_status_keeps_run_review_apply_and_audit_consistent(self):
        task = self.kit.new("T_readonly", "codex", ["doc.md"], body="FAKE READONLY STATUS")
        status = task / "STATUS"
        status.write_text("待派发\n")
        status.chmod(0o444)
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        self.assertEqual(status.read_text(), "完成（codex）\n")
        self.write(f"agents/tasks/{task.name}/out/doc.md", "新稿\n")

        reviewer = self.kit.new(task.name + "R", "agy", body="审查 FAKE READONLY STATUS")
        review_status = reviewer / "STATUS"
        review_status.write_text("待派发\n")
        review_status.chmod(0o444)
        self.assertEqual(self.kit.review(task.name)["name"], reviewer.name)
        self.assertEqual(self.wait(reviewer.name)["state"], "finished")
        self.assertEqual(review_status.read_text(), "完成（agy）\n")
        self.assertEqual(self.row(task.name)["status"], PASSED)

        status.chmod(0o444)
        self.assertEqual(self.kit.apply(task.name, require_review=True)["written"], ["doc.md"])
        self.assertEqual(status.read_text(), "已应用（写回 1 个文件）\n")
        self.assertEqual(self.row(task.name)["status"], APPLIED)
        audit = (self.kit.agents / "log.tsv").read_text()
        for fields in ((task.name, "run", "codex"), (task.name, "codex", "rc=0", "完成", "完成"),
                       (reviewer.name, "run", "agy"), (reviewer.name, "agy", "rc=0", "完成", "完成"),
                       (task.name, "review", reviewer.name), (task.name, "apply", "1 files")):
            self.assertIn("\t" + "\t".join(fields), audit)

    def test_status_and_diff_replace_hardlinks_without_overwriting_targets(self):
        formal = self.write("doc.md", "原稿\n")
        task = self.kit.new("T_hardlinks", "codex", ["doc.md"])
        status = task / "STATUS"
        diff = task / "changes.diff"
        os.link(formal, status)
        os.link(formal, diff)
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        self.assertEqual(formal.read_text(), "原稿\n")
        self.assertFalse(status.samefile(formal))
        self.assertFalse(diff.samefile(formal))
        self.assertEqual(status.read_text(), "完成（codex）\n")
        self.assertEqual(diff.read_text(), "")

    def test_invalid_summary_and_log_still_finish_with_failure_and_audit(self):
        for before_run in (True, False):
            with self.subTest(before_run=before_run):
                body = "" if before_run else "FAKE INVALID OUTPUT"
                task = self.kit.new(f"T_invalid_output_{before_run}", "codex", body=body)
                if before_run:
                    (task / "summary.md").symlink_to("task.md")
                self.kit.run(task.name)
                record = self.wait(task.name)
                self.assertEqual(record["state"], "failed")
                self.assertEqual(record["returncode"], 1 if before_run else 0)
                self.assertTrue((task / "STATUS").read_text().startswith(FAILED))
                self.assertEqual(self.row(task.name)["status"], FAILED)
                audit = (self.kit.agents / "log.tsv").read_text()
                self.assertIn(f"\t{task.name}\tcodex\trc={record['returncode']}\t\t失败\n", audit)

    def test_conflict_refuses_all_changes(self):
        unchanged = self.write("a.md", "基线甲\n")
        changed = self.write("b.md", "基线乙\n")
        task = self.kit.new("T002", "codex", ["a.md", "b.md"])
        (task / "remove.txt").write_text("old.md\n")
        old = self.write("old.md", "旧稿\n")
        self.kit.run(task.name)
        self.wait(task.name)
        (task / "out/a.md").write_text("新稿甲\n")
        (task / "out/b.md").write_text("新稿乙\n")
        changed.write_text("他人改动\n")
        with self.assertRaisesRegex(Conflict, "b.md"):
            self.kit.apply(task.name)
        self.assertEqual(unchanged.read_text(), "基线甲\n")
        self.assertEqual(changed.read_text(), "他人改动\n")
        self.assertEqual(old.read_text(), "旧稿\n")

    def test_missing_baseline_stays_missing_on_rerun(self):
        task = self.kit.new("T003", "codex", ["new.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        formal = self.write("new.md", "项目后来创建的文件")
        self.kit.run(task.name)
        self.wait(task.name)
        self.assertFalse((task / "base/new.md").exists())
        with self.assertRaisesRegex(Conflict, "已有新文件"):
            self.kit.apply(task.name)
        self.assertEqual(formal.read_text(), "项目后来创建的文件")

    def test_managed_apply_uses_run_result_and_trusted_applied_marker(self):
        formal = self.write("doc.md", "原文")
        task = self.kit.new("T015", "codex", ["doc.md"], body="FAKE ERROR")
        status = task / "STATUS"
        status.write_text("完成（codex）\n")
        with self.assertRaisesRegex(Conflict, "只有已完成的任务"):
            self.kit.apply(task.name)
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "failed")
        (task / "out/doc.md").write_text("修订稿")
        status.write_text("完成（codex）\n")
        self.assertFalse(self.row(task.name)["appliable"])
        with self.assertRaisesRegex(Conflict, "只有已完成的任务"):
            self.kit.apply(task.name)
        self.assertEqual(self.http("/api/apply", {"name": task.name, "confirmed": True})[0], 409)
        self.assertEqual(formal.read_text(), "原文")
        (task / "task.md").write_text("# 正常任务\n")
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        status.write_text("已应用\n")
        self.assertTrue(self.row(task.name)["appliable"])
        self.assertEqual(self.kit.apply(task.name)["written"], ["doc.md"])
        self.assertEqual(formal.read_text(), "修订稿")
        status.write_text("完成（codex）\n")
        self.assertEqual(self.row(task.name)["status"], APPLIED)
        with self.assertRaisesRegex(Conflict, "已经写回"):
            self.kit.apply(task.name)
        previous = self.kit._record(task)
        with self.assertRaisesRegex(Conflict, "已经写回"):
            self.kit.run(task.name)
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        result = subprocess.run([str(entry), "--project", str(self.root), "run", task.name],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("已经写回", result.stderr)
        self.assertEqual(self.http("/api/run", {"name": task.name, "worker": "codex",
                                               "model": "gpt-6.2-sol"})[0], 409)
        self.assertEqual(self.kit._record(task), previous)
        self.assertEqual(status.read_text(), "完成（codex）\n")

    def test_apply_audits_even_if_status_publication_fails(self):
        for managed in (True, False):
            with self.subTest(managed=managed):
                name = f"T_status_unavailable_{managed}"
                value = f"new_{managed}.md"
                if managed:
                    self.kit.new(name, "codex", [value])
                    self.kit.run(name)
                    self.wait(name)
                else:
                    self.write(f"agents/tasks/{name}/task.md", "# 旧任务\n")
                    self.write(f"agents/tasks/{name}/STATUS", "完成（codex）\n")
                    self.write(f"agents/tasks/{name}/files.txt", value + "\n")
                self.write(f"agents/tasks/{name}/out/{value}", "新稿\n")
                with patch("agentkit.replace_text", side_effect=PermissionError("fake status failure")), \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(self.kit.apply(name)["written"], [value])
                self.assertIn("更新 STATUS 失败", stderr.getvalue())
                self.assertEqual(self.row(name)["status"], APPLIED)
                self.assertEqual((self.root / value).read_text(), "新稿\n")
                with self.assertRaisesRegex(Conflict, "已经写回"):
                    self.kit.run(name)
                audit = (self.kit.agents / "log.tsv").read_text()
                self.assertIn(f"\t{name}\tapply\t1 files\t0 removed\n", audit)

    def test_managed_apply_requires_complete_controlled_baseline(self):
        formal = self.write("doc.md", "原文")
        task = self.kit.new("T016", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        (task / "out/doc.md").write_text("修订稿")
        snapshot = self.kit.state / task.name / "base.json"
        original = read_json(snapshot)
        for damaged in ({}, {**original, "hashes": {}}):
            with self.subTest(snapshot=damaged):
                write_json(snapshot, damaged)
                with self.assertRaisesRegex(Conflict, "基线快照"):
                    self.kit.apply(task.name)
        snapshot.rename(snapshot.with_suffix(".retained"))
        for operation in (self.kit.apply, self.kit.run):
            with self.assertRaisesRegex(Conflict, "缺少受控基线快照"):
                operation(task.name)
        self.assertEqual(self.http("/api/apply", {"name": task.name, "confirmed": True})[0], 409)
        self.assertFalse(self.row(task.name)["appliable"])
        self.assertEqual(formal.read_text(), "原文")

    def test_missing_run_record_does_not_make_prepared_task_legacy(self):
        task = self.kit.new("T017", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        record = self.kit.state / task.name / "run.json"
        record.rename(record.with_suffix(".retained"))
        with self.assertRaisesRegex(Conflict, "只有已完成的任务"):
            self.kit.apply(task.name)


    def test_apply_writes_files_and_moves_old_file_with_legacy_layout(self):
        self.write("new-home/old.md", "旧稿\n")
        self.write("existing.md", "原文\n")
        self.write("agents/tasks/T004_旧任务/task.md", "# T004　旧任务\n执行：Codex\n")
        self.write("agents/tasks/T004_旧任务/STATUS", "完成（codex）\n")
        self.write("agents/tasks/T004_旧任务/files.txt", "existing.md\n新文件.md\n")
        self.write("agents/tasks/T004_旧任务/remove.txt", "new-home/old.md\n")
        self.write("agents/tasks/T004_旧任务/base/existing.md", "原文\n")
        self.write("agents/tasks/T004_旧任务/base/new-home/old.md", "旧稿\n")
        self.write("agents/tasks/T004_旧任务/out/existing.md", "新版\n")
        self.write("agents/tasks/T004_旧任务/out/新文件.md", "新文件\n")
        self.write("agents/tasks/T004R_审查旧任务/task.md", "# 审查旧任务\n")
        self.write("agents/tasks/T004R_审查旧任务/STATUS", "完成（agy）\n")
        self.write("agents/tasks/T004R_审查旧任务/summary.md", "完成\n通过\n")
        name = "T004_旧任务"
        self.assertEqual(self.row(name)["status"], PASSED)
        result = self.kit.apply(name, require_review=True)
        self.assertEqual(result, {"written": ["existing.md", "新文件.md"],
                                  "removed": ["new-home/old.md"]})
        self.assertEqual((self.root / "existing.md").read_text(), "新版\n")
        self.assertFalse((self.root / "new-home/old.md").exists())
        self.assertEqual((self.kit.tasks / name / "removed/new-home/old.md").read_text(), "旧稿\n")
        self.assertEqual(self.row(name)["status"], APPLIED)
        self.assertTrue(self.row(name)["review"]["passed"])
        self.assertFalse((self.kit.state / name).exists())
        staging, = self.kit.state.glob("apply_*")
        self.assertEqual((staging / "base/existing.md").read_text(), "原文\n")
        self.assertFalse(list((self.kit.tasks / name / "log").glob("apply_*")))
        with self.assertRaisesRegex(Conflict, "已经写回"):
            self.kit.run(name)

    def test_project_templates_override_builtin_ones(self):
        self.write("agents/templates/task.md", "# {name}　{title}\n写作任务：{worker}\n\n{body}\n")
        self.write("agents/templates/review.md", "# {name}　审查 {source}\n按小说审稿标准：{worker}\n")
        task = self.kit.new("T090_章节", "agy", title="第一章", body="写第一章")
        self.assertIn("写作任务：Antigravity", (task / "task.md").read_text(encoding="utf-8"))
        self.write("agents/tasks/T090_章节/summary.md", "完成\n")
        review = self.kit._new("T090R", "codex", title="第一章", review=task)
        self.assertIn("按小说审稿标准：Codex", (review / "task.md").read_text(encoding="utf-8"))
        plain = self.kit.new("T091_普通", "codex")
        self.assertNotIn("{", (plain / "task.md").read_text(encoding="utf-8"))

    def test_apply_commits_written_files_to_git_when_enabled(self):
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run([*git, "config", "user.name", "t"], check=True)
        self.write("existing.md", "原文\n")
        self.write("unrelated.md", "别动\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
        self.write("unrelated.md", "未提交的改动\n")
        cfg = read_json(self.kit.config_path)
        cfg["git_commit"] = True
        write_json(self.kit.config_path, cfg)
        self.kit = AgentKit.discover(self.root)
        self.write("agents/tasks/T092_章节/task.md", "# T092　写第一章\n执行：Codex\n")
        self.write("agents/tasks/T092_章节/STATUS", "完成（codex）\n")
        self.write("agents/tasks/T092_章节/files.txt", "existing.md\n")
        self.write("agents/tasks/T092_章节/base/existing.md", "原文\n")
        self.write("agents/tasks/T092_章节/out/existing.md", "新版\n")
        result = self.kit.apply("T092_章节")
        self.assertTrue(result["git"].startswith("已提交"), result["git"])
        log = subprocess.run([*git, "log", "-1", "--format=%s", "--name-only"], check=True,
                             capture_output=True, text=True).stdout
        self.assertIn("写回 T092_章节：写第一章", log)
        self.assertIn("existing.md", log)
        self.assertNotIn("unrelated.md", log)
        dirty = subprocess.run([*git, "status", "--porcelain", "--", "unrelated.md"], check=True,
                               capture_output=True, text=True).stdout
        self.assertIn("unrelated.md", dirty)

    def test_apply_without_git_commit_setting_returns_no_git_key(self):
        self.write("existing.md", "原文\n")
        self.write("agents/tasks/T093_x/task.md", "# T093　x\n")
        self.write("agents/tasks/T093_x/STATUS", "完成（codex）\n")
        self.write("agents/tasks/T093_x/files.txt", "existing.md\n")
        self.write("agents/tasks/T093_x/base/existing.md", "原文\n")
        self.write("agents/tasks/T093_x/out/existing.md", "新版\n")
        self.assertNotIn("git", self.kit.apply("T093_x"))

    def test_legacy_quota_status_and_folder_worker_fallback(self):
        self.write("agents/tasks/T070A_提案_Codex/task.md", "# T070A　提案\n")
        self.write("agents/tasks/T070A_提案_Codex/STATUS", "额度用完（codex），待重跑\n")
        self.write("agents/tasks/T070D_交叉评审_Antigravity评A/task.md", "# T070D　评审\n")
        self.assertEqual(self.row("T070A_提案_Codex")["status"], FAILED)
        self.assertEqual(self.row("T070A_提案_Codex")["worker"], "codex")
        self.assertEqual(self.row("T070D_交叉评审_Antigravity评A")["worker"], "agy")
        self.kit.save_settings({"fallback": False, "retry_hours": 0})
        quota_task = self.kit.new("T071_quota", "codex", body="FAKE QUOTA")
        self.kit.run(quota_task.name)
        self.assertEqual(self.wait(quota_task.name)["state"], "failed")
        row = self.row(quota_task.name)
        self.assertEqual(row["status"], FAILED)
        self.assertIn("额度用完", row["raw_status"])

    def test_apply_restores_previous_writes_after_io_error(self):
        self.write("a.md", "原文")
        self.write("old.md", "旧稿")
        task = self.kit.new("T005", "codex", ["a.md", "new.md"])
        (task / "remove.txt").write_text("old.md\n")
        self.kit.run(task.name)
        self.wait(task.name)
        (task / "out/a.md").write_text("改稿")
        (task / "out/new.md").write_text("新稿")
        with patch("agentkit.os.rename", side_effect=PermissionError("fake write failure")):
            with self.assertRaisesRegex(KitError, "已恢复"):
                self.kit.apply(task.name)
        self.assertEqual((self.root / "a.md").read_text(), "原文")
        self.assertFalse((self.root / "new.md").exists())
        self.assertEqual((self.root / "old.md").read_text(), "旧稿")
        self.assertEqual(self.row(task.name)["status"], REVIEW)

    def test_review_cross_dispatch_stale_verdict_and_confirmation(self):
        task = self.kit.new("T006_审查", "agy", ["new.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        with self.assertRaisesRegex(Conflict, "需要确认"):
            self.kit.apply(task.name, require_review=True)
        (task / "out").mkdir()
        (task / "out/new.md").write_text("初版")
        review = self.kit.review(task.name)
        self.assertEqual(review["name"], task.name + "R")
        self.assertEqual(review["worker"], "codex")
        self.wait(review["name"])
        self.assertEqual(self.row(task.name)["status"], PASSED)
        summary = self.kit.tasks / review["name"] / "summary.md"
        summary.write_text("完成\n小修后通过\n")
        self.assertEqual(self.row(task.name)["status"], CHANGES)
        summary.write_text("完成\n通过\n")
        (task / "out/new.md").write_text("修订版")
        self.assertEqual(self.row(task.name)["status"], REVIEW)
        with self.assertRaisesRegex(Conflict, "需要确认"):
            self.kit.apply(task.name, require_review=True)
        self.kit.review(task.name)
        self.wait(review["name"])
        self.kit.apply(task.name, require_review=True)
        self.assertEqual((self.root / "new.md").read_text(), "修订版")

    def test_related_task_file_errors_only_affect_the_associated_data(self):
        task = self.kit.new("T_related", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        reviewer_name = self.kit.review(task.name)["name"]
        self.wait(reviewer_name)
        reviewer = self.kit.tasks / reviewer_name
        self.assertEqual(self.row(task.name)["status"], PASSED)
        for filename in ("STATUS", "report.md", "summary.md"):
            path = reviewer / filename
            path.rename(path.with_suffix(".retained"))
            path.symlink_to("task.md")
            row = self.row(task.name)
            self.assertEqual(row["worker"], "codex")
            self.assertTrue(row["appliable"])
            self.assertEqual(row["status"], REVIEW if filename == "summary.md" else PASSED)
            code, payload = self.http(f"/api/detail?name={task.name}")
            self.assertEqual(code, 200)
            detail = json.loads(payload)
            if filename == "report.md":
                self.assertEqual(detail["review_summary"], "完成\n通过\n")
                self.assertEqual(detail["review_report"], "")
            if filename == "summary.md":
                self.assertEqual(detail["review_summary"], "")

    def test_broken_source_revision_keeps_reviewer_overview_and_detail_available(self):
        task = self.kit.new("T_broken_source", "codex")
        self.kit.run(task.name)
        self.wait(task.name)
        reviewer = self.kit.review(task.name)["name"]
        self.wait(reviewer)
        self.assertEqual(self.row(reviewer)["status"], PASSED)
        (task / "out").symlink_to("log", target_is_directory=True)
        row = self.row(reviewer)
        self.assertEqual(row["worker"], "agy")
        self.assertEqual(row["status"], REVIEW)
        self.assertEqual(row["review_of"], task.name)
        code, payload = self.http(f"/api/detail?name={reviewer}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(payload)["summary"], "完成\n通过\n")

    def test_review_revision_changes_only_after_dispatch(self):
        task = self.kit.new("T018", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        review = self.kit.review(task.name)
        previous = self.wait(review["name"])
        self.assertTrue(self.row(task.name)["review"]["passed"])
        self.write("agents/tasks/T018/out/doc.md", "修订版")
        for operation in (lambda: self.kit.run(review["name"]), lambda: self.kit.review(task.name)):
            with patch.object(self.kit, "_prepare", side_effect=OSError("fake prepare failure")):
                with self.assertRaisesRegex(OSError, "fake prepare failure"):
                    operation()
            self.assertEqual(self.kit._record(self.kit.tasks / review["name"]), previous)
            self.assertTrue(self.row(task.name)["review"]["stale"])
        with patch("agentkit.subprocess.Popen", side_effect=OSError("fake launch failure")):
            with self.assertRaisesRegex(OSError, "fake launch failure"):
                self.kit.run(review["name"])
        with self.assertRaisesRegex(Conflict, "需要确认"):
            self.kit.apply(task.name, require_review=True)
        self.kit.run(review["name"])
        current = self.wait(review["name"])
        self.assertNotEqual(previous["review_revision"], current["review_revision"])
        self.assertTrue(self.row(task.name)["review"]["passed"])

    def test_failed_reviewer_run_cannot_reuse_old_verdict(self):
        task = self.kit.new("T019", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        review = self.kit.review(task.name)
        self.wait(review["name"])
        reviewer = self.kit.tasks / review["name"]
        (reviewer / "task.md").write_text("# FAKE SILENT\n")
        self.kit.run(reviewer.name)
        self.assertEqual(self.wait(reviewer.name)["state"], "failed")
        (reviewer / "STATUS").write_text("完成（agy）\n")
        self.assertFalse(self.row(task.name)["review"]["passed"])
        with self.assertRaisesRegex(Conflict, "需要确认"):
            self.kit.apply(task.name, require_review=True)

    def test_pre_upgrade_managed_review_requires_version_saved_before_finish(self):
        task = self.kit.new("T023", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.wait(task.name)
        reviewer = self.kit.review(task.name)["name"]
        record = self.wait(reviewer)
        control = self.kit.state / reviewer
        version = record.pop("review_revision")
        record.pop("review_of")
        meta = read_json(control / "meta.json")
        meta_path, record_path = control / "meta.json", control / "run.json"
        write_json(meta_path, {**meta, "review_revision": version})
        write_json(record_path, record)
        earlier = record_path.stat().st_mtime - 10
        os.utime(meta_path, (earlier, earlier))
        self.assertTrue(self.row(task.name)["review"]["passed"])
        self.write("agents/tasks/T023/out/doc.md", "新版")
        write_json(meta_path, {**meta, "review_revision": self.kit._revision(task)})
        later = record_path.stat().st_mtime + 10
        os.utime(meta_path, (later, later))
        self.assertTrue(self.row(task.name)["review"]["stale"])
        self.assertFalse(self.row(task.name)["review"]["passed"])

    def test_invalid_names_and_outside_paths_rejected(self):
        for name in ("../坏", "/T1", "X;touch", "a/b", ".hide", "a\\\\b", ""):
            with self.subTest(name=name), self.assertRaises(KitError):
                self.kit.new(name, "codex")
        for value in ("../outside", "dir/../../outside", "/outside",
                      "C:/outside", "dir\\outside", "a//b", "./a", "AGENTS/tasks/b/task.md"):
            with self.subTest(value=value), self.assertRaises(KitError):
                self.kit.new("T007", "codex", [value])
        outside = self.root.parent / "outside.txt"
        outside.write_text("外部文件")
        (self.root / "link.txt").symlink_to(outside)
        with self.assertRaisesRegex(KitError, "符号链接"):
            self.kit.new("T007", "codex", ["link.txt"])
        task = self.kit.new("T007", "codex", ["safe.txt"])
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        (task / "out").mkdir()
        (task / "out/safe.txt").symlink_to(outside)
        with self.assertRaisesRegex(KitError, "符号链接"):
            self.kit.apply(task.name)
        self.assertEqual(outside.read_text(), "外部文件")

    def test_review_fixes_20261209(self):
        """T068R 意见 2–5：控制文件不在任务目录；篡改基线被拒；单个任务损坏不影响列表；配置类型校验。"""
        (self.root / "doc.md").write_text("原文\n")
        task = self.kit.new("T090", "codex", ["doc.md"])
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "finished")
        self.assertFalse((task / ".agentkit.json").exists())
        self.assertFalse((task / ".agentkit-base.json").exists())
        self.assertTrue((self.kit.agents / ".agentkit" / "T090" / "base.json").is_file())
        (task / "out/doc.md").write_text("新文\n")
        (task / "base/doc.md").write_text("被改的基线\n")
        with self.assertRaisesRegex(Conflict, "篡改"):
            self.kit.apply(task.name)
        bad = self.kit.new("T091", "codex")
        (self.kit.agents / ".agentkit" / "T091" / "meta.json").write_text("{坏")
        names = [row["name"] for row in self.kit.status()]
        self.assertIn("T090", names)
        self.assertIn("T091", names)
        cfg = read_json(self.kit.config_path)
        cfg["protected_dirs"] = "docs"
        write_json(self.kit.config_path, cfg)
        with self.assertRaisesRegex(KitError, "protected_dirs 须为列表"):
            AgentKit.discover(self.root).agy_settings("T090")

    def test_supervisor_signals_group_after_successful_worker_exit(self):
        task = self.kit.new("T_cleanup", "codex")
        record = {"id": "test", "state": "running", "stop_requested": False, "worker": "codex",
                  "model": "gpt-6.2-sol"}
        write_json(self.kit.state / task.name / "run.json", record)
        child = MagicMock(pid=1234, returncode=0)
        process = MagicMock()
        process.__enter__.return_value = child

        def exit_worker(timeout=None):
            if timeout == 0.25:
                (task / "summary.md").write_text("完成\n")
            return 0

        child.wait.side_effect = exit_worker
        with (self.kit.state / task.name / ".run.lock").open("a") as lease, \
                patch("agentkit.subprocess.Popen", return_value=process), \
                patch("agentkit.os.killpg") as kill_group:
            self.assertEqual(self.kit.supervise(task.name, "test", lease.fileno()), 0)
        self.assertEqual(kill_group.call_args_list,
                         [call(child.pid, signal.SIGTERM), call(child.pid, signal.SIGKILL)])
        self.assertEqual(self.kit._record(task)["state"], "finished")

    def test_stop_and_nonzero_exit(self):
        task = self.kit.new("T008", "agy", body="FAKE SLOW")
        self.kit.run(task.name)
        deadline = time.monotonic() + 5
        worker_log = task / "log/fake-argv.json"
        while not worker_log.is_file() and time.monotonic() < deadline:
            time.sleep(0.035)
        self.assertTrue(worker_log.is_file())
        (task / "STATUS").write_text("完成（agy）\n")
        self.assertEqual(self.row(task.name)["status"], RUNNING)
        with self.assertRaises(Conflict):
            self.kit.run(task.name)
        with self.assertRaises(Conflict):
            self.kit.apply(task.name)
        self.kit.stop(task.name)
        self.assertTrue(self.wait(task.name)["stop_requested"])
        self.assertEqual(self.row(task.name)["status"], FAILED)
        task = self.kit.new("T009", "codex", body="FAKE ERROR")
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["returncode"], 7)
        self.assertEqual(self.row(task.name)["status"], FAILED)

    def test_http_stop_works_with_symlinked_task_description(self):
        task = self.kit.new("T_stop_link", "agy", body="FAKE SLOW")
        self.kit.run(task.name)
        worker_log = task / "log/fake-argv.json"
        deadline = time.monotonic() + 5
        while not worker_log.is_file() and time.monotonic() < deadline:
            time.sleep(0.035)
        self.assertTrue(worker_log.is_file())
        instruction = task / "task.md"
        instruction.rename(task / "retained-task.md")
        instruction.symlink_to("retained-task.md")
        self.assertTrue(self.row(task.name)["stoppable"])
        code, payload = self.http("/api/stop", {"name": task.name})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(payload)["requested"])
        self.assertTrue(self.wait(task.name)["stop_requested"])
        audit = (self.kit.agents / "log.tsv").read_text()
        self.assertIn(f"\t{task.name}\tagy\t已停止\t\t失败\n", audit)

    def test_old_summary_does_not_mask_missing_output(self):
        task = self.kit.new("T010", "codex", body="FAKE SILENT")
        (task / "summary.md").write_text("完成\n旧摘要\n")
        self.kit.run(task.name)
        self.assertEqual(self.wait(task.name)["state"], "failed")
        self.assertEqual(self.row(task.name)["status"], FAILED)

    def test_cli_routes_through_configured_fake_executable(self):
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        base = [str(entry), "--project", str(self.root)]
        self.write("资料/初稿.md", "原版\n")
        subprocess.run(
            base + ["new", "T011", "--worker", "codex", "--title", "命令行任务",
                    "--files", "资料/初稿.md, 新稿.md", "--body", "FAKE PATCH"],
            check=True, capture_output=True,
        )
        result = subprocess.run(base + ["run", "T011"], check=True, capture_output=True, text=True)
        self.assertIn("PID", result.stdout)
        self.assertEqual(self.wait("T011")["state"], "finished")
        result = subprocess.run(base + ["status"], check=True, capture_output=True, text=True)
        self.assertIn("T011\t命令行任务\tCodex\t待审查", result.stdout)
        rev = subprocess.run(base + ["review", "T011"], check=True, capture_output=True, text=True)
        self.assertIn("T011R 已派发", rev.stdout)
        self.assertEqual(self.wait("T011R")["state"], "finished")
        applied = subprocess.run(base + ["apply", "T011"], check=True, capture_output=True, text=True)
        self.assertIn("已写回", applied.stdout)
        self.assertEqual((self.root / "资料/初稿.md").read_text(encoding="utf-8"), "新版\n")
        self.assertEqual((self.root / "新稿.md").read_text(encoding="utf-8"), "新稿\n")
        subprocess.run(
            base + ["new", "T011_slow", "--worker", "agy", "--body", "FAKE SLOW"],
            check=True, capture_output=True,
        )
        subprocess.run(base + ["run", "T011_slow"], check=True, capture_output=True, text=True)
        deadline = time.monotonic() + 5
        while not (self.kit.tasks / "T011_slow/log/fake-argv.json").is_file() and time.monotonic() < deadline:
            time.sleep(0.035)
        slow_task = self.kit.tasks / "T011_slow"
        (slow_task / "task.md").rename(slow_task / "retained-task.md")
        stopped = subprocess.run(base + ["stop", "T011_slow"], check=True, capture_output=True, text=True)
        self.assertIn("已请求停止", stopped.stdout)
        self.assertTrue(self.wait("T011_slow")["stop_requested"])

    def test_cli_status_keeps_rows_after_corrupt_metadata(self):
        good = self.kit.new("T020_good", "codex")
        bad_meta = self.kit.new("T020_bad_meta", "agy")
        bad_run = self.kit.new("T020_bad_run", "agy")
        self.write(f"agents/.agentkit/{bad_meta.name}/meta.json", "{bad")
        self.write(f"agents/.agentkit/{bad_run.name}/run.json", "[]")
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        result = subprocess.run([str(entry), "--project", str(self.root), "status"],
                                check=True, capture_output=True, text=True)
        self.assertIn(f"{good.name}\t{good.name}\tCodex\t{UNSENT}", result.stdout)
        for bad in (bad_meta, bad_run):
            self.assertIn(f"{bad.name}\t{bad.name}\t-\t失败", result.stdout)
            self.assertEqual(self.row(bad.name)["status"], FAILED)
        self.assertEqual(result.stdout.count("任务数据异常"), 2)
        code, payload = self.http("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual({row["name"]: row["status"] for row in json.loads(payload)["tasks"]},
                         {good.name: UNSENT, bad_meta.name: FAILED, bad_run.name: FAILED})

    def http(self, path, body=None, read_headers=None, **headers):
        origin = "http://127.0.0.1:8765"
        host = "127.0.0.1:8765"
        secret = "test_random_token"
        server = SimpleNamespace(kit=self.kit, token=secret, hosts={host, "localhost:8765"},
                                 page='<script nonce="{{CSP_NONCE}}"></script>')
        values = {"Host": host, "X-AgentKit-Token": secret, "Origin": origin, **headers}
        payload = b""
        method = "GET"
        if body is not None:
            method = "POST"
            payload = json.dumps(body).encode()
            values.update({"Content-Type": "application/json", "Content-Length": str(len(payload))})
        raw = f"{method} {path} HTTP/1.0\r\n"
        raw += "".join(f"{key}: {value}\r\n" for key, value in values.items() if value is not None)
        response = MemoryHandler(raw.encode() + b"\r\n" + payload, ("local", 0), server).raw
        response_head, response_body = response.split(b"\r\n\r\n", 1)
        code = int(response_head.split(b" ", 2)[1])
        if read_headers is not None:
            read_headers.append(response_head.decode())
        return code, response_body.decode()

    def test_http_authentication_and_fixed_operations(self):
        self.assertEqual(self.http("/api/status", **{"X-AgentKit-Token": "wrong"})[0], 403)
        body = {"name": "T012", "worker": "codex", "title": "界面任务", "files": ["草稿.md"]}
        for headers in ({"Host": "evil.local:8765"}, {"Origin": "http://evil.local"},
                        {"Origin": None}, {"X-AgentKit-Token": None}, {"X-AgentKit-Token": "wrong"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.http("/api/new", body, **headers)[0], 403)
                self.assertFalse((self.kit.tasks / "T012").exists())
        self.assertEqual(self.http("/api/command", {"argv": ["arbitrary"]})[0], 404)
        self.assertEqual(self.http("/api/run", {"name": "T012", "command": "arbitrary"})[0], 400)
        self.assertEqual(self.http("/api/new", body)[0], 200)
        self.assertEqual(self.http("/api/run", {"name": "T012", "worker": "codex", "model": "-x"})[0], 400)
        self.assertEqual(self.http("/api/run", {"name": "T012", "worker": "codex",
                                              "model": "gpt-6.2-sol"})[0], 200)
        self.wait("T012")
        self.assertEqual(self.http("/api/apply", {"name": "T012"})[0], 409)
        self.assertEqual(self.http("/api/review", {"name": "T012"})[0], 200)
        self.wait("T012R")
        self.assertEqual(self.http("/api/apply", {"name": "T012"})[0], 200)
        self.assertEqual(self.http("/api/new", {"name": "T012_confirm", "worker": "codex",
                                                "title": "二次确认", "files": ["草稿2.md"]})[0], 200)
        self.assertEqual(self.http("/api/run", {"name": "T012_confirm", "worker": "codex",
                                                "model": "gpt-6.2-sol"})[0], 200)
        self.wait("T012_confirm")
        self.assertEqual(self.http("/api/apply", {"name": "T012_confirm"})[0], 409)
        self.assertEqual(self.http("/api/apply", {"name": "T012_confirm", "confirmed": True})[0], 200)
        code, details = self.http("/api/detail?name=T012")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(details)["status"], APPLIED)
        self.assertEqual(self.http("/api/new", {"name": "T012_slow", "worker": "agy",
                                                "title": "停止测试", "body": "FAKE SLOW"})[0], 200)
        self.assertEqual(self.http("/api/run", {"name": "T012_slow", "worker": "agy",
                                                "model": "gemini-4-neon-xhigh"})[0], 200)
        deadline = time.monotonic() + 5
        while not (self.kit.tasks / "T012_slow/log/fake-argv.json").is_file() and time.monotonic() < deadline:
            time.sleep(0.035)
        self.assertEqual(self.http("/api/stop", {"name": "T012_slow"})[0], 200)
        self.assertTrue(self.wait("T012_slow")["stop_requested"])
        self.assertIn("offline fake usage", self.http("/api/usage", {})[1])
        before_poll_lines = len((self.kit.agents / "log.tsv").read_text(encoding="utf-8").splitlines())
        self.assertEqual(self.http("/api/status")[0], 200)
        self.assertEqual(self.http("/api/detail?name=T012")[0], 200)
        after_poll_lines = len((self.kit.agents / "log.tsv").read_text(encoding="utf-8").splitlines())
        self.assertEqual(before_poll_lines, after_poll_lines)
        log = (self.kit.agents / "log.tsv").read_text(encoding="utf-8")
        actions = [line.split("\t")[2] for line in log.splitlines()]
        for action in ("new", "run", "review", "apply", "stop", "usage"):
            self.assertIn(action, actions)
        self.assertNotIn("status", actions)
        self.assertNotIn("detail", actions)

    def test_http_localhost_requires_same_host_origin_and_token(self):
        alias = {"Host": "localhost:8765", "Origin": "http://localhost:8765"}
        self.assertEqual(self.http("/", **{**alias, "X-AgentKit-Token": None})[0], 200)
        self.assertEqual(self.http("/api/status", **alias)[0], 200)
        body = {"name": "T021", "worker": "codex"}
        for headers in ({"Origin": "http://127.0.0.1:8765"}, {"Origin": "http://localhost:8766"},
                        {"X-AgentKit-Token": None}, {"Host": "localhost:8766"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.http("/api/new", body, **{**alias, **headers})[0], 403)
                self.assertFalse((self.kit.tasks / body["name"]).exists())
        self.assertEqual(self.http("/api/new", body, **alias)[0], 200)

    def test_http_status_includes_project_directory_name(self):
        code, body = self.http("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["project"], "示例 项目")

    def test_parse_agy_usage_groups_windows_and_ignores_invalid_rows(self):
        usage = "\n".join([
            "Group\tWindow\tRemaining\tResets",
            " Gemini \t Five Hour \t 82.5% \t 2026-12-09T10:00:00+00:00 ",
            "Claude and GPT\t5 hours\t0%",
            "Gemini\tWeekly\t51%\t2026-12-14T10:00:00+00:00",
            "Claude and GPT\tweek\t20%\t2026-12-15T10:00:00+00:00",
            "Gemini\tWeekly\tunavailable",
            "Other\tDaily\t100%",
            "unstructured output",
        ])
        self.assertEqual(parse_agy_usage(usage), [
            {"name": "Gemini", "five_hour": {"remaining": 82.5, "resets_at": "2026-12-09T10:00:00+00:00"},
             "weekly": {"remaining": 51.0, "resets_at": "2026-12-14T10:00:00+00:00"}},
            {"name": "Claude and GPT", "five_hour": {"remaining": 0.0, "resets_at": ""},
             "weekly": {"remaining": 20.0, "resets_at": "2026-12-15T10:00:00+00:00"}},
        ])
        self.assertEqual(parse_agy_usage("unstructured output"), [])

    def test_codex_rate_limits_reads_latest_valid_session_event(self):
        self.assertIsNone(codex_rate_limits(self.codex_home))
        folder = self.codex_home / "sessions/2026/12/09"
        folder.mkdir(parents=True)
        oldest = folder / "rollout-old.jsonl"
        latest = folder / "rollout-latest.jsonl"
        reset = datetime(2026, 12, 9, 13, 45)
        timestamp = "2026-12-09T11:40:00Z"
        old_event = {"rate_limits": {"primary": {"used_percent": 10, "window_minutes": 300}}}
        oldest.write_text(json.dumps(old_event), encoding="utf-8")
        limits = {
            "primary": {"used_percent": 100.5, "window_minutes": 10080},
            "secondary": {"used_percent": 37.25, "window_minutes": 300, "resets_at": reset.timestamp()},
        }
        event = {"timestamp": timestamp, "payload": {"entries": [{"rate_limits": limits}]}}
        latest.write_text("\n".join([json.dumps(old_event), json.dumps(event),
                                     '{"rate_limits":', '{"rate_limits": null}', '{"type": "message"}']),
                          encoding="utf-8")
        os.utime(oldest, (10, 10))
        os.utime(latest, (20, 20))
        self.assertEqual(codex_rate_limits(self.codex_home), {
            "five_hour": {"remaining": 62.8, "resets_at": reset.isoformat(timespec="minutes")},
            "weekly": {"remaining": 0.0, "resets_at": ""},
            "as_of": timestamp,
        })

    def test_http_agy_command_option_is_boolean_and_scoped_to_agy(self):
        task = self.kit.new("T022", "agy")
        body = {"name": task.name, "worker": "agy", "model": "gemini-4-neon-xhigh"}
        self.assertEqual(self.http("/api/run", {**body, "allow_commands": "true"})[0], 400)
        self.assertEqual(self.http("/api/run", {**body, "allow_commands": True,
                                              "worker": "codex", "model": "gpt-6.2-sol"})[0], 400)
        self.assertEqual(self.http("/api/run", {**body, "allow_commands": True})[0], 200)
        self.assertTrue(self.wait(task.name)["allow_commands"])
        settings = read_json(self.kit.state / task.name / "agy_settings.json")
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        self.assertNotIn("command(*)", settings["permissions"]["deny"])

    def test_ui_html_static_invariants(self):
        import re
        html = (Path(__file__).resolve().parents[1] / "ui.html").read_text(encoding="utf-8")
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("innerHTML", html)
        self.assertIn("hashchange", html)
        self.assertIn("#run-commands input[type=checkbox] { width: auto; }", html)
        markup = html.split("<script", 1)[0]
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", markup, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", markup, re.IGNORECASE))
        for label in ("任务说明", "摘要", "报告", "改动", "审查结果", "日志尾部", "agy usage",
                      "在沙箱内执行命令", "待处理", "已归档", "按审查意见修复", "换人规则",
                      "自动（按额度）", "审查者始终与执行者不同家族"):
            self.assertIn(label, html)

    def test_http_page_does_not_expose_token_and_defines_csp(self):
        headers = []
        code, page = self.http("/", read_headers=headers, **{"X-AgentKit-Token": None, "Origin": None})
        self.assertEqual(code, 200)
        self.assertNotIn("test_random_token", page)
        self.assertNotIn("{{CSP_NONCE}}", page)
        self.assertIn("Content-Security-Policy", headers[0])
        self.assertIn("Referrer-Policy: no-referrer", headers[0])
        self.assertEqual(self.http("/", **{"Host": "rebound.test:8765"})[0], 403)

    def test_server_binds_ipv4_loopback_and_assigns_unique_secret(self):
        with patch("agentkit_ui.ThreadingHTTPServer.server_bind", autospec=True) as bind, \
                patch("agentkit_ui.ThreadingHTTPServer.server_activate", autospec=True):
            with LocalServer(self.kit, 8765) as first, LocalServer(self.kit, 8766) as second:
                self.assertEqual(first.server_address, ("127.0.0.1", 8765))
                self.assertEqual(second.server_address, ("127.0.0.1", 8766))
                self.assertEqual(second.hosts, {"127.0.0.1:8766", "localhost:8766"})
                self.assertNotEqual(first.token, second.token)
                self.assertEqual(first.url, "http://127.0.0.1:8765/#token=" + first.token)
            self.assertEqual(bind.call_count, 2)


    # ---- 第一批（K02）：待处理、归档、接续修复、链式派发、额度感知与换人重试 ----

    def until(self, predicate, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = predicate()
            except (OSError, ValueError, KeyError):
                value = None
            if value:
                return value
            time.sleep(0.05)
        self.fail("等待条件超时")

    def audit_text(self):
        return (self.kit.agents / "log.tsv").read_text(encoding="utf-8")

    def run_record(self, name):
        return read_json(self.kit.state / name / "run.json")

    def test_archive_inbox_and_legacy_tasks_keep_status(self):
        done = self.kit.new("K10_完成", "codex", ["草稿.md"])
        self.kit.run(done.name)
        self.wait(done.name)
        failed = self.kit.new("K11_失败", "codex", body="FAKE ERROR")
        self.kit.run(failed.name)
        self.wait(failed.name)
        self.write("agents/tasks/T050_旧任务/task.md", "# T050　旧任务\n")
        self.write("agents/tasks/T050_旧任务/STATUS", "完成（codex）\n")
        rows = {row["name"]: row for row in self.kit.status()}
        self.assertEqual(rows["K10_完成"]["attention"], "review")
        self.assertEqual(rows["K10_完成"]["attention_text"], "完成，尚未交叉审查")
        self.assertEqual(rows["K11_失败"]["attention"], "failed")
        self.assertEqual(rows["T050_旧任务"]["attention"], "review")
        lines = format_inbox(self.kit.inbox()).splitlines()
        self.assertEqual(lines[0], "进行中 0")
        actions = [line.split("\t")[0] for line in lines[1:]]
        self.assertLess(actions.index("审查"), actions.index("失败"))
        self.assertIn("失败\tK11_失败\t失败（codex，rc=7）", lines)
        self.assertTrue(all(len(line) <= 120 for line in lines))
        review = self.kit.review(done.name)
        self.wait(review["name"])
        self.assertEqual(self.row(done.name)["attention"], "apply")
        self.assertEqual(self.row(done.name)["attention_text"], f"审查通过（{review['name']}）")
        self.assertEqual(self.row(review["name"])["attention"], "")
        before = self.row("T050_旧任务")["status"]
        self.kit.archive("T050_旧任务")
        self.assertFalse((self.kit.state / "T050_旧任务").exists())
        self.assertEqual(self.row("T050_旧任务")["status"], before)
        result = self.kit.archive(done.name, reason="已处理")
        self.assertEqual(sorted(result["tasks"]), sorted([done.name, review["name"]]))
        archive = read_json(self.kit.state / "archive.json")
        self.assertEqual(archive[done.name]["reason"], "已处理")
        self.assertIn(review["name"], archive)
        row = self.row(done.name)
        self.assertTrue(row["archived"])
        self.assertEqual((row["attention"], row["archive_reason"]), ("", "已处理"))
        names = [item["name"] for item in self.kit.inbox()["items"]]
        self.assertNotIn(done.name, names)
        self.assertIn(failed.name, names)
        self.kit.archive(done.name, archived=False)
        self.assertFalse(self.row(done.name)["archived"])
        self.assertFalse(self.row(review["name"])["archived"])
        slow = self.kit.new("K12_运行中", "agy", body="FAKE SLOW")
        self.kit.run(slow.name)
        with self.assertRaisesRegex(Conflict, "运行中"):
            self.kit.archive(slow.name)
        self.assertEqual(format_inbox(self.kit.inbox()).splitlines()[0], "进行中 1：K12_运行中（Antigravity）")
        self.kit.stop(slow.name)
        self.wait(slow.name)
        log = self.audit_text()
        self.assertTrue(any(f"\t{done.name}\tarchive\t已处理\t{review['name']}" in line for line in log.splitlines()))
        self.assertIn(f"\t{done.name}\tunarchive\t{review['name']}", log)
        self.assertEqual(format_inbox({"running": [], "items": []}), "进行中 0\n没有待处理事项")

    def test_followup_names_copies_out_and_archives_predecessors(self):
        for before, after in (("T068d", "T068e"), ("K02", "K02b"), ("T064", "T064b"), ("A1y", "A1z"),
                              ("RUN", "RUNb"), ("T1z", "T1zb")):
            self.assertEqual(_step_followup_prefix(before), after)
        self.write("资料/初稿.md", "派发前\n")
        source = self.kit.new("K20_功能", "codex", ["资料/初稿.md", "新稿.md"],
                              title="FAKE REVIEW MINOR 功能", body="FAKE PATCH")
        self.kit.run(source.name)
        self.wait(source.name)
        with self.assertRaisesRegex(Conflict, "没有待处理的审查意见"):
            self.kit.followup(source.name)
        review = self.kit.review(source.name)
        self.wait(review["name"])
        row = self.row(source.name)
        self.assertEqual((row["status"], row["attention"]), (CHANGES, "fix"))
        self.assertEqual(row["attention_text"], "结论：补边界检查")
        self.assertEqual(self.kit.detail(source.name)["next_fix_name"], "K20b_功能")
        result = self.kit.followup(source.name)
        self.assertEqual(result, {"name": "K20b_功能", "worker": "codex", "dispatched": False})
        follow = self.kit.tasks / "K20b_功能"
        instruction = (follow / "task.md").read_text(encoding="utf-8")
        self.assertIn(f"按 {review['name']} 的意见修复 {source.name}", instruction)
        self.assertIn("小修后通过", instruction)
        self.assertIn("补边界检查", instruction)
        self.assertEqual((follow / "files.txt").read_text(), (source / "files.txt").read_text())
        self.assertEqual((follow / "out/资料/初稿.md").read_text(), "新版\n")
        self.assertFalse((follow / "base").exists())
        self.assertEqual(read_json(self.kit.state / "K20b_功能/meta.json")["followup_of"], source.name)
        for name in (source.name, review["name"]):
            archived = self.row(name)
            self.assertTrue(archived["archived"])
            self.assertEqual(archived["archive_reason"], "已由 K20b_功能 接续")
        self.assertEqual(self.row("K20b_功能")["followup_of"], source.name)
        self.assertEqual(self.kit._next_followup_name(source.name), "K20c_功能")
        self.assertIn(f"\t{source.name}\tfix\tK20b_功能\tcodex", self.audit_text())
        self.kit.run("K20b_功能")
        self.wait("K20b_功能")
        self.assertEqual((follow / "out/资料/初稿.md").read_text(), "新版\n")
        self.assertEqual((follow / "base/资料/初稿.md").read_text(), "派发前\n")

    def test_followup_can_dispatch_with_auto_review(self):
        source = self.kit.new("K21_立即", "agy", ["草稿.md"], title="FAKE REVIEW MINOR 立即")
        self.kit.run(source.name)
        self.wait(source.name)
        self.wait(self.kit.review(source.name)["name"])
        result = self.kit.followup(source.name, run=True)
        self.assertEqual((result["name"], result["worker"], result["dispatched"]), ("K21b_立即", "agy", True))
        self.assertTrue(self.run_record("K21b_立即")["auto_review"])
        record = self.until(lambda: (lambda r: r if r.get("state") == "finished" else None)(
            self.run_record("K21b_立即R")))
        self.assertEqual(record["worker"], "codex")

    def test_auto_review_then_auto_apply_only_on_exact_pass(self):
        self.write("资料/初稿.md", "派发前\n")
        task = self.kit.new("K30_链", "codex", ["资料/初稿.md", "新稿.md"], body="FAKE PATCH")
        with self.assertRaisesRegex(KitError, "自动审查"):
            self.kit.run(task.name, auto_apply=True)
        bare = self.kit.new("K31_无文件", "codex")
        with self.assertRaisesRegex(KitError, "files.txt"):
            self.kit.run(bare.name, auto_review=True, auto_apply=True)
        record = self.kit.run(task.name, "codex", auto_review=True, auto_apply=True)
        self.assertTrue(record["auto_review"] and record["auto_apply"])
        self.until(lambda: self.row(task.name)["status"] == APPLIED)
        self.assertEqual((self.root / "资料/初稿.md").read_text(), "新版\n")
        reviewer = self.run_record("K30_链R")
        self.assertEqual(reviewer["worker"], "agy")
        self.assertTrue(reviewer["auto_apply"])
        self.assertEqual(self.row(task.name)["auto"], {"review": True, "apply": True})

        minor = self.kit.new("K32_小修", "codex", ["资料/次稿.md"], title="FAKE REVIEW MINOR 次稿")
        self.kit.run(minor.name, auto_review=True, auto_apply=True)
        self.until(lambda: f"\t{minor.name}\tchain\tapply\tskipped\t" in self.audit_text())
        self.assertEqual(self.row(minor.name)["status"], CHANGES)
        self.assertFalse((self.root / "资料/次稿.md").exists())

        self.write("资料/三稿.md", "原文\n")
        clash = self.kit.new("K33_冲突", "codex", ["资料/三稿.md"])
        self.kit.run(clash.name)
        self.wait(clash.name)
        (clash / "out/资料/三稿.md").write_text("改稿\n")
        self.write("资料/三稿.md", "别人改过\n")
        self.kit.review(clash.name, auto_apply=True)
        self.until(lambda: f"\t{clash.name}\tchain\tapply\tskipped\t" in self.audit_text())
        self.assertEqual((self.root / "资料/三稿.md").read_text(), "别人改过\n")
        self.assertNotEqual(self.row(clash.name)["status"], APPLIED)

    def test_quota_fallback_wait_retry_stop_and_quota_at_exit(self):
        task = self.kit.new("K40_换人", "codex", body="FAKE CODEX QUOTA")
        self.kit.run(task.name, auto_review=True)
        record = self.until(lambda: (lambda r: r if r.get("worker") == "agy" and r.get("state") == "finished"
                                     else None)(self.run_record(task.name)))
        self.assertEqual(record["fallback_of"], "codex")
        self.assertTrue(record["allow_commands"])
        self.assertTrue(record["auto_review"])
        self.assertIn(f"\t{task.name}\tfallback\tcodex→agy", self.audit_text())
        reviewer = self.until(lambda: (lambda r: r if r.get("state") == "finished" else None)(
            self.run_record(task.name + "R")))
        self.assertEqual(reviewer["worker"], "codex")

        os.environ["AGENTKIT_TEST_RETRY_SECONDS"] = "0.3"
        self.addCleanup(os.environ.pop, "AGENTKIT_TEST_RETRY_SECONDS", None)
        source = self.kit.new("K41_审查重试", "codex", title="FAKE REVIEW QUOTA ONCE 审查")
        self.kit.run(source.name)
        self.wait(source.name)
        review = self.kit.review(source.name)
        record = self.until(lambda: (lambda r: r if r.get("state") == "finished" else None)(
            self.run_record(review["name"])), timeout=15)
        self.assertEqual((record["worker"], record["retries"]), ("agy", 1))
        self.assertIn(f"\t{review['name']}\tagy\twaiting\t", self.audit_text())
        self.assertEqual(self.row(source.name)["status"], PASSED)

        os.environ["AGENTKIT_TEST_RETRY_SECONDS"] = "30"
        stuck = self.kit.new("K42_停等", "codex", title="FAKE REVIEW QUOTA ALWAYS 停等")
        self.kit.run(stuck.name)
        self.wait(stuck.name)
        review = self.kit.review(stuck.name)
        self.until(lambda: self.run_record(review["name"]).get("state") == "waiting")
        row = self.row(review["name"])
        self.assertEqual(row["status"], RUNNING)
        self.assertTrue(row["stoppable"])
        self.assertTrue(row["raw_status"].startswith("等待额度（Antigravity，下次 "))
        self.kit.stop(review["name"])
        record = self.wait(review["name"])
        self.assertTrue(record["stop_requested"])
        self.assertEqual(record["state"], "failed")

        late = self.kit.new("K43_收尾", "codex", body="FAKE LATE LIMIT")
        self.kit.run(late.name)
        record = self.wait(late.name)
        self.assertEqual((record["state"], record["worker"]), ("finished", "codex"))
        self.assertTrue(record["quota_at_exit"])
        self.assertEqual((late / "STATUS").read_text(encoding="utf-8").strip(), "完成（codex，收尾时额度用完）")
        self.assertEqual(self.row(late.name)["status"], REVIEW)
        self.assertNotIn(f"\t{late.name}\tfallback\t", self.audit_text())

    def test_auto_worker_follows_quota_rule(self):
        choose = AgentKit._choose_auto_worker
        settings = dict(DEFAULT_SETTINGS)
        low = {"codex": {"five_hour": {"remaining": 10.0}, "weekly": {"remaining": 50.0}},
               "agy": [{"name": "Gemini Models", "five_hour": {"remaining": 60.0}, "weekly": {"remaining": 70.0}}]}
        worker, reason = choose(settings, low)
        self.assertEqual(worker, "agy")
        self.assertIn("改派 agy", reason)
        self.assertEqual(choose(settings, {"codex": {"five_hour": {"remaining": 40.0}}, "agy": []})[0], "codex")
        both_low = {"codex": {"five_hour": {"remaining": 10.0}},
                    "agy": [{"name": "Gemini Models", "five_hour": {"remaining": 5.0}}]}
        self.assertEqual(choose(settings, both_low)[0], "codex")
        self.assertEqual(choose(settings, {"codex": None, "agy": []})[0], "codex")
        self.assertEqual(choose({**settings, "prefer": "agy"}, low)[0], "agy")
        folder = self.codex_home / "sessions/2026/12/09"
        folder.mkdir(parents=True)
        (folder / "rollout-a.jsonl").write_text(json.dumps(
            {"rate_limits": {"primary": {"used_percent": 95, "window_minutes": 300}}}), encoding="utf-8")
        os.environ["FAKE_AGY_USAGE"] = "Gemini Models\tFive Hour Limit Remaining\t80%\t2026-12-09T17:59:24Z"
        self.addCleanup(os.environ.pop, "FAKE_AGY_USAGE", None)
        task = self.kit.new("K50_自动", "codex")
        record = self.kit.run(task.name, "auto")
        self.assertEqual(record["worker"], "agy")
        self.assertIn("改派 agy", record["auto_reason"])
        self.wait(task.name)
        self.assertIn("改派 agy", self.audit_text())
        with self.assertRaisesRegex(KitError, "自动时不能指定模型"):
            self.kit.run(task.name, "auto", "gpt-6.2-sol")
        reviewer = self.kit.review(task.name)
        self.assertEqual(reviewer["worker"], "codex")
        self.wait(reviewer["name"])
        with self.assertRaisesRegex(KitError, "审查任务不能使用自动"):
            self.kit.run(reviewer["name"], "auto")

    def test_settings_validation_and_executor_denials(self):
        self.assertEqual(self.kit.get_settings(), DEFAULT_SETTINGS)
        saved = self.kit.save_settings({"prefer": "agy", "min_remaining": 20})
        self.assertEqual(saved["prefer"], "agy")
        self.assertEqual(read_json(self.kit.state / "settings.json")["min_remaining"], 20)
        for bad in ({"prefer": "gpt"}, {"min_remaining": 91}, {"min_remaining": True}, {"fallback": "yes"},
                    {"retry_minutes": 4}, {"retry_hours": 25}, {"notify": 1}, {"other": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(KitError):
                    self.kit.save_settings(bad)
        self.assertEqual(self.kit.get_settings()["min_remaining"], 20)
        self.assertIn("\t-\tsettings\t", self.audit_text())
        task = self.kit.new("K60_规则", "agy")
        rules = self.kit.agy_settings(task.name)["permissions"]["deny"]
        for path in (self.kit.state, self.kit.state / "settings.json", self.kit.state / "archive.json"):
            self.assertIn(f"write_file({path})", rules)

    def test_http_workflow_endpoints_are_fixed_and_validated(self):
        code, body = self.http("/api/settings")
        self.assertEqual((code, json.loads(body)), (200, DEFAULT_SETTINGS))
        self.assertEqual(self.http("/api/settings", {"min_remaining": 30}, Origin=None)[0], 403)
        self.assertEqual(self.http("/api/settings", {"min_remaining": 30}, **{"X-AgentKit-Token": "wrong"})[0], 403)
        self.assertEqual(self.http("/api/settings", **{"X-AgentKit-Token": "wrong"})[0], 403)
        self.assertEqual(self.http("/api/settings", {"command": "x"})[0], 400)
        self.assertEqual(self.http("/api/settings", {"min_remaining": "30"})[0], 400)
        self.assertEqual(self.http("/api/settings", {"min_remaining": 30})[0], 200)
        self.assertEqual(self.kit.get_settings()["min_remaining"], 30)
        self.kit.new("K70_接口", "codex")
        self.assertEqual(self.http("/api/archive", {"name": "K70_接口", "archived": "yes"})[0], 400)
        self.assertEqual(self.http("/api/archive", {"name": "K70_接口"})[0], 400)
        self.assertEqual(self.http("/api/archive", {"name": "K70_接口", "archived": True, "reason": "x"})[0], 400)
        self.assertEqual(self.http("/api/archive", {"name": "K70_接口", "archived": True}, Origin=None)[0], 403)
        self.assertEqual(self.http("/api/archive", {"name": "K70_接口", "archived": True})[0], 200)
        self.assertTrue(self.row("K70_接口")["archived"])
        self.assertEqual(self.http("/api/fix", {"name": "K70_接口"})[0], 409)
        self.assertEqual(self.http("/api/fix", {"name": "K70_接口", "run": "1"})[0], 400)
        for body in ({"name": "K70_接口", "worker": "auto", "model": "gpt-6.2-sol"},
                     {"name": "K70_接口", "worker": "codex", "model": "gpt-6.2-sol", "auto_review": "1"},
                     {"name": "K70_接口", "worker": "codex", "model": "gpt-6.2-sol",
                      "auto_review": True, "auto_apply": True}):
            with self.subTest(body=body):
                self.assertEqual(self.http("/api/run", body)[0], 400)
        self.assertEqual(self.http("/api/run", {"name": "K70_接口", "worker": "auto", "auto_review": False})[0], 200)
        self.wait("K70_接口")

    def test_t068dr_hidden_running_task_and_detail_stay_reachable(self):
        from urllib.parse import quote
        task = self.kit.new("K80_隐身", "codex", ["草稿.md"], body="FAKE SLOW")
        self.kit.run(task.name)
        self.until(lambda: (task / "log/fake-argv.json").is_file())
        (task / "task.md").rename(task / "task.moved")
        (task / "STATUS").rename(task / "STATUS.moved")
        (task / "files.txt").rename(task / "files.moved")
        (task / "files.txt").symlink_to(task / "files.moved")
        rows = {row["name"]: row for row in self.kit.status()}
        self.assertIn(task.name, rows)
        self.assertEqual(rows[task.name]["status"], RUNNING)
        self.assertTrue(rows[task.name]["stoppable"])
        self.assertFalse(rows[task.name]["appliable"])
        code, body = self.http("/api/detail?name=" + quote(task.name))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["task"], "")
        self.assertEqual(self.http("/api/stop", {"name": task.name})[0], 200)
        self.assertTrue(self.wait(task.name)["stop_requested"])

    # ---- 第二批（K03）：通知、冲突与排队、任务链视图 ----

    def test_notifier_events_baseline_and_settings(self):
        sent = []
        notifier = Notifier(self.kit, send=lambda title, body: sent.append((title, body)))
        task = self.kit.new("K90_通知", "codex", ["草稿.md"])
        self.assertEqual(notifier.poll(), [])
        self.kit.run(task.name)
        self.wait(task.name)
        events = notifier.poll()
        self.assertEqual([(e["kind"], e["name"], e["title"]) for e in events], [("done", task.name, "K90_通知 完成")])
        self.assertEqual(events[0]["body"], "Codex：已交付")
        review = self.kit.review(task.name)
        self.wait(review["name"])
        events = notifier.poll()
        self.assertEqual([(e["kind"], e["name"], e["title"]) for e in events],
                         [("review", task.name, "K90_通知 审查：通过")])
        self.kit.apply(task.name, require_review=True)
        self.assertEqual([e["kind"] for e in notifier.poll()], ["applied"])
        broken = self.kit.new("K91_失败", "codex", body="FAKE ERROR")
        self.kit.save_settings({"notify": False})
        self.kit.run(broken.name)
        self.wait(broken.name)
        events = notifier.poll()
        self.assertEqual([(e["kind"], e["body"]) for e in events], [("failed", "失败（codex，rc=7）")])
        self.assertEqual(len(sent), 3)
        self.assertEqual(notifier.since(events[0]["id"] - 1)["events"], events)
        self.assertEqual(notifier.since(notifier.last_id), {"events": [], "last": notifier.last_id})
        self.assertEqual(clean_text("甲\n乙\x07丙\t丁", 60), "甲 乙 丙 丁")
        self.assertEqual(len(clean_text("长" * 100, 60)), 60)

    @unittest.skipUnless(sys.platform == "darwin", "仅 macOS 发系统通知")
    def test_mac_notify_passes_text_as_arguments_only(self):
        with patch("agentkit.subprocess.run") as run:
            self.assertTrue(mac_notify('标题" & do shell script "x', "正文\n第二行"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:7], ["/usr/bin/osascript", "-e", "on run argv", "-e",
                                    "display notification (item 2 of argv) with title (item 1 of argv)",
                                    "-e", "end run"])
        self.assertEqual(argv[7:], ["--", '标题" & do shell script "x', "正文 第二行"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_http_events_and_chains_are_read_only_and_validated(self):
        self.assertEqual(self.http("/api/events?after=x")[0], 400)
        self.assertEqual(self.http("/api/events?after=-1")[0], 400)
        code, body = self.http("/api/events?after=0")
        self.assertEqual((code, json.loads(body)), (200, {"events": [], "last": 0}))
        self.assertEqual(self.http("/api/events", **{"X-AgentKit-Token": "wrong"})[0], 403)
        self.assertEqual(self.http("/api/chains", **{"X-AgentKit-Token": "wrong"})[0], 403)
        code, body = self.http("/api/chains")
        self.assertEqual((code, json.loads(body)), (200, {"chains": [], "running": 0}))
        self.assertEqual(self.http("/api/chains", {})[0], 404)

    def test_conflicts_warnings_and_inbox(self):
        first = self.kit.new("K92_甲", "codex", ["docs/a.md", "docs/b.md"])
        code, body = self.http("/api/new", {"name": "K93_乙", "worker": "agy", "files": ["docs/b.md", "docs/c.md"]})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["warnings"], [{"name": first.name, "files": ["docs/b.md"]}])
        self.kit.new("K94_丙", "codex", ["docs/c.md"])
        rows = {row["name"]: row for row in self.kit.status()}
        self.assertEqual(rows["K92_甲"]["conflicts"], [{"name": "K93_乙", "files": ["docs/b.md"]}])
        self.assertEqual([item["name"] for item in rows["K93_乙"]["conflicts"]], ["K92_甲", "K94_丙"])
        lines = format_inbox(self.kit.inbox()).splitlines()
        self.assertIn("冲突\tK92_甲\t与 K93_乙 同改：docs/b.md", lines)
        self.assertIn("冲突\tK93_乙\t与 K94_丙 同改：docs/c.md", lines)
        self.kit.archive("K94_丙")
        self.assertEqual([item["name"] for item in self.row("K93_乙")["conflicts"]], ["K92_甲"])
        result = subprocess.run([str(Path(__file__).resolve().parents[1] / "bin" / "agentkit"), "--project",
                                 str(self.root), "new", "K95_丁", "--worker", "codex", "--files", "docs/a.md"],
                                check=True, capture_output=True, text=True)
        self.assertIn("注意：与 K92_甲 同改 docs/a.md", result.stdout)

    def test_queue_defers_baseline_until_predecessor_is_applied(self):
        self.write("资料/甲.md", "原文\n")
        first = self.kit.new("K96_前序", "codex", ["资料/甲.md"])
        self.kit.run(first.name)
        self.wait(first.name)
        second = self.kit.new("K97_排队", "codex", ["资料/甲.md"])
        with self.assertRaisesRegex(KitError, "自己之后"):
            self.kit.run(second.name, after=second.name)
        record = self.kit.run(second.name, after=first.name)
        self.assertEqual((record["waiting_for"], record["prepare_pending"]), (first.name, True))
        self.until(lambda: self.run_record(second.name).get("state") == "waiting")
        row = self.row(second.name)
        self.assertEqual((row["status"], row["raw_status"]), (RUNNING, f"排队（等待 {first.name}）"))
        self.assertTrue(row["stoppable"])
        self.assertFalse((self.kit.state / second.name / "base.json").exists())
        (first / "out/资料/甲.md").write_text("甲改\n")
        self.kit.apply(first.name)
        record = self.until(lambda: (lambda r: r if r.get("state") == "finished" else None)(
            self.run_record(second.name)))
        self.assertEqual(record["queued_after"], first.name)
        self.assertNotIn("prepare_pending", record)
        self.assertEqual((second / "base/资料/甲.md").read_text(), "甲改\n")
        self.assertIn(f"\t{second.name}\tqueue\treleased\t{first.name}\t前序任务已写回", self.audit_text())
        self.kit.apply(second.name)
        self.assertEqual((self.root / "资料/甲.md").read_text(), "甲改\n")

    def test_http_run_after_is_validated(self):
        self.kit.new("K9d_甲", "codex")
        for after in (1, "", "../K9d_甲", "不存在"):
            with self.subTest(after=after):
                code, _ = self.http("/api/run", {"name": "K9d_甲", "worker": "codex", "model": "gpt-6.2-sol",
                                                 "after": after})
                self.assertEqual(code, 400)
        self.assertEqual(self.http("/api/run", {"name": "K9d_甲", "worker": "codex", "model": "gpt-6.2-sol",
                                                "after": "K9d_甲"})[0], 400)
        self.assertFalse((self.kit.state / "K9d_甲" / "run.json").exists())

    def test_queue_rejects_cycles_and_can_be_stopped(self):
        left = self.kit.new("K98_左", "codex")
        right = self.kit.new("K99_右", "codex")
        self.kit.run(left.name, after=right.name)
        self.until(lambda: self.run_record(left.name).get("state") == "waiting")
        with self.assertRaisesRegex(Conflict, "环"):
            self.kit.run(right.name, after=left.name)
        self.kit.stop(left.name)
        record = self.wait(left.name)
        self.assertTrue(record["stop_requested"])
        self.assertEqual(record["state"], "failed")
        broken = self.kit.new("K9a_前序失败", "codex", body="FAKE ERROR")
        follower = self.kit.new("K9b_跟随", "codex")
        self.kit.run(follower.name, after=broken.name)
        self.kit.run(broken.name)
        record = self.until(lambda: (lambda r: r if r.get("state") == "finished" else None)(
            self.run_record(follower.name)))
        self.assertEqual(record["queued_after"], broken.name)
        self.assertIn("前序任务失败", self.audit_text())

    def test_chains_view_states_tasks_and_safety(self):
        chains = self.kit.agents / "chains"
        chains.mkdir()
        target = self.kit.new("K9c_链任务", "codex")
        done = chains / "20261209_a.sh"
        done.write_text("#!/bin/zsh\n# 甲链：K9c_链任务 → 复核\nrun K9c_链任务\nrun K9c_链任务R_不存在\n", encoding="utf-8")
        (chains / "20261209_a.log").write_text("05:00 K9c_链任务：完成\n05:01 甲链结束\n", encoding="utf-8")
        live = chains / "20261209_b.sh"
        live.write_text("#!/bin/zsh\n# 乙链\n", encoding="utf-8")
        (chains / "20261209_c.sh").write_text("#!/bin/zsh\n# 丙链\n", encoding="utf-8")
        (chains / "20261209_d.sh").symlink_to(done)
        (chains / "20261209_e.sh").write_text("#" * 70000, encoding="utf-8")
        (chains / "说明.txt").write_text("不是脚本", encoding="utf-8")
        for index, path in enumerate((done, live, chains / "20261209_c.sh")):
            os.utime(path, (100 + index, 100 + index))
        rows = {row["name"]: row for row in self.kit.chains(processes=[f"/bin/zsh {live}", "caffeinate -i"])}
        self.assertEqual(sorted(rows), ["20261209_a.sh", "20261209_b.sh", "20261209_c.sh"])
        self.assertEqual([rows[name]["state"] for name in ("20261209_a.sh", "20261209_b.sh", "20261209_c.sh")],
                         ["ended", "running", "stopped"])
        self.assertEqual(rows["20261209_a.sh"]["title"], "甲链：K9c_链任务 → 复核")
        self.assertEqual([task["name"] for task in rows["20261209_a.sh"]["tasks"]], [target.name])
        self.assertEqual(rows["20261209_a.sh"]["tasks"][0]["status"], UNSENT)
        self.assertEqual(rows["20261209_a.sh"]["log"][-1], "05:01 甲链结束")
        self.assertEqual(self.kit.chains(processes=None)[0]["name"], "20261209_c.sh")
        self.assertEqual(rows["20261209_b.sh"]["log"], [])
        secret = self.write("机密.txt", "05:00 假的结束\n")
        (chains / "20261209_c.log").symlink_to(secret)
        row = next(item for item in self.kit.chains(processes=[]) if item["name"] == "20261209_c.sh")
        self.assertEqual((row["log"], row["state"]), ([], "stopped"))

    # ---- K04：任意模型当主脑，三家助理 ----

    def test_claude_worker_is_confined_to_its_task_folder(self):
        cfg = read_json(self.kit.config_path)
        cfg["env"] = {"claude": {"AGENTKIT_FAKE_PROXY": "http://127.0.0.1:1082"}}
        write_json(self.kit.config_path, cfg)
        self.kit = AgentKit.discover(self.root)
        task = self.kit.new("K100_克劳德", "claude", ["资料/稿.md"])
        other = self.kit.new("K101_别的", "codex")
        record = self.kit.run(task.name)
        self.assertEqual((record["worker"], record["model"]), ("claude", "claude-opus-5-5"))
        self.assertEqual(self.wait(task.name)["state"], "finished")
        args = json.loads((task / "log/fake-argv.json").read_text())
        self.assertEqual(args[0], "-p")
        for flag, value in (("--add-dir", str(self.kit.root)), ("--permission-mode", "dontAsk"),
                            ("--model", "claude-opus-5-5"),
                            ("--settings", str(self.kit.state / task.name / "claude_settings.json"))):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn("--restricted", args)
        self.assertNotIn("Bash", args[args.index("--tools") + 1].split(","))
        self.assertEqual((task / "log/fake-env.txt").read_text(), "http://127.0.0.1:1082")
        rules = read_json(self.kit.state / task.name / "claude_settings.json")["permissions"]
        self.assertEqual(rules["defaultMode"], "dontAsk")
        self.assertIn(f"Edit(/{task}/**)", rules["allow"])
        self.assertIn(f"Read(/{self.kit.root}/**)", rules["allow"])
        self.assertIn("Bash", rules["deny"])
        for path in (other, self.kit.state, self.kit.agents / "log.tsv", self.kit.root / "冻结"):
            self.assertIn(f"Edit(/{path}/**)", rules["deny"])
            self.assertIn(f"Edit(/{path})", rules["deny"])
        self.assertFalse(any(rule.startswith(("Write(", "MultiEdit(")) for rule in rules["allow"] + rules["deny"]))
        for rule in (f"Edit(/{task}/**)", f"Write(/{task}/**)", f"Edit(/{task})"):
            self.assertNotIn(rule, rules["deny"])
        with self.assertRaisesRegex(KitError, "仅支持 Antigravity"):
            self.kit.run(other.name, "claude", allow_commands=True)
        self.assertEqual(self.kit.review(task.name)["worker"], "codex")

    def test_partner_follows_preferred_family_and_env_is_validated(self):
        self.assertEqual([self.kit._partner(w) for w in ("codex", "agy", "claude")], ["agy", "codex", "codex"])
        self.kit.save_settings({"prefer": "claude"})
        self.assertEqual([self.kit._partner(w) for w in ("codex", "agy", "claude")], ["claude", "claude", "codex"])
        task = self.kit.new("K102_偏好", "agy")
        self.kit.run(task.name)
        self.wait(task.name)
        self.assertEqual(self.kit.review(task.name)["worker"], "claude")
        cfg = read_json(self.kit.config_path)
        for bad in ({"claude": {"BAD-NAME": "x"}}, {"claude": {"PROXY": "a\nb"}}, {"claude": ["x"]}, ["x"]):
            with self.subTest(bad=bad):
                cfg["env"] = bad
                write_json(self.kit.config_path, cfg)
                with self.assertRaises(KitError):
                    AgentKit.discover(self.root).worker_env("claude")
        choose = AgentKit._choose_auto_worker
        quotas = {"codex": {"five_hour": {"remaining": 5.0}},
                  "agy": [{"name": "Gemini Models", "five_hour": {"remaining": 40.0}}]}
        self.assertEqual(choose({**DEFAULT_SETTINGS, "prefer": "claude"}, quotas)[0], "claude")
        self.assertEqual(choose(DEFAULT_SETTINGS, quotas)[0], "agy")

    def test_brain_brief_and_launch_commands(self):
        brief = self.kit.brain_brief("agy")
        self.assertIn("你是本项目的主脑（Antigravity，Google）", brief)
        self.assertIn("Codex（OpenAI，--worker codex）", brief)
        self.assertIn("Claude（Anthropic，--worker claude）", brief)
        self.assertNotIn("--worker agy）", brief)
        self.assertIn(" inbox", brief)
        self.assertIn(str(self.kit.root), brief)
        argv = self.kit.brain_argv("claude", "claude-sonnet-5-5")
        self.assertEqual(Path(argv[0]).resolve(), (self.root.parent / "fake-claude").resolve())
        self.assertEqual(argv[1:3], ["--append-system-prompt", self.kit.brain_brief("claude")])
        self.assertEqual(argv[3:5], ["--model", "claude-sonnet-5-5"])
        self.assertIn("inbox", argv[-1])
        argv = self.kit.brain_argv("codex")
        self.assertEqual(argv[1:3], ["-C", str(self.kit.root)])
        self.assertTrue(argv[-1].startswith("# 你是本项目的主脑（Codex，OpenAI）"))
        argv = self.kit.brain_argv("agy", "claude-opus-5-5-high")
        self.assertEqual(argv[1:4], ["--model", "claude-opus-5-5-high", "-i"])
        with self.assertRaises(KitError):
            self.kit.brain_argv("codex", "-x")
        with self.assertRaises(KitError):
            self.kit.brain_brief("gpt")
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        result = subprocess.run([str(entry), "--project", str(self.root), "brain", "claude", "--print"],
                                check=True, capture_output=True, text=True)
        self.assertIn("你是本项目的主脑（Claude，Anthropic）", result.stdout)
        self.write("task.md", "FAKE SILENT\n")
        (self.root / "log").mkdir()
        result = subprocess.run([str(entry), "--project", str(self.root), "brain", "codex"],
                                check=True, capture_output=True, text=True)
        args = json.loads((self.root / "log/fake-argv.json").read_text())
        self.assertEqual(args[:2], ["-C", str(self.kit.root)])
        self.assertIn("\t-\tbrain\tcodex\t", self.audit_text())

    def test_use_remembers_default_project(self):
        home = self.root.parent / "home"
        outside = tempfile.TemporaryDirectory(prefix="agentkit-elsewhere-")
        self.addCleanup(outside.cleanup)
        elsewhere = Path(outside.name).resolve()
        entry = Path(__file__).resolve().parents[1] / "bin" / "agentkit"
        env = {**os.environ, "AGENTKIT_HOME": str(home)}
        env.pop("AGENTKIT_PROJECT", None)
        failed = subprocess.run([str(entry), "status"], cwd=elsewhere, env=env, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("agentkit use", failed.stderr)
        result = subprocess.run([str(entry), "use", str(self.root)], cwd=elsewhere, env=env,
                                check=True, capture_output=True, text=True)
        self.assertIn(str(self.kit.root), result.stdout)
        self.assertEqual((home / "project").read_text().strip(), str(self.kit.root))
        self.kit.new("K103_默认", "codex")
        result = subprocess.run([str(entry), "status"], cwd=elsewhere, env=env,
                                check=True, capture_output=True, text=True)
        self.assertIn("K103_默认", result.stdout)
        refused = subprocess.run([str(entry), "use", str(elsewhere)], env=env, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)

    # ---- K05：主脑说明同步到各工具的提示词文件 ----

    def test_sync_prompts_only_touches_its_block(self):
        agents = self.write("AGENTS.md", "# 项目说明\n\n原有规矩\n")
        claude = self.write("CLAUDE.md", "@AGENTS.md\n")
        result = dict(self.kit.sync_prompts())
        self.assertEqual(result, {"AGENTS.md": "已写入", "CLAUDE.md": "跳过（已引用另一份提示词文件）",
                                  "GEMINI.md": "已写入"})
        text = agents.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 项目说明\n\n原有规矩\n\n<!-- agentkit:主脑 开始"))
        self.assertIn("brain <你的家族", text)
        self.assertIn("忽略本节", text)
        self.assertEqual(claude.read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertEqual(dict(self.kit.sync_prompts())["AGENTS.md"], "无改动")
        agents.write_text(text + "\n后来加的规矩\n", encoding="utf-8")
        edited = text.replace("brain <你的家族", "旧说明")
        agents.write_text(edited + "\n后来加的规矩\n", encoding="utf-8")
        self.assertEqual(dict(self.kit.sync_prompts())["AGENTS.md"], "已更新")
        refreshed = agents.read_text(encoding="utf-8")
        self.assertIn("brain <你的家族", refreshed)
        self.assertTrue(refreshed.endswith("后来加的规矩\n"))
        self.assertEqual(refreshed.count("agentkit:主脑 开始"), 1)
        removed = dict(self.kit.sync_prompts(remove=True))
        self.assertEqual(removed["AGENTS.md"], "已移除")
        self.assertEqual(agents.read_text(encoding="utf-8"), "# 项目说明\n\n原有规矩\n\n后来加的规矩\n")
        self.assertEqual(claude.read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertIn("\t-\tprompts\tsync\t", self.audit_text())

    def test_sync_prompts_refuses_symlinks_and_bad_config(self):
        target = self.write("别处.md", "不该被改\n")
        (self.root / "GEMINI.md").symlink_to(target)
        with self.assertRaises(KitError):
            self.kit.sync_prompts()
        self.assertEqual(target.read_text(encoding="utf-8"), "不该被改\n")
        cfg = read_json(self.kit.config_path)
        for bad in ("AGENTS.md", ["../外面.md"], [1]):
            with self.subTest(bad=bad):
                cfg["prompt_files"] = bad
                write_json(self.kit.config_path, cfg)
                with self.assertRaises(KitError):
                    AgentKit.discover(self.root).sync_prompts()

if __name__ == "__main__":
    unittest.main()
