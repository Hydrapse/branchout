import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from sprout.worker.checkpoint.rollback import branch_checkpoints

from branchout.fileserver import perform, run_check
from branchout.relay import Boundary, conditioned, provider_config, stable_messages
from branchout.state import (
    DirectorySession,
    Recorder,
    lookup,
    points,
    run_path,
    tool_pairs,
    tree_id,
)


@pytest.fixture
def rec(tmp_path):
    directory = tmp_path / "runs" / "p"
    r = Recorder(tmp_path, directory, "codex")
    r.work.mkdir()
    (r.work / "source").write_text("original")
    try:
        yield r
    finally:
        r.close()


def row():
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "A"}]}


def pair(key):
    return [
        dict(type="function_call", call_id=key, name="read", arguments="{}"),
        dict(type="function_call_output", call_id=key, output="done"),
    ]


def prefix(rec, items):
    return dict(cwd=str(rec.work), items=items, meta={"model": "mock"})


def test_two_calls_one_boundary(rec):
    rec.capture(prefix(rec, [row(), *pair("1"), *pair("2")]))
    point, data = lookup(rec.path, 1)
    assert point["step"] == 2
    assert list(branch_checkpoints(rec.path / "events.jsonl")) == [2]
    assert len(data["items"]) == 5


@pytest.mark.parametrize(
    "bad",
    [
        pair("a")[:1],
        pair("a")[1:],
        pair("a") + pair("a"),
        [pair("a")[0], pair("b")[0], pair("a")[1]],
    ],
)
def test_incomplete_or_invalid_calls_are_not_published(rec, bad):
    with pytest.raises(ValueError):
        rec.capture(prefix(rec, bad))
    assert points(rec.path) == []


def test_claude_multiple_calls():
    a = [dict(role="assistant", content=[dict(type="tool_use", id=i) for i in ["x", "y"]])]
    b = [dict(role="user", content=[dict(type="tool_result", tool_use_id=i) for i in ["y", "x"]])]
    assert set(tool_pairs(a + b, "claude")) == {"x", "y"}
    b[0]["content"].pop()
    with pytest.raises(ValueError):
        tool_pairs(a + b, "claude")


def test_snapshot_isolation_and_damaged_copy(rec, tmp_path):
    (rec.work / "added").write_text("next")
    (rec.work / "link").symlink_to("added")
    (rec.work / "added").chmod(0o755)
    snap = rec.capture(prefix(rec, [row()]))

    def branch(i):
        d = DirectorySession(tmp_path, tmp_path / str(i))
        d.restore(snap["disk"])
        assert tree_id(d.work) == snap["disk"]
        (d.work / "source").unlink()
        (d.work / "added").write_text(str(i))
        return (d.work / "link").read_text()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(branch, range(12))) == list(map(str, range(12)))
    assert (rec.work / "added").read_text() == "next"
    (tmp_path / "objects" / snap["disk"] / "source").write_text("bad")
    with pytest.raises(ValueError):
        DirectorySession(tmp_path, tmp_path / "b").restore(snap["disk"])
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("artifact", ["prefix", "metadata", "journal", "appended"])
def test_reject_corruption(rec, artifact):
    rec.capture(prefix(rec, [row(), *pair("x")]))
    f = rec.path / "prefix" / "1.json"
    if artifact == "prefix":
        f.write_bytes(b"Z" + f.read_bytes()[1:])
    elif artifact == "appended":
        f.write_bytes(f.read_bytes() + b"\n")
    elif artifact == "metadata":
        p = rec.path / "points" / "1.json"
        p.write_text(json.dumps(dict(json.loads(p.read_text()), step=4)))
    else:
        p = rec.path / "events.jsonl"
        p.write_text(
            "".join(line for line in p.read_text().splitlines(True) if "tool.finished" not in line)
        )
    with pytest.raises(ValueError):
        lookup(rec.path, 1)


def test_fallback_on_snapshot_error_is_not_a_checkpoint(rec, monkeypatch):
    rec.capture(prefix(rec, [row()]))
    monkeypatch.setattr(rec.session, "snapshot", lambda **kw: None)
    with pytest.raises(RuntimeError):
        rec.capture(prefix(rec, [row(), *pair("1")]))
    assert len(points(rec.path)) == 1


def test_same_request_retries_keep_hint_but_not_next_turn(rec):
    b = Boundary(rec, seed=prefix(rec, [row()]), hint="HELP_ONCE")
    raw = dict(model="mock", input=[row()])
    a = b.prepare(raw)
    assert b.prepare(raw) == a
    assert "HELP_ONCE" in str(a)
    assert "HELP_ONCE" not in str(lookup(rec.path, 1))
    assert "HELP_ONCE" not in str(b.prepare(dict(model="mock", input=[row(), *pair("test")])))
    assert len(points(rec.path)) == 2
    with pytest.raises(RuntimeError):
        b.prepare(dict(model="mock", input=[dict(row(), role="developer")]))


def test_no_partial_remote_state(rec):
    with pytest.raises(ValueError):
        Boundary(rec).prepare(dict(model="mock", input=[row()], previous_response_id="a"))
    assert points(rec.path) == []


def test_changed_toolkit_is_rejected(rec):
    with pytest.raises(ValueError):
        Boundary(rec, seed=prefix(rec, [row()])).prepare(
            dict(model="mock", input=[row()], tools=[{"name": "mcp__repo__extra"}])
        )


def test_cache_marker_does_not_hide_changes_to_arguments():
    x = [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "cache_control": {}, "input": {"cache_control": "value"}}
            ],
        }
    ]
    cleaned = stable_messages(x, "claude")
    assert cleaned[0]["content"][0]["input"] == {"cache_control": "value"}
    assert "cache_control" not in cleaned[0]["content"][0]
    assert "cache_control" in x[0]["content"][0]


def test_persistent_claude_input_is_not_conditioned():
    original = {"messages": [dict(role="user", content=[dict(type="tool_result", content="abc")])]}
    assert "my hint" in str(conditioned(original, "messages", "my hint"))
    assert "my hint" not in str(original)


def test_operator_only_check(tmp_path):
    args = [sys.executable, "-c", "print(6*7)"]
    assert "42" in run_check(tmp_path, args, {})
    with pytest.raises(ValueError):
        run_check(tmp_path, args, {"args": ["x"]})
    with pytest.raises(ValueError):
        run_check(tmp_path, None, {})


@pytest.mark.parametrize("path", ["../other", "/tmp/outside", ".git/config", "link"])
def test_files_stay_in_copy(tmp_path, path):
    (tmp_path / "link").symlink_to("../secret")
    with pytest.raises(ValueError):
        perform(tmp_path, "write_file", {"path": path, "text": "no"})


def test_replace_only_unique(tmp_path):
    perform(tmp_path, "write_file", {"path": "mod/a", "text": "old old"})
    with pytest.raises(ValueError):
        perform(tmp_path, "replace_text", {"path": "mod/a", "old": "old", "new": "new"})
    assert (tmp_path / "mod/a").read_text() == "old old"


@pytest.mark.parametrize("bad", ["../x", "a/b", "..", "/tmp/x"])
def test_run_id(tmp_path, bad):
    with pytest.raises(ValueError):
        run_path(tmp_path, bad)


@pytest.mark.parametrize(
    "url", ["http://example.org", "https://example.org?k=test", "https://someone@example.org"]
)
def test_provider(url):
    with pytest.raises(ValueError):
        provider_config(url, None, "claude")
