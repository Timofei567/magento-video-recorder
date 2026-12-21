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
