"""llmt_pkg.router_staging — local file uploads and cross-machine init_from transfers for llmt_router."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from .router_client import F, init_from_refs, parse_json_out, root_expr, set_in


class Upload:
    """One local file sent to one machine in the background. Resumable: it is appended to <dir>/.<name>.part from
    the size already there, checked with sha256 on the machine, and only then renamed to <dir>/<name>. Plain ssh
    (the shared ControlMaster connection), so neither rsync nor scp is needed at either end."""

    def __init__(self, host: dict, local: str, remote: str, size: int, sha: str):
        self.host, self.local, self.remote, self.size, self.sha = host, local, remote, size, sha
        self.sent = 0
        self.resumed_at = 0
        self.started = time.time()
        self.done = False
        self.error: str | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def progress(self) -> dict:
        rate = (self.sent - self.resumed_at) / max(0.5, time.time() - self.started)
        left = (self.size - self.sent) / rate if rate > 0 else None
        return {"to": self.remote, "mb": round(self.size / F.MB, 1),
                "sent_pct": int(100 * self.sent / max(1, self.size)),
                "eta_s": None if left is None else int(left) + 1}

    def _run(self) -> None:
        q = shlex.quote
        d, name = self.remote.rsplit("/", 1)
        part = f"{d}/.{name}.part"
        try:
            r = F.remote_cmd(self.host, f"mkdir -p {q(d)} || exit 1; if [ -f {q(part)} ]; then wc -c < {q(part)}; "
                                        f"else echo 0; fi", timeout=60)
            if r.returncode != 0:
                raise OSError(f"cannot create {d}: {(r.stderr or '').strip()[-200:]}")
            try:
                off = int(r.stdout.split()[-1])
            except (ValueError, IndexError):
                off = 0
            if off > self.size:
                off = 0
            self.sent = self.resumed_at = off
            cmd = F.ssh_base(self.host) + [f"cat {'>>' if off else '>'} {q(part)}"]
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                with open(self.local, "rb") as f:
                    f.seek(off)
                    for b in iter(lambda: f.read(F.CHUNK), b""):
                        p.stdin.write(b)
                        self.sent += len(b)
                p.stdin.close()
            except BrokenPipeError:
                pass
            err = p.stderr.read().decode(errors="replace")
            if p.wait() != 0:
                raise OSError(f"ssh ended with {p.returncode}: {err.strip()[-200:]}")
            r = F.remote_cmd(self.host, f"p={q(part)}; s=$( (sha256sum \"$p\" 2>/dev/null || shasum -a 256 \"$p\") "
                                        f"| cut -d' ' -f1); if [ \"$s\" = {self.sha} ]; then mv -f \"$p\" {q(self.remote)} "
                                        f"&& echo @@OK; else rm -f \"$p\"; echo \"@@BAD $s\"; fi", timeout=900)
            if "@@OK" not in r.stdout:
                raise OSError(f"the copy on the machine differs (sha256 {r.stdout.strip()[-70:] or r.stderr.strip()[-100:]}); "
                              f"it was removed: try again")
            self.done = True
            F.log(f"{self.host['name']}: copied {self.local} to {self.remote} ({self.size / F.MB:.1f} MB)")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            self.error = str(exc)[:300]
            F.log(f"{self.host['name']}: copying {self.local} failed: {self.error}")


class Transfer:
    """A finished run of machine N (init_from of a study placed on M), copied to M in the background: the
    translator packs it on N (`<cli> pack REQUEST --studies A,B --init --out ARCHIVE`), the archive goes N -> this
    computer -> M over the two ssh connections (resumable: appended to <archive>.part from the size already there,
    checked with sha256 against N's), then M imports it (`<cli> import ARCHIVE --name <request>@<N>`). Temporary
    archives are deleted on both machines once imported; after a failure they stay, so the next attempt resumes."""

    def __init__(self, cli: str, src: dict, dst: dict, folder: str, studies: list, out_src: str, out_dst: str,
                 hint_bytes: int | None, tag: str):
        self.cli, self.src, self.dst, self.folder, self.studies = cli, src, dst, folder, list(studies)
        self.req = folder.rstrip("/").rsplit("/", 1)[-1]
        self.name = f"{self.req}@{src['name']}"
        self.tag = tag
        self.tmp_src = f"{out_src}/.llmt-transfer/{self.req}.{tag}.tgz"
        self.tmp_dst = f"{out_dst}/.llmt-transfer/{self.req}.{tag}.tgz"
        self.total = hint_bytes or 0
        self.sent = self.resumed_at = 0
        self.stage = "packing"
        self.started = time.time()
        self.copy_started = None
        self.error: str | None = None
        self.result: dict | None = None        # source study -> its init_from ref on M
        self.request: str | None = None        # the imported request folder on M
        self.done = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def progress(self) -> dict:
        p = {"from": f"{self.src['name']}:{self.folder}", "to": self.dst["name"], "studies": self.studies,
             "stage": self.stage, "mb": round(self.total / F.MB, 1) if self.total else None}
        if self.stage == "copying" and self.total:
            rate = (self.sent - self.resumed_at) / max(0.5, time.time() - (self.copy_started or time.time()))
            p["sent_pct"] = int(100 * self.sent / self.total)
            p["eta_s"] = int((self.total - self.sent) / rate) + 1 if rate > 0 else None
        return p

    def _run(self) -> None:
        q = shlex.quote
        root_s, root_d = root_expr(self.src["root"]), root_expr(self.dst["root"])
        try:
            # 1. pack on N (once: an archive marked .ok from an earlier attempt is reused)
            r = F.remote_cmd(self.src, f"a={q(self.tmp_src)}; if [ -f \"$a.ok\" ]; then echo '{{\"bytes\": '$(wc -c < \"$a\")'}}'; "
                                       f"else mkdir -p \"$(dirname \"$a\")\" && {root_s}/bin/run {q(self.cli)} pack "
                                       f"{q(self.folder)} --studies {q(','.join(self.studies))} --init --out \"$a\" && "
                                       f"touch \"$a.ok\"; fi", timeout=6 * 3600)
            p = parse_json_out(r.stdout)
            if not p or p.get("error") or r.returncode != 0:
                raise OSError(f"pack on {self.src['name']}: {(p or {}).get('error') or (r.stderr or r.stdout).strip()[-300:]}")
            self.total = int(p.get("bytes") or 0)
            sha = F.remote_sha256(self.src, self.tmp_src)
            # 2. N -> here -> M, appended to <archive>.part from what M already has
            self.stage = "copying"
            part = self.tmp_dst + ".part"
            for attempt in range(3):
                r = F.remote_cmd(self.dst, f"mkdir -p \"$(dirname {q(part)})\" || exit 1; "
                                           f"if [ -f {q(part)} ]; then wc -c < {q(part)}; else echo 0; fi", timeout=60)
                off = int((r.stdout.split() or ["0"])[-1]) if r.returncode == 0 else 0
                if off > self.total:
                    off = 0
                self.sent = self.resumed_at = off
                self.copy_started = time.time()
                if off < self.total:
                    a = subprocess.Popen(F.popen_cmd(self.src, f"tail -c +{off + 1} {q(self.tmp_src)}"),
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    b = subprocess.Popen(F.popen_cmd(self.dst, f"cat {'>>' if off else '>'} {q(part)}"),
                                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    try:
                        for chunk in iter(lambda: a.stdout.read(F.CHUNK), b""):
                            b.stdin.write(chunk)
                            self.sent += len(chunk)
                        b.stdin.close()
                    except BrokenPipeError:
                        pass
                    a.wait()
                    b.wait()
                if self.sent >= self.total:
                    break
                F.log(f"copy of {self.name} to {self.dst['name']} stopped at {self.sent}/{self.total} bytes: resuming")
            self.stage = "checking"
            if F.remote_sha256(self.dst, part) != sha:
                F.remote_cmd(self.dst, f"rm -f {q(part)}", timeout=60)
                raise OSError(f"the copy on {self.dst['name']} differs from {self.src['name']}'s archive (sha256): "
                              f"removed; the next call copies it again")
            F.remote_cmd(self.dst, f"mv -f {q(part)} {q(self.tmp_dst)}", timeout=60)
            # 3. import on M
            self.stage = "importing"
            r = F.remote_cmd(self.dst, f"{root_d}/bin/run {q(self.cli)} import {q(self.tmp_dst)} --name {q(self.name)}",
                             timeout=3 * 3600)
            imp = parse_json_out(r.stdout)
            if not imp or imp.get("error") or not isinstance(imp.get("init_from"), dict):
                raise OSError(f"import on {self.dst['name']}: {(imp or {}).get('error') or (r.stderr or r.stdout).strip()[-300:]}")
            self.result = {s: imp["init_from"][s] for s in self.studies if s in imp["init_from"]}
            self.request = imp.get("request")
            for tmp, h in ((self.tmp_src, self.src), (self.tmp_dst, self.dst)):
                F.remote_cmd(h, f"rm -f {q(tmp)} {q(tmp + '.ok')} {q(tmp + '.part')}", timeout=60)
            self.stage = "done"
            self.done = True
            F.log(f"init_from: {self.src['name']}:{self.folder} ({', '.join(self.studies)}) is {self.request} on "
                  f"{self.dst['name']} ({self.total / F.MB:.0f} MB)")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            self.error = str(exc)[:400]
            F.log(f"init_from copy {self.name} -> {self.dst['name']} failed: {self.error}")


class StagingMixin:
    """Local input file staging and cross-machine init_from transfer methods mixed into Router."""

    # ---- local input files (docs/ROUTER.md, "Files on this computer")
    def upload_limit_mb(self) -> tuple:
        """-> (limit in MB, variable): <KEY>_MAX_UPLOAD_MB from the router's environment or this install's settings."""
        var = f"{self.key.upper()}_MAX_UPLOAD_MB"
        v = os.environ.get(var)
        if v is None:
            try:
                v = F.L.env_effective().get(var)
            except Exception:  # noqa: BLE001
                v = None
        try:
            return (float(v) if v not in (None, "") else F.UPLOAD_MB), var
        except ValueError:
            F.log(f"{var}={v!r} is not a number: using {F.UPLOAD_MB:g}")
            return F.UPLOAD_MB, var

    def local_files(self, args) -> dict:
        """{string as written in the arguments: real local path} for every string naming a regular file under the home
        folder of this computer, at any depth (a study's geometry.step, a list of objects). The top-level request /
        file arguments (PATH_ARGS) name results on a machine and are left alone. A path given earlier as a staged
        copy counts as the local file it came from, so it can go to another machine."""
        home = str(Path.home()).rstrip("/") + "/"
        found: dict = {}

        def walk(o, top=False):
            if isinstance(o, dict):
                for k, v in o.items():
                    if not (top and k in F.PATH_ARGS):
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
            elif isinstance(o, str) and 1 < len(o) < 4096 and "\n" not in o:
                s = self.unstaged.get(o, o)
                if s.startswith("~/"):
                    s = os.path.expanduser(s)
                if not s.startswith(home):
                    return
                try:
                    if os.path.isfile(s):
                        found[o] = os.path.realpath(s)
                except (OSError, ValueError):
                    pass
        walk(args, True)
        return found

    def check_sizes(self, files: dict) -> int:
        """Total bytes of the local files; a file over the limit is refused with what to do."""
        lim, var = self.upload_limit_mb()
        total = 0
        for lp in set(files.values()):
            size = os.path.getsize(lp)
            total += size
            if size > lim * F.MB:
                raise ValueError(f"{lp} is {size / F.MB:.0f} MB, more than the router copies to a machine ({var}={lim:g} MB): "
                                 f"copy it there yourself and give its path on that machine (with run.host), or raise {var}")
        return total

    def default_out(self) -> str | None:
        """The translator's own default output folder, relative to the home folder ('cfdt_runs'), from the registry's
        description of <KEY>_OUT ("output folder (default ~/cfdt_runs)"): the code's default, which a machine uses
        when its settings files don't set <KEY>_OUT."""
        desc = str((self.t.get("env") or {}).get(f"{self.key.upper()}_OUT") or "")
        m = re.search(r"default\s+~/([A-Za-z0-9._/-]+?)[)\s,;]", desc + " ")
        return m.group(1).rstrip("/") if m and ".." not in m.group(1) else None

    def file_hash(self, path: str) -> tuple:
        st = os.stat(path)
        k = (path, st.st_size, st.st_mtime_ns)
        if k not in self.hash_cache:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for b in iter(lambda: f.read(F.CHUNK), b""):
                    h.update(b)
            self.hash_cache[k] = h.hexdigest()
        return st.st_size, self.hash_cache[k]

    @staticmethod
    def rewrite(obj, mapping: dict, top: bool = True):
        if isinstance(obj, dict):
            return {k: (v if top and k in F.PATH_ARGS else F.Router.rewrite(v, mapping, False)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [F.Router.rewrite(v, mapping, False) for v in obj]
        if isinstance(obj, str):
            return mapping.get(obj, obj)
        return obj

    def uploading_to(self, files: dict) -> list:
        """Machines that hold, or are receiving, every one of these local files."""
        lps = set(files.values())
        with self.up_lock:
            have: dict = {}
            for (m, _), u in self.uploads.items():
                if not u.error:
                    have.setdefault(m, set()).add(u.local)
        return [m for m, s in have.items() if lps <= s]

    def stage(self, name: str, tool: str, args: dict, deadline: float | None = None, margin: float = 5.0) -> tuple:
        """Copies the local files named in args to the machine (unless the same path exists there with the same size:
        a shared folder) to <KEY>_OUT/uploads/<sha256[:12]>/<name> there; without <KEY>_OUT in its settings, the
        translator's default output folder (~/cfdt_runs/uploads/...), or ~/.llmt/uploads/... when it has none.
        A copy already there (same hash) is not sent again. Waits until deadline - margin.
        -> (args with the paths on the machine, staged {local: remote}, uploading {local: progress} or None)."""
        h = self.host(name)
        if tool in F.READ_ONLY or not h or not h.get("ssh"):
            return args, {}, None
        files = self.local_files(args)
        if not files:
            return args, {}, None
        self.check_sizes(files)
        info: dict = {}
        for lp in sorted(set(files.values())):
            size, sha = self.file_hash(lp)
            info[lp] = (size, sha, re.sub(r"[^A-Za-z0-9._+-]", "_", os.path.basename(lp)).lstrip(".") or "file")
        lps = sorted(info)
        q = shlex.quote
        var = f"{self.key.upper()}_OUT"
        dflt = self.default_out()
        fallback = f'"$HOME"/{q(dflt + "/uploads")}' if dflt else '"$HOME/.llmt/uploads"'
        lines = [f"_llmt_root={root_expr(h['root'])}",
                 '[ -r "$_llmt_root/bin/llmt-env.sh" ] && . "$_llmt_root/bin/llmt-env.sh" >/dev/null 2>&1',
                 f'if [ -n "${{{var}:-}}" ]; then b="${var}/uploads"; else b={fallback}; fi',
                 'echo "@@BASE $b"']
        for i, lp in enumerate(lps):
            size, sha, nm = info[lp]
            lines.append(f'if [ -f {q(lp)} ]; then echo "@@SAME {i} $(wc -c < {q(lp)})"; fi')
            lines.append(f'd="$b/{sha[:12]}"; if [ -f "$d"/{q(nm)} ]; then echo "@@HAVE {i}"; else '
                         f'o=$(ls "$d" 2>/dev/null | grep -v "^\\." | head -n 1); '
                         f'if [ -n "$o" ]; then echo "@@OTHER {i} $o"; fi; fi')
        try:
            r = F.remote_cmd(h, "\n".join(lines), timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise F.ChildError(f"{name}: cannot check its copies of the input files: {exc}")
        base, same, have, other = None, {}, set(), {}
        for line in r.stdout.splitlines():
            p = line.split(" ", 2)
            try:
                if p[0] == "@@BASE":
                    base = line[len("@@BASE "):].strip()
                elif p[0] == "@@SAME":
                    same[int(p[1])] = int(p[2].strip())
                elif p[0] == "@@HAVE":
                    have.add(int(p[1]))
                elif p[0] == "@@OTHER":
                    other[int(p[1])] = p[2].strip()
            except (ValueError, IndexError):
                pass
        if not base or not base.startswith("/"):
            raise F.ChildError(f"{name}: cannot find where to put the input files ({(r.stderr or '').strip()[-200:]})")
        remote_of: dict = {}
        todo, links = [], []
        for i, lp in enumerate(lps):
            size, sha, nm = info[lp]
            if same.get(i) == size:
                continue                           # the same path is there (a shared folder): left as it is
            d = f"{base}/{sha[:12]}"
            remote_of[lp] = f"{d}/{nm}"
            if i in have:
                continue
            if i in other:                         # the same content under another name: linked, not sent again
                links.append(f'd={q(d)}; ln -f "$d"/{q(other[i])} "$d"/{q(nm)} 2>/dev/null || '
                             f'cp -p "$d"/{q(other[i])} "$d"/{q(nm)} || exit 1')
                continue
            todo.append(lp)
        if links:
            try:
                rl = F.remote_cmd(h, "\n".join(links) + "\necho @@OK", timeout=120)
                if "@@OK" not in rl.stdout:
                    raise OSError((rl.stderr or "").strip()[-200:])
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise F.ChildError(f"{name}: cannot link a copy of an input file: {exc}")
        ups = []
        with self.up_lock:
            for lp in todo:
                k = (name, remote_of[lp])
                u = self.uploads.get(k)
                if u is None or u.error or u.done:     # done but not there any more: sent again
                    u = F.Upload(h, lp, remote_of[lp], info[lp][0], info[lp][1])
                    self.uploads[k] = u
                ups.append(u)
        end = None if deadline is None else deadline - margin
        while any(not u.done and not u.error for u in ups) and (end is None or time.time() < end):
            time.sleep(0.1)
        bad = [u for u in ups if u.error]
        if bad:
            raise F.ChildError(f"{name}: copying {bad[0].local} there failed: {bad[0].error}")
        staged = dict(remote_of)
        for lp, dest in staged.items():
            self.unstaged[dest] = lp
        pending = {u.local: u.progress() for u in ups if not u.done}
        if pending:
            return args, staged, pending
        return self.rewrite(args, {o: remote_of[lp] for o, lp in files.items() if lp in remote_of}), staged, None

    # ---- init_from: a study starting from a finished run of another machine (cfdt 2026.11.13.6)
    def ref_hits(self, ref: str) -> list:
        """[(machine, request folder there, study)] for '<request>/<study>' or an absolute study path, from the
        request map (the last one learned last)."""
        ref = ref.rstrip("/")
        if ref.startswith("/"):
            folder, _, study = ref.rpartition("/")
            n = self.paths.get(folder)
            return [(n, folder, study)] if n and study else []
        req, _, study = ref.partition("/")
        if not req or not study or "/" in study:
            return []
        return [(n, p, study) for p, n in list(self.paths.items()) if p.rstrip("/").rsplit("/", 1)[-1] == req]

    def init_refs(self, studies: dict) -> list:
        """The studies' init_from refs to a request the router knows: [{study, keys, ref, fields, hits}]."""
        if self.key not in F.INIT_FROM_KEYS or not isinstance(studies, dict):
            return []
        out = []
        for name, st in studies.items():
            for keys, ref, fields in init_from_refs(st):
                hits = self.ref_hits(ref)
                if hits:
                    out.append({"study": name, "keys": keys, "ref": ref, "fields": fields, "hits": hits})
        return out

    @staticmethod
    def foreign(r: dict, machine: str) -> tuple | None:
        """(N, request folder on N, study) when r's request is on another machine than machine, else None."""
        if any(h[0] == machine for h in r["hits"]):
            return None
        return r["hits"][-1]

    def init_check(self, n: str, folder: str, study: str, fields: str) -> dict:
        """`<cli> init-check <folder>/<study>` on machine n (cached a minute when ok), with the source result's
        modification time (to tell whether a copy made earlier is still current)."""
        key = (n, f"{folder}/{study}", fields)
        hit = self.init_checks.get(key)
        if hit and time.time() - hit[0] < F.INIT_CHECK_TTL and hit[1].get("ok"):
            return hit[1]
        h = self.host(n)
        path = f"{folder}/{study}"
        q = shlex.quote
        script = (f"{root_expr(h['root'])}/bin/run {q(self.t['cli'])} init-check {q(path)} --fields {q(fields)}; "
                  f"echo; echo @@MTIME; python3 -c 'import os,sys; print(os.path.getmtime(sys.argv[1]))' "
                  f"{q(f'{path}/{study}.json')} 2>/dev/null")
        try:
            r = F.remote_cmd(h, script, timeout=120)
            text, _, mt = r.stdout.partition("@@MTIME")
            c = parse_json_out(text) or {"ok": False, "problems": [f"no answer from {self.t['cli']} init-check on {n}: "
                                                                   f"{(r.stderr or text).strip()[-200:]}"]}
            try:
                c["result_mtime"] = float(mt.split()[0])
            except (ValueError, IndexError):
                pass
        except (OSError, subprocess.TimeoutExpired) as exc:
            c = {"ok": False, "problems": [f"cannot check on {n}: {exc}"]}
        self.init_checks[key] = (time.time(), c)
        return c

    def check_refs(self, refs: list) -> None:
        """init-check on each ref's machine, in parallel; the answers go into the refs ('check')."""
        def one(r):
            n, folder, study = r["hits"][-1]
            r["check"] = self.init_check(n, folder, study, r["fields"])
        ths = [threading.Thread(target=one, args=(r,), daemon=True) for r in refs]
        for t in ths:
            t.start()
        for t in ths:
            t.join(150)

    def fix_init_validation(self, v, machine: str, refs: list) -> None:
        """A validation answer of machine for studies whose init_from is a run of another machine: its 'no case
        ... on this machine' goes (the router copies the run when the study runs) when that machine's check is ok;
        that machine's problems are added when it is not."""
        if not isinstance(v, dict) or not isinstance(v.get("studies"), dict):
            return
        for r in refs:
            src = self.foreign(r, machine)
            rec = v["studies"].get(r["study"])
            if not src or not isinstance(rec, dict):
                continue
            c = r.get("check") or {}
            errs = [e for e in rec.get("errors") or [] if not ("init_from" in e and "no case in" in e)]
            if c.get("ok"):
                rec["init_from"] = {"from": f"{src[0]}:{r['ref']}", "bytes": c.get("init_bytes"),
                                    "note": f"copied from {src[0]} when the study runs"}
            else:
                errs += [f"init_from {src[0]}:{r['ref']}: {p}" for p in c.get("problems") or ["cannot be checked"]]
            rec["errors"] = errs
            rec["ok"] = not errs
        v["ok"] = all(x.get("ok") for x in v["studies"].values() if isinstance(x, dict)) and not v.get("errors")

    @staticmethod
    def source_mtime(check) -> float | None:
        """When what init_from takes from a source run last changed: its latest time directory (init-check's
        fields_mtime, cfdt 2026.11.13.8), else its result file. A reprocess rewrites the result, not the fields, so
        with fields_mtime it does not make an imported copy out of date (no new multi-GB copy)."""
        c = check if isinstance(check, dict) else {}
        for k in ("fields_mtime", "result_mtime"):
            v = c.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
        return None

    def imported_on(self, m: str, n: str, folder: str, studies: dict) -> dict:
        """{study: init_from ref on m} for studies (name -> when the source last changed: source_mtime) already
        imported on m from n's request folder by an earlier call, and packed after that."""
        h = self.host(m)
        out_m = (self.status(m) or {}).get("out_dir")
        if not out_m:
            return {}
        name = f"{folder.rstrip('/').rsplit('/', 1)[-1]}@{n}"
        prog = ("import glob,json,os,sys\n"
                "a=json.loads(sys.argv[1]); res={}\n"
                "ds=[d for d in glob.glob(os.path.join(a['out'],a['name']+'*')) if os.path.basename(d)==a['name'] "
                "or os.path.basename(d).startswith(a['name']+'_import')]\n"
                "for d in sorted(ds,key=os.path.getmtime,reverse=True):\n"
                " try: m=json.load(open(os.path.join(d,'request.json')))\n"
                " except Exception: continue\n"
                " pk=(m.get('imported') or {}).get('packed') or 0\n"
                " for s,mt in a['studies'].items():\n"
                "  if s not in res and os.path.isdir(os.path.join(d,s,'case')) and pk>=(mt or 0): "
                "res[s]=os.path.basename(d)+'/'+s\n"
                "print(json.dumps(res))\n")
        arg = json.dumps({"out": out_m, "name": name, "studies": studies})
        try:
            r = F.remote_cmd(h, f"python3 -c {shlex.quote(prog)} {shlex.quote(arg)}", timeout=60)
            return parse_json_out(r.stdout) or {}
        except (OSError, subprocess.TimeoutExpired):
            return {}

    def stage_inits(self, m: str, studies: dict, refs: list, deadline: float | None, margin: float = 12.0) -> tuple:
        """The init_from runs of other machines, copied to m (or found there from an earlier call).
        -> (studies with their init_from on m, staged {study: {from, to, bytes}}, uploading {...} or None)."""
        foreign = [(r, self.foreign(r, m)) for r in refs]
        foreign = [(r, s) for r, s in foreign if s]
        if not foreign:
            return studies, {}, None
        groups: dict = {}
        for r, (n, folder, study) in foreign:
            groups.setdefault((n, folder), []).append((r, study))
        new = copy.deepcopy(studies)
        staged, pending = {}, {}
        out_m = (self.status(m) or {}).get("out_dir")
        if not out_m:
            raise ValueError(f"init_from: cannot tell {m}'s output folder ({self.key.upper()}_OUT): machines() shows why")
        for (n, folder), items in groups.items():
            src = sorted({s for _, s in items})
            mtimes = {s: next(self.source_mtime(r.get("check")) for r, s2 in items if s2 == s) for s in src}
            got = self.imported_on(m, n, folder, mtimes)
            need = [s for s in src if s not in got]
            nbytes = {s: next(((r.get("check") or {}).get("init_bytes") for r, s2 in items if s2 == s), None) for s in src}
            if need:
                key = (m, n, folder, tuple(need))
                # the source's state names the copy: a finished one is reused only while the source is unchanged
                tag = hashlib.sha1(json.dumps([n, folder, need, [mtimes[s] for s in need]]).encode()).hexdigest()[:10]
                with self.up_lock:
                    t = self.transfers.get(key)
                    if t is None or t.error or (t.done and t.tag != tag):
                        out_n = (self.status(n) or {}).get("out_dir")
                        if not out_n:
                            raise ValueError(f"init_from: cannot tell {n}'s output folder: machines() shows why")
                        t = F.Transfer(self.t["cli"], self.host(n), self.host(m), folder, need, out_n, out_m,
                                       sum(int(nbytes[s] or 0) for s in need) or None, tag)
                        self.transfers[key] = t
                end = None if deadline is None else deadline - margin
                while not t.done and not t.error and (end is None or time.time() < end):
                    time.sleep(0.2)
                if t.error:
                    raise ValueError(f"init_from: copying {n}:{folder} ({', '.join(need)}) to {m} failed: {t.error}")
                if not t.done:
                    pending[f"{n}:{folder}"] = t.progress()
                    continue
                if t.request:
                    self.remember(t.request, m)
                miss = [s for s in need if s not in (t.result or {})]
                if miss:
                    raise ValueError(f"init_from: {m} imported {t.name} without {', '.join(miss)}")
                got.update(t.result)
                for s in need:
                    nbytes[s] = nbytes[s] or (t.total if len(need) == 1 else None)
            for r, s in items:
                set_in(new[r["study"]], r["keys"], got[s])
                staged[r["study"]] = {"from": f"{n}:{r['ref']}", "to": got[s], "bytes": nbytes.get(s)}
        return new, staged, (pending or None)

    def post_validate(self, machine: str, tool: str, args: dict, r: dict) -> dict:
        """validate_studies answered by machine: studies whose init_from is a run of another machine are checked
        there (init-check; nothing is copied) instead of failing for 'no case ... on this machine'."""
        if tool != self.validate_tool() or r.get("isError"):
            return r
        arg = next((a for a in F.PLACE_ARGS if isinstance(args.get(a), dict)), None)
        refs = [x for x in (self.init_refs(args[arg]) if arg else []) if self.foreign(x, machine)]
        data = self.parse(r)
        if not refs or not isinstance(data, dict):
            return r
        self.check_refs(refs)
        self.fix_init_validation(data, machine, refs)
        out = self.text_result(data)
        if isinstance(r.get("structuredContent"), dict):
            out["structuredContent"] = data
        return out

    def transferring_to(self, refs: list, active: bool = False) -> list:
        """Machines that received (active: are receiving) the init_from runs of these refs: no copy to make there;
        a call repeated while one copies stays there."""
        want = {(r["hits"][-1][0], r["hits"][-1][1]) for r in refs}
        with self.up_lock:
            return list(dict.fromkeys(m for (m, n, folder, _), t in self.transfers.items()
                                      if (n, folder) in want and not t.error and not (active and t.done)))
