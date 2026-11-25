"""Encryption at rest for chat text, group names, file names and file contents.

AES-256-GCM. Every value gets its own key, derived with HKDF-SHA256 from the
master key and a *context* (``conv:<id>`` for text in a conversation,
``file:<id>`` for an attachment's bytes). The context is also the GCM
associated data, so ciphertext copied into another conversation or onto
another file fails to decrypt instead of showing up somewhere it does not
belong.

Text format (what the database CHECK constraints look for)::

    enc1.<keyId>.<base64url nonce>.<base64url ciphertext+tag>

File format::

    b"PVCF1" | len(keyId) (1 byte) | keyId | nonce (12) | ciphertext+tag

Attachments are capped at a few megabytes (CHAT_MAX_UPLOAD_MB), so a file is
sealed in one piece; GCM's tag detects truncation and tampering.

Keys come from CHAT_ENCRYPTION_KEYS: ``keyId:base64key`` pairs, comma-separated,
newest first. New data is always written with the first key; any listed key
can read. Rotation: put the new key first, restart, run
``scripts/chat-reencrypt.py``, then drop the old key.

    uv run python -m app.services.chat.crypto generate-key
"""

from __future__ import annotations

import base64
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import settings

TEXT_PREFIX = "enc1"
FILE_MAGIC = b"PVCF1"
NONCE_BYTES = 12
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_HKDF_INFO_PREFIX = b"pvc-chat/v1/"


class ChatCryptoError(Exception):
    """Base class for everything this module raises."""


class KeysNotConfigured(ChatCryptoError):
    """CHAT_ENCRYPTION_KEYS is empty or malformed."""


class DecryptionFailed(ChatCryptoError):
    """Wrong or missing key, tampered data, or data from another context."""


@dataclass(frozen=True)
class Keyring:
    primary_id: str
    keys: dict[str, bytes]

    @property
    def primary(self) -> bytes:
        return self.keys[self.primary_id]


def parse_keys(raw: str) -> Keyring:
    entries = [part.strip() for part in (raw or "").split(",") if part.strip()]
    if not entries:
        raise KeysNotConfigured(
            "CHAT_ENCRYPTION_KEYS is not set. Generate a key with "
            "`uv run python -m app.services.chat.crypto generate-key`."
        )
    keys: dict[str, bytes] = {}
    primary_id = ""
    for entry in entries:
        key_id, sep, encoded = entry.partition(":")
        if not sep or not _KEY_ID_RE.match(key_id):
            raise KeysNotConfigured(
                "CHAT_ENCRYPTION_KEYS entries must look like keyId:base64key"
            )
        try:
            key = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise KeysNotConfigured(f"Chat key {key_id!r} is not valid base64") from None
        if len(key) != 32:
            raise KeysNotConfigured(f"Chat key {key_id!r} must be 32 bytes (AES-256)")
        if key_id in keys:
            raise KeysNotConfigured(f"Chat key id {key_id!r} is listed twice")
        keys[key_id] = key
        primary_id = primary_id or key_id
    return Keyring(primary_id=primary_id, keys=keys)


@lru_cache(maxsize=1)
def keyring() -> Keyring:
    """The configured keys. Cached; tests reset with ``keyring.cache_clear()``."""
    return parse_keys(settings.chat_encryption_keys)


def is_configured() -> bool:
    try:
        keyring()
    except KeysNotConfigured:
        return False
    return True


def _derive(master: bytes, context: str) -> AESGCM:
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HKDF_INFO_PREFIX + context.encode(),
    ).derive(master)
    return AESGCM(key)


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def conversation_context(conversation_id: str) -> str:
    return f"conv:{conversation_id}"


def file_context(attachment_id: str) -> str:
    return f"file:{attachment_id}"


def encrypt_text(plaintext: str, context: str) -> str:
    ring = keyring()
    nonce = os.urandom(NONCE_BYTES)
    sealed = _derive(ring.primary, context).encrypt(
        nonce, plaintext.encode("utf-8"), context.encode()
    )
    return f"{TEXT_PREFIX}.{ring.primary_id}.{_b64e(nonce)}.{_b64e(sealed)}"


def text_key_id(value: str) -> str | None:
    parts = value.split(".")
    return parts[1] if len(parts) == 4 and parts[0] == TEXT_PREFIX else None


def decrypt_text(value: str, context: str) -> str:
    parts = value.split(".")
    if len(parts) != 4 or parts[0] != TEXT_PREFIX:
        raise DecryptionFailed("Not an encrypted chat value")
    _, key_id, nonce_b64, sealed_b64 = parts
    master = keyring().keys.get(key_id)
    if master is None:
        raise DecryptionFailed(f"Chat key {key_id!r} is not configured")
    try:
        plain = _derive(master, context).decrypt(
            _b64d(nonce_b64), _b64d(sealed_b64), context.encode()
        )
    except (InvalidTag, ValueError):
        raise DecryptionFailed("Chat value could not be decrypted") from None
    return plain.decode("utf-8")


def encrypt_bytes(data: bytes, context: str) -> bytes:
    ring = keyring()
    key_id = ring.primary_id.encode()
    nonce = os.urandom(NONCE_BYTES)
    sealed = _derive(ring.primary, context).encrypt(nonce, data, context.encode())
    return FILE_MAGIC + bytes([len(key_id)]) + key_id + nonce + sealed


def bytes_key_id(blob: bytes) -> str | None:
    if not blob.startswith(FILE_MAGIC) or len(blob) < len(FILE_MAGIC) + 1:
        return None
    n = blob[len(FILE_MAGIC)]
    return blob[len(FILE_MAGIC) + 1 : len(FILE_MAGIC) + 1 + n].decode(errors="replace")


def decrypt_bytes(blob: bytes, context: str) -> bytes:
    key_id = bytes_key_id(blob)
    if key_id is None:
        raise DecryptionFailed("Not an encrypted chat file")
    start = len(FILE_MAGIC) + 1 + len(key_id.encode())
    nonce, sealed = blob[start : start + NONCE_BYTES], blob[start + NONCE_BYTES :]
    master = keyring().keys.get(key_id)
    if master is None:
        raise DecryptionFailed(f"Chat key {key_id!r} is not configured")
    try:
        return _derive(master, context).decrypt(nonce, sealed, context.encode())
    except (InvalidTag, ValueError):
        raise DecryptionFailed("Chat file could not be decrypted") from None


def generate_key() -> str:
    key_id = "k" + datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"{key_id}:{base64.b64encode(os.urandom(32)).decode()}"


if __name__ == "__main__":  # pragma: no cover - CLI
    if sys.argv[1:] == ["generate-key"]:
        print(generate_key())
    else:
        print("usage: python -m app.services.chat.crypto generate-key")
        sys.exit(2)
