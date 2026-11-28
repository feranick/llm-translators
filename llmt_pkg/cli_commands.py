"""llmt_pkg.cli_commands — router CLI commands, top-level llmt subcommands, and main()."""
from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from .cli_core import F

# ---------------------------------------------------------------- the router (docs/ROUTER.md)

def host_overview(h: dict) -> dict:
    """{key: version} of the translators installed at a router machine (None: unreachable)."""
    r_ = h["root"].rstrip("/")
    r_ = '"$HOME' + r_[1:] + '"' if r_.startswith("~") else shlex.quote(r_)
    script = f'r={r_}; python3 "$r/llmt" status --json'
    cmd = ([F.ssh_exe(), *F.SSH_OPTS, "-o", "ConnectTimeout=10", h["ssh"], script] if h.get("ssh")
           else ["sh", "-c", script])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        data = json.loads(r.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return {k: d.get("version") for k, d in data.get("translators", {}).items() if d.get("version")}


_OVERVIEW: dict = {}


def router_overview(setup: dict) -> dict:
    out = {}
    for h in (setup.get("router") or {}).get("hosts", []):
        key = (h["name"], h.get("ssh"), h["root"])
        if key not in F._OVERVIEW:
            F._OVERVIEW[key] = F.host_overview(h)
        out[h["name"]] = F._OVERVIEW[key] or {}
    return out


def router_hosts_interactive(setup: dict) -> None:
    rc = setup.setdefault("router", {})
    hosts = rc.setdefault("hosts", [])
    while True:
        F.say("\n  Router machines:")
        if not hosts:
            F.say("    (none yet)")
        for h in hosts:
            ov = F._OVERVIEW.pop((h["name"], h.get("ssh"), h["root"]), None) or F.host_overview(h)
            F._OVERVIEW[(h["name"], h.get("ssh"), h["root"])] = ov
            tr = "unreachable" if ov is None else (", ".join(f"{k} {v}" for k, v in ov.items()) or "no translators")
            flags = [f for f, on in (("preferred", h["name"] in rc.get("prefer", [])),
                                     ("excluded", h["name"] in rc.get("exclude", []))) if on]
            sp = rc.get("speed", {}).get(h["name"])
            F.say(f"    {h['name']:10} {h.get('ssh') or '(this machine)'}:{h['root']}  {tr}"
                + (f"  [{', '.join(flags)}]" if flags else "") + (f"  speed {sp}" if sp else ""))
        a = F.ask("[a]dd, [r]emove, [p]refer, e[x]clude, [s]peed, [d]one", "a" if not hosts else "d").lower()[:1]
        if a == "a":
            ssh = F.ask("ssh user@host (empty: this machine)", "")
            name = F.ask("short name", (ssh.split("@")[-1].split(".")[0] if ssh else platform.node().split(".")[0]) or "local")
            guess = str(F.ROOT) if not ssh else "~/Software/llm-translators"
            if ssh:
                info = F.probe(ssh, guess)
                if info and not info.get("llmt") and info.get("shared"):
                    guess = info["shared"]
                    F.say(f"  {ssh} has a shared install: {guess}")
            root = F.ask("llm-translators folder there", guess)
            hosts[:] = [h for h in hosts if h["name"] != name] + [{"name": name, "ssh": ssh, "root": root}]
        elif a == "r":
            n = F.ask("machine to remove", "")
            hosts[:] = [h for h in hosts if h["name"] != n]
        elif a == "p":
            rc["prefer"] = [x for x in F.ask("preferred machines, in order (comma-separated)",
                                           ",".join(rc.get("prefer", []))).replace(" ", "").split(",") if x]
        elif a == "x":
            rc["exclude"] = [x for x in F.ask("excluded machines (comma-separated)",
                                            ",".join(rc.get("exclude", []))).replace(" ", "").split(",") if x]
        elif a == "s":
            cur = ",".join(f"{k}={v}" for k, v in rc.get("speed", {}).items())
            sp = {}
            for part in F.ask("speed factors, machine=factor (1 = normal, 0.8 = 20 % faster runs)", cur).split(","):
                k_, _, v_ = part.strip().partition("=")
                try:
                    sp[k_] = float(v_)
                except ValueError:
                    pass
            rc["speed"] = sp
        else:
            break
    F.save_setup(setup)


def has_claude_app() -> bool:
    """A Claude desktop app is (probably) used on this machine."""
    return sys.platform == "darwin" or os.name == "nt" or F.claude_desktop_config().exists()


def cmd_router(a) -> None:
    setup = F.load_setup()
    if a.router_cmd == "setup":
        if not sys.stdin.isatty():
            F.die("router setup is interactive")
        if not F.has_claude_app():
            F.say("The router runs where the Claude app runs (usually your Mac), and reaches the servers over ssh.")
            F.say("This machine has no Claude app, so a router here would serve nobody (docs/ROUTER.md).")
            if not F.yes("Set it up here anyway?", False):
                return
        F.router_hosts_interactive(setup)
        ov = F.router_overview(setup)
        if not any(ov.values()):
            return
        mcp = setup.setdefault("mcp", {})
        F.say("\n  Which translators should go through the router (one server, several machines)?")
        changed = False
        for k in F.KEYS:
            on = [n for n, keys in ov.items() if k in keys]
            if not on:
                continue
            now = mcp.get(k, {}).get("where") == "router"
            if F.yes(f"{k} (on {', '.join(on)}) through the router?", now or len(on) > 1):
                if not now:
                    mcp[k] = {"where": "router"}
                    changed = True
            elif now:
                F.warn(f"{k} stays on the router until you choose otherwise in llmt mcp setup")
        F.save_setup(setup)
        if changed or F.yes("Write the MCP entries into the Claude desktop config now?", True):
            F.write_desktop_config(F.mcp_entries(setup), F.claude_desktop_config(),
                                 [k for k, s in mcp.items() if s.get("where") == "none"])
            F.say("  Then: llmt mcp test, and restart the Claude app.")
    elif a.router_cmd == "status":
        import importlib.util as _u
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("llmt_router", str(F.ROOT / "llmt_router.py"))
        mod = _u.module_from_spec(_u.spec_from_loader("llmt_router", loader))
        loader.exec_module(mod)
        keys = F.parse_keys(a.keys) if a.keys else [k for k, s in setup.get("mcp", {}).items() if s.get("where") == "router"]
        if not (setup.get("router") or {}).get("hosts"):
            F.die("no router machines yet: llmt router setup")
        for k in keys or F.KEYS:
            data = mod.Router(k).machines()
            F.say(f"\n{k}")
            for m in data["machines"]:
                if not m.get("reachable"):
                    F.say(f"  {m['machine']:10} unreachable: {str(m.get('error', ''))[:120]}")
                    continue
                if not m.get("version"):
                    F.say(f"  {m['machine']:10} {k} not installed")
                    continue
                ex = m.get("executor") or {}
                sl = m.get("slurm") or {}
                q = m.get("queue") or {}
                use = (f"{sl.get('cpus_allocated')}/{sl.get('cpus')} CPUs in use, {q.get('running', 0)} running, "
                       f"{q.get('waiting', 0)} waiting" if sl else f"load {m.get('load')} on {m.get('cores')} cores")
                miss = m.get("backends_missing") or []
                F.say(f"  {m['machine']:10} {m['version']:14} {ex.get('kind', 'local'):6} {use}; "
                    f"typical job starts in {m.get('typical_job_start_min')} min"
                    + (f"; MISSING {', '.join(miss)}" if miss else "")
                    + ("  [preferred]" if m.get("preferred") else "") + ("  [excluded]" if m.get("excluded") else ""))


# ---------------------------------------------------------------- commands

def table() -> None:
    inst = F.installed_in_venv()
    subs = F.submodule_states()
    F.say(f"  {'#':2} {'key':5} {'repo':21} {'here':10} what")
    for i, (k, t) in enumerate(F.REGISTRY.items(), 1):
        here = f"v{inst[k]}" if k in inst else ("source" if subs.get(t["repo"], ("absent",))[0] != "absent" else "-")
        lines = textwrap.wrap(t["summary"], 76) or [""]
        F.say(f"  {i:<2} {k:5} {t['repo']:21} {here[:10]:10} {lines[0]}")
        for line in lines[1:]:
            F.say(f"{'':44}{line}")
        bes = ", ".join(b["name"] for b in t["backends"]) or "none (pip only)"
        F.say(f"{'':44}backends: {bes}")
        F.say(f"{'':44}{t['cost']}")


def cmd_setup(a) -> None:
    if not sys.stdin.isatty():
        F.die("setup is interactive; use 'llmt install KEY...' and 'llmt mcp config' in scripts")
    setup = F.load_setup()
    if F.SHARED:
        return F.setup_shared(setup)
    F.say(f"llm-translators {F.__version__} — setup ({F.ROOT})\n")
    F.show_macos_warnings()
    F.say("Available translators:")
    F.table()

    elsewhere = (F.probe(None, str(F.ROOT)) or {}).get("found", {})
    if elsewhere:
        F.say("\nAlready installed on this machine outside llm-translators (the earlier layout):")
        for k, paths in elsewhere.items():
            for p in paths:
                F.say(f"  {k}: {p}")
        F.say("  They keep working and stay untouched. Installing a translator here makes a separate copy in")
        F.say("  llm-translators' venv; in step 4 the Claude app can use either ([l]ocal or [e]xisting). After")
        F.say("  switching to llm-translators, the old venvs can be deleted.")

    F.say("\nStep 1/4 — Where does each translator run, seen from this machine?")
    F.say("  h = here: installed on this machine (its MCP server runs here)")
    F.say("  r = remote: installed on another machine (e.g. a Linux workstation with the solvers); the Claude")
    F.say("      app here reaches it over ssh. Nothing is installed here for it; step 4 asks for the host.")
    F.say("  n = not used from this machine")
    F.say("  On a workstation that only serves translators to other machines, answer h for what it runs.")
    has_app = F.has_claude_app()
    prev_mcp = setup.get("mcp", {})
    inst = set(F.installed_in_venv())
    place = {}
    for k in F.KEYS:
        t = F.REGISTRY[k]
        prev = setup.get("placement", {}).get(k)
        if prev:
            d = prev[0]
        elif k in inst or k in setup.get("installed", []):
            d = "h"
        elif prev_mcp.get(k, {}).get("where") in ("remote", "existing"):
            d = "r"
        elif not has_app:
            d = "h" if t.get("suggest") == "remote" else "n"
        else:
            d = t.get("suggest", "here")[0]
        F.say(f"\n  {k} ({t['repo']}): {t['cost']}")
        while True:
            a_ = F.ask(f"{k}: [h]ere, [r]emote, [n]ot used", d).lower()[:1]
            if a_ in ("h", "r", "n"):
                break
        place[k] = {"h": "here", "r": "remote", "n": "none"}[a_]
    keys = [k for k in F.KEYS if place[k] == "here"]
    keys = F.with_uses(keys, interactive=True, assume_yes=True)
    for k in keys:
        place[k] = "here"
    setup["placement"] = place
    F.save_setup(setup)
    here_ = [k for k in F.KEYS if place[k] == "here"]
    remote_ = [k for k in F.KEYS if place[k] == "remote"]
    F.say(f"\n  Install here: {', '.join(here_) or 'nothing'}." +
        (f"  Reached on another machine: {', '.join(remote_)} (step 4)." if remote_ else ""))

    if keys:
        F.say("\nStep 2/4 — Python environment")
        if F.VPY.exists():
            F.say(f"  venv: {F.VENV} (Python {F.venv_python_version()})")
            python = None
        else:
            default = F.default_python()
            arm_linux = sys.platform.startswith("linux") and platform.machine() in ("aarch64", "arm64")
            if arm_linux and any(b["key"] == "gmsh" for k in keys for b in F.REGISTRY[k]["backends"]):
                F.say("  Linux on ARM: Gmsh comes from apt (python3-gmsh), so the venv must use the system's Python.")
                default = "/usr/bin/python3"
            while True:
                python = F.ask("Python for the venv (3.10+)", default)
                v = F.python_version(python)
                if v and v >= (3, 10):
                    break
                F.warn(f"{python}: not a Python 3.10+ interpreter")
        setup["test"] = F.yes("Install the test tools (pytest)?", setup.get("test", True))
        for k in keys:
            for e, what in F.REGISTRY[k]["optional_extras"].items():
                have = e in setup.get("extras", {}).get(k, [])
                if F.yes(f"{k}: {what}?", have):
                    setup.setdefault("extras", {}).setdefault(k, [])
                    if e not in setup["extras"][k]:
                        setup["extras"][k].append(e)
                elif have:
                    setup["extras"][k].remove(e)
        F.do_install(keys, setup, python, interactive=True, link_gmsh=None)
        dropped = [k for k in setup.get("installed", []) if k not in keys]
        if dropped:
            F.say(f"  Still installed from before: {', '.join(dropped)} (llmt remove {' '.join(dropped)} to uninstall)")
        subs = F.submodule_states()
        for k, rep in F.venv_report(setup).items():
            bad = F.reinstall_needed(k, rep, subs.get(F.REGISTRY[k]["repo"], ("?", ""))[0])
            if bad:
                F.warn(f"{k}: {bad['problem']}: run {bad['fix']}")

        F.say(f"\nStep 3/4 — Backends (installed separately: {F.BACKENDS_MD})")
        missing_any = False
        for k in keys:
            if not F.REGISTRY[k]["backends"]:
                F.say(f"  {k}: no backend needed")
                continue
            for name, ok, what, b in F.backend_report(k, F.tool_status(k)):
                F.say(f"  {k}: {name}: " + (f"ok ({what})" if ok else f"MISSING — {what}"))
                if not ok:
                    missing_any = True
                    F.say(f"  {'':{len(k)}}  without it: {b['without']}. See {F.BACKENDS_MD}#{b['doc']}")
        q = ("Set backend paths in config/env now (if a backend is installed somewhere unusual)?" if missing_any
             else "Review the backend paths in config/env?")
        if any(F.REGISTRY[k]["backends"] for k in keys) and F.yes(q, missing_any):
            cur_env = F.env_read()
            for k in keys:
                for var, what in F.REGISTRY[k]["env"].items():
                    if var.endswith(("_OUT", "_WORKERS", "_TIMEOUT", "_SOLVER", "_PROCS", "_MPIRUN")) and var not in cur_env:
                        continue
                    val = F.ask(f"{var} ({what}; '-' clears)", cur_env.get(var, ""))
                    if val != cur_env.get(var, ""):
                        F.env_set({var: "" if val == "-" else val})
            F.say(f"  {F.ENV_FILE} updated (other settings: llmt env --edit)")
            for k in keys:
                if F.REGISTRY[k]["backends"]:
                    for name, ok, what, _ in F.backend_report(k, F.tool_status(k)):
                        F.say(f"  {k}: {name}: " + ("ok" if ok else "still missing") + f" ({what})")
        F.tune_interactive(keys)
        F.alias_interactive(setup)
    else:
        F.say("\n  Nothing to install here (steps 2 and 3 skipped).")
        F.save_setup(setup)

    F.say("\nStep 4/4 — MCP servers")
    if remote_ or F.yes("Will a Claude app on this machine use the translators?", has_app):
        F.mcp_setup_interactive(setup, hint=place)
    else:
        F.say(f"  On the machine with the Claude app, run 'llmt mcp setup' and choose 'remote' with this host and {F.ROOT}.")
    F.say("\nDone. Check any time with: llmt status")


def cmd_list(a) -> None:
    F.table()


def cmd_install(a) -> None:
    F.refuse_in_release("installing")
    setup = F.load_setup()
    keys = F.parse_keys(a.keys) if a.keys else setup.get("installed", [])
    if not keys:
        F.die("which translators? llmt install KEY... (or llmt setup)")
    keys = F.with_uses(keys, interactive=False, assume_yes=not a.no_uses)
    if a.no_test:
        setup["test"] = False
    elif a.test:
        setup["test"] = True
    for spec in a.extra or []:
        k, _, e = spec.partition(":")
        if k not in F.REGISTRY or e not in F.REGISTRY[k]["optional_extras"]:
            F.die(f"--extra {spec}: expected KEY:EXTRA, one of " +
                ", ".join(f"{k}:{e}" for k, t in F.REGISTRY.items() for e in t["optional_extras"]))
        lst = setup.setdefault("extras", {}).setdefault(k, [])
        if e not in lst:
            lst.append(e)
    F.do_install(keys, setup, a.python, interactive=False, link_gmsh=a.link_system_gmsh or None)
    if not a.no_tune:
        F.auto_tune(keys)
    for k in keys:
        st = F.tool_status(k)
        for name, ok, what, b in F.backend_report(k, st):
            if not ok:
                F.warn(f"{k}: {name} missing ({what}); without it: {b['without']}. See {F.BACKENDS_MD}#{b['doc']}")


def cmd_remove(a) -> None:
    F.refuse_in_release("removing translators")
    keys = F.parse_keys(a.keys)
    setup = F.load_setup()
    if F.VPY.exists():
        F.run([F.VPY, "-m", "pip", "uninstall", "-y", *[F.REGISTRY[k]["repo"] for k in keys]], check=False)
    setup["installed"] = [k for k in setup.get("installed", []) if k not in keys]
    F.save_setup(setup)
    local = [k for k in keys if setup.get("mcp", {}).get(k, {}).get("where") == "local"]
    if local:
        F.say(f"  {', '.join(local)} still configured as local MCP servers: llmt mcp setup")
    F.say("  The sources stay checked out (git submodule deinit to remove them).")


def cmd_status(a) -> None:
    keys = F.parse_keys(a.keys) if a.keys else None
    data = F.status_data(keys)
    if a.json:
        print(json.dumps(data, indent=1))
    else:
        F.print_status(data, a.verbose)


def cmd_update(a) -> None:
    F.refuse_in_release("updating")
    setup = F.load_setup()
    keys = F.parse_keys(a.keys) if a.keys else setup.get("installed", [])
    if not keys:
        F.die("nothing installed here (llmt setup)")
    if not a.no_pull:
        F.say("Pulling llm-translators")
        r = F.git("pull", "--ff-only", capture=False, check=False)
        if r.returncode != 0:
            F.warn("git pull failed: continuing with the local checkout")
    paths = []
    for k in keys:
        p = F.REGISTRY[k]["repo"]
        dirty = F.git("-C", p, "status", "--porcelain", check=False).stdout.strip() if (F.ROOT / p / ".git").exists() else ""
        if dirty:
            F.warn(f"{p} has uncommitted changes: left as it is")
        else:
            paths.append(p)
    rt = F.runtime_repo()
    if rt and F.runtime_registered():      # the runtime follows the umbrella's pin (or --latest) like the translators
        dirty = F.git("-C", rt, "status", "--porcelain", check=False).stdout.strip() if (F.ROOT / rt / ".git").exists() else ""
        if dirty:
            F.warn(f"{rt} has uncommitted changes: left as it is")
        else:
            paths.append(rt)
    if paths:
        if a.latest:
            F.say("Checking out the latest commits of each translator's branch (main)")
            F.git("submodule", "update", "--init", "--remote", "--", *paths, capture=False)
        else:
            F.say("Checking out the commits pinned by llm-translators")
            F.git("submodule", "update", "--init", "--", *paths, capture=False)
    F.pip_install(keys, setup)
    if not a.no_tune:
        F.auto_tune(keys)
    if a.latest:
        moved = [k for k, d in F.status_data(keys)["translators"].items() if d["submodule"] == "moved"]
        if moved:
            F.say(f"\n  {', '.join(moved)} moved past the pins. After testing, record them:")
            F.say(f"    llmt pin {' '.join(moved)} --commit")
    F.print_status(F.status_data(keys), False)
    F.restart_note(keys)


def restart_note(keys: list[str]) -> None:
    F.say("\n  MCP servers load the code when they start: restart the Claude app (or reconnect the servers)")
    F.say(f"  on the machines that use {', '.join(keys)}, here or over ssh, to get the new code.")


def submodule_url(path: str) -> str:
    """The submodule's URL, resolved against the umbrella's origin (relative URLs in .gitmodules)."""
    r = F.git("config", "--get", f"submodule.{path}.url", check=False)
    if not r.stdout.strip():
        F.git("submodule", "init", "--", path)
        r = F.git("config", "--get", f"submodule.{path}.url", check=False)
    return r.stdout.strip()


def submodule_branch(path: str) -> str:
    r = F.git("config", "-f", ".gitmodules", "--get", f"submodule.{path}.branch", check=False)
    return r.stdout.strip() or "main"


def cmd_pin(a) -> None:
    """Moves the umbrella's pins to each translator's latest pushed commit (or --to COMMIT)."""
    F.refuse_in_release("pinning")
    want_rt, rest = F.split_runtime(a.keys)
    keys = F.parse_keys(rest) if rest else ([] if want_rt else F.KEYS)
    if (want_rt or not a.keys) and F.runtime_registered():
        keys = ["runtime"] + keys          # first: a translator's new floor may need the runtime's new pin
    elif want_rt:
        F.die("llmt-runtime is not a submodule here (git submodule add -b main ../llmt-runtime.git llmt-runtime)")
    if a.to and len(keys) != 1:
        F.die("--to needs exactly one translator")
    staged_before = set(F.git("diff", "--cached", "--name-only").stdout.split())
    subs = F.submodule_states()
    changed = []
    for k in keys:
        path = F.RUNTIME["repo"] if k == "runtime" else F.REGISTRY[k]["repo"]
        pinned = F.git("ls-files", "-s", "--", path).stdout.split()[1]   # the index: includes pins not yet committed
        branch = F.submodule_branch(path)
        url = F.submodule_url(path)
        if a.to:
            target = a.to
        else:
            r = F.run(["git", "ls-remote", url, f"refs/heads/{branch}"], capture=True, check=False, timeout=60)
            if r.returncode != 0 or not r.stdout.strip():
                F.warn(f"{k}: cannot read {branch} of {url}: {(r.stderr or '').strip()[-200:]}")
                continue
            target = r.stdout.split()[0]
        state = subs.get(path, ("absent", ""))[0]
        checked_out = state != "absent" and (F.ROOT / path / ".git").exists()
        if checked_out:
            if F.git("-C", path, "status", "--porcelain", check=False).stdout.strip():
                F.warn(f"{k}: {path} has uncommitted changes: not moved")
                continue
            F.git("-C", path, "fetch", "--quiet", "origin", branch if not a.to else a.to, check=False)
            r = F.git("-C", path, "rev-parse", "--verify", f"{target}^{{commit}}", check=False)
            if r.returncode != 0:
                F.warn(f"{k}: commit {target} not found in {url}")
                continue
            target = r.stdout.strip()
        elif len(target) != 40:
            F.die(f"--to: give the full 40-character commit for {k} (it is not checked out here)")
        if target == pinned:
            F.say(f"  {k}: up to date ({pinned[:7]})")
            continue
        log = ""
        if checked_out:
            F.git("-C", path, "checkout", "--quiet", "--detach", target)
            log = F.git("-C", path, "log", "--oneline", "--no-decorate", f"{pinned}..{target}", check=False).stdout.strip()
            F.git("add", "--", path)
        else:
            F.git("update-index", "--cacheinfo", f"160000,{target},{path}")
        F.say(f"  {k}: {pinned[:7]} -> {target[:7]}" + ("" if checked_out else "  (not checked out here)"))
        for line in log.splitlines()[:15]:
            F.say(f"        {line}")
        changed.append((k, path, pinned, target))
    if not changed:
        F.say("  Nothing to pin.")
        return
    probs = F.runtime_problems([k for k in F.KEYS if (F.ROOT / F.REGISTRY[k]["repo"] / "pyproject.toml").exists()])
    for p_ in probs:       # the pins as checked out here: install, update and deploy would stop on these
        F.warn(p_)
    inst = F.installed_in_venv()
    moved_here = [k for k, p, _, _ in changed if k in inst and (F.ROOT / p / ".git").exists()]
    paths = [p for _, p, _, _ in changed]
    msg = "Pin " + ", ".join(f"{k} {t[:7]}" for k, _, _, t in changed)
    if a.commit:
        others = staged_before - set(paths)
        if others:
            F.warn(f"other changes are staged ({', '.join(sorted(others))}): not committing; commit by hand")
            return
        F.git("commit", "--quiet", "-m", msg, capture=False)
        F.say(f"  committed: {msg}")
        if a.push:
            F.git("push", capture=False)
    else:
        F.say(f"\n  Staged. Record them with: git commit -m '{msg}'   (or rerun with --commit [--push])")
    F.say("  Then on each machine: llmt update   (pulls, checks out the new pins, reinstalls)")
    if moved_here:
        F.say(f"\n  Here the code of {', '.join(moved_here)} moved, but the venv still has the dependencies of the old")
        F.say(f"  version (new ones would be missing). Reinstall: llmt update {' '.join(moved_here)} --no-pull")


def cmd_test(a) -> None:
    setup = F.load_setup()
    want_rt, rest = F.split_runtime(a.keys)
    keys = F.parse_keys(rest) if rest else ([] if want_rt else setup.get("installed", []))
    if want_rt:          # llmt test runtime: llmt-runtime's own suite
        keys = ["runtime"] + keys
    results = {}
    for k in keys:
        F.say(f"\n=== {k}: pytest")
        extra = ["-p", "no:cacheprovider"] if F.SHARED else []
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"} if F.SHARED else None
        # pytest writes a JUnit report at the very end: a run that ends without it (a test that killed the process,
        # e.g. with os._exit(0)) is a failure even with exit code 0 (omct 2026.10.23.3 under deploy --test)
        fd, junit = tempfile.mkstemp(prefix=f"llmt-{k}-", suffix=".xml")
        os.close(fd)
        os.unlink(junit)
        try:
            r = subprocess.run([str(F.ROOT / "bin" / "run"), "python", "-m", "pytest", "-q", *extra,
                                f"--junit-xml={junit}", *a.pytest_args],
                               cwd=F.ROOT / (F.RUNTIME["repo"] if k == "runtime" else F.REGISTRY[k]["repo"]), env=env)
            rc = r.returncode
            if rc == 0 and not os.path.exists(junit):
                F.warn(f"{k}: pytest exited with 0 but did not finish (no report): counted as a failure")
                rc = 1
        finally:
            if os.path.exists(junit):
                os.unlink(junit)
        results[k] = rc
    F.say("\n" + "  ".join(f"{k}: {'pass' if rc == 0 else 'FAIL'}" for k, rc in results.items()))
    sys.exit(0 if all(rc == 0 for rc in results.values()) else 1)


def cmd_bench(a) -> None:
    k = F.parse_keys([a.key])[0]
    t = F.REGISTRY[k]
    if not t["bench"]:
        F.die(f"{k} has no bench command")
    os.execv(str(F.ROOT / "bin" / "run"), [str(F.ROOT / "bin" / "run"), t["cli"], "bench", *a.names])


def cmd_selftest(a) -> None:
    """llmt selftest slurm: llmt-runtime's own check of this machine's SLURM (run.after, holds, dependency moves, the
    gate, cancel at job end) with four short jobs and no translator (llmt-runtime >= 2026.11.18.2)."""
    py = F.VENV / "bin" / "python"
    if not py.exists():
        F.die(f"no venv at {F.VENV}: run {F.ROOT / 'llmt'} setup (or install) first")
    probe = subprocess.run([str(py), "-c", "import llmt_runtime.selftest, llmt_runtime; print(llmt_runtime.__version__)"],
                           capture_output=True, text=True)
    if probe.returncode != 0:
        have = subprocess.run([str(py), "-c", "import llmt_runtime; print(llmt_runtime.__version__)"],
                              capture_output=True, text=True).stdout.strip() or "none"
        F.die(f"the self-test needs llmt-runtime >= 2026.11.18.2 in {F.VENV} (it has {have}): pin and deploy it first")
    args = ["--seconds", f"{a.seconds:g}", "--timeout-min", f"{a.timeout_min:g}"] + (["--keep"] if a.keep else []) \
        + (["--like", a.like.upper()] if a.like else [])
    os.execv(str(F.ROOT / "bin" / "run"), [str(F.ROOT / "bin" / "run"), str(py), "-m", "llmt_runtime.selftest",
                                         a.what, *args])


def cmd_alias(a) -> None:
    if a.print:
        print(F.alias_line(a.name))
        return
    old = F.old_aliases()
    if a.list:
        for p, i, oname, path in old:
            F.say(f"  {p} line {i + 1}: alias '{oname}' -> {path}")
        if not old:
            F.say("  no aliases for translator venvs found")
        return
    setup = F.load_setup()
    rc = Path(a.rc).expanduser() if a.rc else Path(setup.get("alias", {}).get("rc", F.default_rc()))
    F.install_alias(a.name, rc, not a.keep_old)
    setup["alias"] = {"name": a.name, "rc": str(rc)}
    F.save_setup(setup)


def cmd_tune(a) -> None:
    F.use_system_env(a)
    if F.SHARED and not a.system:
        F.say(f"  (your own settings, {F.ENV_FILE}; the machine's are set by the admin with llmt tune --system)")
    setup = F.load_setup()
    keys = F.parse_keys(a.keys) if a.keys else [k for k in setup.get("installed", [])]
    if not (a.apply or a.print):
        if not sys.stdin.isatty():
            F.die("tune is interactive; use --print or --apply")
        return F.tune_interactive(keys)
    if not (F.executor_keys(keys) or any(F.REGISTRY[k].get("tuning") for k in keys)):
        F.die("nothing to tune for these translators (cfdt, lmpt, feat)")
    F.env_refresh()
    sug, notes = F.tune_suggestions(keys)
    for n in notes:
        F.say(n)
    for var, val in sug.items():
        F.say(f"    {var}={val}")
    if a.apply:
        F.env_set(sug)
        F.say(f"  written to {F.ENV_FILE}")


def cmd_jobs(a) -> None:
    if not shutil.which("squeue"):
        F.die("no SLURM on this machine (squeue not found)")
    keys = set(F.parse_keys(a.keys)) if a.keys else set(F.KEYS)
    jobs = [j for j in F.slurm_jobs() if j["key"] in keys]
    if not jobs:
        F.say("  no translator jobs queued or running")
        return
    F.say(f"  {'id':8} {'key':5} {'state':9} {'elapsed':>10} {'limit':>10} {'cpus':>4}  study  (request; reason)")
    for j in jobs:
        why = "" if j["state"] == "RUNNING" else f"; {j['reason']}" + (f", start {j['start']}" if j["start"] not in ("", "N/A") else "")
        F.say(f"  {j['id']:8} {j['key']:5} {j['state']:9} {j['elapsed']:>10} {j['limit']:>10} {j['cpus']:>4}  "
            f"{j['study']}  ({j['request']}{why})")
    F.say("  Cancel one: scancel ID (or ask the model: cancel(request))")


def use_system_env(a) -> None:
    """--system: the machine's file (/etc/llm-translators/env) instead of the user's."""
    if getattr(a, "system", False):
        F.ENV_FILE = F.SYSTEM_ENV


def _ui(name: str):
    """A module of the UI folder (UI/llmt_gui.py, UI/llmt_web.py)."""
    from importlib.machinery import SourceFileLoader
    import importlib.util
    path = F.ROOT / "UI" / f"{name}.py"
    if not path.exists():
        F.die(f"{path} is missing")
    loader = SourceFileLoader(name, str(path))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(m)
    return m


def cmd_gui(a) -> None:
    """The window (UI/llmt_gui.py; tkinter)."""
    F._ui("llmt_gui").main()


def cmd_web(a) -> None:
    """The same in a browser: a server on 127.0.0.1 for UI/llmt_web.html (UI/llmt_web.py)."""
    F._ui("llmt_web").main((["--port", str(a.port)] if a.port is not None else []) + (["--no-browser"] if a.no_browser else []))


def cmd_env(a) -> None:
    F.use_system_env(a)
    if not a.system and F.ENV_FILE != F.SYSTEM_ENV and F.SYSTEM_ENV.exists():
        F.say(f"# the machine's settings, loaded first: {F.SYSTEM_ENV} (llmt env --system)")
    F.ensure_env_file()
    F.env_refresh()
    if a.edit:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or ("nano" if shutil.which("nano") else "vi")
        os.execvp(editor, [*shlex.split(editor), str(F.ENV_FILE)])
    F.say(f"# {F.ENV_FILE}")
    print(F.ENV_FILE.read_text(), end="")


def cmd_mcp(a) -> None:
    setup = F.load_setup()
    if a.mcp_cmd == "setup":
        if not sys.stdin.isatty():
            F.die("mcp setup is interactive")
        F.mcp_setup_interactive(setup)
    elif a.mcp_cmd == "config":
        entries = F.mcp_entries(setup)
        if not entries:
            F.die("no MCP servers chosen yet: llmt mcp setup")
        if a.print:
            print(json.dumps({"mcpServers": entries}, indent=1))
        elif a.claude_code:
            for k, e in entries.items():
                print(f"claude mcp add-json --scope user {k} {shlex.quote(json.dumps({'type': 'stdio', **e}))}")
        else:
            path = Path(a.file).expanduser() if a.file else F.claude_desktop_config()
            F.write_desktop_config(entries, path, [k for k, s in setup.get("mcp", {}).items() if s.get("where") == "none"])
    elif a.mcp_cmd == "test":
        sys.exit(0 if F.mcp_test(F.parse_keys(a.keys) if a.keys else None, setup, a.timeout) else 1)
    elif a.mcp_cmd == "serve":
        keys = F.parse_keys(a.keys) if a.keys else [k for k in setup.get("installed", []) if k in F.installed_in_venv()]
        if not keys:
            F.die("nothing installed here to serve")
        F.mcp_serve(keys, a.host)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="llmt", description=F.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"llm-translators {F.__version__}")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="guided setup")
    sub.add_parser("list", help="the translators")
    p = sub.add_parser("install", help="install translators into the shared venv")
    p.add_argument("keys", nargs="*", help=f"{' | '.join(F.KEYS)} | all (default: those installed before)")
    p.add_argument("--python", help="interpreter for a new venv (default: the one running llmt)")
    p.add_argument("--no-uses", action="store_true", help="do not add the translators these use")
    p.add_argument("--extra", action="append", metavar="KEY:EXTRA", help="optional extra, e.g. lmpt:lammps")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--test", action="store_true", help="install pytest (default)")
    g.add_argument("--no-test", action="store_true", help="skip pytest")
    p.add_argument("--link-system-gmsh", action="store_true", help="Linux ARM: link apt's python3-gmsh into the venv")
    p.add_argument("--no-tune", action="store_true", help="leave config/env as it is (no llmt tune suggestions)")
    p = sub.add_parser("remove", help="uninstall translators from the venv")
    p.add_argument("keys", nargs="+")
    p = sub.add_parser("status", help="versions, commits, backends")
    p.add_argument("keys", nargs="*")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("update", help="pull and reinstall")
    p.add_argument("keys", nargs="*")
    p.add_argument("--latest", action="store_true", help="each translator's latest main, not the pinned commit")
    p.add_argument("--no-pull", action="store_true", help="do not git pull llm-translators itself")
    p.add_argument("--no-tune", action="store_true", help="leave config/env as it is (no llmt tune suggestions)")
    p = sub.add_parser("pin", help="move the pins to each translator's latest pushed commit")
    p.add_argument("keys", nargs="*", help="default: all and llmt-runtime; 'runtime' for llmt-runtime")
    p.add_argument("--to", metavar="COMMIT", help="pin one translator to this commit instead")
    p.add_argument("--commit", action="store_true", help="commit the new pins")
    p.add_argument("--push", action="store_true", help="with --commit: push")
    p = sub.add_parser("test", help="pytest in each translator")
    p.add_argument("keys", nargs="*", help="'runtime': llmt-runtime's suite")
    p.add_argument("--pytest-args", nargs=argparse.REMAINDER, default=[], help="passed to pytest")
    p = sub.add_parser("bench", help="a translator's benchmarks")
    p.add_argument("key")
    p.add_argument("names", nargs="*")
    p = sub.add_parser("alias", help="shell alias that activates the venv (replaces the old 'cad' alias)")
    p.add_argument("--name", default=F.ALIAS_NAME, help=f"alias name (default {F.ALIAS_NAME})")
    p.add_argument("--rc", help="startup file (default ~/.zshrc for zsh, else ~/.bashrc)")
    p.add_argument("--keep-old", action="store_true", help="leave old translator-venv aliases as they are")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--print", action="store_true", help="only print the alias line")
    g.add_argument("--list", action="store_true", help="only list old translator-venv aliases")
    p = sub.add_parser("tune", help="suggest MPI ranks and timeouts for this machine (config/env)")
    p.add_argument("keys", nargs="*")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--print", action="store_true", help="only show the suggestion")
    g.add_argument("--apply", action="store_true", help="write the suggestion without asking")
    p.add_argument("--system", action="store_true", help=f"the machine's file, {F.SYSTEM_ENV} (admin)")
    p = sub.add_parser("jobs", help="the translators' SLURM jobs on this machine")
    p.add_argument("keys", nargs="*")
    p = sub.add_parser("router", help="one MCP server per translator over several machines (docs/ROUTER.md)")
    rsub = p.add_subparsers(dest="router_cmd", required=True)
    rsub.add_parser("setup", help="the machines, and which translators go through the router")
    q = rsub.add_parser("status", help="the machines as the router sees them")
    q.add_argument("keys", nargs="*")
    p = sub.add_parser("deploy", help="admin: build a shared release from this checkout and switch to it")
    p.add_argument("keys", nargs="*", help="default: every translator checked out here")
    p.add_argument("--prefix", help=f"default {F.DEFAULT_PREFIX} (LLMT_PREFIX)")
    p.add_argument("--python", help="interpreter for the release's venv")
    p.add_argument("--extra", action="append", metavar="KEY:EXTRA", help="optional extra, e.g. lmpt:lammps")
    p.add_argument("--test", action="store_true", help="run each translator's tests before switching")
    p.add_argument("--bench", action="store_true", help="run the benchmarks before switching")
    p.add_argument("--no-switch", action="store_true", help="build it, but leave 'current' as it is")
    p.add_argument("--allow-dirty", action="store_true", help="deploy the committed state despite local changes")
    p.add_argument("--no-pin-check", action="store_true", help="do not compare the pins with the newest commits")
    p.add_argument("--yes", action="store_true", help="do not ask (a pin behind is only warned about)")
    p = sub.add_parser("servers", help="the translator MCP servers running here (and leftover workers of ended ones); "
                                       "--stop ends old-release servers and leftovers")
    p.add_argument("--stop", action="store_true", help="SIGTERM to servers of a release that is not current, and to "
                                                       "leftover worker processes whose server has ended")
    p.add_argument("--prefix")
    p = sub.add_parser("releases", help="the shared releases, which is current, which are in use")
    p.add_argument("--prefix")
    p = sub.add_parser("rollback", help="admin: point 'current' to the previous (or the named) release")
    p.add_argument("release", nargs="?")
    p.add_argument("--prefix")
    p = sub.add_parser("gc", help="admin: remove old releases nobody uses")
    p.add_argument("--keep", type=int, default=3, help="always keep the newest N (default 3)")
    p.add_argument("--prefix")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("selftest", help="check this machine without a translator: 'slurm' submits four short jobs "
                                        "(run.after waits, chain, hold, dependency move, release, job_end, gate) and "
                                        "prints PASS/FAIL per step")
    p.add_argument("what", choices=["slurm"])
    p.add_argument("--seconds", type=float, default=30, help="each job's length (default 30)")
    p.add_argument("--timeout-min", type=float, default=15, help="how long to wait for the jobs (default 15)")
    p.add_argument("--keep", action="store_true", help="keep the jobs' folder (~/.llmt/selftest/run_<time>)")
    p.add_argument("--like", help="use this translator's SLURM_ARGS and SLURM_NODE (cfdt, feat, ...)")
    sub.add_parser("gui", help="a window: setup of this machine, settings, and the machines (tkinter)")
    p = sub.add_parser("web", help="the same in a browser: a server on 127.0.0.1 only, with an access token")
    p.add_argument("--port", type=int, help="default 8790; 0: any free port")
    p.add_argument("--no-browser", action="store_true", help="print the address only")
    p = sub.add_parser("env", help="settings: config/env, or yours in a shared release; --system: the machine's")
    p.add_argument("--edit", action="store_true")
    p.add_argument("--system", action="store_true", help=f"the machine's file, {F.SYSTEM_ENV} (admin)")
    p = sub.add_parser("mcp", help="MCP servers")
    msub = p.add_subparsers(dest="mcp_cmd", required=True)
    msub.add_parser("setup", help="local / remote / existing / none per translator")
    q = msub.add_parser("config", help="write the Claude desktop config (or print)")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--print", action="store_true", help="print the mcpServers JSON")
    g.add_argument("--claude-code", action="store_true", help="print 'claude mcp add-json' commands")
    g.add_argument("--file", help="merge into this JSON file instead of the Claude desktop config")
    q = msub.add_parser("test", help="start each server as the Claude app does, handshake, list tools")
    q.add_argument("keys", nargs="*")
    q.add_argument("--timeout", type=float, default=180, help="seconds to wait for each server (default 180)")
    q = msub.add_parser("serve", help="streamable HTTP servers on each translator's port")
    q.add_argument("keys", nargs="*")
    q.add_argument("--host", default="127.0.0.1")

    a = ap.parse_args(argv)
    if a.cmd is None:
        if sys.stdin.isatty() and not F.SETUP_FILE.exists():
            return F.cmd_setup(a)
        ap.print_help()
        return
    {"setup": F.cmd_setup, "list": F.cmd_list, "install": F.cmd_install, "remove": F.cmd_remove, "status": F.cmd_status,
     "update": F.cmd_update, "pin": F.cmd_pin, "test": F.cmd_test, "bench": F.cmd_bench, "alias": F.cmd_alias, "tune": F.cmd_tune, "jobs": F.cmd_jobs, "env": F.cmd_env,
     "deploy": F.cmd_deploy, "releases": F.cmd_releases, "rollback": F.cmd_rollback, "servers": F.cmd_servers, "gc": F.cmd_gc, "router": F.cmd_router, "mcp": F.cmd_mcp, "gui": F.cmd_gui, "web": F.cmd_web,
     "selftest": F.cmd_selftest}[a.cmd](a)
