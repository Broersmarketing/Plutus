"""The Plutus app as one Vercel function. Every address of the site comes here (vercel.json).

It is app/hosted.py with the server's settings: a password door in front, and behind it the same screens and
tools as on the Mac, working on the newest version of the ledger in the vault (decrypted here, in memory and in
this function's own temporary folder, never stored readable anywhere). See deploy/app/README.md.
"""
from __future__ import annotations

import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PLUTUS_HOSTED", "1")          # read by app/server.py chat_off: here no model but Claude can answer

from app import hosted                                  # noqa: E402
from tools.lib import vault as vaultlib                 # noqa: E402

_front = None
_problem = None


def front():
    """The hosted app, made once per warm function. A missing setting is reported by name, never by value."""
    global _front, _problem
    if _front is None and _problem is None:
        try:
            _front = hosted.from_env(Path("/tmp/ia"))
        except vaultlib.VaultError as e:
            _problem = str(e)
    return _front


class handler(BaseHTTPRequestHandler):
    def _serve(self, method: str) -> None:
        f = front()
        if f is None:
            body = f"Closed: this app is not set up ({_problem}).".encode()
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        f.handle(self, method)

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def log_message(self, *args):
        pass
