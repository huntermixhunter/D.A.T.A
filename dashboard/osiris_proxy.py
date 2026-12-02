"""Loopback pass-through that lets the dashboard embed Osiris in a page.

Osiris (https://osirisai.live, a live map of public camera feeds) sends
`X-Frame-Options: SAMEORIGIN`, so the browser refuses to show it inside the
dashboard's iframe. This module runs a tiny HTTP server on 127.0.0.1 that
forwards every request to osirisai.live and drops the headers that block
framing. The site is a Next.js app that loads `/_next/...` assets and calls a
dozen relative `/api/...` endpoints, so it is mounted at the ROOT of its own
port rather than under a sub-path of the bridge.

Safety:
  * Binds to loopback only. Nothing on the network can reach it.
  * The upstream host is fixed. A request can never be steered to another
    host, so this is not an open proxy.
  * Request bodies are capped, and nothing is cached or written to disk.

The dashboard frames it at http://osiris.localhost:<port>/. Browsers resolve
every *.localhost name to the loopback address, and the distinct host name
keeps Osiris's cookies out of the dashboard's own localhost cookie jar.

Run standalone for testing:
    python osiris_proxy.py [--port 7792]
"""

from __future__ import annotations

import argparse
import http.client
import logging
import re
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("osiris_proxy")

UPSTREAM_HOST = "osirisai.live"
UPSTREAM_ORIGIN = f"https://{UPSTREAM_HOST}"
DEFAULT_PORT = 7792  # the dashboard page frames this exact port
BIND_HOST = "127.0.0.1"
MAX_BODY = 2 * 1024 * 1024
UPSTREAM_TIMEOUT = 30
CHUNK = 64 * 1024

# Response headers never passed back: framing blockers, transport-level
# headers this server recomputes, and Cloudflare reporting noise.
DROP_RESPONSE = {
    "x-frame-options", "strict-transport-security", "report-to", "nel",
    "alt-svc", "connection", "keep-alive", "transfer-encoding",
    "content-length", "server", "cf-ray", "cf-cache-status",
    "proxy-authenticate", "upgrade", "trailer", "te", "date",
}
# Request headers never forwarded upstream.
DROP_REQUEST = {
    "host", "connection", "keep-alive", "proxy-connection", "upgrade",
    "te", "trailer", "transfer-encoding", "content-length",
    "accept-encoding", "origin", "referer",
}

_ssl_ctx = ssl.create_default_context()
_server: "_Server | None" = None
_lock = threading.Lock()


def _strip_frame_ancestors(csp: str) -> str:
    parts = [p.strip() for p in csp.split(";")]
    kept = [p for p in parts if p and not p.lower().startswith("frame-ancestors")]
    return "; ".join(kept)


def _rewrite_cookie(value: str) -> str:
    # Drop Domain= so the browser files the cookie under osiris.localhost.
    return re.sub(r";\s*domain=[^;]*", "", value, flags=re.IGNORECASE)


class _Server(ThreadingHTTPServer):
    """Exclusive bind. Python's HTTP servers set SO_REUSEADDR, which on Windows
    lets a second process bind a port that is already in use; then two relays
    would share the port. Refuse instead, so start() reports the port as taken."""
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OsirisProxy"
    sys_version = ""

    def log_message(self, fmt, *args):  # keep the bridge log quiet
        log.debug("osiris %s - %s", self.address_string(), fmt % args)

    def _local_origin(self) -> str:
        host = self.headers.get("Host") or f"osiris.localhost:{self.server.server_port}"
        return f"http://{host}"

    def _proxy(self):
        if not self.path.startswith("/"):
            self.send_error(400, "Bad request target")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        body = self.rfile.read(length) if length else None

        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP_REQUEST}
        headers["Host"] = UPSTREAM_HOST
        # Bodies are relayed byte for byte, never rewritten: Next.js embeds its
        # server-component stream in the HTML with length prefixes, and any
        # edit to the page corrupts it (React error #412, blank map).
        if self.headers.get("Accept-Encoding"):
            headers["Accept-Encoding"] = self.headers["Accept-Encoding"]
        local = self._local_origin()
        for name in ("Origin", "Referer"):
            val = self.headers.get(name)
            if val:
                headers[name] = val.replace(local, UPSTREAM_ORIGIN)

        conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=UPSTREAM_TIMEOUT, context=_ssl_ctx)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception as e:
            conn.close()
            log.warning("osiris upstream error: %s", e)
            self.send_error(502, "Osiris is unreachable right now")
            return

        try:
            self._relay(resp, local)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # the iframe navigated away or a stream was closed
        finally:
            conn.close()

    def _relay(self, resp, local: str):
        out_headers = []
        for name, value in resp.getheaders():
            low = name.lower()
            if low in DROP_RESPONSE:
                continue
            if low == "content-security-policy":
                value = _strip_frame_ancestors(value)
                if not value:
                    continue
            elif low == "location":
                value = value.replace(UPSTREAM_ORIGIN, local)
            elif low == "set-cookie":
                value = _rewrite_cookie(value)
            out_headers.append((name, value))

        self.send_response(resp.status, resp.reason)
        for n, v in out_headers:
            self.send_header(n, v)
        upstream_len = resp.getheader("Content-Length")
        no_body = self.command == "HEAD" or resp.status in (204, 304) or 100 <= resp.status < 200
        if no_body:
            if upstream_len:
                self.send_header("Content-Length", upstream_len)
            self.end_headers()
            return
        if upstream_len and resp.getheader("Transfer-Encoding") is None:
            self.send_header("Content-Length", upstream_len)
            self.end_headers()
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
            return
        # Unknown length (event streams, chunked API replies): stream through
        # as chunked so Server-Sent Events arrive as they happen.
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while True:
            chunk = resp.read1(CHUNK) if hasattr(resp, "read1") else resp.read(CHUNK)
            if not chunk:
                break
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    do_GET = _proxy
    do_POST = _proxy
    do_HEAD = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy

    def do_OPTIONS(self):
        self._proxy()


def start(port: int = DEFAULT_PORT) -> bool:
    """Start the proxy on a daemon thread. Safe to call more than once.

    Returns False (and logs) when the port is already taken, for example by a
    standalone copy that is already running, so the bridge never fails to boot
    because of this optional page.
    """
    global _server
    with _lock:
        if _server is not None:
            return True
        try:
            srv = _Server((BIND_HOST, port), _Handler)
        except OSError as e:
            log.warning("Osiris proxy not started on %s:%s (%s)", BIND_HOST, port, e)
            return False
        _server = srv
    threading.Thread(target=srv.serve_forever, daemon=True, name="osiris-proxy").start()
    log.info("Osiris proxy online at http://osiris.localhost:%s/", port)
    return True


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    srv = _Server((BIND_HOST, args.port), _Handler)
    print(f"Osiris proxy online at http://osiris.localhost:{args.port}/")
    srv.serve_forever()
