"""The ledger's private copy in the cloud: one encrypted file per version, in a private storage bucket.

What is kept (the "bundle", a fixed list, relative to the folder the ledger is in):
  ledger.db, app_audit.jsonl, conversations/, imports/app_uploads/, job_heartbeat.jsonl
Nothing else in data/ is ever packed: not the other statement files, not backups.
(job_heartbeat.jsonl is the daily job's own record of its last runs: step names, times and counts, no amounts.
The Mac writes it into the bundle so the hosted app can say truthfully when the job last ran.)

How it is kept:
  * The bundle is packed, then encrypted on the machine that writes it (AES-256-GCM, key from VAULT_KEY). Of the
    bundle the storage service only ever holds bytes it cannot read; the version number is bound into the
    encryption, so an old copy cannot be passed off as a newer one.
  * Each version is its own object, `<prefix>/v/<8 digits>`, written with "do not overwrite". Two writers that
    both start from version 12 cannot both write 13: the second is refused and has to start again from 13.
    That is the whole concurrency rule; there is no "latest" pointer to get out of step.
  * A long job (the daily job on the Mac) can put a `lock` object next to the versions. The hosted app does
    not change the ledger while a fresh lock is there. A lock whose time is too old, or too far in the future
    to be a difference between two clocks, was left behind and counts for nobody.
  * The hosted app's count of sign-in tries lies beside the versions (`<prefix>/door/`, written by app/hosted.py):
    numbers, times and keyed hashes of addresses, nothing of the bundle, not encrypted.

This module holds no figures and prints nothing. `Storage` talks to Supabase Storage; `DirStorage` keeps the same
objects in a folder (the preview and the tests use it).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import time
from pathlib import Path

MAGIC = b"IAV1"
FILES = ("ledger.db", "app_audit.jsonl", "job_heartbeat.jsonl")
FOLDERS = ("conversations", "imports/app_uploads")
KEEP_VERSIONS = 30
LOCK_SECONDS = 30 * 60          # a lock older than this was left behind by a job that died
LOCK_SKEW = 5 * 60              # two clocks may differ this much; a lock from further in the future was left behind too
MAX_BUNDLE = 200 * 1024 * 1024


class VaultError(Exception):
    pass


# ---- the key and the encryption

def new_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def read_key(text: str | None) -> bytes:
    try:
        key = base64.urlsafe_b64decode((text or "").strip().encode())
    except (ValueError, TypeError):
        key = b""
    if len(key) != 32:
        raise VaultError("VAULT_KEY is missing or is not a key this program made")
    return key


def _aad(prefix: str, version: int) -> bytes:
    return f"IAV1:{prefix}:{version}".encode()


def seal(key: bytes, prefix: str, version: int, plain: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, plain, _aad(prefix, version))


def unseal(key: bytes, prefix: str, version: int, blob: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if blob[:4] != MAGIC or len(blob) < 32:
        raise VaultError("this is not a ledger bundle")
    try:
        return AESGCM(key).decrypt(blob[4:16], blob[16:], _aad(prefix, version))
    except InvalidTag:
        raise VaultError("the bundle could not be opened: wrong key, or the file was changed or renamed") from None


# ---- the bundle: a folder <-> bytes

def members(folder: Path) -> list[str]:
    """The files that belong to the bundle, as paths relative to `folder`, sorted."""
    out = [f for f in FILES if (folder / f).is_file()]
    for d in FOLDERS:
        base = folder / d
        if base.is_dir():
            out += [p.relative_to(folder).as_posix() for p in sorted(base.rglob("*")) if p.is_file() and not p.is_symlink()]
    return sorted(out)


def manifest(folder: Path) -> dict[str, str]:
    """What is in the bundle right now: {relative path: sha256}. Two equal manifests mean nothing changed.
    The ledger is hashed as it would be packed, so the same ledger gives the same hash on every machine."""
    out = {}
    for rel in members(folder):
        data = _ledger_bytes(folder / rel) if rel == "ledger.db" else (folder / rel).read_bytes()
        out[rel] = hashlib.sha256(data).hexdigest()
    return out


def merge(base: dict, into: Path, other: Path) -> list[str]:
    """Bring into `into` what `other` changed since `base` (a manifest both started from).

    A file only one side changed is taken from that side. The change log, which both sides only add lines to, gets
    the lines of both. Anything else that both changed differently (the ledger above all) cannot be merged: those
    paths are returned and nothing at all is written."""
    mine, theirs = manifest(into), manifest(other)
    take, drop, log, clash = [], [], False, []
    for rel in sorted(set(base) | set(mine) | set(theirs)):
        b, m, t = base.get(rel), mine.get(rel), theirs.get(rel)
        if t == b or t == m:
            continue
        if m == b:
            (take if t else drop).append(rel)
        elif rel == "app_audit.jsonl" and m and t:
            log = True
        else:
            clash.append(rel)
    if clash:
        return clash
    for rel in take:
        (into / rel).parent.mkdir(parents=True, exist_ok=True)
        data = _ledger_bytes(other / rel) if rel == "ledger.db" else (other / rel).read_bytes()
        tmp = (into / rel).with_name(f".{Path(rel).name}.merge")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, into / rel)
    for rel in drop:
        (into / rel).unlink(missing_ok=True)
    if log:                                           # the other side's lines that are not here yet, in their order
        have = (into / "app_audit.jsonl").read_bytes()
        seen = set(have.splitlines())
        more = [ln for ln in (other / "app_audit.jsonl").read_bytes().splitlines() if ln not in seen]
        if more:
            with open(into / "app_audit.jsonl", "ab") as f:
                f.write((b"" if have.endswith(b"\n") or not have else b"\n") + b"\n".join(more) + b"\n")
    return []


def _ledger_bytes(path: Path) -> bytes:
    """A consistent copy of the ledger, also while a tool has it open."""
    tmp = path.with_name(f".{path.name}.pack-{os.getpid()}-{os.urandom(3).hex()}")
    try:
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return tmp.read_bytes()
    except sqlite3.Error as e:
        raise VaultError(f"the ledger could not be read ({type(e).__name__}): a tool may be writing to it, or was "
                         "interrupted while it did") from None
    finally:
        tmp.unlink(missing_ok=True)


def pack(folder: Path) -> bytes:
    if not (folder / "ledger.db").is_file():
        raise VaultError(f"no ledger in {folder}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tar:
        for rel in members(folder):
            data = _ledger_bytes(folder / rel) if rel == "ledger.db" else (folder / rel).read_bytes()
            info = tarfile.TarInfo(rel)
            info.size, info.mode, info.mtime = len(data), 0o600, int((folder / rel).stat().st_mtime)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _allowed(name: str) -> bool:
    parts = name.split("/")
    if name.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\\" in name or "\x00" in name:
        return False
    return name in FILES or any(name.startswith(d + "/") for d in FOLDERS)


def unpack(data: bytes, folder: Path) -> list[str]:
    """Write the bundle's files into `folder` (made if needed). Only plain files on the fixed list are taken."""
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    done = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar:
            if not m.isfile() or not _allowed(m.name):
                raise VaultError(f"the bundle holds something that does not belong in it: {m.name[:80]}")
            target = folder / m.name
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(tar.extractfile(m), f)
            os.utime(target, (m.mtime, m.mtime))
            done.append(m.name)
    if "ledger.db" not in done:
        raise VaultError("the bundle holds no ledger")
    return done


