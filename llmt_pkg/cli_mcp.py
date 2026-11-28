"""llmt_pkg.cli_mcp — MCP client config, SSH probing, health checks, testing, and serving."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .cli_core import F

# ---------------------------------------------------------------- MCP

def claude_desktop_config() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", home)) / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


SSH_OPTS = ["-T", "-o", "BatchMode=yes"]


def ssh_exe() -> str:
    return shutil.which("ssh") or "/usr/bin/ssh"


def entry_text(e: dict) -> str:
    s = " ".join([str(e.get("command", ""))] + [str(x) for x in e.get("args", [])])
    if e.get("env"):
        s += "  (env: " + " ".join(f"{k}={v}" for k, v in e["env"].items()) + ")"
    return s


def is_managed(e: dict) -> bool:
    """Entries llmt writes run llm-translators' bin/mcp (or bin/router)."""
    t = F.entry_text(e)
    return "/bin/mcp" in t or "/bin/router" in t


def mcp_entry(key: str, spec: dict) -> dict:
    w = spec.get("where")
    sets = spec.get("env", {})
    if w == "remote":  # ssh joins the arguments into one remote shell command: quote the values
        root = spec.get("root", "~/Software/llm-translators").rstrip("/")
        return {"command": F.ssh_exe(), "args": [*F.SSH_OPTS, spec["host"], f"{root}/bin/mcp", key,
                                               *[f"{k}={shlex.quote(v)}" for k, v in sets.items()]]}
    if w == "existing":
        return dict(spec["entry"])
    if w == "router":
        return {"command": str(F.ENTRY_ROOT / "bin" / "router"), "args": [key]}
    return {"command": str(F.ENTRY_ROOT / "bin" / "mcp"), "args": [key, *[f"{k}={v}" for k, v in sets.items()]]}


def mcp_entries(setup: dict) -> dict:
    return {k: F.mcp_entry(k, s) for k, s in setup.get("mcp", {}).items()
            if s.get("where") in ("local", "remote", "existing", "router")}


def existing_entry(path: str, host: str | None, env: dict[str, str]) -> dict:
    """An MCP entry for a translator installed outside llm-translators (its own venv, no config/env)."""
    if host:
        pre = ["env", *[f"{k}={shlex.quote(v)}" for k, v in env.items()]] if env else []
        return {"command": F.ssh_exe(), "args": [*F.SSH_OPTS, host, *pre, path]}
    e = {"command": path, "args": []}
    if env:
        e["env"] = dict(env)
    return e


def desktop_servers() -> dict:
    p = F.claude_desktop_config()
    data = F._io.read_json(p, {}) if p.exists() else {}
    return data.get("mcpServers", {}) if isinstance(data, dict) else {}


_PROBE = r'''
root={root}
echo "ROOT $root"
if [ -x "$root/llmt" ]; then echo "LLMT"; fi
if [ -x /opt/llm-translators/current/llmt ]; then echo "SHARED /opt/llm-translators/current"; fi
for k in {keys}; do
  for p in "$(command -v $k-mcp 2>/dev/null)" "$HOME"/Software/*/.venv/bin/$k-mcp "$HOME"/Software/*/venv/bin/$k-mcp \
           "$HOME"/*/.venv/bin/$k-mcp "$HOME"/Desktop/*/.venv/bin/$k-mcp "$HOME"/.local/bin/$k-mcp; do
    if [ -n "$p" ] && [ -x "$p" ]; then echo "MCP $k $p"; fi
  done
done
'''

_PROBES: dict = {}


