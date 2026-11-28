"""llmt_pkg.cli_releases — shared releases, pinning, server/orphan scanning, deploy, rollback, and gc."""
from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .cli_core import F

# ---------------------------------------------------------------- shared releases (docs/SHARED.md)

REL_NAME = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})\.(\d+)$")


def refuse_in_release(what: str) -> None:
    if F.SHARED:
        F.die(f"this is a shared release ({F.ROOT}): {what} is the admin's job. From a checkout, 'llmt deploy' "
            f"builds a new release (docs/SHARED.md).")


def setup_shared(setup: dict) -> None:
    rel = F.release_info()
    F.say(f"llm-translators shared release {rel.get('release', '?')} — setup ({F.ENTRY_ROOT})\n")
    F.say("The admin installs and updates the translators here; you choose how to use them.")
    F.print_status(F.status_data([k for k in F.KEYS if k in rel.get("keys", [])]), False)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        F.say("\nRunning as root: setup's remaining steps are for users. Admins: llmt deploy / tune --system "
            "(docs/SHARED.md).")
        return
    F.alias_interactive(setup)
    F.say("\nMCP servers")
    has_app = F.has_claude_app()
    if F.yes("Will a Claude app on this machine use the translators?", has_app):
        F.mcp_setup_interactive(setup, hint={k: "here" for k in setup.get("installed", [])})
    else:
        F.say(f"  On the machine with the Claude app: 'llmt mcp setup', remote, with this host and {F.ENTRY_ROOT}.")
    F.say("\nDone. Check any time with: llmt status")


def prefix_of(a) -> Path:
    if getattr(a, "prefix", None):
        return Path(os.path.abspath(os.path.expanduser(a.prefix)))
    return F.PREFIX if F.SHARED else F.DEFAULT_PREFIX


def rel_key(p: Path):
    m = F.REL_NAME.match(p.name)
    return tuple(int(x) for x in m.groups()) if m else (0,)


def releases_in(prefix: Path, complete: bool = True) -> list[Path]:
    d = prefix / "releases"
    if not d.is_dir():
        return []
    out = [p for p in d.iterdir() if p.is_dir() and F.REL_NAME.match(p.name)
           and (not complete or (p / "RELEASE.json").exists())]
    return sorted(out, key=F.rel_key)


def current_release(prefix: Path) -> Path | None:
    cur = prefix / "current"
    if cur.is_symlink() or cur.exists():
        try:
            return cur.resolve()
        except OSError:
            return None
    return None


def next_release_name(prefix: Path) -> str:
    today = _dt.date.today().strftime("%Y.%m.%d")
    n = [int(p.name.rsplit(".", 1)[1]) for p in F.releases_in(prefix, complete=False) if p.name.startswith(today + ".")]
    return f"{today}.{max(n, default=0) + 1}"


def switch_current(prefix: Path, rel: Path) -> None:
    """Points <prefix>/current to rel in one step (a new relative symlink renamed over the old one)."""
    tmp = prefix / ".current.new"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(Path("releases") / rel.name, tmp)
    os.replace(tmp, prefix / "current")


