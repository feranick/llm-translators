#!/usr/bin/env python3
"""llmt_router.py — one MCP server for a translator, spread over several machines (docs/ROUTER.md).

    bin/router KEY        (what the Claude app runs; stdio)

The Claude app sees one server (e.g. cfdt) with the translator's own tools plus machines(). Behind it, the router
keeps one connection per machine to the translator's real server (ssh HOST <root>/bin/mcp KEY, or locally), places
runs on the machine where they should finish first, routes follow-up calls by the request's machine, and merges
per-machine views. Files on this computer named in a call (a STEP file in a study) are copied to the machine first
and the call gets their path there ('staged'). Python standard library only: it speaks MCP's stdio protocol (JSON-RPC, one message a line)
on both sides. Nothing but MCP messages goes to stdout; diagnostics go to stderr.
"""
from __future__ import annotations

import importlib.util
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import llmt_pkg as _llmt_pkg  # noqa: E402
from llmt_pkg import router_client as _router_client  # noqa: E402
from llmt_pkg import router_server as _router_server  # noqa: E402
from llmt_pkg import router_staging as _router_staging  # noqa: E402

__version__ = _llmt_pkg.__version__


def _load_llmt():
    loader = SourceFileLoader("llmt", str(HERE / "llmt"))
    spec = importlib.util.spec_from_loader("llmt", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


L = _load_llmt()


def _load_inspect():
    loader = SourceFileLoader("llmt_inspect", str(HERE / "llmt_inspect.py"))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("llmt_inspect", loader))
    loader.exec_module(m)
    return m


INSPECT = _load_inspect()     # the read-only inspect tool (allowed folders from setup.json router.inspect.roots)

POOL = 3                 # connections per machine at most
STUCK_AFTER = 20.0       # a connection whose oldest request waits longer than this is not given new ones
STATUS_TTL = 60.0        # older than this: refreshed in the background, the older answer is used meanwhile
STATUS_MAX_AGE = 1800.0  # older than this: not used (asked again, waiting for the answer)
STATUS_WAIT = 12.0       # how long a placement waits for machines it has no answer from yet
BUDGET = 50.0            # every tool call is answered within this: the Claude app gives up after about 60 s
START_TTL = 30.0
NO_START_MIN = 300 * 1440   # SLURM puts a start it cannot plan a year ahead (behind a job with no time limit): no start
NO_START_WHY = "a job ahead of it (or running on the node) has no time limit; it starts when that one ends"
CALL_TIMEOUT = 600.0
STALE_MARK = "STALE_SERVER"    # a translator server refusing a call because a newer release is installed (it exits)
PLACE_ARGS = ("studies", "goals")
PATH_ARGS = ("request", "bench", "study_folder", "path")
ALL_TOOLS = {"jobs", "list_geometry"}
BROADCAST_TOOLS = {"add_geometry"}
READ_ONLY = {"get_file", "get_image"}
PATHS_FILE = L.CONFIG_DIR / "router_paths.json"
TOOLS_CACHE_DIR = L.CONFIG_DIR   # router_tools_<KEY>.json: the last tool list, so initialize answers at once (None: off)
MB = 1024 * 1024
UPLOAD_MB = 500.0        # largest local file the router copies to a machine, unless <KEY>_MAX_UPLOAD_MB says otherwise
STAGE_ALL_MB = 25.0      # placement copies local files to every candidate (to validate there) only up to this in total
CHUNK = 1 << 20
BUSY_STATUS_WAIT = 20.0  # study_status / bench_status wait at most this on a machine whose server is busy
INIT_FROM_KEYS = {"cfdt"}  # translators whose studies may start from a run of another machine (solve.init_from)
COPY_MB_S = 50.0         # assumed speed of a copy between two machines through this computer (placement's estimate)
INIT_CHECK_TTL = 60.0

# Explicit compatibility re-exports (monkeypatch-safe via router_client.set_facade)
iso_in = _router_client.iso_in
parse_json_out = _router_client.parse_json_out
init_from_refs = _router_client.init_from_refs
set_in = _router_client.set_in
log = _router_client.log
vkey = _router_client.vkey
parse_mem_mb = _router_client.parse_mem_mb
fmt_mb = _router_client.fmt_mb
on_node = _router_client.on_node
ssh_base = _router_client.ssh_base
remote_cmd = _router_client.remote_cmd
root_expr = _router_client.root_expr
popen_cmd = _router_client.popen_cmd
remote_sha256 = _router_client.remote_sha256
ChildError = _router_client.ChildError
Child = _router_client.Child

Upload = _router_staging.Upload
Transfer = _router_staging.Transfer

Router = _router_server.Router
serve = _router_server.serve
main = _router_server.main

_router_client.set_facade(globals())

if __name__ == "__main__":
    main()
