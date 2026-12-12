"""Revocable API keys for agents and apps, stored as hashes in ``/data/keys.json``."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

SCOPES = ("agent", "art")
PREFIX = "fad_"
MAX_KEYS = 20
PUBLIC_FIELDS = ("id", "name", "scope", "hint", "created", "last_used")


class KeyRejected(ValueError):
    pass


def _digest(token: str) -> str:
    # The token is 256 random bits, so a plain hash is enough (no password stretching needed).
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class KeyStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._keys: list[dict] = []
        try:
            raw = json.loads(path.read_text())
            self._keys = [k for k in raw["keys"] if k.get("scope") in SCOPES and k.get("hash")]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("Ignoring unreadable %s, existing API keys will not work: %s", path, e)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"keys": self._keys}, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @staticmethod
    def _public(entry: dict) -> dict:
        return {k: entry.get(k) for k in PUBLIC_FIELDS}

    def list(self) -> list[dict]:
        return [self._public(k) for k in self._keys]

    def create(self, name: str, scope: str) -> tuple[dict, str]:
        """Returns (entry, token). The token cannot be read back later."""
        name = " ".join(str(name or "").split())[:40]
        if not name:
            raise KeyRejected("Give the key a name")
        if scope not in SCOPES:
            raise KeyRejected(f"scope must be one of {', '.join(SCOPES)}")
        if len(self._keys) >= MAX_KEYS:
            raise KeyRejected(f"There can be at most {MAX_KEYS} keys, revoke one first")
        token = PREFIX + secrets.token_urlsafe(32)
        entry = {
            "id": secrets.token_hex(4),
            "name": name,
            "scope": scope,
            "hint": "•" * 8 + token[-4:],
            "created": _now(),
            "last_used": None,
            "hash": _digest(token),
        }
        self._keys.append(entry)
        self._save()
        return self._public(entry), token

    def delete(self, key_id: str) -> bool:
        kept = [k for k in self._keys if k["id"] != key_id]
        if len(kept) == len(self._keys):
            return False
        self._keys = kept
        self._save()
        return True

    def check(self, token: str | None) -> dict | None:
        if not token or not token.startswith(PREFIX):
            return None
        digest = _digest(token)
        for entry in self._keys:
            if hmac.compare_digest(entry["hash"], digest):
                # Record the use at most once a minute, not on every request.
                stamp = _now()
                if (entry.get("last_used") or "")[:16] != stamp[:16]:
                    entry["last_used"] = stamp
                    self._save()
                return self._public(entry)
        return None
