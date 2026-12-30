"""Run offline on the owner's computer using a downloaded encrypted inbox."""

import argparse
import getpass
import json
from base64 import b64decode
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def read_feedback(key, row):
    if row.get("v") != 1:
        raise ValueError("unknown feedback format")
    secret = key.decrypt(b64decode(row["key"]), padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return json.loads(AESGCM(secret).decrypt(
        b64decode(row["iv"]), b64decode(row["ciphertext"]), b"codeprobe:v1:owner:feedback"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("private_key", type=Path)
    parser.add_argument("inbox", type=Path)
    args = parser.parse_args()
    key = serialization.load_pem_private_key(
        args.private_key.read_bytes(), password=getpass.getpass("Key passphrase: ").encode())
    with args.inbox.open() as data:
        for line in data:
            print(json.dumps(read_feedback(key, json.loads(line))))
