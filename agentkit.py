"""Project configuration, task lifecycle and command-line entry point."""
import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime
import difflib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid


KIT = Path(__file__).resolve().parent
CONFIG = "agentkit.json"
WORKERS = {"codex": "Codex", "agy": "Antigravity", "claude": "Claude"}
FAMILIES = {"codex": "OpenAI", "agy": "Google", "claude": "Anthropic"}
MODELS = {
    "codex": {"default": "gpt-6.2-sol", "reasoning": "xhigh"},
    "agy": {"default": "gemini-4-neon-xhigh", "light": "gemini-4-neon-medium"},
    "claude": {"default": "claude-opus-5-5", "light": "claude-sonnet-5-5"},
}
# Claude 助理只给读写文件与查资料的工具，不给终端；写权限由权限规则限定在本任务文件夹。
CLAUDE_TOOLS = "Read,Glob,Grep,Edit,Write,TodoWrite,WebSearch,WebFetch"
PROMPT_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
BLOCK_START = "<!-- agentkit:主脑 开始（由 agentkit prompts 生成，手改会被覆盖） -->"
BLOCK_END = "<!-- agentkit:主脑 结束 -->"
BRAIN_OPENING = "请先读项目说明，再运行 {agentkit} inbox，用不超过 8 行向我汇报现状，然后等我的指示。"
UNSENT, RUNNING, REVIEW, PASSED, CHANGES, APPLIED, FAILED = (
    "未派发", "进行中", "待审查", "审查通过", "需修改", "已写回", "失败"
)
STATES = [UNSENT, RUNNING, REVIEW, PASSED, CHANGES, APPLIED, FAILED]
PROJECT_LOCK = ".agentkit.lock"
RUN_LOCK = ".run.lock"
AGY_SETTINGS = "agy_settings.json"
CLAUDE_SETTINGS = "claude_settings.json"
ARCHIVE_FILE = "archive.json"
SETTINGS_FILE = "settings.json"
DEFAULT_SETTINGS = {
    "prefer": "codex",
    "min_remaining": 15,
    "fallback": True,
    "retry_minutes": 15,
    "retry_hours": 6,
    "notify": True,
}
QUOTA_AT_EXIT = "收尾时额度用完"
NOTIFY_INTERVAL = 15
EVENT_LIMIT = 50
CHAIN_LIMIT = 20
CHAIN_LOG_LINES = 30
QUEUE_POLL = 1.0
ATTENTION_ORDER = ("fix", "apply", "review", "failed")
ATTENTION_ACTIONS = {"fix": "修复", "apply": "写回", "review": "审查", "failed": "失败"}
MAX_FOLLOWUP_FILES = 5000
MAX_STATUS_FILES = 50


class KitError(ValueError):
    pass


class Conflict(KitError):
    pass


def task_name(name):
    if (not isinstance(name, str) or not name or len(name.encode("utf-8")) > 240
            or not name[0].isalnum() or any(not (c.isalnum() or c in "_.-") for c in name)
            or name.endswith(".")):
        raise KitError("任务名须以字母或数字开头，只能包含字母、数字、点、下划线和连字符")
    return name


def relative_path(value):
    if not isinstance(value, str) or any(
        ord(c) < 32 or c in "\x7f\x85\u2028\u2029" for c in value
    ):
        raise KitError(f"路径无效：{value!r}")
    parts = value.split("/")
    if (any(part in ("", ".", "..") for part in parts) or "\\" in value
            or PureWindowsPath(value).drive):
        raise KitError(f"需要项目内的相对路径：{value!r}")
    return Path(*parts)


def path_key(path):
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def checked_path(root, relative, kind=None):
    """Reject symlinks, special files, and non-directory parents."""
    path = root
    for index, part in enumerate(relative.parts):
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        expected = "dir" if index < len(relative.parts) - 1 else kind
        if stat.S_ISLNK(mode):
            raise KitError(f"路径包含符号链接：{path}")
        if ((expected == "dir" and not stat.S_ISDIR(mode))
                or (expected == "file" and not stat.S_ISREG(mode))
                or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode))):
            raise KitError(f"路径类型不符：{path}")
    return path


def text_file(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def read_json(path):
    try:
        with path.open(encoding="utf-8") as stream:
            value = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise KitError(f"JSON 文件需要对象：{path}")
    return value


def write_text(path, content):
    path.write_text(content, encoding="utf-8")


@contextmanager
def replace_text(path):
    """Write a new inode, then replace the destination without opening it."""
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temp = Path(stream.name)
            yield stream
        temp.replace(path)
    except BaseException:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise


def write_json(path, content):
    write_text(path, json.dumps(content, ensure_ascii=False, indent=2) + "\n")


def atomic_write_json(path, content):
    with replace_text(path) as stream:
        stream.write(json.dumps(content, ensure_ascii=False, indent=2) + "\n")


def _validate_settings(values):
    if not isinstance(values, dict):
        raise KitError("设置须为 JSON 对象")
    extra = set(values) - set(DEFAULT_SETTINGS)
    if extra:
        raise KitError("包含未定义的设置字段")
    merged = {**DEFAULT_SETTINGS, **values}
    prefer = merged["prefer"]
    if not isinstance(prefer, str) or prefer not in WORKERS:
        raise KitError("prefer 须为 codex 或 agy")
    min_remaining = merged["min_remaining"]
    if type(min_remaining) is not int or not 0 <= min_remaining <= 90:
        raise KitError("min_remaining 须为 0 到 90 的整数")
    fallback = merged["fallback"]
    if type(fallback) is not bool:
        raise KitError("fallback 须为布尔值")
    retry_minutes = merged["retry_minutes"]
    if type(retry_minutes) is not int or not 5 <= retry_minutes <= 120:
        raise KitError("retry_minutes 须为 5 到 120 的整数")
    retry_hours = merged["retry_hours"]
    if type(retry_hours) is not int or not 0 <= retry_hours <= 24:
        raise KitError("retry_hours 须为 0 到 24 的整数")
    notify = merged["notify"]
    if type(notify) is not bool:
        raise KitError("notify 须为布尔值")
    return merged


def _step_followup_prefix(prefix):
    if (len(prefix) >= 2 and prefix[-2].isascii() and prefix[-2].isdigit()
            and "b" <= prefix[-1] <= "y"):
        return prefix[:-1] + chr(ord(prefix[-1]) + 1)
    return prefix + "b"


def _fmt_pct(value):
    return str(int(value)) if value == int(value) else f"{value:.1f}"


def _family_min_quota(info):
    if not isinstance(info, dict):
        return None
    candidates = []
    for key, label in (("five_hour", "5 小时"), ("weekly", "本周")):
        window = info.get(key)
        if isinstance(window, dict) and isinstance(window.get("remaining"), (int, float)):
            candidates.append((float(window["remaining"]), label))
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])


def _trim_line(text, limit=120):
    clean = re.sub(r"[\r\n]+", " ", text)
    return clean if len(clean) <= limit else clean[:limit - 1] + "…"


def format_inbox(payload):
    running = payload.get("running", [])
    items = payload.get("items", [])
    if running:
        head = f"进行中 {len(running)}："
        parts = []
        for entry in running:
            worker = ("Claude" if "claude" in str(entry.get("status", "")).lower()
                      else WORKERS.get(entry.get("worker"), entry.get("worker") or "-"))
            piece = f"{entry['name']}（{worker}）"
            candidate = head + "、".join([*parts, piece])
            if len(candidate) <= 120:
                parts.append(piece)
            else:
                if parts:
                    head = _trim_line(head + "、".join(parts) + "…", 120)
                else:
                    head = _trim_line(candidate, 120)
                parts = None
                break
        if parts is not None:
            head = head + "、".join(parts)
    else:
        head = "进行中 0"
    lines = [head]
    if not items:
        lines.append("没有待处理事项")
    else:
        for item in items:
            lines.append(_trim_line(f"{item['action']}\t{item['name']}\t{item['text']}", 120))
    return "\n".join(lines)