# ---- where the objects are

class DirStorage:
    """The same objects in a folder on this machine. For the preview and the tests."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def ensure(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)

    def put(self, path: str, data: bytes) -> bool:
        target = self.folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True

    def get(self, path: str) -> bytes | None:
        target = self.folder / path
        return target.read_bytes() if target.is_file() else None

    def names(self, folder: str) -> list[str]:
        base = self.folder / folder
        return sorted(p.name for p in base.iterdir() if p.is_file()) if base.is_dir() else []

    def delete(self, paths: list[str]) -> None:
        for p in paths:
            (self.folder / p).unlink(missing_ok=True)


class Storage:
    """A private bucket in Supabase Storage, reached with the project's secret key."""

    def __init__(self, url: str, key: str, bucket: str, http=None):
        if not (url or "").startswith("https://"):
            raise VaultError("SUPABASE_URL must start with https://")
        if not key or key.startswith("sb_publishable_"):
            raise VaultError("the storage needs the project's secret key, not the public one")
        self.base, self.key, self.bucket = url.rstrip("/") + "/storage/v1", key, bucket
        self.http = http

    def _call(self, method: str, path: str, *, data: bytes | None = None, body=None, headers: dict | None = None):
        import requests
        h = {"Authorization": f"Bearer {self.key}", "apikey": self.key, **(headers or {})}
        send = self.http or requests.request
        try:
            return send(method, self.base + path, headers=h, data=data, json=body, timeout=60)
        except requests.RequestException as e:
            raise VaultError(f"the storage could not be reached ({type(e).__name__})") from None

    @staticmethod
    def _says(r, *words: str) -> bool:
        text = (r.text or "")[:400].lower()
        return any(w in text for w in words)

    def ensure(self) -> None:
        """Make the bucket if it is not there, private, and check that it is private."""
        r = self._call("GET", f"/bucket/{self.bucket}")
        if r.status_code == 200:
            if r.json().get("public"):
                raise VaultError(f"the bucket {self.bucket} is public; this program only uses a private one")
            return
        r = self._call("POST", "/bucket", body={"id": self.bucket, "name": self.bucket, "public": False})
        if r.status_code not in (200, 201) and not self._says(r, "already exists", "duplicate"):
            raise VaultError(f"the bucket could not be made (HTTP {r.status_code})")

    def put(self, path: str, data: bytes) -> bool:
        """Write a new object. False when one with that name is already there; never overwrites."""
        r = self._call("POST", f"/object/{self.bucket}/{path}", data=data,
                       headers={"Content-Type": "application/octet-stream", "x-upsert": "false", "Cache-Control": "no-store"})
        if r.status_code in (200, 201):
            return True
        if r.status_code == 409 or self._says(r, "duplicate", "already exists"):
            return False
        raise VaultError(f"the storage refused the upload (HTTP {r.status_code})")

    def get(self, path: str) -> bytes | None:
        r = self._call("GET", f"/object/{self.bucket}/{path}")
        if r.status_code == 200:
            return r.content
        if r.status_code == 404 or self._says(r, "not_found", "not found", "nosuchkey"):
            return None
        raise VaultError(f"the storage refused the download (HTTP {r.status_code})")

    def names(self, folder: str) -> list[str]:
        out, offset = [], 0
        while True:
            r = self._call("POST", f"/object/list/{self.bucket}",
                           body={"prefix": folder, "limit": 1000, "offset": offset, "sortBy": {"column": "name", "order": "asc"}})
            if r.status_code != 200:
                raise VaultError(f"the storage could not be listed (HTTP {r.status_code})")
            got = [o["name"] for o in r.json() if o.get("id")]            # folders come back without an id
            out += got
            if len(r.json()) < 1000:
                return sorted(out)
            offset += 1000

    def newest(self, folder: str) -> str | None:
        r = self._call("POST", f"/object/list/{self.bucket}",
                       body={"prefix": folder, "limit": 5, "offset": 0, "sortBy": {"column": "name", "order": "desc"}})
        if r.status_code != 200:
            raise VaultError(f"the storage could not be listed (HTTP {r.status_code})")
        got = [o["name"] for o in r.json() if o.get("id")]
        return max(got) if got else None

    def delete(self, paths: list[str]) -> None:
        if paths:
            r = self._call("DELETE", f"/object/{self.bucket}", body={"prefixes": paths})
            if r.status_code not in (200, 204):
                raise VaultError(f"the storage could not delete (HTTP {r.status_code})")


