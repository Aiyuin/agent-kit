"""Loopback HTTP interface for the fixed operations in agentkit."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import secrets
import sys
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser

from agentkit import (Conflict, DEFAULT_SETTINGS, KIT, KitError, NOTIFY_INTERVAL, Notifier, RUNNING,
                      STATES, WORKERS)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, kit, port):
        self.kit = kit
        self.notifier = Notifier(kit)
        self.token = secrets.token_urlsafe(32)
        self.page = (KIT / "ui.html").read_text(encoding="utf-8")
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.hosts = {self.host, f"localhost:{self.server_address[1]}"}
        self.origin = f"http://{self.host}"
        self.url = f"{self.origin}/#token={self.token}"


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentKit"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _header(self, name):
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else ""

    def _reply(self, code, data, media="application/json; charset=utf-8", nonce=None):
        body = (json.dumps(data, ensure_ascii=False) if media.startswith("application/json")
                else data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        policy = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        if nonce:
            policy += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'"
        self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self, mutation=False):
        host = self._header("Host")
        if host not in self.server.hosts:
            self._reply(403, {"error": "Host 无效"})
            return False
        token = self._header("X-AgentKit-Token")
        if not hmac.compare_digest(token.encode("utf-8"), self.server.token.encode("ascii")):
            self._reply(403, {"error": "口令无效，请通过启动时显示的地址访问"})
            return False
        if mutation and self._header("Origin") != f"http://{host}":
            self._reply(403, {"error": "Origin 无效"})
            return False
        return True

    def _request(self, operation, name, call, log_failure=True):
        try:
            result = call()
        except Conflict as error:
            self._failure(operation, name, 409, error, log_failure)
        except (KitError, ValueError, TypeError, KeyError) as error:
            self._failure(operation, name, 400, error, log_failure)
        except OSError as error:
            self._failure(operation, name, 500, error, log_failure)
        else:
            self._reply(200, result)

    def _failure(self, operation, name, code, error, log_failure=True):
        if log_failure:
            try:
                self.server.kit.audit(name, operation, f"error={code}", error)
            except (KitError, OSError):
                pass
        self._reply(code, {"error": str(error)})

    def do_GET(self):
        if self._header("Host") not in self.server.hosts:
            self._reply(403, {"error": "Host 无效"})
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/":
            nonce = secrets.token_urlsafe(18)
            self._reply(200, self.server.page.replace("{{CSP_NONCE}}", nonce),
                        "text/html; charset=utf-8", nonce)
            return
        if not self._authorized():
            return
        kit = self.server.kit
        if parsed.path == "/api/status":
            def status():
                rows = kit.status()
                return {"tasks": rows, "running": sum(row["status"] == RUNNING for row in rows),
                        "project": kit.root.name,
                        "models": kit.models(), "workers": WORKERS, "states": STATES}

            self._request("status", "-", status, log_failure=False)
        elif parsed.path == "/api/detail":
            params = parse_qs(parsed.query, keep_blank_values=True)
            name = params.get("name", [""])[0]
            self._request("detail", name, lambda: kit.detail(name), log_failure=False)
        elif parsed.path == "/api/settings":
            self._request("settings", "-", kit.get_settings, log_failure=False)
        elif parsed.path == "/api/events":
            params = parse_qs(parsed.query, keep_blank_values=True)

            def events():
                raw = params.get("after", ["0"])[0]
                if not raw.isdigit() or len(raw) > 12:
                    raise KitError("after 须为非负整数")
                notifier = getattr(self.server, "notifier", None)
                return notifier.since(int(raw)) if notifier else {"events": [], "last": 0}

            self._request("events", "-", events, log_failure=False)
        elif parsed.path == "/api/chains":
            def chains():
                rows = kit.chains()
                return {"chains": rows, "running": sum(row["state"] == "running" for row in rows)}

            self._request("chains", "-", chains, log_failure=False)
        else:
            self._reply(404, {"error": "没有此操作"})

    def _body(self):
        try:
            length = int(self._header("Content-Length"))
        except ValueError:
            raise KitError("需要 Content-Length") from None
        if not 0 < length <= 262144 or self.headers.get("Transfer-Encoding"):
            raise KitError("请求体大小或编码无效")
        if self._header("Content-Type").split(";", 1)[0].strip() != "application/json":
            raise KitError("需要 JSON 请求")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise KitError("需要 JSON 对象")
        return body

    def do_POST(self):
        if not self._authorized(mutation=True):
            return
        kit = self.server.kit
        operations = {
            "/api/new": ("new", {"name", "title", "worker", "body", "files"}),
            "/api/run": ("run", {"name", "worker", "model", "allow_commands", "auto_review", "auto_apply", "after"}),
            "/api/review": ("review", {"name"}),
            "/api/apply": ("apply", {"name", "confirmed"}),
            "/api/stop": ("stop", {"name"}),
            "/api/usage": ("usage", set()),
            "/api/archive": ("archive", {"name", "archived"}),
            "/api/fix": ("fix", {"name", "run", "auto_review"}),
            "/api/settings": ("settings", set(DEFAULT_SETTINGS)),
        }
        if self.path not in operations:
            self._reply(404, {"error": "没有此操作"})
            return
        action, keys = operations[self.path]
        try:
            values = self._body()
            if set(values) - keys:
                raise KitError("包含未定义的请求字段")
            name = values.get("name", "")
        except (KitError, ValueError) as error:
            self._failure(action, "-", 400, error)
            return

        def operate():
            if action == "new":
                folder = kit.new(name, values.get("worker"), values.get("files", []),
                                 values.get("title", ""), values.get("body", ""))
                return {"name": folder.name, "warnings": kit.conflicts_of(folder.name)}
            if action == "run":
                worker = values.get("worker")
                model = values.get("model")
                allow_commands = values.get("allow_commands", False)
                auto_review = values.get("auto_review", False)
                auto_apply = values.get("auto_apply", False)
                if not all(isinstance(flag, bool) for flag in (allow_commands, auto_review, auto_apply)):
                    raise KitError("布尔选项须为布尔值")
                after = values.get("after")
                if after is not None and (not isinstance(after, str) or not after):
                    raise KitError("after 须为任务名")
                if worker == "auto":
                    if model not in (None, ""):
                        raise KitError("执行者为自动时不能指定模型")
                    model = None
                else:
                    worker_models = kit.models().get(worker, {})
                    models = [worker_models.get(key) for key in ("default", "light")]
                    if worker not in WORKERS or model is None or model not in models:
                        raise KitError("执行者或模型不在可用选项中")
                return kit.run(name, worker, model, allow_commands=allow_commands,
                               auto_review=auto_review, auto_apply=auto_apply, after=after)
            if action == "review":
                return kit.review(name)
            if action == "apply":
                confirmed = values.get("confirmed", False)
                if not isinstance(confirmed, bool):
                    raise KitError("confirmed 须为布尔值")
                return kit.apply(name, require_review=not confirmed)
            if action == "stop":
                kit.stop(name)
                return {"requested": True}
            if action == "archive":
                if "archived" not in values or not isinstance(values["archived"], bool):
                    raise KitError("archived 须为布尔值")
                return kit.archive(name, archived=values["archived"])
            if action == "fix":
                run_now = values.get("run", False)
                auto_review = values.get("auto_review", True)
                if not isinstance(run_now, bool) or not isinstance(auto_review, bool):
                    raise KitError("run 与 auto_review 须为布尔值")
                return kit.followup(name, run=run_now, auto_review=auto_review)
            if action == "settings":
                return kit.save_settings(values)
            return kit.usage()

        audit_name = name if isinstance(name, str) and name else "-"
        self._request(action, audit_name, operate)


def serve(kit, port, open_browser=True):
    with LocalServer(kit, port) as server:
        kit.audit("-", "ui", server.origin)
        stop = threading.Event()

        def watch():
            while not stop.wait(0 if server.notifier.previous is None else NOTIFY_INTERVAL):
                try:
                    server.notifier.poll()
                except Exception as error:  # 通知失败不能拖垮界面
                    print(f"通知检查失败：{error}", file=sys.stderr, flush=True)

        threading.Thread(target=watch, name="agentkit-notify", daemon=True).start()
        print(f"任务界面 {server.url}", flush=True)
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
