"""Task 5 one-company runner: Magento checkout, QWFV address entry and video upload.

This runner is deliberately separate from Task 4. It never submits the order and
starts recording only after the checkout address form is visible.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from playwright.async_api import async_playwright

import magento_cart_agent as task4
from enrich_companies import load_dotenv, process_company
from task5_capture import (
    CDPScreencastRecorder, CURSOR_OVERLAY_SCRIPT, address_form_visible,
    upload_video,
)
from task5_data import (
    fill_missing_address_from_raw_json, missing_address_fields,
    select_companies_without_ready_video,
)

LOG = logging.getLogger("task5_runner")


def _normalize_address_value(value: str) -> str:
    """Normalize accents and common German street abbreviations for comparison."""
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.replace("ß", "ss")
    value = re.sub(r"[^a-z0-9]+", "", value)
    if value.endswith("str"):
        value = value[:-3] + "strasse"
    return value


def _address_values_match(expected: str, actual: str) -> bool:
    """Require an exact normalized address match; never accept a substring."""
    return _normalize_address_value(expected) == _normalize_address_value(actual)


async def _select_country(page, country: str) -> bool:
    """Select a country using either its English/German label or ISO code."""
    locator = await _visible_locator(page, [
        'select[name="country_id"]',
        'select[name*="country"]',
    ])
    if locator is None:
        return False

    aliases = {
        "germany": {"germany", "deutschland", "de"},
        "deutschland": {"germany", "deutschland", "de"},
    }
    wanted = _normalize_address_value(country)
    candidates = aliases.get(wanted, {wanted})
    try:
        options = locator.locator("option")
        for index in range(await options.count()):
            option = options.nth(index)
            label = (await option.inner_text()).strip()
            value = (await option.get_attribute("value") or "").strip()
            if any(_normalize_address_value(item) in candidates
                   for item in (label, value)):
                await locator.select_option(value=value)
                return True
    except Exception as exc:
        LOG.warning("Country selection failed for %r: %s", country, exc)
    return False


def _safe_name(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return value[:80] or "company"


async def _visible_locator(page, selectors: list[str]):
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible(timeout=500):
                return locator
        except Exception:
            continue
    return None


async def _type_slowly(page, selectors: list[str], value: str):
    locator = await _visible_locator(page, selectors)
    if locator is None:
        raise RuntimeError(f"Checkout field not found: {selectors[0]}")
    await locator.fill("")
    if await _current_value(locator):
        await locator.click()
        await locator.press("Control+A")
        await locator.press("Backspace")
    if await _current_value(locator):
        raise RuntimeError(f"Could not clear checkout field before typing: {selectors[0]}")
    await locator.press_sequentially(value, delay=600)
    await page.wait_for_timeout(700)
    return locator


async def _select_matching_suggestion(page, expected: str) -> bool:
    """Click a visible autocomplete option only when its text matches the value."""
    selectors = [
        '[role="listbox"] [role="option"]',
        '.ui-autocomplete:visible li',
        '[class*="autocomplete"]:visible [role="option"]',
        '[class*="suggest"]:visible li',
    ]
    expected_norm = " ".join(expected.casefold().split())
    for selector in selectors:
        try:
            options = page.locator(selector)
            count = min(await options.count(), 12)
            for index in range(count):
                option = options.nth(index)
                if not await option.is_visible():
                    continue
                text = " ".join((await option.inner_text()).casefold().split())
                if expected_norm and expected_norm in text:
                    await option.click()
                    await page.wait_for_timeout(650)
                    return True
        except Exception:
            continue
    return False


async def _current_value(locator) -> str:
    try:
        return (await locator.input_value()).strip()
    except Exception:
        return ""


async def _fill_checkout_address(page, company: dict) -> dict[str, str]:
    """Type address fields slowly to trigger QWFV; never click Place Order."""
    country = str(company.get("country") or "").strip()
    if country and not await _select_country(page, country):
        LOG.warning("Could not select country option %r", country)

    postcode = str(company.get("postcode") or "").strip()
    city = str(company.get("city") or "").strip()
    street = str(company.get("street") or "").strip()
    house_no = str(company.get("house_no") or "").strip()

    postcode_loc = await _type_slowly(
        page, ['input[name="postcode"]', 'input[name*="postcode"]'], postcode
    )
    await _select_matching_suggestion(page, postcode)

    city_loc = await _visible_locator(page, ['input[name="city"]', 'input[name*="city"]'])
    if city_loc is None:
        raise RuntimeError("Checkout city field was not found.")
    if not _address_values_match(city, await _current_value(city_loc)):
        city_loc = await _type_slowly(
            page, ['input[name="city"]', 'input[name*="city"]'], city
        )
        await _select_matching_suggestion(page, city)

    street_loc = await _type_slowly(
        page, ['input[name="street[0]"]', 'input[name="street"]', 'input[name*="street"]'],
        street,
    )
    await _select_matching_suggestion(page, street)

    house_loc = await _visible_locator(page, [
        'input[name="street[1]"]', 'input[name="house_no"]',
        'input[name*="house"]',
    ])
    if house_loc is not None:
        await house_loc.fill("")
        await house_loc.press_sequentially(house_no, delay=600)

    await page.wait_for_timeout(800)
    return {
        "postcode": await _current_value(postcode_loc),
        "city": await _current_value(city_loc),
        "street": await _current_value(street_loc),
        "house_no": await _current_value(house_loc) if house_loc else "",
    }


async def _find_address_page(context, host: str, timeout: int):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for page in reversed(context.pages):
            try:
                page_host = urlparse(page.url).hostname or ""
                if task4.host_matches(page_host, host) and await address_form_visible(page):
                    return page
            except Exception:
                continue
        await asyncio.sleep(0.5)
    return None


async def run_one_company(company: dict, args) -> dict:
    url = task4.normalize_url(str(company.get("url") or company.get("web") or ""))
    if not urlparse(url).hostname:
        raise RuntimeError("Company has no valid website URL in url/web.")
    extension_dir = Path(args.extension_dir).expanduser().resolve()
    if not (extension_dir / "manifest.json").is_file():
        raise FileNotFoundError(f"QWFV extension manifest.json not found in {extension_dir}")

    # Keep each company in its own persistent Chrome profile so one shop's cart/cookies
    # can never leak into another company's checkout session.
    profile_dir = (
        Path(args.profile_dir).expanduser() / _safe_name(company["company_name"])
    ).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    port = task4.get_free_port()
    cdp_url = f"http://127.0.0.1:{port}"
    playwright = await async_playwright().start()
    context = browser = None
    result = {"company_name": company["company_name"], "url": url, "status": "error"}
    try:
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            viewport={"width": 1440, "height": 1000},
            args=[
                f"--remote-debugging-port={port}",
                "--remote-allow-origins=*",
                "--no-first-run",
                "--no-default-browser-check",
                f"--disable-extensions-except={extension_dir}",
                f"--load-extension={extension_dir}",
            ],
            ignore_default_args=["--disable-extensions"],
        )
        await task4.wait_for_cdp(port)
        browser = task4.Browser(cdp_url=cdp_url, keep_alive=True)
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
        await page.wait_for_timeout(1200)
        page_info = await task4.inspect_page(page)
        if page_info.get("cloudflare_text") or page_info.get("challenge_element"):
            raise RuntimeError("Cloudflare/CAPTCHA challenge detected; stopping without bypass.")
        if page_info.get("platform") != "Magento":
            raise RuntimeError(f"Expected Magento checkout, detected {page_info.get('platform')}.")

        task4.CURRENT_URL = url
        agent = task4.Agent(
            task=(
                task4.build_task_prompt(url)
                + "\n\nTASK 5 CART SAFETY OVERRIDE: Before adding any product, inspect the "
                  "current cart. If it already contains at least one product, DO NOT add "
                  "another product and DO NOT change existing quantities; verify the existing "
                  "cart and proceed to checkout. Only add one suitable product if the cart "
                  "is completely empty. Never remove items and never submit an order."
            ),
            llm=task4.resolve_model(SimpleNamespace(
                llm="auto", model=args.model, api_key=None
            )),
            browser=browser,
            tools=task4.make_tools(cdp_url),
        )
        try:
            history = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
            result["checkout_navigation_report"] = (
                history.final_result()
                if callable(getattr(history, "final_result", None))
                else str(history)
            )
        finally:
            await agent.close()

        checkout_page = await _find_address_page(
            context, urlparse(url).hostname or "", args.form_timeout
        )
        if checkout_page is None:
            raise RuntimeError(
                "Magento shipping address form did not become visible; no recording was started."
            )

        # Observe QWFV requests during address entry without logging headers or tokens.
        qaddress_responses = []

        def observe_response(response):
            if "qaddress.com" in response.url.lower():
                qaddress_responses.append({
                    "status": response.status,
                    "url": response.url.split("?", 1)[0],
                })

        checkout_page.on("response", observe_response)
        await checkout_page.evaluate(CURSOR_OVERLAY_SCRIPT)
        recording_root = Path(args.recording_dir).expanduser().resolve()
        recording_root.mkdir(parents=True, exist_ok=True)
        video_path = recording_root / f"{_safe_name(company['company_name'])}.webm"
        with __import__("tempfile").TemporaryDirectory(prefix="task5-frames-") as frame_dir:
            recorder = CDPScreencastRecorder(
                checkout_page, Path(frame_dir), fps=args.fps
            )
            await recorder.start()
            filled = await _fill_checkout_address(checkout_page, company)
            recorded_path = await recorder.stop(video_path)

        if not qaddress_responses:
            raise RuntimeError(
                "No QAddress service response was observed while typing the address. "
                "The QWFV extension may be inactive or not authorized; video kept locally and not uploaded."
            )
        failed_qaddress = [item for item in qaddress_responses
                           if item["status"] < 200 or item["status"] >= 300]
        if failed_qaddress:
            raise RuntimeError(
                "QAddress service returned a non-success status; video kept locally and not uploaded: "
                + json.dumps(failed_qaddress, ensure_ascii=False)
            )

        expected = {
            "postcode": str(company.get("postcode") or "").strip(),
            "city": str(company.get("city") or "").strip(),
            "street": str(company.get("street") or "").strip(),
            "house_no": str(company.get("house_no") or "").strip(),
        }
        mismatches = {
            key: {"expected": expected[key], "actual": filled.get(key, "")}
            for key in expected if expected[key] and not
            _address_values_match(expected[key], filled.get(key, ""))
        }
        if mismatches:
            raise RuntimeError(
                "Address fields did not match the database values; video kept locally "
                f"but not uploaded. Differences: {json.dumps(mismatches, ensure_ascii=False)}"
            )

        payload = await asyncio.to_thread(
            task5_upload, args.upload_url, company["company_name"], recorded_path
        )
        result.update({
            "status": "success",
            "filled_address": filled,
            "qaddress_responses": qaddress_responses,
            "upload": payload,
            "video_path": str(recorded_path),
            "order_submitted": False,
        })
        return result
    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                LOG.exception("Browser-Use disconnect failed")
        if context is not None:
            await context.close()
        await playwright.stop()


def task5_upload(upload_url: str, company_name: str, video_path: Path):
    return upload_video(upload_url, company_name, video_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Internship Task 5 for one Magento company; never submit an order."
    )
    parser.add_argument("--company", help="exact company name; defaults to first eligible company")
    parser.add_argument("--extension-dir", required=True, help="path to extracted QWFV extension")
    parser.add_argument("--profile-dir", default="task5_chrome_profile")
    parser.add_argument("--recording-dir", default="task5_recordings")
    parser.add_argument("--upload-url", default=os.getenv(
        "TASK5_UPLOAD_URL", "http://127.0.0.1:8000/upload"
    ))
    parser.add_argument("--model", default=os.getenv(
        "MAGENTO_MODEL", os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
    ))
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=35)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--form-timeout", type=int, default=90)
    parser.add_argument("--fps", type=int, default=10)
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(args.env_file)

    if args.limit != 1:
        parser.error("Task 5 currently permits only --limit 1 until the first-company test is approved.")
    companies = select_companies_without_ready_video(args.company, limit=1)
    if not companies:
        print("[INFO] No eligible company without a processed video.")
        return 0
    company = companies[0]

    missing = missing_address_fields(company)
    if missing:
        fill_missing_address_from_raw_json(company["id"])
        companies = select_companies_without_ready_video(args.company, limit=1)
        company = companies[0]
        missing = missing_address_fields(company)
    if missing:
        LOG.info("Task 3 Impressum extraction needed for missing fields: %s", missing)
        process_company(company)
        fill_missing_address_from_raw_json(company["id"])
        companies = select_companies_without_ready_video(args.company, limit=1)
        company = companies[0]
        missing = missing_address_fields(company)
    if missing:
        LOG.error("Cannot run Task 5; address is still incomplete: %s", missing)
        return 2

    result = asyncio.run(run_one_company(company, args))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
