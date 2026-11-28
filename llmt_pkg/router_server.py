"""llmt_pkg.router_server — Router class, MCP stdio server loop, and CLI entry point for llmt_router."""
from __future__ import annotations

import copy
import datetime as _dt
import json
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import io_util as _io
from .router_client import Child, F, fmt_mb, iso_in, on_node, parse_json_out, root_expr, vkey
from .router_placement import PlacementMixin
from .router_staging import StagingMixin


class Router(PlacementMixin, StagingMixin):
    def __init__(self, key: str):
        L = F.L
        if key not in L.REGISTRY:
            raise SystemExit(f"llmt-router: unknown translator '{key}'")
        self.key = key
        self.t = L.REGISTRY[key]
        cfg = (L.load_setup().get("router") or {})
        self.router_cfg = cfg                  # setup.json's router block (inspect.roots)
        self.hosts = [h for h in cfg.get("hosts", []) if h.get("name") and h.get("root")]
        self.prefer = list(cfg.get("prefer", []))
        self.exclude = set(cfg.get("exclude", []))
        self.speed = dict(cfg.get("speed", {}))
        self.small = float(cfg.get("small_minutes", 5))
        self.children: dict = {}
        self.child_lock = threading.Lock()
        self.status_cache: dict = {}
        self.refreshing: set = set()
        self.ref_lock = threading.Lock()
        self.host_locks: dict = {}
        self.wait_defaults: dict = {}
        self.start_cache: dict = {}
        self.init_params: dict = {}
        self.instructions = ""
        self.tools: list = []
        self.tools_version: str | None = None    # the translator version the tool definitions come from
        self.tools_refreshing = False
        self.tools_lock = threading.Lock()
        self.notify = None                        # set by serve(): tells the client the tool list changed
        self.ready = False                        # initialize() has answered
        self.paths = self._load_paths()
        self.paths_lock = threading.Lock()
        self.uploads: dict = {}          # (machine, remote path) -> Upload
        self.up_lock = threading.Lock()
        self.hash_cache: dict = {}       # (path, size, mtime) -> sha256
        self.unstaged: dict = {}         # a staged file's path on a machine -> the local file it came from
        self.transfers: dict = {}        # (M, N, request folder on N, studies) -> Transfer (init_from)
        self.init_checks: dict = {}      # (N, study folder, fields) -> (time, init-check answer)

    # ---- machines
    def host(self, name: str) -> dict | None:
        return next((h for h in self.hosts if h["name"] == name), None)

    def ordered(self) -> list:
        pref = [self.host(n) for n in self.prefer if self.host(n)]
        return [h for h in pref + [h for h in self.hosts if h not in pref] if h["name"] not in self.exclude]

    def child(self, name: str, timeout: float = 120.0) -> Child:
        """A connection to the machine's server that is not stuck. A server busy with a long request (e.g. a
        compile inside a call) answers nothing else meanwhile, so the router opens another connection (up to
        POOL per machine) instead of queueing behind it. Runs are found from any server process (files, queue)."""
        with self.child_lock:
            lock = self.host_locks.setdefault(name, threading.Lock())
        if not lock.acquire(timeout=max(1.0, timeout)):
            raise F.ChildError(f"{name}: still connecting (no answer to the connection within {timeout:.0f} s)")
        try:
            pool = [c for c in self.children.get(name, []) if c.alive()]
            for c in [c for c in pool if c.retire and not c.inflight]:
                F.log(f"{name}: closing a server that runs {self.key} {c.serving} (installed: "
                      f"{(self.status_cache.get(name, (0, {}))[1] or {}).get('version')}); the next one runs the installed release")
                pool.remove(c)
                c.close()
            live = [c for c in pool if not c.retire]
            for c in live:
                if c.stuck_for() < F.STUCK_AFTER:
                    self.children[name] = pool
                    return c
            if len(live) < F.POOL:
                if live:
                    F.log(f"{name}: its server has been busy for {live[0].stuck_for():.0f} s: opening another connection")
                c = F.Child(self.host(name), self.key)
                try:
                    c.start(self.init_params, timeout=max(3.0, timeout))
                except F.ChildError:
                    c.close()
                    raise
                pool.append(c)
                self.children[name] = pool
                threading.Thread(target=self.probe_serving, args=(name, c), daemon=True).start()
                return c
            self.children[name] = pool
            return min(live or pool, key=lambda c: c.stuck_for())
        finally:
            lock.release()

    def warm(self, name: str) -> None:
        """Connects to a machine in the background, so its first call does not pay for ssh and the server start."""
        def run():
            try:
                self.child(name)
            except F.ChildError as exc:
                F.log(f"{name}: {exc}")
        threading.Thread(target=run, daemon=True).start()

    def status(self, name: str, fresh: bool = False) -> dict:
        """What the machine says about itself (llmt status --json KEY, load). A cached answer is used while it is
        younger than STATUS_MAX_AGE; past STATUS_TTL a background refresh starts (a translator's status can take
        seconds: OpenModelica loads its library, OpenFOAM sources its environment)."""
        hit = self.status_cache.get(name)
        if hit and not fresh:
            age = time.time() - hit[0]
            if age > F.STATUS_TTL:
                self.refresh(name)
            if age < F.STATUS_MAX_AGE:
                return hit[1]
        return self.fetch_status(name)

    def refresh(self, name: str) -> None:
        with self.ref_lock:
            if name in self.refreshing:
                return
            self.refreshing.add(name)

        def run():
            try:
                self.fetch_status(name)
            finally:
                self.refreshing.discard(name)
        threading.Thread(target=run, daemon=True).start()

    def fetch_status(self, name: str) -> dict:
        h = self.host(name)
        var = f"{self.key.upper()}_OUT"
        dflt = self.default_out() or f"{self.key}_runs"
        script = (f"r={root_expr(h['root'])}; python3 \"$r/llmt\" status --json {self.key} 2>/dev/null; echo; echo @@LOAD; "
                  f"cat /proc/loadavg 2>/dev/null || sysctl -n vm.loadavg 2>/dev/null; "
                  f"nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null; "
                  f"( _llmt_root=\"$r\"; [ -r \"$r/bin/llmt-env.sh\" ] && . \"$r/bin/llmt-env.sh\" >/dev/null 2>&1; "
                  f"echo \"@@OUT ${{{var}:-$HOME/{dflt}}}\" )")
        out = {"name": name, "reachable": False, "_asked": time.time()}
        try:
            r = F.remote_cmd(h, script, timeout=120)
            text, _, load = r.stdout.partition("@@LOAD")
            load, _, outdir = load.partition("@@OUT")
            if outdir.strip().startswith("/"):
                out["out_dir"] = outdir.strip().splitlines()[0].rstrip("/")
            data = json.loads(text.strip()) if text.strip() else None
            if data is None:
                out["error"] = (r.stderr or "no answer").strip()[-300:]
            else:
                d = data.get("translators", {}).get(self.key, {})
                st = d.get("status") if isinstance(d.get("status"), dict) else {}
                miss = [n for n, v in (d.get("backends") or {}).items() if not v.get("found")]
                ex = (st or {}).get("executor") or {}
                sl = data.get("slurm") or {}
                jobs = [j for j in sl.get("jobs", []) if j.get("key") == self.key]
                rel = data.get("release") or {}
                out.update(llmt_commit=data.get("commit") or (rel.get("umbrella") or "")[:7] or None,
                           translator_commit=((rel.get("commits") or {}).get(self.t["repo"]) or "")[:7] or None,
                           # llmt-runtime: the version the translator reports, and the release's commit of it
                           runtime=(((d.get("status") or {}).get("executor") or {}).get("runtime")
                                    if isinstance(d.get("status"), dict) else None),
                           runtime_commit=((rel.get("runtime") or {}).get("commit") or "")[:7] or None)
                if d.get("reinstall"):         # the install there lacks dependencies of its code (llmt status says)
                    out["needs_reinstall"] = f"{d.get('problem')}: run {d.get('fix')} there"
                out.update(reachable=True, mode=data.get("mode"), release=rel.get("release"),
                           version=d.get("version"), backends_missing=miss, executor=ex,
                           slurm={k: sl.get(k) for k in ("cpus", "cpus_allocated", "time_limit", "state", "nodes_usable",
                                                         "node", "cluster_nodes", "nodes", "shared_home",
                                                         "cluster_cpus", "cluster_cpus_allocated", "PriorityType",
                                                         "PriorityFlags", "PriorityWeightAge", "SchedulerType",
                                                         "chain_together", "chain_together_why")}
                           if sl else None,
                           queue=self.count_jobs(jobs) if sl else None)
                # a node of a cluster of several (the sparks): its own jobs; the whole cluster's apart
                node = self.nodelist({"executor": ex, "slurm": sl}) if sl else None
                if node and (sl.get("cluster_nodes") or 1) > 1:
                    nodes = {x for x in node.split(",") if x}
                    out["queue"] = self.count_jobs([j for j in jobs if on_node(j, nodes)])
                    out["cluster_queue"] = self.count_jobs(jobs)
                    out["pending_for_node"] = out["queue"]["waiting"]
                # multi-job runs whose next job already waits for the running one (cfdt's chain 'together'), of every
                # translator, on this machine's node: one block for other studies' start estimates
                alljobs = sl.get("jobs") or [] if sl else []
                on_me = (lambda j: on_node(j, {x for x in node.split(",") if x})) if node and \
                    (sl.get("cluster_nodes") or 1) > 1 else (lambda j: True)
                chains = [dict(j["chain"], job=j.get("id"), key=j.get("key"), study=f"{j.get('request')}/{j.get('study')}")
                          for j in alljobs if isinstance(j.get("chain"), dict) and on_me(j)]
                if chains:
                    out["chains"] = chains
            nums = [x for x in re.split(r"[\s{}]+", load) if x]
            try:
                out["load"] = float(nums[0])
                out["cores"] = int(nums[-1])
            except (ValueError, IndexError):
                pass
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            out["error"] = str(exc)[:300]
        self.status_cache[name] = (time.time(), out)
        for c in list(self.children.get(name, [])):
            self.check_serving(name, c)
        if out.get("version"):
            self.maybe_refresh_tools(name, out["version"])
        return out

    @staticmethod
    def count_jobs(jobs: list) -> dict:
        return {"running": sum(1 for j in jobs if j.get("state") == "RUNNING"),
                "waiting": sum(1 for j in jobs if j.get("state") != "RUNNING")}

    # ---- the tool definitions follow the newest version (a deploy adds arguments; clients drop unknown ones)
    def set_tools(self, tools: list) -> None:
        self.tools = tools
        self.wait_defaults = {}
        for t in tools:
            props = ((t.get("inputSchema") or {}).get("properties") or {})
            if "wait_s" in props:
                self.wait_defaults[t["name"]] = props["wait_s"].get("default", 45)

    def maybe_refresh_tools(self, name: str, version: str | None) -> None:
        """A machine runs a newer version than the one the tool definitions come from: read them again there, in
        the background."""
        if not self.ready or not version or \
                (self.tools and self.tools_version and vkey(version) <= vkey(self.tools_version)):
            return
        with self.tools_lock:
            if self.tools_refreshing:
                return
            self.tools_refreshing = True
        threading.Thread(target=self.refresh_tools, args=(name, version), daemon=True).start()

    def refresh_tools(self, name: str, version: str) -> bool:
        """tools/list from a new server process on the machine (it runs the installed release, not an older one
        kept by a connection); when the definitions change, the client is told (notifications/tools/list_changed).
        -> whether they changed."""
        changed = False
        c = F.Child(self.host(name), self.key)
        try:
            c.start(self.init_params, timeout=90.0)
            tools = c.request("tools/list", {}, timeout=60.0).get("tools", [])
            if tools:
                changed = tools != self.tools
                if changed:
                    self.set_tools(tools)
                self.tools_version = version
                self.save_tools_cache((c.init_result or {}).get("protocolVersion"))
                F.log(f"{name}: tool definitions of {self.key} {version}" +
                      (" (changed: the client is told)" if changed else ""))
        except F.ChildError as exc:
            F.log(f"{name}: could not read the tool definitions of {self.key} {version}: {exc}")
        finally:
            c.close()
            self.tools_refreshing = False
        if changed and self.notify:
            try:
                self.notify()
            except Exception as exc:  # noqa: BLE001
                F.log(f"tools/list_changed not sent: {exc}")
        return changed

    # ---- the version a server process runs (docs/ROUTER.md, "Servers that run an old release")
    def probe_serving(self, name: str, c: Child, timeout: float = 20.0) -> str | None:
        """Asks this server process which translator version it runs: "translator" in its jobs() answer (or its
        study_format status). Then compares it with the installed version."""
        if c.serving is None:
            tools = {t.get("name") for t in self.tools}
            for tool, args in (("jobs", {"limit": 1}), ("study_format", {}), ("goal_format", {})):
                if tools and tool not in tools:
                    continue
                try:
                    r = c.request("tools/call", {"name": tool, "arguments": args}, timeout=timeout)
                except F.ChildError:
                    continue
                self.note_serving(c, self.parse(r))
                if c.serving:
                    break
        self.check_serving(name, c)
        self.maybe_refresh_tools(name, c.serving)
        return c.serving

    @staticmethod
    def note_serving(c: Child, data) -> None:
        if isinstance(data, dict):
            v = data.get("translator")
            if not isinstance(v, str):
                v = (data.get("status") or {}).get("translator") if isinstance(data.get("status"), dict) else None
            if isinstance(v, str) and v:
                c.serving = v

    def check_serving(self, name: str, c: Child) -> None:
        """A server process that runs another version than the one installed (it started before a deploy, and
        is older than the stale-server rule, so it does not exit by itself) is retired: closed now if idle, else
        as soon as its calls finish; the next call starts a server on the installed release. The installed
        version must come from a status asked after this server started, else the status is asked again first."""
        hit = self.status_cache.get(name)
        if not c.serving or not hit or not hit[1].get("version"):
            return
        st = hit[1]
        if c.serving == st["version"]:
            c.retire = False
            return
        if st.get("_asked", 0) < c.started:
            self.refresh(name)
            return
        if not c.retire:
            F.log(f"{name}: the server in use runs {self.key} {c.serving}, the installed one is {st['version']} "
                  f"(release {st.get('release') or '-'}): replacing it " + ("now" if not c.inflight else "once idle"))
        c.retire = True
        with self.child_lock:
            pool = self.children.get(name, [])
            if c in pool and c.inflight:
                return                                # closed by its last call (Child.request)
        if not c.inflight:
            with self.child_lock:
                pool = self.children.get(name, [])
                if c in pool:
                    pool.remove(c)
            c.close()

    def forget(self, name: str) -> None:
        """After sending a machine work: its queue estimate is asked again at the next placement, and its status
        is refreshed in the background."""
        hit = self.status_cache.get(name)
        if hit:
            self.status_cache[name] = (0.0, hit[1])
        for k in [k for k in self.start_cache if k[0] == name]:
            self.start_cache.pop(k, None)
        self.refresh(name)

    def statuses(self, names: list, fresh: bool = False, wait: float | None = None) -> dict:
        """Each machine's status, waiting at most `wait` seconds: a machine without an answer by then is reported
        as still being checked (its earlier answer is used if there is one)."""
        if wait is None:
            wait = F.STATUS_WAIT
        res: dict = {}
        ths = {n: threading.Thread(target=lambda n=n: res.__setitem__(n, self.status(n, fresh)), daemon=True)
               for n in names}
        for t in ths.values():
            t.start()
        end = time.time() + max(wait, 0.5)
        for t in ths.values():
            t.join(max(0.0, end - time.time()))
        for n in names:
            if n not in res:
                hit = self.status_cache.get(n)
                res[n] = hit[1] if hit else {"name": n, "reachable": False,
                                             "error": f"no answer within {wait:.0f} s (still being checked)"}
        return res

    # ---- the request-folder map
    def _load_paths(self) -> dict:
        data = _io.read_json(F.PATHS_FILE, {})
        return data if isinstance(data, dict) else {}

    def remember(self, path: str, name: str) -> None:
        if not isinstance(path, str) or not path.startswith("/"):
            return
        with self.paths_lock:
            if self.paths.get(path) == name:
                return
            self.paths[path] = name
            if len(self.paths) > 3000:
                for k in list(self.paths)[:-2000]:
                    self.paths.pop(k, None)
            try:
                _io.write_json(F.PATHS_FILE, self.paths)
            except OSError:
                pass

    def learn(self, obj, name: str) -> None:
        """Records the request folders an answer mentions (request, bench, folder fields), recursively."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("request", "bench", "folder", "study_folder") and isinstance(v, str):
                    self.remember(v.rstrip("/"), name)
                else:
                    self.learn(v, name)
        elif isinstance(obj, list):
            for v in obj:
                self.learn(v, name)

    def owner(self, path: str) -> str | None:
        best, who = "", None
        for p, n in self.paths.items():
            if (path == p or path.startswith(p + "/")) and len(p) > len(best):
                best, who = p, n
        return who

    def affinity(self, obj) -> str | None:
        """A machine that holds a request folder mentioned anywhere in the studies."""
        if isinstance(obj, str) and obj.startswith("/"):
            return self.owner(obj)
        if isinstance(obj, dict):
            obj = list(obj.values())
        if isinstance(obj, list):
            for v in obj:
                n = self.affinity(v)
                if n:
                    return n
        return None

    # ---- answers
    @staticmethod
    def parse(result: dict):
        for item in result.get("content") or []:
            if item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except (json.JSONDecodeError, TypeError):
                    return None
        return None

    @staticmethod
    def with_fields(result: dict, fields: dict) -> dict:
        """The result with fields added to its JSON text (and structuredContent)."""
        out = copy.deepcopy(result)
        for item in out.get("content") or []:
            if item.get("type") == "text":
                try:
                    data = json.loads(item["text"])
                except (json.JSONDecodeError, TypeError):
                    break
                if isinstance(data, dict):
                    item["text"] = json.dumps({**fields, **{k: v for k, v in data.items() if k not in fields}},
                                              indent=1)
                break
        sc = out.get("structuredContent")
        if isinstance(sc, dict):
            out["structuredContent"] = {**fields, **sc}
        return out

    @staticmethod
    def text_result(data, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": json.dumps(data, indent=1, default=str)}], "isError": error}

    # ---- calls
    def call(self, name: str, tool: str, args: dict, deadline: float | None = None) -> dict:
        """Calls the tool on a machine, after copying the local files the arguments name there ('staged' in the
        answer). A copy that does not finish in time goes on in the background, and the answer says to repeat the
        call (status 'uploading'): nothing ran yet, and files already there are not sent again."""
        args, staged, uploading = self.stage(name, tool, args, deadline,
                                             margin=12.0 if tool in self.wait_defaults else 6.0)
        if uploading:
            eta = max([u.get("eta_s") or 30 for u in uploading.values()])
            return self.text_result({
                "status": "uploading", "machine": name, "uploading": uploading, "staged": staged,
                "next": f"the input files are being copied to {name}; nothing ran yet. Call {tool} again with the same "
                        f"arguments in about {eta} s: the copy goes on meanwhile, and files already there are not sent "
                        f"again."})
        r = self._call(name, tool, args, deadline)
        return self.with_fields(r, {"staged": staged}) if staged else r

    def _call(self, name: str, tool: str, args: dict, deadline: float | None = None) -> dict:
        """Calls the tool on a machine. With a deadline, the tool's own wait (wait_s) is shortened to fit, and the
        call gives up at the deadline (it may still finish there: the answer says how to check)."""
        timeout = F.CALL_TIMEOUT
        if deadline is not None:
            rem = deadline - time.time()
            if tool in self.wait_defaults:
                want = args.get("wait_s", self.wait_defaults[tool])
                try:
                    want = float(want)
                except (TypeError, ValueError):
                    want = 0.0
                if tool in ("study_status", "bench_status") and any(c.inflight for c in self.children.get(name, [])):
                    want = min(want, F.BUSY_STATUS_WAIT)  # a busy machine answers slowly: end well inside the minute
                args = dict(args, wait_s=max(0.0, min(want, rem - 8.0)))
            timeout = max(3.0, rem)
        try:
            for attempt in (0, 1):
                c = self.child(name, timeout=timeout)
                try:
                    r = c.request("tools/call", {"name": tool, "arguments": args}, timeout=timeout)
                except F.ChildError as exc:
                    if attempt or not self.stale_child(c, str(exc)):
                        raise
                    continue
                if attempt or not (r.get("isError") and self.stale_child(c, json.dumps(r.get("content", "")))):
                    if not r.get("isError"):
                        self.note_serving(c, self.parse(r))
                        self.check_serving(name, c)
                    return r
            return r
        except F.ChildError as exc:
            if "no answer" in str(exc):
                raise F.ChildError(f"{name} did not answer {tool} in time (an MCP call must end within a minute). It may "
                                   f"still be working there: look with jobs() or study_status before running it again")
            raise

    def stale_child(self, c: Child, text: str) -> bool:
        """True when the server refused the call (or ended) because a newer release is installed there (it says
        STALE_SERVER and exits while idle, so nothing of the call ran): the child is dropped and the call can be
        repeated on a new server, which runs the installed release."""
        if "server ended" in text or "connection is closed" in text:
            time.sleep(0.3)                             # its last stderr line may still be on the way
            text += c.tail()
        if F.STALE_MARK not in text:
            return False
        F.log(f"{c.host['name']}: its server runs an old release; starting a new one")
        with self.child_lock:
            pool = self.children.get(c.host["name"], [])
            if c in pool:
                pool.remove(c)
        c.close()
        return True

    def call_all(self, names: list, tool: str, args: dict, deadline: float | None = None) -> dict:
        res: dict = {}

        def one(n):
            try:
                r = self.call(n, tool, args, deadline)
                data = self.parse(r)
                self.learn(data, n)
                res[n] = data if data is not None else r
            except F.ChildError as exc:
                res[n] = {"unreachable": str(exc)}
            except ValueError as exc:
                res[n] = {"error": str(exc)}
        ths = {n: threading.Thread(target=one, args=(n,), daemon=True) for n in names}
        for t in ths.values():
            t.start()
        for t in ths.values():
            t.join(None if deadline is None else max(0.0, deadline - time.time() + 1.0))
        for n in names:
            res.setdefault(n, {"unreachable": f"{n}: no answer in time"})
        return res

    def tool_args(self, tool: str) -> dict:
        """The arguments a tool declares (its input schema's properties), from the current definitions."""
        t = next((t for t in self.tools if t.get("name") == tool), None)
        return ((t or {}).get("inputSchema") or {}).get("properties") or {}

    def stop_after_job(self, args: dict) -> dict:
        """cancel(request, names, at='job_end') for a translator whose cancel lacks 'at': on the request's machine,
        `python -m llmt_runtime.jobs stop-after-job <request> [names]` (the current jobs finish; no next job is chained;
        a next job already waiting is cancelled)."""
        try:
            name, send = self.route_path({"request": args.get("request")})
            req = str(send.get("request") or "").rstrip("/")
            if not req:
                raise ValueError("give 'request'")
            if not name:
                where = self.locate(req)
                if len(where) != 1:
                    raise ValueError(f"no machine has {req}" if not where else
                                     f"{req} exists on {', '.join(where)}: say which, as machine:{req}")
                name = where[0]
                self.remember(req, name)
            names = args.get("names") or []
            names = [names] if isinstance(names, str) else [str(n) for n in names]
            h = self.host(name)
            r = F.remote_cmd(h, f"{root_expr(h['root'])}/bin/run python -m llmt_runtime.jobs stop-after-job "
                                f"{shlex.quote(req)} {' '.join(shlex.quote(n) for n in names)}", timeout=40)
            out = parse_json_out(r.stdout)
            if out is None:
                raise ValueError(f"{name}: no answer ({(r.stderr or r.stdout).strip()[-300:]}); its llmt-runtime may be "
                                 f"older than 2026.11.18.1")
            return self.text_result({**out, "machine": name, "via": "llm-translators router (llmt-runtime)"},
                                    bool(out.get("error")))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            return self.text_result({"error": str(exc), "router": "cancel at='job_end'"}, True)

    def route_path(self, args: dict) -> tuple:
        """-> (machine or None, args) for a call about an existing request or file."""
        for a in F.PATH_ARGS:
            v = args.get(a)
            if isinstance(v, str):
                m = re.match(r"^([A-Za-z0-9_.-]+):(/.*)$", v)
                if m and self.host(m.group(1)):
                    return m.group(1), dict(args, **{a: m.group(2)})
                return self.owner(v.rstrip("/")), args
        return None, args

    def locate(self, path: str) -> list:
        """The machines (in preference order) where path exists."""
        hits: dict = {}

        def one(h):
            try:
                r = F.remote_cmd(h, f"test -e {shlex.quote(path)} && echo yes", timeout=15)
                hits[h["name"]] = "yes" in r.stdout
            except (OSError, subprocess.TimeoutExpired):
                hits[h["name"]] = False
        ths = [threading.Thread(target=one, args=(h,)) for h in self.ordered()]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        return [h["name"] for h in self.ordered() if hits.get(h["name"])]

    def default_machine(self) -> str:
        sts = self.statuses([h["name"] for h in self.ordered()])
        c = self.candidates(sts) or [n for n, s in sts.items() if s.get("reachable")]
        if not c:
            raise ValueError("no machine answers: " + "; ".join(f"{n}: {s.get('error')}" for n, s in sts.items()))
        return c[0]

    def tool_call(self, tool: str, args: dict) -> dict:
        deadline = time.time() + F.BUDGET
        if tool == "inspect":                 # read-only, under the configured folders; any machine, excluded ones too
            try:
                h = self.host(str(args.get("machine") or ""))
                if not h:
                    raise ValueError(f"machine must be one of {', '.join(x['name'] for x in self.hosts)}")
                return self.text_result(F.INSPECT.run(F.remote_cmd, h, self.router_cfg, args))
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                return self.text_result({"error": str(exc), "router": "inspect (read-only)"}, True)
        if tool == "cancel" and args.get("at") is not None and "at" not in self.tool_args("cancel"):
            # a translator whose cancel has no 'at' yet: the router does it with llmt-runtime (2026.11.18.1)
            at = args.get("at")
            if at == "now":
                args = {k: v for k, v in args.items() if k != "at"}
            elif at == "job_end":
                return self.stop_after_job(args)
            else:
                return self.text_result({"error": f"at: 'now' (default) or 'job_end', not {at!r}"}, True)
        if tool == "machines":
            return self.text_result(self.machines())
        try:
            if tool in F.ALL_TOOLS or tool in F.BROADCAST_TOOLS:
                sts = self.statuses([h["name"] for h in self.ordered()])
                names = [n for n in self.candidates(sts)] or [n for n, s in sts.items() if s.get("reachable")]
                return self.text_result({"machines": self.call_all(names, tool, args, deadline)})
            pinned, args, per_host = self.take_host(args)
            for a in F.PLACE_ARGS:                                       # validation too: one machine for all
                conflict = self.host_conflict(per_host.get(a) or {}) if per_host.get(a) else None
                if conflict:
                    raise ValueError(conflict)
            if pinned and not (tool == "run_benchmarks" or (not tool.startswith(("validate_", "get_")) and
                                                           any(isinstance(args.get(a), dict) for a in F.PLACE_ARGS))):
                sts = self.statuses([h["name"] for h in self.ordered()])
                n = next((m for m in pinned if sts.get(m, {}).get("reachable")), None)
                if n is None:
                    raise ValueError(f"run.host: {', '.join(pinned)} does not answer now")
                r = self.post_validate(n, tool, args, self.call(n, tool, args, deadline))
                return self.with_fields(r, {"machine": n})
            if pinned:                                                   # placement reads it back from the studies
                args = self.put_host(args, per_host)
            starts_work = tool == "run_benchmarks" or (not tool.startswith(("validate_", "get_")) and
                                                        any(isinstance(args.get(a), dict) for a in F.PLACE_ARGS))
            if starts_work:
                # a request name chosen here: if the machine does not answer in time, the call may still have
                # submitted, and the answer can say where to look (repeating the name never submits twice)
                rname = args.get("request_name")
                if rname is None and "request_name" in self.tool_args(tool):
                    rname = f"run_{_dt.datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(3)}"
                    args = dict(args, request_name=rname)
                name, send, info = self.place(tool, args, deadline)
                refs = info.pop("_init_refs", [])
                staged_init = {}
                if refs:                                   # init_from runs of another machine: copied here first
                    arg = next(a for a in F.PLACE_ARGS if isinstance(send.get(a), dict))
                    new, staged_init, pend = self.stage_inits(name, send[arg], refs, deadline)
                    if pend:
                        eta = max([p.get("eta_s") or 60 for p in pend.values()])
                        return self.text_result({
                            "status": "uploading", "machine": name, "router": info, "uploading": {"init_from": pend},
                            "next": f"the runs to start from are being copied to {name}; nothing was submitted yet. "
                                    f"Call {tool} again with the same arguments in about {eta} s: the copy goes on "
                                    f"meanwhile, and the next call uses it."})
                    send = dict(send, **{arg: new})
                req = None
                if isinstance(rname, str):
                    out = (self.status_cache.get(name, (0, {}))[1] or {}).get("out_dir") or \
                        f"~/{self.default_out() or self.key + '_runs'}"
                    req = f"{out}/{rname}"
                    self.remember(req, name)
                try:
                    r = self.call(name, tool, send, deadline)
                except F.ChildError as exc:
                    if not req or "in time" not in str(exc):
                        raise
                    return self.text_result({
                        "status": "submitted_unconfirmed", "machine": name, "request": req, "request_name": rname,
                        "router": info,
                        "next": f"{name} did not answer within the call's time; the studies may have been submitted. "
                                f"Call study_status(request='{req}') in a minute; do not submit again (repeating "
                                f"run_studies with request_name='{rname}' is safe: it returns the status)."})
                self.forget(name)                     # it has new work: the next placement asks it again
                self.learn(self.parse(r), name)
                extra = {"machine": name, "router": info}
                if staged_init:
                    prev = (self.parse(r) or {}).get("staged") if isinstance(self.parse(r), dict) else None
                    extra["staged"] = {**(prev if isinstance(prev, dict) else {}), "init_from": staged_init}
                return self.with_fields(r, extra)
            name, send = self.route_path(args)
            if name:
                r = self.call(name, tool, send, deadline)
                self.learn(self.parse(r), name)
                return self.with_fields(r, {"machine": name})
            if any(isinstance(args.get(a), str) for a in F.PATH_ARGS):   # a path the router has not seen: find it
                path = next(send[a] for a in F.PATH_ARGS if isinstance(send.get(a), str)).rstrip("/")
                where = self.locate(path)
                if not where:
                    return self.text_result({"error": f"no machine has {path}",
                                             "router": "machines() lists them; machine:/path chooses one"}, True)
                if len(where) > 1 and tool not in F.READ_ONLY:
                    return self.text_result({"error": f"{path} exists on {', '.join(where)} (a shared filesystem?): "
                                                      f"say which machine ran it, as machine:{path}"}, True)
                n = where[0]
                self.remember(path, n)
                r = self.call(n, tool, send, deadline)
                self.learn(self.parse(r), n)
                return self.with_fields(r, {"machine": n})
            name = self.default_machine()
            r = self.post_validate(name, tool, args, self.call(name, tool, args, deadline))
            self.learn(self.parse(r), name)
            return self.with_fields(r, {"machine": name})
        except (ValueError, F.ChildError) as exc:
            return self.text_result({"error": str(exc), "router": "llmt-router (machines() shows the machines)"}, True)

    def machines(self) -> dict:
        sts = self.statuses([h["name"] for h in self.hosts], fresh=True, wait=30.0)
        # which version each machine's server process runs (connecting if needed), in parallel
        ths = []
        for h in self.hosts:
            if sts.get(h["name"], {}).get("version"):
                def one(n=h["name"]):
                    try:
                        c = self.child(n, timeout=15.0)
                        self.probe_serving(n, c, timeout=12.0)
                    except F.ChildError:
                        pass
                t = threading.Thread(target=one, daemon=True)
                t.start()
                ths.append(t)
        end = time.time() + 15.0
        for t in ths:
            t.join(max(0.0, end - time.time()))
        out = []
        for h in self.hosts:
            st = sts.get(h["name"], {})
            row = {"machine": h["name"], "ssh": h.get("ssh") or "(this machine)", "root": h["root"],
                   "preferred": h["name"] in self.prefer, "excluded": h["name"] in self.exclude,
                   "speed": self.speed.get(h["name"], 1.0)}
            row.update({k: v for k, v in st.items() if k not in ("name", "executor", "_asked", "release")})
            # the shared install's bundle (docs/SHARED.md), not the translator's version: named so it can't be mistaken
            row["llmt_release"] = st.get("release")
            # the release's name counts deploys on that machine; the commit says what it contains (same everywhere)
            ex = st.get("executor") or {}
            if ex:
                row["executor"] = {k: ex.get(k) for k in ("kind", "procs", "time_limit_min", "caps", "runtime") if k in ex}
                cap = self.mem_cap_mb(st)
                if cap:                       # the most one job can get: a larger run.mem is placed elsewhere
                    row["max_job_mem"] = fmt_mb(cap)
            if st.get("reachable") and st.get("version"):
                serv = sorted({c.serving or "?" for c in self.children.get(h["name"], []) if c.alive()})
                row["serving"] = (serv[0] if len(serv) == 1 else serv) if serv else None
                stale = [v for v in serv if v not in ("?", st.get("version"))]
                if stale:
                    row["server_stale"] = True
                    row["note"] = (f"the server the router uses here runs {self.key} {', '.join(stale)}, but "
                                   f"{st.get('version')} is installed (llm-translators release {st.get('release') or '-'}): it is "
                                   f"replaced once idle, and jobs it submitted run the old code")
                ex = st.get("executor") or {}
                start, why = self.expected_start(h["name"], st, int(ex.get("procs") or 1), 10, None)
                row["typical_job_start_min"] = None if start is None else round(start, 1)
                if start is not None:          # with this computer's UTC offset (the servers' clocks run on UTC)
                    row["typical_job_expected_start"] = iso_in(start)
                row["typical_job"] = f"{int(ex.get('procs') or 1)} procs, 10 min: {why}"
            out.append(row)
        return {"translator": self.key, "machines": out,
                "placement": "lowest expected start + estimated minutes x speed (small jobs: start only); "
                             "run.host in a study chooses; preferred machines win ties (docs/ROUTER.md)"}

    # ---- the MCP server side
    # ---- the last tool list, kept so that initialize answers at once (clients with a short startup limit)
    def tools_cache_file(self) -> Path | None:
        return Path(F.TOOLS_CACHE_DIR) / f"router_tools_{self.key}.json" if F.TOOLS_CACHE_DIR else None

    def load_tools_cache(self) -> dict | None:
        p = self.tools_cache_file()
        if p is None:
            return None
        d = _io.read_json(p, None)
        return d if isinstance(d, dict) and isinstance(d.get("tools"), list) and d["tools"] else None

    def save_tools_cache(self, proto: str | None = None) -> None:
        p = self.tools_cache_file()
        if p is None or not self.tools:
            return
        data = {"key": self.key, "version": self.tools_version, "router": F.__version__,
                "saved": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "protocolVersion": proto, "instructions": self.instructions, "tools": self.tools}
        try:
            _io.write_json(p, data, indent=1)
        except OSError as exc:
            F.log(f"tool list not saved ({p}): {exc}")

    def discover_tools(self, params: dict, background: bool) -> str | None:
        """Reads the tool definitions from a machine with the newest version installed (a new server there runs
        it): a client drops arguments its definitions lack, so an older machine's list would hide new ones.
        In the background (initialize answered from the saved list), a changed list is announced to the client
        (notifications/tools/list_changed). -> the protocol version the machine's server answered, if one did."""
        errors = []
        t_end = time.time() + 40.0
        order = self.ordered() or self.hosts
        sts = self.statuses([h["name"] for h in order], wait=15.0)
        order = sorted(order, reverse=True,                  # stable: preference order among equal versions
                       key=lambda h: vkey((sts.get(h["name"]) or {}).get("version"))
                       if (sts.get(h["name"]) or {}).get("reachable") else ())
        for h in order:
            try:
                c = self.child(h["name"], timeout=max(3.0, min(30.0, t_end - time.time())))
                instructions = (c.init_result or {}).get("instructions") or ""
                tools = c.request("tools/list", {}).get("tools", [])
                version = (sts.get(h["name"]) or {}).get("version")
                proto = (c.init_result or {}).get("protocolVersion") or params.get("protocolVersion")
                break
            except F.ChildError as exc:
                errors.append(str(exc))
        else:
            if background:
                F.log(f"tool definitions not refreshed: no machine answered ({'; '.join(errors)}); the saved ones stay")
            else:
                self.instructions = (f"llm-translators router for {self.key}: no machine answered "
                                     f"({'; '.join(errors)}). Call machines() to see why.")
            return None
        changed = bool(tools) and tools != self.tools
        if tools:
            self.set_tools(tools)
        self.instructions = instructions      # in the background: for the next start (the client has its copy)
        self.tools_version = version
        self.save_tools_cache(proto)
        if background:
            F.log(f"{h['name']}: tool definitions of {self.key} {version}"
                  + (" (changed since the saved list: the client is told)" if changed else " (same as the saved list)"))
            if changed and self.notify:
                try:
                    self.notify()
                except Exception as exc:  # noqa: BLE001
                    F.log(f"tools/list_changed not sent: {exc}")
        return proto

    def warm_all(self) -> None:
        for h in self.ordered():           # warm the connections (and statuses not asked yet), so first calls don't wait
            if h["name"] not in self.status_cache:
                self.refresh(h["name"])
            self.warm(h["name"])

    def initialize(self, params: dict) -> dict:
        self.init_params = params = params or {}
        cached = self.load_tools_cache()
        if cached:
            # answer at once with the list saved last time; the machines are asked in the background, and a
            # changed list is announced (some clients, e.g. the Gemini app, give up on a slow startup)
            self.instructions = cached.get("instructions") or ""
            self.set_tools(cached["tools"])
            self.tools_version = cached.get("version")
            proto = params.get("protocolVersion") or cached.get("protocolVersion") or "2025-06-18"
            self.ready = True

            def background():
                try:
                    self.discover_tools(params, True)
                except Exception as exc:  # noqa: BLE001
                    F.log(f"tool definitions not refreshed: {type(exc).__name__}: {exc}")
                self.warm_all()
            threading.Thread(target=background, daemon=True).start()
        else:
            proto = self.discover_tools(params, False) or params.get("protocolVersion", "2025-06-18")
            self.ready = True
            self.warm_all()
        names = ", ".join(h["name"] for h in self.hosts)
        note = (f"\nMachines: this server runs {self.key} on several machines ({names}). Calls that start work are "
                f"placed on the machine where they should finish first; answers say which ('machine', 'router'). "
                f"Paths in answers work with every tool here. A study's \"run\": {{\"host\": name or [names]}} "
                f"chooses the machine; machines() shows each one's load, queue and version. Files on this computer "
                f"(e.g. a STEP file under the home folder) can be given by their local path: the router copies them "
                f"to the machine and lists them in 'staged'; if it answers status 'uploading', repeat the same call "
                f"when it says. inspect(machine, action) looks at work outside {self.key} on a machine, read-only: all "
                f"of the user's SLURM jobs there ('jobs'), and the files of hand-run cases under the allowed folders "
                f"('roots', 'list', 'read', 'tail', 'grep').")
        return {"protocolVersion": proto, "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": f"{self.key} (llmt-router)", "version": F.__version__},
                "instructions": self.instructions + note}

    def tools_list(self) -> dict:
        own = {"name": "machines",
               "description": "The machines this server can run on, as the router sees them: reachable, version "
                              "(this translator's version installed; llmt_release is the llm-translators bundle, not it, named per machine: "
                              "llmt_commit tells whether two bundles are the same), serving (what the server in use runs; server_stale when they differ), "
                              "backends, executor (local or SLURM), CPUs and their use, this translator's queued and "
                              "running jobs, load, the expected start of a typical job, speed, preferred or excluded.",
               "inputSchema": {"type": "object", "properties": {}}}
        tools = []
        for t in self.tools:
            if t.get("name") in ("machines", "inspect"):
                continue
            props = ((t.get("inputSchema") or {}).get("properties") or {})
            if t.get("name") == "cancel" and "at" not in props:      # the router adds it (llmt-runtime's stop_after_job)
                t = copy.deepcopy(t)
                t.setdefault("inputSchema", {"type": "object"}).setdefault("properties", {})["at"] = {
                    "type": "string", "enum": ["now", "job_end"],
                    "description": "'now' (default): stop at once. 'job_end': a multi-job run finishes its current SLURM "
                                   "job and chains no next one (a new request can continue it)"}
            tools.append(t)
        return {"tools": tools + [own, F.INSPECT.TOOL]}

    def close(self) -> None:
        for pool in self.children.values():
            for c in pool:
                c.close()


