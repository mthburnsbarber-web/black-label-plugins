#!/usr/bin/env python3
"""MCP entry point: run the hidden browser on the always-on executor host, else on this Mac.

On this Mac (the default mode) the launcher asks the executor host over SSH whether it can run the
browser (BatchMode, 3 second connect timeout). When it can, this exact server tree is copied there
once (content-addressed), the server runs there over SSH stdio, and this process relays JSON-RPC, so
every headless browser of the session lives on that host. When it cannot, this process becomes the
local server, exactly as before. A connection lost mid-session continues on this Mac.

What stays on this Mac, and why:
- browser_text_code reads this Mac's Messages database.
- browser_session and every saved account or named profile. Their sign-in stores live here behind a
  single-writer kernel lease; copying them would leave two diverging cookie stores and break the
  exact-reference guarantees. A session that reopens one switches to this Mac for the rest of the
  connection, and a launch with BL_BROWSER_SESSION_REF or BL_BROWSER_PROFILE starts here.
File paths keep meaning paths on this Mac: browser_capture lands at the path asked for,
browser_choose_file uploads the file first, and downloads are copied back.

Configuration (nothing configured = always local, no SSH attempt):
  ~/.blacklabel/isolated-browser/remote.json   {"host": "<ssh host>"} names the executor host
  BL_BROWSER_REMOTE_HOST=<host>   overrides that file; off or empty = local
  BL_BROWSER_LOCAL=1              always run on this Mac
  BL_BROWSER_REMOTE_SSH=<path>    SSH client (default: /usr/bin/ssh)
The host must already accept key-based SSH (BatchMode) and hold the runtime under
~/.blacklabel/remote-browser/runtime (with a READY marker written after a verified engine launch)
plus ~/.blacklabel/isolated-browser/runtime.json.

On the executor host this file runs as `launch.py --remote-shim`: it wraps server.py and adds the
bl-remote/* file transfer methods on the same stdio stream.
"""

import base64
import datetime as dt
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
SERVER = SERVER_DIR / "server.py"
REMOTE_BASE = ".blacklabel/remote-browser"
CODE_SUFFIXES = (".py", ".mjs", ".js", ".json")
PASS_ENV = (
    "CODEX_THREAD_ID",
    "BL_BROWSER_SESSION",
    "BL_BROWSER_PRODUCT",
    "BL_BROWSER_IDLE_FREEZE_SECONDS",
    "BL_BROWSER_IDLE_EXIT_SECONDS",
)
LOCAL_ONLY_TOOLS = ("browser_text_code", "browser_session")
MAX_TRANSFER = 100 * 1024 * 1024
LOG = Path.home() / ".blacklabel/isolated-browser/launch.log"
CONFIG = Path.home() / ".blacklabel/isolated-browser/remote.json"


