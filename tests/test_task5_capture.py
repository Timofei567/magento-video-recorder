"""Tests for Task 5 recording and upload helpers."""
import asyncio
from pathlib import Path

import pytest

from task5_capture import address_form_visible, upload_video


class FakePage:
    def __init__(self, value):
        self.value = value

    async def evaluate(self, _script):
        return self.value


def test_address_form_visible_requires_checkout_address_fields():
    assert asyncio.run(address_form_visible(FakePage(True))) is True
    assert asyncio.run(address_form_visible(FakePage(False))) is False


def test_address_form_detection_fails_closed_on_page_error():
    class BrokenPage:
        async def evaluate(self, _script):
            raise RuntimeError("page closed")

    assert asyncio.run(address_form_visible(BrokenPage())) is False


def test_upload_requires_processed_video_url(tmp_path, monkeypatch):
    video = tmp_path / "capture.webm"
    video.write_bytes(b"webm-data")

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "company_name": "Example GmbH",
                "video_url": "http://localhost/media/source.webm",
                "processed_video_url": "http://localhost/media/processed.webm",
            }

    def fake_post(url, **kwargs):
        assert url == "http://localhost:8000/upload"
        assert kwargs["data"] == {"company_name": "Example GmbH"}
        assert kwargs["files"]["file"][0] == "capture.webm"
        return Response()

    monkeypatch.setattr("task5_capture.requests.post", fake_post)
    result = upload_video(
        "http://localhost:8000/upload", "Example GmbH", video
    )
    assert result["processed_video_url"].endswith("processed.webm")


def test_upload_rejects_empty_video(tmp_path):
    video = tmp_path / "empty.webm"
    video.write_bytes(b"")
    with pytest.raises(FileNotFoundError):
        upload_video("http://localhost:8000/upload", "Example GmbH", video)


def test_upload_rejects_missing_processed_url(tmp_path, monkeypatch):
    video = tmp_path / "capture.webm"
    video.write_bytes(b"webm-data")

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"company_name": "Example GmbH"}

    monkeypatch.setattr("task5_capture.requests.post", lambda *a, **k: Response())
    with pytest.raises(RuntimeError, match="processed_video_url"):
        upload_video("http://localhost:8000/upload", "Example GmbH", video)
