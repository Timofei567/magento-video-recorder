"""Impressum discovery, visible-text cleanup, token reduction and DeepSeek extraction."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; CompanyImprintResearch/1.0; +https://example.org/bot)"
REQUEST_TIMEOUT = (8, 25)
MAX_TEXT_CHARS = int(os.getenv("IMPRESSUM_MAX_TEXT_CHARS", "8000"))

SYSTEM_PROMPT = '''You extract legally required company information (Impressum / Imprint) from website text.
Return ONLY one valid JSON object with exactly these keys and types:
{
  "company_name": "string or null",
  "postal_address": {"street": "string or null", "house_no": "string or null", "postcode": "string or null", "city": "string or null", "country": "string or null"},
  "handelsregister": "string or null",
  "vat_number": "string or null",
  "phone": "string or null",
  "email": "string or null",
  "responsible_person": "string or null"
}
Extract only information explicitly present in the supplied text. Never infer or invent missing values; use null. For responsible_person, extract the person explicitly identified as 'Inhaltlich Verantwortlicher' or otherwise responsible for the website content. Do not use company managing directors (Geschäftsführer) for this field unless they are also explicitly named as the content-responsible person. Keep phone in international format when available. Lowercase email. German VAT IDs usually start with DE and contain nine digits. Return valid JSON only.'''

JSON_SCHEMA: dict[str, Any] = {
    "company_name": None,
    "postal_address": {"street": None, "house_no": None, "postcode": None, "city": None, "country": None},
    "handelsregister": None,
    "vat_number": None,
    "phone": None,
    "email": None,
    "responsible_person": None,
}

HEADINGS = re.compile(
    r"\b(?:impressum|imprint|angaben\s+gem[aä][ßs]\s*§?\s*5\s*(?:tmg|ddg)|anbieter(?:kennzeichnung)?|diensteanbieter)\b",
    re.I,
)

PROVIDER_HEADING = re.compile(
    r"(?im)^\s*(?:gesetzliche\s+)?(?:anbieterkennzeichnung|anbieter)\s*:?\s*$"
)

TAIL_SIGNALS = [
    # German phone numbers, including domestic numbers beginning with 0.
    re.compile(r"(?<!\w)(?:\+49|0049|0)\s*[\d\s()/.-]{5,}\d", re.I),
    # German VAT IDs with optional spaces or separators.
    re.compile(r"\bDE\s*(?:\d[\s.-]*){8}\d\b", re.I),
    re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I),
    re.compile(r"\b(?:HRB|HRA)\s?\d+\b|Registergericht|Amtsgericht", re.I),
    re.compile(
        r"Inhaltlich\s+Verantwortlich(?:er)?|"
        r"Verantwortlich(?:e|er)?\s+(?:für|im Sinne)|"
        r"Vertreten\s+durch|Geschäftsführer",
        re.I,
    ),
]
BOILERPLATE = re.compile(
    r"^(?:men[uü]|datenschutz(?:erkl[aä]rung)?|privacy policy|agb|cookies?|cookie[- ]einstellungen|alle rechte vorbehalten|©\s*\d{4}|kontakt|startseite|home|shop|karriere|rechtliches)\s*$",
    re.I,
)


class FetchError(RuntimeError):
    """Website request or HTTP status failure."""


class DeepSeekError(RuntimeError):
    """DeepSeek transport, API, or response failure."""


def normalize_website_url(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    if not value:
        return None
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlsplit(value)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid website URL: {value}")
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
    return value


def _get(url: str, session: Optional[requests.Session] = None) -> requests.Response:
    client = session or requests
    try:
        response = client.get(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response
    except requests.RequestException as exc:
        raise FetchError(f"GET {url}: {exc}") from exc


def find_impressum_url(home_url: str, html: str) -> Optional[str]:
    soup = BeautifulSoup(html, "lxml")
    links = soup.find_all("a", href=True)
    # Prefer an exact visible label before inspecting href values.
    for link in links:
        label = " ".join(link.get_text(" ", strip=True).lower().split())
        if label in {"impressum", "imprint"}:
            return urljoin(home_url, link["href"].strip())
    for link in links:
        href = str(link.get("href", "")).strip()
        if re.search(r"impressum|imprint", href, re.I):
            return urljoin(home_url, href)
    return None


def fetch_impressum(website_url: str, session: Optional[requests.Session] = None) -> tuple[Optional[str], Optional[str]]:
    home_url = normalize_website_url(website_url)
    if not home_url:
        return None, None
    home = _get(home_url, session)
    imprint_url = find_impressum_url(home.url or home_url, home.text)
    if not imprint_url:
        return None, None
    page = _get(imprint_url, session)
    return page.url or imprint_url, html_to_visible_text(page.text)


def html_to_visible_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for node in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "form", "iframe"]):
        node.decompose()
    text = soup.get_text("\n", strip=True)
    lines = []
    previous = None
    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or BOILERPLATE.match(line):
            continue
        if line == previous:
            continue
        lines.append(line)
        previous = line
    return "\n".join(lines)


def optimize_impressum_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Extract company details and stop at the last relevant complete line."""
    if not text:
        return text

    provider = PROVIDER_HEADING.search(text)

    if provider:
        section = text[provider.start():]
        lines = section.splitlines()

        # Only inspect the company-details area, not the entire legal page.
        search_section = section[:2000]
        relevant_lines = []

        for index, line in enumerate(search_section.splitlines()):
            normalized = line.strip()
            if not normalized:
                continue

            is_phone = (
                re.search(r"(?i)\b(?:mobil|telefon|tel\.?|phone|fax)\b|^\s*T\s*:", normalized)
                and re.search(r"(?<!\w)(?:\+49|0049|0)\s*[\d\s()/.-]{5,}\d", normalized)
            )
            is_email = re.search(
                r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
                normalized,
                re.I,
            )
            is_vat = re.search(
                r"\bDE\s*(?:\d[\s.-]*){8}\d\b",
                normalized,
                re.I,
            )
            is_register = re.search(
                r"\b(?:HRB|HRA)\s*\d+\b|Handelsregister",
                normalized,
                re.I,
            )

            if is_phone or is_email or is_vat or is_register:
                relevant_lines.append(index)

        if relevant_lines:
            last_line = max(relevant_lines)

            # The content-responsible person may be listed after the
            # Handelsregister section. Search the entire provider section.
            for index, line in enumerate(lines):
                if re.search(
                    r"Inhaltlich\s+Verantwortlicher|"
                    r"Verantwortlich(?:e|er)?\s+(?:für|im Sinne)",
                    line,
                    re.I,
                ):
                    # Keep the heading, person's name and address lines.
                    last_line = max(last_line, min(index + 3, len(lines) - 1))
                    break

            candidate = "\n".join(lines[:last_line + 1]).strip()

            if candidate:
                if len(candidate) <= max_chars:
                    return candidate
                return _head_tail_fallback(candidate, max_chars)

    if len(text) <= max_chars:
        return text

    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not BOILERPLATE.match(line.strip())
    ]
    cleaned = "\n".join(lines)

    head = HEADINGS.search(cleaned)
    if not head:
        return _head_tail_fallback(cleaned, max_chars)

    matches = []
    for pattern in TAIL_SIGNALS:
        matches.extend(pattern.finditer(cleaned, head.start()))

    if not matches:
        return _head_tail_fallback(cleaned, max_chars)

    last_end = max(match.end() for match in matches)
    start = max(0, head.start() - 180)
    end = min(len(cleaned), last_end + 400)
    candidate = cleaned[start:end].strip()

    if not HEADINGS.search(candidate):
        return text

    if len(candidate) > max_chars:
        return _head_tail_fallback(candidate, max_chars)

    return candidate


