"""Test-wide safety settings, applied before any test module imports the app.

napkin_sync and game_sync default to auto-committing, and register an exit hook that commits
pending changes. Any test that imported them without opting out therefore made real commits in
the developer's own repository when pytest exited -- which on a public repo means publishing
whatever was in NAPKIN.md / ISSUES.md at that moment. Tests must never touch git.
"""
import os

os.environ["NAPKIN_AUTO_COMMIT"] = "false"
os.environ["NAPKIN_AUTO_PUSH"] = "false"
os.environ["NAPKIN_COMMIT_MODE"] = "exit"


# db.get_conn() caches one SQLite connection per thread (its close() is a no-op by design).
# On Windows an open handle makes TemporaryDirectory cleanup fail with WinError 32, which used
# to fail ~19 tests at teardown even though their assertions passed. Close the cached handle
# right before any temp directory is removed.
import tempfile as _tempfile

_orig_td_cleanup = _tempfile.TemporaryDirectory.cleanup


def _cleanup_closing_db(self):
    import sys as _sys
    db_mod = _sys.modules.get("db")
    if db_mod is not None and hasattr(db_mod, "close_thread_connection"):
        db_mod.close_thread_connection()
    return _orig_td_cleanup(self)


_tempfile.TemporaryDirectory.cleanup = _cleanup_closing_db


# Several tests point the app at a temp DB (PLANNER_DB_PATH / WAYPOINT_DATA_DIR + reload(db))
# and never point it back. That only "worked" while Windows refused to delete the locked temp
# dir; once cleanup succeeds, every later test would open a DB in a deleted folder. Restore the
# DB location after each test so tests cannot leak it into each other.
import sys as _sys

import pytest as _pytest

_DB_ENV_KEYS = ("PLANNER_DB_PATH", "WAYPOINT_DATA_DIR")


@_pytest.fixture(autouse=True)
def _restore_db_location():
    saved_env = {k: os.environ.get(k) for k in _DB_ENV_KEYS}
    db_mod = _sys.modules.get("db")
    saved_path = getattr(db_mod, "DB_PATH", None) if db_mod else None
    yield
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    db_mod = _sys.modules.get("db")
    if db_mod is not None:
        if hasattr(db_mod, "close_thread_connection"):
            db_mod.close_thread_connection()
        if saved_path is not None:
            db_mod.DB_PATH = saved_path
