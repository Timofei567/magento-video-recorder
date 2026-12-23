"""Task 5 one-company runner: Magento checkout, QWFV address entry and video upload.

This runner is deliberately separate from Task 4. It never submits the order and
starts recording only after the checkout address form is visible.
"""
from __future__ import annotations

import base64
import shutil
import subprocess
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

import requests
from psycopg2.extras import RealDictCursor

from enrich_companies import db_connection

import argparse
import asyncio
import json
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from playwright.async_api import Page, async_playwright

import magento_cart_agent as task4
from enrich_companies import load_dotenv, process_company

LOG = logging.getLogger("capture_address_video")

# Task 5 implementation and helpers are kept in this single deliverable file.
CURSOR_OVERLAY_SCRIPT = r"""
(() => {
  if (window.__task5CursorInstalled) return;
  window.__task5CursorInstalled = true;
  const cursor = document.createElement('div');
  cursor.id = '__task5_visible_cursor';
  Object.assign(cursor.style, {
    position: 'fixed', left: '0', top: '0', width: '18px', height: '18px',
    border: '2px solid #fff', borderRadius: '50%',
    background: 'rgba(220, 38, 38, .72)', boxShadow: '0 0 0 2px #111',
    pointerEvents: 'none', zIndex: '2147483647',
    transform: 'translate(-50%, -50%)', display: 'none'
  });
  document.documentElement.appendChild(cursor);
  window.addEventListener('mousemove', event => {
    cursor.style.left = event.clientX + 'px';
    cursor.style.top = event.clientY + 'px';
    cursor.style.display = 'block';
  }, {passive: true, capture: true});
  window.addEventListener('mouseout', event => {
    if (!event.relatedTarget) cursor.style.display = 'none';
  }, {passive: true, capture: true});
})();
"""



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



async def address_form_visible(page: Page) -> bool:
    """Conservative checkout-form check; requires several address-related fields."""
    try:
        return bool(await page.evaluate("""() => {
          const visible = el => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 &&
              s.visibility !== 'hidden' && s.display !== 'none';
          };
          const fields = [...document.querySelectorAll('input,select,textarea')]
            .filter(visible)
            .map(el => [
              el.name, el.id, el.autocomplete, el.getAttribute('aria-label'),
              el.getAttribute('placeholder'), el.labels ? [...el.labels].map(x => x.innerText).join(' ') : ''
            ].join(' ').toLowerCase()).join(' ');
          const hasStreet = /street|address/.test(fields);
          const hasPostcode = /postcode|postal|zip/.test(fields);
          const hasCity = /city|town/.test(fields);
          const hasCountry = /country/.test(fields);
          return hasStreet && hasPostcode && hasCity && hasCountry;
        }"""))
    except Exception:
        return False



class CDPScreencastRecorder:
    """Capture screencast frames from an already-open page, then encode WebM."""

    def __init__(self, page: Page, output_dir: Path, fps: int = 10):
        self.page = page
        self.output_dir = output_dir
        self.fps = fps
        self._session: Any = None
        self._frame_count = 0
        self._started_at: float | None = None
        self._error: Exception | None = None

    async def start(self) -> None:
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("FFmpeg is required for Task 5 video encoding.")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._session = await self.page.context.new_cdp_session(self.page)
        self._session.on("Page.screencastFrame", self._on_frame)
        await self._session.send("Page.startScreencast", {
            "format": "jpeg", "quality": 82,
            "maxWidth": 1440, "maxHeight": 1000, "everyNthFrame": 1,
        })
        self._started_at = time.monotonic()

    def _on_frame(self, event: dict[str, Any]) -> None:
        try:
            self._frame_count += 1
            payload = base64.b64decode(event["data"])
            frame_path = self.output_dir / f"frame-{self._frame_count:08d}.jpg"
            frame_path.write_bytes(payload)
            session_id = event.get("sessionId")
            if session_id is not None and self._session is not None:
                import asyncio
                asyncio.create_task(self._session.send(
                    "Page.screencastFrameAck", {"sessionId": session_id}
                ))
        except Exception as exc:  # surfaced by stop()
            self._error = exc
            LOG.exception("Could not save a screencast frame")

    async def stop(self, output_path: Path) -> Path:
        if self._session is None:
            raise RuntimeError("Screencast was not started.")
        try:
            await self._session.send("Page.stopScreencast")
            await self.page.wait_for_timeout(350)
        finally:
            await self._session.detach()
            self._session = None
        if self._error:
            raise RuntimeError(f"Screencast frame capture failed: {self._error}") from self._error
        if self._frame_count < 2:
            raise RuntimeError("The address-form recording is too short (fewer than 2 frames).")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-framerate", str(self.fps),
            "-i", str(self.output_dir / "frame-%08d.jpg"),
            "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p",
            "-deadline", "good", "-cpu-used", "4", str(output_path),
        ]
        completed = subprocess.run(command, capture_output=True, text=True)
        if completed.returncode:
            raise RuntimeError(f"FFmpeg encoding failed: {completed.stderr[-2000:]}")
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create a non-empty WebM file.")
        return output_path



