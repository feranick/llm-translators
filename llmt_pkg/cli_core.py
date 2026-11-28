"""llmt_pkg.cli_core — facade binding, core helpers, venv/git, llmt-runtime, env, and install."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

_TLS = threading.local()
_DEFAULT_NS: dict | None = None


class _FacadeProxy:
    """Live view of the active llmt module's globals so monkeypatches on any SourceFileLoader copy of L work."""

    def _ns(self) -> dict:
        ns = getattr(_TLS, "ns", None)
        if ns is None:
            ns = _DEFAULT_NS
        if ns is None:
            raise RuntimeError("llmt facade has not been bound")
        return ns

    def __getattr__(self, name: str):
        ns = object.__getattribute__(self, "_ns")()
        try:
            return ns[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value) -> None:
        ns = object.__getattribute__(self, "_ns")()
        ns[name] = value


F = _FacadeProxy()


def set_facade(namespace: dict) -> None:
    global _DEFAULT_NS
    _DEFAULT_NS = namespace


def bind_facade(fn, namespace: dict):
    """Wrap a function so calls through a specific llmt module instance resolve F against that module's globals."""
    def _wrapped(*args, **kwargs):
        prev = getattr(_TLS, "ns", None)
        _TLS.ns = namespace
        try:
            return fn(*args, **kwargs)
        finally:
            _TLS.ns = prev
    _wrapped.__name__ = getattr(fn, "__name__", "_wrapped")
    _wrapped.__qualname__ = getattr(fn, "__qualname__", _wrapped.__name__)
    _wrapped.__doc__ = getattr(fn, "__doc__", None)
    _wrapped.__wrapped__ = fn
    return _wrapped

# ---------------------------------------------------------------- small helpers

def say(msg: str = "") -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr, flush=True)


