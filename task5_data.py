"""Safe database helpers for Internship Task 5.

This module leaves Task 3 enrichment and Task 4 browser automation unchanged.
It selects companies without an uploaded video and fills only blank address
columns from the structured postal_address stored in Task 3 raw_json.
"""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
from typing import Any

from psycopg2.extras import RealDictCursor

from enrich_companies import db_connection, load_dotenv


def normalize_address_value(value: str) -> str:
    """Normalize accents and common German street abbreviations for comparison."""
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.replace("ß", "ss")
    value = re.sub(r"[^a-z0-9]+", "", value)
    if value.endswith("str"):
        value = value[:-3] + "strasse"
    return value


def address_values_match(expected: str, actual: str) -> bool:
    """Require an exact normalized address match; never accept a substring."""
    return normalize_address_value(expected) == normalize_address_value(actual)


def select_companies_without_ready_video(
    company_name: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Select companies with no non-empty source video_url."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be a positive integer")

    clauses = ["""NOT EXISTS (
        SELECT 1 FROM videos v
        WHERE v.company_name = c.company_name
          AND NULLIF(BTRIM(v.video_url), '') IS NOT NULL
    )"""]
    params: list[Any] = []
    if company_name:
        clauses.append("c.company_name = %s")
        params.append(company_name)

    sql = """
        SELECT c.id, c.company_name, c.url, c.web, c.language, c.country,
               c.postcode, c.city, c.street, c.house_no, c.status,
               c.impressum_url, c.raw_json
        FROM companies c
        WHERE """ + " AND ".join(clauses) + " ORDER BY c.id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    with db_connection() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]


def missing_address_fields(company: dict[str, Any]) -> list[str]:
    """Return address fields absent from the imported company row."""
    return [
        field for field in ("postcode", "city", "street", "house_no")
        if not str(company.get(field) or "").strip()
    ]


def fill_missing_address_from_raw_json(company_id: int) -> dict[str, str | None]:
    """Fill blank address columns from raw_json without overwriting existing values."""
    with db_connection() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """UPDATE companies
                   SET postcode = COALESCE(NULLIF(BTRIM(postcode), ''),
                       NULLIF(BTRIM(raw_json #>> '{postal_address,postcode}'), '')),
                       city = COALESCE(NULLIF(BTRIM(city), ''),
                       NULLIF(BTRIM(raw_json #>> '{postal_address,city}'), '')),
                       street = COALESCE(NULLIF(BTRIM(street), ''),
                       NULLIF(BTRIM(raw_json #>> '{postal_address,street}'), '')),
                       house_no = COALESCE(NULLIF(BTRIM(house_no), ''),
                       NULLIF(BTRIM(raw_json #>> '{postal_address,house_no}'), '')),
                       updated_at = NOW()
                   WHERE id = %s
                   RETURNING postcode, city, street, house_no""",
                (company_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise LookupError(f"Company id {company_id} was not found")
            return dict(row)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect companies without an uploaded Task 5 video"
    )
    parser.add_argument("--company", help="select one company by exact name")
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument(
        "--fill-from-existing-extraction", action="store_true",
        help="fill blank address fields from existing Task 3 raw_json",
    )
    args = parser.parse_args(argv)
    load_dotenv()
    rows = select_companies_without_ready_video(args.company, args.limit)
    print(f"[INFO] {len(rows)} eligible company row(s)")
    for row in rows:
        print(json.dumps({
            "id": row["id"],
            "company_name": row["company_name"],
            "missing_address_fields": missing_address_fields(row),
            "has_existing_impressum_extraction": bool(row.get("raw_json")),
        }, ensure_ascii=False))
        if args.fill_from_existing_extraction:
            updated = fill_missing_address_from_raw_json(row["id"])
            print("[ADDRESS] " + json.dumps(updated, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