def upload_video(upload_url: str, company_name: str, video_path: Path,
                 timeout: int = 300) -> dict[str, Any]:
    """Upload to Flask /upload and require the source video_url from the task spec."""
    if not upload_url:
        raise ValueError("TASK5_UPLOAD_URL is not configured.")
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise FileNotFoundError(f"Video file is missing or empty: {video_path}")
    with video_path.open("rb") as handle:
        response = requests.post(
            upload_url,
            data={"company_name": company_name},
            files={"file": (video_path.name, handle, "video/webm")},
            timeout=timeout,
        )
    response.raise_for_status()
    payload = response.json()
    if payload.get("company_name") != company_name:
        raise RuntimeError("Upload service returned a different company name.")
    if not payload.get("video_url"):
        raise RuntimeError("Upload succeeded but video_url is empty.")
    return payload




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
    wanted = normalize_address_value(country)
    candidates = aliases.get(wanted, {wanted})
    try:
        options = locator.locator("option")
        for index in range(await options.count()):
            option = options.nth(index)
            label = (await option.inner_text()).strip()
            value = (await option.get_attribute("value") or "").strip()
            if any(normalize_address_value(item) in candidates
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
    if not address_values_match(city, await _current_value(city_loc)):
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
        result["qaddress_responses"] = qaddress_responses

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
        result["video_path"] = str(video_path)
        with __import__("tempfile").TemporaryDirectory(prefix="task5-frames-") as frame_dir:
            recorder = CDPScreencastRecorder(
                checkout_page, Path(frame_dir), fps=args.fps
            )
            await recorder.start()
            filled = await _fill_checkout_address(checkout_page, company)
            result["filled_address"] = filled
            recorded_path = await recorder.stop(video_path)

        result["autocomplete"] = {
            "service": "QWFV/QAddress",
            "requests": len(qaddress_responses),
            "all_successful": bool(qaddress_responses) and all(
                200 <= item["status"] < 300 for item in qaddress_responses
            ),
        }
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
            address_values_match(expected[key], filled.get(key, ""))
        }
        if mismatches:
            result["address_match"] = False
            result["address_mismatches"] = mismatches
            raise RuntimeError(
                "Address fields did not match the database values; video kept locally "
                f"but not uploaded. Differences: {json.dumps(mismatches, ensure_ascii=False)}"
            )

        payload = await asyncio.to_thread(
            upload_video, args.upload_url, company["company_name"], recorded_path
        )
        result.update({
            "status": "success",
            "filled_address": filled,
            "qaddress_responses": qaddress_responses,
            "address_match": True,
            "upload": payload,
            "video_path": str(recorded_path),
            "order_submitted": False,
        })
        return result
    except Exception as exc:
        result.update({
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture Magento checkout address videos; never submit an order."
    )
    parser.add_argument("--company", help="exact company name; defaults to first eligible company")
    parser.add_argument("--extension-dir", help="path to extracted QWFV extension (or set QWFV_EXTENSION_DIR in .env)")
    parser.add_argument("--profile-dir", default="task5_chrome_profile")
    parser.add_argument("--recording-dir", default="task5_recordings")
    parser.add_argument("--upload-url")
    parser.add_argument("--model")
    parser.add_argument("--limit", type=int, default=1, help="maximum eligible companies to process sequentially (default: 1)")
    parser.add_argument("--max-steps", type=int, default=35)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--form-timeout", type=int, default=90)
    parser.add_argument("--fps", type=int, default=10)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--results-file", default="task5_results.json", help="JSON file for per-company outcomes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(args.env_file)
    args.extension_dir = args.extension_dir or os.getenv("QWFV_EXTENSION_DIR")
    args.upload_url = args.upload_url or os.getenv(
        "TASK5_UPLOAD_URL", "http://127.0.0.1:8000/upload"
    )
    args.model = args.model or os.getenv(
        "MAGENTO_MODEL", os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
    )

    if not args.extension_dir:
        parser.error("Set QWFV_EXTENSION_DIR in .env or pass --extension-dir.")
    if args.limit < 1:
        parser.error("--limit must be a positive integer.")
    companies = select_companies_without_ready_video(args.company, limit=args.limit)
    if not companies:
        print("[INFO] No eligible company without a ready video.")
        return 0

    results_path = Path(args.results_file).expanduser()
    results_path.parent.mkdir(parents=True, exist_ok=True)
    all_successful = True

    for selected_company in companies:
        company = selected_company
        try:
            missing = missing_address_fields(company)
            if missing:
                fill_missing_address_from_raw_json(company["id"])
                refreshed = select_companies_without_ready_video(
                    company["company_name"], limit=1
                )
                if refreshed:
                    company = refreshed[0]
                missing = missing_address_fields(company)

            if missing:
                LOG.info(
                    "Task 3 Impressum extraction needed for missing fields: %s",
                    missing,
                )
                process_company(company)
                fill_missing_address_from_raw_json(company["id"])
                refreshed = select_companies_without_ready_video(
                    company["company_name"], limit=1
                )
                if refreshed:
                    company = refreshed[0]
                missing = missing_address_fields(company)

            if missing:
                raise RuntimeError(
                    "Address remains incomplete after Impressum extraction: "
                    + ", ".join(missing)
                )

            result = asyncio.run(run_one_company(company, args))
        except Exception as exc:
            all_successful = False
            LOG.exception("Task 5 failed for %s", company["company_name"])
            result = {
                "company_name": company["company_name"],
                "url": task4.normalize_url(
                    str(company.get("url") or company.get("web") or "")
                ),
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "order_submitted": False,
            }

        result["timestamp"] = datetime.now(timezone.utc).isoformat()
        previous = []
        if results_path.is_file():
            try:
                loaded = json.loads(results_path.read_text(encoding="utf-8"))
                previous = loaded if isinstance(loaded, list) else []
            except (OSError, json.JSONDecodeError):
                LOG.warning(
                    "Could not read existing results file %s; starting a new list",
                    results_path,
                )
        previous = [
            item for item in previous
            if item.get("company_name") != company["company_name"]
        ]
        previous.append(result)
        results_path.write_text(
            json.dumps(previous, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))

        if result.get("status") != "success":
            all_successful = False

    print(f"[RESULTS] Saved per-company results to {results_path}")
    return 0 if all_successful else 1


if __name__ == "__main__":
    raise SystemExit(main())
