"""
PostgreSQL is the only supported database.

Guards that no SQLite code, driver, default file or fixture comes back, and
that every bulk insert is sized from its table's real column count so one
statement stays under PostgreSQL's 65,535 bind-parameter cap.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_NAME = "sql" + "ite"      # not spelled out, so this file does not match itself

# Where SQLite must not appear. Generated scan output (static-analysis/,
# reports/), the generated explain/ snapshot and the plan documents are not
# source, and are left out.
_CHECKED = [
    "autosys", "tests", "scripts", "run_history_files", ".github",
    "pyproject.toml", "Dockerfile", "docker-entrypoint.sh", "docker-compose.yml",
    "docker-compose.dist.yml", ".env.example", ".gitignore",
    "README.md", "CONTRIBUTING.md",
]
_SUFFIXES = {".py", ".md", ".sh", ".yml", ".yaml", ".toml", ".jil", ".csv", ".txt", ""}


def _files():
    for entry in _CHECKED:
        p = ROOT / entry
        if p.is_file():
            yield p
        elif p.is_dir():
            for f in p.rglob("*"):
                if f.is_file() and f.suffix in _SUFFIXES and "node_modules" not in f.parts \
                        and "__pycache__" not in f.parts:
                    yield f


def test_no_file_mentions_the_removed_database():
    hits = []
    for f in _files():
        try:
            text = f.read_text(errors="ignore").lower()
        except OSError:
            continue
        if _NAME in text and f.name != Path(__file__).name:
            hits.append(str(f.relative_to(ROOT)))
    assert not hits, f"still mentions the removed database: {sorted(hits)}"


def test_no_default_database_file_is_created(tmp_path, monkeypatch):
    # An old data/autosys.db from before this change may still sit in a checkout;
    # what matters is that resolving the URL does not create or touch one.
    old = ROOT / "data" / "autosys.db"
    before = old.stat().st_mtime_ns if old.exists() else None
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AUTOSYS_DB_URL", raising=False)
    from autosys.db.connection import DatabaseNotConfigured, _get_db_url
    try:
        _get_db_url()
    except DatabaseNotConfigured:
        pass
    assert not list(tmp_path.rglob("*.db"))
    assert (old.stat().st_mtime_ns if old.exists() else None) == before


def test_the_sync_driver_and_the_async_driver_are_core_dependencies():
    deps = (ROOT / "pyproject.toml").read_text()
    core = deps.split("[project.optional-dependencies]")[0]
    assert '"asyncpg"' in core and '"psycopg2-binary"' in core
    assert "aio" + _NAME not in deps


# ---------------------------------------------------------------------------
# Bulk inserts
# ---------------------------------------------------------------------------

VALUE_BUDGET = 50_000


def test_run_history_batches_stay_under_the_bind_parameter_budget():
    from autosys.db.schema import JobRunRow
    from autosys.parser import run_history_ingest as mod
    assert mod._BATCH_ROWS * len(JobRunRow.__table__.columns) <= VALUE_BUDGET


def test_alarm_import_batches_stay_under_the_bind_parameter_budget():
    from autosys.db.schema import AlarmRow
    from autosys.parser import alarm_history_ingest as mod
    assert mod._BATCH_ROWS * len(AlarmRow.__table__.columns) <= VALUE_BUDGET
