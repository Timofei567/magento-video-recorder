"""Regression tests for strict Task 5 checkout address validation."""

from task5_runner import _address_values_match


def test_city_must_match_exactly_not_as_substring():
    assert _address_values_match("Grünhain-Beierfeld", "Grünhain-Beierfeld")
    assert not _address_values_match(
        "Grünhain-Beierfeld",
        "Grünhain-Beierfeldrünhain-Beierfeld",
    )


def test_address_comparison_normalizes_accents_and_case():
    assert _address_values_match("Grünhain-Beierfeld", "grunhain-beierfeld")


def test_street_comparison_accepts_german_str_abbreviation():
    assert _address_values_match("Bahnhofstraße", "Bahnhofstr.")
