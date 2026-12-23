"""Tests for the single-file Internship Task 5 implementation."""
import asyncio
from contextlib import contextmanager
from pathlib import Path

import pytest

import capture_address_video as task5


class FakePage:
    def __init__(self, value):
        self.value = value

    async def evaluate(self, _script):
        return self.value


def test_address_form_visible_requires_checkout_address_fields():
    assert asyncio.run(task5.address_form_visible(FakePage(True))) is True
    assert asyncio.run(task5.address_form_visible(FakePage(False))) is False


def test_address_form_detection_fails_closed_on_page_error():
    class BrokenPage:
        async def evaluate(self, _script):
            raise RuntimeError("page closed")

    assert asyncio.run(task5.address_form_visible(BrokenPage())) is False


def test_upload_requires_video_url(tmp_path, monkeypatch):
    video = tmp_path / "capture.webm"
    video.write_bytes(b"webm-data")

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "company_name": "Example GmbH",
                "video_url": "http://localhost/media/source.webm",
            }

    def fake_post(url, **kwargs):
        assert url == "http://localhost:8000/upload"
        assert kwargs["data"] == {"company_name": "Example GmbH"}
        assert kwargs["files"]["file"][0] == "capture.webm"
        return Response()

    monkeypatch.setattr(task5.requests, "post", fake_post)
    result = task5.upload_video(
        "http://localhost:8000/upload", "Example GmbH", video
    )
    assert result["video_url"].endswith("source.webm")


def test_upload_rejects_empty_video(tmp_path):
    video = tmp_path / "empty.webm"
    video.write_bytes(b"")
    with pytest.raises(FileNotFoundError):
        task5.upload_video("http://localhost:8000/upload", "Example GmbH", video)


def test_upload_rejects_missing_video_url(tmp_path, monkeypatch):
    video = tmp_path / "capture.webm"
    video.write_bytes(b"webm-data")

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"company_name": "Example GmbH"}

    monkeypatch.setattr(task5.requests, "post", lambda *a, **k: Response())
    with pytest.raises(RuntimeError, match="video_url"):
        task5.upload_video("http://localhost:8000/upload", "Example GmbH", video)


def test_missing_address_fields_returns_only_blank_values():
    company = {
        "postcode": "10115",
        "city": "",
        "street": None,
        "house_no": "12a",
    }
    assert task5.missing_address_fields(company) == ["city", "street"]


def test_missing_address_fields_treats_whitespace_as_blank():
    assert task5.missing_address_fields({
        "postcode": " ",
        "city": None,
        "street": "Main Street",
        "house_no": "1",
    }) == ["postcode", "city"]


def test_missing_address_fields_handles_all_missing():
    assert task5.missing_address_fields({}) == [
        "postcode", "city", "street", "house_no"
    ]


def test_company_selection_uses_uploaded_video_url_not_processed_url(monkeypatch):
    captured = {}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

        def fetchall(self):
            return []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self, **kwargs):
            return Cursor()

    @contextmanager
    def fake_connection():
        yield Connection()

    monkeypatch.setattr(task5, "db_connection", fake_connection)
    assert task5.select_companies_without_ready_video(limit=1) == []
    assert "v.video_url" in captured["sql"]
    assert "v.processed_video_url" not in captured["sql"]
    assert captured["params"] == [1]


def test_address_match_rejects_duplicated_city_substring():
    assert task5.address_values_match("Grünhain-Beierfeld", "Grünhain-Beierfeld")
    assert not task5.address_values_match(
        "Grünhain-Beierfeld",
        "Grünhain-Beierfeldrünhain-Beierfeld",
    )


def test_address_match_normalizes_accents_and_case():
    assert task5.address_values_match("Grünhain-Beierfeld", "grunhain-beierfeld")


def test_address_match_accepts_german_street_abbreviation():
    assert task5.address_values_match("Bahnhofstraße", "Bahnhofstr.")
