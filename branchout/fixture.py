"""Loopback-only scripted model. Clients, tools, source files and verification are real."""

import json
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .state import save

PRELUDE = "Acknowledge the project. Reply READY and wait for the second request."
TASK = "Fix requests.utils.super_len for text. Preserve bytes and seekable streams. Use the tools in repo."
HINT = "Count text in UTF-8 bytes. Use the helper that already exists."
HELPER = """# wire-helper-724
def wire_body(value, codec):
    return value.encode(codec) if isinstance(value, str) else value
"""
OLD = "def super_len(o):\n    total_length = None"


def action(request, claude):
    items = request["messages" if claude else "input"]
    raw = json.dumps(items, ensure_ascii=False)
    if "FOLLOWUP_AFTER_END" in raw:
        return None, "FOLLOWUP_OK"
    if TASK not in raw:
        return None, "READY"
    if claude:
        calls = [
            b
            for m in items
            for b in m.get("content", [])
            if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
    else:
        calls = [v for v in items if v.get("type") == "function_call"]
    codec = "utf-8" if HINT in raw else "utf-16"
    plan = [
        ("write_file", {"path": "requests/_wire.py", "text": HELPER}),
        ("read_file", {"path": "requests/_wire.py"}),
        (
            "replace_text",
            dict(
                path="requests/utils.py",
                old=OLD,
                new=f'def super_len(o):\n    from ._wire import wire_body\n    o = wire_body(o, "{codec}")\n    total_length = None',
            ),
        ),
        ("run_check", {})
        if "run_check" in str(request.get("tools", []))
        else ("read_file", {"path": "requests/_wire.py"}),
    ]
    if len(calls) >= len(plan):
        return None, "FINISHED"
    return plan[len(calls)]


@contextmanager
def scripted(out, gate=None):
    out.mkdir(parents=True, exist_ok=True)
    records = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/count_tokens"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"input_tokens":100}')
                return
            claude = self.path.startswith("/v1/messages")
            if not claude and not self.path.startswith("/v1/responses"):
                self.send_error(404)
                return
            with lock:
                records.append(data)
                index = len(records)
            save(out / f"{index}.json", data)
            if gate and index == 4:
                gate[0].set()
                if not gate[1].wait(140):
                    raise TimeoutError("Live sibling timed out")
            name, args = action(data, claude)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = uuid.uuid4().hex[:12]

            def send(event, **body):
                self.wfile.write(
                    (
                        "event: "
                        + event
                        + "\ndata: "
                        + json.dumps({"type": event, **body})
                        + "\n\n"
                    ).encode()
                )
                self.wfile.flush()

            if claude:
                block = (
                    {
                        "type": "tool_use",
                        "id": "toolu_" + rid,
                        "name": "mcp__repo__" + name,
                        "input": args,
                    }
                    if name
                    else {"type": "text", "text": args}
                )
                usage = dict(
                    input_tokens=100,
                    output_tokens=12,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                )
                send(
                    "message_start",
                    message=dict(
                        id="msg_" + rid,
                        type="message",
                        role="assistant",
                        model=data["model"],
                        content=[],
                        stop_reason=None,
                        stop_sequence=None,
                        usage=usage,
                    ),
                )
                send(
                    "content_block_start",
                    index=0,
                    content_block={**block, "input": {}} if name else dict(type="text", text=""),
                )
                send(
                    "content_block_delta",
                    index=0,
                    delta=(
                        dict(type="input_json_delta", partial_json=json.dumps(args))
                        if name
                        else dict(type="text_delta", text=args)
                    ),
                )
                send("content_block_stop", index=0)
                send(
                    "message_delta",
                    delta=dict(stop_reason="tool_use" if name else "end_turn", stop_sequence=None),
                    usage=usage,
                )
                send("message_stop")
            else:
                msg = dict(
                    id="msg_" + rid,
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[dict(type="output_text", text=args, annotations=[])],
                )
                if name:
                    namespaced = any(t.get("name") == "mcp__repo" for t in data.get("tools", []))
                    msg = dict(
                        id="fc_" + rid,
                        type="function_call",
                        status="completed",
                        call_id="call_" + rid,
                        name=name if namespaced else "mcp__repo__" + name,
                        arguments=json.dumps(args),
                    )
                    if namespaced:
                        msg["namespace"] = "mcp__repo"
                obj = dict(
                    id="resp_" + rid,
                    object="response",
                    created_at=int(time.time()),
                    status="in_progress",
                    model=data["model"],
                    output=[],
                )
                send("response.created", response=obj)
                send(
                    "response.output_item.added",
                    output_index=0,
                    item={
                        **msg,
                        "status": "in_progress",
                        **({"arguments": ""} if name else {"content": []}),
                    },
                )
                if not name:
                    send(
                        "response.output_text.delta",
                        output_index=0,
                        content_index=0,
                        item_id=msg["id"],
                        delta=args,
                    )
                send("response.output_item.done", output_index=0, item=msg)
                send(
                    "response.completed",
                    response={
                        **obj,
                        "status": "completed",
                        "output": [msg],
                        "usage": {"input_tokens": 80, "output_tokens": 12, "total_tokens": 92},
                    },
                )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        t = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", records
        finally:
            server.shutdown()
            t.join()
