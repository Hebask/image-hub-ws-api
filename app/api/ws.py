import asyncio
import base64
import json
import uuid
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.config import settings
from app.providers.unsplash import UnsplashProvider

from app.services.downloader import download_images, DownloadCancelled
from app.services.image_edit import edit_image
from app.services.openai_vision import ask_about_image
from app.services.openai_image import generate_image_bytes
from app.services.openai_edit import edit_image_bytes
from app.services.dataset_export import export_folder_as_zip
from app.services.storage import ensure_dirs

router = APIRouter()


async def _ws_send_json(ws: WebSocket, data: Dict[str, Any]) -> None:
    await ws.send_text(json.dumps(data, ensure_ascii=False))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("utf-8")


def _ensure_job_id(msg: Dict[str, Any]) -> str:
    return msg.get("job_id") or str(uuid.uuid4())


def _folder_path(folder: str) -> Path:
    return Path(settings.storage_dir) / "images" / folder


def _exports_path(zip_name: str) -> Path:
    return Path(settings.storage_dir) / "exports" / zip_name


def _vision_batch_with_progress(folder: str, question: str, progress_cb=None, cancel_event: Optional[threading.Event] = None):
    cancel_event = cancel_event or threading.Event()

    folder_path = _folder_path(folder)
    if not folder_path.exists():
        raise FileNotFoundError(f"Folder not found: {folder}")

    meta_path = folder_path / "metadata.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"metadata.json not found in {folder}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    total = len(meta)
    updated = 0

    for i, item in enumerate(meta, start=1):
        if cancel_event.is_set():
            raise DownloadCancelled("Cancelled vision/batch")

        img_path = item.get("saved_path") or item.get("local_path")
        if not img_path:
            if progress_cb:
                progress_cb({"step": "skipped", "current": i, "total": total, "reason": "missing saved_path"})
            continue

        qa = item.get("vision_qa", [])
        if any(x.get("q") == question for x in qa):
            if progress_cb:
                progress_cb({"step": "skipped", "current": i, "total": total, "reason": "already answered"})
            continue

        if progress_cb:
            progress_cb({"step": "asking", "current": i, "total": total, "file": str(img_path).replace("\\", "/")})

        ans = ask_about_image(image_path=img_path, question=question)

        qa.append({"q": question, "a": ans})
        item["vision_qa"] = qa
        updated += 1

        if progress_cb:
            progress_cb({"step": "saved", "current": i, "total": total})

    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"folder": folder, "updated": updated, "metadata": str(meta_path).replace("\\", "/")}


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()

    # per-connection job tracking
    running_tasks: Dict[str, asyncio.Task] = {}
    cancel_events: Dict[str, threading.Event] = {}

    async def start_job(job_id: str, action: str, payload: Dict[str, Any], coro_factory):
        """
        Runs a job with:
        - job_id
        - cancel_event (threading.Event) stored in cancel_events
        - task stored in running_tasks
        - started/progress/result/error streaming
        """
        cancel_event = threading.Event()
        cancel_events[job_id] = cancel_event

        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def progress_cb(p: Dict[str, Any]):
            loop.call_soon_threadsafe(q.put_nowait, p)

        async def runner():
            return await coro_factory(cancel_event, progress_cb)

        task = asyncio.create_task(runner())
        running_tasks[job_id] = task

        await _ws_send_json(ws, {"type": "started", "action": action, "job_id": job_id, **payload})

        try:
            # stream progress
            while True:
                if task.done():
                    break
                try:
                    p = await asyncio.wait_for(q.get(), timeout=0.2)
                    await _ws_send_json(ws, {"type": "progress", "action": action, "job_id": job_id, **p})
                except asyncio.TimeoutError:
                    pass

            # drain
            while not q.empty():
                p = q.get_nowait()
                await _ws_send_json(ws, {"type": "progress", "action": action, "job_id": job_id, **p})

            result = task.result()
            await _ws_send_json(ws, {"type": "result", "action": action, "job_id": job_id, "data": result})

        except asyncio.CancelledError:
            await _ws_send_json(ws, {"type": "cancelled", "action": action, "job_id": job_id})

        except DownloadCancelled:
            await _ws_send_json(ws, {"type": "cancelled", "action": action, "job_id": job_id})

        except Exception as e:
            await _ws_send_json(ws, {"type": "error", "action": action, "job_id": job_id, "error": str(e)})

        finally:
            running_tasks.pop(job_id, None)
            cancel_events.pop(job_id, None)

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                await _ws_send_json(ws, {"type": "error", "error": "Invalid JSON"})
                continue

            action = msg.get("action")

            # -------------------------
            # ping / health
            # -------------------------
            if action == "ping":
                await _ws_send_json(ws, {"type": "pong"})
                continue

            if action == "health":
                await _ws_send_json(ws, {"type": "result", "action": "health", "data": {"status": "ok"}})
                continue

            # -------------------------
            # list_jobs (optional helper)
            # -------------------------
            if action == "list_jobs":
                await _ws_send_json(
                    ws,
                    {
                        "type": "result",
                        "action": "list_jobs",
                        "data": {"running": list(running_tasks.keys())},
                    },
                )
                continue

            # -------------------------
            # cancel (TRUE cancel if job uses cancel_event)
            # -------------------------
            if action == "cancel":
                job_id = msg.get("job_id")
                if not job_id:
                    await _ws_send_json(ws, {"type": "error", "action": "cancel", "error": "job_id is required"})
                    continue

                ev = cancel_events.get(job_id)
                task = running_tasks.get(job_id)

                if not ev and not task:
                    await _ws_send_json(
                        ws,
                        {
                            "type": "error",
                            "action": "cancel",
                            "job_id": job_id,
                            "error": "Unknown job_id (not running on this connection)",
                        },
                    )
                    continue

                if ev:
                    ev.set()
                if task:
                    task.cancel()

                await _ws_send_json(ws, {"type": "cancelled", "action": "cancel", "job_id": job_id})
                continue

            # -------------------------
            # SEARCH (WS)
            # -------------------------
            if action == "search":
                job_id = _ensure_job_id(msg)
                q = (msg.get("q") or "").strip()
                provider = msg.get("provider") or "unsplash"
                limit = int(msg.get("limit") or 24)

                if not q:
                    await _ws_send_json(ws, {"type": "error", "action": "search", "job_id": job_id, "error": "q is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        if provider != "unsplash":
                            raise ValueError("Unknown provider")
                        return UnsplashProvider().search(q=q, limit=limit)
                    return await asyncio.to_thread(run)

                await start_job(job_id, "search", {"q": q, "provider": provider, "limit": limit}, factory)
                continue

            # -------------------------
            # DOWNLOAD (WS) - progress + true cancel
            # -------------------------
            if action == "download":
                job_id = _ensure_job_id(msg)
                folder = msg.get("folder") or "images"
                items = msg.get("items") or []

                if not isinstance(items, list) or not items:
                    await _ws_send_json(
                        ws,
                        {"type": "error", "action": "download", "job_id": job_id, "error": "items must be a non-empty list"},
                    )
                    continue

                async def factory(cancel_event, progress_cb):
                    return await asyncio.to_thread(download_images, items, folder, progress_cb, cancel_event)

                await start_job(job_id, "download", {"folder": folder, "total": len(items)}, factory)
                continue

            # -------------------------
            # EDIT (WS)
            # -------------------------
            if action == "edit":
                job_id = _ensure_job_id(msg)

                async def factory(cancel_event, progress_cb):
                    def run():
                        out = edit_image(
                            image_path=msg["image_path"],
                            action=msg["action_name"],  # NOTE: ws uses action_name to avoid conflict with ws action
                            width=msg.get("width"),
                            height=msg.get("height"),
                            degrees=msg.get("degrees"),
                            format=msg.get("format"),
                            crop_box=msg.get("crop_box"),
                            quality=msg.get("quality"),
                        )
                        return {"output_path": out}
                    return await asyncio.to_thread(run)

                # require fields
                if "image_path" not in msg or "action_name" not in msg:
                    await _ws_send_json(ws, {"type": "error", "action": "edit", "job_id": job_id, "error": "image_path and action_name are required"})
                    continue

                await start_job(job_id, "edit", {"image_path": msg["image_path"], "action_name": msg["action_name"]}, factory)
                continue

            # -------------------------
            # VISION ASK (WS)
            # -------------------------
            if action == "vision_ask":
                job_id = _ensure_job_id(msg)
                image_path = msg.get("image_path")
                question = msg.get("question")

                if not image_path or not question:
                    await _ws_send_json(ws, {"type": "error", "action": "vision_ask", "job_id": job_id, "error": "image_path and question are required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        ans = ask_about_image(image_path=image_path, question=question)
                        return {"answer": ans}
                    return await asyncio.to_thread(run)

                await start_job(job_id, "vision_ask", {"image_path": image_path}, factory)
                continue

            # -------------------------
            # VISION BATCH (WS) - progress + cancel
            # -------------------------
            if action == "vision_batch":
                job_id = _ensure_job_id(msg)
                folder = msg.get("folder")
                question = msg.get("question") or "Describe the image in one sentence."

                if not folder:
                    await _ws_send_json(ws, {"type": "error", "action": "vision_batch", "job_id": job_id, "error": "folder is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    return await asyncio.to_thread(_vision_batch_with_progress, folder, question, progress_cb, cancel_event)

                await start_job(job_id, "vision_batch", {"folder": folder, "question": question}, factory)
                continue

            # -------------------------
            # IMAGE GENERATE (SAVE) (WS)
            # -------------------------
            if action == "image_generate":
                job_id = _ensure_job_id(msg)
                prompt = msg.get("prompt")
                size = msg.get("size") or "1024x1024"
                folder = msg.get("folder") or "generated"
                filename = msg.get("filename") or "generated.png"

                if not prompt:
                    await _ws_send_json(ws, {"type": "error", "action": "image_generate", "job_id": job_id, "error": "prompt is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        ensure_dirs()
                        out_dir = Path(settings.storage_dir) / "images" / folder
                        out_dir.mkdir(parents=True, exist_ok=True)
                        img_bytes = generate_image_bytes(prompt=prompt, size=size)
                        out_path = out_dir / filename
                        out_path.write_bytes(img_bytes)
                        return {"saved_path": str(out_path).replace("\\", "/"), "size": size}
                    return await asyncio.to_thread(run)

                await start_job(job_id, "image_generate", {"folder": folder, "filename": filename, "size": size}, factory)
                continue

            # -------------------------
            # IMAGE GENERATE RAW (WS) -> base64
            # -------------------------
            if action == "image_generate_raw":
                job_id = _ensure_job_id(msg)
                prompt = msg.get("prompt")
                size = msg.get("size") or "1024x1024"
                fmt = msg.get("format") or "png"

                if not prompt:
                    await _ws_send_json(ws, {"type": "error", "action": "image_generate_raw", "job_id": job_id, "error": "prompt is required"})
                    continue

                if fmt not in ("png", "jpeg", "webp"):
                    await _ws_send_json(ws, {"type": "error", "action": "image_generate_raw", "job_id": job_id, "error": "format must be png|jpeg|webp"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        img_bytes = generate_image_bytes(prompt=prompt, size=size)
                        media_type = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}[fmt]
                        return {"media_type": media_type, "format": fmt, "base64": _b64(img_bytes)}
                    return await asyncio.to_thread(run)

                await start_job(job_id, "image_generate_raw", {"size": size, "format": fmt}, factory)
                continue

            # -------------------------
            # IMAGE RECREATE FROM DATASET (WS)
            # -------------------------
            if action == "image_recreate_from_dataset":
                job_id = _ensure_job_id(msg)
                folder = msg.get("folder")
                index = int(msg.get("index", 0))
                out_folder = msg.get("out_folder") or "recreated"
                out_filename = msg.get("out_filename")
                prompt_prefix = msg.get("prompt_prefix") or "Photorealistic, high quality, soft lighting. "

                if not folder:
                    await _ws_send_json(ws, {"type": "error", "action": "image_recreate_from_dataset", "job_id": job_id, "error": "folder is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        ensure_dirs()
                        folder_path = _folder_path(folder)
                        meta_path = folder_path / "metadata.json"
                        if not meta_path.exists():
                            raise FileNotFoundError(f"metadata.json not found in {folder}")

                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        if index < 0 or index >= len(meta):
                            raise ValueError(f"index out of range. max index = {len(meta)-1}")

                        item = meta[index]
                        qa = item.get("vision_qa", [])
                        if not qa:
                            raise ValueError("No vision_qa found. Run vision_batch first.")

                        caption = qa[-1].get("a") or ""
                        if not caption.strip():
                            raise ValueError("No caption answer found in vision_qa.")

                        prompt = prompt_prefix + caption
                        out_dir = Path(settings.storage_dir) / "images" / out_folder
                        out_dir.mkdir(parents=True, exist_ok=True)

                        default_name = f"{item.get('provider','img')}_{item.get('id','item')}_recreated.png"
                        filename = out_filename or default_name
                        out_path = out_dir / filename

                        img_bytes = generate_image_bytes(prompt=prompt)
                        out_path.write_bytes(img_bytes)

                        item["recreated_path"] = str(out_path).replace("\\", "/")
                        item["recreated_prompt"] = prompt
                        meta[index] = item
                        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

                        return {
                            "index": index,
                            "prompt": prompt,
                            "saved_path": str(out_path).replace("\\", "/"),
                            "metadata": str(meta_path).replace("\\", "/"),
                        }

                    return await asyncio.to_thread(run)

                await start_job(job_id, "image_recreate_from_dataset", {"folder": folder, "index": index}, factory)
                continue

            # -------------------------
            # IMAGE EDIT (OpenAI edit) (WS)
            # -------------------------
            if action == "image_edit":
                job_id = _ensure_job_id(msg)
                image_path = msg.get("image_path")
                instruction = msg.get("instruction")
                out_folder = msg.get("out_folder") or "edited"
                out_filename = msg.get("out_filename") or "edited.png"
                mask_path = msg.get("mask_path")

                if mask_path:
                    await _ws_send_json(ws, {"type": "error", "action": "image_edit", "job_id": job_id, "error": "mask_path not supported in current implementation"})
                    continue

                if not image_path or not instruction:
                    await _ws_send_json(ws, {"type": "error", "action": "image_edit", "job_id": job_id, "error": "image_path and instruction are required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        out_dir = Path(settings.storage_dir) / "images" / out_folder
                        out_dir.mkdir(parents=True, exist_ok=True)

                        edited = edit_image_bytes(
                            image_path=image_path,
                            prompt=instruction,
                        )

                        out_path = out_dir / out_filename
                        out_path.write_bytes(edited)

                        return {"saved_path": str(out_path).replace("\\", "/")}

                    return await asyncio.to_thread(run)

                await start_job(job_id, "image_edit", {"image_path": image_path, "out_folder": out_folder}, factory)
                continue

            # -------------------------
            # DATASETS EXPORT (WS)
            # -------------------------
            if action == "datasets_export":
                job_id = _ensure_job_id(msg)
                folder = msg.get("folder")
                zip_name = msg.get("zip_name") or "dataset.zip"

                if not folder:
                    await _ws_send_json(ws, {"type": "error", "action": "datasets_export", "job_id": job_id, "error": "folder is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        out_path = export_folder_as_zip(folder=folder, zip_name=zip_name)
                        return {"zip_path": out_path}
                    return await asyncio.to_thread(run)

                await start_job(job_id, "datasets_export", {"folder": folder, "zip_name": zip_name}, factory)
                continue

            if action == "datasets_download":
                job_id = _ensure_job_id(msg)
                zip_name = msg.get("zip_name")
                if not zip_name:
                    await _ws_send_json(ws, {"type": "error", "action": "datasets_download", "job_id": job_id, "error": "zip_name is required"})
                    continue

                async def factory(cancel_event, progress_cb):
                    def run():
                        p = _exports_path(zip_name)
                        if not p.exists():
                            raise FileNotFoundError(f"ZIP not found: {zip_name}")
                        data = p.read_bytes()
                        return {"zip_name": zip_name, "base64": _b64(data)}
                    return await asyncio.to_thread(run)

                await start_job(job_id, "datasets_download", {"zip_name": zip_name}, factory)
                continue

            await _ws_send_json(ws, {"type": "error", "error": f"Unknown action: {action}"})

    except WebSocketDisconnect:
        for ev in cancel_events.values():
            ev.set()
        for task in running_tasks.values():
            task.cancel()
        return