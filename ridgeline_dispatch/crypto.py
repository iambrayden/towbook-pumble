import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, key: bytes):
        self._fernet = Fernet(key)
        self._key = key if isinstance(key, bytes) else key.encode()

    @classmethod
    def from_file(cls, path: Path, create: bool = True) -> "SecretBox":
        env_key = os.environ.get("RIDGELINE_SECRET_KEY")
        if env_key:
            return cls(env_key.encode())
        if not path.exists():
            if not create:
                raise FileNotFoundError(f"Encryption key file {path} is missing")
            path.parent.mkdir(parents=True, exist_ok=True)
            key = Fernet.generate_key()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(key)
        mode = path.stat().st_mode & 0o077
        if mode:
            os.chmod(path, 0o600)
        return cls(path.read_bytes().strip())

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise ValueError("Stored secret could not be decrypted with the current key") from exc


def derive_key(box: SecretBox, label: str) -> str:
    import hashlib
    import hmac

    return hmac.new(box._key, label.encode(), hashlib.sha256).hexdigest()
