"""Versioned, password-encrypted portable configuration files."""

import base64
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .storage import validate_configuration

# The legacy magic is authenticated as part of the file header.
MAGIC = b"RDPManagerBackup\0"
VERSION = b"\x02"
SUPPORTED_VERSIONS = (b"\x01", VERSION)
SALT_SIZE = 16
NONCE_SIZE = 12
TAG_SIZE = 16
HEADER_SIZE = len(MAGIC) + len(VERSION) + SALT_SIZE + NONCE_SIZE
MAX_PAYLOAD = 4 * 1024 * 1024
MAX_FILE = HEADER_SIZE + MAX_PAYLOAD + TAG_SIZE
MAX_ENCODED = 4 * ((MAX_FILE + 2) // 3)
MAX_REQUEST = MAX_ENCODED + 16_384


def passphrase_bytes(value, minimum):
    if not isinstance(value, str) or not minimum <= len(value) <= 1024:
        message = "Use a backup passphrase of 12 to 1024 characters." if minimum > 1 else "Enter the backup passphrase."
        raise ValueError(message)
    try:
        return value.encode()
    except UnicodeError:
        raise ValueError("Enter a valid backup passphrase.") from None


def encryption(passphrase, salt):
    # The version fixes the cost. Files cannot choose their own KDF parameters.
    key = hashlib.scrypt(passphrase, salt=salt, n=2**17, r=8, p=1, dklen=32, maxmem=192 * 1024**2)
    return AESGCM(key)


def encode(data, passphrase):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("The saved configuration exceeds the backup size limit.")
    validate_configuration(data)
    salt = os.urandom(SALT_SIZE)
    nonce = os.urandom(NONCE_SIZE)
    header = MAGIC + VERSION + salt + nonce
    return header + encryption(passphrase, salt).encrypt(nonce, payload, header)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate backup field.")
    return result


def decode(encoded, passphrase):
    if not isinstance(encoded, str) or not 0 < len(encoded) <= MAX_ENCODED:
        raise ValueError("Choose a backup file within the upload size limit.")
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError("Invalid backup file.") from None
    if (not HEADER_SIZE + TAG_SIZE < len(content) <= MAX_FILE or not content.startswith(MAGIC)):
        raise ValueError("Invalid backup file.")
    if content[len(MAGIC):len(MAGIC) + 1] not in SUPPORTED_VERSIONS:
        raise ValueError("This backup format version is unsupported.")
    header = content[:HEADER_SIZE]
    salt = header[-(SALT_SIZE + NONCE_SIZE):-NONCE_SIZE]
    nonce = header[-NONCE_SIZE:]
    try:
        payload = encryption(passphrase, salt).decrypt(nonce, content[HEADER_SIZE:], header)
    except InvalidTag:
        raise ValueError("The passphrase is incorrect or the backup file is damaged.") from None
    try:
        data = json.loads(payload.decode(), object_pairs_hook=unique_object)
        # Reject escaped surrogate code points before touching SQLite or encrypting stored secrets.
        json.dumps(data, ensure_ascii=False).encode()
        return validate_configuration(data)
    except (ValueError, RecursionError):
        raise ValueError("The backup contains invalid configuration.") from None