def clean_text(value, limit):
    """去掉控制字符并截断，供系统通知与事件使用。"""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def mac_notify(title, body):
    """调用 macOS 系统通知。脚本固定，标题和正文只作为参数传入，不拼进脚本。"""
    osascript = Path("/usr/bin/osascript")
    if sys.platform != "darwin" or not osascript.is_file():
        return False
    try:
        subprocess.run([str(osascript), "-e", "on run argv",
                        "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                        "-e", "end run", "--", clean_text(title, 60), clean_text(body, 160)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"系统通知失败：{error}", file=sys.stderr, flush=True)
        return False
    return True


class Notifier:
    """比较相邻两轮 status()，把状态变化整理成事件；第一轮只记基线，不通知。"""

    def __init__(self, kit, send=None):
        self.kit = kit
        self.send = mac_notify if send is None else send
        self.previous = None
        self.events = deque(maxlen=EVENT_LIMIT)
        self.last_id = 0
        self.guard = threading.Lock()

    @staticmethod
    def _event(before, row):
        status, raw = row["status"], row.get("raw_status") or ""
        old_status = before["status"] if before else UNSENT
        old_raw = (before.get("raw_status") or "") if before else ""
        name, source = row["name"], row.get("review_of")
        worker = WORKERS.get(row.get("worker"), row.get("worker") or "")
        if raw.startswith("等待额度") and not old_raw.startswith("等待额度"):
            return {"name": source or name, "kind": "waiting", "title": f"{name} 等待额度", "body": raw}
        if status == old_status:
            return None
        if status == FAILED:
            return {"name": source or name, "kind": "failed", "title": f"{name} 失败", "body": raw or FAILED}
        if status == APPLIED:
            return {"name": name, "kind": "applied", "title": f"{name} 已写回", "body": row.get("title") or ""}
        if old_status in (RUNNING, UNSENT) and status in (REVIEW, PASSED, CHANGES):
            if source:
                verdict = row.get("summary_line") or "无结论"
                return {"name": source, "kind": "review", "title": f"{source} 审查：{verdict}",
                        "body": f"{name}（{worker}）"}
            return {"name": name, "kind": "done", "title": f"{name} 完成",
                    "body": f"{worker}：{row.get('summary_line') or '已交付'}"}
        return None

    def poll(self):
        rows = {row["name"]: row for row in self.kit.status()}
        fresh = []
        with self.guard:
            previous, self.previous = self.previous, rows
            if previous is None:
                return []
            for name, row in rows.items():
                if row.get("archived"):
                    continue
                event = self._event(previous.get(name), row)
                if event:
                    self.last_id += 1
                    event = {"id": self.last_id, "at": datetime.now().strftime("%H:%M:%S"),
                             "name": event["name"], "kind": event["kind"],
                             "title": clean_text(event["title"], 60), "body": clean_text(event["body"], 160)}
                    self.events.append(event)
                    fresh.append(event)
        if fresh and self.kit._read_settings(strict=False).get("notify"):
            for event in fresh:
                self.send(event["title"], event["body"])
        return fresh

    def since(self, after):
        with self.guard:
            return {"events": [event for event in self.events if event["id"] > after], "last": self.last_id}


def template(filename, override=None, **values):
    """读取模板：项目的 agents/templates/ 里有同名文件时优先用它（写作等场景可换整套任务与审查模板）。"""
    source = KIT / "templates" / filename
    if override is not None:
        custom = checked_path(override, Path(filename), "file")
        if custom.is_file():
            source = custom
    return source.read_text(encoding="utf-8").format(**values)


def title_of(content, name):
    for line in content.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            for identifier in (name, name.split("_", 1)[0]):
                if title.startswith((identifier + " ", identifier + "\u3000")):
                    return title[len(identifier):].strip() or name
            return title or name
    return name


def stamp(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch).isoformat(
        sep=" ", timespec="seconds"
    )


def worker_key(value):
    match = {"codex": "codex", "agy": "agy", "antigravity": "agy", "claude": "claude", "anthropic": "claude"}
    return match.get(value.lower()) if isinstance(value, str) else None


def valid_model(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,149}", value):
        raise KitError("模型名无效")
    return value


def tree_files(root):
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            checked_path(root, relative)
            if path.is_file():
                yield relative


def same_content(first, second):
    if not first.is_file() or not second.is_file() or first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as a, second.open("rb") as b:
        while True:
            left = a.read(65536)
            if left != b.read(65536):
                return False
            if not left:
                return True


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def diff_tree(base, out, removed=()):
    paths = sorted(set(tree_files(base)) | set(tree_files(out)))
    deletion = set(removed)
    for relative in paths:
        old = base / relative
        new = out / relative
        old_file = old.is_file()
        new_file = new.is_file() and relative not in deletion
        if not old_file and not new_file:
            continue
        if new_file and same_content(old, new):
            continue
        yield f"diff base/{relative} out/{relative}\n"
        before = f"base/{relative}" if old_file else "/dev/null"
        after = f"out/{relative}" if new_file else "/dev/null"
        try:
            old_data = old.read_bytes().decode("utf-8") if old_file else ""
            new_data = new.read_bytes().decode("utf-8") if new_file else ""
            if "\0" in old_data or "\0" in new_data:
                raise ValueError
        except (UnicodeError, ValueError):
            yield f"Binary files {before} and {after} differ\n"
            continue
        lines = difflib.unified_diff(
            old_data.splitlines(keepends=True), new_data.splitlines(keepends=True),
            fromfile=before, tofile=after,
        )
        if not old_data and not new_data:
            yield f"--- {before}\n+++ {after}\n"
        for line in lines:
            if line.endswith("\n"):
                yield line
            else:
                yield line + "\n\\ No newline at end of file\n"


def replace_block(text, block):
    """只替换协作台自己的标记块，文件其余内容原样保留；block 为空时删除该块。"""
    start, end = text.find(BLOCK_START), text.find(BLOCK_END)
    if start != -1 and end != -1 and end > start:
        before, after = text[:start].rstrip("\n"), text[end + len(BLOCK_END):].lstrip("\n")
    else:
        before, after = text.rstrip("\n"), ""
    parts = [part for part in (before, block.strip("\n"), after.rstrip("\n")) if part]
    return "\n\n".join(parts) + "\n" if parts else ""


def agentkit_home():
    return Path(os.environ.get("AGENTKIT_HOME") or Path.home() / ".config" / "agentkit").expanduser()


def remembered_project():
    """默认项目：环境变量 AGENTKIT_PROJECT 优先，其次是 `agentkit use` 记下的目录。"""
    value = os.environ.get("AGENTKIT_PROJECT")
    if not value:
        try:
            value = (agentkit_home() / "project").read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return Path(value).expanduser() if value else None


def use_project(directory):
    kit = AgentKit.discover(directory)
    home = agentkit_home()
    home.mkdir(parents=True, exist_ok=True)
    target = home / "project"
    if target.is_symlink():
        raise KitError(f"{target} 是符号链接，拒绝写入")
    write_text(target, f"{kit.root}\n")
    return kit.root


def init_project(directory):
    root = Path(directory).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    config = checked_path(root, Path(CONFIG), "file")
    if not config.exists():
        write_json(config, {
            "project_root": ".", "agents_dir": "agents", "protected_dirs": [".git"],
            "models": MODELS, "executables": {"codex": "codex", "agy": "agy", "claude": "claude"},
            "instructions_file": "AGENTS.md", "agy_permissions": {"allow": [], "deny": []},
            "language": "zh",
        })
    kit = AgentKit(config)
    if kit.root != root:
        raise KitError(f"已有配置指向另一项目：{kit.root}")
    kit.tasks.mkdir(parents=True, exist_ok=True)
    kit.state.mkdir(parents=True, exist_ok=True)
    checked_path(kit.agents, Path("archive"), "dir").mkdir(exist_ok=True)
    for path, content in (
        (checked_path(kit.agents, Path("README.md"), "file"), template("agents.md")),
        (kit.instructions, "# 项目说明\n"),
    ):
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(content)
    kit.audit("-", "init", str(root))
    return kit


class AgentKit:
    def __init__(self, config):
        self.config_path = Path(config).resolve(strict=True)
        self.config = read_json(self.config_path)
        folder = self.config_path.parent
        raw_root = self.config.get("project_root", ".")
        if not isinstance(raw_root, str) or not raw_root:
            raise KitError("project_root 须为非空路径字符串")
        root_path = Path(raw_root).expanduser()
        self.root = (root_path if root_path.is_absolute() else folder / root_path).resolve(strict=True)
        raw_agents = self.config.get("agents_dir", "agents")
        if not isinstance(raw_agents, str) or not raw_agents:
            raise KitError("agents_dir 须为非空路径字符串")
        agents = Path(raw_agents).expanduser()
        if agents.is_absolute():
            try:
                agents = agents.relative_to(self.root)
            except ValueError:
                try:
                    agents = (agents.parent.resolve() / agents.name).relative_to(self.root)
                except ValueError:
                    raise KitError("agents_dir 须在项目内") from None
        self.agents = checked_path(self.root, relative_path(agents.as_posix()), "dir")
        self.tasks = checked_path(self.agents, Path("tasks"), "dir")
        self.templates = checked_path(self.agents, Path("templates"), "dir")
        self.state = checked_path(self.agents, Path(".agentkit"), "dir")
        self.instructions = checked_path(
            self.root, relative_path(self.config.get("instructions_file", "AGENTS.md")), "file"
        )

    @classmethod
    def discover(cls, directory=None):
        root = Path(directory or Path.cwd()).expanduser().resolve()
        parents = (root,) if directory else (root, *root.parents)
        for parent in parents:
            config = checked_path(parent, Path(CONFIG), "file")
            if config.is_file():
                return cls(config)
        fallback = None if directory else remembered_project()
        if fallback is not None:
            config = checked_path(fallback.resolve(), Path(CONFIG), "file")
            if config.is_file():
                return cls(config)
        raise KitError("找不到 agentkit.json：请在项目下运行、指定 --project，或先运行 agentkit use <项目>")

    @contextmanager
    def locked(self):
        lock = checked_path(self.agents, Path(PROJECT_LOCK), "file")
        with lock.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def _template(self, filename, **values):
        return template(filename, override=self.templates, **values)

    def audit(self, name, action, *values):
        path = checked_path(self.agents, Path("log.tsv"), "file")
        fields = (stamp(), name, action, *values)
        line = "\t".join(re.sub(r"[\t\r\n]", " ", str(field)) for field in fields) + "\n"
        with path.open("ab", buffering=0) as stream:
            stream.write(line.encode("utf-8"))

    def _task(self, name):
        folder = checked_path(self.tasks, Path(task_name(name)), "dir")
        if not self._file(folder, "task.md").is_file():
            raise KitError(f"任务缺少 task.md：{name}")
        return folder

    def _file(self, folder, name):
        return checked_path(folder, Path(name), "file")

    def _dir(self, folder, name):
        return checked_path(folder, Path(name), "dir")

    def _state_dir(self, folder, create=False):
        directory = checked_path(self.agents, Path(".agentkit") / task_name(folder.name), "dir")
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _state_file(self, folder, name, create=False):
        return checked_path(self._state_dir(folder, create=create), Path(name), "file")

    def _meta(self, folder):
        return read_json(self._state_file(folder, "meta.json"))

    def _record(self, folder):
        return read_json(self._state_file(folder, "run.json"))

    @staticmethod
    def _succeeded(record):
        return (record.get("state") == "finished" and type(record.get("returncode")) is int
                and (record["returncode"] == 0 or record.get("quota_at_exit") is True)
                and record.get("stop_requested") is False)

    def _applied_file(self, folder):
        if self._state_dir(folder).exists():
            return self._state_file(folder, "applied")
        return checked_path(self.agents, Path(".agentkit/.legacy-applied") / folder.name, "file")

    def _applied(self, folder, raw=None):
        if self._applied_file(folder).is_file():
            return True
        if self._state_dir(folder).exists():
            return False
        return (self._raw_status(folder) if raw is None else raw).startswith(("已应用", APPLIED))

    def _task_folders(self):
        if self.tasks.is_dir():
            for folder in sorted(self.tasks.iterdir()):
                if folder.is_symlink() or not folder.is_dir():
                    continue
                try:
                    task_name(folder.name)
                except KitError:
                    continue
                instruction = folder / "task.md"
                legacy = folder / "STATUS"
                try:
                    has_state = self._state_dir(folder).is_dir()
                except (KitError, OSError):
                    has_state = False
                if ((not instruction.is_symlink() and instruction.is_file())
                        or (not legacy.is_symlink() and legacy.is_file())
                        or has_state):
                    yield folder

    def _archive_path(self):
        return checked_path(self.agents, Path(".agentkit") / ARCHIVE_FILE, "file")

    def _read_archive(self, strict=False):
        try:
            data = read_json(self._archive_path())
        except (KitError, ValueError, OSError):
            if strict:
                raise
            return {}
        return {key: value for key, value in data.items() if isinstance(key, str) and isinstance(value, dict)}

    def _archive(self, name, archived=True, reason="手动归档"):
        task_name(name)
        if not isinstance(archived, bool):
            raise KitError("archived 须为布尔值")
        if not isinstance(reason, str):
            raise KitError("归档理由须为文字")
        folder = checked_path(self.tasks, Path(name), "dir")
        folders, matches, _ = self._inventory()
        if folder not in folders:
            raise KitError(f"找不到任务：{name}")
        if self._running(folder):
            raise Conflict(f"运行中的任务不能归档：{name}")
        related = matches.get(name)
        if related is not None and self._running(related):
            raise Conflict(f"关联审查任务正在运行：{related.name}")
        entries = self._read_archive(strict=True)
        targets = [name, related.name] if related is not None else [name]
        clean_reason = re.sub(r"[\r\n\t]+", " ", reason).strip()[:120] or "手动归档"
        if archived:
            at = datetime.now().strftime("%Y-%m-%d %H:%M")
            for target in targets:
                entries[target] = {"at": at, "reason": clean_reason}
        else:
            for target in targets:
                entries.pop(target, None)
        checked_path(self.agents, Path(".agentkit"), "dir").mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._archive_path(), entries)
        if archived:
            self.audit(name, "archive", clean_reason, *([related.name] if related is not None else []))
        else:
            self.audit(name, "unarchive", *([related.name] if related is not None else []))
        return {"name": name, "archived": archived, "tasks": targets,
                "reason": clean_reason if archived else ""}

    def archive(self, name, archived=True, reason="手动归档"):
        with self.locked():
            return self._archive(name, archived=archived, reason=reason)

    def _settings_path(self):
        return checked_path(self.agents, Path(".agentkit") / SETTINGS_FILE, "file")

    def _read_settings(self, strict=False):
        try:
            raw = read_json(self._settings_path())
            return _validate_settings(raw)
        except (KitError, ValueError, OSError):
            if strict:
                raise
            return dict(DEFAULT_SETTINGS)

    def get_settings(self):
        with self.locked():
            return self._read_settings(strict=True)

    def save_settings(self, updates):
        if not isinstance(updates, dict):
            raise KitError("设置须为 JSON 对象")
        if set(updates) - set(DEFAULT_SETTINGS):
            raise KitError("包含未定义的设置字段")
        with self.locked():
            current = self._read_settings(strict=False)
            validated = _validate_settings({**current, **updates})
            checked_path(self.agents, Path(".agentkit"), "dir").mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._settings_path(), validated)
            self.audit("-", "settings", json.dumps(validated, ensure_ascii=False, separators=(",", ":")))
            return validated

    def _official(self, value):
        path = checked_path(self.root, relative_path(value), "file")
        managed = (self.tasks, self.state, self.config_path, self.agents / "log.tsv",
                   self.agents / PROJECT_LOCK, self.root / ".git")
        key = path_key(path)
        protected = [path_key(item) for item in (*managed, KIT)]
        if any(key[:len(item)] == item for item in protected):
            raise KitError(f"路径由工具包管理：{value}")
        return path

    def _paths(self, values):
        if not isinstance(values, (list, tuple)):
            raise KitError("文件清单须为路径列表")
        for value in values:
            self._official(value)
        return list(dict.fromkeys(values))

    def _lists(self, folder):
        def load(filename):
            return self._paths([
                line for line in text_file(self._file(folder, filename)).splitlines() if line
            ])

        files = load("files.txt")
        remove = load("remove.txt")
        self._distinct_paths(files + remove)
        return files, remove

    @staticmethod
    def _distinct_paths(values):
        keys = {path_key(Path(value)) for value in values}
        if len(keys) != len(values):
            raise KitError("清单包含重复路径或同一文件的不同拼写")
        if any(key[:i] in keys for key in keys for i in range(1, len(key))):
            raise KitError("清单同时把目录与目录下的文件列为正式文件")

    def new(self, name, worker, files=(), title="", body=""):
        with self.locked():
            return self._new(name, worker, files, title, body)

    def _new(self, name, worker, files=(), title="", body="", review=None):
        worker = worker_key(worker)
        if not worker:
            raise KitError("执行者须为 codex 或 agy")
        if not isinstance(title, str) or not isinstance(body, str):
            raise KitError("标题和正文须为文字")
        title = title.strip() or name
        if "\r" in title or "\n" in title:
            raise KitError("标题须为单行")
        folder = checked_path(self.tasks, Path(task_name(name)), "dir")
        files = self._paths(files)
        self._distinct_paths(files)
        if folder.exists() or self._state_dir(folder).exists():
            raise Conflict(f"任务已存在：{name}")
        meta_path = self._state_file(folder, "meta.json")
        metadata = {"worker": worker}
        if review:
            metadata["review_of"] = review.name
            instruction = self._template("review.md", name=name, source=review.name,
                                   title=title, worker=WORKERS[worker], source_dir=review)
        else:
            instruction = self._template("task.md", name=name, title=title, worker=WORKERS[worker],
                                   body=body.strip() or "## 目标\n\n## 验收")
        self.tasks.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".new_", dir=self.tasks))
        write_text(self._file(staging, "task.md"), instruction)
        if files:
            write_text(self._file(staging, "files.txt"), "".join(f"{path}\n" for path in files))
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(meta_path, metadata)
        staging.rename(folder)
        self.audit(name, "new", worker, title)
        return folder

    def _snapshot(self, folder, files, remove, required=False):
        try:
            path = self._state_file(folder, "base.json")
            snapshot = read_json(path)
        except ValueError as error:
            raise Conflict(f"任务基线快照损坏：{error}") from error
        if not snapshot and not path.exists():
            if required:
                raise Conflict("缺少受控基线快照")
            return None
        existed, hashes = snapshot.get("existed"), snapshot.get("hashes")
        if (not isinstance(snapshot.get("files"), list) or not isinstance(snapshot.get("remove"), list)
                or not isinstance(existed, dict) or not isinstance(hashes, dict)):
            raise Conflict("任务基线快照损坏")
        if files != snapshot["files"] or remove != snapshot["remove"]:
            raise Conflict("任务授权清单与派发时不同")
        if set(existed) != set(files + remove) or existed.keys() != hashes.keys():
            raise Conflict("任务基线快照不完整")
        for value, present in existed.items():
            digest = hashes[value]
            if (type(present) is not bool
                    or (present and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)))
                    or (not present and digest is not None)):
                raise Conflict(f"任务基线快照不完整：{value}")
        return snapshot

    def _prepare(self, folder, required=None):
        files, remove = self._lists(folder)
        base = self._dir(folder, "base")
        out = self._dir(folder, "out")
        if required is None:
            required = self._state_file(folder, "run.json").exists()
        previous = self._snapshot(folder, files, remove, required=required)
        existed = previous["existed"] if previous else {}
        hashes = previous["hashes"] if previous else {}
        for value in files + remove:
            relative = relative_path(value)
            source = self._official(value)
            original = checked_path(base, relative, "file")
            if value not in existed:
                if not original.exists() and source.is_file():
                    original.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, original)
                existed[value] = original.is_file()
                hashes[value] = file_hash(original) if original.is_file() else None
            if existed[value] != original.is_file():
                raise Conflict(f"任务基线不完整：{value}")
            if existed[value] and file_hash(original) != hashes[value]:
                raise Conflict(f"任务基线副本已被篡改：{value}")
            if value in files and original.is_file():
                copy = checked_path(out, relative, "file")
                if not copy.exists():
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original, copy)
        if previous is None:
            write_json(self._state_file(folder, "base.json", create=True),
                       {"files": files, "remove": remove, "existed": existed, "hashes": hashes})

    def _raw_status(self, folder):
        return text_file(self._file(folder, "STATUS")).strip()

    def _publish_status(self, folder, value):
        try:
            with replace_text(folder / "STATUS") as stream:
                stream.write(value + "\n")
        except OSError as error:
            print(f"更新 STATUS 失败：{error}", file=sys.stderr, flush=True)

    def _worker(self, folder, instruction=None, raw=None):
        metadata = self._meta(folder)
        worker = worker_key(self._record(folder).get("worker"))
        if not worker:
            worker = worker_key(metadata.get("worker"))
        if not worker:
            raw = self._raw_status(folder) if raw is None else raw
            match = re.search(r"(codex|antigravity|agy|claude)", raw, re.IGNORECASE)
            if not match:
                if instruction is None:
                    instruction = text_file(self._file(folder, "task.md"))
                match = re.search(r"执行[：:]\s*(codex|antigravity|agy|claude)", instruction, re.IGNORECASE)
            if not match:
                match = re.search(r"(?<![a-z])(codex|antigravity)(?![a-z])", folder.name, re.IGNORECASE)
            if match:
                worker = worker_key(match[1])
        return worker or "codex"

    def models(self):
        return {worker: {**defaults, **self.config.get("models", {}).get(worker, {})}
                for worker, defaults in MODELS.items()}

    def _executable(self, worker):
        value = self.config.get("executables", {}).get(worker, worker)
        if "/" in value:
            path = Path(value).expanduser()
            return str(path if path.is_absolute() else self.root / path)
        if not value or value.startswith("-"):
            raise KitError(f"{worker} 可执行文件配置无效")
        return value

    def agy_settings(self, name, allow_commands=False):
        folder = self._task(name)
        extras = self.config.get("agy_permissions", {})
        if not isinstance(extras, dict):
            raise KitError("agy_permissions 须为对象")
        allow = extras.get("allow", [])
        deny = extras.get("deny", [])
        protected_dirs = self.config.get("protected_dirs", [])
        if not isinstance(allow, list) or not isinstance(deny, list):
            raise KitError("agy_permissions.allow 与 deny 须为列表")
        if not isinstance(protected_dirs, list):
            raise KitError("protected_dirs 须为列表")
        allowed_tools = re.compile(r"(?:read_file|read_url|mcp)\([^\r\n]+\)")
        if any(not isinstance(entry, str) or not allowed_tools.fullmatch(entry) for entry in allow):
            raise KitError("agy_permissions.allow 只接受 read_file、read_url 与 mcp 规则")
        if any(not isinstance(entry, str) for entry in deny):
            raise KitError("agy_permissions.deny 只接受规则字符串")
        blocks = {KIT, self.config_path, self.instructions, self.state,
                  self.state / SETTINGS_FILE, self.state / ARCHIVE_FILE,
                  self.agents / PROJECT_LOCK, self.agents / "log.tsv",
                  self._state_dir(folder) / RUN_LOCK, folder / "log" / RUN_LOCK}
        for scope, keep in ((self.root, self.agents), (self.agents, self.tasks),
                            (self.tasks, folder)):
            current = scope
            for part in keep.relative_to(scope).parts:
                next_path = current / part
                if current.is_dir():
                    blocks.update(entry for entry in current.iterdir() if entry != next_path)
                current = next_path
        for value in protected_dirs:
            protected = self.root / relative_path(value)
            if protected == folder or protected in folder.parents or folder in protected.parents:
                raise KitError(f"受保护路径与当前任务目录重叠：{value}")
            blocks.add(protected)
        if KIT == folder or KIT in folder.parents or folder in KIT.parents:
            raise KitError("工具包目录与当前任务目录重叠")
        # agy rules interpret glob metacharacters rather than literal path text.
        for path in {self.root, folder, *blocks}:
            if any(char in str(path) for char in "()[]*?\r\n"):
                raise KitError(f"路径含 Antigravity 权限规则的保留字符：{path}")
        denied = ["command(*)", "execute_url(*)", *(f"write_file({p})" for p in sorted(blocks)), *deny]
        if allow_commands:
            denied = [entry for entry in denied if entry != "command(*)"]
        return {
            "agentMode": "", "enableTerminalSandbox": True,
            "toolPermission": "proceed-in-sandbox" if allow_commands else "request-review",
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": list(dict.fromkeys([f"read_file({self.root})", f"write_file({folder})", *allow])),
                "deny": list(dict.fromkeys(denied)),
            },
        }

    def _busy(self, folder):
        lease = self._state_file(folder, RUN_LOCK)
        if not lease.exists():
            return False
        with lease.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def _running(self, folder, raw=None):
        if self._state_dir(folder).exists():
            return self._busy(folder)
        return (self._raw_status(folder) if raw is None else raw).startswith(RUNNING)

    def _probe_quotas(self):
        cached = getattr(self, "_usage_cache", None)
        agy_groups = None
        if cached and time.monotonic() - cached[0] < 60:
            agy_groups = cached[1].get("agy", [])
        if agy_groups is None:
            agy_groups = []
            try:
                result = subprocess.run([self._executable("agy"), "usage"], cwd=self.root,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, timeout=15, check=False)
                if result.returncode == 0:
                    output = result.stdout[-65536:].decode("utf-8", errors="replace")
                    agy_groups = parse_agy_usage(output)
            except (OSError, subprocess.TimeoutExpired, KitError):
                agy_groups = []
        try:
            codex = codex_rate_limits(self.config.get("codex_home"))
        except (OSError, ValueError):
            codex = None
        return {"agy": agy_groups, "codex": codex}

    @staticmethod
    def _choose_auto_worker(settings, quotas):
        pref = settings["prefer"]
        threshold = settings["min_remaining"]
        agy_groups = quotas.get("agy") or []
        gemini = next((item for item in agy_groups
                       if isinstance(item, dict) and "gemini" in str(item.get("name", "")).lower()), None)
        # Claude 助理的额度没有本机可读来源，记为未知。
        by_family = {"codex": _family_min_quota(quotas.get("codex")), "agy": _family_min_quota(gemini),
                     "claude": None}
        pref_q = by_family.get(pref)
        if pref_q is None:
            return pref, f"未读到 {pref} 额度，按首选派给 {pref}"
        pref_rem, pref_win = pref_q
        others = [(q[0], w) for w, q in by_family.items() if w != pref and q is not None]
        better = [item for item in others if item[0] > pref_rem]
        if pref_rem < threshold and better:
            other = max(better)[1]
            return other, f"{pref} {pref_win}剩余 {_fmt_pct(pref_rem)}% < {threshold}%，改派 {other}"
        if pref_rem < threshold:
            if not others:
                return pref, f"{pref} {pref_win}剩余 {_fmt_pct(pref_rem)}%，未读到其他家额度，派给 {pref}"
            rest = "、".join(f"{w} 剩余 {_fmt_pct(q)}%" for q, w in others)
            return pref, f"{pref} {pref_win}剩余 {_fmt_pct(pref_rem)}%（{rest}），派给 {pref}"
        return pref, f"{pref} {pref_win}剩余 {_fmt_pct(pref_rem)}% >= {threshold}%，派给 {pref}"

    def _order(self):
        prefer = self._read_settings(strict=False)["prefer"]
        return [prefer, *(worker for worker in WORKERS if worker != prefer)]

    def _partner(self, worker):
        """另一家：审查与换人都用它。首选家族排在前面，其余按固定顺序。"""
        return next(other for other in self._order() if other != worker)

    def worker_env(self, worker):
        """执行者进程的环境变量：继承当前环境，再叠加 agentkit.json 的 env.<执行者>（如代理）。"""
        extra = self.config.get("env", {})
        extra = extra.get(worker, {}) if isinstance(extra, dict) else None
        if not isinstance(extra, dict):
            raise KitError("env 配置须为 {执行者: {变量: 值}}")
        for key, value in extra.items():
            if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key)
                    or not isinstance(value, str) or "\n" in value or "\0" in value):
                raise KitError(f"env.{worker} 中的变量无效：{key}")
        return {**os.environ, **extra}

    def brain_brief(self, brain):
        brain = worker_key(brain)
        if not brain:
            raise KitError("主脑须为 codex、agy 或 claude")
        models = self.models()
        lines = []
        for worker in WORKERS:
            if worker == brain:
                continue
            light = models[worker].get("light")
            lines.append(f"- {WORKERS[worker]}（{FAMILIES[worker]}，--worker {worker}）：默认模型 "
                         f"{models[worker]['default']}" + (f"，轻量 {light}" if light else ""))
        return self._template("brain.md", brain=WORKERS[brain], family=FAMILIES[brain], root=self.root,
                        instructions=self.instructions, assistants="\n".join(lines),
                        agentkit=shlex.quote(str(KIT / "bin" / "agentkit")))

    def sync_prompts(self, remove=False):
        """把主脑说明写进各工具启动时自动读取的提示词文件（AGENTS.md、CLAUDE.md、GEMINI.md）。
        只动标记块；已用 @ 引用另一个目标文件的文件跳过，避免同一段说明读两遍。"""
        names = self.config.get("prompt_files", list(PROMPT_FILES))
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise KitError("prompt_files 须为文件名列表")
        names = [relative_path(name).as_posix() for name in names]
        block = "" if remove else "\n".join([BLOCK_START, self._template(
            "brain_block.md", agentkit=shlex.quote(str(KIT / "bin" / "agentkit"))).strip("\n"), BLOCK_END])
        results = []
        with self.locked():
            for name in names:
                path = checked_path(self.root, Path(name), "file")
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
                imported = [line.strip()[1:].removeprefix("./") for line in text.splitlines()
                            if line.strip().startswith("@")]
                if not remove and any(other in imported for other in names if other != name):
                    results.append((name, "跳过（已引用另一份提示词文件）"))
                    continue
                if remove and not path.exists():
                    results.append((name, "无改动"))
                    continue
                updated = replace_block(text, block)
                if updated == text:
                    results.append((name, "无改动"))
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with replace_text(path) as stream:
                    stream.write(updated)
                results.append((name, "已移除" if remove else ("已更新" if BLOCK_START in text else "已写入")))
            self.audit("-", "prompts", "remove" if remove else "sync",
                       *(f"{name}:{state}" for name, state in results))
        return results

    def brain_argv(self, brain, model=None):
        """拉起主脑对话的命令：说明作为系统提示（Claude）或首条消息（Codex、Antigravity）。"""
        brief = self.brain_brief(brain)
        brain = worker_key(brain)
        if model is not None:
            valid_model(model)
        opening = BRAIN_OPENING.format(agentkit=shlex.quote(str(KIT / "bin" / "agentkit")))
        binary = self._executable(brain)
        if brain == "claude":
            return [binary, "--append-system-prompt", brief, *(["--model", model] if model else []), opening]
        if brain == "codex":
            return [binary, "-C", str(self.root), *(["-m", model] if model else []), brief + "\n\n" + opening]
        return [binary, *(["--model", model] if model else []), "-i", brief + "\n\n" + opening]

    def claude_settings(self, name):
        """Claude 助理的权限：可读全项目，只能改本任务文件夹；拒写清单沿用 Antigravity 的规则。"""
        folder = checked_path(self.tasks, Path(task_name(name)), "dir")
        base = self.agy_settings(name, False)
        blocked = [entry[len("write_file("):-1] for entry in base["permissions"]["deny"]
                   if entry.startswith("write_file(")]
        # Claude 的写文件权限只认 Edit(路径) 规则，一条覆盖所有写文件工具（Write 等写法会被忽略）。
        rule = lambda tool, path: f"{tool}(/{path})"
        allow = [rule("Read", f"{self.root}/**"), "Glob", "Grep", "TodoWrite", "WebSearch", "WebFetch",
                 rule("Edit", f"{folder}/**")]
        deny = ["Bash"]
        for path in blocked:
            deny += [rule("Edit", path), rule("Edit", f"{path}/**")]
        return {"permissions": {"allow": allow, "deny": list(dict.fromkeys(deny)), "defaultMode": "dontAsk"}}

    def run(self, name, worker=None, model=None, *, allow_commands=False,
            auto_review=False, auto_apply=False, after=None):
        auto_requested = isinstance(worker, str) and worker.lower() == "auto"
        quotas = None
        if auto_requested:
            task_name(name)
            if model not in (None, ""):
                raise KitError("执行者为自动时不能指定模型")
            quotas = self._probe_quotas()
        with self.locked():
            return self._run(self._task(name), worker, model, allow_commands=allow_commands,
                             auto_review=auto_review, auto_apply=auto_apply, quotas=quotas, after=after)

    def _run(self, folder, worker=None, model=None, *, allow_commands=False, review_of=None,
             auto_review=False, auto_apply=False, fallback_of=None, quotas=None, _from_review=False,
             after=None):
        name = folder.name
        if self._running(folder):
            raise Conflict(f"任务正在运行：{name}")
        if self._applied(folder):
            raise Conflict(f"任务已经写回：{name}")
        if not isinstance(allow_commands, bool):
            raise KitError("沙箱内执行命令选项须为布尔值，仅支持 Antigravity")
        if not isinstance(auto_review, bool) or not isinstance(auto_apply, bool):
            raise KitError("auto_review 与 auto_apply 须为布尔值")
        review_of = review_of or self._meta(folder).get("review_of")
        if not review_of and (name.endswith("R") or name.split("_", 1)[0].endswith("R")):
            _, matches, _ = self._inventory()
            review_of = next((source for source, target in matches.items() if target == folder), None)
        auto_requested = isinstance(worker, str) and worker.lower() == "auto"
        auto_reason = None
        if auto_requested:
            if review_of:
                raise KitError("审查任务不能使用自动选择执行者")
            if model not in (None, ""):
                raise KitError("执行者为自动时不能指定模型")
            if allow_commands:
                raise KitError("沙箱内执行命令选项须为布尔值，仅支持 Antigravity")
            settings_data = self._read_settings(strict=False)
            worker, auto_reason = self._choose_auto_worker(
                settings_data, quotas if quotas is not None else self._probe_quotas()
            )
            model = None
        else:
            worker = self._worker(folder) if worker is None else worker_key(worker)
            if not worker:
                raise KitError("执行者须为 codex、agy 或 auto")
            if allow_commands and worker != "agy":
                raise KitError("沙箱内执行命令选项须为布尔值，仅支持 Antigravity")
        if not _from_review:
            if auto_review and review_of:
                raise KitError("审查任务不能开启自动交叉审查")
            if auto_apply:
                if not auto_review:
                    raise KitError("开启自动写回时必须同时开启自动审查")
                if not self._file(folder, "files.txt").is_file():
                    raise KitError("开启自动写回要求任务有 files.txt")
        model = valid_model(self.models()[worker]["default"] if model is None else model)
        if worker == "agy":
            settings = self.agy_settings(name, allow_commands)
        elif worker == "claude":
            settings = self.claude_settings(name)
        else:
            settings = None
        if after is not None:
            after = self._queue_target(folder, after)
        has_base = self._state_file(folder, "base.json").exists()
        pending = bool(self._record(folder).get("prepare_pending")) and not has_base
        # 首次派发就排队时，基线推迟到前序任务写回之后再建，否则一写回就冲突。
        defer = bool(after) and not has_base
        if defer:
            self._lists(folder)
        else:
            self._prepare(folder, required=False if pending else None)
        log = self._dir(folder, "log")
        log.mkdir(exist_ok=True)
        token = uuid.uuid4().hex
        filename = f"{worker}_{datetime.now():%Y%m%d_%H%M%S}_{token[:8]}.log"
        record = {"id": token, "worker": worker, "model": model, "log": filename,
                  "state": "running", "stop_requested": False,
                  "auto_review": auto_review, "auto_apply": auto_apply}
        if settings is not None:
            record["allow_commands"] = allow_commands
        if auto_reason:
            record["auto_reason"] = auto_reason
        if fallback_of:
            record["fallback_of"] = fallback_of
        if after:
            record["waiting_for"] = after
        if defer:
            record["prepare_pending"] = True
        if review_of:
            source = self._task(review_of)
            record.update(review_of=review_of, review_revision=self._revision(source))
        with self._state_file(folder, RUN_LOCK).open("a") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Conflict(f"任务仍在结束运行：{name}") from None
            if settings is not None:
                write_json(self._state_file(folder, AGY_SETTINGS if worker == "agy" else CLAUDE_SETTINGS), settings)
            with self._file(log, filename).open("xb") as output:
                process = subprocess.Popen(
                    [sys.executable, "-B", str(KIT / "agentkit.py"), "_supervise",
                     str(self.config_path), name, token, str(lease.fileno())],
                    cwd=folder, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    start_new_session=True, pass_fds=(lease.fileno(),),
                )
                record["pid"] = process.pid
                # Keep the wrapper detached. Its lease, not a reused PID, determines liveness.
                threading.Thread(target=process.wait, daemon=True).start()
            write_json(self._state_file(folder, "run.json", create=True), record)
            extras = []
            if auto_reason:
                extras.append(auto_reason)
            if fallback_of:
                extras.append(f"fallback_of={fallback_of}")
            if settings is not None:
                extras.append(f"allow_commands={str(allow_commands).lower()}")
            if after:
                extras.append(f"after={after}")
            self.audit(name, "run", worker, model, f"pid={process.pid}", *extras)
            self._publish_status(folder, f"排队（等待 {after}）" if after else f"进行中（{WORKERS[worker]}）")
        return record

    def _queue_target(self, folder, after):
        if not isinstance(after, str) or not after:
            raise KitError("排队目标须为任务名")
        target = self._task(after)
        if target.name == folder.name:
            raise KitError("任务不能排在自己之后")
        seen, current = set(), target
        while current is not None and current.name not in seen:
            seen.add(current.name)
            record = self._record(current)
            following = record.get("waiting_for") if record.get("state") in ("running", "waiting") else None
            if following == folder.name:
                raise Conflict("排队会形成环")
            try:
                current = self._task(following) if isinstance(following, str) and following else None
            except (KitError, OSError):
                current = None
        return target.name

    def _queue_released(self, target):
        folders, matches, metadata = self._inventory()
        folder = self.tasks / target
        if folder not in folders:
            return "前序任务不存在"
        archive = self._read_archive(strict=False)
        if target in archive:
            return "前序任务已归档"
        status = self._overview(folder, matches, metadata, archive)["status"]
        if status == APPLIED:
            return "前序任务已写回"
        if status == FAILED:
            return "前序任务失败"
        return ""

    def _await_queue(self, folder, record):
        """排队等待：前序任务写回、归档、失败或不存在后放行。返回（是否停止，失败原因）。"""
        target = record["waiting_for"]
        with self.locked():
            record["state"] = "waiting"
            write_json(self._state_file(folder, "run.json", create=True), record)
            self._publish_status(folder, f"排队（等待 {target}）")
        while True:
            with self.locked():
                if self._record(folder).get("stop_requested"):
                    return True, ""
                try:
                    reason = self._queue_released(target)
                except (KitError, ValueError, OSError) as error:
                    reason = f"前序任务无法读取（{error}）"
                if reason:
                    record["queued_after"] = record.pop("waiting_for")
                    record["state"] = "running"
                    failure = ""
                    if record.get("prepare_pending"):
                        try:
                            self._prepare(folder, required=False)
                            record.pop("prepare_pending")
                        except (KitError, ValueError, OSError) as error:
                            failure = f"排队放行后建立基线失败：{error}"
                    write_json(self._state_file(folder, "run.json", create=True), record)
                    self.audit(folder.name, "queue", "released", target, reason, *([failure] if failure else []))
                    if not failure:
                        self._publish_status(folder, f"进行中（{WORKERS[record['worker']]}）")
                    return False, failure
            time.sleep(QUEUE_POLL)

    def _argv(self, folder, record):
        worker = record["worker"]
        prompt = self._template("prompt.txt", worker=WORKERS[worker], instructions=self.instructions,
                          guide=self.agents / "README.md", root=self.root, task_dir=folder)
        binary = self._executable(worker)
        if worker == "codex":
            reasoning = self.models()[worker]["reasoning"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", reasoning):
                raise KitError("Codex 推理强度配置无效")
            return [binary, "exec", "--skip-git-repo-check", "-m", record["model"], "-c",
                    f'model_reasoning_effort="{reasoning}"', "-s", "workspace-write",
                    "-C", str(folder), prompt]
        if worker == "claude":
            # --restricted：不读用户、项目和本地设置文件（执行者写不进来的权限只来自 --settings），去掉终端。
            return [binary, "-p", prompt, "--restricted", "--add-dir", str(self.root),
                    "--settings", str(self._state_file(folder, CLAUDE_SETTINGS)),
                    "--permission-mode", "dontAsk", "--tools", CLAUDE_TOOLS, "--strict-mcp-config",
                    "--no-session-persistence", "--model", record["model"]]
        return [binary, "-p", prompt, "--settings", str(self._state_file(folder, AGY_SETTINGS)),
                "--model", record["model"], "--print-timeout", "60m"]

    @staticmethod
    def _signature(path):
        try:
            info = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return None
        return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, digest)

    @staticmethod
    def _retry_timing(settings):
        wait_seconds = settings["retry_minutes"] * 60
        max_wait_seconds = settings["retry_hours"] * 3600
        env_interval = os.environ.get("AGENTKIT_TEST_RETRY_SECONDS")
        if env_interval:
            try:
                wait_seconds = max(0.05, float(env_interval))
            except ValueError:
                pass
        env_max = os.environ.get("AGENTKIT_TEST_MAX_WAIT_SECONDS")
        if env_max:
            try:
                max_wait_seconds = max(0.05, float(env_max))
            except ValueError:
                pass
        return wait_seconds, max_wait_seconds

    def _evaluate(self, folder, rc, stopped, before_summary):
        result, summary_line = "失败", ""
        try:
            summary = self._file(folder, "summary.md")
            after_summary = self._signature(summary)
            if after_summary is not None and after_summary != before_summary:
                lines = text_file(summary).splitlines()
                summary_line = lines[0] if lines else ""
                if rc == 0 and not stopped:
                    result = "完成"
        except (ValueError, OSError) as error:
            print(f"读取摘要失败：{error}", flush=True)
        reason = "已停止" if stopped else f"rc={rc}"
        if not stopped and result != "完成":
            try:
                if re.search(r"usage limit|quota|resource_exhausted|rate limit",
                             self._tail(folder), re.IGNORECASE):
                    reason = "额度用完"
            except (ValueError, OSError) as error:
                print(f"读取日志失败：{error}", flush=True)
            # 本次运行已写出首行为“完成”或“部分完成”的摘要，只在退出时碰上额度上限：
            # 交付已在，按完成处理，不换人、不重试，免得另一家把同一件事重做一遍。
            if reason == "额度用完" and summary_line.strip() in ("完成", "部分完成"):
                result, reason = "完成", QUOTA_AT_EXIT
        return result, reason, summary_line

    def supervise(self, name, token, lease_fd):
        os.set_inheritable(lease_fd, False)
        lease_released = False

        def release_lease():
            nonlocal lease_released
            if not lease_released:
                lease_released = True
                try:
                    fcntl.flock(lease_fd, fcntl.LOCK_UN)
                except OSError:
                    pass

        try:
            folder = checked_path(self.tasks, Path(task_name(name)), "dir")
            with self.locked():
                try:
                    record = self._record(folder)
                except ValueError:
                    self._publish_status(folder, "失败（运行记录损坏）")
                    return 1
                if record.get("id") != token or record.get("state") != "running":
                    return 1
            before_summary = None
            wait_started = None
            attempt = 0
            rc = 1
            stopped = bool(record.get("stop_requested"))
            can_fallback = False
            exit_code = 1
            if record.get("waiting_for") and not stopped:
                stopped, failure = self._await_queue(folder, record)
                if stopped or failure:
                    if failure:
                        print(failure, flush=True)
                    with self.locked():
                        exit_code = self._finish(folder, record, 1, stopped, before_summary)
                    return exit_code
            while True:
                attempt += 1
                rc = 1
                attempt_stream = None
                try:
                    if attempt > 1:
                        log_dir = self._dir(folder, "log")
                        log_dir.mkdir(exist_ok=True)
                        new_log = f"{record['worker']}_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}.log"
                        attempt_stream = self._file(log_dir, new_log).open("xb")
                        with self.locked():
                            stopped = bool(self._record(folder).get("stop_requested"))
                            if stopped:
                                exit_code = self._finish(folder, record, rc, True, before_summary)
                                break
                            record["log"] = new_log
                            record["state"] = "running"
                            record.pop("retry_at", None)
                            record["retries"] = attempt - 1
                            write_json(self._state_file(folder, "run.json", create=True), record)
                            self.audit(folder.name, "retry", record["worker"], f"attempt={attempt}")
                            self._publish_status(folder, f"进行中（{WORKERS[record['worker']]}）")
                    before_summary = self._signature(self._file(folder, "summary.md"))
                    if not stopped:
                        kwargs = {"cwd": folder, "stdin": subprocess.DEVNULL, "start_new_session": True,
                                  "env": self.worker_env(record["worker"])}
                        if attempt_stream is not None:
                            kwargs["stdout"] = attempt_stream
                            kwargs["stderr"] = subprocess.STDOUT
                        with subprocess.Popen(self._argv(folder, record), **kwargs) as child:
                            try:
                                while not stopped:
                                    try:
                                        child.wait(timeout=0.25)
                                        break
                                    except subprocess.TimeoutExpired:
                                        with self.locked():
                                            stopped = bool(self._record(folder).get("stop_requested"))
                            finally:
                                self._terminate(child)
                            rc = child.returncode
                except (OSError, KitError) as error:
                    if attempt_stream is not None:
                        attempt_stream.write(f"派发失败：{error}\n".encode("utf-8"))
                        attempt_stream.flush()
                    else:
                        print(f"派发失败：{error}", flush=True)
                finally:
                    if attempt_stream is not None:
                        attempt_stream.close()

                wait_seconds = 0
                with self.locked():
                    stopped = stopped or bool(self._record(folder).get("stop_requested"))
                    outcome, reason, summary_line = self._evaluate(folder, rc, stopped, before_summary)
                    settings = self._read_settings(strict=False)
                    can_fallback = (
                        outcome != "完成" and not stopped and reason == "额度用完"
                        and not record.get("review_of")
                        and settings["fallback"]
                        and not record.get("fallback_of")
                    )
                    can_wait = (
                        outcome != "完成" and not stopped and reason == "额度用完"
                        and not can_fallback
                        and settings["retry_hours"] > 0
                    )
                    if can_wait:
                        wait_seconds, max_wait_seconds = self._retry_timing(settings)
                        if wait_started is None:
                            wait_started = time.monotonic()
                        elapsed = time.monotonic() - wait_started
                        if elapsed + wait_seconds <= max_wait_seconds:
                            next_epoch = time.time() + wait_seconds
                            retry_at = stamp(next_epoch)
                            next_hhmm = datetime.fromtimestamp(next_epoch).strftime("%H:%M")
                            record["state"] = "waiting"
                            record["retry_at"] = retry_at
                            write_json(self._state_file(folder, "run.json", create=True), record)
                            self.audit(folder.name, record["worker"], "waiting", f"retry_at={retry_at}")
                            self._publish_status(folder, f"等待额度（{WORKERS[record['worker']]}，下次 {next_hhmm}）")
                        else:
                            can_wait = False
                    if not can_wait:
                        exit_code = self._finish(folder, record, rc, stopped, before_summary,
                                                 evaluated=(outcome, reason, summary_line))
                        break

                wake_at = time.monotonic() + wait_seconds
                while time.monotonic() < wake_at:
                    with self.locked():
                        stopped = bool(self._record(folder).get("stop_requested"))
                    if stopped:
                        with self.locked():
                            exit_code = self._finish(folder, record, rc, True, before_summary)
                        break
                    time.sleep(min(0.25, max(0.0, wake_at - time.monotonic())))
                if stopped:
                    break

            release_lease()
            self._post_finish(folder, record, exit_code, can_fallback)
            return exit_code
        finally:
            release_lease()

    @staticmethod
    def _terminate(child):
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            child.wait()
            return
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        # The group can still contain descendants after its leader has exited.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()

    def _finish(self, folder, record, rc, stopped, before_summary, evaluated=None):
        worker = record["worker"]
        if evaluated is None:
            result, reason, summary_line = self._evaluate(folder, rc, stopped, before_summary)
        else:
            result, reason, summary_line = evaluated
        try:
            out = self._dir(folder, "out")
            base = self._dir(folder, "base")
            if out.is_dir() or base.is_dir():
                _, removed = self._lists(folder)
                base.mkdir(exist_ok=True)
                with replace_text(self._file(folder, "changes.diff")) as stream:
                    stream.writelines(diff_tree(base, out, map(relative_path, removed)))
        except (KitError, OSError) as error:
            print(f"生成改动记录失败：{error}", flush=True)
            result = "失败"
        if result == "完成":
            status = f"完成（{worker}，{reason}）" if reason == QUOTA_AT_EXIT else f"完成（{worker}）"
        else:
            status = f"失败（{worker}，{reason}）"
        record.pop("retry_at", None)
        if result == "完成" and reason == QUOTA_AT_EXIT:
            record["quota_at_exit"] = True
        record.update({"state": "finished" if result == "完成" else "failed",
                       "returncode": rc, "stop_requested": stopped})
        write_json(self._state_file(folder, "run.json", create=True), record)
        self.audit(folder.name, worker, reason, summary_line, result)
        self._publish_status(folder, status)
        return 0 if result == "完成" else 1

    def _post_finish(self, folder, record, exit_code, can_fallback):
        name = folder.name
        if can_fallback:
            worker = record["worker"]
            other = self._partner(worker)
            try:
                with self.locked():
                    self.audit(name, "fallback", f"{worker}→{other}")
                    self._run(
                        self._task(name), other, None,
                        allow_commands=(other == "agy"),
                        auto_review=bool(record.get("auto_review", False)),
                        auto_apply=bool(record.get("auto_apply", False)),
                        fallback_of=worker,
                    )
            except (KitError, OSError, ValueError, TypeError, KeyError) as error:
                try:
                    with self.locked():
                        self.audit(name, "chain", "fallback", "failed", error)
                except (KitError, OSError):
                    pass
            return
        if exit_code != 0:
            return
        if not record.get("review_of") and record.get("auto_review"):
            try:
                self.review(name, auto_apply=bool(record.get("auto_apply", False)))
            except (KitError, OSError, ValueError, TypeError, KeyError) as error:
                try:
                    with self.locked():
                        self.audit(name, "chain", "review", "failed", error)
                except (KitError, OSError):
                    pass
        elif record.get("review_of") and record.get("auto_apply"):
            source_name = record["review_of"]
            try:
                with self.locked():
                    source = checked_path(self.tasks, Path(task_name(source_name)), "dir")
                    folders, matches, metadata = self._inventory()
                    if source not in folders:
                        self.audit(source_name, "chain", "apply", "skipped", f"找不到原任务：{source_name}")
                        return
                    row = self._overview(source, matches, metadata, self._read_archive())
                    review = row["review"]
                    if row["status"] != PASSED or review.get("verdict") != "通过" or review.get("stale"):
                        detail = "审查已过期" if review.get("stale") else (review.get("verdict") or row["status"])
                        self.audit(source_name, "chain", "apply", "skipped", f"状态为{row['status']}（{detail}）")
                        return
                    if not row["appliable"]:
                        self.audit(source_name, "chain", "apply", "skipped", "任务当前不可写回")
                        return
                self.apply(source_name, require_review=True)
            except (KitError, OSError, ValueError, TypeError, KeyError) as error:
                try:
                    with self.locked():
                        self.audit(source_name, "chain", "apply", "skipped", error)
                except (KitError, OSError):
                    pass

    def stop(self, name):
        with self.locked():
            folder = checked_path(self.tasks, Path(task_name(name)), "dir")
            record = self._record(folder)
            if record.get("state") not in ("running", "waiting") or not self._busy(folder):
                raise Conflict("当前无可停止的 agent-kit 运行")
            record["stop_requested"] = True
            write_json(self._state_file(folder, "run.json", create=True), record)
            self.audit(name, "stop", f"pid={record['pid']}")

    def _revision(self, folder):
        fingerprint = hashlib.sha256()
        out = self._dir(folder, "out")
        paths = [(item, self._file(folder, item)) for item in ("task.md", "summary.md",
                                                               "report.md", "files.txt", "remove.txt",
                                                               "changes.diff")]
        paths.append((".agentkit/run.json", self._state_file(folder, "run.json")))
        paths.extend(("out/" + rel.as_posix(), out / rel) for rel in tree_files(out))
        for label, path in paths:
            if path.is_file():
                info = path.stat()
                fingerprint.update(repr((label, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns)).encode("utf-8"))
        return fingerprint.hexdigest()

    def _review_map(self, folders, metadata):
        present = {folder.name for folder in folders}
        legacy_index = {}
        for folder in folders:
            identifier = folder.name.split("_", 1)[0]
            if "_" in folder.name and identifier.endswith("R"):
                legacy_index.setdefault(identifier[:-1], []).append(folder)
        matches = {}
        for folder in folders:
            name = folder.name
            meta = metadata[name]
            source = meta.get("review_of")
            if not source and name.endswith("R") and name[:-1] in present:
                source = name[:-1]
            if isinstance(source, str) and source in present:
                matches[source] = folder
        for folder in folders:
            name = folder.name
            possible = legacy_index.get(name.split("_", 1)[0], [])
            if name not in matches and len(possible) == 1 and possible[0] != folder:
                matches[name] = possible[0]
        return matches

    def _review_info(self, folder, reviewed, meta):
        if reviewed is None:
            return {"name": None, "verdict": "", "passed": False, "stale": False}
        lines = text_file(self._file(reviewed, "summary.md")).splitlines()
        verdict = lines[1].strip() if len(lines) > 1 else ""
        managed = self._state_dir(reviewed).exists()
        record = self._record(reviewed) if managed else {}
        raw = self._raw_status(reviewed) if not managed else ""
        finished = (self._succeeded(record) if managed else
                    not raw or raw.startswith(("完成", "已应用", APPLIED)))
        ready = (bool(verdict) and lines[0].strip() == "完成"
                 and finished)
        stale = False
        if ready:
            if "review_revision" in record:
                stale = (record.get("review_of") != folder.name
                         or record["review_revision"] != self._revision(folder))
            elif managed:
                # Pre-upgrade metadata was written before the supervisor finished the run.
                revision = meta.get("review_revision")
                stale = (not revision or revision != self._revision(folder)
                         or self._state_file(reviewed, "meta.json").stat().st_mtime_ns
                         >= self._state_file(reviewed, "run.json").stat().st_mtime_ns)
            elif self._record(folder):
                stale = (self._state_file(folder, "run.json").stat().st_mtime_ns
                         > self._file(reviewed, "summary.md").stat().st_mtime_ns)
        return {"name": reviewed.name, "verdict": verdict, "ready": ready, "stale": stale,
                "passed": ready and not stale and verdict in ("通过", PASSED)}

    def _display_text(self, folder, name):
        try:
            return text_file(self._file(folder, name))
        except (ValueError, OSError):
            return ""

    def _overview(self, folder, matches, metadata, archive_data=None):
        record = self._record(folder)
        managed = self._state_dir(folder).exists()
        raw = self._display_text(folder, "STATUS").strip()
        content = self._display_text(folder, "task.md")
        summary = self._display_text(folder, "summary.md").splitlines()
        finished = self._succeeded(record) if managed else raw.startswith("完成")
        failed = bool(record) and not finished if managed else raw.startswith((FAILED, "额度用完"))
        running = self._running(folder, raw)
        related = matches.get(folder.name)
        source_name = next((name for name, target in matches.items() if target == folder), None)
        try:
            review = self._review_info(folder, related, metadata[related.name] if related else {})
            review_running = bool(related and self._running(related))
        except (ValueError, OSError):
            review = self._review_info(folder, None, {})
            review_running = False
        if running:
            status = RUNNING
        elif self._applied(folder, raw):
            status = APPLIED
        elif failed:
            status = FAILED
        elif finished:
            decision = review
            if source_name:
                try:
                    decision = self._review_info(self.tasks / source_name, folder, metadata[folder.name])
                except (ValueError, OSError):
                    decision = {}
            if decision.get("passed"):
                status = PASSED
            elif decision.get("ready") and not decision["stale"]:
                status = CHANGES
            else:
                status = REVIEW
        else:
            status = UNSENT
        watched = [(folder, name) for name in ("task.md", "STATUS", "summary.md")]
        if related:
            watched.extend((related, name) for name in ("STATUS", "summary.md"))
        state_file = self._state_file(folder, "run.json")
        times = [state_file.stat().st_mtime] if state_file.is_file() else []
        for task, name in watched:
            try:
                times.append(self._file(task, name).stat().st_mtime)
            except (ValueError, OSError):
                pass
        instruction = folder / "task.md"
        has_task = not instruction.is_symlink() and instruction.is_file()
        files_list = folder / "files.txt"
        has_files = not files_list.is_symlink() and files_list.is_file()
        files = ([line.strip() for line in self._display_text(folder, "files.txt").splitlines()
                  if line.strip()][:MAX_STATUS_FILES] if has_files else [])
        appliable = (has_task and has_files
                     and status not in (RUNNING, APPLIED) and finished
                     and (not managed or self._state_file(folder, "base.json").is_file()))
        reviewable = (has_task and not running and not review_running
                      and status in (REVIEW, PASSED, CHANGES) and source_name is None)
        entry = (archive_data or {}).get(folder.name)
        archived = isinstance(entry, dict)
        archive_reason = str(entry.get("reason", "")) if archived else ""
        followup_of = metadata.get(folder.name, {}).get("followup_of")
        if not isinstance(followup_of, str):
            followup_of = None
        auto = {"review": bool(record.get("auto_review", False)),
                "apply": bool(record.get("auto_apply", False))}
        attention, attention_text = "", ""
        if not archived and source_name is None:
            if status == PASSED and appliable:
                attention = "apply"
                attention_text = f"审查通过（{review['name']}）"
            elif status == CHANGES:
                attention = "fix"
                review_lines = self._display_text(related, "summary.md").splitlines() if related else []
                point = next((line.strip() for line in review_lines[2:] if line.strip()), "")
                point = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", point)
                point = point or review.get("verdict") or CHANGES
                attention_text = f"结论：{point}"
            elif status == REVIEW and reviewable:
                attention = "review"
                attention_text = "原任务有更新，需重新审查" if review.get("stale") else "完成，尚未交叉审查"
            elif status == FAILED:
                attention = "failed"
                attention_text = raw or FAILED
        attention_text = re.sub(r"[\t\r\n]+", " ", attention_text).strip()[:80]
        return {"name": folder.name, "title": title_of(content, folder.name),
                "worker": self._worker(folder, content, raw), "status": status,
                "raw_status": raw, "updated": stamp(max(times, default=folder.stat().st_mtime)),
                "summary_line": summary[1][:80] if len(summary) > 1 else "",
                "review": review, "review_of": source_name, "followup_of": followup_of,
                "archived": archived, "archive_reason": archive_reason,
                "files": files, "attention": attention, "attention_text": attention_text,
                "auto": auto,
                "runnable": has_task and not running and status != APPLIED,
                "stoppable": running and record.get("state") in ("running", "waiting")
                and not record.get("stop_requested"),
                "appliable": appliable, "reviewable": reviewable}

    def _inventory(self):
        folders = list(self._task_folders())
        metadata = {}
        for folder in folders:
            try:
                metadata[folder.name] = self._meta(folder)
            except (KitError, ValueError, OSError):
                metadata[folder.name] = {}
        return folders, self._review_map(folders, metadata), metadata

    def status(self):
        with self.locked():
            folders, matches, metadata = self._inventory()
            archive_data = self._read_archive(strict=False)
            rows = []
            for folder in folders:
                try:
                    rows.append(self._overview(folder, matches, metadata, archive_data))
                except (KitError, ValueError, OSError) as error:
                    entry = archive_data.get(folder.name)
                    archived = isinstance(entry, dict)
                    archive_reason = str(entry.get("reason", "")) if archived else ""
                    raw_status = f"任务数据异常：{error}"
                    rows.append({"name": folder.name, "title": folder.name, "worker": "", "status": FAILED,
                                 "raw_status": raw_status, "updated": stamp(folder.stat().st_mtime),
                                 "summary_line": "", "review": {"name": None, "verdict": "", "ready": False,
                                                                "stale": False, "passed": False},
                                 "review_of": None, "followup_of": None,
                                 "archived": archived, "archive_reason": archive_reason,
                                 "files": [], "attention": "" if archived else "failed",
                                 "attention_text": "" if archived else re.sub(r"[\t\r\n]+", " ", raw_status).strip()[:80],
                                 "auto": {"review": False, "apply": False},
                                 "runnable": False, "stoppable": False,
                                 "appliable": False, "reviewable": False})
        return self._mark_conflicts(sorted(rows, key=lambda row: (row["updated"], row["name"]), reverse=True))

    @staticmethod
    def _mark_conflicts(rows):
        """未写回、未归档的任务之间，files.txt 有共同路径即互相标出。审查任务不参与。"""
        open_names = {row["name"] for row in rows if row.get("files") and not row.get("archived")
                      and row["status"] != APPLIED and not row.get("review_of")}
        owners = {}
        for row in rows:
            if row["name"] in open_names:
                for path in row["files"]:
                    owners.setdefault(path, []).append(row["name"])
        for row in rows:
            shared = {}
            if row["name"] in open_names:
                for path in row["files"]:
                    for other in owners.get(path, ()):
                        if other != row["name"]:
                            shared.setdefault(other, []).append(path)
            row["conflicts"] = [{"name": other, "files": paths[:10]} for other, paths in sorted(shared.items())]
        return rows

    def conflicts_of(self, name):
        row = next((row for row in self.status() if row["name"] == name), None)
        return row.get("conflicts", []) if row else []

    def inbox(self):
        rows = self.status()
        running = [{"name": row["name"], "worker": row["worker"],
                    "status": row["raw_status"] or row["status"], "updated": row["updated"]}
                   for row in rows if row["status"] == RUNNING]
        order = {key: index for index, key in enumerate(ATTENTION_ORDER)}
        pending = [row for row in rows if row["attention"] in order]
        pending.sort(key=lambda row: order[row["attention"]])
        items = [{"action": ATTENTION_ACTIONS[row["attention"]], "attention": row["attention"],
                  "name": row["name"], "text": row["attention_text"], "updated": row["updated"]}
                 for row in pending]
        by_name = {row["name"]: row for row in rows}
        seen = set()
        for row in rows:
            for item in row.get("conflicts", []):
                other = by_name.get(item["name"])
                pair = tuple(sorted((row["name"], item["name"])))
                if other is None or pair in seen or not {row["status"], other["status"]} & {UNSENT, RUNNING}:
                    continue
                seen.add(pair)
                items.append({"action": "冲突", "attention": "conflict", "name": pair[0],
                              "text": f"与 {pair[1]} 同改：{'、'.join(item['files'][:3])}",
                              "updated": row["updated"]})
        return {"running": running, "items": items}

    # ---- 任务链视图（只读）----

    @staticmethod
    def _process_table():
        try:
            result = subprocess.run(["/bin/ps", "-axo", "command="], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", errors="replace").splitlines()

    @staticmethod
    def _read_plain(path, limit=65536):
        """只读普通文件的末尾，打开时就拒绝符号链接，避免检查与打开之间被调包。"""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"不是普通文件：{path}")
            stream.seek(max(0, info.st_size - limit))
            return stream.read(limit), info

    def chains(self, processes=None):
        directory = checked_path(self.agents, Path("chains"))
        if directory.is_symlink() or not directory.is_dir():
            return []
        scripts = []
        for entry in directory.iterdir():
            try:
                info = entry.lstat()
            except OSError:
                continue
            if entry.suffix == ".sh" and stat.S_ISREG(info.st_mode) and info.st_size <= 65536:
                scripts.append((info.st_mtime, entry))
        scripts = [entry for _, entry in sorted(scripts, key=lambda item: (item[0], item[1].name), reverse=True)]
        scripts = scripts[:CHAIN_LIMIT]
        if processes is None:
            processes = self._process_table()
        rows = {row["name"]: row for row in self.status()}
        result = []
        for script in scripts:
            try:
                raw, _ = self._read_plain(script)
            except OSError:
                continue
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            title = next((line.lstrip("#").strip() for line in lines[1:6] if line.startswith("#")), script.stem)
            log_lines, updated = [], ""
            try:
                raw, info = self._read_plain(script.with_suffix(".log"))
                updated = stamp(info.st_mtime)
                log_lines = raw.decode("utf-8", errors="replace").splitlines()[-CHAIN_LOG_LINES:]
            except OSError:
                pass
            marker = "chains/" + script.name
            if processes is not None and any(str(script) in command or marker in command for command in processes):
                state = "running"
            elif any("结束" in line for line in log_lines):
                state = "ended"
            else:
                state = "stopped" if processes is not None else "unknown"
            found = []
            for name, row in rows.items():
                match = re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", text)
                if match:
                    found.append((match.start(), {
                        "name": name, "title": row["title"], "status": row["status"],
                        "worker": row["worker"], "raw_status": row["raw_status"],
                        "archived": row.get("archived", False)}))
            result.append({"name": script.name, "title": clean_text(title, 120), "state": state,
                           "started": stamp(script.lstat().st_mtime), "updated": updated,
                           "tasks": [item for _, item in sorted(found, key=lambda pair: pair[0])],
                           "log": log_lines})
        return result

    def _tail(self, folder):
        log = self._dir(folder, "log")
        name = self._record(folder).get("log")
        if name and re.fullmatch(r"(?:codex|agy)_[0-9_]+(?:[0-9a-f]{8})?\.log", name):
            path = self._file(log, name)
        else:
            candidates = ([] if not log.is_dir() else [
                p for p in log.glob("*.log") if not p.is_symlink() and p.is_file()
            ])
            path = max(candidates, key=lambda p: p.stat().st_mtime, default=None)
        if path is None or not path.is_file():
            return ""
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            return "\n".join(stream.read(65536).decode("utf-8", errors="replace").splitlines()[-150:])

    def _next_followup_name(self, name):
        prefix, sep, rest = name.partition("_")
        suffix = (sep + rest) if sep else ""
        for _ in range(100):
            prefix = _step_followup_prefix(prefix)
            candidate = task_name(prefix + suffix)
            task_path = self.tasks / candidate
            state_path = self.state / candidate
            if (not task_path.exists() and not task_path.is_symlink()
                    and not state_path.exists() and not state_path.is_symlink()):
                return candidate
        raise Conflict(f"无法为 {name} 生成可用接续编号")

    def detail(self, name):
        with self.locked():
            folder = checked_path(self.tasks, Path(task_name(name)), "dir")
            folders, matches, metadata = self._inventory()
            if folder not in folders:
                raise KitError(f"找不到任务：{name}")
            row = self._overview(folder, matches, metadata, self._read_archive(strict=False))
            labels = {"task": "task.md", "summary": "summary.md", "report": "report.md",
                      "diff": "changes.diff"}
            row.update({key: self._display_text(folder, value) for key, value in labels.items()})
            if name in matches:
                row["review_summary"] = self._display_text(matches[name], "summary.md")
                row["review_report"] = self._display_text(matches[name], "report.md")
            try:
                row["log"] = self._tail(folder)
            except (ValueError, OSError):
                row["log"] = ""
            if (row["status"] == CHANGES and row["review_of"] is None
                    and row["review"].get("ready") and not row["review"].get("stale")
                    and not row["review"].get("passed")):
                try:
                    row["next_fix_name"] = self._next_followup_name(folder.name)
                except (KitError, OSError):
                    row["next_fix_name"] = ""
            return row

    def review(self, name, model=None, *, auto_apply=False):
        if not isinstance(auto_apply, bool):
            raise KitError("auto_apply 须为布尔值")
        with self.locked():
            if model is not None:
                valid_model(model)
            source = self._task(name)
            folders, matches, metadata = self._inventory()
            row = self._overview(source, matches, metadata, self._read_archive(strict=False))
            if not row["reviewable"]:
                raise Conflict("须等原任务完成后再发起交叉审查")
            worker = self._partner(row["worker"])
            folder = matches.get(name)
            if folder is None:
                folder = self._new(name + "R", worker, title=row["title"], review=source)
            record = self._run(folder, worker, model, review_of=source.name,
                               auto_apply=auto_apply, _from_review=True)
            self.audit(name, "review", folder.name, worker)
            return {"name": folder.name, **record}

    def followup(self, name, run=False, auto_review=True):
        if not isinstance(run, bool) or not isinstance(auto_review, bool):
            raise KitError("run 与 auto_review 须为布尔值")
        with self.locked():
            folder = checked_path(self.tasks, Path(task_name(name)), "dir")
            folders, matches, metadata = self._inventory()
            if folder not in folders:
                raise KitError(f"找不到任务：{name}")
            row = self._overview(folder, matches, metadata, self._read_archive(strict=False))
            related = matches.get(name)
            if (row["review_of"] is not None or row["status"] != CHANGES
                    or not row["review"].get("ready") or row["review"].get("stale")
                    or row["review"].get("passed")
                    or self._running(folder) or self._applied(folder)
                    or related is None or self._running(related)):
                raise Conflict("没有待处理的审查意见")
            new_name = self._next_followup_name(name)
            worker = worker_key(row["worker"]) or "codex"
            files_src = folder / "files.txt"
            remove_src = folder / "remove.txt"
            has_files = files_src.exists() or files_src.is_symlink()
            has_remove = remove_src.exists() or remove_src.is_symlink()
            if has_files or has_remove:
                self._lists(folder)
            source_out = folder / "out"
            out_files = []
            if not source_out.is_symlink() and source_out.is_dir():
                stack = [Path()]
                while stack:
                    rel_dir = stack.pop()
                    current_dir = source_out / rel_dir
                    for entry in sorted(os.scandir(current_dir), key=lambda item: item.name):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISLNK(info.st_mode):
                            continue
                        rel = rel_dir / entry.name
                        safe_rel = relative_path(rel.as_posix())
                        if stat.S_ISDIR(info.st_mode):
                            stack.append(safe_rel)
                        elif stat.S_ISREG(info.st_mode):
                            if len(out_files) >= MAX_FOLLOWUP_FILES:
                                raise KitError(f"out/ 文件数量超过 {MAX_FOLLOWUP_FILES} 上限")
                            src_file = checked_path(source_out, safe_rel, "file")
                            out_files.append((safe_rel, src_file))
            review_lines = self._display_text(related, "summary.md").splitlines()[1:15]
            excerpt = "\n".join(review_lines).strip() or row["review"]["verdict"]
            instruction = self._template(
                "fix.md", name=new_name, source=name, review=related.name,
                worker=WORKERS[worker], source_dir=folder, review_dir=related, excerpt=excerpt,
            )
            target = checked_path(self.tasks, Path(new_name), "dir")
            if target.exists() or self._state_dir(target).exists():
                raise Conflict(f"任务已存在：{new_name}")
            meta_path = self._state_file(target, "meta.json")
            self.tasks.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".fix_", dir=self.tasks))
            write_text(self._file(staging, "task.md"), instruction)
            if has_files:
                shutil.copy2(self._file(folder, "files.txt"), self._file(staging, "files.txt"))
            if has_remove:
                shutil.copy2(self._file(folder, "remove.txt"), self._file(staging, "remove.txt"))
            if out_files:
                dest_out = self._dir(staging, "out")
                for safe_rel, src_file in out_files:
                    dst_file = checked_path(dest_out, safe_rel, "file")
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dst_file)
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            write_json(meta_path, {"worker": worker, "followup_of": name})
            staging.rename(target)
            self._archive(name, archived=True, reason=f"已由 {new_name} 接续")
            self.audit(name, "fix", new_name, worker)
            if run:
                self._run(target, worker, None, auto_review=auto_review)
            return {"name": new_name, "worker": worker, "dispatched": run}

    def apply(self, name, require_review=False):
        with self.locked():
            folder = self._task(name)
            if self._running(folder):
                raise Conflict("运行中的任务不能写回")
            if self._applied(folder):
                raise Conflict("任务已经写回")
            managed = self._state_dir(folder).exists()
            finished = (self._succeeded(self._record(folder)) if managed else
                        self._raw_status(folder).startswith("完成"))
            if not finished:
                raise Conflict("只有已完成的任务才能写回（未派发、进行中或失败的任务不能写回）")
            if not self._file(folder, "files.txt").is_file():
                raise KitError("无 files.txt")
            files, remove = self._lists(folder)
            snapshot = self._snapshot(folder, files, remove, required=True) if managed else None
            if require_review:
                _, matches, metadata = self._inventory()
                related = matches.get(name)
                try:
                    review = self._review_info(folder, related, metadata[related.name] if related else {})
                except (ValueError, OSError):
                    review = {"passed": False}
                if not review["passed"]:
                    raise Conflict("需要确认写回：尚无有效的通过结论")
            return self._apply(folder, files, remove, snapshot)

    def _apply(self, folder, files, remove, snapshot):
        base = self._dir(folder, "base")
        out = self._dir(folder, "out")
        removed = self._dir(folder, "removed")
        writes, moves, conflicts = [], [], []
        for value in files + remove:
            relative = relative_path(value)
            official = self._official(value)
            original = checked_path(base, relative, "file")
            exists = official.is_file()
            expected = snapshot["existed"][value] if snapshot is not None else original.is_file()
            recorded = snapshot["hashes"][value] if snapshot is not None else None
            if expected != original.is_file():
                conflicts.append(f"{value} 的基线副本缺失或异常")
            elif expected and recorded and file_hash(original) != recorded:
                conflicts.append(f"{value} 的基线副本已被篡改")
            elif expected and not official.is_file():
                conflicts.append(f"{value} 在派发后被移走")
            elif expected and (file_hash(official) != recorded if recorded
                               else not same_content(original, official)):
                conflicts.append(f"{value} 在派发后被改动")
            elif not expected and exists:
                conflicts.append(f"项目里已有新文件 {value}")
            if value in files:
                draft = checked_path(out, relative, "file")
                if draft.is_file() and not same_content(draft, official):
                    writes.append((relative, official, draft, original if exists else None))
            elif exists:
                target = checked_path(removed, relative, "file")
                if target.exists():
                    conflicts.append(f"removed/ 里已有 {value}")
                moves.append((official, target, original))
        if conflicts:
            raise Conflict("冲突，未写回：" + "；".join(conflicts))
        applied = self._applied_file(folder)
        applied.parent.mkdir(parents=True, exist_ok=True)
        self._commit(folder, writes, moves)
        write_text(applied, stamp() + "\n")
        self.audit(folder.name, "apply", f"{len(writes)} files", f"{len(moves)} removed")
        self._publish_status(folder, f"已应用（写回 {len(writes)} 个文件）")
        written = [str(rel) for rel, *_ in writes]
        removed = [str(source.relative_to(self.root)) for source, _, _ in moves]
        result = {"written": written, "removed": removed}
        if self.config.get("git_commit") is True:
            result["git"] = self._git_commit(folder, written + removed)
        return result

    def _git_commit(self, folder, paths):
        """写回后把本次写回的文件单独提交（配置 git_commit 为 true 时）。失败只记审计，不影响写回。"""
        if not paths:
            return "无改动，未提交"
        if not (self.root / ".git").exists():
            return "项目不是 git 仓库，未提交"
        title = self._display_text(folder, "task.md")
        message = f"写回 {folder.name}：{title_of(title, folder.name)}" if title else f"写回 {folder.name}"
        git = ["git", "-C", str(self.root)]
        try:
            subprocess.run([*git, "add", "-A", "--", *paths], check=True, capture_output=True, text=True)
            done = subprocess.run([*git, "commit", "-q", "-m", message, "--", *paths],
                                  capture_output=True, text=True)
            if done.returncode != 0:
                raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
            head = subprocess.run([*git, "rev-parse", "--short", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as error:
            detail = clean_text(getattr(error, "stderr", "") or str(error), 200)
            self.audit(folder.name, "git", "失败", detail)
            return f"git 提交失败：{detail}"
        self.audit(folder.name, "git", head)
        return f"已提交 {head}"

    def _commit(self, folder, writes, moves):
        if not writes and not moves:
            return
        staging_root = checked_path(self.agents, Path(".agentkit"), "dir")
        staging_root.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="apply_", dir=staging_root))
        device = staging.stat().st_dev
        prepared = []
        for relative, official, draft, original in writes:
            official.parent.mkdir(parents=True, exist_ok=True)
            if official.parent.stat().st_dev != device:
                raise KitError("正式位置和写回暂存目录须在同一文件系统")
            staged = staging / "out" / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(draft, staged)
            backup = None
            if original is not None:
                backup = staging / "base" / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original, backup)
            prepared.append((official, staged, backup))
        for source, target, _ in moves:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.parent.stat().st_dev != source.stat().st_dev:
                raise KitError("移出文件与 removed/ 须在同一文件系统")
        for official, _, backup in prepared:
            checked_path(self.root, official.relative_to(self.root), "file")
            if (backup and not same_content(official, backup)) or (not backup and official.exists()):
                raise Conflict(f"暂存期间有新改动，未写回：{official.relative_to(self.root)}")
        for source, target, original in moves:
            checked_path(self.root, source.relative_to(self.root), "file")
            checked_path(folder, target.relative_to(folder), "file")
            if not same_content(source, original) or target.exists():
                raise Conflict(f"暂存期间有新改动，未移出：{source.relative_to(self.root)}")
        committed = []
        try:
            for official, staged, backup in prepared:
                os.replace(staged, official)
                committed.append((backup, official) if backup else (official, staged))
            for source, target, _ in moves:
                os.rename(source, target)
                committed.append((target, source))
        except OSError as error:
            rollback_errors = []
            for source, target in reversed(committed):
                try:
                    os.replace(source, target)
                except OSError as failed:
                    rollback_errors.append(str(failed))
            if rollback_errors:
                raise KitError(f"写回失败且有文件未恢复，暂存位置 {staging}："
                               + "；".join(rollback_errors)) from error
            raise KitError(f"写回中断，已恢复已写入文件：{error}") from error

    def usage(self):
        """两家执行者的剩余额度。agy 取自 `agy usage`，Codex 取自本机最近一次会话记录；60 秒内复用结果。"""
        cached = getattr(self, "_usage_cache", None)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        try:
            result = subprocess.run([self._executable("agy"), "usage"], cwd=self.root,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.audit("-", "usage", "failed")
            raise KitError(f"无法读取 agy usage：{error}") from error
        self.audit("-", "usage", f"rc={result.returncode}")
        output = result.stdout[-65536:].decode("utf-8", errors="replace")
        try:
            codex = codex_rate_limits(self.config.get("codex_home"))
        except (OSError, ValueError):
            codex = None
        payload = {"output": output, "returncode": result.returncode,
                   "agy": parse_agy_usage(output), "codex": codex,
                   "checked_at": datetime.now().isoformat(timespec="seconds")}
        self._usage_cache = (time.monotonic(), payload)
        return payload


def parse_agy_usage(text):
    """把 `agy usage` 的制表符输出整理为 [{name, five_hour, weekly}]，各窗口含剩余百分比与重置时间。"""
    groups = {}
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) < 3:
            continue
        match = re.fullmatch(r"(\d+(?:\.\d+)?)%", parts[2])
        label = parts[1].lower()
        window = "weekly" if "week" in label else "five_hour" if ("five" in label or "5" in label) else None
        if not match or not window:
            continue
        groups.setdefault(parts[0], {})[window] = {
            "remaining": float(match.group(1)), "resets_at": parts[3] if len(parts) > 3 else ""}
    return [{"name": name, **windows} for name, windows in groups.items()]


