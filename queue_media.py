"""Images received while the character is busy, kept until the reply is sent.

Platform image links (QQ in particular) expire within hours, so a queued image
is copied into the plugin's own folder when it arrives. Rows only reference
file names; files no queue row references are swept after a grace period.
"""
from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from pathlib import Path

FOLDER = "queue_media"
MAX_PER_MESSAGE = 3
MAX_PER_QUEUE = 6
MAX_BYTES = 10 * 1024 * 1024
SWEEP_GRACE_SECONDS = 600
PLACEHOLDER = "[图片]"

_SIGNATURES = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"), (b"GIF87a", ".gif"),
               (b"GIF89a", ".gif"), (b"BM", ".bmp"))


def image_components(event):
    """Image segments of the incoming message, without importing the SDK."""
    message = getattr(getattr(event, "message_obj", None), "message", None) or []
    return [part for part in message if type(part).__name__ == "Image"]


def _suffix(head):
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return next((suffix for signature, suffix in _SIGNATURES if head.startswith(signature)), None)


def _copy(source, folder):
    """Copy one local image; returns the stored name or None if it is not one."""
    size = source.stat().st_size
    if not 0 < size <= MAX_BYTES:
        return None
    with source.open("rb") as handle:
        suffix = _suffix(handle.read(16))
    if suffix is None:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex + suffix
    shutil.copyfile(source, folder / name)
    return name


async def store_images(folder, components, room):
    """Copy up to ``room`` images; unreadable or oversized ones are skipped."""
    names = []
    for part in components[:max(0, min(MAX_PER_MESSAGE, room))]:
        try:
            source = Path(await part.convert_to_file_path())
            name = await asyncio.to_thread(_copy, source, Path(folder))
        except Exception:
            continue
        if name:
            names.append(name)
    return names


def queued_count(queue):
    return sum(len(row.get("images", [])) for row in (queue or {}).get("messages", []))


def image_paths(folder, rows):
    """Stored images of the given rows, in message order, skipping lost files."""
    folder = Path(folder)
    paths = []
    for row in rows:
        for name in row.get("images", []):
            path = folder / name
            if path.is_file():
                paths.append(str(path))
    return paths


def remove(folder, names):
    for name in names:
        try:
            (Path(folder) / name).unlink()
        except OSError:
            pass


def sweep(folder, queues, now=None):
    """Delete stored images that no queued message references any more."""
    folder = Path(folder)
    if not folder.is_dir():
        return 0
    now = time.time() if now is None else now
    kept = {name for queue in queues.values() if isinstance(queue, dict)
            for row in queue.get("messages", []) if isinstance(row, dict) for name in row.get("images", [])}
    removed = 0
    for path in folder.iterdir():
        try:
            if path.is_file() and path.name not in kept and path.stat().st_mtime < now - SWEEP_GRACE_SECONDS:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
