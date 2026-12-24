"""A stand-in for the Claude API on this computer: it answers a real client in the API's own wire format, from a list of prepared turns, and
keeps what was sent to it. No test talks to Anthropic."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def call(name: str, data: dict, id: str = "toolu_1") -> dict:
    return {"type": "tool_use", "id": id, "name": name, "input": data}


class Claude:
    """``turns``: for each request (stop reason, content blocks), or a function of the request that gives one; or a number: that HTTP error."""

    def __init__(self, *turns):
        self.turns, self.asked = list(turns), []
        me = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.asked.append({"path": self.path, "key": self.headers.get("x-api-key") or (self.headers.get("Authorization") or "").removeprefix("Bearer "), **body})
                turn = me.turns.pop(0) if me.turns else ("end_turn", [])
                turn = turn(body) if callable(turn) else turn
                if isinstance(turn, int):
                    raw = json.dumps({"type": "error", "error": {"type": "error", "message": "no"}}).encode()
                    self.send_response(turn)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("x-should-retry", "false")
                    self.end_headers()
                    return self.wfile.write(raw)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                stop, blocks = turn
                usage = {"input_tokens": 1000, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
                self.event("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage})
                for i, b in enumerate(blocks):
                    tool = b["type"] == "tool_use"
                    self.event("content_block_start", index=i, content_block={**b, "input": {}} if tool else {"type": "text", "text": ""})
                    self.event("content_block_delta", index=i, delta={"type": "input_json_delta", "partial_json": json.dumps(b["input"])} if tool else {"type": "text_delta", "text": b["text"]})
                    self.event("content_block_stop", index=i)
                self.event("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={"output_tokens": 500})
                self.event("message_stop")

            def event(self, kind, **data):
                self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
