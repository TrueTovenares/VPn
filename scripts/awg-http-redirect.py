#!/usr/bin/python3
"""HTTP -> HTTPS редирект для панели (порт 80 -> https://host:51821).

Отдельный процесс, чтобы пользователь, набравший http://<роутер>:51821
или просто http://<роутер>/, не видел пустую страницу и SSL-ошибку.
"""

import http.server
import socketserver
import sys

PANEL_PORT = 51821
BIND = "0.0.0.0"
PORT = 80


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _redirect(self):
        host = (self.headers.get("Host") or "").strip()
        if not host:
            host = self.server.server_address[0]
        # убираем порт из Host (например, "192.168.89.245:80")
        if host.startswith("["):
            host = host.split("]", 1)[0] + "]"
        elif host.count(":") == 1:
            host = host.split(":", 1)[0]
        location = f"https://{host}:{PANEL_PORT}{self.path}"
        self.send_response(301)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    do_GET = _redirect
    do_HEAD = _redirect

    def log_message(self, fmt, *args):  # без шума в журнале
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    try:
        with Server((BIND, PORT), Handler) as httpd:
            print(f"http redirect on {BIND}:{PORT} -> https://...:{PANEL_PORT}", flush=True)
            httpd.serve_forever()
    except OSError as exc:
        print(f"cannot bind {BIND}:{PORT}: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