def probe(host: str | None, root: str, keys: list[str] | None = None) -> dict | None:
    """Looks on this machine (host None) or over ssh for llm-translators at root and for translators
    installed elsewhere (<key>-mcp in other venvs: the layout before llm-translators).
    -> {"root": expanded root, "llmt": bool, "found": {key: [paths outside root/.venv]}} or None."""
    keys = keys or F.KEYS
    cache = (host, root, tuple(keys))
    if cache in F._PROBES:
        return F._PROBES[cache]
    r_ = root.rstrip("/")
    r_ = '"$HOME' + r_[1:] + '"' if r_.startswith("~") else shlex.quote(r_)
    script = F._PROBE.replace("{root}", r_).replace("{keys}", " ".join(keys))
    cmd = ["sh", "-s"] if host is None else [F.ssh_exe(), *F.SSH_OPTS, "-o", "ConnectTimeout=10", host, "sh -s"]
    try:
        r = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        F.warn(f"could not reach {host}: {exc}")
        F._PROBES[cache] = None
        return None
    if r.returncode != 0 and "ROOT " not in r.stdout:
        F.warn(f"{host or 'this machine'}: {(r.stderr or r.stdout).strip()[-300:] or 'failed'}")
        F._PROBES[cache] = None
        return None
    out = {"root": root, "llmt": False, "found": {}}
    for line in r.stdout.splitlines():
        if line.startswith("ROOT "):
            out["root"] = line[5:]
        elif line == "LLMT":
            out["llmt"] = True
        elif line.startswith("SHARED "):
            out["shared"] = line[7:]
        elif line.startswith("MCP "):
            _, k, p = line.split(" ", 2)
            if not p.startswith(out["root"].rstrip("/") + "/.venv/") and "/llm-translators/releases/" not in p:
                lst = out["found"].setdefault(k, [])
                if p not in lst:
                    lst.append(p)
    F._PROBES[cache] = out
    return out


_REMOTE_STATUS: dict = {}


