"""Run outside the agent in a fresh interpreter against one copied Requests checkout."""

import importlib
import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
codec = sys.argv[1]
values = {}
try:
    requests = importlib.import_module("requests")
    assert Path(requests.__file__).resolve().parent == Path.cwd() / "requests"
    f = requests.utils.super_len
    stream = io.BytesIO(b"abcdef")
    stream.read(2)
    for name, value, expected in [
        ("ascii", "hello", 5),
        ("empty", "", 0),
        ("nonascii", "é", len("é".encode(codec))),
        ("mixed", "café 42", len("café 42".encode(codec))),
        ("bytes", b"\xc3\xa9", 2),
        ("partial", stream, 4),
    ]:
        actual = f(value)
        values[name] = dict(expected=expected, actual=actual, ok=actual == expected)
    if codec == "utf-8":
        actual = f("中🙂")
        values["multibyte"] = dict(expected=7, actual=actual, ok=actual == 7)
    print(json.dumps(dict(passed=all(x["ok"] for x in values.values()), cases=values)))
    if "--exit-code" in sys.argv and not all(x["ok"] for x in values.values()):
        sys.exit(1)
except Exception as exc:
    print(json.dumps(dict(passed=False, error=repr(exc), cases=values)))
    if "--exit-code" in sys.argv:
        sys.exit(1)
