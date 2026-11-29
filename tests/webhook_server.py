"""
A tiny fake chat server for tests. It runs on this computer, records every
request it receives, and answers from a script, so tests can make it fail
in exactly the ways real servers fail (500, 429, 404, a redirect, silence).
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET_PATH = "/services/T000/B000/SECRET-TOKEN-123"


class WebhookServer:
    def __init__(self, script=()):
        """script: one entry per request, in order. An int is a status code;
        a dict can set status, headers, body and delay (seconds of silence).
        When the script runs out, every request gets 200."""
        self.script = list(script)
        self.requests = []                          # dicts: path, headers, body
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                server.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                step = server.script.pop(0) if server.script else 200
                step = {"status": step} if isinstance(step, int) else dict(step)
                time.sleep(step.get("delay", 0))
                try:
                    self.send_response(step.get("status", 200))
                    for key, value in step.get("headers", {}).items():
                        self.send_header(key, value)
                    payload = step.get("body", "ok").encode()
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass                            # the client gave up waiting; that is the point

            def log_message(self, *args):           # keep test output quiet
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}{SECRET_PATH}"

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()

    def bodies(self):
        return [json.loads(r["body"]) for r in self.requests]