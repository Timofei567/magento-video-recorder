"""Read-only discovery of eligible Magento shops for Internship Task 5.

Visits company homepages only. It does not add products, open checkout, enter data,
write to PostgreSQL, or start a recording.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from urllib.parse import urlparse

from playwright.async_api import async_playwright

import magento_cart_agent as task4
from enrich_companies import load_dotenv
from task5_data import select_companies_without_ready_video


async def discover(limit: int, timeout: int) -> list[dict]:
    companies = select_companies_without_ready_video(limit=limit)
    results: list[dict] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            for company in companies:
                url = task4.normalize_url(str(company.get("url") or company.get("web") or ""))
                item = {
                    "id": company["id"],
                    "company_name": company["company_name"],
                    "url": url,
                    "platform": "unknown",
                    "status": "not_checked",
                }
                if not urlparse(url).hostname:
                    item["status"] = "invalid_url"
                    results.append(item)
                    continue
                try:
                    response = await page.goto(
                        url, wait_until="domcontentloaded", timeout=timeout * 1000
                    )
                    await page.wait_for_timeout(900)
                    info = await task4.inspect_page(page)
                    item["platform"] = info.get("platform") or "unknown"
                    if info.get("cloudflare_text") or info.get("challenge_element"):
                        item["status"] = "blocked"
                    elif response is not None and response.status >= 400:
                        item["status"] = f"http_{response.status}"
                    elif item["platform"] == "Magento":
                        item["status"] = "eligible_magento"
                    else:
                        item["status"] = "other_platform"
                except Exception as exc:
                    item["status"] = "inspection_error"
                    item["error"] = f"{type(exc).__name__}: {exc}"
                results.append(item)
        finally:
            await browser.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only homepage scan for eligible Magento companies"
    )
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--timeout", type=int, default=25)
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    load_dotenv(args.env_file)
    results = asyncio.run(discover(args.limit, args.timeout))
    print(json.dumps(results, ensure_ascii=False, indent=2))
    matches = [item for item in results if item["status"] == "eligible_magento"]
    print(f"\n[SUMMARY] {len(matches)} eligible Magento shop(s) found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