def releases_in_use(prefix: Path, proc: Path = Path("/proc"), slurm: bool = True) -> dict[str, list[str]]:
    """Releases that running processes (MCP servers, their workers, running jobs) or queued SLURM jobs use:
    - a process whose program or script (the first two words of its command line) is in a release;
    - a process whose environment (PATH, VIRTUAL_ENV) is in a release's venv: a hand-run job that sourced
      <release>/.venv/bin/activate (spark2 job 636, 2026-11-17, ran from 2026.11.16.2 only through its PATH and gc
      removed it mid-run). /proc/<pid>/environ is readable for one's own processes, and for all as root (gc runs with
      sudo); it holds the environment a process started with, so a job's python, started after activate, has it;
    - a queued job whose batch script mentions a release."""
    rel = prefix / "releases"
    bases = list(dict.fromkeys([str(rel.resolve()) + "/", str(rel.absolute()) + "/"]))   # a symlinked prefix too
    pats = [re.compile(re.escape(b) + r"([0-9.]+)/") for b in bases]
    used: dict[str, list[str]] = {}

    def owner(d: Path) -> str:
        try:
            import pwd
            return pwd.getpwuid(d.stat().st_uid).pw_name
        except (ImportError, KeyError, OSError):
            return ""

    def names(text: str) -> set:
        return {n for p in pats for n in p.findall(text + " ")}
    if proc.is_dir():
        for d in proc.iterdir():
            if not d.name.isdigit():
                continue
            try:  # the program and its script (python, then e.g. .venv/bin/cfdt-mcp): not text that mentions a path
                argv = (d / "cmdline").read_bytes().split(b"\0")[:2]
                cmd = " ".join(x.decode(errors="replace") for x in argv)
            except OSError:
                continue
            found = names(cmd)
            for name in found:
                who = owner(d)
                used.setdefault(name, []).append(f"process {d.name}" + (f" ({who})" if who else ""))
            try:  # its environment: PATH and VIRTUAL_ENV only (not other variables that may mention a path)
                env = (d / "environ").read_bytes().split(b"\0")
            except OSError:          # another user's process (not root), or it has ended
                continue
            text = " ".join(e.decode(errors="replace") for e in env if e.startswith((b"PATH=", b"VIRTUAL_ENV=")))
            for name in names(text) - found:
                who = owner(d)
                used.setdefault(name, []).append(f"process {d.name} (venv" + (f", {who}" if who else "") + ")")
    if slurm and shutil.which("squeue"):
        try:
            r = subprocess.run(["squeue", "-h", "-o", "%i|%u|%o"], capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                jid, user, script = (line.split("|") + ["", "", ""])[:3]
                try:
                    text = Path(script).read_text(errors="replace")[:20000]
                except OSError:
                    continue
                for name in names(text):
                    used.setdefault(name, []).append(f"job {jid} ({user})")
        except (OSError, subprocess.TimeoutExpired):
            pass
    return used


def export_tree(src: Path, dst: Path) -> None:
    """The committed files of the git checkout src (its HEAD) into dst."""
    dst.mkdir(parents=True, exist_ok=True)
    a = subprocess.Popen(["git", "-C", str(src), "archive", "--format=tar", "HEAD"], stdout=subprocess.PIPE)
    t = subprocess.run(["tar", "-x", "-C", str(dst)], stdin=a.stdout)
    a.stdout.close()
    if a.wait() != 0 or t.returncode != 0:
        F.die(f"could not export {src} (git archive HEAD)")


def make_readonly(root: Path) -> None:
    for d, dirs, files in os.walk(root):
        os.chmod(d, 0o755)
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p):
                continue
            m = os.stat(p).st_mode & 0o777
            os.chmod(p, (m | 0o444 | (0o111 if m & 0o100 else 0)) & ~0o022)


def pin_report(path: Path, url: str, branch: str, package: str) -> dict:
    """The checked-out (pinned) commit of a translator against the newest commit of its tracked branch:
    {pinned, pinned_version, newest, newest_version, behind, ahead} or {error}."""
    def g(*args, check=True):
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=120)
        if check and r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip()
                               else f"git {' '.join(args)} failed")
        return r.stdout.strip()

    def version(ref: str) -> str | None:
        r = subprocess.run(["git", "-C", str(path), "show", f"{ref}:{package}/__init__.py"],
                           capture_output=True, text=True, timeout=30)
        m = re.search(r"__version__\s*=\s*[\"']([^\"']+)", r.stdout)
        return m.group(1) if m else None
    try:
        head = g("rev-parse", "HEAD")
        g("fetch", "--quiet", url or "origin", branch)
        newest = g("rev-parse", "FETCH_HEAD")
        behind = int(g("rev-list", "--count", f"{head}..{newest}") or 0)
        ahead = int(g("rev-list", "--count", f"{newest}..{head}") or 0)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"error": str(exc)[:200]}
    return {"pinned": head[:7], "pinned_version": version(head), "newest": newest[:7],
            "newest_version": version(newest), "behind": behind, "ahead": ahead}


