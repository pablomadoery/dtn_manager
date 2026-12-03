"""Storage for user-uploaded source videos.

Uploads live on the host under ``<media>/uploads/<id><ext>`` with a small JSON
sidecar. IDs are random 32-hex tokens validated on every access, so a client
can never name an arbitrary path. Size is capped while streaming to disk (the
upload is never held in memory).
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

from backend.errors import CapacityError, NotFoundError, ValidationError

ALLOWED_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mpg", ".mpeg"}
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CHUNK = 1 << 20


class UploadStore:
    def __init__(self, root: Path, max_bytes: int):
        self.root = Path(root)
        self.max_bytes = max_bytes

    def _ensure(self):
        self.root.mkdir(parents=True, exist_ok=True)

    def _check_id(self, upload_id: str) -> None:
        if not isinstance(upload_id, str) or not _ID_RE.match(upload_id):
            raise ValidationError("Invalid upload id")

    def _meta_path(self, upload_id: str) -> Path:
        return self.root / f"{upload_id}.json"

    async def save(self, upload_file) -> dict:
        """Persist a FastAPI UploadFile, enforcing the extension and size cap."""
        original = os.path.basename(upload_file.filename or "video")
        ext = os.path.splitext(original)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise ValidationError(
                f"Unsupported video type '{ext or '?'}'. Allowed: "
                f"{', '.join(sorted(ALLOWED_EXTENSIONS))}")
        self._ensure()
        upload_id = uuid.uuid4().hex
        dest = self.root / f"{upload_id}{ext}"
        size = 0
        try:
            with open(dest, "wb") as fh:
                while True:
                    chunk = await upload_file.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise CapacityError(
                            f"Video exceeds the upload limit of "
                            f"{self.max_bytes // (1024 * 1024)} MB")
                    fh.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        if size == 0:
            dest.unlink(missing_ok=True)
            raise ValidationError("Empty upload")
        meta = {"id": upload_id, "filename": original, "ext": ext,
                "size": size, "uploaded": time.time()}
        self._meta_path(upload_id).write_text(json.dumps(meta))
        return meta

    def get(self, upload_id: str) -> dict:
        self._check_id(upload_id)
        try:
            meta = json.loads(self._meta_path(upload_id).read_text())
        except (OSError, ValueError):
            raise NotFoundError(f"Upload {upload_id} not found")
        if not self.path(upload_id, meta).exists():
            raise NotFoundError(f"Upload {upload_id} not found")
        return meta

    def path(self, upload_id: str, meta: dict | None = None) -> Path:
        self._check_id(upload_id)
        meta = meta or self.get(upload_id)
        ext = meta.get("ext", "")
        if ext not in ALLOWED_EXTENSIONS:
            raise ValidationError("Invalid upload metadata")
        return self.root / f"{upload_id}{ext}"

    def list(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        out = []
        for meta_file in sorted(self.root.glob("*.json")):
            try:
                meta = json.loads(meta_file.read_text())
                if _ID_RE.match(meta.get("id", "")) and self.path(meta["id"], meta).exists():
                    out.append(meta)
            except (OSError, ValueError, ValidationError):
                continue
        return sorted(out, key=lambda m: m.get("uploaded", 0), reverse=True)

    def delete(self, upload_id: str) -> None:
        meta = self.get(upload_id)
        self.path(upload_id, meta).unlink(missing_ok=True)
        self._meta_path(upload_id).unlink(missing_ok=True)
