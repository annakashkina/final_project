"""Write-only encryption for CodeProbe's JSONL records. No private keys here."""

import base64
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def public_key(encoded):
    """Only accept canonical, base64-encoded RSA SubjectPublicKeyInfo."""
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 1024:
        raise ValueError("invalid public key")
    try:
        key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise ValueError("invalid public key") from exc
    if (not isinstance(key, rsa.RSAPublicKey) or key.key_size not in (2048, 3072, 4096)
            or key.public_numbers().e != 65537):
        raise ValueError("unsupported public key")
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if _b64(der) != encoded:
        raise ValueError("noncanonical public key")
    return key


def seal(key, uid, kind, record):
    """Wrap a fresh AES key for each record. Bind the payload to its owner and file."""
    secret = AESGCM.generate_key(bit_length=256)
    iv = os.urandom(12)
    aad = f"codeprobe:v1:{uid}:{kind}".encode()
    payload = json.dumps(record, separators=(",", ":"), allow_nan=False).encode()
    ciphertext = AESGCM(secret).encrypt(iv, payload, aad)
    wrapped = key.encrypt(secret, padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return {"v": 1, "key": _b64(wrapped), "iv": _b64(iv), "ciphertext": _b64(ciphertext)}


@contextmanager
def atomic_write(path):
    """Replace a file only after its new contents are complete."""
    with tempfile.NamedTemporaryFile(mode="w", dir=Path(path).parent, delete=False) as out:
        try:
            yield out
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def migrate(source, target, key, uid, kind):
    """Convert a legacy file under the caller's lock, preserving its retention age."""
    if not source.exists():
        return
    if target.exists():
        # Never overwrite either file if migration was interrupted during unlink.
        raise ValueError("both legacy and encrypted files exist")
    stat = source.stat()
    with source.open() as old, atomic_write(target) as new:
        for line in old:
            if line.strip():
                new.write(json.dumps(seal(key, uid, kind, json.loads(line))) + "\n")
        new.flush()
        os.utime(new.name, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    source.unlink()


def append(path, key, uid, kind, record):
    line = json.dumps(seal(key, uid, kind, record)) + "\n"
    with path.open("a") as out:
        out.write(line)


def read(path):
    if not path.exists():
        return []
    with path.open() as data:
        rows = [json.loads(line) for line in data]
    if any(not isinstance(row, dict) or row.keys() != {"v", "key", "iv", "ciphertext"}
           or row["v"] != 1 for row in rows):
        raise ValueError("invalid encrypted record")
    return rows
