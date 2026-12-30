"""
Symmetric authenticated encryption with a password.
The key is derived with argon2id (RFC 9106) and the
data is encrypted with AES-256-GCM.
"""

import os
from getpass import getpass

from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bup.config import ENCRYPTED_CONFIG_MAGIC as _MAGIC


_NONCE = b'bup config!'


def _kdf(salt):
    # RFC 9106 "uniformly safe option"
    return Argon2id(
        salt=salt,
        length=32,
        iterations=1,
        lanes=4,
        memory_cost=2**21,
    )


def _getpass():
    password = os.environb.get(b'BUP_CONFIG_PASSWORD')
    if password:
        return password
    return getpass().encode('utf-8')

def encrypt_config(data: bytes) -> bytes:
    password = _getpass()
    salt = os.urandom(16)
    key = _kdf(salt).derive(password)
    start = _MAGIC + salt
    aesgcm = AESGCM(key)
    return start + aesgcm.encrypt(_NONCE, data, start)


def decrypt_config(ct: bytes) -> bytes:
    password = _getpass()
    hdrlen = len(_MAGIC) + 16
    start = ct[:hdrlen]
    if not start.startswith(_MAGIC):
        raise ValueError("not an encrypted config")
    if len(start) != hdrlen:
        raise ValueError("truncated encrypted config")
    salt = start[len(_MAGIC):]
    key = _kdf(salt).derive(password)
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(_NONCE, ct[hdrlen:], start)
