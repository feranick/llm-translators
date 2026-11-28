"""llmt_pkg.cli_status — shell alias management and translator status reporting."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .cli_core import F

# ---------------------------------------------------------------- shell alias

ALIAS_NAME = "llmt-venv"
ALIAS_BEGIN = "# >>> llm-translators >>>"
ALIAS_END = "# <<< llm-translators <<<"
RC_FILES = [".bashrc", ".bash_aliases", ".bash_profile", ".profile", ".zshrc"]
_OLD_ALIAS = re.compile(r"^\s*alias\s+([A-Za-z0-9_.-]+)=(['\"]?)\s*(?:source|\.)\s+(\S*(?:%s)/\.venv/bin/activate)\s*\2\s*$"
                        % "|".join(re.escape(t["repo"]) for t in F.REGISTRY.values()))


def default_rc() -> Path:
    return Path.home() / (".zshrc" if os.path.basename(os.environ.get("SHELL", "")) == "zsh" else ".bashrc")


def alias_line(name: str) -> str:
    try:
        p = "~/" + str(F.ENTRY_ROOT.relative_to(Path.home()))
    except ValueError:
        p = str(F.ENTRY_ROOT)
    if re.search(r"[^\w@%+=:,./~-]", p):
        return f"alias {name}='source \"{F.ENTRY_ROOT}/bin/activate\"'"
    return f"alias {name}='source {p}/bin/activate'"


def old_aliases() -> list[tuple[Path, int, str, str]]:
    """Aliases in the shell startup files that activate a translator's own venv (the earlier layout,
    e.g. alias cad='source ~/Software/build123d-translator/.venv/bin/activate')."""
    out = []
    for f in F.RC_FILES:
        p = Path.home() / f
        try:
            lines = p.read_text().splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(lines):
            m = F._OLD_ALIAS.match(line)
            if m:
                out.append((p, i, m.group(1), m.group(3)))
    return out


def install_alias(name: str, rc: Path, comment_old: bool) -> None:
    """Writes 'alias NAME=source <root>/bin/activate' in a marked block of rc (replacing an earlier
    block) and comments out the old translator-venv aliases. Each changed file is backed up first."""
    stamp = f"{_dt.datetime.now():%Y%m%d-%H%M%S}"
    old = F.old_aliases() if comment_old else []
    files = sorted({p for p, *_ in old} | {rc})
    for f in files:
        text = f.read_text() if f.exists() else ""
        lines = text.splitlines()
        new = list(lines)
        for p, i, oname, path in old:
            if p == f:
                new[i] = f"# {lines[i]}   # replaced by '{name}' (llm-translators)"
                F.say(f"  {f}: commented out the old alias '{oname}' ({path})")
        if f == rc:
            if F.ALIAS_BEGIN in new and F.ALIAS_END in new:
                a, b = new.index(F.ALIAS_BEGIN), new.index(F.ALIAS_END)
                new = new[:a] + new[b + 1:]
                while new and not new[-1].strip():
                    new.pop()
            block = [F.ALIAS_BEGIN, "# the llm-translators venv and its settings", F.alias_line(name), F.ALIAS_END]
            new += ([""] if new else []) + block
            F.say(f"  {f}: {F.alias_line(name)}")
        if new != lines:
            if f.exists():
                shutil.copy2(f, f.with_name(f.name + f".bak-llmt-{stamp}"))
            f.write_text("\n".join(new) + "\n")
    F.say(f"  Open a new shell (or 'source {rc}'), then '{name}' activates the environment; 'deactivate' leaves it.")


def alias_interactive(setup: dict) -> None:
    old = F.old_aliases()
    prev = setup.get("alias", {})
    F.say("\nShell alias")
    for p, i, oname, path in old:
        F.say(f"  {p} line {i + 1}: alias '{oname}' activates {path} (the earlier layout)")
    if not F.yes("Add an alias that activates llm-translators' venv to your shell startup file?", bool(old) or not prev):
        return
    name = F.ask("alias name", prev.get("name", F.ALIAS_NAME))
    rc = Path(F.ask("in", prev.get("rc", str(F.default_rc())))).expanduser()
    comment = bool(old) and F.yes(f"Comment out the old alias{'es' if len(old) > 1 else ''} ({', '.join(o[2] for o in old)})?", True)
    F.install_alias(name, rc, comment)
    setup["alias"] = {"name": name, "rc": str(rc)}
    F.save_setup(setup)


# ---------------------------------------------------------------- status

def tool_status(key: str, timeout: float = 120) -> dict | None:
    t = F.REGISTRY[key]
    if not t["status"]:
        return None
    try:
        r = subprocess.run([str(F.ROOT / "bin" / "run"), t["cli"], "status"], capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout) if r.returncode == 0 else {"_error": (r.stderr or r.stdout).strip()[-300:]}
    except subprocess.TimeoutExpired:
        return {"_error": f"'{t['cli']} status' timed out"}
    except json.JSONDecodeError:
        return {"_error": f"'{t['cli']} status' did not print JSON"}


def backend_found(val) -> tuple[bool, str]:
    if val is None or val is False:
        return False, "not found"
    if isinstance(val, dict):
        if val.get("error"):
            return False, str(val["error"])
        for k in ("version", "exe", "foamRun", "bashrc"):
            if val.get(k):
                return True, str(val[k])
        return True, "found"
    if isinstance(val, str) and val.startswith("/") and not os.path.exists(val):
        return False, f"{val} does not exist"
    return True, str(val)


def backend_report(key: str, st: dict | None) -> list[tuple[str, bool, str, dict]]:
    out = []
    for b in F.REGISTRY[key]["backends"]:
        if st is None or "_error" in st:
            out.append((b["name"], False, (st or {}).get("_error", "no status"), b))
        else:
            ok, what = F.backend_found(st.get(b["key"]))
            out.append((b["name"], ok, what, b))
    return out


def status_data(keys: list[str] | None = None) -> dict:
    setup = F.load_setup()
    rep = F.venv_report(setup)
    inst = {k: r.get("version", "?") for k, r in rep.items()}
    subs = F.submodule_states()
    keys = keys or F.KEYS
    data = {"llmt": F.__version__, "root": str(F.ROOT), "venv": str(F.VENV) if F.VPY.exists() else None,
            "python": F.venv_python_version(), "translators": {},
            "mode": "release" if F.SHARED else "checkout", "release": F.release_info() if F.SHARED else None,
            "commit": F.bundle_commit(),
            "settings": [str(f) for f in ([F.SYSTEM_ENV] if F.SYSTEM_ENV.exists() else []) + [F.ENV_FILE] if f.exists()]}
    si = F.slurm_info()
    if si:
        data["slurm"] = {**si, "jobs": F.slurm_jobs()}
    for k in keys:
        t = F.REGISTRY[k]
        state, commit = subs.get(t["repo"], ("absent", ""))
        d = {"repo": t["repo"], "submodule": state, "commit": commit, "version": inst.get(k),
             "selected": k in setup.get("installed", [])}
        if k in inst:
            d["installed_as"] = rep[k].get("dist_version")
            d["missing"] = rep[k].get("missing", [])
            d["outdated"] = rep[k].get("outdated", [])
            d["reinstall"] = False
            d.update(F.reinstall_needed(k, rep[k], state))
            st = F.tool_status(k)
            d["backends"] = {name: {"found": ok, "detail": what} for name, ok, what, _ in F.backend_report(k, st)}
            d["status"] = st
            ex = F.REGISTRY[k].get("executor")
            if ex:
                want = F.env_effective().get(f"{ex['prefix']}_EXECUTOR", "local")
                d["executor"] = {"setting": want, "supported": isinstance(st, dict) and "executor" in st,
                                 "reported": (st or {}).get("executor") if isinstance(st, dict) else None}
        data["translators"][k] = d
    data["runtime"] = F.runtime_status(keys)
    return data


def print_status(data: dict, verbose: bool) -> None:
    if data.get("mode") == "release":
        rel = data.get("release") or {}
        F.say(f"llm-translators shared release {rel.get('release', '?')} = commit {data.get('commit') or '?'} "
            f"({data['root']}; llmt {data['llmt']}, built {rel.get('created', '?')} by {rel.get('built_by', '?')})")
    else:
        F.say(f"llm-translators {data['llmt']}, commit {data.get('commit') or '?'}  ({data['root']})")
    if data.get("settings"):
        F.say("settings: " + ", then ".join(data["settings"]))
        for f in data["settings"]:
            for prob in F.env_problems(Path(f)):
                F.say(f"  ! {prob}")
    F.say(f"venv: {data['venv'] or 'none (llmt setup)'}" + (f"  Python {data['python']}" if data["python"] else ""))
    F.say("")
    F.say(f"  {'key':5} {'version':14} {'commit':8} {'submodule':10} backends")
    for k, d in data["translators"].items():
        if not d["version"]:
            note = ("not in this release" if data.get("mode") == "release" else
                    "not installed" if d["submodule"] == "absent" else "checked out, not installed")
            F.say(f"  {k:5} {'-':14} {d['commit'] or '-':8} {d['submodule']:10} {note}")
            continue
        bes = d.get("backends", {})
        parts = [f"{n}: {'ok' if v['found'] else 'MISSING'}" for n, v in bes.items()] or ["none needed"]
        F.say(f"  {k:5} {d['version']:14} {d['commit']:8} {d['submodule']:10} " + "; ".join(parts))
        if d.get("reinstall"):
            F.say(f"{'':8}! {k}: {d['problem']}: run {d['fix']}")
        for n, v in bes.items():
            if verbose or (not v["found"] and v["detail"] != "not found"):
                F.say(f"{'':43}{n}: {v['detail']}")
        ex = d.get("executor")
        if ex and (ex["setting"] != "local" or ex["supported"]):
            if ex["setting"] == "slurm" and not ex["supported"]:
                F.say(f"{'':43}runs: {k.upper()} executor 'slurm' set, but this version ignores it (docs/EXECUTION.md)")
            else:
                F.say(f"{'':43}runs: {ex['setting']}" + (" (SLURM jobs)" if ex["setting"] == "slurm" else ""))
        if verbose and d.get("status"):
            F.say("  " + json.dumps(d["status"], indent=1).replace("\n", "\n  "))
    rt = data.get("runtime")
    if rt and (rt["submodule"] != "absent" or rt["floors"]):
        ver = rt.get("installed") or rt.get("version") or "-"
        need = ", ".join(f"{k} >={f}" for k, f in rt["floors"].items()) or "no translator yet"
        F.say(f"  {'rt':5} {ver:14} {rt['commit'] or '-':8} {rt['submodule']:10} llmt-runtime; needed by: {need}")
        if rt.get("installed") and rt.get("version") and F.vnorm(rt["installed"]) != F.vnorm(rt["version"]):
            F.say(f"{'':8}! llmt-runtime: the venv has {rt['installed']}, the checkout {rt['version']}: llmt update --no-pull")
        elif rt.get("dist_version") and rt.get("installed") and F.vnorm(rt["dist_version"]) != F.vnorm(rt["installed"]):
            F.say(f"{'':8}! llmt-runtime: installed as {rt['dist_version']}, code {rt['installed']} (the translators check "
                f"their floors against {rt['dist_version']}): llmt update --no-pull")
        used = {k: ((d.get("status") or {}).get("executor") or {}).get("runtime")
                for k, d in data["translators"].items() if isinstance(d.get("status"), dict)}
        for k, v in used.items():
            if v and rt.get("installed") and F.vnorm(v) != F.vnorm(rt["installed"]):
                F.say(f"{'':8}! {k} reports llmt-runtime {v}, the venv has {rt['installed']}")
        for p_ in rt.get("problems", []):
            F.say(f"{'':8}! {p_}")
    sl = data.get("slurm")
    if sl:
        jobs = sl.get("jobs", [])
        run_ = sum(1 for j in jobs if j["state"] == "RUNNING")
        F.say(f"\nSLURM: {sl.get('cpus', '?')} CPUs, {sl.get('cpus_allocated', '?')} in use; translator jobs: "
            f"{run_} running, {len(jobs) - run_} waiting (llmt jobs)")
        for n in F.slurm_notes(sl):
            F.say(f"  ! {n}")
    missing = [(k, n) for k, d in data["translators"].items() for n, v in d.get("backends", {}).items() if not v["found"]]
    if missing:
        F.say(f"\nMissing backends are installed separately: see {F.BACKENDS_MD}. Paths go in config/env (llmt env --edit).")
    moved = [k for k, d in data["translators"].items() if d["submodule"] == "moved"]
    if moved:
        F.say(f"\nNot at the commit the umbrella pins: {', '.join(moved)} (llmt update to go back, or commit the new pins).")
    redo = [k for k, d in data["translators"].items() if d.get("reinstall")]
    if redo:
        F.say(f"\nThe code of {', '.join(redo)} moved without a reinstall, so the venv may lack its dependencies "
            f"(their tools can fail with ModuleNotFoundError). Fix: " +
            "; ".join(sorted({data['translators'][k]['fix'] for k in redo})))