# ---- versions

class Vault:
    def __init__(self, storage, key: bytes, prefix: str):
        if not prefix or not all(c.isalnum() or c in "-_" for c in prefix):
            raise VaultError("the vault's name may hold letters, digits, - and _ only")
        self.storage, self.key, self.prefix = storage, key, prefix

    def _name(self, version: int) -> str:
        return f"{self.prefix}/v/{version:08d}"

    def latest(self) -> int | None:
        folder = f"{self.prefix}/v"
        name = self.storage.newest(folder) if hasattr(self.storage, "newest") else (self.storage.names(folder) or [None])[-1]
        return int(name) if name and name.isdigit() else None

    def versions(self) -> list[int]:
        return [int(n) for n in self.storage.names(f"{self.prefix}/v") if n.isdigit()]

    def fetch(self, version: int) -> bytes:
        blob = self.storage.get(self._name(version))
        if blob is None:
            raise VaultError(f"version {version} is not in the vault")
        return unseal(self.key, self.prefix, version, blob)

    def store(self, version: int, plain: bytes) -> bool:
        """Write `plain` as this version. False when that version already exists (someone else wrote first)."""
        if len(plain) > MAX_BUNDLE:
            raise VaultError("the bundle is larger than this program sends")
        return self.storage.put(self._name(version), seal(self.key, self.prefix, version, plain))

    def prune(self, keep: int = KEEP_VERSIONS) -> int:
        old = self.versions()[:-keep] if keep > 0 else []
        self.storage.delete([self._name(v) for v in old])
        return len(old)

    # the lock a long job holds
    def lock_info(self, now: float | None = None) -> dict | None:
        """Who holds the lock, as {"holder", "at"}, or None when nobody does.

        The lock carries the time on the clock of the machine that took it. It counts from that time until
        LOCK_SECONDS later, and a little before it (LOCK_SKEW: the clock that asks may be somewhat behind). Outside
        that it was left behind, by a job that died or by a clock that was wrong when it was taken, and does not
        count: a time far in the future would otherwise hold the lock until that day came."""
        now = time.time() if now is None else now           # 0.0 is a time too
        raw = self.storage.get(f"{self.prefix}/lock")
        if raw is None:
            return None
        try:
            info = json.loads(raw)
            at = float(info["at"])
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):   # nested too deep to read is no lock either
            return None
        if not -LOCK_SKEW <= now - at < LOCK_SECONDS:       # also not for a time that is no number (nan, infinity)
            return None
        return {"holder": str(info.get("holder") or "someone")[:80], "at": at}

    def lock(self, holder: str, now: float | None = None) -> bool:
        """Take the lock. False when someone holds it; one that was left behind (lock_info) is taken over."""
        now = time.time() if now is None else now
        path = f"{self.prefix}/lock"
        body = json.dumps({"holder": holder, "at": now}).encode()
        if self.storage.put(path, body):
            return True
        if self.lock_info(now) is not None:
            return False
        self.storage.delete([path])                    # left behind: take it over
        return self.storage.put(path, body)

    def unlock(self) -> None:
        self.storage.delete([f"{self.prefix}/lock"])


def from_settings(s: dict, http=None) -> Vault:
    """The vault the settings point to. Raises VaultError naming what is missing; never shows a value."""
    url = s.get("SUPABASE_URL")
    key = s.get("SUPABASE_SECRET_KEY") or s.get("SUPABASE_SERVICE_ROLE_KEY")
    missing = [n for n, v in (("SUPABASE_URL", url), ("SUPABASE_SECRET_KEY", key), ("VAULT_KEY", s.get("VAULT_KEY"))) if not v]
    if missing:
        raise VaultError("not set: " + ", ".join(missing))
    storage = Storage(url, key, s.get("VAULT_BUCKET") or "investeragent", http)
    return Vault(storage, read_key(s.get("VAULT_KEY")), s.get("VAULT_NAME") or "ledger")
