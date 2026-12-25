"""Generate opaque, shareable URLs for companies with uploaded videos."""

import argparse
import hashlib
import hmac
import os

import psycopg2
from dotenv import load_dotenv


def generate_link_token(company_id, secret):
    """Return a deterministic HMAC-SHA256 token without exposing the company id."""
    if not secret:
        raise ValueError("VIDEO_LINK_SECRET must be configured.")
    return hmac.new(
        secret.encode("utf-8"),
        str(int(company_id)).encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def get_connection():
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ.get("DB_PORT", "5432")),
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT", "5")),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", help="Process only this exact company name.")
    parser.add_argument("--base-url", help="Public service URL; defaults to VIDEO_BASE_URL or http://localhost:8000.")
    parser.add_argument("--force", action="store_true", help="Regenerate tokens for companies that already have one.")
    parser.add_argument("--env-file", default=".env", help="Environment file (default: .env).")
    args = parser.parse_args()

    load_dotenv(args.env_file)
    secret = os.environ.get("VIDEO_LINK_SECRET", "")
    if not secret:
        parser.error("VIDEO_LINK_SECRET is required in the environment or .env.")
    base_url = (args.base_url or os.environ.get("VIDEO_BASE_URL") or "http://localhost:8000").rstrip("/")

    query = """
        SELECT c.id, c.company_name
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE NULLIF(BTRIM(v.video_url), '') IS NOT NULL
    """
    params = []
    if not args.force:
        query += " AND c.link_token IS NULL"
    if args.company:
        query += " AND c.company_name = %s"
        params.append(args.company)
    query += " ORDER BY c.id"

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            companies = cursor.fetchall()
            for company_id, company_name in companies:
                token = generate_link_token(company_id, secret)
                cursor.execute(
                    "UPDATE companies SET link_token = %s, updated_at = NOW() WHERE id = %s;",
                    (token, company_id),
                )
                print(f"{company_name}: {base_url}/watch?id={token}")

    if not companies:
        print("No companies need a shareable video link.")


if __name__ == "__main__":
    main()
