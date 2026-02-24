import asyncio
import json
import uuid
import threading
from typing import Any, Dict

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services.downloader import download_images, DownloadCancelled

router = APIRouter()


async def _ws_send_json(ws: WebSocket, data: Dict[str, Any]) -> None:
    await ws.send_text(json.dumps(data, ensure_ascii=False))


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()

    running_tasks: Dict[str, asyncio.Task] = {}
    cancel_events: Dict[str, threading.Event] = {}

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                await _ws_send_json(ws, {"type": "error", "error": "Invalid JSON"})
                continue

            action = msg.get("action")

            if action == "ping":
                await _ws_send_json(ws, {"type": "pong"})
                continue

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

                await _ws_send_json(ws, {"type": "cancelled", "action": "download", "job_id": job_id})
                continue

            if action == "download":
                job_id = msg.get("job_id") or str(uuid.uuid4())
                folder = msg.get("folder") or "default"
                items = msg.get("items") or []

                if not isinstance(items, list) or not items:
                    await _ws_send_json(
                        ws,
                        {"type": "error", "action": "download", "job_id": job_id, "error": "items must be a non-empty list"},
                    )
                    continue

                cancel_event = threading.Event()
                cancel_events[job_id] = cancel_event

                await _ws_send_json(ws, {"type": "started", "action": "download", "job_id": job_id, "folder": folder, "total": len(items)})

                q: asyncio.Queue = asyncio.Queue()
                loop = asyncio.get_running_loop()

                def progress_cb(payload: Dict[str, Any]):
                    loop.call_soon_threadsafe(q.put_nowait, payload)

                async def worker():
                    return await asyncio.to_thread(download_images, items, folder, progress_cb, cancel_event)

                task = asyncio.create_task(worker())
                running_tasks[job_id] = task

                try:
                    while True:
                        if task.done():
                            break
                        try:
                            payload = await asyncio.wait_for(q.get(), timeout=0.2)
                            await _ws_send_json(ws, {"type": "progress", "action": "download", "job_id": job_id, **payload})
                        except asyncio.TimeoutError:
                            pass

                    while not q.empty():
                        payload = q.get_nowait()
                        await _ws_send_json(ws, {"type": "progress", "action": "download", "job_id": job_id, **payload})

                    result = task.result()
                    await _ws_send_json(ws, {"type": "result", "action": "download", "job_id": job_id, "data": result})

                except asyncio.CancelledError:
                    await _ws_send_json(ws, {"type": "cancelled", "action": "download", "job_id": job_id})

                except DownloadCancelled:
                    await _ws_send_json(ws, {"type": "cancelled", "action": "download", "job_id": job_id})

                except Exception as e:
                    await _ws_send_json(ws, {"type": "error", "action": "download", "job_id": job_id, "error": str(e)})

                finally:
                    running_tasks.pop(job_id, None)
                    cancel_events.pop(job_id, None)

                continue

            await _ws_send_json(ws, {"type": "error", "error": f"Unknown action: {action}"})

    except WebSocketDisconnect:
        for ev in cancel_events.values():
            ev.set()
        for task in running_tasks.values():
            task.cancel()
        return