"""The cloud's best picture of a bird, cropped to the bird.

For recognised birds the cloud keeps a full 4K frame ("keyshot") and the area around the bird in several formats.
"""

from __future__ import annotations

import io
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant

MAX_SIZE = (960, 540)


def keyshot(ev: dict) -> tuple[str, list | None, list | None] | None:
    """(url, [x, y, width, height] or None, [width, height] of the frame) of the bird picture of an event."""
    for shot in ev.get("keyshots") or []:
        if isinstance(shot, dict) and shot.get("imageUrl") and str(shot.get("objectCategory") or "bird").lower() == "bird":
            return shot["imageUrl"], (shot.get("positions") or {}).get("16x9"), shot.get("imageSize")
    return (ev["birdImageUrl"], None, None) if ev.get("birdImageUrl") else None


def crop(data: bytes, box: list | None, frame: list | None) -> bytes:
    """JPEG of the area `box`, given in the coordinates of a picture of the size `frame`."""
    from PIL import Image, ImageFilter

    with Image.open(io.BytesIO(data)) as img:
        out = img.convert("RGB")
        if box and len(box) == 4:
            sx, sy = (out.width / frame[0], out.height / frame[1]) if frame and all(frame) else (1, 1)
            x, y, w, h = box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy
            area = (max(0, int(x)), max(0, int(y)), min(out.width, int(x + w)), min(out.height, int(y + h)))
            if area[2] - area[0] > 20 and area[3] - area[1] > 20:
                out = out.crop(area)
        if out.width / out.height < 1.7:
            # A square picture: keep the whole bird, on a blurred background in the format of the other pictures.
            height = min(out.height, MAX_SIZE[1])
            width = height * 16 // 9
            back = out.resize((width, width * out.height // out.width))
            top = (back.height - height) // 2
            back = back.crop((0, top, width, top + height)).filter(ImageFilter.GaussianBlur(24))
            front = out.resize((height * out.width // out.height, height))
            back.paste(front, ((width - front.width) // 2, 0))
            out = back
        out.thumbnail(MAX_SIZE)
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=85)
        return buf.getvalue()


async def async_bird_image(hass: HomeAssistant, session: aiohttp.ClientSession, ev: dict[str, Any]) -> bytes | None:
    """Download and crop the bird picture of an event."""
    if not (shot := keyshot(ev)):
        return None
    async with session.get(shot[0], timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        data = await resp.read()
    return await hass.async_add_executor_job(crop, data, shot[1], shot[2])
