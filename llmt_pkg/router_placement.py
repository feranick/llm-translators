"""llmt_pkg.router_placement — queue estimation, memory/after/host filtering, and placement for llmt_router."""
from __future__ import annotations

import copy
import math
import re
import shlex
import subprocess
import threading
import time

from .router_client import F, fmt_mb, iso_in, parse_mem_mb, set_in, vkey


class PlacementMixin:
    """Placement, queue-start estimation, memory/run.after/run.host filtering mixed into Router."""

    WAITING_REASONS = ("Dependency", "JobHeldUser", "JobHeldAdmin", "DependencyNeverSatisfied", "BeginTime")

    def candidates(self, sts: dict) -> list:
        return [n for n in (h["name"] for h in self.ordered())
                if sts.get(n, {}).get("reachable") and sts[n].get("version") and not sts[n].get("backends_missing")]

    @staticmethod
    def nodelist(st: dict) -> str | None:
        """The node(s) this machine's jobs are kept on, for the start estimate (docs/EXECUTION.md, P_SLURM_NODE):
        what the translator reports, else a --nodelist in its SLURM arguments, else (a cluster of several nodes
        without a shared home) the machine's own node. None: SLURM may choose any node."""
        ex = st.get("executor") or {}
        sl = st.get("slurm") or {}
        node = ex.get("node")
        if isinstance(node, dict):
            if node.get("setting") == "any" or (node.get("nodelist") is None and "setting" in node):
                return node.get("nodelist")
            if node.get("nodelist"):
                return node["nodelist"]
        elif isinstance(node, str) and node and node not in ("local", "any"):
            return node
        m = re.search(r"(?:--nodelist[= ]|-w\s*)(\S+)", str(ex.get("args") or ex.get("slurm_args") or ""))
        if m:
            return m.group(1)
        if (sl.get("cluster_nodes") or 1) > 1 and sl.get("node") and not sl.get("shared_home"):
            return sl["node"]
        return None

    @staticmethod
    def chain_block(res: tuple, st: dict) -> tuple:
        """A multi-job run in 'together' mode (cfdt 2026.11.18: its next job is submitted when the current one starts,
        so it is ahead of anything submitted later) keeps its node for all of its jobs. SLURM's estimate for another
        study frees the CPUs when the current job ends, because a job waiting on a dependency is not planned. So when the study
        would start at about that job's end, it starts when the block ends (status 'chains': end_min, an upper bound
        from the jobs' limits)."""
        wait, why = res
        if wait is None or wait < 0.5 or ((st.get("slurm") or {}).get("chain_together") == "no"):
            return res                     # (a scheduler where the next job does not go first: no block)
        blocks = [c for c in st.get("chains") or [] if c.get("time_left_min") is not None and c.get("end_min")
                  and c["time_left_min"] <= wait + 5 and c["end_min"] > wait]
        if not blocks:
            return res
        c = min(blocks, key=lambda x: x["end_min"])
        left = max(0, (c.get("max_jobs") or c.get("segment", 1) + 1) - c.get("segment", 1))
        return (float(c["end_min"]), f"{why}; but {c.get('study')} (job {c.get('job')}) runs as one block (chain "
                                     f"'together': {left} more job(s) follow at once), so the node is busy until about "
                                     f"{c['end_min']:.0f} min")

    @staticmethod
    def node_start(text: str, procs: int, cpus: int, node: str) -> tuple | None:
        """(minutes, why) until `procs` CPUs are free on the node, from its running jobs' time left (squeue %C|%L,
        between @@RUN and @@PD), or None when that can't be told: no data, running jobs squeue doesn't show (fewer CPUs
        than sinfo's allocated count, @@ALLOC A/I/O/T: other users' jobs hidden), or a pending job that could go
        first (one for this node or for any node, not waiting on a dependency or a hold)."""
        ma = re.search(r"@@ALLOC (\d+)/\d+/\d+/(\d+)", text)
        if "@@RUN" not in text or "@@PD" not in text or not ma:
            return None
        alloc, cpus = int(ma.group(1)), int(ma.group(2)) or cpus
        run_part = text.split("@@RUN", 1)[1].split("@@PD", 1)[0]
        pd_part = text.split("@@PD", 1)[1].split("@@END", 1)[0]
        for line in pd_part.splitlines():
            f = line.strip().split("|")
            if len(f) < 3 or not f[0].strip():
                continue
            wants = f[1].strip()
            if wants and node not in wants.split(",") and "[" not in wants:
                continue                           # pending for another node (a bracketed list counts as this one)
            if not any(f[2].strip().startswith(w) for w in PlacementMixin.WAITING_REASONS):
                return None                        # it may go first: SLURM's plan stands
        jobs = []
        for line in run_part.splitlines():
            f = line.strip().split("|")
            if len(f) < 2 or not f[0].strip().isdigit():
                continue
            left = F.L.slurm_minutes(f[1].strip())
            if left is None:                       # no limit: it never frees its CPUs
                left = float("inf")
            jobs.append((left, int(f[0])))
        if sum(c for _, c in jobs) < alloc:
            return None                            # CPUs in use by jobs squeue doesn't list
        free = cpus - sum(c for _, c in jobs)
        if free >= procs:
            return 0.0, f"starts now ({free} of {cpus} CPUs free on node {node})"
        for left, c in sorted(jobs):
            free += c
            if free >= procs and left != float("inf"):
                return float(left), (f"{procs} CPUs free on node {node} in {left:.0f} min, when its running jobs "
                                     f"end (the jobs pending there wait on a dependency or a hold)")
        return None

    def expected_start(self, name: str, st: dict, procs: int, minutes: float, mem_mb: float | None) -> tuple:
        """Minutes until a job of this size would start on the machine, and why."""
        ex = st.get("executor") or {}
        if ex.get("kind") == "slurm" and st.get("slurm") and st["slurm"].get("nodes_usable") == 0:
            return None, f"its SLURM node is {st['slurm'].get('state')}"
        if ex.get("kind") == "slurm" and st.get("slurm"):
            kind = (self.t.get("executor") or {}).get("kind", "mpi")
            size = f"-n {procs}" if kind == "mpi" else f"-n 1 -c {procs}"
            mins = max(1, int(math.ceil(minutes or ex.get("time_limit_min") or 60)))
            mem = f" --mem={int(mem_mb)}M" if mem_mb else ""
            nl = self.nodelist(st)
            mem += f" --nodelist={nl}" if nl else ""
            ck = (name, procs, mins, mem)
            hit = self.start_cache.get(ck)
            if hit and time.time() - hit[0] < F.START_TTL:
                return self.chain_block(hit[1], st)
            script = (f'd=$(sbatch --test-only {size} -t {mins}{mem} --wrap=true 2>&1); echo "$d"; '
                      f's=$(echo "$d" | sed -n "s/.*to start at \\([^ ]*\\).*/\\1/p" | head -1); '
                      f'[ -n "$s" ] && echo "@@START $(date -d "$s" +%s 2>/dev/null) $(date +%s)"')
            node = nl or (st["slurm"].get("node") or "")
            if node and "," not in node:
                # the node's own picture, for when SLURM's plan is later than its running jobs allow (spark2,
                # 2026-11-19: --test-only said 12:41 while the only running job ended at 11:06 and the only pending
                # one waited on it)
                script += (f'; echo "@@ALLOC $(sinfo -h -n {shlex.quote(node)} -o %C 2>/dev/null | head -n 1)"; '
                           f'echo "@@RUN"; squeue -h -t R -w {shlex.quote(node)} -o "%C|%L" 2>/dev/null; '
                           f'echo "@@PD"; squeue -h -t PD -o "%C|%n|%r" 2>/dev/null; echo "@@END"')
            if nl:
                # a node of a cluster: SLURM's estimate counts every running job's whole time limit, those on the
                # other nodes included. All CPUs of the node idle and nothing pending for it: it starts now.
                nodes = [x for x in nl.split(",") if x]
                checks = " ".join(f'$(sinfo -h -n {shlex.quote(n)} -o %C 2>/dev/null | head -n 1)' for n in nodes)
                pend = "|".join(re.escape(n) for n in nodes)
                script = (f'c="{checks}"; p=$(squeue -h -t PD -o %n 2>/dev/null | grep -cE "(^|,)({pend})(,|$)"); '
                          f'echo "@@IDLE $p $c"; ok=1; [ "$p" = 0 ] || ok=0; [ -n "$c" ] || ok=0; '
                          f'for x in $c; do a=${{x%%/*}}; t=${{x##*/}}; y=${{x#*/}}; i=${{y%%/*}}; '
                          f'{{ [ "$a" = 0 ] && [ "$i" = "$t" ]; }} || ok=0; done; '
                          f'if [ "$ok" = 0 ]; then {script}; fi')
            try:
                r = F.remote_cmd(self.host(name), script, timeout=60)
                m = re.search(r"@@START (\d+) (\d+)", r.stdout)
                mi = re.search(r"@@IDLE (\d+)((?: \d+/\d+/\d+/\d+)+)", r.stdout)
                idle_all = bool(mi) and mi.group(1) == "0" and all(
                    a == "0" and i == t for a, i, _, t in (x.split("/") for x in mi.group(2).split()))
                if idle_all:
                    tot = sum(int(x.split("/")[3]) for x in mi.group(2).split())
                    res = (0.0, f"starts now (all {tot} CPUs idle on node {nl}, nothing pending for it)")
                elif m and (int(m.group(1)) - int(m.group(2))) / 60.0 >= F.NO_START_MIN:
                    res = (None, F.NO_START_WHY)                # SLURM's one-year placeholder: no start time
                elif m:
                    wait = max(0.0, (int(m.group(1)) - int(m.group(2))) / 60.0)
                    sl = st["slurm"]
                    free = (sl.get("cpus") or 0) - (sl.get("cpus_allocated") or 0)
                    why = ("starts now" if wait < 0.5 else f"SLURM expects a start in {wait:.0f} min") + \
                          f" ({free} of {sl.get('cpus')} CPUs free" + (f" on node {nl}" if nl else "") + ")"
                    own = self.node_start(r.stdout, procs, sl.get("cpus") or 0, node)
                    if own is not None and own[0] < wait - 5:
                        why = (f"{own[1]} (SLURM's plan says {wait:.0f} min, later than the node's running jobs "
                               f"allow)")
                        wait = own[0]
                    res = (wait, why)
                else:
                    res = (None, "sbatch --test-only gave no start time: " + (r.stdout + r.stderr).strip()[-160:])
            except (OSError, subprocess.TimeoutExpired) as exc:
                res = (None, f"sbatch --test-only failed: {exc}")
            self.start_cache[ck] = (time.time(), res)
            return self.chain_block(res, st)  # a SLURM machine without a start time is not judged by its load
        load, cores = st.get("load"), st.get("cores")
        if load is None or not cores:
            return 0.0, "load unknown"
        busy = load / cores
        wait = max(0.0, (busy - 0.7) * 30.0)
        return wait, f"load {load:.1f} on {cores} cores" + ("" if wait == 0 else f" (busy: ~{wait:.0f} min)")

    @staticmethod
    def study_mems(studies: dict) -> dict:
        """{study: (MB, as written)} for the studies that set run.mem."""
        out = {}
        for k, s in (studies or {}).items():
            run = s.get("run") if isinstance(s, dict) else None
            v = run.get("mem") if isinstance(run, dict) else None
            mb = parse_mem_mb(v)
            if mb:
                out[k] = (mb, str(v))
        return out

    def mem_filter(self, cands: list, sts: dict, needs_for, manual, wants: dict, warnings: list,
                   validated: bool = False) -> list:
        """Leaves out the machines whose largest job memory is below what a study needs there (needs_for(machine)
        -> {study: (MB, how it is known)}), saying which study excludes which machine. The limit is the machine's cap
        (executor.caps: a node's SLURM memory, or *_MAX_MEM; machines() shows it as max_job_mem), never its free
        memory: a busy machine is judged by its queue (the start estimate), not left out. A run.host never gets
        overridden: when every machine run.host allows is left out, the call is refused, with the studies that
        exclude it and what to do. validated: the needs come from validation, which may have copied small inputs."""
        done = ("Nothing was placed or submitted; only small input files (under 25 MB) may already have been copied "
                "to the machines it was validated on") if validated else "Nothing was placed or copied"
        keep, why = [], {}
        for n in cands:
            cap = self.mem_cap_mb(sts.get(n) or {})
            over = [(k, label) for k, (mb, label) in (needs_for(n) or {}).items() if cap is not None and mb > cap]
            if over:
                why[n] = [f"{k} needs {label}, which excludes {n} (its largest job: {fmt_mb(cap)})" for k, label in over]
            else:
                keep.append(n)
        if not why:
            return cands
        reasons = "; ".join(r for n in cands if n in why for r in why[n])
        if not keep:
            if manual:
                pinned = ", ".join(sorted(wants))
                heavy = sorted({r.split(" needs ")[0] for n in why for r in why[n]})
                raise ValueError(
                    f"run.host asks for {' or '.join(manual)} ({pinned}), but {reasons}. {done}: "
                    f"put {', '.join(heavy)} in a separate request (for a machine with enough memory), or give "
                    f"run.host a machine that can take every study.")
            raise ValueError(f"no machine can take every study: {reasons}. {done}: lower "
                             f"run.mem, or split the request so that each part fits a machine.")
        for n in cands:
            if n in why:
                warnings.append(f"{n} left out: " + "; ".join(why[n]))
        return keep

    @staticmethod
    def request_mem(studies: dict) -> tuple:
        """-> (MB, as written) of the largest run.mem among the studies; (None, None) when none sets one."""
        best = (None, None)
        for s in (studies or {}).values():
            run = s.get("run") if isinstance(s, dict) else None
            v = run.get("mem") if isinstance(run, dict) else None
            mb = parse_mem_mb(v)
            if mb and (best[0] is None or mb > best[0]):
                best = (mb, str(v))
        return best

    @staticmethod
    def mem_cap_mb(st: dict) -> float | None:
        """The most memory one job can get on the machine: executor.caps.mem_mb, else caps.mem parsed. None:
        unknown (an older version, or no limit reported)."""
        caps = ((st.get("executor") or {}).get("caps") or {})
        v = caps.get("mem_mb")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
        return parse_mem_mb(caps.get("mem"))

    # ---- run.after: a study that waits until other runs have ended (llmt-runtime 2026.11.18.1)
    @staticmethod
    def after_studies(studies: dict) -> list:
        """The studies that give run.after or run.after_mode."""
        return [k for k, s in (studies or {}).items() if isinstance(s, dict) and isinstance(s.get("run"), dict)
                and ("after" in s["run"] or "after_mode" in s["run"])]

    def after_versions(self, cands: list, sts: dict, warnings: list) -> tuple:
        """-> (the candidates whose translator accepts run.after, {machine: version} of those left out). A translator
        accepts it from the version translators.json names as after_since (its run keys and validation; llmt-runtime
        2026.11.18.1 does the rest); without one, none of its releases does, and the call is refused here with what is
        missing, instead of failing at each machine's validation."""
        need = self.t.get("after_since")
        if not need:
            raise ValueError(f"{self.key} does not accept run.after yet: no {self.key} release has 'after' and "
                             f"'after_mode' in its run keys (with llmt-runtime's after_problems in its validation). Run "
                             f"these studies when the runs they wait for have ended, or without run.after. Nothing was "
                             f"placed or copied.")
        ok = [n for n in cands if sts.get(n, {}).get("version") and vkey(sts[n]["version"]) >= vkey(need)]
        old = {n: sts.get(n, {}).get("version") or "?" for n in cands if n not in ok}
        if not ok:
            raise ValueError(f"run.after needs {self.key} >= {need}; installed: "
                             + (", ".join(f"{n} {v}" for n, v in old.items()) or "no machine can take it now")
                             + f". Deploy {self.key} {need} or later (llmt pin {self.key}, then llmt deploy on each "
                               f"machine). Nothing was placed or copied.")
        if old:
            warnings.append(f"left out for run.after (needs {self.key} >= {need}): "
                            + ", ".join(f"{n} {v}" for n, v in old.items()))
        return ok, old

    def after_machine(self, studies: dict, sts: dict) -> tuple:
        """-> (the machine holding every run the studies' run.after names in other requests, or None when they name
        none; refusal text or None). '<study>' refs (same request) do not place. A request the router's map does not
        know is looked for in each machine's output folder."""
        refs = []
        for k, s in (studies or {}).items():
            run = s.get("run") if isinstance(s, dict) else None
            a = run.get("after") if isinstance(run, dict) else None
            for ref in ([a] if isinstance(a, str) else list(a) if isinstance(a, (list, tuple)) else []):
                if isinstance(ref, str) and "/" in ref.strip().rstrip("/"):
                    refs.append((k, ref.strip().rstrip("/")))
        if not refs:
            return None, None
        where: dict = {}
        for k, ref in refs:
            hits = {h[0] for h in self.ref_hits(ref)}
            if not hits and not ref.startswith("/"):
                hits = set(self.request_on(ref.split("/", 1)[0], sts))
            if not hits:
                return None, (f"run.after {ref!r} ({k}): no machine has that request (machines() lists them; give "
                              f"'<request>/<study>' of a request that ran there). Nothing was placed or copied.")
            if len(hits) > 1:
                return None, (f"run.after {ref!r} ({k}): the request exists on {', '.join(sorted(hits))}; give its "
                              f"absolute path on the machine that ran it. Nothing was placed or copied.")
            where.setdefault(hits.pop(), []).append(ref)
        if len(where) > 1:
            return None, ("run.after names runs on different machines (" + "; ".join(
                f"{m}: {', '.join(r)}" for m, r in where.items()) + "): a study can only wait for runs of its own "
                "machine; split the request. Nothing was placed or copied.")
        return next(iter(where)), None

    def request_on(self, req: str, sts: dict) -> list:
        """The machines whose output folder holds request req (one ssh per machine, in parallel)."""
        found: dict = {}

        def one(h):
            out = (sts.get(h["name"]) or {}).get("out_dir")
            if not out:
                return
            try:
                r = F.remote_cmd(h, f"test -f {shlex.quote(out + '/' + req + '/request.json')} && echo yes", timeout=15)
                if "yes" in r.stdout:
                    found[h["name"]] = out + "/" + req
            except (OSError, subprocess.TimeoutExpired):
                pass
        ths = [threading.Thread(target=one, args=(h,), daemon=True) for h in self.ordered()]
        for t in ths:
            t.start()
        for t in ths:
            t.join(20)
        for n, path in found.items():
            self.remember(path, n)
        return [h["name"] for h in self.ordered() if h["name"] in found]

    def validate_tool(self) -> str | None:
        names = {t["name"] for t in self.tools}
        return next((n for n in ("validate_studies", "validate_goals") if n in names), None)

    def place(self, tool: str, args: dict, deadline: float | None = None) -> tuple:
        """-> (machine name, args to send, router info) for a call that starts work. Placement takes at most about
        half of the call's time budget; the rest is the run's own wait."""
        deadline = deadline or (time.time() + F.BUDGET)
        p_end = time.time() + (deadline - time.time()) * 0.5
        warnings: list = []
        arg = next((a for a in F.PLACE_ARGS if isinstance(args.get(a), dict)), None)
        studies = copy.deepcopy(args.get(arg)) if arg else {}
        manual: list | None = None
        wants: dict = {}                      # study -> its run.host (a name, or names in order of preference)
        for k, s in studies.items():
            run = s.get("run") if isinstance(s, dict) else None
            if isinstance(run, dict) and "host" in run:
                want = run.pop("host")
                wants[k] = [want] if isinstance(want, str) else list(want or [])
                if not run:
                    s.pop("run")
        if wants:                              # every study's run.host must allow the one machine of the request
            why = self.host_conflict(wants)
            if why:
                raise ValueError(why)
            first = next(iter(wants.values()))
            manual = [m for m in first if all(m in v for v in wants.values())]
        send = dict(args, **({arg: studies} if arg else {}))
        sts = self.statuses([h["name"] for h in self.ordered()], wait=min(F.STATUS_WAIT, max(1.0, p_end - time.time())))
        cands = self.candidates(sts)
        unreach = [f"{n} ({str(s.get('error') or 'no answer')[:80]})" for n, s in sts.items() if not s.get("reachable")]
        if unreach:
            warnings.append(f"left out: {'; '.join(unreach)}")
        if manual:
            unknown = [m for m in manual if not self.host(m)]
            if unknown:
                raise ValueError(f"run.host: unknown machine {', '.join(unknown)} (known: "
                                 f"{', '.join(h['name'] for h in self.hosts)})")
            usable = [m for m in manual if m in cands]
            if not usable:
                raise ValueError(f"run.host: {', '.join(manual)} cannot run {self.key} now: " +
                                 "; ".join(f"{m}: {sts.get(m, {}).get('error') or 'translator or backends missing'}"
                                           for m in manual))
            cands = usable
        # memory: a machine whose largest job memory (executor.caps) is below a study's run.mem is left out, before
        # anything is validated or copied there (and again after validation, with its estimates)
        if arg:
            needs = {k: (mb, f"run.mem {txt}") for k, (mb, txt) in self.study_mems(studies).items()}
            cands = self.mem_filter(cands, sts, lambda n: needs, manual, wants, warnings)
        # run.after: a study waits for runs of one machine (llmt-runtime 2026.11.18.1): it goes where they are, and only
        # to a machine whose translator accepts it (translators.json after_since)
        old_after: dict = {}
        if arg and self.after_studies(studies):
            cands, old_after = self.after_versions(cands, sts, warnings)
        if arg:
            there, why_after = self.after_machine(studies, sts)
            if why_after:
                raise ValueError(why_after)
            if there:
                if manual and there not in manual:
                    raise ValueError(f"run.after waits for runs on {there}, but run.host asks for "
                                     f"{' or '.join(manual)}: a study can only wait for runs of its own machine. Nothing "
                                     f"was placed or copied.")
                if there in old_after:
                    raise ValueError(f"run.after waits for runs on {there}, whose {self.key} {old_after[there]} does not "
                                     f"accept run.after (it needs {self.key} >= {self.t['after_since']}): deploy it "
                                     f"there first. Nothing was placed or copied.")
                if there not in cands:
                    raise ValueError(f"run.after waits for runs on {there}, which cannot take {self.key} now. Nothing "
                                     f"was placed or copied.")
                cands = [there]
                warnings.append(f"kept on {there}: run.after waits for runs there")
        # init_from a finished run of another machine: checked there first (an unfinished one refuses the call
        # before anything is copied); it does not pin the call to that machine, the copy's time counts instead
        refs = self.init_refs(studies) if arg else []
        if refs:
            self.check_refs(refs)
            bad = [f"{r['study']}: init_from {r['hits'][-1][0]}:{r['ref']}: {p}" for r in refs
                   if not (r.get("check") or {}).get("ok") for p in (r.get("check") or {}).get("problems") or ["not ready"]]
            if bad:
                raise ValueError("; ".join(bad) + ". Nothing was submitted or copied.")
            if not manual:
                there = [n for n in self.transferring_to(refs, active=True) if n in cands]
                if there:
                    cands = there[:1]
                    warnings.append(f"kept on {there[0]}: the init_from run is copied there")
        no_init = copy.deepcopy(studies)
        for r in refs:
            set_in(no_init[r["study"]], r["keys"], None)
        aff = self.affinity(no_init) if arg else None
        if aff and not manual:
            if aff in cands:
                cands = [aff]
                warnings.append(f"kept on {aff}: the studies refer to a request there")
            else:
                warnings.append(f"the studies refer to a request on {aff}, which cannot take it now")
        # files on this computer: small ones are copied to every candidate to validate there; large ones only to the
        # chosen machine, and a call repeated while they copy stays on the machine receiving them
        files = self.local_files({arg: studies}) if arg else {}
        big = bool(files) and self.check_sizes(files) > F.STAGE_ALL_MB * F.MB
        if big and not manual and not aff:
            there = [n for n in cands if n in self.uploading_to(files)]
            if there:
                cands = there[:1]
                warnings.append(f"kept on {there[0]}: the input files are copied there")
        if not cands:
            raise ValueError("no machine can run " + self.key + " now: " +
                             "; ".join(f"{n}: {s.get('error') or ('backends missing: ' + ', '.join(s.get('backends_missing') or [])) if s.get('reachable') else s.get('error', 'unreachable')}"
                                       for n, s in sts.items()))
        vers = {n: sts[n].get("version") for n in cands}
        if len(set(vers.values())) > 1:
            warnings.append(f"{self.key} versions differ: " + ", ".join(f"{n} {v}" for n, v in vers.items()))
        # validation on each candidate: validity and estimates
        est: dict = {}
        vt = self.validate_tool() if arg else None
        if big and len(cands) > 1:
            vt = None
            warnings.append(f"the input files ({self.check_sizes(files) / F.MB:.0f} MB) are copied only to the chosen "
                            f"machine: placed by the queues, without validating on each machine first")
        study_est: dict = {}                    # machine -> study -> estimated memory (MB)
        if vt and studies:
            vres = self.call_all(cands, vt, {arg: studies}, deadline=min(p_end, time.time() + 15.0))
            ok = []
            for n in cands:
                v = vres.get(n)
                if refs:
                    self.fix_init_validation(v, n, refs)
                if isinstance(v, dict) and "unreachable" not in v:
                    src = v.get("studies") if isinstance(v.get("studies"), dict) else \
                        v.get("goals") if isinstance(v.get("goals"), dict) else v
                    per = {k: x for k, x in src.items() if isinstance(x, dict) and "ok" in x}
                    if per and all(x.get("ok") for x in per.values()):
                        ok.append(n)
                    study_est[n] = {k: float(x["estimate"]["mem_mb"]) for k, x in per.items()
                                    if isinstance(x.get("estimate"), dict) and x["estimate"].get("mem_mb")}
                    es = [x.get("estimate") for x in per.values() if isinstance(x.get("estimate"), dict)]
                    if es:
                        est[n] = {"minutes": sum(float(e.get("minutes") or 0) for e in es),
                                  "procs": max(int(e.get("procs") or 1) for e in es),
                                  "mem_mb": max(float(e.get("mem_mb") or 0) for e in es) or None}
            if ok and len(ok) < len(cands):
                warnings.append("not valid on " + ", ".join(n for n in cands if n not in ok) +
                                " (an older version?): left out")
                cands = ok
            # the memory each study will need there (the translator's estimate) against each machine's largest job
            if study_est:
                cands = self.mem_filter(cands, sts, lambda n: {
                    k: (mb, f"~{mb / 1024:.0f} GB (its estimate)") for k, mb in (study_est.get(n) or {}).items()},
                    manual, wants, warnings, validated=True)
        starts: dict = {}

        def one_start(n):
            st_, e_ = sts[n], est.get(n, {})
            pr = int(e_.get("procs") or (st_.get("executor") or {}).get("procs") or 1)
            starts[n] = self.expected_start(n, st_, pr, e_.get("minutes") or 0, e_.get("mem_mb"))
        ths = {n: threading.Thread(target=one_start, args=(n,), daemon=True) for n in cands}
        for t in ths.values():
            t.start()
        for t in ths.values():
            t.join(max(0.0, p_end - time.time()))
        rows = []
        for i, n in enumerate(cands):
            st = sts[n]
            e = est.get(n, {})
            minutes = e.get("minutes")
            start, why = starts.get(n, (None, "no queue estimate in time"))
            if start is None:
                if (st.get("executor") or {}).get("kind") == "slurm":
                    start = 1e6                # SLURM gave no start time (node down? limits?): only as a last resort
                    why = "SLURM gives no start time: " + why
                else:
                    start = 0.0
            run_min = (minutes or 0) * float(self.speed.get(n, 1.0))
            small = minutes is not None and minutes < self.small
            # init_from runs of another machine: copied here first (at COPY_MB_S), unless already imported here
            copy_b = sum(int((r.get("check") or {}).get("init_bytes") or 0) for r in refs
                         if self.foreign(r, n) and n not in self.transferring_to([r]))
            copy_min = copy_b / (F.COPY_MB_S * F.MB) / 60.0
            score = start + (0 if small else run_min) + copy_min - (0.5 * (len(self.prefer) - self.prefer.index(n))
                                                                     if n in self.prefer else 0)
            rows.append({"machine": n, "start_min": round(start, 1), "run_min": round(run_min, 1) if minutes else None,
                         "score": round(score, 2), "why": why + (f", estimate {minutes:.0f} min" if minutes else "") +
                         (f", copies {copy_b / F.MB / 1024:.1f} GB of init_from first (~{copy_min:.0f} min)" if copy_b else ""),
                         "version": st.get("version"),
                         **({"expected_start": iso_in(start)} if start < F.NO_START_MIN else {})})
        rows.sort(key=lambda r: (r["score"], cands.index(r["machine"])))
        best = rows[0]
        info = {"chose": best["machine"], "why": best["why"], "candidates": rows}
        if manual:
            info["why"] = f"chosen in run.host; {best['why']}"
        if warnings:
            info["warnings"] = warnings
        if refs:
            info["_init_refs"] = refs           # for tool_call: the copies (taken out of the answer)
        self.chain_default(best["machine"], sts.get(best["machine"]) or {}, send.get(arg) if arg else None, info)
        return best["machine"], send, info

    def chain_default(self, machine: str, st: dict, studies, info: dict) -> None:
        """A multi-job run's chain mode, where the translator has one (translators.json chain: {path, modes}, cfdt's
        solve.transient.chain, 'together' by default): on a machine whose scheduler does not let the next job go first
        (llmt status: slurm.chain_together 'no', priority/multifactor with an age weight), 'together' would hold no
        node, so a study that does not choose is sent with 'share', and the answer says so. A study's own choice is
        kept, with a warning when it is 'together' there."""
        spec = self.t.get("chain") or {}
        sl = st.get("slurm") or {}
        if not spec.get("path") or not isinstance(studies, dict) or sl.get("chain_together") != "no":
            return
        keys = spec["path"].split(".")
        set_to, kept = [], []
        for k, s in studies.items():
            parent = s
            for key in keys[:-1]:
                parent = parent.get(key) if isinstance(parent, dict) else None
            if not isinstance(parent, dict):
                continue                       # not a multi-job study (no solve.transient)
            if keys[-1] not in parent:
                parent[keys[-1]] = spec.get("share", "share")
                set_to.append(k)
            elif parent[keys[-1]] == spec.get("together", "together"):
                kept.append(k)
        why = sl.get("chain_together_why") or "the next job does not go first"
        if set_to:
            info.setdefault("warnings", []).append(
                f"{spec['path']} set to '{spec.get('share', 'share')}' for {', '.join(set_to)} on {machine}: {why}")
        if kept:
            info.setdefault("warnings", []).append(
                f"{spec['path']} 'together' kept for {', '.join(kept)} as given, but on {machine} {why}: the run may "
                f"not keep the node between its jobs")

    @staticmethod
    def take_host(args: dict) -> tuple:
        """-> (machines named in run.host, args without run.host, {arg: {study: its run.host}}) for studies / goals /
        study arguments. Each study keeps its own run.host (put_host puts it back for place(), which checks that
        they agree): never one study's host for another."""
        pinned: list = []
        per: dict = {}
        out = dict(args)
        for a in (*F.PLACE_ARGS, "study"):
            v = args.get(a)
            if not isinstance(v, dict):
                continue
            items = {"_": v} if a == "study" else v
            new = {}
            for k, st in items.items():
                if isinstance(st, dict) and isinstance(st.get("run"), dict) and "host" in st["run"]:
                    st = copy.deepcopy(st)
                    want = st["run"].pop("host")
                    per.setdefault(a, {})[k] = want
                    for m in ([want] if isinstance(want, str) else list(want or [])):
                        if m not in pinned:
                            pinned.append(m)
                    if not st["run"]:
                        st.pop("run")
                new[k] = st
            out[a] = new["_"] if a == "study" else new
        return pinned, out, per

    @staticmethod
    def put_host(args: dict, per: dict) -> dict:
        """Puts each study's own run.host back, for place() to read (it removes it again before sending)."""
        out = dict(args)
        for a in F.PLACE_ARGS:
            if isinstance(args.get(a), dict) and per.get(a):
                out[a] = {k: ({**st, "run": {**(st.get("run") or {}), "host": per[a][k]}}
                              if isinstance(st, dict) and k in per[a] else st)
                          for k, st in args[a].items()}
        return out

    @staticmethod
    def host_conflict(wants: dict) -> str | None:
        """None when the studies' run.host values (study -> name or [names in order of preference]) share a
        machine; else what to tell: which studies want which machines, and to split the request."""
        lists = {s: ([w] if isinstance(w, str) else list(w or [])) for s, w in wants.items()}
        first = next(iter(lists.values()), [])
        if [m for m in first if all(m in v for v in lists.values())]:
            return None
        groups: dict = {}
        for s, v in lists.items():
            groups.setdefault(" or ".join(v) or "(empty)", []).append(s)
        return ("the studies' run.host name different machines, and one request runs on one machine: " +
                "; ".join(f"{', '.join(ss)} -> {h}" for h, ss in groups.items()) +
                ". Split it into one request per machine (one run_studies call each), or give them the same run.host. "
                "Nothing was placed or copied.")