def serve(key: str) -> None:
    router = F.Router(key)
    out_lock = threading.Lock()

    def send(msg: dict) -> None:
        data = json.dumps(msg) + "\n"
        with out_lock:
            sys.stdout.write(data)
            sys.stdout.flush()

    def handle(msg: dict) -> None:
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        try:
            if method == "initialize":
                res = router.initialize(params)
            elif method == "tools/list":
                res = router.tools_list()
            elif method == "tools/call":
                tool = params.get("name", "")
                box: dict = {}
                t0 = time.time()

                def work():
                    try:
                        box["res"] = router.tool_call(tool, params.get("arguments") or {})
                    except Exception as exc:  # noqa: BLE001
                        box["exc"] = exc
                th = threading.Thread(target=work, daemon=True)
                th.start()
                budget = F.BUDGET
                th.join(budget + 5.0)     # never let the Claude app time out: it would close this server for every chat
                if th.is_alive():
                    F.log(f"{tool}: no answer within {budget + 5:.0f} s; answered with an error, the call goes on")
                    res = router.text_result({"error": f"{tool}: the machine did not answer within {budget + 5:.0f} s. "
                                                       f"It may still be working: look with jobs() or study_status "
                                                       f"before running it again"}, True)
                elif "exc" in box:
                    raise box["exc"]
                else:
                    res = box["res"]
                    data = F.Router.parse(res) if isinstance(res, dict) else None
                    F.log(f"{tool} -> {(data or {}).get('machine', '?') if isinstance(data, dict) else '?'} "
                          f"({time.time() - t0:.1f} s{', error' if res.get('isError') else ''})")
            elif method == "ping":
                res = {}
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"{method} not supported"}})
                return
            send({"jsonrpc": "2.0", "id": mid, "result": res})
        except Exception as exc:  # noqa: BLE001
            F.log(f"{method}: {type(exc).__name__}: {exc}")
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            F.log(f"not JSON: {raw[:120]}")
            continue
        if "method" not in msg or "id" not in msg:
            continue                                   # notifications (initialized, cancelled, ...)
        if msg["method"] == "initialize":
            handle(msg)                                # before anything else
            router.notify = lambda: send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        else:
            threading.Thread(target=handle, args=(msg,), daemon=True).start()
    router.close()


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] in ("-h", "--help"):
        print(F.__doc__, file=sys.stderr)
        sys.exit(2)
    F.serve(sys.argv[1])
