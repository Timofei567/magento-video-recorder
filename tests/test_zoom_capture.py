import json
from pathlib import Path

from zoom_capture import ZoomEventRecorder


class FakeContext:
    def __init__(self):
        self.binding = None
        self.script = None

    def expose_binding(self, name, callback):
        assert name == "__recordZoomEvent"
        self.binding = callback

    def add_init_script(self, script):
        self.script = script


def test_context_receives_programmatic_hook_and_f5_script():
    context = FakeContext()
    recorder = ZoomEventRecorder({"width": 1280, "height": 720}, started_at=100.0)
    recorder.attach(context)

    assert context.binding == recorder._record_event
    assert "window.__zoomAt" in context.script
    assert 'event.key === "F5"' in context.script


def test_events_are_clamped_and_written_to_sidecar(tmp_path, monkeypatch):
    recorder = ZoomEventRecorder(
        {"width": 1280, "height": 720},
        started_at=100.0,
    )
    monkeypatch.setattr("zoom_capture.time.monotonic", lambda: 103.25)

    recorder._record_event(None, 1400, -20)
    recorder._record_event(None, 640, 360)

    video = tmp_path / "demo.webm"
    sidecar = recorder.write_sidecar(video)

    assert sidecar == Path(str(video) + ".zoom.json")
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload["viewport"] == {"width": 1280, "height": 720}
    assert payload["events"] == [
        {"t": 3.25, "x": 1279.0, "y": 0.0, "type": "in"},
        {"t": 3.25, "x": 640.0, "y": 360.0, "type": "out"},
    ]


def test_no_events_do_not_create_sidecar(tmp_path):
    recorder = ZoomEventRecorder({"width": 1280, "height": 720})
    video = tmp_path / "normal.webm"

    assert recorder.write_sidecar(video) is None
    assert not Path(str(video) + ".zoom.json").exists()
