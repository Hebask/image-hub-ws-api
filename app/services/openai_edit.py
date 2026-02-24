import os
import io
import base64
from typing import Optional
from pathlib import Path

from openai import OpenAI
from fastapi import HTTPException


def _get_client() -> OpenAI:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="OPENAI_API_KEY is not set. Set it in your environment or .env to use OpenAI features.",
        )
    return OpenAI(api_key=api_key)


def _read_image_bytes(image_path: str) -> bytes:
    p = Path(image_path)
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"Image not found: {image_path}")
    return p.read_bytes()


def edit_image_bytes(
    *,
    prompt: str,
    image_bytes: Optional[bytes] = None,
    image_path: Optional[str] = None,
    size: str = "1024x1024",
    model: Optional[str] = None,
) -> bytes:
    if image_bytes is None:
        if not image_path:
            raise HTTPException(status_code=400, detail="Provide image_bytes or image_path")
        image_bytes = _read_image_bytes(image_path)

    client = _get_client()
    model = model or os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1")

    try:
        image_file = io.BytesIO(image_bytes)
        image_file.name = "image.png"

        result = client.images.edits(
            model=model,
            image=image_file,
            prompt=prompt,
            size=size,
        )

        b64_json = result.data[0].b64_json
        return base64.b64decode(b64_json)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"OpenAI edit failed: {e}")