def _head_tail_fallback(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    marker = "\n[...]\n"
    available = max(0, max_chars - len(marker))
    head = available // 2
    tail = available - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def _validate_payload(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("DeepSeek response is not a JSON object")
    result = {key: data.get(key) for key in JSON_SCHEMA}
    address = result.get("postal_address")
    if not isinstance(address, dict):
        address = {}
    result["postal_address"] = {key: address.get(key) for key in JSON_SCHEMA["postal_address"]}
    for key in ("company_name", "handelsregister", "vat_number", "phone", "email", "responsible_person"):
        value = result.get(key)
        result[key] = str(value).strip() if value is not None and str(value).strip() else None
    for key, value in list(result["postal_address"].items()):
        result["postal_address"][key] = str(value).strip() if value is not None and str(value).strip() else None
    if result["email"]:
        email = result["email"].strip().lower()
        if re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", email):
            result["email"] = email
        else:
            result["email"] = None
    return result


def extract_with_deepseek(text: str, api_key: Optional[str] = None, model: Optional[str] = None, retries: int = 3, session: Optional[requests.Session] = None) -> dict[str, Any]:
    key = api_key or os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise DeepSeekError("DEEPSEEK_API_KEY is not set")
    endpoint = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    payload = {
        "model": model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Extract the Impressum data from this text. Return the required JSON object.\n\n" + text},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    client = session or requests
    last_error: Optional[Exception] = None
    for attempt in range(retries):
        try:
            response = client.post(endpoint, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json=payload, timeout=60)
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("DeepSeek returned blank content")
            return _validate_payload(json.loads(content))
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise DeepSeekError(f"DeepSeek extraction failed after {retries} attempts: {last_error}") from last_error


def build_postal_address(address: Optional[dict[str, Any]]) -> Optional[str]:
    if not isinstance(address, dict):
        return None
    parts = [address.get(k) for k in ("street", "house_no", "postcode", "city", "country")]
    value = " ".join(str(part).strip() for part in parts if part and str(part).strip())
    return value or None
