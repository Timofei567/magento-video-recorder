"""Task 5: record only the visible checkout address form and upload the result.

The recorder uses Chromium's Page screencast CDP API so recording can begin after
checkout navigation, without restarting the browser or losing its cart/session.
"""
from __future__ import annotations

import base64
import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import requests
from playwright.async_api import Page

LOG = logging.getLogger("task5_capture")

ADDRESS_FIELD_RE = (
    r"email|firstname|lastname|street|postcode|postal|zip|city|"
    r"country|telephone|phone|address|shipping"
)

CURSOR_OVERLAY_SCRIPT = r"""
(() => {
  if (window.__task5CursorInstalled) return;
  window.__task5CursorInstalled = true;
  const cursor = document.createElement('div');
  cursor.id = '__task5_visible_cursor';
  Object.assign(cursor.style, {
    position: 'fixed', left: '0', top: '0', width: '18px', height: '18px',
    border: '2px solid #fff', borderRadius: '50%',
    background: 'rgba(220, 38, 38, .72)', boxShadow: '0 0 0 2px #111',
    pointerEvents: 'none', zIndex: '2147483647',
    transform: 'translate(-50%, -50%)', display: 'none'
  });
  document.documentElement.appendChild(cursor);
  window.addEventListener('mousemove', event => {
    cursor.style.left = event.clientX + 'px';
    cursor.style.top = event.clientY + 'px';
    cursor.style.display = 'block';
  }, {passive: true, capture: true});
  window.addEventListener('mouseout', event => {
    if (!event.relatedTarget) cursor.style.display = 'none';
  }, {passive: true, capture: true});
})();
"""


async def address_form_visible(page: Page) -> bool:
    """Conservative checkout-form check; requires several address-related fields."""
    try:
        return bool(await page.evaluate("""() => {
          const visible = el => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 &&
              s.visibility !== 'hidden' && s.display !== 'none';
          };
          const fields = [...document.querySelectorAll('input,select,textarea')]
            .filter(visible)
            .map(el => [
              el.name, el.id, el.autocomplete, el.getAttribute('aria-label'),
              el.getAttribute('placeholder'), el.labels ? [...el.labels].map(x => x.innerText).join(' ') : ''
            ].join(' ').toLowerCase()).join(' ');
          const hasStreet = /street|address/.test(fields);
          const hasPostcode = /postcode|postal|zip/.test(fields);
          const hasCity = /city|town/.test(fields);
          const hasCountry = /country/.test(fields);
          return hasStreet && hasPostcode && hasCity && hasCountry;
        }"""))
    except Exception:
        return False


class CDPScreencastRecorder:
    """Capture screencast frames from an already-open page, then encode WebM."""

    def __init__(self, page: Page, output_dir: Path, fps: int = 10):
        self.page = page
        self.output_dir = output_dir
        self.fps = fps
        self._session: Any = None
        self._frame_count = 0
        self._started_at: float | None = None
        self._error: Exception | None = None

    async def start(self) -> None:
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("FFmpeg is required for Task 5 video encoding.")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._session = await self.page.context.new_cdp_session(self.page)
        self._session.on("Page.screencastFrame", self._on_frame)
        await self._session.send("Page.startScreencast", {
            "format": "jpeg", "quality": 82,
            "maxWidth": 1440, "maxHeight": 1000, "everyNthFrame": 1,
        })
        self._started_at = time.monotonic()

    def _on_frame(self, event: dict[str, Any]) -> None:
        try:
            self._frame_count += 1
            payload = base64.b64decode(event["data"])
            frame_path = self.output_dir / f"frame-{self._frame_count:08d}.jpg"
            frame_path.write_bytes(payload)
            session_id = event.get("sessionId")
            if session_id is not None and self._session is not None:
                import asyncio
                asyncio.create_task(self._session.send(
                    "Page.screencastFrameAck", {"sessionId": session_id}
                ))
        except Exception as exc:  # surfaced by stop()
            self._error = exc
            LOG.exception("Could not save a screencast frame")

    async def stop(self, output_path: Path) -> Path:
        if self._session is None:
            raise RuntimeError("Screencast was not started.")
        try:
            await self._session.send("Page.stopScreencast")
            await self.page.wait_for_timeout(350)
        finally:
            await self._session.detach()
            self._session = None
        if self._error:
            raise RuntimeError(f"Screencast frame capture failed: {self._error}") from self._error
        if self._frame_count < 2:
            raise RuntimeError("The address-form recording is too short (fewer than 2 frames).")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-framerate", str(self.fps),
            "-i", str(self.output_dir / "frame-%08d.jpg"),
            "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p",
            "-deadline", "good", "-cpu-used", "4", str(output_path),
        ]
        completed = subprocess.run(command, capture_output=True, text=True)
        if completed.returncode:
            raise RuntimeError(f"FFmpeg encoding failed: {completed.stderr[-2000:]}")
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create a non-empty WebM file.")
        return output_path


def upload_video(upload_url: str, company_name: str, video_path: Path,
                 timeout: int = 300) -> dict[str, Any]:
    """Upload to the existing Flask /upload endpoint and require a processed URL."""
    if not upload_url:
        raise ValueError("TASK5_UPLOAD_URL is not configured.")
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise FileNotFoundError(f"Video file is missing or empty: {video_path}")
    with video_path.open("rb") as handle:
        response = requests.post(
            upload_url,
            data={"company_name": company_name},
            files={"file": (video_path.name, handle, "video/webm")},
            timeout=timeout,
        )
    response.raise_for_status()
    payload = response.json()
    if payload.get("company_name") != company_name:
        raise RuntimeError("Upload service returned a different company name.")
    if not payload.get("processed_video_url"):
        raise RuntimeError("Upload succeeded but processed_video_url is empty.")
    return payload
