"""Enrich companies in PostgreSQL with legally relevant Impressum data."""
from __future__ import annotations

import argparse
import os
import time
from enum import IntEnum
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import RealDictCursor, Json

from impressum import (
    DeepSeekError, FetchError, build_postal_address, extract_with_deepseek,
    fetch_impressum, normalize_website_url, optimize_impressum_text,
)


class Status(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


def load_dotenv(path=".env"):
    """Small stdlib-only .env loader; existing process variables win."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def get_connection():
    return psycopg2.connect(
        host=os.environ["DB_HOST"], port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"], connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "5")),
    )


@contextmanager
def db_connection():
    conn = get_connection()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def select_companies(company=None, limit=None, status=None):
    clauses, params = [], []
    if company:
        clauses.append("company_name = %s")
        params.append(company)
    if status is not None:
        clauses.append("status = %s")
        params.append(status)
    elif not company:
        clauses.append("(status IS NULL OR status <> 0)")
    sql = "SELECT id, company_name, web FROM companies"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    with db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def save_status_only(company_id, status, imprint_url=None):
    """Record an early failure without erasing any previous enrichment data."""
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE companies SET impressum_url = COALESCE(%s, impressum_url),
                         status = %s, updated_at = NOW() WHERE id = %s""",
                        (imprint_url, int(status), company_id))


def save_result(company_id, imprint_url, data, status):
    address = data.get("postal_address") if data else None
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE companies SET
                    impressum_url = %s, legal_name = COALESCE(%s, company_name), postal_address = %s,
                    handelsregister = %s, vat_number = %s, phone = %s, email = %s,
                    responsible_person = %s, raw_json = %s, status = %s, updated_at = NOW()
                WHERE id = %s
            """, (
                imprint_url,
                (data or {}).get("company_name"), build_postal_address(address),
                (data or {}).get("handelsregister"), (data or {}).get("vat_number"),
                (data or {}).get("phone"), (data or {}).get("email"),
                (data or {}).get("responsible_person"), Json(data) if data is not None else None,
                int(status), company_id,
            ))


def process_company(company):
    name = company["company_name"]
    website = company.get("web")
    if not (website or "").strip():
        save_status_only(company["id"], Status.NO_WEBSITE)
        print(f"[{Status.NO_WEBSITE}] {name}: no website")
        return Status.NO_WEBSITE
    try:
        normalized = normalize_website_url(website)
        imprint_url, visible_text = fetch_impressum(normalized)
        if not imprint_url:
            save_status_only(company["id"], Status.NO_IMPRESSUM_LINK_FOUND)
            print(f"[{Status.NO_IMPRESSUM_LINK_FOUND}] {name}: no Impressum link on {normalized}")
            return Status.NO_IMPRESSUM_LINK_FOUND
        optimized = optimize_impressum_text(visible_text or "")
        before_tokens, after_tokens = len(visible_text or "") // 4, len(optimized) // 4
        print(f"[TOKENS] {name}: {len(visible_text or '')} chars (~{before_tokens} tokens) -> {len(optimized)} chars (~{after_tokens} tokens)")
        data = extract_with_deepseek(optimized)
        values = [data.get("company_name"), *(data.get("postal_address") or {}).values(), data.get("handelsregister"), data.get("vat_number"), data.get("phone"), data.get("email"), data.get("responsible_person")]
        if not any(value and str(value).strip() for value in values):
            status = Status.PARSING_FAILED
        else:
            addr = data.get("postal_address") or {}
            complete = all((addr.get(k) or "").strip() for k in ("postcode", "city", "street", "house_no"))
            status = Status.OK if complete else Status.ADDRESS_INCOMPLETE
        save_result(company["id"], imprint_url, data, status)
        print(f"[{int(status)}] {name}: enrichment complete ({imprint_url})")
        return status
    except (FetchError, DeepSeekError, requests_error_types()) as exc:  # noqa: F821
        save_status_only(company["id"], Status.ERROR)
        print(f"[{Status.ERROR}] {name}: {exc}")
        return Status.ERROR
    except Exception as exc:
        save_status_only(company["id"], Status.ERROR)
        print(f"[{Status.ERROR}] {name}: unexpected error: {exc}")
        return Status.ERROR


def requests_error_types():
    # Keep requests optional at module import time for CLI argument/help use.
    import requests
    return requests.RequestException


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Extract company data from website Impressum pages")
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--limit", type=int, help="process at most N rows")
    parser.add_argument("--status", type=int, choices=range(6), help="process only rows with this status")
    args = parser.parse_args()
    companies = select_companies(args.company, args.limit, args.status)
    print(f"[INFO] {len(companies)} company row(s) selected")
    for index, company in enumerate(companies):
        process_company(company)
        if index + 1 < len(companies):
            time.sleep(float(os.getenv("ENRICH_REQUEST_DELAY", "1.0")))


if __name__ == "__main__":
    main()