def configured_host():
    if "BL_BROWSER_REMOTE_HOST" in os.environ:
        return os.environ["BL_BROWSER_REMOTE_HOST"].strip()
    try:
        host = json.loads(CONFIG.read_text()).get("host", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return host.strip() if isinstance(host, str) else ""


def log(message):
    """Routing decisions only. Never arguments, page content, cookies or credentials."""
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            os.replace(LOG, LOG.with_suffix(".log.1"))
        with LOG.open("a") as stream:
            stream.write(
                dt.datetime.now().isoformat(timespec="seconds") + " pid=" + str(os.getpid()) + " " + message + "\n"
            )
    except OSError:
        pass


def run_local(reason):
    log("local: " + reason)
    os.execv(sys.executable, [sys.executable, "-B", str(SERVER)])


# ---------------------------------------------------------------- executor host side


class Files:
    """The file transfers of one session on the executor host. No path outside its own folders is read or removed."""

    def __init__(self, home, base, work, server_pid):
        self.home, self.base, self.work, self.server_pid = home, base, work, server_pid

    def inside(self, path, root):
        resolved = Path(path).resolve()
        if resolved != root.resolve() and root.resolve() not in resolved.parents:
            raise ValueError("REMOTE_PATH_DENIED")
        return resolved

    def new_folder(self, kind):
        directory = self.work / (kind + uuid.uuid4().hex)
        directory.mkdir(mode=0o700)
        return directory

    def handle(self, method, params):
        kind, _, name = method.partition("/")
        action = getattr(self, "do_" + name, None) if kind == "bl-remote" else None
        if action is None:
            raise ValueError("REMOTE_METHOD_UNKNOWN")
        return action(params)

    def do_tempdir(self, params):
        return {"dir": str(self.new_folder("t-"))}

    def do_take(self, params):
        path = self.inside(params["path"], self.work)
        data = path.read_bytes() if path.is_file() else None
        shutil.rmtree(path.parent, ignore_errors=True)
        if data is None:
            raise ValueError("REMOTE_FILE_MISSING")
        return {"data": base64.b64encode(data).decode()}

    def do_clean(self, params):
        directory = self.inside(params["dir"], self.work)
        if directory != self.work.resolve():
            shutil.rmtree(directory, ignore_errors=True)
        return {}

    def do_fetch(self, params):
        path = self.inside(params["path"], self.home / ".blacklabel/isolated-browser")
        if not path.is_file() or path.stat().st_size > MAX_TRANSFER:
            raise ValueError("REMOTE_FILE_UNAVAILABLE")
        return {"data": base64.b64encode(path.read_bytes()).decode()}

    def do_put(self, params):
        path = self.new_folder("u-") / (Path(str(params["name"])).name or "upload")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(base64.b64decode(params["data"]))
        return {"path": str(path)}

    def do_info(self, params):
        return {
            "host": os.uname().nodename,
            "home": str(self.home),
            "pid": os.getpid(),
            "server_pid": self.server_pid,
            "webkit": (self.base / "runtime/WEBKIT_READY").is_file(),
        }


def remote_shim():
    """Relay stdio to server.py; answer bl-remote/* file requests inside a private work directory."""
    home = Path.home()
    base = home / REMOTE_BASE
    work = base / "work" / (str(os.getpid()) + "-" + uuid.uuid4().hex[:8])
    work.mkdir(parents=True, mode=0o700)
    prune(base)
    child = subprocess.Popen(
        [sys.executable, "-B", str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    out_lock = threading.Lock()

    def emit(data):
        with out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def pump():
        for raw in child.stdout:
            emit(raw)

    relay = threading.Thread(target=pump, daemon=True)
    relay.start()

    files = Files(home, base, work, child.pid)

    try:
        for raw in sys.stdin.buffer:
            message = None
            if b'"bl-remote/' in raw:
                try:
                    message = json.loads(raw)
                except ValueError:
                    message = None
            if (
                isinstance(message, dict)
                and str(message.get("method", "")).startswith("bl-remote/")
                and "id" in message
            ):
                try:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": files.handle(message["method"], message.get("params") or {}),
                    }
                except Exception as exc:  # Paths only; never file contents.
                    reply = {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32000, "message": str(exc)[:300]},
                    }
                emit((json.dumps(reply) + "\n").encode())
                continue
            try:
                child.stdin.write(raw)
                child.stdin.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        try:
            child.wait(timeout=20)  # server.py closes its worker and engine on EOF.
        except subprocess.TimeoutExpired:
            pass
        relay.join(timeout=2)
        shutil.rmtree(work, ignore_errors=True)


def prune(base):
    """Drop code trees unused for 30 days and work directories left by a lost connection."""
    now = time.time()
    for marker in (base / "plugin").glob("*/.complete"):
        try:
            if now - marker.stat().st_mtime > 30 * 86400:
                shutil.rmtree(marker.parent, ignore_errors=True)
        except OSError:
            pass
    for directory in (base / "work").glob("*"):
        pid = directory.name.split("-")[0]
        try:
            if pid.isdigit() and int(pid) != os.getpid():
                os.kill(int(pid), 0)
        except ProcessLookupError:
            shutil.rmtree(directory, ignore_errors=True)
        except (OSError, ValueError):
            pass


# ---------------------------------------------------------------- this Mac


def code_files():
    return sorted(
        path
        for path in SERVER_DIR.iterdir()
        if path.is_file() and path.suffix in CODE_SUFFIXES and not path.name.startswith(".")
    )


def code_digest(files):
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:20]


# Browser sessions share their own SSH connection to the host. Each one holds a session open for as long as
# its Claude session lives, and sshd admits only MaxSessions (default 10) per connection: on the user's
# shared ControlPath a dozen browsers left every other `ssh <host>` refused and reconnecting slowly.
BROWSER_CONTROL_PATH = "~/.ssh/cm-blbrowser-%C"