def _find_key(value, key):
    if isinstance(value, dict):
        if key in value:
            return value[key]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    for item in values:
        found = _find_key(item, key)
        if found is not None:
            return found
    return None


def codex_rate_limits(home=None):
    """读取本机 Codex 会话记录里最近一次的额度快照；没有记录时返回 None。只读，不联网。"""
    base = Path(home or Path.home() / ".codex").expanduser() / "sessions"
    if not base.is_dir():
        return None
    candidates = []
    for year in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)[:2]:
        for month in sorted((p for p in year.iterdir() if p.is_dir()), reverse=True)[:2]:
            for day in sorted((p for p in month.iterdir() if p.is_dir()), reverse=True)[:3]:
                candidates.extend(day.glob("rollout-*.jsonl"))
        if candidates:
            break
    # 撞额度上限的会话不带额度快照，往回多找几个，取最近一次有效记录。
    for path in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[:40]:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 400_000))
            tail = stream.read()
        for raw in reversed(tail.splitlines()):
            if b'"rate_limits"' not in raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            limits = _find_key(event, "rate_limits")
            if not isinstance(limits, dict):
                continue
            windows = {}
            for item in (limits.get("primary"), limits.get("secondary")):
                if not isinstance(item, dict) or not isinstance(item.get("used_percent"), (int, float)):
                    continue
                minutes = item.get("window_minutes")
                key = "five_hour" if isinstance(minutes, (int, float)) and minutes <= 600 else "weekly"
                resets = item.get("resets_at")
                windows[key] = {"remaining": round(max(0.0, 100.0 - float(item["used_percent"])), 1),
                                "resets_at": (datetime.fromtimestamp(resets).isoformat(timespec="minutes")
                                              if isinstance(resets, (int, float)) else "")}
            if windows:
                stamp_text = event.get("timestamp") if isinstance(event, dict) else None
                return {**windows, "as_of": stamp_text or datetime.fromtimestamp(
                    path.stat().st_mtime).isoformat(timespec="minutes")}
    return None


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 5 and argv[0] == "_supervise":
        _, config, name, token, lease = argv
        return AgentKit(config).supervise(name, token, int(lease))

    parser = argparse.ArgumentParser(description="三方协作任务工具包")
    parser.add_argument("--project", metavar="目录", help="从指定项目目录读取 agentkit.json")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init", help="初始化项目").add_argument("directory")
    commands.add_parser("use", help="记住默认项目，之后在任意目录都能直接运行").add_argument("directory")
    prompts = commands.add_parser("prompts", help="把主脑说明写进 AGENTS.md、CLAUDE.md、GEMINI.md，任意工具打开即知")
    prompts.add_argument("--remove", action="store_true", help="移除协作台写入的说明块")
    brain = commands.add_parser("brain", help="让某个模型当主脑，在项目根目录拉起对话")
    brain.add_argument("agent", choices=WORKERS)
    brain.add_argument("--model", help="主脑使用的模型")
    brain.add_argument("--print", action="store_true", dest="print_only", help="只打印主脑说明，可贴进已开着的对话")
    new = commands.add_parser("new", help="新建任务")
    new.add_argument("name")
    new.add_argument("--worker", required=True, choices=WORKERS)
    new.add_argument("--files", default="", help="逗号分隔的项目相对路径")
    new.add_argument("--title", default="")
    new.add_argument("--body", default="")
    for command in ("run", "review"):
        operation = commands.add_parser(command, help="后台派发" if command == "run" else "派发交叉审查")
        operation.add_argument("name")
        operation.add_argument("--model")
        if command == "run":
            operation.add_argument("--worker", choices=(*WORKERS, "auto"))
            operation.add_argument("--allow-commands", action="store_true", help="允许 Antigravity 在沙箱内执行命令")
            operation.add_argument("--auto-review", action="store_true", help="完成后自动发起交叉审查")
            operation.add_argument("--auto-apply", action="store_true", help="审查结论为“通过”时自动写回")
            operation.add_argument("--after", metavar="任务", help="排在该任务写回、归档或失败之后再开始")
    commands.add_parser("apply", help="审核后写回").add_argument("name")
    commands.add_parser("status", help="查看状态")
    commands.add_parser("quota", help="查看各执行者剩余额度与重置时间")
    inbox_cmd = commands.add_parser("inbox", help="查看待处理事项摘要")
    inbox_cmd.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    archive_cmd = commands.add_parser("archive", help="归档或取消归档任务")
    archive_cmd.add_argument("name")
    archive_cmd.add_argument("--undo", action="store_true", help="取消归档")
    archive_cmd.add_argument("--reason", default="手动归档", help="归档理由")
    fix_cmd = commands.add_parser("fix", help="按审查意见创建修复任务")
    fix_cmd.add_argument("name")
    fix_cmd.add_argument("--run", action="store_true", help="创建后立即派发")
    fix_cmd.add_argument("--no-auto-review", action="store_false", dest="auto_review", default=True,
                         help="立即派发时不开启完成后自动交叉审查")
    commands.add_parser("stop", help="停止派发").add_argument("name")
    commands.add_parser("watch", help="不开界面，任务完成、失败或等待额度时发系统通知")
    ui = commands.add_parser("ui", help="打开本机界面")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-open", action="store_true", help="只打印访问地址")
    args = parser.parse_args(argv)
    kit = None
    try:
        if args.action == "init":
            kit = init_project(args.directory)
            print(kit.config_path)
            return 0
        if args.action == "use":
            print(f"默认项目：{use_project(args.directory)}")
            return 0
        kit = AgentKit.discover(args.project)
        if args.action == "brain":
            if args.print_only:
                print(kit.brain_brief(args.agent))
                return 0
            argv = kit.brain_argv(args.agent, args.model)
            env = kit.worker_env(args.agent)
            kit.audit("-", "brain", args.agent, args.model or "默认模型")
            os.chdir(kit.root)
            os.execvpe(argv[0], argv, env)
        if args.action == "prompts":
            for name, state in kit.sync_prompts(remove=args.remove):
                print(f"{name}\t{state}")
            return 0
        if args.action == "new":
            files = [item.strip() for item in args.files.split(",") if item.strip()] if args.files else ()
            print(kit.new(args.name, args.worker, files, args.title, args.body))
            for item in kit.conflicts_of(args.name):
                print(f"注意：与 {item['name']} 同改 {'、'.join(item['files'])}")
        elif args.action == "run":
            record = kit.run(args.name, args.worker, args.model, allow_commands=args.allow_commands,
                             auto_review=args.auto_review, auto_apply=args.auto_apply, after=args.after)
            queued = f"，排在 {args.after} 之后" if args.after else ""
            print(f"{args.name} 已派发{queued}，PID {record['pid']}")
        elif args.action == "review":
            review = kit.review(args.name, args.model)
            print(f"{review['name']} 已派发，PID {review['pid']}")
        elif args.action == "apply":
            result = kit.apply(args.name)
            for path in result["written"]:
                print(f"写回 {path}")
            for path in result["removed"]:
                print(f"移出 {path}（保存到 removed/）")
            print("已写回")
            if "git" in result:
                print(result["git"])
        elif args.action == "quota":
            print(json.dumps(kit._probe_quotas(), ensure_ascii=False, indent=1))
        elif args.action == "stop":
            kit.stop(args.name)
            print("已请求停止")
        elif args.action == "status":
            for task in kit.status():
                worker = WORKERS.get(task["worker"])
                print(task["name"], task["title"], worker or "-", task["status"], task["updated"],
                      task["summary_line"] if worker else task["raw_status"], sep="\t")
        elif args.action == "inbox":
            payload = kit.inbox()
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(format_inbox(payload))
        elif args.action == "archive":
            kit.archive(args.name, archived=not args.undo, reason=args.reason)
            print(f"{args.name} 已取消归档" if args.undo else f"{args.name} 已归档")
        elif args.action == "fix":
            result = kit.followup(args.name, run=args.run, auto_review=args.auto_review)
            suffix = "并已派发" if result["dispatched"] else ""
            print(f"{result['name']} 已创建{suffix}（{WORKERS[result['worker']]}）")
        elif args.action == "watch":
            notifier = Notifier(kit)
            print(f"开始监视，每 {NOTIFY_INTERVAL} 秒检查一次（Ctrl-C 退出）", flush=True)
            try:
                while True:
                    for event in notifier.poll():
                        print(event["at"], event["title"], event["body"], sep="\t", flush=True)
                    time.sleep(NOTIFY_INTERVAL)
            except KeyboardInterrupt:
                pass
        elif args.action == "ui":
            from agentkit_ui import serve
            serve(kit, args.port, not args.no_open)
    except (KitError, OSError, TypeError, KeyError, ValueError) as error:
        if kit is not None:
            try:
                kit.audit(getattr(args, "name", "-"), args.action, "failed", error)
            except (KitError, OSError):
                pass
        print(f"agentkit：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
