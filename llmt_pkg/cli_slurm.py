"""llmt_pkg.cli_slurm — CPU/SLURM detection, queue/chain analysis, and tuning."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .cli_core import F

# ---------------------------------------------------------------- run limits (MPI ranks, timeouts)

def _sysctl(name: str) -> int | None:
    try:
        r = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def cpu_info() -> dict:
    """Physical cores usable here (hyperthreads do not help MPI solvers), logical CPUs, and core kinds
    when they differ (Apple P/E cores, ARM big.LITTLE)."""
    logical = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        try:
            logical = len(os.sched_getaffinity(0))   # what this process may use (containers, taskset)
        except OSError:
            pass
    physical, kinds = None, []
    if sys.platform == "darwin":
        physical = F._sysctl("hw.physicalcpu")
        for lvl, name in ((0, "performance"), (1, "efficiency")):
            n = F._sysctl(f"hw.perflevel{lvl}.physicalcpu")
            if n:
                kinds.append((n, name))
    elif sys.platform.startswith("linux"):
        try:
            r = subprocess.run(["lscpu", "-p=CPU,CORE,SOCKET"], capture_output=True, text=True, timeout=10)
            allowed = os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else None
            cores = set()
            for line in r.stdout.splitlines():
                if line.startswith("#") or not line.strip():
                    continue
                cpu, core, sock = (line.split(",") + ["", "", ""])[:3]
                if allowed is None or (cpu.isdigit() and int(cpu) in allowed):
                    cores.add((sock, core))
            physical = len(cores) or None
        except (OSError, subprocess.TimeoutExpired):
            pass
        caps: dict[int, int] = {}
        for f in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpu_capacity"):
            try:
                c = int(f.read_text().strip())
                caps[c] = caps.get(c, 0) + 1
            except (OSError, ValueError):
                pass
        if len(caps) > 1:
            top = max(caps)
            kinds = [(caps[top], "performance"), (sum(n for c, n in caps.items() if c != top), "efficiency")]
    physical = min(physical or logical, logical)
    return {"physical": physical, "logical": logical, "kinds": kinds}


def slurm_info() -> dict | None:
    """SLURM on this machine (single node expected): None without sbatch, else what sinfo/scontrol say."""
    sb = shutil.which("sbatch")
    if not sb:
        return None
    info = {"sbatch": sb}
    nodes = F.slurm_nodes()
    if nodes:                       # per node (scontrol): robust to several partitions or node groups in sinfo
        ok = [n for n in nodes if n["usable"]]
        use = ok or nodes
        me = F.local_node(nodes)
        info.update(cluster_nodes=len(nodes), node=me,
                    cluster_cpus=sum(n["cpus"] for n in use), cluster_cpus_allocated=sum(n["alloc"] for n in use))
        if len(nodes) > 1 and me:   # a cluster: this machine's jobs run on its own node (docs/EXECUTION.md)
            n = next(x for x in nodes if x["name"] == me)
            info.update(cpus=n["cpus"], cpus_allocated=n["alloc"], nodes=",".join(x["name"] for x in nodes),
                        state=n["state"], nodes_usable=1 if n["usable"] else 0, mem_mb=str(n["mem"]),
                        shared_home=F.shared_home())
        else:
            info.update(cpus=sum(n["cpus"] for n in use), cpus_allocated=sum(n["alloc"] for n in use),
                        nodes=",".join(n["name"] for n in nodes), state=use[0]["state"],
                        nodes_usable=len(ok), mem_mb=str(sum(n["mem"] for n in use)))
            if len(nodes) > 1:
                info["shared_home"] = F.shared_home()
    try:
        r = subprocess.run(["sinfo", "-h", "-o", "%C|%m|%l|%N|%t"], capture_output=True, text=True, timeout=20)
        line = r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
        if line:
            c, mem, lim, nodes_, st = (line.split("|") + [""] * 5)[:5]
            a, i, o, t = (c.split("/") + ["0"] * 4)[:4]
            info["time_limit"] = lim
            if not nodes:
                info.update(cpus=int(t), cpus_allocated=int(a), mem_mb=mem, nodes=nodes_, state=st)
        else:
            info["error"] = (r.stderr or "sinfo printed nothing").strip()[-200:]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        info["error"] = str(exc)
    try:
        r = subprocess.run(["scontrol", "show", "config"], capture_output=True, text=True, timeout=20)
        for line in r.stdout.splitlines():
            k, _, v = line.partition("=")
            if k.strip() in ("SelectType", "SelectTypeParameters", "AccountingStorageType") + F.SCHED_KEYS:
                info[k.strip()] = v.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if any(k in info for k in F.SCHED_KEYS):
        info["chain_together"], info["chain_together_why"] = F.chain_holds(info)
    return info


SCHED_KEYS = ("PriorityType", "PriorityFlags", "PriorityWeightAge", "SchedulerType")


def chain_holds(cfg: dict) -> tuple[str, str]:
    """Whether a multi-job run's next job, submitted while the current one runs and waiting for it (cfdt's chain
    'together'), goes before jobs submitted after it once the current one ends: 'yes', 'no' or 'unknown', and why.
    It does when the queue is ordered by submission (priority/basic), or when age counts from submission
    (PriorityFlags ACCRUE_ALWAYS), or when age does not count (PriorityWeightAge 0: equal priorities, the older job
    first). Under priority/multifactor with an age weight and without ACCRUE_ALWAYS, a job waiting for a dependency
    gains no age, so jobs that were already eligible when it was submitted rank above it: the run does not keep the
    node, and 'share' is the honest default there."""
    pt = (cfg.get("PriorityType") or "").strip()
    flags = {f.strip().upper() for f in re.split(r"[,\s]+", cfg.get("PriorityFlags") or "") if f.strip()}
    try:
        age = float(re.match(r"\s*(\d+(?:\.\d+)?)", str(cfg.get("PriorityWeightAge") or "")).group(1))
    except (AttributeError, ValueError):
        age = None
    if pt.endswith("basic"):
        return "yes", "priority/basic: jobs go in the order they were submitted"
    if not pt.endswith("multifactor"):
        return "unknown", f"PriorityType {pt or 'not reported'}"
    if "ACCRUE_ALWAYS" in flags:
        return "yes", "priority/multifactor with ACCRUE_ALWAYS: a waiting job's age counts from its submission"
    if age == 0:
        return "yes", "priority/multifactor without an age weight (PriorityWeightAge 0): the earlier job goes first"
    if age is None:
        return "unknown", "priority/multifactor, PriorityWeightAge not reported"
    return "no", (f"priority/multifactor with PriorityWeightAge {age:g} and without ACCRUE_ALWAYS: a job waiting for "
                  f"a dependency gains no age, so jobs already eligible go first once the current job ends")


def slurm_nodes() -> list[dict]:
    """Each SLURM node (scontrol -o show node): name, state, usable, CPUs, allocated CPUs, memory (MB)."""
    try:
        r = subprocess.run(["scontrol", "-o", "show", "node"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in r.stdout.splitlines():
        f = dict(kv.split("=", 1) for kv in line.split() if "=" in kv)
        if "NodeName" not in f:
            continue
        flags = f.get("State", "").upper().split("+")
        st = flags[0].lower() if flags and flags[0] else "?"
        bad = st.rstrip("*") in ("down", "drain", "fail", "future", "inval", "unknown") or \
            any(x in ("DRAIN", "DRAINED", "DRAINING", "NOT_RESPONDING", "FAIL") for x in flags[1:])
        try:
            out.append({"name": f["NodeName"], "state": st + ("+" + "+".join(flags[1:]).lower() if len(flags) > 1 else ""),
                        "usable": not bad, "cpus": int(f.get("CPUTot", 0) or 0), "alloc": int(f.get("CPUAlloc", 0) or 0),
                        "mem": int(f.get("RealMemory", 0) or 0), "host": f.get("NodeHostName", ""),
                        "addr": f.get("NodeAddr", "")})
        except ValueError:
            continue
    return out


def local_node(nodes: list) -> str | None:
    """The SLURM node that is this machine: by host name (NodeName, NodeHostName), else by address (NodeAddr)."""
    import socket
    names = {socket.gethostname(), socket.gethostname().split(".")[0]}
    for n in nodes:
        if n["name"] in names or n.get("host") in names or (n.get("host") or "").split(".")[0] in names:
            return n["name"]
    addrs = set()
    try:
        r = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
        addrs.update(r.stdout.split())
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        addrs.update(a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None))
    except OSError:
        pass
    for n in nodes:
        if n.get("addr") in addrs:
            return n["name"]
    return None


SHARED_FS = ("nfs", "nfs4", "cifs", "smb", "smb2", "smbfs", "lustre", "gpfs", "beegfs", "ceph", "cephfs", "glusterfs",
             "fuse.sshfs", "fuse.glusterfs", "fuse.cephfs", "panfs", "wekafs", "afs")


def shared_home() -> bool:
    """The home folder is on a network filesystem (a job on another node would see the same run folders)."""
    try:
        r = subprocess.run(["stat", "-f", "-c", "%T", str(Path.home())], capture_output=True, text=True, timeout=5)
        t = r.stdout.strip().lower()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return t in F.SHARED_FS or t.startswith(("nfs", "fuse.s", "ceph", "lustre", "gpfs"))


def slurm_jobs() -> list[dict]:
    """The user's queued and running translator jobs (job names '<cli>:<request>:<study>', docs/EXECUTION.md)."""
    clis = {t["cli"]: k for k, t in F.REGISTRY.items()}
    try:
        r = subprocess.run(["squeue", "-h", "-u", os.environ.get("USER", ""), "-o",
                            "%i|%j|%T|%M|%l|%C|%R|%S|%N|%n|%L|%Z"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in r.stdout.splitlines():
        f = (line.split("|") + [""] * 12)[:12]
        cli, _, rest = f[1].partition(":")
        if cli not in clis:
            continue
        req, _, study = rest.partition(":")
        # nodes: where it runs (%N); req_nodes: the --nodelist it asked for (%n), which the router counts per node
        j = {"id": f[0], "key": clis[cli], "request": req, "study": study, "state": f[2], "elapsed": f[3],
             "limit": f[4], "cpus": f[5], "reason": f[6], "start": f[7], "nodes": f[8], "req_nodes": f[9],
             "time_left": f[10]}
        if f[2] == "RUNNING" and f[11]:
            c = F.chain_info(Path(f[11]), f[10])
            if c:
                j["chain"] = c
        out.append(j)
    return out


def slurm_minutes(t: str | None) -> float | None:
    """A SLURM duration ([D-]HH:MM:SS, MM:SS, or minutes) in minutes; None for UNLIMITED, N/A and the unreadable."""
    t = str(t or "").strip()
    if not t or t.upper() in ("UNLIMITED", "INFINITE", "N/A", "NOT_SET"):
        return None
    try:
        days = 0
        if "-" in t:
            d, t = t.split("-", 1)
            days = int(d)
        parts = [float(x) for x in t.split(":")]
        if len(parts) == 1 and not days:
            return parts[0]                      # plain minutes (sbatch --time=510)
        while len(parts) < 3:
            parts.insert(0, 0.0)
        h, m, s = parts[-3:]
        return days * 1440 + h * 60 + m + s / 60
    except ValueError:
        return None


def chain_info(folder: Path, time_left: str) -> dict | None:
    """A running job of a multi-job run whose next job already waits for it (job.json 'next_job': cfdt's chain
    'together'): its runs follow one another as a block. {mode, segment, max_jobs, job_min, time_left_min, end_min}:
    end_min is when the block ends at the latest (this job's time left, then each remaining job's limit)."""
    try:
        j = json.loads((folder / "job.json").read_text())
    except (OSError, ValueError):
        return None
    nx = j.get("next_job") or {}
    if not nx.get("job_id") or nx.get("dropped"):
        return None
    try:
        meta = json.loads((folder.parent / "request.json").read_text())
        tr = (((meta.get("studies") or {}).get(folder.name) or {}).get("solve") or {}).get("transient") or {}
        max_jobs = int(tr.get("max_jobs") or 0) or None
    except (OSError, ValueError, TypeError, AttributeError):
        max_jobs = None
    seg = int(j.get("segment") or 1)
    job_min = F.slurm_minutes(nx.get("slurm_time") or j.get("slurm_time"))
    left = F.slurm_minutes(time_left)
    out = {"mode": "together", "segment": seg, "max_jobs": max_jobs, "job_min": job_min, "time_left_min": left,
           "next_job": str(nx["job_id"])}
    if left is not None and job_min is not None:
        out["end_min"] = round(left + max(0, (max_jobs or seg + 1) - seg) * job_min, 1)
    return out


def slurm_notes(info: dict) -> list[str]:
    out = []
    if info.get("error"):
        out.append(f"sbatch is here but sinfo failed ({info['error']}): is slurmctld running?")
    if info.get("nodes_usable") == 0 or (info.get("nodes_usable") is None and
                                          info.get("state", "").rstrip("*") in ("down", "drain", "drng", "fail")):
        out.append(f"the node is '{info['state']}': jobs will wait until it is back (scontrol update ... state=resume)")
    if (info.get("cluster_nodes") or 1) > 1 and not info.get("node"):
        out.append(f"SLURM has {info['cluster_nodes']} nodes ({info.get('nodes')}) but none of them is this machine "
                   f"(by name or address): jobs cannot be kept on it; check NodeName/NodeAddr in slurm.conf")
    if info.get("SelectType", "").endswith("linear"):
        out.append("SelectType=select/linear gives each job the whole machine: studies run one at a time "
                   "(select/cons_tres lets them share it by cores; see BACKENDS.md)")
    return out


def executor_keys(keys: list[str]) -> list[str]:
    return [k for k in keys if F.REGISTRY[k].get("executor")]


def slurm_interactive(keys: list[str]) -> dict | None:
    """Offers to run long studies of these translators as SLURM jobs (P_EXECUTOR=slurm in config/env)."""
    keys = F.executor_keys(keys)
    if not keys:
        return None
    info = F.slurm_info()
    if info is None:
        return None
    F.say("\nSLURM")
    cpus = f"{info['cpus']} CPUs ({info.get('cpus_allocated', 0)} in use)" if "cpus" in info else "?"
    F.say(f"  {info['sbatch']}; node {info.get('nodes', '?')}: {cpus}, time limit {info.get('time_limit', '?')}, "
        f"{info.get('SelectType', '?')}")
    for n in F.slurm_notes(info):
        F.warn(n)
    if info.get("AccountingStorageType", "").endswith("none"):
        F.say("  No accounting (sacct): the translators judge finished jobs from their job.log, which is enough.")
    F.say("  As SLURM jobs, long studies from every chat share this machine through one queue, and they keep")
    F.say("  running when a conversation or its ssh connection ends (docs/EXECUTION.md).")
    cur = F.env_read()
    pre = [F.REGISTRY[k]["executor"]["prefix"] for k in keys]
    now = all(cur.get(f"{p}_EXECUTOR") == "slurm" for p in pre)
    if F.yes(f"Run long studies of {', '.join(keys)} as SLURM jobs?", True if not any(f"{p}_EXECUTOR" in cur for p in pre) else now):
        F.env_set({f"{p}_EXECUTOR": "slurm" for p in pre})
        for k in keys:
            st = F.tool_status(k) if F.REGISTRY[k]["status"] else None
            if st is not None and "_error" not in st and "executor" not in st:
                F.say(f"  note: {k} {st.get('translator', '')} does not implement it yet; the setting takes effect "
                    f"once it does (llmt update)")
    else:
        F.env_set({f"{p}_EXECUTOR": "local" for p in pre})
    return info


def suggest_tuning(keys: list[str], cur_env: dict[str, str]) -> tuple[dict, list[str]]:
    """Suggested config/env values: MPI ranks per study = (physical cores - a few kept free for the
    system, meshing and the servers) / concurrent studies (workers); plus the registry's fixed values."""
    cpu = F.cpu_info()
    reserve = 0 if cpu["physical"] <= 4 else (1 if cpu["physical"] <= 8 else 2)
    usable = max(1, cpu["physical"] - reserve)
    si = F.slurm_info() if any(cur_env.get(f"{F.REGISTRY[k]['executor']['prefix']}_EXECUTOR") == "slurm"
                             for k in F.executor_keys(keys)) else None
    if si and si.get("cpus") and si["cpus"] < usable:
        usable = si["cpus"]
    out, notes = {}, []
    for k in keys:
        t = F.REGISTRY[k].get("tuning")
        if not t:
            continue
        workers = cur_env.get(t["workers"]) or str(t["workers_default"])
        try:
            w = max(1, int(workers))
        except ValueError:
            w = t["workers_default"]
        out[t["procs"]] = str(max(1, usable // w))
        notes.append(f"{t['procs']}={out[t['procs']]}: {usable} cores ({cpu['physical']} - {reserve} kept free) "
                     f"/ {t['workers']}={w} (studies at a time" + (", the rest wait in SLURM's queue)" if si else ")"))
        for var, val in t.get("set", {}).items():
            out[var] = val
            if t.get("why"):
                notes.append(f"{var}={val}: {t['why']}")
    return out, notes


def tune_suggestions(keys: list[str]) -> tuple[dict, list[str]]:
    """What llmt tune suggests for config/env (SLURM executor when sbatch works, MPI ranks, timeouts), and why."""
    sug, lines = {}, []
    si = F.slurm_info() if F.executor_keys(keys) else None
    if si:
        lines += [f"warning: {n}" for n in F.slurm_notes(si)]
        if not si.get("error"):
            sug.update({f"{F.REGISTRY[k]['executor']['prefix']}_EXECUTOR": "slurm" for k in F.executor_keys(keys)})
            lines.append(f"SLURM: {si.get('cpus', '?')} CPUs on {si.get('node') or si.get('nodes', '?')}: long studies go to its queue")
            if (si.get("cluster_nodes") or 1) > 1 and si.get("node"):
                shared = si.get("shared_home")
                val = "any" if shared else "local"
                lines.append(f"cluster of {si['cluster_nodes']} nodes ({si.get('nodes')}); this machine is {si['node']}; "
                             + ("the home folder is shared: SLURM may run jobs on any node (_SLURM_NODE=any)" if shared else
                                "the home folder is not shared: jobs stay on this node (_SLURM_NODE=local), since "
                                "their run folders are only here"))
                cur = F.env_effective()
                for k in F.executor_keys(keys):
                    pre = F.REGISTRY[k]["executor"]["prefix"]
                    sug[f"{pre}_SLURM_NODE"] = val
                    st = F.tool_status(k) if F.REGISTRY[k]["status"] else None
                    knows = isinstance(st, dict) and isinstance(st.get("executor"), dict) and "node" in st["executor"]
                    args = cur.get(f"{pre}_SLURM_ARGS", "")
                    if val == "local" and not knows and not re.search(r"(--nodelist|-w)\b", args):
                        sug[f"{pre}_SLURM_ARGS"] = (args + " " if args else "") + f"--nodelist={si['node']}"
                        lines.append(f"  {k} does not know {pre}_SLURM_NODE yet: --nodelist={si['node']} in "
                                     f"{pre}_SLURM_ARGS until it does")
    cpu = F.cpu_info()
    lines.append(f"CPU: {cpu['physical']} physical cores, {cpu['logical']} logical")
    s2, notes = F.suggest_tuning([k for k in keys if F.REGISTRY[k].get("tuning")], {**F.env_effective(), **sug})
    sug.update(s2)
    lines += [f"  {n}" for n in notes]
    return sug, lines


def env_refresh() -> list[str]:
    """Adds the commented description of every registry variable that config/env does not mention yet (new
    since the file was written), in its translator's block. Values are never touched."""
    F.ensure_env_file()
    lines = F.ENV_FILE.read_text().splitlines()
    present = {m.group(1) for l in lines for m in [re.match(r"\s*#?\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", l)] if m}
    added = []
    for k, t in F.REGISTRY.items():
        missing = [v for v in t.get("env", {}) if v not in present]
        if not missing:
            continue
        new = [f"# {v + '=':17} # {t['env'][v]}" for v in missing]
        head = next((i for i, l in enumerate(lines) if l.startswith(f"# --- {k} (")), None)
        if head is None:
            lines += ([""] if lines and lines[-1].strip() else []) + [f"# --- {k} ({t['repo']})"] + new
        else:
            j = head + 1
            while j < len(lines) and lines[j].strip():
                j += 1
            lines[j:j] = new
        added += missing
    if added:
        F.ENV_FILE.write_text("\n".join(lines) + "\n")
    return added


def auto_tune(keys: list[str]) -> None:
    """After install/update: config/env gets llmt tune's suggestions for the settings it does not have yet.
    Values already set (also 'local' or an empty value) are kept; differences are only reported."""
    keys = [k for k in keys if F.REGISTRY[k].get("tuning") or F.REGISTRY[k].get("executor")]
    added = F.env_refresh()
    if not keys and not added:
        return
    F.say("\nSettings for this machine (config/env)")
    if added:
        F.say(f"  described the new settings {', '.join(added)} (commented out)")
    if not keys:
        return
    sug, lines = F.tune_suggestions(keys)
    cur = F.env_read()
    fill = {v: x for v, x in sug.items() if v not in cur}
    differ = {v: (cur[v], x) for v, x in sug.items() if v in cur and cur[v] != x}
    if fill:
        for line in lines:
            F.say(f"  {line.strip()}" if not line.startswith("  ") else line)
        F.env_set(fill)
        for v, x in fill.items():
            F.say(f"  set {v}={x}")
    for v, (have, want) in differ.items():
        F.say(f"  kept {v}={have or '(empty)'} (llmt tune suggests {want}: llmt tune --apply takes it)")
    if not fill and not differ:
        F.say("  as llmt tune suggests")


def tune_interactive(keys: list[str]) -> None:
    F.env_refresh()
    F.slurm_interactive(keys)
    keys = [k for k in keys if F.REGISTRY[k].get("tuning")]
    if not keys:
        return
    cur = F.env_read()
    cpu = F.cpu_info()
    sug, notes = F.suggest_tuning(keys, cur)
    F.say("\nRun limits for this machine (config/env)")
    kinds = " (" + " + ".join(f"{n} {name}" for n, name in cpu["kinds"]) + ")" if cpu["kinds"] else ""
    F.say(f"  CPU: {cpu['physical']} physical cores{kinds}, {cpu['logical']} logical")
    if cpu["kinds"]:
        F.say("  Mixed core types: MPI ranks on efficiency cores run slower and the others wait for them;")
        F.say("  if a benchmark runs as fast with fewer ranks, use the number of performance cores.")
    for n in notes:
        F.say(f"  {n}")
    rows = []
    for var, val in sug.items():
        have = cur.get(var)
        rows.append((var, val, have))
        F.say(f"    {var:14} suggested {val:7}" + (f" current {have}" if have else ""))
    if all(have == val for _, val, have in rows):
        F.say("  config/env already has these.")
        return
    if F.yes("Write the suggested values to config/env (values you set before are replaced)?", True):
        F.env_set({var: val for var, val, _ in rows})
    elif F.yes("Set them one by one?", True):
        for k in keys:
            t = F.REGISTRY[k]["tuning"]
            w = F.ask(f"{t['workers']} (studies at a time)", cur.get(t["workers"]) or str(t["workers_default"]))
            F.env_set({t["workers"]: w})
            sug2, _ = F.suggest_tuning([k], {**cur, t["workers"]: w})
            v = F.ask(f"{t['procs']} (MPI ranks per study; '-' clears)", sug2[t["procs"]])
            F.env_set({t["procs"]: "" if v == "-" else v})
            for var, val in t.get("set", {}).items():
                v = F.ask(f"{var} ('-' clears)", cur.get(var) or val)
                F.env_set({var: "" if v == "-" else v})
    else:
        return
    F.say(f"  {F.ENV_FILE} updated. Per study, a 'procs' in the study itself still overrides it; so do")
    F.say("  VAR=value settings in an MCP entry (llmt mcp setup).")


