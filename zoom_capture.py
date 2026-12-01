"""Capture zoom toggle events from a Playwright browser context."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


ZOOM_INIT_SCRIPT = r"""
(() => {
    let mouseX = window.innerWidth / 2;
    let mouseY = window.innerHeight / 2;
    let ring = null;
    let hideTimer = null;

    const showRing = (x, y, type) => {
        if (!document.documentElement) return;
        if (!ring || !ring.isConnected) {
            ring = document.createElement("div");
            ring.id = "__capture_zoom_ring";
            Object.assign(ring.style, {
                position: "fixed",
                width: "72px",
                height: "72px",
                borderRadius: "50%",
                border: "5px solid",
                boxSizing: "border-box",
                transform: "translate(-50%, -50%)",
                zIndex: "2147483647",
                pointerEvents: "none",
                transition: "opacity 180ms ease",
                opacity: "0"
            });
            document.documentElement.appendChild(ring);
        }
        ring.style.left = `${x}px`;
        ring.style.top = `${y}px`;
        ring.style.borderColor = type === "in" ? "#16a34a" : "#ef4444";
        ring.style.opacity = "1";
        clearTimeout(hideTimer);
        hideTimer = setTimeout(() => {
            if (ring) ring.style.opacity = "0";
        }, 700);
    };

    const toggleZoom = (x, y) => {
        const px = Number(x);
        const py = Number(y);
        if (!Number.isFinite(px) || !Number.isFinite(py)) {
            throw new TypeError("__zoomAt expects finite x and y coordinates");
        }
        if (typeof window.__recordZoomEvent !== "function") return null;
        return Promise.resolve(window.__recordZoomEvent(px, py)).then(type => {
            showRing(px, py, type);
            return type;
        });
    };

    document.addEventListener("mousemove", event => {
        mouseX = event.clientX;
        mouseY = event.clientY;
    }, true);

    document.addEventListener("keydown", event => {
        if (event.key === "F5") {
            event.preventDefault();
            event.stopImmediatePropagation();
            if (!event.repeat) toggleZoom(mouseX, mouseY);
        }
    }, true);

    window.__zoomAt = toggleZoom;
})();
"""


class ZoomEventRecorder:
    """Collect zoom events with timestamps relative to video recording start."""

    def __init__(
        self,
        viewport: dict[str, int],
        *,
        fps: int = 25,
        zoom_factor: float = 2.0,
        ramp_sec: float = 0.5,
        started_at: float | None = None,
    ) -> None:
        self.viewport = dict(viewport)
        self.fps = fps
        self.zoom_factor = zoom_factor
        self.ramp_sec = ramp_sec
        self.started_at = time.monotonic() if started_at is None else started_at
        self.events: list[dict[str, Any]] = []
        self._zoomed = False

    def attach(self, context: Any) -> None:
        context.expose_binding("__recordZoomEvent", self._record_event)
        context.add_init_script(ZOOM_INIT_SCRIPT)

    def _record_event(self, source: Any, x: float, y: float) -> str:
        event_type = "out" if self._zoomed else "in"
        self._zoomed = not self._zoomed
        width = self.viewport["width"]
        height = self.viewport["height"]
        px = min(max(float(x), 0.0), float(width - 1))
        py = min(max(float(y), 0.0), float(height - 1))
        self.events.append({
            "t": round(max(0.0, time.monotonic() - self.started_at), 3),
            "x": round(px, 2),
            "y": round(py, 2),
            "type": event_type,
        })
        return event_type

    def write_sidecar(self, video_path: str | Path) -> Path | None:
        """Write <video>.zoom.json only if at least one event was captured."""
        if not self.events:
            return None
        video_path = Path(video_path)
        sidecar_path = Path(str(video_path) + ".zoom.json")
        payload = {
            "viewport": self.viewport,
            "fps": self.fps,
            "zoom_factor": self.zoom_factor,
            "ramp_sec": self.ramp_sec,
            "events": self.events,
        }
        temporary = Path(str(sidecar_path) + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(sidecar_path)
        return sidecar_path