def check_pins(keys: list[str], interactive: bool) -> None:
    """Before a deploy: each translator's pin against its newest commit. A pin that is behind means the umbrella
    was not re-pinned (llmt pin) before this deploy, so the release would carry the older translator."""
    F.say("Pins against each translator's newest commit (on its tracked branch):")
    behind = []
    rt = F.runtime_repo()
    rows = [(k, F.REGISTRY[k]["repo"], F.REGISTRY[k]["package"]) for k in keys]
    if rt and (F.ROOT / rt / "pyproject.toml").exists():
        rows = [("runtime", rt, F.RUNTIME["package"])] + rows
    for k, repo, package in rows:
        rep_ = F.pin_report(F.ROOT / repo, F.submodule_url(repo), F.submodule_branch(repo), package)
        if "error" in rep_:
            F.say(f"  {k:5} pinned {F.git('-C', repo, 'rev-parse', '--short', 'HEAD', check=False).stdout.strip()}: "
                f"could not read the newest commit ({rep_['error']})")
            continue
        state = ("up to date" if not rep_["behind"] else f"BEHIND by {rep_['behind']} commit(s)") + \
                (f", {rep_['ahead']} ahead" if rep_["ahead"] else "")
        F.say(f"  {k:5} pinned {rep_['pinned']} ({rep_['pinned_version'] or '?'})  newest {rep_['newest']} "
            f"({rep_['newest_version'] or '?'})  {state}")
        if rep_["behind"]:
            behind.append(k)
    if not behind:
        return
    F.warn(f"the pins of {', '.join(behind)} are behind: this release would run the older code. On your checkout: "
         f"llmt pin {' '.join(behind)} --commit --push; then here: git pull && git submodule update --init")
    if interactive and not F.yes("Deploy with these older pins anyway?", False):
        F.die("not deployed")


MCP_SCRIPT = re.compile(r"^(?P<root>.+)/\.venv/bin/(?P<key>[a-z0-9_]+)-mcp$")


