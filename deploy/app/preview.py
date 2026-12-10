"""Try the hosted app on this Mac with the made-up demo ledger: no keys, no Supabase, nothing real, nothing sent.

  .venv/bin/python deploy/app/preview.py [--port 8913]
  then open http://localhost:8913/ and sign in with the password this prints (it only opens this preview).

It runs the real hosted front (app/hosted.py): the password door with its count of sign-in tries, a working copy
per request, and each change stored as a new encrypted version. Only the storage is different: a temporary folder
on this Mac instead of the bucket (the count is kept there too, beside the versions). Nothing in front of the
preview says where a visitor comes from, so here everybody shares one count. Questions to the chat model are not
answered here unless this Mac's own settings allow it; the tests use the same set-up.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import hosted                              # noqa: E402
from tools.lib import vault as vaultlib             # noqa: E402
from app import door                               # noqa: E402

PASSWORD = "preview-only-password"


def demo_vault(tmp: Path) -> vaultlib.Vault:
    """A vault in `tmp` holding version 1: the synthetic demo ledger the tests and evals use."""
    data = tmp / "demo-data"
    data.mkdir(parents=True)
    done = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "seed_demo.py"), f"--db={data / 'ledger.db'}"],
                          capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    if done.returncode != 0 or not (data / "ledger.db").is_file():
        raise SystemExit(f"the demo ledger could not be made: {done.stderr[-300:]}")
    v = vaultlib.Vault(vaultlib.DirStorage(tmp / "storage"), vaultlib.read_key(vaultlib.new_key()), "demo")
    v.store(1, vaultlib.pack(data))
    return v


def make(tmp: Path, password: str = PASSWORD, **kw) -> hosted.Hosted:
    hosted.prepare(tmp / "run")
    return hosted.Hosted(hosted.Working(demo_vault(tmp), tmp / "work"), door.hash_password(password), door.new_key(),
                         secure=False, **kw)


def serve(front: hosted.Hosted, port: int) -> ThreadingHTTPServer:
    class Preview(BaseHTTPRequestHandler):
        def do_GET(self):
            front.handle(self, "GET")

        def do_POST(self):
            front.handle(self, "POST")

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Preview)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8913)
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="ia-preview-") as tmp:
        httpd = serve(make(Path(tmp)), a.port)
        print(f"demo ledger at http://localhost:{a.port}/   password: {PASSWORD}   (Ctrl-C stops it)", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
