"""
A tiny shop website on your own computer, for tests that use a real browser.
Tests change what it shows between runs, and can make a page "hang up".
"""
import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def page_html(items, next_href=None):
    boxes = "".join(f'<div class="p"><span class="n">{html.escape(n)}</span>'
                    f'<span class="pr">{p}</span></div>' for n, p in items)
    nxt = f'<a class="next" href="{next_href}">next</a>' if next_href else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"></head>'
            f'<body>{boxes}{nxt}</body></html>').encode("utf-8")


class Shop:
    def __init__(self):
        self.pages, self.drop, self.base = {}, {}, ""
        self._server = None

    def show(self, path, items, next_href=None):
        self.pages[path] = page_html(items, next_href)

    def start(self):
        shop = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if shop.drop.get(self.path, 0) > 0:
                    shop.drop[self.path] -= 1
                    return                                      # hang up without answering
                body = shop.pages.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self._server.server_port}"
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()