def own_ancestors(proc: Path = Path("/proc")) -> set:
    """This process and its parents (a shell running 'llmt servers --stop' over ssh must never match)."""
    out, pid = set(), os.getpid()
    while pid > 1 and pid not in out:
        out.add(pid)
        try:
            pid = int((proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def scan_servers(prefix: Path, proc: Path = Path("/proc"), skip: set | None = None) -> list[dict]:
    """The translator MCP servers running on this machine: processes whose program or script is
    <root>/.venv/bin/<key>-mcp (only the first two words of the command line count, so a shell whose command
    merely mentions such a path is not one). root resolved with realpath; a root under <prefix>/releases/ is a
    release, 'current' when <prefix>/current points to it."""
    real_prefix = os.path.realpath(str(prefix))
    rel_dir = real_prefix.rstrip("/") + "/releases/"
    cur_link = Path(real_prefix) / "current"
    cur = os.path.realpath(str(cur_link)) if cur_link.exists() or cur_link.is_symlink() else None
    out = []
    for d in sorted(proc.iterdir(), key=lambda x: int(x.name) if x.name.isdigit() else 0):
        if not d.name.isdigit() or (skip and int(d.name) in skip):
            continue
        try:
            argv = [x.decode(errors="replace") for x in (d / "cmdline").read_bytes().split(b"\0")[:2] if x]
        except OSError:
            continue
        for word in argv:
            if not word.startswith("/") or not os.path.basename(word).endswith("-mcp"):
                continue
            m = F.MCP_SCRIPT.match(os.path.realpath(word))
            if not m or m.group("key") not in F.REGISTRY:
                continue
            root = m.group("root")
            release = root[len(rel_dir):] if root.startswith(rel_dir) and "/" not in root[len(rel_dir):] else None
            user = "?"
            try:
                uid = int(next(l.split()[1] for l in (d / "status").read_text().splitlines() if l.startswith("Uid:")))
                import pwd
                user = pwd.getpwuid(uid).pw_name
            except (OSError, StopIteration, ValueError, KeyError, ImportError):
                pass
            out.append({"pid": int(d.name), "user": user, "key": m.group("key"), "root": root, "release": release,
                        "current": release is not None and cur is not None and root == cur,
                        "old": release is not None and (cur is None or root != cur)})
            break
    return out


def _proc_info(d: Path) -> tuple[list[str], int | None, str]:
    """-> (argv, parent pid, user) of /proc/<pid>."""
    argv = [x.decode(errors="replace") for x in (d / "cmdline").read_bytes().split(b"\0") if x]
    ppid, user = None, "?"
    try:
        for line in (d / "status").read_text().splitlines():
            if line.startswith("PPid:"):
                ppid = int(line.split()[1])
            elif line.startswith("Uid:"):
                try:
                    import pwd
                    user = pwd.getpwuid(int(line.split()[1])).pw_name
                except (ImportError, KeyError, ValueError):
                    pass
    except OSError:
        pass
    return argv, ppid, user


def scan_orphans(prefix: Path, proc: Path = Path("/proc"), skip: set | None = None) -> list[dict]:
    """Python multiprocessing helpers (pool workers, resource trackers) of a translator's venv whose parent is
    gone: a server that exited without stopping its worker pools leaves them waiting forever, and they keep
    their release 'in use' for llmt gc. A helper counts as orphaned when its parent is not a process of the same
    venv (pid 1, or a subreaper such as systemd --user); helpers of a live server or SLURM job are left alone."""
    real_prefix = os.path.realpath(str(prefix))
    rel_dir = real_prefix.rstrip("/") + "/releases/"
    cur_link = Path(real_prefix) / "current"
    cur = os.path.realpath(str(cur_link)) if cur_link.exists() or cur_link.is_symlink() else None
    out = []
    for d in sorted(proc.iterdir(), key=lambda x: int(x.name) if x.name.isdigit() else 0):
        if not d.name.isdigit() or (skip and int(d.name) in skip):
            continue
        try:
            argv, ppid, user = F._proc_info(d)
        except OSError:
            continue
        if len(argv) < 3 or argv[1] != "-c" or not argv[2].startswith("from multiprocessing"):
            continue
        bindir = os.path.realpath(os.path.dirname(argv[0]))
        if not bindir.endswith("/.venv/bin"):
            continue
        parent_dir = None
        if ppid and ppid > 1:
            try:
                pargv = F._proc_info(proc / str(ppid))[0]
                parent_dir = os.path.realpath(os.path.dirname(pargv[0])) if pargv else None
            except OSError:
                parent_dir = None
        if parent_dir == bindir:
            continue                                   # its server (or job) is alive
        root = bindir[: -len("/.venv/bin")]
        release = root[len(rel_dir):] if root.startswith(rel_dir) and "/" not in root[len(rel_dir):] else None
        out.append({"pid": int(d.name), "ppid": ppid, "user": user, "root": root, "release": release,
                    "current": release is not None and root == cur,
                    "kind": "resource tracker" if "resource_tracker" in argv[2] else "worker"})
    return out


def cmd_servers(a) -> None:
    proc = Path("/proc")
    if not proc.is_dir():
        F.die("llmt servers reads /proc: Linux only")
    prefix = F.prefix_of(a)
    mine = F.own_ancestors(proc)
    found = F.scan_servers(prefix, proc, mine)
    orphans = F.scan_orphans(prefix, proc, mine)
    cur = F.current_release(prefix)
    F.say(f"Translator MCP servers on this machine (shared prefix {prefix}, current: {cur.name if cur else '-'})")
    if orphans:
        F.say("\nLeftover worker processes (their server has ended; they only hold their release):")
        for e in orphans:
            where = f"release {e['release']}" if e["release"] else f"checkout {e['root']}"
            F.say(f"  {e['pid']:>8}  {e['user']:12} {e['kind']:16} {where}")
        if a.stop:
            for e in orphans:
                try:
                    os.kill(e["pid"], signal.SIGTERM)
                    F.say(f"  stopped {e['pid']} ({e['user']}, {e['kind']})")
                except ProcessLookupError:
                    pass
                except PermissionError:
                    F.warn(f"{e['pid']} belongs to {e['user']}: run as root (sudo) to stop it")
        else:
            F.say("  'llmt servers --stop' ends them.")
        F.say("")
    if not found:
        F.say("  no servers running")
        return
    for e in found:
        where = (f"release {e['release']}" + (" (current)" if e["current"] else "  OLD: not current")) \
            if e["release"] else f"checkout {e['root']}"
        F.say(f"  {e['pid']:>8}  {e['user']:12} {e['key']:5} {where}")
    old = [e for e in found if e["old"]]
    if not old:
        return
    if not a.stop:
        F.say(f"\n  {len(old)} server(s) run an old release: they keep their code until they exit, and jobs they "
            f"submit run it too. 'llmt servers --stop' ends them (SIGTERM; the router starts new ones).")
        return
    for e in old:
        try:
            os.kill(e["pid"], signal.SIGTERM)
            F.say(f"  stopped {e['pid']} ({e['user']}, {e['key']}, release {e['release']})")
        except ProcessLookupError:
            F.say(f"  {e['pid']} had already ended")
        except PermissionError:
            F.warn(f"{e['pid']} belongs to {e['user']}: run as root (sudo) to stop it")


def cmd_deploy(a) -> None:
    if F.SHARED:
        F.die("deploy builds from a checkout (e.g. /opt/llm-translators/src), not from inside a release")
    prefix = F.prefix_of(a)
    r = F.git("rev-parse", "HEAD", check=False)
    if r.returncode != 0:
        F.git_trouble(r.stderr, fatal=True)
    subs = F.submodule_states()
    keys = F.parse_keys(a.keys) if a.keys else [k for k in F.KEYS if subs.get(F.REGISTRY[k]["repo"], ("absent",))[0] != "absent"]
    if not keys:
        F.die("no translator is checked out here: sudo git submodule update --init (docs/SHARED.md)")
    problems = []
    for k in keys:
        repo = F.REGISTRY[k]["repo"]
        st = subs.get(repo, ("absent", ""))[0]
        if st == "absent":
            problems.append(f"{repo} is not checked out (git submodule update --init {repo})")
        elif st != "pinned":
            problems.append(f"{repo} is not at the umbrella's pin ({st}): git submodule update {repo}")
        elif F.git("-C", repo, "status", "--porcelain", check=False).stdout.strip():
            problems.append(f"{repo} has uncommitted changes (they would not be deployed)")
    if F.git("status", "--porcelain", "--ignore-submodules=all", check=False).stdout.strip():
        problems.append("the umbrella has uncommitted changes (they would not be deployed)")
    rt = F.runtime_repo()
    with_rt = bool(rt and (F.ROOT / rt / "pyproject.toml").exists())
    if with_rt:
        st = subs.get(rt, ("absent", ""))[0]
        if st not in ("pinned", "absent"):
            problems.append(f"{rt} is not at the umbrella's pin ({st}): git submodule update {rt}")
        elif F.git("-C", rt, "status", "--porcelain", check=False).stdout.strip():
            problems.append(f"{rt} has uncommitted changes (they would not be deployed)")
    # floors only: never built when a translator needs a newer runtime than the pinned one (not even --allow-dirty)
    bad_rt = F.runtime_problems(keys)
    if bad_rt:
        F.die("llmt-runtime does not fit; not deployed:\n  " + "\n  ".join(bad_rt))
    if problems:
        for p_ in problems:
            F.warn(p_)
        if not a.allow_dirty:
            F.die("fix these, or deploy the committed state anyway with --allow-dirty")
    try:
        (prefix / "releases").mkdir(parents=True, exist_ok=True)
        probe_f = prefix / "releases" / ".write-test"
        probe_f.write_text("")
        probe_f.unlink()
    except OSError:
        F.die(f"no write access to {prefix}: run as the admin (sudo ./llmt deploy) or choose --prefix")
    if not a.no_pin_check:
        F.check_pins(keys, interactive=sys.stdin.isatty() and not a.yes)
    bad = F.env_problems(F.SYSTEM_ENV)
    if bad:
        for b in bad:
            F.warn(b)
        F.die(f"fix {F.SYSTEM_ENV} first (sudo ./llmt env --system --edit): every server sources it")
    name = F.next_release_name(prefix)
    rel = prefix / "releases" / name
    F.say(f"Building release {name} in {rel} ({', '.join(keys)})")
    ok = False
    try:
        F.export_tree(F.ROOT, rel)
        for k in keys:
            F.export_tree(F.ROOT / F.REGISTRY[k]["repo"], rel / F.REGISTRY[k]["repo"])
        if with_rt:
            F.export_tree(F.ROOT / rt, rel / rt)
        for f in ["llmt", "llmt_router.py", "bin/run", "bin/mcp", "bin/router"]:   # executable whatever git recorded
            if (rel / f).exists():
                os.chmod(rel / f, 0o755)
        # the venv
        needs_gmsh = any(b["key"] == "gmsh" for k in keys for b in F.REGISTRY[k]["backends"])
        arm_linux = sys.platform.startswith("linux") and platform.machine() in ("aarch64", "arm64")
        py = a.python or ("/usr/bin/python3" if arm_linux and needs_gmsh else F.default_python())
        v = F.python_version(py)
        if not v or v < (3, 10):
            F.die(f"{py}: Python 3.10+ needed (--python)")
        vdir = rel / ".venv"
        vpy = vdir / "bin" / "python"
        F.run([py, "-m", "venv", "--prompt", f"llm-translators {name}", vdir])
        F.run([vpy, "-m", "pip", "install", "--quiet", "--upgrade", "pip"])
        extra_opt: dict[str, list[str]] = {}
        for spec in a.extra or []:
            k_, _, e_ = spec.partition(":")
            if k_ not in F.REGISTRY or e_ not in F.REGISTRY[k_]["optional_extras"]:
                F.die(f"--extra {spec}: expected KEY:EXTRA")
            extra_opt.setdefault(k_, []).append(e_)
        specs = ["-e", f"{rel / rt}[test]"] if with_rt else []
        for k in keys:
            t = F.REGISTRY[k]
            ex = list(t["extras"]) + ([t["test_extra"]] if t.get("test_extra") else []) + extra_opt.get(k, [])
            specs += ["-e", f"{rel / t['repo']}[{','.join(ex)}]"]
        F.run([vpy, "-m", "pip", "install", *specs])      # the runtime first: every floor met by the release's copy
        if needs_gmsh and F.run([vpy, "-c", "import gmsh"], capture=True, check=False).returncode != 0:
            sysmod = Path("/usr/lib/python3/dist-packages/gmsh.py")
            site = vdir / "lib" / f"python{v[0]}.{v[1]}" / "site-packages"
            if sysmod.exists() and site.is_dir():
                (site / "gmsh.py").symlink_to(sysmod)
                F.say(f"  linked {sysmod} into the venv")
            else:
                F.warn(f"Gmsh is not importable in the release's venv: see {F.BACKENDS_MD}#gmsh")
        F.run([vpy, "-m", "compileall", "-q", "-j", "0", str(rel)], check=False)
        commits = {F.REGISTRY[k]["repo"]: F.git("-C", F.REGISTRY[k]["repo"], "rev-parse", "HEAD").stdout.strip() for k in keys}
        if with_rt:
            commits[rt] = F.git("-C", rt, "rev-parse", "HEAD").stdout.strip()
        import getpass
        info = {"release": name, "llmt": F.__version__, "created": _dt.datetime.now().isoformat(timespec="seconds"),
                "built_by": getpass.getuser(), "python": f"{py} ({'.'.join(map(str, v))})", "keys": keys,
                "umbrella": F.git("rev-parse", "HEAD").stdout.strip(), "commits": commits, "source": str(F.ROOT),
                "dirty": bool(problems)}
        if with_rt:
            info["runtime"] = {"version": F.runtime_version_at(rel), "commit": commits[rt],
                               "floors": F.runtime_floors(keys, rel)}
        F._io.write_json(rel / "RELEASE.json", info, indent=1, trailing_newline=True)
        F.make_readonly(rel)
        # the machine's settings file: created once, then only new settings described
        saved, F.ENV_FILE = F.ENV_FILE, F.SYSTEM_ENV
        try:
            if not F.SYSTEM_ENV.exists():
                F.ensure_env_file()
                os.chmod(F.SYSTEM_ENV, 0o644)
                F.say(f"  created {F.SYSTEM_ENV} (the machine's settings: edit it with llmt env --system --edit)")
            else:
                added = F.env_refresh()
                if added:
                    F.say(f"  {F.SYSTEM_ENV}: described the new settings {', '.join(added)}")
        except OSError as exc:
            F.warn(f"could not write {F.SYSTEM_ENV} ({exc}): create it as the admin")
        finally:
            F.ENV_FILE = saved
        # checks, with the new release's own llmt
        F.say("\nChecking the new release")
        r = subprocess.run([sys.executable, str(rel / "llmt"), "status", "--json", *keys], capture_output=True, text=True)
        try:
            st = json.loads(r.stdout)
        except json.JSONDecodeError:
            F.die(f"the new release's status failed:\n{(r.stderr or r.stdout)[-1500:]}")
        bad = [k for k in keys if not st["translators"].get(k, {}).get("version")]
        for k in keys:
            d = st["translators"].get(k, {})
            miss = [n for n, v_ in d.get("backends", {}).items() if not v_["found"]]
            F.say(f"  {k:5} {d.get('version') or 'NOT IMPORTABLE'}" + (f"; missing: {', '.join(miss)}" if miss else ""))
        if bad:
            F.die(f"not importable in the new release: {', '.join(bad)}")
        if a.test:
            r = subprocess.run([sys.executable, str(rel / "llmt"), "test", *(["runtime"] if with_rt else []), *keys])
            if r.returncode != 0:
                F.die("tests failed: the release is kept but not switched to (llmt rollback / gc)")
        if a.bench:
            for k in keys:
                if F.REGISTRY[k]["bench"] and subprocess.run([sys.executable, str(rel / "llmt"), "bench", k]).returncode != 0:
                    F.die(f"{k} benchmarks failed: the release is kept but not switched to")
        ok = True
    finally:
        if not ok and rel.exists() and not (rel / "RELEASE.json").exists():
            shutil.rmtree(rel, ignore_errors=True)
            F.warn(f"removed the incomplete {rel}")
    if a.no_switch:
        F.say(f"\nRelease {name} is ready; users still get {F.current_release(prefix) or 'nothing'}. Switch: llmt rollback {name}")
        return
    old = F.current_release(prefix)
    F.switch_current(prefix, rel)
    F.say(f"\n{prefix / 'current'} -> releases/{name}" + (f" (was {old.name})" if old else ""))
    F.say("  New MCP sessions use it; running servers and queued jobs finish on the release they started with.")
    F.say(f"  Users: MCP entries run {prefix / 'current'}/bin/mcp KEY; llmt alias points llmt-venv there.")
    F.say("  Undo: llmt rollback. Old releases: llmt gc.")


def bundle_commit(path: Path | None = None) -> str | None:
    """The umbrella commit an install was built from: RELEASE.json for a release (its name only counts the deploys
    on that machine, so two machines can name the same content differently), git for a checkout."""
    path = path or F.ROOT
    info = F.release_info(path) if (path / "RELEASE.json").exists() else None
    if info is not None:
        return (info.get("umbrella") or "")[:7] or None
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--short=7", "HEAD"], capture_output=True, text=True)
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def cmd_releases(a) -> None:
    prefix = F.prefix_of(a)
    rels = F.releases_in(prefix)
    if not rels:
        F.say(f"  no releases in {prefix}/releases")
        return
    cur = F.current_release(prefix)
    used = F.releases_in_use(prefix)
    F.say(f"  {prefix}   (name: this machine's deploys of the day; commit: the content, the same on every machine)")
    F.say(f"  {'release':14} {'commit':8} {'':8} {'built':20} translators")
    for r in reversed(rels):
        info = F.release_info(r)
        mark = "current" if cur == r.resolve() else ""
        use = used.get(r.name, [])
        F.say(f"  {r.name:14} {(info.get('umbrella') or '?')[:7]:8} {mark:8} {info.get('created', '?'):20} "
            f"{','.join(info.get('keys', [])):28} "
            + (f"in use: {len(use)} ({', '.join(use[:3])}{'...' if len(use) > 3 else ''})" if use else ""))


def cmd_rollback(a) -> None:
    prefix = F.prefix_of(a)
    rels = F.releases_in(prefix)
    cur = F.current_release(prefix)
    if a.release:
        target = prefix / "releases" / a.release
        if target not in rels:
            F.die(f"no complete release {a.release} in {prefix}/releases (llmt releases)")
    else:
        older = [r for r in rels if cur is None or F.rel_key(r) < F.rel_key(cur)]
        if not older:
            F.die("no release older than the current one")
        target = older[-1]
    F.switch_current(prefix, target)
    F.say(f"{prefix / 'current'} -> releases/{target.name}" + (f" (was {cur.name})" if cur else ""))


def cmd_gc(a) -> None:
    prefix = F.prefix_of(a)
    rels = F.releases_in(prefix, complete=False)
    cur = F.current_release(prefix)
    used = F.releases_in_use(prefix)
    complete = [r for r in rels if (r / "RELEASE.json").exists()]
    keep = set(complete[-max(a.keep, 1):]) | ({cur} if cur else set())
    drop = [r for r in rels if r not in keep and r.resolve() != cur and r.name not in used]
    orphan_pids = set()
    if Path("/proc").is_dir():
        orphan_pids = {f"process {e['pid']}" for e in F.scan_orphans(prefix)}
    for r in rels:
        if r.name in used and r not in keep:
            held = used[r.name]
            only_leftovers = all(h.split(" (")[0] in orphan_pids for h in held)
            F.say(f"  keeping {r.name}: in use ({', '.join(held[:3])}{', ...' if len(held) > 3 else ''})" +
                ("  -- only leftover workers of an ended server: llmt servers --stop ends them" if only_leftovers else ""))
    if not drop:
        F.say("  nothing to remove")
        return
    F.say("  to remove: " + ", ".join(r.name for r in drop))
    if not a.yes and not (sys.stdin.isatty() and F.yes("Remove them?", False)):
        F.say("  nothing removed (--yes to remove without asking)")
        return
    for r in drop:
        shutil.rmtree(r)
        F.say(f"  removed {r.name}")


