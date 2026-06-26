"""
Self-contained, controllable stub servers for black-box gateway conformance tests.

  - MetricsStub: serves Prometheus-text gauges the test can mutate at runtime, and
    can simulate "unavailable" (500) so the gateway's snapshot ages into fail-closed.
  - BackendStub: an OpenAI-compatible /v1/chat/completions backend that streams SSE,
    records every request it receives (to assert gating + max_tokens injection), and
    tracks max concurrent in-flight (to assert the gateway's semaphore cap).

Stdlib only (http.server + threading) so the suite needs no extra deps beyond httpx
for the test client. Generic: no host/model/vendor specifics.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MetricsStub:
    """Mutable Prometheus-text endpoint. test sets .values / .available."""

    def __init__(self):
        self.values = {
            "vllm:num_requests_waiting": 0.0,
            "vllm:num_requests_running": 0.0,
            "vllm:gpu_cache_usage_perc": 0.0,
        }
        self.available = True
        self._lock = threading.Lock()
        self._srv = None
        self._thread = None
        self.port = None

    def render(self):
        with self._lock:
            lines = []
            for k, v in self.values.items():
                base = k.split("{")[0]
                lines.append(f"# HELP {base} stub")
                lines.append(f"# TYPE {base} gauge")
                lines.append(f"{k} {v}")
            return "\n".join(lines) + "\n"

    def set(self, **kw):
        with self._lock:
            self.values.update(kw)

    def start(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if not outer.available:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = outer.render().encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._srv:
            self._srv.shutdown()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/metrics"


class BackendStub:
    """OpenAI-compatible streaming backend that records requests + tracks concurrency."""

    def __init__(self, per_request_delay=0.5, n_chunks=5):
        self.per_request_delay = per_request_delay
        self.n_chunks = n_chunks
        self.requests = []          # list of parsed request bodies actually received
        self.inflight = 0
        self.max_inflight = 0
        self._lock = threading.Lock()
        self._srv = None
        self._thread = None
        self.port = None

    def _enter(self, body):
        with self._lock:
            self.requests.append(body)
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)

    def _exit(self):
        with self._lock:
            self.inflight -= 1

    def reset(self):
        with self._lock:
            self.requests.clear()
            self.inflight = 0
            self.max_inflight = 0

    def start(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _read_body(self):
                n = int(self.headers.get("Content-Length", 0))
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                if self.path == "/__stats":
                    payload = json.dumps({
                        "requests": outer.requests,
                        "max_inflight": outer.max_inflight,
                        "count": len(outer.requests),
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_POST(self):
                raw = self._read_body()
                try:
                    body = json.loads(raw or b"{}")
                except Exception:
                    body = {"_unparsed": True}
                outer._enter(body)
                try:
                    stream = bool(body.get("stream"))
                    if stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        for i in range(outer.n_chunks):
                            time.sleep(outer.per_request_delay / outer.n_chunks)
                            chunk = {
                                "choices": [{"delta": {"content": f"t{i} "}, "index": 0}]
                            }
                            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                            self.wfile.flush()
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    else:
                        time.sleep(outer.per_request_delay)
                        payload = json.dumps({
                            "id": "stub", "object": "chat.completion",
                            "choices": [{"message": {"role": "assistant", "content": "ok"},
                                         "index": 0, "finish_reason": "stop"}],
                        }).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(payload)
                finally:
                    outer._exit()

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._srv:
            self._srv.shutdown()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def stats(self):
        import httpx
        return httpx.get(f"{self.base_url}/__stats", timeout=5).json()