def die(msg: str, code: int = 1) -> None:
    print(f"llmt: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], check: bool = True, capture: bool = False, cwd: Path | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    if not capture:
        F.say("  $ " + " ".join(shlex.quote(str(c)) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=cwd, text=True, timeout=timeout,
                       capture_output=capture)
    if check and r.returncode != 0:
        err = (r.stderr or "").strip() if capture else ""
        F.die(f"command failed ({r.returncode}): {' '.join(map(str, cmd))}" + (f"\n{err}" if err else ""))
    return r


def git(*args: str, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    return F.run(["git", "-C", F.ROOT, *args], capture=capture, check=check)


def ask(prompt: str, default: str = "") -> str:
    d = f" [{default}]" if default else ""
    try:
        a = input(f"  {prompt}{d}: ").strip()
    except EOFError:
        a = ""
    return a or default


def yes(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        try:
            a = input(f"  {prompt} [{d}]: ").strip().lower()
        except EOFError:
            a = ""
        if not a:
            return default
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False


def load_setup() -> dict:
    s = {"installed": [], "extras": {}, "test": True, "mcp": {}}
    if F.SETUP_FILE.exists():
        try:
            s = json.loads(F.SETUP_FILE.read_text())
        except json.JSONDecodeError:
            F.warn(f"{F.SETUP_FILE} is not valid JSON: starting from defaults")
    if F.SHARED:  # what is installed is the release's business
        s["installed"] = [k for k in F.KEYS if k in F.release_info().get("keys", [])]
    return s


def save_setup(s: dict) -> None:
    s["llmt"] = F.__version__
    s["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
    F._io.write_json(F.SETUP_FILE, s, indent=1, trailing_newline=True)


def parse_keys(text: str | list[str]) -> list[str]:
    """'1 2 cfdt' or ['b3dt', 'feat'] -> keys in registry order; 'all' for every one."""
    items = text.replace(",", " ").split() if isinstance(text, str) else list(text)
    out = set()
    for it in items:
        if it == "all":
            out.update(F.KEYS)
        elif it.isdigit() and 1 <= int(it) <= len(F.KEYS):
            out.add(F.KEYS[int(it) - 1])
        elif it in F.REGISTRY:
            out.add(it)
        else:
            by_repo = [k for k, t in F.REGISTRY.items() if t["repo"] == it]
            if not by_repo:
                F.die(f"unknown translator '{it}' (known: {', '.join(F.KEYS)})")
            out.update(by_repo)
    return [k for k in F.KEYS if k in out]


def venv_python_version() -> str | None:
    if not F.VPY.exists():
        return None
    r = F.run([F.VPY, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"], capture=True, check=False)
    return r.stdout.strip() or None


def python_version(py: str) -> tuple[int, ...] | None:
    try:
        r = subprocess.run([py, "-c", "import sys; print(*sys.version_info[:3])"], capture_output=True, text=True, timeout=30)
        return tuple(int(x) for x in r.stdout.split()) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def default_python() -> str:
    """The interpreter running llmt if it is 3.10+, else the newest python3.1x found (macOS's
    /usr/bin/python3 is 3.9)."""
    if sys.version_info >= (3, 10):
        return sys.executable
    for minor in range(20, 9, -1):
        p = shutil.which(f"python3.{minor}")
        if p:
            return p
    for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        v = F.python_version(p) if os.path.exists(p) else None
        if v and v >= (3, 10):
            return p
    return sys.executable


# Runs in the venv's Python (3.10+). Per translator importable there: its code's __version__, the installed
# distribution's version, and the requirements (installed metadata + the checkout's pyproject.toml, for the chosen
# extras) that are neither installed nor importable. An editable install runs the checkout's code but gets its
# dependencies only when it is (re)installed: a checkout moved without reinstalling may need packages the venv lacks.
_VENV_REPORT = r'''
import importlib, importlib.metadata as md, importlib.util, json, os, sys
REG = json.loads(sys.argv[1])
try:
    from packaging.requirements import Requirement
except Exception:
    try:
        from pip._vendor.packaging.requirements import Requirement
    except Exception:
        Requirement = None
try:
    import tomllib
except ImportError:
    try:
        from pip._vendor import tomli as tomllib
    except Exception:
        tomllib = None

def norm(v):
    return tuple(int(x) if x.isdigit() else x for x in str(v).replace("-", ".").split("."))

def dist_of(pkg, repo):
    names = [repo]
    try:
        names += md.packages_distributions().get(pkg, [])
    except Exception:
        pass
    for n in names:
        try:
            return md.distribution(n)
        except md.PackageNotFoundError:
            pass
    return None

def have(name):
    for n in dict.fromkeys((name, name.replace("-", "_"), name.replace("_", "-"), name.lower())):
        try:
            return md.version(n)
        except md.PackageNotFoundError:
            pass
    return None

def importable(name):
    try:
        return importlib.util.find_spec(name.replace("-", "_").lower()) is not None
    except Exception:
        return False

def source_reqs(src, extras):
    if tomllib is None:
        return []
    try:
        with open(os.path.join(src, "pyproject.toml"), encoding="utf-8") as f:   # loads(str): tomllib and every tomli
            proj = tomllib.loads(f.read()).get("project", {})
    except Exception:
        return []
    reqs = list(proj.get("dependencies", []))
    for e in extras:
        reqs += proj.get("optional-dependencies", {}).get(e, [])
    return reqs

out = {}
for k, (pkg, repo, extras, src) in REG.items():
    try:
        m = importlib.import_module(pkg)
    except Exception:
        continue
    r = {"version": getattr(m, "__version__", "?"), "missing": [], "outdated": []}
    d = dist_of(pkg, repo)
    reqs = source_reqs(src, extras)
    if d is not None:
        r["dist"] = d.metadata["Name"]
        r["dist_version"] = d.version
        r["stale"] = r["version"] != "?" and norm(d.version) != norm(r["version"])
        if not reqs:          # the checkout's pyproject says what the code needs; the installed metadata may be older
            reqs = list(d.requires or [])
    if Requirement is not None:
        seen = set()
        for s in reqs:
            try:
                q = Requirement(s)
            except Exception:
                continue
            if q.marker is not None and not any(q.marker.evaluate({"extra": e}) for e in [""] + list(extras)):
                continue
            v = have(q.name)
            if v is None:
                miss, kind = (None if importable(q.name) else q.name + str(q.specifier)), "missing"
            elif q.specifier and not q.specifier.contains(v, prereleases=True):
                miss, kind = f"{q.name} {v}, needs {q.specifier}", "outdated"      # installed, but too old (or new)
            else:
                miss = None
            if miss and miss not in seen:
                seen.add(miss)
                r[kind].append(miss)
    out[k] = r
print(json.dumps(out))
'''


def install_extras(key: str, setup: dict) -> list[str]:
    """The extras a translator is installed with: its own, the test tools if chosen, the optional ones chosen
    (a release: its own and the test tools)."""
    t = F.REGISTRY[key]
    test = t.get("test_extra") if (F.SHARED or setup.get("test", True)) else None
    return list(t["extras"]) + ([test] if test else []) + \
        ([] if F.SHARED else [e for e in setup.get("extras", {}).get(key, []) if e in t["optional_extras"]])


def venv_report(setup: dict | None = None) -> dict[str, dict]:
    """key -> {version (the code's), dist_version (installed), stale, missing [requirements]} for the translators
    importable from the venv (one Python call for all)."""
    if not F.VPY.exists():
        return {}
    setup = F.load_setup() if setup is None else setup
    reg = {k: [t["package"], t["repo"], F.install_extras(k, setup), str(F.ROOT / t["repo"])] for k, t in F.REGISTRY.items()}
    r = F.run([F.VPY, "-c", F._VENV_REPORT, json.dumps(reg)], capture=True, check=False)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}


def installed_in_venv() -> dict[str, str]:
    """key -> version for the translators importable from the venv."""
    return {k: r.get("version", "?") for k, r in F.venv_report().items()}


def reinstall_needed(key: str, rep: dict, state: str) -> dict:
    """{} when the installed translator matches its code, else {reinstall, problem, fix, missing}."""
    parts = []
    if rep.get("stale"):
        parts.append(f"installed as {rep.get('dist_version')}, code {rep.get('version')}")
    if rep.get("missing"):
        parts.append("missing " + ", ".join(rep["missing"]))
    if rep.get("outdated"):
        parts.append("installed but not the version the code needs: " + "; ".join(rep["outdated"]))
    if not parts:
        return {}
    if F.SHARED:
        fix = "the admin rebuilds the release: sudo llmt deploy"
    elif state == "moved":       # llmt update would put the pinned commit back; install keeps this checkout
        fix = f"llmt install {key}"
    else:
        fix = f"llmt update {key} --no-pull"
    return {"reinstall": True, "problem": "; ".join(parts), "fix": fix}


_GIT_WARNED = False


def git_trouble(stderr: str, fatal: bool = False) -> None:
    """Says why git failed in this checkout, once (e.g. 'dubious ownership' when the checkout belongs to
    another user, such as root after 'sudo git clone')."""
    msg = (stderr or "git failed").strip().splitlines()
    text = msg[0] if msg else "git failed"
    if "dubious ownership" in (stderr or ""):
        owner = ""
        try:
            import pwd
            owner = pwd.getpwuid(F.ROOT.stat().st_uid).pw_name
        except (ImportError, KeyError, OSError):
            pass
        text = (f"git refuses this checkout: it belongs to {owner or 'another user'}, not to you. Run llmt as "
                f"{owner or 'its owner'} (e.g. sudo ./llmt ...), or trust it: git config --global --add "
                f"safe.directory {F.ROOT}")
    if fatal:
        F.die(text)
    if not F._GIT_WARNED:
        F.warn(text)
        F._GIT_WARNED = True


def submodule_states() -> dict[str, tuple[str, str]]:
    """repo path -> (state, commit); state: pinned | moved | absent | conflict (a release: release | absent)."""
    if F.SHARED:
        info = F.release_info()
        out = {t["repo"]: (("release", info.get("commits", {}).get(t["repo"], "")[:7]) if k in info.get("keys", [])
                           else ("absent", "")) for k, t in F.REGISTRY.items()}
        if F.RUNTIME:
            c = info.get("commits", {}).get(F.RUNTIME["repo"], "")
            out[F.RUNTIME["repo"]] = ("release", c[:7]) if c else ("absent", "")
        return out
    r = F.git("submodule", "status", check=False)
    if r.returncode != 0:
        F.git_trouble(r.stderr)
    out = {}
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        flag, rest = line[0], line[1:].split()
        state = {" ": "pinned", "+": "moved", "-": "absent", "U": "conflict"}.get(flag, "?")
        out[rest[1]] = (state, rest[0][:7])
    return out


# ---------------------------------------------------------------- llmt-runtime (docs/SHARED.md, "The runtime")
# Floors only: a translator declares llmt-runtime>=X (no upper bound) and the runtime stays backward compatible. One
# runtime per venv, at the umbrella's pin; every translator's floor must be at or below it, else install, update and
# deploy stop (a translator's new floor needs the runtime's pin moved first: llmt pin runtime).

RUNTIME_DEP = re.compile(r"""["']\s*llmt[-_]runtime\s*>=\s*([0-9][0-9A-Za-z.]*)""", re.I)
VERSION_LINE = re.compile(r"""^__version__\s*=\s*["']([^"']+)""", re.M)


def vnorm(v: str) -> tuple:
    """A version as pip compares it: 2026.11.09.2 == 2026.11.9.2 < 2026.11.10.1 (numeric parts as numbers)."""
    return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.+-]", str(v).strip()) if x != "")


def runtime_repo() -> str | None:
    return F.RUNTIME["repo"] if F.RUNTIME else None


def runtime_floor(src: Path) -> str | None:
    """The llmt-runtime floor a translator's pyproject.toml declares (llmt-runtime>=X), or None."""
    try:
        m = F.RUNTIME_DEP.search((Path(src) / "pyproject.toml").read_text())
    except OSError:
        return None
    return m.group(1) if m else None


def runtime_version_at(root: Path | None = None) -> str | None:
    """The version of the llmt-runtime checked out (or exported) under root; None when it is not there."""
    root = F.ROOT if root is None else root
    if not F.RUNTIME:
        return None
    try:
        m = F.VERSION_LINE.search((Path(root) / F.RUNTIME["repo"] / F.RUNTIME["package"] / "__init__.py").read_text())
    except OSError:
        return None
    return m.group(1) if m else None


def runtime_floors(keys: list[str], root: Path | None = None) -> dict[str, str]:
    """{key: floor} of the translators (checked out under root) that need llmt-runtime."""
    root = F.ROOT if root is None else root
    out = {}
    for k in keys:
        f = F.runtime_floor(Path(root) / F.REGISTRY[k]["repo"])
        if f:
            out[k] = f
    return out


def runtime_problems(keys: list[str], root: Path | None = None) -> list[str]:
    """Why these translators cannot be installed with the runtime under root: it is not there, or a floor is above
    it (compared as pip does). [] when they agree, or none of them needs it."""
    root = F.ROOT if root is None else root
    floors = F.runtime_floors(keys, root)
    if not floors:
        return []
    need = ", ".join(f"{k} (>={f})" for k, f in floors.items())
    if not F.RUNTIME:
        return [f"{need} need llmt-runtime, but translators.json has no 'runtime' entry"]
    rv = F.runtime_version_at(root)
    if rv is None:
        return [f"{need} need llmt-runtime, which is not checked out: git submodule update --init {F.RUNTIME['repo']}"]
    return [f"{k} needs llmt-runtime>={f}, but the umbrella pins {rv}: llmt pin runtime --commit (after pushing "
            f"llmt-runtime {f} or later), or pin {k} back" for k, f in floors.items() if F.vnorm(rv) < F.vnorm(f)]


def runtime_specs(root: Path | None = None) -> list[str]:
    """pip arguments installing the runtime under root (first, so pip satisfies every floor with this copy and
    never looks online); [] when it is not there."""
    root = F.ROOT if root is None else root
    if not F.RUNTIME or not (Path(root) / F.RUNTIME["repo"] / "pyproject.toml").exists():
        return []
    return ["-e", str(Path(root) / F.RUNTIME["repo"])]


def runtime_registered() -> bool:
    """llmt-runtime is a submodule of this checkout (.gitmodules)."""
    if not F.RUNTIME or F.SHARED:
        return False
    r = F.git("config", "-f", ".gitmodules", "--get", f"submodule.{F.RUNTIME['repo']}.path", check=False)
    return bool(r.stdout.strip())


def split_runtime(items) -> tuple[bool, list[str]]:
    """('runtime' or the runtime's repo among the arguments, the other arguments)."""
    items = items.replace(",", " ").split() if isinstance(items, str) else list(items or [])
    names = {"runtime"} | ({F.RUNTIME["repo"]} if F.RUNTIME else set())
    return any(i in names for i in items), [i for i in items if i not in names]


def runtime_status(keys: list[str]) -> dict | None:
    """llmt status: the runtime's pin, the version on disk and in the venv, the floors, and problems."""
    if not F.RUNTIME:
        return None
    repo = F.RUNTIME["repo"]
    if F.SHARED:
        r_ = F.release_info().get("runtime") or {}
        state, commit = ("release", (r_.get("commit") or "")[:7]) if r_ else ("absent", "")
    else:
        state, commit = F.submodule_states().get(repo, ("absent", ""))
    installed = dist = None
    if F.VPY.exists():
        # the code's version, and pip's record of the install: an editable install runs the new code but keeps the
        # version it was installed with, which is what the translators' floors are checked against (2026.11.18.3:
        # the Mac showed rt 2026.11.18.5 while feat and lmpt saw 2026.11.18.4)
        r = F.run([F.VPY, "-c", "import llmt_runtime\ntry:\n from importlib.metadata import version; d = version('llmt-runtime')\n"
                            "except Exception:\n d = ''\nprint(llmt_runtime.__version__); print(d)"],
                capture=True, check=False)
        lines = r.stdout.strip().splitlines() if r.returncode == 0 else []
        installed = (lines[0].strip() or None) if lines else None
        dist = (lines[1].strip() or None) if len(lines) > 1 else None
    here = [k for k in keys if (F.ROOT / F.REGISTRY[k]["repo"] / "pyproject.toml").exists()]
    return {"repo": repo, "submodule": state, "commit": commit, "version": F.runtime_version_at(),
            "installed": installed, "dist_version": dist, "floors": F.runtime_floors(here),
            "problems": F.runtime_problems(here)}


def with_uses(keys: list[str], interactive: bool, assume_yes: bool) -> list[str]:
    """Adds the translators the chosen ones use (b3dt for feat, ...), asking when interactive."""
    chosen, declined = set(keys), set()
    changed = True
    while changed:
        changed = False
        for k in [k for k in F.KEYS if k in chosen]:
            for u, why in F.REGISTRY[k]["uses"].items():
                if u in chosen or u in declined:
                    continue
                if interactive:
                    add = F.yes(f"{k} uses {u} ({why}). Install {u} too?", True)
                else:
                    add = assume_yes
                    if not add:
                        F.say(f"  note: {k} can use {u} ({why}); add it with: llmt install {u}")
                if add:
                    chosen.add(u)
                    changed = True
                else:
                    declined.add(u)
    return [k for k in F.KEYS if k in chosen]


# ---------------------------------------------------------------- the env file

def env_read(path: Path | None = None) -> dict[str, str]:
    path = path or F.ENV_FILE
    vals = {}
    try:
        text = path.read_text() if path.exists() else ""
    except OSError:
        text = ""
    if text:
        for line in text.splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
            if m:
                v = m.group(2).strip()
                try:
                    v = " ".join(shlex.split(v)) if v else ""
                except ValueError:
                    pass
                vals[m.group(1)] = v
    return vals


def env_problems(path: Path) -> list[str]:
    """Lines of a settings file the shell would misread: a value with spaces and no quotes runs its second word
    as a command (e.g. CFDT_SLURM_ARGS=--mem=8G --nodelist=x: "--nodelist=x: not found", and the variable is lost)."""
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for i, line in enumerate(lines, 1):
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        m = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", t)
        if not m:
            out.append(f"{path}:{i}: not VAR=value: {t[:80]}")
            continue
        val = m.group(2)
        try:
            words = shlex.split(val, comments=True)
        except ValueError as exc:
            out.append(f"{path}:{i}: {m.group(1)}: {exc}")
            continue
        if len(words) > 1:
            out.append(f"{path}:{i}: {m.group(1)} has spaces without quotes: write "
                       f"{m.group(1)}={shlex.quote(' '.join(words))}")
    return out


def env_effective() -> dict[str, str]:
    """The settings as bin/run loads them: the machine's file, then the user's, then (a release) the machine's caps."""
    sysv = F.env_read(F.SYSTEM_ENV) if F.SYSTEM_ENV != F.ENV_FILE else {}
    v = {**sysv, **F.env_read(F.ENV_FILE)}
    if F.SHARED:
        v.update({k: x for k, x in sysv.items() if "_MAX_" in k})
    return v


def env_template() -> str:
    if F.ENV_FILE == F.SYSTEM_ENV:
        head = ["# llm-translators: settings for this machine, for every user and every install on it (docs/SHARED.md).",
                "# Sourced first by bin/run, bin/mcp and bin/activate; a user's own file comes after it, but the",
                "# caps (*_MAX_*) here always win for a shared release. Only the admin may write this file."]
    elif F.SHARED:
        head = ["# llm-translators: your own settings, sourced after the machine's " + str(F.SYSTEM_ENV) + ".",
                "# Shell syntax, KEY=value. The machine's caps (*_MAX_*) always win (docs/SHARED.md)."]
    else:
        head = ["# llm-translators: settings for this machine (sourced by bin/run, bin/mcp and bin/activate).",
                "# Shell syntax, KEY=value. Not tracked by git. The MCP servers do not read ~/.bashrc",
                "# (ssh runs them in a non-interactive shell), so put backend paths here.",
                f"# A machine-wide {F.SYSTEM_ENV}, if there is one, is loaded before this file."]
    lines = head + [
        "",
        "# Extra folders for executables, e.g. Homebrew on macOS:",
        "# PATH=/opt/homebrew/bin:$PATH",
        "",
    ]
    for k, t in F.REGISTRY.items():
        if not t["env"]:
            continue
        lines.append(f"# --- {k} ({t['repo']})")
        for var, what in t["env"].items():
            lines.append(f"# {var + '=':17} # {what}")
        lines.append("")
    return "\n".join(lines)


def env_set(updates: dict[str, str]) -> None:
    """Sets (or comments out, for '') variables in config/env, keeping the rest of the file."""
    F.ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    text = F.ENV_FILE.read_text() if F.ENV_FILE.exists() else F.env_template()
    lines = text.splitlines()
    for var, val in updates.items():
        new = f"{var}={shlex.quote(val)}" if val else None
        hit = None
        for i, line in enumerate(lines):
            if re.match(rf"\s*(?:export\s+)?{var}=", line):
                hit = i
                break
        if hit is None:
            for i, line in enumerate(lines):
                if re.match(rf"\s*#\s*{var}=", line):
                    hit = i
                    break
        if new is None:
            if hit is not None and not lines[hit].lstrip().startswith("#"):
                lines[hit] = "# " + lines[hit]
        elif hit is not None:
            lines[hit] = new
        else:
            lines.append(new)
    F.ENV_FILE.write_text("\n".join(lines) + "\n")


def ensure_env_file() -> None:
    if not F.ENV_FILE.exists():
        F.ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        F.ENV_FILE.write_text(F.env_template() + "\n")


# ---------------------------------------------------------------- install

def make_venv(python: str | None) -> None:
    if F.VPY.exists():
        F.say(f"  venv: {F.VENV} (Python {F.venv_python_version()})")
        return
    py = python or F.default_python()
    v = F.python_version(py)
    if v is None:
        F.die(f"cannot run {py}")
    if v < (3, 10):
        F.die(f"{py} is Python {'.'.join(map(str, v))}: 3.10 or later is needed (llmt install --python PATH)")
    F.say(f"  creating the venv with {py} (Python {'.'.join(map(str, v))})")
    F.run([py, "-m", "venv", "--prompt", "llm-translators", F.VENV])
    F.run([F.VPY, "-m", "pip", "install", "--quiet", "--upgrade", "pip"])


def checkout(keys: list[str]) -> None:
    paths = [F.REGISTRY[k]["repo"] for k in keys]
    states = F.submodule_states()
    todo = [p for p in paths if states.get(p, ("absent",))[0] == "absent"]
    if todo:
        F.git("submodule", "update", "--init", "--", *todo, capture=False)
    for p in paths:
        if not (F.ROOT / p / "pyproject.toml").exists():
            F.die(f"{p} is not checked out (git submodule update --init {p})")
    # the runtime, when a translator needs it and it is not checked out yet
    rt = F.runtime_repo()
    if rt and F.runtime_floors(keys) and states.get(rt, ("absent",))[0] == "absent" and F.runtime_registered():
        F.git("submodule", "update", "--init", "--", rt, capture=False)


def pip_install(keys: list[str], setup: dict, upgrade: bool = False) -> None:
    """The translators, with llmt-runtime first in the same pip command (pip satisfies each translator's floor with
    the local copy). Stops when a floor is above the runtime's pin."""
    probs = F.runtime_problems(keys)
    if probs:
        F.die("llmt-runtime does not fit:\n  " + "\n  ".join(probs))
    specs = F.runtime_specs()
    for k in keys:
        specs += ["-e", f"{F.ROOT / F.REGISTRY[k]['repo']}[{','.join(F.install_extras(k, setup))}]"]
    cmd = [F.VPY, "-m", "pip", "install"] + (["--upgrade"] if upgrade else []) + specs
    F.run(cmd)


def gmsh_fixup(keys: list[str], interactive: bool, link: bool | None) -> None:
    """Linux on ARM: PyPI has no Gmsh wheels; the system's python3-gmsh can be linked into the venv."""
    needs = [k for k in keys if any(b["key"] == "gmsh" for b in F.REGISTRY[k]["backends"])]
    if not needs:
        return
    r = F.run([F.VPY, "-c", "import gmsh"], capture=True, check=False)
    if r.returncode == 0:
        return
    sysmod = Path("/usr/lib/python3/dist-packages/gmsh.py")
    vv = F.venv_python_version() or ""
    site = F.VENV / "lib" / f"python{'.'.join(vv.split('.')[:2])}" / "site-packages"
    sys_py = F.python_version("/usr/bin/python3") if Path("/usr/bin/python3").exists() else None
    same = sys_py is not None and ".".join(map(str, sys_py[:2])) == ".".join(vv.split(".")[:2])
    if sysmod.exists() and same and site.is_dir():
        do = link if link is not None else (F.yes(f"Gmsh is not in the venv; link the system's {sysmod} into it?", True)
                                            if interactive else False)
        if do:
            dst = site / "gmsh.py"
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            dst.symlink_to(sysmod)
            ok = F.run([F.VPY, "-c", "import gmsh; print(gmsh.__version__)"], capture=True, check=False)
            F.say(f"  linked {dst} -> {sysmod}: " + (f"Gmsh {ok.stdout.strip()}" if ok.returncode == 0 else "import still fails"))
            return
        F.say(f"  Gmsh: link it with: llmt install --link-system-gmsh {' '.join(keys)}")
        return
    why = ("the venv's Python differs from the system's" if sysmod.exists() and not same
           else "no Gmsh wheel for this platform and no system python3-gmsh")
    F.warn(f"Gmsh is not importable in the venv ({why}): see {F.BACKENDS_MD}#gmsh")


def do_install(keys: list[str], setup: dict, python: str | None, interactive: bool, link_gmsh: bool | None,
               upgrade: bool = False) -> None:
    F.say(f"\nInstalling {', '.join(keys)} into {F.VENV}")
    F.make_venv(python)
    F.checkout(keys)
    F.pip_install(keys, setup, upgrade)
    F.gmsh_fixup(keys, interactive, link_gmsh)
    setup["installed"] = [k for k in F.KEYS if k in set(setup.get("installed", [])) | set(keys)]
    F.save_setup(setup)
    F.ensure_env_file()
    F.say("  done.")


