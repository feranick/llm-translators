"""llmt_pkg.router_client — shared facade binding, router helpers, SSH/remote execution, and MCP Child client."""
from __future__ import annotations

import datetime as _dt
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

_FACADE_DICT: dict | None = None


class _FacadeProxy:
    """Live view of llmt_router.py's module globals so monkeypatches on R work even under SourceFileLoader."""

    def __getattr__(self, name: str):
        if _FACADE_DICT is None:
            raise RuntimeError("llmt_router facade has not been bound")
        try:
            return _FACADE_DICT[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


F = _FacadeProxy()


def set_facade(namespace: dict) -> None:
    global _FACADE_DICT
    _FACADE_DICT = namespace


def iso_in(minutes: float) -> str:
    """Now plus minutes, as this computer's local time with its UTC offset (2026-11-18T14:38:00-05:00)."""
    return (_dt.datetime.now().astimezone() + _dt.timedelta(minutes=float(minutes))).isoformat(timespec="seconds")


def parse_json_out(text: str):
    """The JSON object a translator's CLI prints (from the first '{')."""
    i = (text or "").find("{")
    if i < 0:
        return None
    try:
        return json.loads(text[i:])
    except json.JSONDecodeError:
        return None


def init_from_refs(study) -> list:
    """[(keys, ref, fields)]: where a study names a run to start from (solve.transient.init_from, else
    solve.init_from), when it names another request ('<request>/<study>' or an absolute study path)."""
    if not isinstance(study, dict):
        return []
    s = study.get("solve") if isinstance(study.get("solve"), dict) else {}
    tr = s.get("transient") if isinstance(s.get("transient"), dict) else {}
    fields = tr.get("init_fields") or s.get("init_fields") or "last"
    for keys, ref in ((("solve", "transient", "init_from"), tr.get("init_from")),
                      (("solve", "init_from"), s.get("init_from"))):
        if isinstance(ref, str) and ref:
            return [(keys, ref, fields)] if "/" in ref.rstrip("/") else []
    return []


def set_in(d: dict, keys: tuple, value) -> None:
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def log(msg: str) -> None:
    print(f"[router] {msg}", file=sys.stderr, flush=True)


def vkey(v) -> tuple:
    """A version for comparison: 2026.11.02.1 == 2026.11.2.1 < 2026.11.10.1."""
    return tuple((0, int(x)) if x.isdigit() else (1, x) for x in re.split(r"[.\-+]", str(v or "")) if x)


def parse_mem_mb(v) -> float | None:
    """A memory size as SLURM reads --mem, in MB: a number with K, M, G or T (M without one; 'GB', 'Gi' too).
    None for unset, 'auto' and what is not a size."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:I?B)?\s*", str(v), re.I)
    if not m:
        return None
    mb = float(m.group(1)) * {"K": 1 / 1024, "": 1, "M": 1, "G": 1024, "T": 1024 * 1024}[m.group(2).upper()]
    return mb if mb > 0 else None


def fmt_mb(mb: float | None) -> str:
    if mb is None:
        return "?"
    return f"{round(mb / 1024, 1):g}G" if mb >= 1024 else f"{mb:.0f}M"


def on_node(job: dict, nodes: set) -> bool:
    """A translator job of llmt's slurm_jobs() is on (running) or asked for (pending) one of these nodes. A running
    job's node is 'nodes' (%N; older llmt: 'reason', which is %R = the node list for a running job); a pending
    job's is the --nodelist it asked for ('req_nodes', %n)."""
    s = (job.get("nodes") or job.get("reason") or "") if job.get("state") == "RUNNING" else (job.get("req_nodes") or "")
    return bool(nodes & {x for x in re.split(r"[,\s]+", str(s).strip()) if x})


def ssh_base(host: dict) -> list:
    """ssh with a shared connection per host (ControlMaster), for the short status and queue calls."""
    ctl = Path.home() / ".ssh" / "llmt-%C"
    L = F.L
    return [L.ssh_exe(), *L.SSH_OPTS, "-o", "ControlMaster=auto", "-o", f"ControlPath={ctl}",
            "-o", "ControlPersist=600", "-o", "ConnectTimeout=10", host["ssh"]]


def remote_cmd(host: dict, script: str, timeout: float = 120) -> subprocess.CompletedProcess:
    """Runs a shell script on the host (sh -c locally when ssh is empty). stdin is /dev/null (and ssh -n): the
    router's own stdin is the app's MCP channel; ssh would read it (eating requests) and set it non-blocking, and
    the router's read loop would then see end of input and exit quietly right after initialize."""
    if host.get("ssh"):
        cmd = F.ssh_base(host)
        cmd = cmd[:-1] + ["-n", cmd[-1], script]
    else:
        cmd = ["sh", "-c", script]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def root_expr(root: str) -> str:
    """The root for a remote shell: ~ expanded there."""
    r = root.rstrip("/")
    return '"$HOME' + r[1:] + '"' if r.startswith("~") else shlex.quote(r)


def popen_cmd(host: dict, script: str) -> list:
    """A command that runs script on the machine (ssh, or sh here), for a pipe."""
    return F.ssh_base(host) + [script] if host.get("ssh") else ["sh", "-c", script]


def remote_sha256(host: dict, path: str) -> str:
    r = F.remote_cmd(host, f"p={shlex.quote(path)}; (sha256sum \"$p\" 2>/dev/null || shasum -a 256 \"$p\") | cut -d' ' -f1",
                     timeout=1800)
    s = r.stdout.strip().split()[-1] if r.stdout.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", s):
        raise OSError(f"{host['name']}: no sha256 of {path} ({(r.stderr or '').strip()[-150:]})")
    return s


class ChildError(Exception):
    pass


class Child:
    """The translator's MCP server on one machine, over ssh (or local), as a JSON-RPC client."""

    def __init__(self, host: dict, key: str):
        self.host, self.key = host, key
        self.proc = None
        self.lock = threading.Lock()
        self.next_id = 0
        self.waiting: dict = {}
        self.err: list = []
        self.init_result: dict | None = None
        self.inflight: dict = {}
        self.tools: list | None = None
        self.started = 0.0                  # when this server process was started (its release is resolved then)
        self.serving: str | None = None     # the translator version this server process runs ("translator")
        self.retire = False                 # runs another version than the installed one: closed once idle

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, init_params: dict, timeout: float = 120.0) -> None:
        root = self.host["root"].rstrip("/")
        L = F.L
        if self.host.get("ssh"):
            cmd = [L.ssh_exe(), *L.SSH_OPTS, "-o", "ConnectTimeout=10", self.host["ssh"], f"{root}/bin/mcp", self.key]
        else:
            cmd = [str(Path(os.path.expanduser(root)) / "bin" / "mcp"), self.key]
        self.err = []
        self.started = time.time()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        params = {"protocolVersion": init_params.get("protocolVersion", "2025-06-18"), "capabilities": {},
                  "clientInfo": {"name": "llmt-router", "version": F.__version__}}
        r = self.request("initialize", params, timeout=timeout)
        self.init_result = r
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                self.err.append("(not MCP on stdout) " + raw.decode(errors="replace").strip()[:200])
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                q = self.waiting.get(msg["id"])
                if q is not None:
                    q.put(msg)
                else:                                   # a late answer to a request we gave up on: free again
                    self.inflight.pop(msg["id"], None)
            elif "id" in msg and "method" in msg:            # a request from the server to us: we offer nothing
                reply = {"jsonrpc": "2.0", "id": msg["id"]}
                reply.update({"result": {}} if msg["method"] == "ping" else
                             {"error": {"code": -32601, "message": "not supported by llmt-router"}})
                self._send(reply)
        for q in list(self.waiting.values()):
            q.put(None)

    def _read_err(self) -> None:
        for raw in self.proc.stderr:
            self.err.append(raw.decode(errors="replace").rstrip())
            del self.err[:-40]

    def _send(self, msg: dict) -> None:
        data = (json.dumps(msg) + "\n").encode()
        with self.lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise ChildError(f"{self.host['name']}: the connection is closed ({exc}) {self.tail()}")

    def tail(self) -> str:
        return ("; " + " | ".join(self.err[-5:])) if self.err else ""

    def request(self, method: str, params: dict, timeout: float | None = None) -> dict:
        if timeout is None:
            timeout = F.CALL_TIMEOUT
        with self.lock:
            self.next_id += 1
            rid = self.next_id
        q: queue.Queue = queue.Queue()
        self.waiting[rid] = q
        self.inflight[rid] = time.time()
        late = False
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            try:
                msg = q.get(timeout=timeout)
            except queue.Empty:
                late = True                             # the server is still on it: keep counting it as busy
                raise ChildError(f"{self.host['name']}: no answer to {method} within {timeout:.0f} s")
            if msg is None:
                raise ChildError(f"{self.host['name']}: the server ended{self.tail()}")
            if "error" in msg:
                raise ChildError(f"{self.host['name']}: {msg['error'].get('message')}")
            return msg["result"]
        finally:
            self.waiting.pop(rid, None)
            if not late:
                self.inflight.pop(rid, None)
            if self.retire and not self.inflight:   # an old-release server: closed as soon as its calls finish
                threading.Thread(target=self.close, daemon=True).start()

    def stuck_for(self) -> float:
        """Seconds the oldest unanswered request has been waiting (0: none)."""
        return max((time.time() - t for t in list(self.inflight.values())), default=0.0)

    def close(self) -> None:
        if self.alive():
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        if self.proc is not None:
            for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    f.close()
                except (OSError, ValueError):
                    pass