def remote_status(host: str, root: str) -> dict | None:
    """llmt status --json on host (cached)."""
    if (host, root) in F._REMOTE_STATUS:
        return F._REMOTE_STATUS[(host, root)]
    cmd = [F.ssh_exe(), *F.SSH_OPTS, "-o", "ConnectTimeout=10", host, "python3", f"{root}/llmt", "status", "--json"]
    F.say(f"  checking llm-translators on {host} ...")
    data = None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            data = json.loads(r.stdout)
        else:
            F.warn(f"{host}: {(r.stderr or r.stdout).strip()[-300:] or 'llmt status failed'}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        F.warn(f"{host}: {exc}")
    F._REMOTE_STATUS[(host, root)] = data
    return data


def ask_env(key: str, default: dict[str, str] | None = None, note: str | None = None) -> dict[str, str]:
    """Settings that go into the MCP entry itself (VAR=value ...)."""
    names = ", ".join(F.REGISTRY[key]["env"]) or "none known"
    cur = " ".join(f"{k}={shlex.quote(v)}" for k, v in (default or {}).items())
    F.say(note or f"  An install outside llm-translators does not read config/env: settings go into the entry ({names}).")
    while True:
        text = F.ask("settings, VAR=value separated by spaces (empty: none)", cur)
        try:
            pairs = shlex.split(text)
        except ValueError as exc:
            F.warn(str(exc))
            continue
        bad = [p for p in pairs if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", p)]
        if bad:
            F.warn(f"not VAR=value: {' '.join(bad)}")
            continue
        return dict(p.split("=", 1) for p in pairs)


def pick_path(key: str, found: list[str], where: str) -> str:
    if found:
        for i, p in enumerate(found, 1):
            F.say(f"    {i}. {p}")
        a = F.ask(f"{key}-mcp to use (number or path)", "1")
        if a.isdigit() and 1 <= int(a) <= len(found):
            return found[int(a) - 1]
        return a
    p = ""
    while not p:
        p = F.ask(f"path of {key}-mcp on {where}", "")
    return p


def choose_existing(key: str, current: dict | None, last_host: str) -> dict | None:
    """[e]xisting: keep the current entry, or point at a translator installed outside llm-translators."""
    if current and not F.is_managed(current):
        if F.yes(f"Keep the current entry ({F.entry_text(current)})?", True):
            return {"where": "existing", "entry": current}
    host = F.ask("where is it installed? user@host for ssh, empty for this machine", last_host) or None
    found = []
    if host is None or F.yes(f"Look for installs on {host} now (ssh)?", True):
        info = F.probe(host, "~/Software/llm-translators")
        found = (info or {}).get("found", {}).get(key, [])
        if not found:
            F.say(f"  no {key}-mcp found in the usual places on {host or 'this machine'}")
    path = F.pick_path(key, found, host or "this machine")
    env = F.ask_env(key)
    return {"where": "existing", "host": host, "entry": F.existing_entry(path, host, env)}


def report_remote(key: str, host: str, root: str, spec: dict) -> dict:
    """After choosing [r]emote: checks host; if llm-translators or the translator is missing there but
    an older install of it is found, offers to use that one meanwhile. Returns the spec to keep."""
    info = F.probe(host, root)
    if info is None:
        F.warn(f"{host} not reachable now: the entry is written anyway; check later with 'llmt mcp setup'")
        return spec
    old = info["found"].get(key, [])
    if info["llmt"]:
        data = F.remote_status(host, root)
        d = (data or {}).get("translators", {}).get(key, {})
        if d.get("version"):
            miss = [n for n, v in d.get("backends", {}).items() if not v["found"]]
            procs = (d.get("status") or {}).get("procs")
            F.say(f"  {host}: {key} {d['version']} in llm-translators" +
                (f"; missing: {', '.join(miss)} (see BACKENDS.md)" if miss else "; backends ok") +
                (f"; {procs} MPI ranks per study (its config/env)" if procs else ""))
            return spec
        F.warn(f"{key} is not installed in llm-translators on {host} (there: {root}/llmt install {key})")
    else:
        F.warn(f"llm-translators is not at {root} on {host}")
    if old:
        F.say(f"  {host} has {key} installed outside llm-translators:")
        if F.yes("Use that install for now (until llm-translators is set up there)?", True):
            path = F.pick_path(key, old, host)
            return {"where": "existing", "host": host, "entry": F.existing_entry(path, host, F.ask_env(key))}
    F.say(f"  Set it up on {host} before restarting the Claude app: clone llm-translators to {root}, "
        f"then '{root}/llmt install {key}'.")
    return spec


def entry_settings(key: str, prev: dict, where: str) -> dict:
    """Optional settings for one MCP server (e.g. CFDT_TIMEOUT=10800 CFDT_PROCS=18), passed as
    bin/mcp KEY VAR=value ...: they apply to this entry only and override config/env on that machine."""
    cur = prev.get("env", {}) if prev.get("where") in ("local", "remote") else {}
    names = ", ".join(F.REGISTRY[key]["env"])
    if not names:
        return {}
    if not cur and not F.yes(f"Settings for this {key} server (override {where}'s config/env: {names})?", False):
        return {}
    env = F.ask_env(key, cur, note=f"  VAR=value pairs for this {key} server only; config/env on {where} has the defaults.")
    return {"env": env} if env else {}


def mcp_setup_interactive(setup: dict, hint: dict | None = None) -> None:
    """hint: the placement chosen in setup's step 1 (here / remote / none), used for the defaults."""
    F.say("\nMCP servers for the Claude app on THIS machine. For each translator:")
    F.say("  a = auto: one server that places each run on the best of several machines (llmt router, docs/ROUTER.md)")
    F.say("  l = local (llm-translators here)    r = remote (llm-translators on another machine, over ssh)")
    F.say("  e = existing (an install outside llm-translators, here or over ssh)    n = none")
    mcp = setup.setdefault("mcp", {})
    inst = set(F.installed_in_venv())
    current = F.desktop_servers()
    here = F.probe(None, str(F.ROOT)) or {"found": {}}
    last_host, last_root = "", "~/Software/llm-translators"
    for s in mcp.values():
        if s.get("where") == "remote":
            last_host, last_root = s.get("host", last_host), s.get("root", last_root)
        elif s.get("where") == "existing" and s.get("host"):
            last_host = s["host"]
    for k in F.KEYS:
        t = F.REGISTRY[k]
        cur_entry = current.get(k)
        prev = mcp.get(k, {})
        h = (hint or {}).get(k)
        if h == "here":
            default = "e" if prev.get("where") == "existing" and k not in inst else "l"
        elif h == "remote":
            default = "e" if prev.get("where") == "existing" and prev.get("host") else "r"
        elif h == "none":
            default = "n"
        elif prev.get("where"):
            default = {"local": "l", "remote": "r", "existing": "e", "router": "a", "none": "n"}[prev["where"]]
        elif cur_entry and not F.is_managed(cur_entry):
            default = "e"
        else:
            default = "l" if k in inst else "n"
        F.say(f"\n  {k} ({t['repo']}): {t['cost']}" + ("" if k in inst else "  [not in llm-translators here]"))
        if cur_entry:
            F.say(f"  current entry{'' if F.is_managed(cur_entry) else ' (not from llmt)'}: {F.entry_text(cur_entry)}")
        while True:
            a = F.ask(f"{k}: [l]ocal, [r]emote, [a]uto (several machines), [e]xisting, [n]one", default).lower()[:1]
            if a in ("l", "r", "a", "e", "n"):
                break
        if a == "l":
            if k not in inst:
                old = here["found"].get(k, [])
                F.warn(f"{k} is not installed in llm-translators here yet: llmt install {k}" +
                     (f" (or choose [e]xisting for {old[0]})" if old else ""))
            mcp[k] = {"where": "local", **F.entry_settings(k, prev, "this machine")}
        elif a == "r":
            host = F.ask("ssh host (user@host, keys set up for BatchMode)", prev.get("host", last_host))
            while not host:
                host = F.ask("ssh host (user@host)", "")
            check = F.yes(f"Check {host} now (ssh)?", True)
            guess = prev.get("root", last_root)
            info = F.probe(host, guess) if check else None
            if info and not info["llmt"] and info.get("shared"):
                F.say(f"  {host} has a shared install, kept up to date by its admin: {info['shared']} (docs/SHARED.md)")
                guess = info["shared"]
            root = F.ask(f"llm-translators folder on {host}", guess)
            spec = {"where": "remote", "host": host, "root": root, **F.entry_settings(k, prev, host)}
            if check:
                spec = F.report_remote(k, host, root, spec)
            mcp[k] = spec
            last_host, last_root = host, root
        elif a == "a":
            if not (setup.get("router") or {}).get("hosts"):
                F.say("  The router needs the machines it may use (docs/ROUTER.md):")
                F.router_hosts_interactive(setup)
            have = [n for n, keys in F.router_overview(setup).items() if k in keys]
            if not have:
                F.warn(f"no router machine has {k} installed yet (llmt router setup)")
            else:
                F.say(f"  {k} on: {', '.join(have)}")
            mcp[k] = {"where": "router"}
        elif a == "e":
            spec = F.choose_existing(k, cur_entry, last_host)
            if spec:
                mcp[k] = spec
                last_host = spec.get("host") or last_host
        else:
            mcp[k] = {"where": "none"}
    F.save_setup(setup)
    entries = F.mcp_entries(setup)
    if not entries:
        F.say("\n  No MCP servers chosen for this machine.")
        return
    if any(s_.get("where") == "local" for s_ in mcp.values()):
        F.show_macos_warnings()
    F.say("\nEntries:")
    F.say(json.dumps({"mcpServers": entries}, indent=1))
    path = F.claude_desktop_config()
    if F.yes(f"Write them into the Claude desktop config ({path})? A backup is kept.", True):
        F.write_desktop_config(entries, path, [k for k, s in mcp.items() if s.get("where") == "none"])
    else:
        F.say("  Later: llmt mcp config   (or --print, --claude-code)")
    if F.yes("Test each server now, the way the Claude app starts it?", True):
        F.mcp_test(list(entries), setup, 180)
    ext = [k for k, s in mcp.items() if s.get("where") == "existing"]
    if ext:
        F.say(f"\n  {', '.join(ext)}: using installs outside llm-translators. To move them over later, set up")
        F.say("  llm-translators there and choose [l]ocal or [r]emote here ('llmt mcp setup').")


def write_desktop_config(entries: dict, path: Path, drop: list[str]) -> None:
    cfg = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError:
            F.die(f"{path} is not valid JSON; fix it or use llmt mcp config --print")
        bak = path.with_name(path.name + f".bak-{_dt.datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(path, bak)
        F.say(f"  backup: {bak}")
    servers = cfg.setdefault("mcpServers", {})
    for k, e in entries.items():
        old = servers.get(k)
        if old == e:
            F.say(f"  {k}: unchanged")
            continue
        if old:
            F.say(f"  {k}: {' '.join([old.get('command', '')] + old.get('args', []))}")
            F.say(f"  {'':{len(k)}}  -> {' '.join([e['command']] + e['args'])}")
        else:
            F.say(f"  {k}: added")
        servers[k] = e
    for k in drop:  # only entries llmt wrote (they run bin/mcp); others with the same name are left alone
        e = servers.get(k)
        if e and F.is_managed(e):
            F.say(f"  {k}: removed (set to none)")
            servers.pop(k)
    F._io.write_json(path, cfg, indent=2, trailing_newline=True)
    F.say(f"  wrote {path}. Restart the Claude app to load the servers.")


def is_ssh(entry: dict) -> bool:
    return os.path.basename(str(entry.get("command", ""))) == "ssh"


def macos_launch_warnings() -> list[str]:
    """Things that let llmt start the servers from Terminal but make macOS refuse them to the Claude app
    ('/bin/sh: .../bin/mcp: Operation not permitted' in ~/Library/Logs/Claude/mcp-server-KEY.log)."""
    if sys.platform != "darwin":
        return []
    out = []
    home = Path.home()
    for d in ("Desktop", "Documents", "Downloads", "Library/Mobile Documents"):
        if str(F.ROOT).startswith(str(home / d) + "/"):
            out.append(f"llm-translators is in ~/{d}, a folder macOS protects: the Claude app can be refused when it "
                       f"starts bin/mcp ('Operation not permitted'), although Terminal can run it. Move it, e.g. to "
                       f"~/Software/llm-translators (README: 'Moving llm-translators').")
    marked = []
    for f in (F.ROOT / "bin" / "mcp", F.ROOT / "bin" / "run", F.ROOT / "llmt"):
        try:
            if subprocess.run(["xattr", "-p", "com.apple.quarantine", str(f)], capture_output=True).returncode == 0:
                marked.append(f.name)
        except OSError:
            pass
    if marked:
        out.append(f"{', '.join(marked)} carry macOS's quarantine flag; clear it with: xattr -dr com.apple.quarantine {F.ROOT}")
    return out


def show_macos_warnings() -> None:
    for w in F.macos_launch_warnings():
        F.warn(w)


def entry_health(key: str, entry: dict) -> dict | None:
    """For an entry running llm-translators' bin/mcp (here or over ssh): whether that install's translator matches
    its code and has its dependencies ({reinstall, problem, fix[, host]}), else None. Router entries are skipped
    (llmt router status / machines() show each machine)."""
    cmd = str(entry.get("command", ""))
    args = [str(x) for x in entry.get("args", [])]
    if cmd.endswith("/bin/mcp") and not F.is_ssh(entry):
        root = Path(cmd).parent.parent
        if root.resolve() == F.ROOT.resolve():
            rep = F.venv_report().get(key)
            if not rep:
                return None
            return F.reinstall_needed(key, rep, F.submodule_states().get(F.REGISTRY[key]["repo"], ("?", ""))[0]) or None
        host, root_s = None, str(root)
    elif F.is_ssh(entry):
        i = next((j for j, x in enumerate(args) if x.endswith("/bin/mcp")), None)
        if not i:
            return None
        host, root_s = args[i - 1], args[i][: -len("/bin/mcp")]
    else:
        return None
    base = ["python3", f"{root_s}/llmt", "status", "--json", key]
    cmd_ = base if host is None else [F.ssh_exe(), *F.SSH_OPTS, "-o", "ConnectTimeout=10", host, *base]
    try:
        r = subprocess.run(cmd_, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        d = json.loads(r.stdout).get("translators", {}).get(key, {}) if r.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, AttributeError):
        return None
    if not d.get("reinstall"):
        return None
    return {**{k: d.get(k) for k in ("reinstall", "problem", "fix")}, "host": host}


def mcp_test_one(key: str, entry: dict, timeout: float = 180) -> bool:
    """Starts the server the way the Claude app does (its command and args, a bare environment: the app
    does not read your shell's startup files), does the MCP handshake and lists the tools."""
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SSH_AUTH_SOCK") if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    env.update(entry.get("env") or {})
    cmd = [entry["command"], *[str(x) for x in entry.get("args", [])]]
    F.say(f"\n  {key}: {F.entry_text(entry)}")
    t0 = time.monotonic()
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        F.say(f"    FAILED to start: {exc}")
        return False
    err: list[str] = []
    out: list[bytes] = []
    got = threading.Event()

    def pump_err():
        for line in p.stderr:
            err.append(line.decode(errors="replace").rstrip())

    def pump_out():
        for line in p.stdout:
            out.append(line)
            got.set()
        got.set()
    threading.Thread(target=pump_err, daemon=True).start()
    threading.Thread(target=pump_out, daemon=True).start()

    def send(obj):
        p.stdin.write((json.dumps(obj) + "\n").encode())
        p.stdin.flush()

    def wait_for(id_, until):
        while time.monotonic() < until:
            while out:
                raw = out.pop(0)
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    return {"_bad": raw.decode(errors="replace").strip()[:200]}
                if msg.get("id") == id_:
                    return msg
            if p.poll() is not None and not out:
                return None
            got.wait(0.2)
            got.clear()
        return {"_timeout": True}

    ok = False
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "llmt", "version": F.__version__}}})
        r = wait_for(1, t0 + timeout)
        if r and "result" in r:
            t_init = time.monotonic() - t0
            info = r["result"].get("serverInfo", {})
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            r2 = wait_for(2, time.monotonic() + 60)
            tools = (r2 or {}).get("result", {}).get("tools", [])
            ok = bool(tools)
            if "llmt-router" in str(info.get("name", "")) and len(tools) <= 1:
                ok = False
                F.say("    FAILED: the router reached no machine (only its machines() tool); llmt router status shows why")
            F.say(f"    {'ok' if ok else 'NO TOOLS'}: {info.get('name', '?')} {info.get('version', '')}, "
                f"{len(tools)} tools, started in {t_init:.1f} s")
            if t_init > 30:
                F.say("    slow start: the Claude app may give up waiting; start it once by hand to compile the caches")
        elif r and "_bad" in r:
            F.say(f"    FAILED: the server printed something that is not MCP on stdout: {r['_bad']}")
        elif r and "_timeout" in r:
            F.say(f"    FAILED: no answer within {timeout:.0f} s")
        else:
            F.say(f"    FAILED: the server exited (code {p.poll()}) before answering")
    except BrokenPipeError:
        F.say(f"    FAILED: the server exited (code {p.poll()}) before reading its input")
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        time.sleep(0.2)
    bad = F.entry_health(key, entry)
    if bad:
        ok = False
        F.say(f"    FAILED: {key}{' on ' + bad['host'] if bad.get('host') else ''}: {bad['problem']}: "
            f"run {bad['fix']}{' there' if bad.get('host') else ''}")
    if not ok and err:
        F.say("    its stderr (last lines):")
        for line in err[-25:]:
            F.say(f"      {line}")
    return ok


