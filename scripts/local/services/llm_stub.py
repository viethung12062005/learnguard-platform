"""Deterministic OpenAI-compatible chat endpoint for the local stack. Not a model."""

import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FEATURE = re.compile(r'feature_name\\*["\']?\s*[:=]\s*\\*["\']?([A-Za-z0-9_]+)')


def reply_content(messages):
    """One payload that satisfies both the brief and the chat reply schema."""
    text = "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
    found = FEATURE.findall(text)
    feature = found[0] if found else "n_clicks_before_cutoff"
    return json.dumps(
        {
            "summary": "[LOCAL STUB] Brief mô phỏng cho môi trường local.",
            "reasons": [{"text": "Tín hiệu được trích từ dữ liệu cung cấp.", "evidence_features": [feature]}],
            "support_suggestions": ["Cố vấn hẹn trao đổi 1-1."],
            "limitations": ["Sinh bởi LLM giả lập, không phải mô hình thật."],
            "direct_answer": "[LOCAL STUB] Câu trả lời mô phỏng.",
            "cited_features": [feature],
            "next_step_suggestion": "",
        },
        ensure_ascii=False,
    )


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.reply(200 if self.path == "/healthz" else 404, {"status": "ok"})

    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            return self.reply(404, {})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        self.reply(200, {
            "id": "local-stub", "object": "chat.completion", "created": int(time.time()),
            "model": body.get("model", "local-stub"),
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": reply_content(body.get("messages", []))}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        })

    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
