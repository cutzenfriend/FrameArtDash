"""Uploaded paintings: the files, their title and artist, and which one rotation shows."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

log = logging.getLogger(__name__)

MAX_PIXELS = 7680 * 4320
THUMB = (320, 180)
META_FILE = "art.json"
TEXT_LIMIT = 120
ROTATION_UNITS = {"m": 60, "h": 3600, "d": 86400}
_SAFE = re.compile(r"[^a-z0-9_-]+")
_EVERY = re.compile(r"([1-9][0-9]{0,3})([mhd])")
_META_LOCK = threading.Lock()  # uploads run in a worker thread


class BackgroundError(ValueError):
    pass


# -- rotation timing -------------------------------------------------------------------


def rotation_period(value: str, interval_min: int) -> int | None:
    """Seconds between painting changes; None when rotation is off.

    ``off``, ``cycle`` (every refresh), ``daily``, or a number followed by m, h or d.
    """
    value = (value or "").strip().lower()
    if value in ("", "off"):
        return None
    if value == "cycle":
        return max(interval_min, 1) * 60
    if value == "daily":
        return ROTATION_UNITS["d"]
    match = _EVERY.fullmatch(value)
    if not match:
        raise BackgroundError(
            f"expected off, cycle, daily or a number with m, h or d such as 4h, got {value!r}"
        )
    return int(match[1]) * ROTATION_UNITS[match[2]]


def _utc_offset(now: datetime) -> float:
    offset = now.utcoffset()
    return offset.total_seconds() if offset else 0.0


def slot_at(period: int, now: datetime) -> int:
    """Which period ``now`` falls in, counted in local time so days change at midnight."""
    now = now if now.tzinfo else now.astimezone()
    return int((now.timestamp() + _utc_offset(now)) // period)


def next_change(period: int, now: datetime) -> datetime:
    now = now if now.tzinfo else now.astimezone()
    boundary = (slot_at(period, now) + 1) * period - _utc_offset(now)
    return datetime.fromtimestamp(boundary, now.tzinfo)


# -- paintings -------------------------------------------------------------------------


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())[:TEXT_LIMIT]


class Backgrounds:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def list(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(
            p.name for p in self.dir.glob("*.jpg") if p.is_file() and not p.name.endswith(".thumb.jpg")
        )

    # -- metadata (titles, rotation membership, "show now" position) --

    def _meta(self) -> dict:
        try:
            raw = json.loads((self.dir / META_FILE).read_text())
            paintings = raw.get("paintings")
            return {
                "paintings": paintings if isinstance(paintings, dict) else {},
                "anchor": raw.get("anchor"),
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Ignoring unreadable %s: %s", self.dir / META_FILE, e)
        return {"paintings": {}, "anchor": None}

    def _save_meta(self, meta: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (META_FILE + ".tmp")
        tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        os.replace(tmp, self.dir / META_FILE)

    def info(self, name: str) -> dict:
        entry = self._meta()["paintings"].get(name) or {}
        return {
            "title": entry.get("title") or Path(name).stem.replace("_", " "),
            "artist": entry.get("artist", ""),
            "in_rotation": entry.get("in_rotation", True) is not False,
        }

    def update(
        self,
        name: str,
        title: str | None = None,
        artist: str | None = None,
        in_rotation: bool | None = None,
    ) -> None:
        with _META_LOCK:
            meta = self._meta()
            entry = meta["paintings"].setdefault(name, {})
            if title is not None:
                entry["title"] = _clean(title)
            if artist is not None:
                entry["artist"] = _clean(artist)
            if in_rotation is not None:
                entry["in_rotation"] = bool(in_rotation)
            self._save_meta(meta)

    def set_anchor(self, name: str, period: int, now: datetime) -> None:
        """Show ``name`` for the rest of the current period; rotation continues from it."""
        with _META_LOCK:
            meta = self._meta()
            meta["anchor"] = {"name": name, "period": period, "slot": slot_at(period, now)}
            self._save_meta(meta)

    def pick(self, period: int, now: datetime) -> str | None:
        """The painting rotation shows at ``now``. Stateless: it follows the clock, so a
        restart never repeats or skips more than one painting."""
        names = self.list()
        meta = self._meta()
        slot = slot_at(period, now)
        anchor = meta["anchor"] if isinstance(meta["anchor"], dict) else {}
        anchored = anchor.get("name") if anchor.get("period") == period else None
        if anchored not in names:
            anchored = None
        if anchored and anchor.get("slot") == slot:
            return anchored
        rotating = [
            n for n in names if (meta["paintings"].get(n) or {}).get("in_rotation", True) is not False
        ]
        if not rotating:
            return None
        if anchored in rotating:
            return rotating[(rotating.index(anchored) + slot - int(anchor["slot"])) % len(rotating)]
        return rotating[slot % len(rotating)]

    # -- files --

    def _name(self, filename: str) -> str:
        stem = _SAFE.sub("-", Path(filename).stem.lower()).strip("-") or "background"
        name, n = f"{stem[:40]}.jpg", 2
        while (self.dir / name).exists():
            name, n = f"{stem[:40]}-{n}.jpg", n + 1
        return name

    def add(self, filename: str, data: bytes, title: str = "", artist: str = "") -> str:
        try:
            with Image.open(io.BytesIO(data)) as img:
                if img.width * img.height > MAX_PIXELS:
                    raise BackgroundError("Image is larger than 8K")
                img = ImageOps.exif_transpose(img).convert("RGB")
        except (UnidentifiedImageError, OSError) as e:
            raise BackgroundError(f"Not a supported image: {e}") from None
        self.dir.mkdir(parents=True, exist_ok=True)
        name = self._name(filename)
        img.save(self.dir / name, "JPEG", quality=92)
        thumb = ImageOps.fit(img, THUMB, Image.Resampling.LANCZOS)
        thumb.save(self.dir / name.replace(".jpg", ".thumb.jpg"), "JPEG", quality=80)
        # A reused filename must not inherit the old title or rotation choice.
        with _META_LOCK:
            meta = self._meta()
            meta["paintings"].pop(name, None)
            if _clean(title) or _clean(artist):
                meta["paintings"][name] = {"title": _clean(title), "artist": _clean(artist)}
            self._save_meta(meta)
        return name

    def path(self, name: str, thumb: bool = False) -> Path | None:
        if name not in self.list():
            return None
        return self.dir / (name.replace(".jpg", ".thumb.jpg") if thumb else name)

    def delete(self, name: str) -> bool:
        path = self.path(name)
        if path is None:
            return False
        path.unlink(missing_ok=True)
        self.dir.joinpath(name.replace(".jpg", ".thumb.jpg")).unlink(missing_ok=True)
        with _META_LOCK:
            meta = self._meta()
            meta["paintings"].pop(name, None)
            self._save_meta(meta)
        return True
