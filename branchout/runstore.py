"""Submit native SPROUT jobs. These IDs are separate from local agent runs."""

import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .fanout import hint_list


def submit_branches(client, *, parent, point_id, count, batch, hints=None):
    """Retry partial submissions with the same batch name and identical arguments."""
    if any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", x) for x in (parent, point_id, batch)
    ):
        raise ValueError("Expected job, recovery point and batch IDs")
    values = hint_list(count, hints)
    if not any(p["id"] == point_id and p["available"] for p in client.recovery_points(parent)):
        raise ValueError("No available recovery point for this job")
    key = hashlib.sha256(f"{parent}\n{point_id}\n{batch}".encode()).hexdigest()
    ids = []
    for i, hint in enumerate(values):
        continuation = {"guidance": "user-hint", "hint": hint} if hint else {"guidance": "none"}
        ids.append(
            client.branch(
                parent, point_id, idempotency_key=f"bo-{key}-{i}", continuation=continuation
            )
        )
    return {"parent": parent, "point_id": point_id, "batch": batch, "jobs": ids}


def enqueue(url, **kwargs):
    from sprout.runstore.client import Client

    u = urlsplit(url)
    if (
        not u.hostname
        or u.username is not None
        or u.password is not None
        or u.query
        or u.fragment
        or (
            u.scheme != "https"
            and not (u.scheme == "http" and u.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Use HTTPS or a loopback HTTP URL without inline credentials")
    token = os.environ.get("SPROUT_RUNSTORE_TOKEN")
    if not token:
        raise ValueError("Set SPROUT_RUNSTORE_TOKEN for this Run Store")
    client = Client(url, token)
    try:
        return submit_branches(client, **kwargs)
    finally:
        client.close()


def harbor_info(task_dir):
    from sprout.contract.harbor_task import load_task

    task = load_task(Path(task_dir))
    return {
        name: getattr(task, name)
        for name in (
            "name",
            "instruction",
            "docker_image",
            "workdir",
            "cpus",
            "memory_mb",
            "storage_mb",
            "agent_timeout_s",
            "agent_network",
            "verifier_timeout_s",
            "verifier_network",
            "verifier_shares_environment",
        )
    } | {
        "dockerfile": str(task.dockerfile) if task.dockerfile else None,
        "verifier_dockerfile": str(task.verifier_dockerfile) if task.verifier_dockerfile else None,
    }