def ssh_argv(host, command, connect_timeout=3):
    ssh = os.environ.get("BL_BROWSER_REMOTE_SSH") or "/usr/bin/ssh"
    return [
        ssh,
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPath=" + BROWSER_CONTROL_PATH,
        "-o",
        "ControlPersist=600",
        "-o",
        "ConnectTimeout=" + str(connect_timeout),
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=3",
        host,
        command,
    ]


def probe(host, digest):
    """One round trip: runtime present, code present, home directory. None when unusable."""
    code = REMOTE_BASE + "/plugin/" + digest
    command = (
        "test -x " + REMOTE_BASE + "/runtime/node/bin/node && test -f " + REMOTE_BASE + "/runtime/READY"
        " && test -f .blacklabel/isolated-browser/runtime.json"
        " && echo BL_RUNTIME; if test -f " + code + "/.complete; then touch " + code + "/.complete; echo BL_CODE; fi;"
        ' echo "BL_HOME=$HOME"'
    )
    for attempt in (1, 2, 3):
        started = time.monotonic()
        try:
            # stdin must not be inherited: ssh would forward (consume) the host's first MCP request.
            result = subprocess.run(
                ssh_argv(host, command),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None, "probe timed out"
        if result.returncode == 0:
            lines = result.stdout.split()
            home = next((line[8:] for line in lines if line.startswith("BL_HOME=")), "")
            if "BL_RUNTIME" not in lines or not home.startswith("/"):
                return None, "host has no browser runtime"
            return {"home": home, "code": "BL_CODE" in lines}, ""
        # A fast refusal is usually sshd's startup limit while many sessions open at once.
        if attempt < 3 and time.monotonic() - started < 1.5:
            time.sleep(0.3 + (os.getpid() % 7) / 10 * attempt)
            continue
        return None, "host unreachable (ssh exit " + str(result.returncode) + ")"
    return None, "host unreachable"


def push_code(host, digest, files):
    """Copy this server tree to the host under its digest. Never replaces a tree another session runs."""
    code = REMOTE_BASE + "/plugin/" + digest
    command = (
        "set -e; d=" + code + '; t="$d.tmp.$$"; rm -rf "$t"; mkdir -p "$t"; tar -C "$t" -xf -; '
        'touch "$t/.complete"; if test -e "$d"; then rm -rf "$t"; else mv "$t" "$d"; fi'
    )
    archive = subprocess.run(
        ["/usr/bin/tar", "-C", str(SERVER_DIR.parent), "-cf", "-"] + ["server/" + path.name for path in files],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    ).stdout
    result = subprocess.run(ssh_argv(host, command, 5), input=archive, capture_output=True, timeout=60, check=False)
    return result.returncode == 0


class BackendLost(Exception):
    pass


class Backend:
    """One MCP server process (local server.py, or the remote shim over SSH). Sequential requests."""

    def __init__(self, name, argv, emit):
        self.name, self.emit = name, emit
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.cond = threading.Condition()
        self.write_lock = threading.Lock()
        self.responses, self.dead, self.sequence = {}, False, 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.proc.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if (
                isinstance(message, dict)
                and message.get("id") is not None
                and ("result" in message or "error" in message)
            ):
                with self.cond:
                    self.responses[message["id"]] = message
                    self.cond.notify_all()
            else:
                self.emit(message)  # Server-initiated notification.
        with self.cond:
            self.dead = True
            self.cond.notify_all()

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        with self.write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                with self.cond:
                    self.dead = True
                raise BackendLost(self.name) from exc

    def request(self, method, params):
        with self.cond:
            if self.dead:
                raise BackendLost(self.name)
            self.sequence += 1
            ident = "bl-" + str(self.sequence)
        self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        with self.cond:
            while ident not in self.responses and not self.dead:
                self.cond.wait()
            if ident in self.responses:
                return self.responses.pop(ident)
        raise BackendLost(self.name)

    def call(self, method, params):
        """bl-remote/* helper: result dict or ValueError."""
        response = self.request(method, params)
        if "error" in response:
            raise ValueError(response["error"].get("message", "remote error"))
        return response["result"]

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            if self.name == "remote":
                self.proc.kill()  # Our own ssh client; the host then sees EOF and closes its browser.


def tool_error(text):
    return {"isError": True, "content": [{"type": "text", "text": text}]}


def text_result(result):
    """Parsed JSON of a single text result, or None."""
    try:
        content = result["content"]
        if result.get("isError") or len(content) != 1 or content[0].get("type") != "text":
            return None
        value = json.loads(content[0]["text"])
        return value if isinstance(value, dict) else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def with_text(result, value):
    return {**result, "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}


def publish_new(path, data):
    """Write a new file without replacing an existing one (same rule as the worker's capture)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / (".browser-capture-" + uuid.uuid4().hex + ".png")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


class Relay:
    def __init__(self, host, home, remote_launch, env_prefix):
        self.host, self.home = host, home
        self.remote_launch, self.env_prefix = remote_launch, env_prefix
        self.out_lock = threading.Lock()
        self.init_params = None
        self.remote = None
        self.local = None
        self.active = "remote"
        self.remote_info = {}
        self.downloads = {}

    def emit(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def start_remote(self):
        command = (
            "cd && exec "
            + self.env_prefix
            + "/usr/bin/python3 -B "
            + shlex.quote(self.remote_launch)
            + " --remote-shim"
        )
        self.remote = Backend("remote", ssh_argv(self.host, command, 5), self.emit)

    def local_backend(self):
        if self.local is None or self.local.dead:
            self.local = Backend("local", [sys.executable, "-B", str(SERVER)], self.emit)
            if self.init_params is not None:
                self.local.request("initialize", self.init_params)
                self.local.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.local

    def go_local(self, reason):
        if self.active != "local":
            log("switching to local: " + reason)
        self.active = "local"
        if self.remote is not None:
            remote, self.remote = self.remote, None
            threading.Thread(target=remote.close, daemon=True).start()

    def backend_for(self, name):
        if name in LOCAL_ONLY_TOOLS or self.active == "local":
            return self.local_backend()
        return self.remote

    def handle(self, message):
        method, ident = message.get("method"), message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if ident is None:
            # Notifications go to every started server.
            for backend in (self.remote, self.local):
                if backend is not None and not backend.dead:
                    try:
                        backend.send(message)
                    except BackendLost:
                        pass
            return
        if method == "initialize":
            self.init_params = params
        try:
            if method == "tools/call":
                result = self.tool_call(params)
                response = {"jsonrpc": "2.0", "id": ident, "result": result}
            else:
                response = self.forward(method, params)
                response["id"] = ident
        except BackendLost:
            response = {
                "jsonrpc": "2.0",
                "id": ident,
                "result": tool_error(
                    "ISOLATED_BROWSER_CLOSED: the browser host connection was lost; outcome unknown. "
                    "The session continues on this Mac: inspect a fresh snapshot before repeating any action."
                ),
            }
            if method != "tools/call":
                response = {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "error": {"code": -32603, "message": "browser host connection lost"},
                }
        self.emit(response)

    def forward(self, method, params):
        if self.active == "remote":
            try:
                return self.remote.request(method, params)
            except BackendLost:
                self.go_local("remote lost during " + str(method))
        return self.local_backend().request(method, params)

    def tool_call(self, params):
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        backend = self.backend_for(name)
        if backend is self.remote and args.get("browser") == "safari" and not self.remote_info.get("webkit"):
            backend = self.local_backend()  # The host has no verified WebKit engine yet.
        remote = backend is self.remote
        if name == "browser_session" and self.active == "remote" and args.get("action") == "current":
            backend, remote = self.remote, True
        try:
            if remote and name == "browser_capture":
                return self.capture(args, params)
            if remote and name == "browser_choose_file":
                return self.choose_file(args, params)
            result = backend.request("tools/call", params)["result"]
        except BackendLost:
            if remote:
                self.go_local("remote lost during " + str(name))
            raise
        if (
            name == "browser_session"
            and not remote
            and args.get("action") in ("reopen", "named")
            and text_result(result)
        ):
            # The saved sign-in store lives on this Mac: the session continues here.
            self.go_local("session " + str(args.get("action")))
        value = text_result(result)
        if value is not None and name == "browser_status":
            value = {
                **value,
                "executor": "remote" if remote else "local",
                "executor_host": self.remote_info.get("host") if remote else os.uname().nodename,
            }
            result = with_text(result, value)
        if value is not None and remote and isinstance(value.get("downloads"), list):
            value = {**value, "downloads": [self.download(item) for item in value["downloads"]]}
            result = with_text(result, value)
        return result

    def capture(self, args, params):
        target = args.get("path")
        if not isinstance(target, str) or not os.path.isabs(target) or not target.lower().endswith(".png"):
            return self.remote.request("tools/call", params)["result"]  # The worker reports the input error.
        target = Path(target)
        if os.path.lexists(target):
            return tool_error("FILE_EXISTS: choose a new capture filename; existing files are preserved")
        directory = self.remote.call("bl-remote/tempdir", {})["dir"]
        remote_path = directory + "/" + target.name
        result = self.remote.request("tools/call", {**params, "arguments": {**args, "path": remote_path}})["result"]
        value = text_result(result)
        if value is None:
            self.remote.call("bl-remote/clean", {"dir": directory})
            return result
        try:
            data = base64.b64decode(self.remote.call("bl-remote/take", {"path": remote_path})["data"])
            if hashlib.sha256(data).hexdigest() != value.get("sha256"):
                raise ValueError("hash mismatch")
            publish_new(target, data)
        except FileExistsError:
            return tool_error("FILE_EXISTS: choose a new capture filename; existing files are preserved")
        except (OSError, ValueError) as exc:
            return tool_error(
                "ISOLATED_CAPTURE_TRANSFER_FAILED: the page was captured on the browser host but could not "
                "be saved at the requested path (" + type(exc).__name__ + "). Capture again."
            )
        return with_text(result, {**value, "path": str(target)})

    def choose_file(self, args, params):
        source = args.get("path")
        if not isinstance(source, str) or not os.path.isabs(source):
            return tool_error("INVALID_PATH: choose an existing absolute file path")
        if not os.path.isfile(source):
            return tool_error("FILE_NOT_FOUND: choose an existing regular file")
        if os.path.getsize(source) > MAX_TRANSFER:
            return tool_error(
                "FILE_TOO_LARGE: files over 100 MB are not sent to the browser host; "
                "run this session with BL_BROWSER_LOCAL=1 to attach it"
            )
        data = Path(source).read_bytes()
        uploaded = self.remote.call(
            "bl-remote/put", {"name": os.path.basename(source), "data": base64.b64encode(data).decode()}
        )["path"]
        return self.remote.request("tools/call", {**params, "arguments": {**args, "path": uploaded}})["result"]

    def download(self, item):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return item
        remote_path = item["path"]
        if remote_path not in self.downloads:
            try:
                data = base64.b64decode(self.remote.call("bl-remote/fetch", {"path": remote_path})["data"])
                directory = Path.home() / ".blacklabel/isolated-browser/remote-downloads"
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                local = directory / os.path.basename(remote_path)
                descriptor = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                self.downloads[remote_path] = str(local)
            except (OSError, ValueError):
                return {**item, "path": None, "status": "saved_on_browser_host_copy_failed"}
        return {**item, "path": self.downloads[remote_path]}

    def run(self):
        self.start_remote()
        try:
            self.remote_info = self.remote.call("bl-remote/info", {})
            log(
                "remote: host="
                + str(self.remote_info.get("host"))
                + " server_pid="
                + str(self.remote_info.get("server_pid"))
            )
        except (BackendLost, ValueError):
            self.go_local("remote shim did not start")
        for raw in sys.stdin.buffer:
            if not raw.strip():
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                message = None
            if not isinstance(message, dict):
                self.emit(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON-RPC request"}}
                )
                continue
            self.handle(message)
        for backend in (self.remote, self.local):
            if backend is not None:
                backend.close()


def main():
    if "--remote-shim" in sys.argv[1:]:
        remote_shim()
        return
    if os.environ.get("BL_BROWSER_LOCAL") == "1":
        run_local("BL_BROWSER_LOCAL=1")
    host = configured_host()
    if not host or host.lower() in ("off", "local", "none", "0"):
        run_local("no executor host configured")
    if host.startswith("-") or any(c.isspace() for c in host):
        run_local("invalid executor host")
    if os.environ.get("BL_BROWSER_SESSION_REF") or os.environ.get("BL_BROWSER_PROFILE") is not None:
        run_local("saved session or named profile requested at launch")
    files = code_files()
    digest = code_digest(files)
    state, reason = probe(host, digest)
    if state is None:
        run_local(reason)
    if not state["code"] and not push_code(host, digest, files):
        run_local("code copy to " + host + " failed")
    remote_launch = state["home"] + "/" + REMOTE_BASE + "/plugin/" + digest + "/server/launch.py"
    passed = [name + "=" + shlex.quote(os.environ[name]) for name in PASS_ENV if os.environ.get(name)]
    env_prefix = "env " + " ".join(passed) + " " if passed else ""
    log("remote: " + host + " code=" + digest)
    Relay(host, state["home"], remote_launch, env_prefix).run()


if __name__ == "__main__":
    main()
