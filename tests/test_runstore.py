"""Opt-in test using SPROUT's isolated PostgreSQL schema and worker fixtures."""

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not os.getenv("SPROUT_RUNSTORE_TEST_DSN"), reason="needs isolated PostgreSQL")
def test_native_queue(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.syspath_prepend(str(ROOT / "deps" / "sprout"))
    from sprout.runstore.api import create_app
    from sprout.runstore.client import Client
    from sprout.runstore.index import Index
    from tests.runstore.test_branch_api import TOKEN, client_for, parent_with_point
    from tests.support.runstore import fresh_run_store, registered

    from branchout.runstore import submit_branches

    with fresh_run_store(os.environ["SPROUT_RUNSTORE_TEST_DSN"]) as db:
        parent, point = parent_with_point(db, tmp_path)
        index = Index(db, lambda p: p["snapshot_id"] == "snapshot-1")
        assert db.get(parent)["state"] == "running"
        with client_for(create_app(db, TOKEN, index=index)) as api:
            client = Client("http://testserver", TOKEN)
            client.close()
            client.http = api
            options = dict(
                parent=parent, point_id=point, count=32, batch="native", hints=["one", None] * 16
            )
            ids = submit_branches(client, **options)["jobs"]
            assert len(set(ids)) == 32
            assert ids == submit_branches(client, **options)["jobs"]
            for job_id in ids:
                job = client.get(job_id)
                assert job["state"] == "queued" and job["request"]["parent_point"] == point
            claimed = set()
            for i in range(32):
                worker = f"worker-{i}"
                registered(db, worker)
                job = db.claim(worker)
                assert job["state"] == "running"
                claimed.add(job["id"])
            assert claimed == set(ids) and db.get(parent)["state"] == "running"
