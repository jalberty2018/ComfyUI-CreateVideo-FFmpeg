"""Session-only AES-GCM storage. Neither plaintext nor keys are written to disk."""
from __future__ import annotations

import atexit
import io
import secrets
import threading
import time
from pathlib import Path

PREFIX = "lsvideo/"
MAX_BYTES = 1024 * 1024 * 1024
OUTPUT_TTL = 3600


class EncryptedStore:
    def __init__(self, root):
        self.root = Path(root) / secrets.token_hex(16)
        self.root.mkdir(parents=True, mode=0o700)
        self.entries = {}
        self.lock = threading.RLock()

    def put(self, data, mime="video/mp4", *, output=False):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if len(data) > MAX_BYTES:
            raise ValueError("Encrypted video exceeds the 1 GiB limit")
        token = secrets.token_hex(32)
        key, nonce = AESGCM.generate_key(bit_length=256), secrets.token_bytes(12)
        encrypted = nonce + AESGCM(key).encrypt(nonce, data, token.encode())
        with self.lock:
            path = self.root / (token + ".enc")
            created = False
            try:
                with path.open("xb") as stream:
                    created = True
                    stream.write(encrypted)
                self.entries[token] = (key, mime, time.monotonic() + OUTPUT_TTL if output else None)
            except BaseException:
                if created:
                    path.unlink(missing_ok=True)
                raise
        return PREFIX + token

    def _token(self, name):
        if not isinstance(name, str) or not name.startswith(PREFIX):
            raise ValueError("Expected an encrypted video identifier")
        token = name[len(PREFIX):]
        if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
            raise ValueError("Invalid encrypted video identifier")
        return token

    def check(self, name):
        token = self._token(name)
        with self.lock:
            entry = self.entries.get(token)
            if entry is not None and entry[2] is not None and entry[2] <= time.monotonic():
                self.delete(name)
                entry = None
            if entry is None or not (self.root / (token + ".enc")).is_file():
                raise ValueError("Encrypted video expired or session restarted; generate it again")
            return token, entry

    def read(self, name):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        with self.lock:
            token, (key, mime, _) = self.check(name)
            data = (self.root / (token + ".enc")).read_bytes()
            return AESGCM(key).decrypt(data[:12], data[12:], token.encode()), mime

    def source(self, name):
        return io.BytesIO(self.read(name)[0])

    def delete(self, name, *, output_only=False):
        token = self._token(name)
        with self.lock:
            entry = self.entries.get(token)
            if output_only and (entry is None or entry[2] is None):
                raise ValueError("Only generated outputs can be acknowledged")
            # Drop the key even when filesystem cleanup fails.
            self.entries.pop(token, None)
            (self.root / (token + ".enc")).unlink(missing_ok=True)

    def expire(self):
        with self.lock:
            for token, entry in list(self.entries.items()):
                if entry[2] is not None and entry[2] <= time.monotonic():
                    self.delete(PREFIX + token)

    def close(self):
        with self.lock:
            for token in list(self.entries):
                try:
                    self.delete(PREFIX + token)
                except OSError:
                    pass
            try:
                self.root.rmdir()
            except OSError:
                pass


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            import folder_paths
            _store = EncryptedStore(Path(folder_paths.get_temp_directory()) / "ls-video-encrypted")
            atexit.register(_store.close)
        return _store
