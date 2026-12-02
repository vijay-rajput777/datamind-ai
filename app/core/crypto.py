"""Encryption of stored credentials (Fernet, with key rotation)."""

import json
import uuid

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class VaultError(Exception):
    pass


class SecretVault:
    """Encrypts small JSON payloads. The record id is sealed inside the ciphertext so a
    ciphertext copied onto another row fails to decrypt (no row-swapping)."""

    def __init__(self, keys: str) -> None:
        fernets = [Fernet(k.strip().encode()) for k in keys.split(",") if k.strip()]
        self._f = MultiFernet(fernets)  # first key encrypts, all keys decrypt

    def encrypt(self, record_id: uuid.UUID, payload: dict) -> bytes:
        return self._f.encrypt(json.dumps({"rid": str(record_id), **payload}).encode())

    def decrypt(self, record_id: uuid.UUID, token: bytes) -> dict:
        try:
            data = json.loads(self._f.decrypt(bytes(token)))
        except (InvalidToken, ValueError):
            raise VaultError("Unable to decrypt stored credentials") from None
        if data.pop("rid", None) != str(record_id):
            raise VaultError("Stored credentials do not belong to this record")
        return data

    def rotate(self, token: bytes) -> bytes:
        """Re-encrypt under the newest key."""
        return self._f.rotate(bytes(token))
