# Changelog

All notable changes to `llm-translators` are documented in this file.

| version | what changed and why |
|---|---|
| 2026.11.28.4 | Decomposed `llmt` into `llmt_pkg/cli_core.py`, `llmt_pkg/cli_slurm.py`, `llmt_pkg/cli_status.py`, `llmt_pkg/cli_mcp.py`, `llmt_pkg/cli_releases.py`, and `llmt_pkg/cli_commands.py`, keeping `llmt` as a monkeypatch-safe compatibility facade. |
| 2026.11.28.3 | Decomposed `llmt_router.py` into `llmt_pkg/router_client.py`, `llmt_pkg/router_staging.py`, `llmt_pkg/router_placement.py`, and `llmt_pkg/router_server.py`, keeping `llmt_router.py` as a monkeypatch-safe compatibility facade. |
| 2026.11.28.2 | Unified `__version__` across `llmt`, `llmt_router.py`, `llmt_inspect.py`, `UI/llmt_gui.py`, and `UI/llmt_web.py` into `llmt_pkg/__init__.py`, removed drifting per-file `Version:` docstring headers, added shared atomic JSON/text I/O helpers in `llmt_pkg/io_util.py` (wired across `llmt`, `llmt_router.py`, `UI/llmt_gui.py`, and `UI/llmt_web.py`), and created `CHANGELOG.md`. |
| 2026.11.28.1 | Updated `create_new_translators.md` for single-source versioning (`__version__` in `<package>/__init__.py` read dynamically by `pyproject.toml`), no per-file `Version:` headers, and standalone `CHANGELOG.md`. |
