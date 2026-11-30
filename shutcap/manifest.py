"""
The signed install manifest: which files Locked mode may copy into Program Files.

The premium build lists every file it made, with its SHA-256, in `install-manifest.json`, and
signs that file (`install-manifest.sig`, RSA-2048, PKCS#1 v1.5, SHA-256). Activation copies
only the listed files, and checks each copy's hash. The folder they come from is writable by
the user, so the trust root is the public key below, which is in the code, not in that folder.

Signing needs the private key, which never leaves the build PC (see the premium repo).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Tuple

MANIFEST = "install-manifest.json"
SIGNATURE = "install-manifest.sig"

# RSA public key (n, e) of the ShutCap build. The private key is not in any repo.
# Made by tools/manifest_key.py in the premium repo.
PUBLIC_KEY: Tuple[int, int] = (int(
    "c09507679afea1e5391dff6ad3078da7d9e011bb10d79df0680e42412b03c50e2b46edf61e0302cd685908dd"
    "f9fae4bc1a5be9146a69da19363b4455e4b161a22358d812b5366d5de4ce798f41e89ffd4ccde7d412eb6937"
    "266c28b169cbe94e2964cf1e0e63c621940b351f505e4eb4113481fdb00ac183f0187f082a31d8e6bb2c5a3c"
    "eb53f5a0628a099c5e567fe206f43d2cf39356b4e5b7184e83217279eec8bfefff7ea305a680b29c2512a6b7"
    "073d7f624f34edc087d28d8bd3e4b7ff09bc1d6a1f9746506d69134180a5d65514984943e6210fef4fd62eb0"
    "3271c23092db0f3b6c385cda1e01b05eb1b8b73888b7d39d3abb8a38ce58cb8f1cdd9941", 16), 65537)

_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")  # DER prefix for SHA-256
_MAX_MANIFEST = 4 * 1024 * 1024


class ManifestError(Exception):
    """The manifest is missing, badly signed, or does not match the files."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- RSA PKCS#1 v1.5 with SHA-256 --------------------------------------------------------

def _encoded(data: bytes, k: int) -> bytes:
    t = _DIGEST_INFO + hashlib.sha256(data).digest()
    if k < len(t) + 11:
        raise ManifestError("Key too small.")
    return b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def _probable_prime(bits: int) -> int:
    small = (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)
    while True:
        p = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if any(p % q == 0 for q in small):
            continue
        d, r = p - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(40):  # Miller-Rabin
            x = pow(secrets.randbelow(p - 3) + 2, d, p)
            if x in (1, p - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, p)
                if x == p - 1:
                    break
            else:
                break
        else:
            return p


def generate_key(bits: int = 2048) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    """Returns (public (n, e), private (n, d)). Build PC only."""
    e = 65537
    while True:
        p, q = _probable_prime(bits // 2), _probable_prime(bits // 2)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            n = p * q
            return (n, e), (n, pow(e, -1, phi))


def sign(data: bytes, private_key: Tuple[int, int]) -> bytes:
    """private_key = (n, d)."""
    n, d = private_key
    k = (n.bit_length() + 7) // 8
    m = int.from_bytes(_encoded(data, k), "big")
    return pow(m, d, n).to_bytes(k, "big")


def verify(data: bytes, signature: bytes, public_key: Optional[Tuple[int, int]] = None) -> bool:
    n, e = public_key or PUBLIC_KEY
    if n <= 0:
        return False  # no key built in: nothing verifies
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    # Compare the whole encoded block (no parsing), so no padding tricks get through.
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), _encoded(data, k))


# --- The manifest ------------------------------------------------------------------------

def check_path(rel: str) -> None:
    """A manifest path is relative, uses '/', and cannot leave the folder or name a stream."""
    if not rel or rel.startswith("/") or "\\" in rel or ":" in rel or "\x00" in rel:
        raise ManifestError(f"Bad path in the manifest: {rel!r}")
    for part in rel.split("/"):
        if part in ("", ".", "..") or part != part.rstrip(" ."):
            raise ManifestError(f"Bad path in the manifest: {rel!r}")


class Signed(NamedTuple):
    """A verified manifest: its version, its files, and the exact bytes that were checked."""
    version: Optional[str]
    files: Dict[str, str]
    data: bytes
    signature: bytes


def parse_signed(data: bytes, signature: bytes, public_key: Optional[Tuple[int, int]] = None,
                 required: Tuple[str, ...] = ()) -> Signed:
    """Checks the signature first, then the content."""
    if not verify(data, signature, public_key):
        raise ManifestError("The manifest signature is not valid.")
    try:
        doc = json.loads(data.decode("utf-8"))
        files = doc["files"]
        version = doc.get("version")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise ManifestError(f"The manifest cannot be read ({e!r}).") from e
    if not isinstance(files, dict) or not files:
        raise ManifestError("The manifest lists no files.")
    if version is not None and not isinstance(version, str):
        raise ManifestError("Bad version in the manifest.")
    seen = set()
    for rel, digest in files.items():
        check_path(rel)
        if not (isinstance(digest, str) and len(digest) == 64
                and all(c in "0123456789abcdef" for c in digest)):
            raise ManifestError(f"Bad hash in the manifest for {rel!r}.")
        if rel.lower() in seen or rel.lower() in (MANIFEST, SIGNATURE):
            raise ManifestError(f"Duplicate path in the manifest: {rel!r}")
        seen.add(rel.lower())
    for name in required:
        if name not in files:
            raise ManifestError(f"{name} is not in the manifest.")
    return Signed(version, dict(files), data, signature)


def parse(data: bytes, signature: bytes, public_key: Optional[Tuple[int, int]] = None,
          required: Tuple[str, ...] = ()) -> Dict[str, str]:
    """Checks the signature first, then the content. Returns {relative path: sha256}."""
    return parse_signed(data, signature, public_key, required).files


def load_signed(folder: Path, public_key: Optional[Tuple[int, int]] = None,
                required: Tuple[str, ...] = ()) -> Signed:
    """Reads the manifest and its signature from `folder` once, and checks them."""
    try:
        with open(folder / MANIFEST, "rb") as f:
            data = f.read(_MAX_MANIFEST + 1)
        signature = (folder / SIGNATURE).read_bytes()[:4096]
    except OSError as e:
        raise ManifestError(f"The manifest is missing ({e}).") from e
    if len(data) > _MAX_MANIFEST:
        raise ManifestError("The manifest is too large.")
    return parse_signed(data, signature, public_key, required)


def load(folder: Path, public_key: Optional[Tuple[int, int]] = None,
         required: Tuple[str, ...] = ()) -> Dict[str, str]:
    """Reads the manifest and its signature from `folder` once, and checks them."""
    return load_signed(folder, public_key, required).files


def make(folder: Path, version: Optional[str] = None) -> bytes:
    """Lists every file in `folder` (build time). The manifest and signature are left out."""
    files = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and p.name not in (MANIFEST, SIGNATURE):
            rel = p.relative_to(folder).as_posix()
            check_path(rel)
            files[rel] = sha256_file(p)
    return json.dumps({"version": version, "files": files}, indent=1, sort_keys=True).encode("utf-8")
