import json
from unittest.mock import Mock

import pytest

from impressum import (
    build_postal_address, find_impressum_url, html_to_visible_text,
    normalize_website_url, optimize_impressum_text, _validate_payload,
)


def test_normalize_url_adds_https_and_preserves_scheme():
    assert normalize_website_url("nutrimmun.de") == "https://nutrimmun.de"
    assert normalize_website_url("http://example.org") == "http://example.org"
    assert normalize_website_url("  ") is None


def test_find_impressum_prefers_visible_text_and_resolves_relative_url():
    html = '<a href="/legal">Impressum</a><a href="/imprint">Legal</a>'
    assert find_impressum_url("https://example.org/path", html) == "https://example.org/legal"


def test_find_impressum_falls_back_to_href():
    assert find_impressum_url("https://example.org", '<a href="/imprint">Legal info</a>') == "https://example.org/imprint"


def test_html_cleanup_removes_scripts_navigation_and_footer():
    html = '<header>Menu</header><nav>Home</nav><main><h1>Impressum</h1><p>ACME GmbH</p></main><script>secret()</script><footer>Footer</footer>'
    text = html_to_visible_text(html)
    assert "Impressum" in text and "ACME GmbH" in text
    assert "secret" not in text and "Footer" not in text and "Home" not in text


def test_optimizer_leaves_short_text_unchanged():
    source = "Impressum\nACME GmbH\nEmail: info@example.org"
    assert optimize_impressum_text(source, 1000) == source


def test_optimizer_cuts_long_head_and_tail_but_keeps_legal_signals():
    source = "Navigation\n" * 500 + "Impressum\nACME GmbH\nAm Markt 1\n12345 Berlin\n+49 30 123456\ninfo@acme.de\nHRB 12345\n" + "Footer links\n" * 500
    result = optimize_impressum_text(source, 2500)
    assert len(result) <= 2500
    assert "Impressum" in result
    assert "info@acme.de" in result or "HRB 12345" in result or "+49 30" in result


def test_payload_schema_and_email_normalization():
    data = _validate_payload({"company_name": "ACME", "email": "INFO@ACME.DE", "postal_address": {"city": "Berlin"}})
    assert data["email"] == "info@acme.de"
    assert data["postal_address"]["city"] == "Berlin"
    assert data["postal_address"]["street"] is None
    assert set(data) == {"company_name", "postal_address", "handelsregister", "vat_number", "phone", "email", "responsible_person"}


def test_build_postal_address():
    assert build_postal_address({"street": "Main St", "house_no": "12", "postcode": "10115", "city": "Berlin", "country": "Germany"}) == "Main St 12 10115 Berlin Germany"
    assert build_postal_address({}) is None


def test_invalid_deepseek_object_is_rejected():
    with pytest.raises(ValueError):
        _validate_payload(["not", "an", "object"])


def test_deepseek_client_sends_json_mode_and_parses_response(monkeypatch):
    from impressum import extract_with_deepseek

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": json.dumps({"company_name": "ACME GmbH", "postal_address": {"postcode": "10115", "city": "Berlin"}})}}]}

    class Session:
        def __init__(self):
            self.kwargs = None
        def post(self, url, **kwargs):
            self.kwargs = (url, kwargs)
            return Response()

    session = Session()
    result = extract_with_deepseek("Impressum ACME", api_key="test-key", session=session, retries=1)
    assert result["company_name"] == "ACME GmbH"
    assert session.kwargs[1]["json"]["response_format"] == {"type": "json_object"}
    assert session.kwargs[1]["headers"]["Authorization"] == "Bearer test-key"


def test_find_impressum_link_ignores_non_anchor_elements():
    html = '<div>Impressum</div><a href="/about">About</a>'
    assert find_impressum_url("https://example.org", html) is None


def test_payload_rejects_obfuscated_email():
    data = _validate_payload({
        "company_name": "nutrimmun GmbH",
        "email": "[email protected]",
    })
    assert data["email"] is None


def test_payload_accepts_and_normalizes_valid_email():
    data = _validate_payload({
        "company_name": "Barolo & Champagne GbR",
        "email": "CE@BAROLOANDCHAMPAGNE.COM",
    })
    assert data["email"] == "ce@baroloandchampagne.com"


def test_optimizer_preserves_responsible_person_after_register():
    source = """Anbieterkennzeichnung
ACME GmbH
Geschäftsführung
Alice Manager, Bob Manager
Am Markt 1
12345 Berlin
Telefon: +49 30 123456
Handelsregister HRB 12345
Inhaltlich Verantwortlicher gemäß § 55 RStV:
Carla Responsible
Musterstraße 7
10115 Berlin
"""

    result = optimize_impressum_text(source, 2000)

    assert "Handelsregister HRB 12345" in result
    assert "Inhaltlich Verantwortlicher" in result
    assert "Carla Responsible" in result
    assert "Musterstraße 7" in result
    assert "10115 Berlin" in result