def mcp_test(keys: list[str] | None, setup: dict, timeout: float) -> bool:
    entries = F.mcp_entries(setup)
    desk = F.desktop_servers()
    keys = keys or [k for k in F.KEYS if k in entries or k in desk]
    if not keys:
        F.die("no MCP entries to test (llmt mcp setup)")
    if any(not F.is_ssh(entries.get(k) or desk.get(k) or {}) for k in keys):
        F.show_macos_warnings()
        if sys.platform == "darwin":
            F.say("  (This test runs from Terminal, which macOS treats differently from the Claude app: if it")
            F.say("  passes but the app fails, check ~/Library/Logs/Claude/mcp-server-KEY.log.)")
    results = {}
    for k in keys:
        e = entries.get(k) or desk.get(k)
        if not e:
            F.say(f"\n  {k}: no entry (llmt mcp setup)")
            results[k] = False
            continue
        if desk.get(k) and entries.get(k) and desk[k] != entries[k]:
            F.say(f"\n  {k}: the Claude config differs from llmt's choice (llmt mcp config to write it); testing the Claude config")
            e = desk[k]
        results[k] = F.mcp_test_one(k, e, timeout)
    F.say("\n  " + "  ".join(f"{k}: {'ok' if v else 'FAILED'}" for k, v in results.items()))
    if not all(results.values()):
        F.say(f"  The Claude app's own log: {Path.home() / 'Library/Logs/Claude'}/mcp-server-KEY.log (macOS)")
    return all(results.values())


def mcp_serve(keys: list[str], host: str) -> None:
    if host not in ("127.0.0.1", "localhost"):
        F.warn("streamable HTTP has no authentication: serve on trusted networks or through a tunnel only")
    procs = []
    for k in keys:
        port = F.REGISTRY[k]["port"]
        F.say(f"  {k}: http://{host}:{port}/mcp")
        procs.append((k, subprocess.Popen([str(F.ROOT / "bin" / "mcp"), k, "--http", str(port), "--host", host])))
    F.say("  Ctrl-C stops them.")

    def stop(*_):
        for _, p in procs:
            if p.poll() is None:
                p.terminate()
    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    try:
        while procs:
            for k, p in list(procs):
                rc = p.poll()
                if rc is not None:
                    F.warn(f"{k} exited ({rc})")
                    procs.remove((k, p))
            if procs:
                try:
                    procs[0][1].wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
    except KeyboardInterrupt:
        stop()
        for _, p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


