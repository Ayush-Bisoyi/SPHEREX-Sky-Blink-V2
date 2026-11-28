import os, sys, tempfile
os.environ.setdefault("SKYBLINK_DB", os.path.join(tempfile.mkdtemp(), "test.db"))   # before store is imported
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import pytest
import store


@pytest.fixture(scope="session", autouse=True)
def fresh_db():
    """With Postgres the database outlives a test run, so start every run from empty tables."""
    if store.PG:
        for t in ("saved", "searches", "candidates", "votes", "watches", "reports", "proofs", "report_votes", "report_flags"):
            store.q(f"DROP TABLE IF EXISTS {t}")
        store.init_db()
