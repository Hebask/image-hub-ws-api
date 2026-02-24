from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from app.services.storage import ensure_dirs


class DownloadCancelled(Exception):
    """Raised when a download job is cancelled."""


def _guess_ext(content_type: str, default: str = ".jpg") -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    return default


def download_images(
    items: List[Dict[str, Any]],
    folder: str,
    progress_cb=None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    cancel_event = cancel_event or threading.Event()

    base = ensure_dirs()
    out_dir = Path(base) / "images" / folder
    out_dir.mkdir(parents=True, exist_ok=True)

    total = len(items)
    saved = 0
    meta: List[Dict[str, Any]] = []

    for idx, it in enumerate(items, start=1):
        if cancel_event.is_set():
            raise DownloadCancelled("Cancelled before starting next item")

        provider = it.get("provider")
        img_id = it.get("id")
        url = it.get("image_url")
        page_url = it.get("page_url")

        if not url:
            if progress_cb:
                progress_cb(
                    {
                        "step": "skipped",
                        "current": idx,
                        "total": total,
                        "reason": "missing image_url",
                        "id": img_id,
                        "provider": provider,
                    }
                )
            continue

        if progress_cb:
            progress_cb({"step": "starting", "current": idx, "total": total, "id": img_id, "provider": provider})

        resp = requests.get(url, stream=True, timeout=60)
        resp.raise_for_status()

        ext = _guess_ext(resp.headers.get("content-type", ""), ".jpg")
        filename = f"{provider}_{img_id}{ext}"
        path = out_dir / filename

        if progress_cb:
            progress_cb({"step": "downloading", "current": idx, "total": total, "file": filename})

        total_bytes = None
        try:
            cl = resp.headers.get("content-length")
            if cl is not None:
                total_bytes = int(cl)
        except Exception:
            total_bytes = None

        written = 0

        try:
            with open(path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 64):
                    if cancel_event.is_set():
                        raise DownloadCancelled("Cancelled during download stream")

                    if not chunk:
                        continue

                    f.write(chunk)
                    written += len(chunk)

                    if progress_cb and total_bytes:
                        if written % (1024 * 512) < (1024 * 64):
                            progress_cb(
                                {
                                    "step": "bytes",
                                    "current": idx,
                                    "total": total,
                                    "file": filename,
                                    "written": written,
                                    "total_bytes": total_bytes,
                                }
                            )

        except DownloadCancelled:
            try:
                if path.exists():
                    path.unlink()
            except Exception:
                pass
            raise

        saved += 1

        saved_path = str(path).replace("\\", "/")

        meta.append(
            {
                "provider": provider,
                "id": img_id,
                "page_url": page_url,
                "image_url": url,
                "thumb_url": it.get("thumb_url"),
                "width": it.get("width"),
                "height": it.get("height"),
                "author": it.get("author"),
                "license": it.get("license"),
                "saved_path": saved_path,
            }
        )

        if progress_cb:
            progress_cb({"step": "saved", "current": idx, "total": total, "file": filename})

    meta_path = out_dir / "metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "folder": folder,
        "total": total,
        "saved": saved,
        "output_dir": str(out_dir).replace("\\", "/"),
        "metadata": str(meta_path).replace("\\", "/"),
        "items": meta,
    }