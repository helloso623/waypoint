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
