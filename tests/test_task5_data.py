"""Unit tests for Task 5 address helper logic."""
from task5_data import missing_address_fields


def test_missing_address_fields_returns_only_blank_values():
    company = {
        "postcode": "10115",
        "city": "",
        "street": None,
        "house_no": "12a",
    }
    assert missing_address_fields(company) == ["city", "street"]


def test_missing_address_fields_treats_whitespace_as_blank():
    assert missing_address_fields({
        "postcode": " ",
        "city": None,
        "street": "Main Street",
        "house_no": "1",
    }) == ["postcode", "city"]


def test_missing_address_fields_handles_all_missing():
    assert missing_address_fields({}) == [
        "postcode", "city", "street", "house_no"
    ]


def test_company_selection_uses_uploaded_video_url_not_processed_url(monkeypatch):
    from contextlib import contextmanager
    import task5_data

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

    monkeypatch.setattr(task5_data, "db_connection", fake_connection)
    assert task5_data.select_companies_without_ready_video(limit=1) == []
    assert "v.video_url" in captured["sql"]
    assert "v.processed_video_url" not in captured["sql"]
    assert captured["params"] == [1]
