#!/usr/bin/env python3
"""AI browser agent for inspecting shops, adding a product to cart and capturing checkout.

The Playwright-launched Chromium and Browser-Use share one persistent profile through CDP.
Cloudflare challenges are detected and reported; this script does not attempt to bypass them.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import socket
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from playwright.async_api import async_playwright, BrowserContext, Page

try:
    from browser_use import Agent, Browser, Tools
except ImportError as exc:  # pragma: no cover - helpful CLI error
    raise SystemExit("Install dependencies first: pip install -r requirements.txt") from exc

LOG = logging.getLogger("magento_cart_agent")
CURRENT_URL = ""


def normalize_url(url: str) -> str:
    url = url.strip()
    return url if "://" in url else "https://" + url


def read_urls(path: Path) -> list[str]:
    if not path.is_file():
        raise FileNotFoundError(f"URL input file not found: {path}")
    urls = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(normalize_url(line))
    return urls


def host_matches(candidate: str, current: str) -> bool:
    candidate = (candidate or "").lower().split(":")[0].rstrip(".")
    current = (current or "").lower().split(":")[0].rstrip(".")
    return bool(candidate and current and (
        candidate == current
        or candidate.endswith("." + current)
        or current.endswith("." + candidate)
    ))


def get_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def wait_for_cdp(port: int, timeout: float = 20.0) -> str:
    endpoint = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = await asyncio.to_thread(
                requests.get, endpoint + "/json/version", timeout=1.5
            )
            response.raise_for_status()
            if response.json().get("webSocketDebuggerUrl"):
                return endpoint
        except Exception as exc:
            last_error = exc
        await asyncio.sleep(0.25)
    raise TimeoutError(f"Chromium CDP endpoint did not become ready: {last_error}")


def build_stealth_script() -> str:
    return """
    (() => {
      Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
      Object.defineProperty(navigator, 'languages', {get: () => ['de-DE', 'de', 'en-US', 'en']});
      Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
      window.chrome = window.chrome || { runtime: {} };
    })();
    """


async def load_cookies(context: BrowserContext, path: str | None) -> None:
    if not path:
        return
    cookie_file = Path(path)
    payload = json.loads(cookie_file.read_text(encoding="utf-8"))
    cookies = payload.get("cookies", payload) if isinstance(payload, dict) else payload
    if not isinstance(cookies, list):
        raise ValueError("--cookies must point to a JSON list or a browser-export JSON object")
    if cookies:
        await context.add_cookies(cookies)


async def inspect_page(page: Page) -> dict[str, Any]:
    """Collect platform hints from the current page; this is detection, not URL routing."""
    return await page.evaluate("""() => {
      const html = document.documentElement?.outerHTML || '';
      const text = (document.body?.innerText || '').slice(0, 12000);
      const keys = [];
      try { for (let i=0; i<localStorage.length; i++) keys.push(localStorage.key(i) || ''); } catch (_) {}
      const signals = {
        magento: !!(window.requirejs || window.checkout || window.MAGE_VERSION ||
          document.querySelector('[data-mage-init]') || /Magento_[A-Za-z]+|mage-cache-storage|Magento_Ui/i.test(html)),
        shopify: !!window.Shopify || /cdn\\.shopify\\.com|shopify:/i.test(html) ||
          keys.some(k => k.startsWith('shopify')),
        woocommerce: /woocommerce|wp-content\\/|wp-json\\//i.test(html),
        shopware: !!window.shopware || /shopware/i.test(html),
        jtl: /jtl-/i.test(html)
      };
      let platform = 'unknown';
      if (signals.magento) platform = 'Magento';
      else if (signals.shopify) platform = 'Shopify';
      else if (signals.woocommerce) platform = 'WooCommerce';
      else if (signals.shopware) platform = 'Shopware';
      else if (signals.jtl) platform = 'JTL';
      const title = document.title || '';
      const body = text.toLowerCase();
      const cloudflareText = /just a moment|attention required|checking your browser|verify you are human|cloudflare/i.test(title + ' ' + text);
      const challengeElement = !!document.querySelector('#challenge-form, #challenge-running, [name="cf-turnstile-response"]');
      const cfCookie = document.cookie.split(';').some(c => /(?:^|\\s)(__cf_bm|cf_clearance)=/.test(c));
      return {
        platform, signals, title, page_text: text.slice(0, 2500),
        cloudflare_text: cloudflareText, challenge_element: challengeElement,
        cf_cookie: cfCookie, url: location.href
      };
    }""".replace("\\\\", "\\"))


async def detect_cloudflare(page: Page, response_markers: list[dict[str, Any]]) -> dict[str, Any]:
    info: dict[str, Any] = {"blocked": False, "markers": []}
    try:
        page_info = await inspect_page(page)
        if page_info["cloudflare_text"]:
            info["markers"].append("Cloudflare challenge/interstitial text")
        if page_info["challenge_element"]:
            info["markers"].append("Cloudflare challenge element")
        cookies = await page.context.cookies(page.url)
        if any(cookie.get("name") in {"__cf_bm", "cf_clearance"} for cookie in cookies):
            info["markers"].append("Cloudflare cookie (__cf_bm/cf_clearance)")
    except Exception as exc:
        LOG.debug("Could not inspect page for Cloudflare: %s", exc)
    if response_markers:
        info["markers"].extend(response_markers)
    info["blocked"] = bool(info["markers"])
    return info


async def read_cart_from_shared_browser(cdp_url: str, current_url: str) -> dict[str, Any]:
    """Independent cart read via CDP, scoped to the current host to avoid stale-tab leakage."""
    parsed = urlparse(current_url)
    current_host = parsed.hostname or ""
    playwright = await async_playwright().start()
    connected = None
    try:
        connected = await playwright.chromium.connect_over_cdp(cdp_url)
        matches = []
        for context in connected.contexts:
            for page in context.pages:
                try:
                    page_host = urlparse(page.url).hostname or ""
                    if host_matches(page_host, current_host):
                        matches.append(page)
                except Exception:
                    continue
        for page in reversed(matches):
            try:
                cart = await page.evaluate("""() => {
                  const raw = localStorage.getItem('mage-cache-storage');
                  if (raw === null) return {found: false};
                  let data;
                  try { data = JSON.parse(raw); } catch (e) {
                    return {found: true, parse_error: String(e), in_cart: false};
                  }
                  const cart = (data && data.cart) || {};
                  const itemsCount = Array.isArray(cart.items)
                    ? cart.items.length : Number(cart.items_count || 0);
                  const summary = Number(cart.summary_count || 0);
                  return {
                    found: true,
                    summary_count: summary,
                    items_count: itemsCount,
                    subtotalAmount: cart.subtotalAmount ?? null,
                    in_cart: summary > 0 || itemsCount > 0
                  };
                }""")
                if cart.get("found"):
                    return {"host": current_host, **cart}
            except Exception:
                continue
        return {"host": current_host, "found": False, "in_cart": False,
                "reason": "mage-cache-storage not found on pages for current host"}
    finally:
        if connected is not None:
            await connected.close()  # disconnect only; Playwright owns the browser process
        await playwright.stop()


def make_tools(cdp_url: str) -> Tools:
    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads localStorage['mage-cache-storage'] "
        "from the currently processed site's pages over CDP. Call this as a tool/function "
        "call after Add to Cart; do not write or execute Python code to imitate the call."
    )
    async def verify_magento_cart() -> str:
        result = await read_cart_from_shared_browser(cdp_url, CURRENT_URL)
        return json.dumps(result, ensure_ascii=False)

    return tools


def build_task_prompt(url: str) -> str:
    return f"""
Work only on this shop URL: {url}

You must inspect the live page and decide what to do. Do not infer the platform or page type from
the URL and do not use URL-type branching in the Python program.

1. DETECT AND INSPECT. Identify the shop platform (Magento, Shopify, WooCommerce, Shopware, JTL,
or another platform), whether Cloudflare is blocking access, and the actual page type
(homepage, category/listing, product, search/CMS, cart, or error). If a Cloudflare challenge,
CAPTCHA, "Just a moment…", "Attention Required", or hard login wall blocks progress, report it
and finish. Never attempt to bypass CAPTCHA or endlessly retry.
2. OVERLAYS. Dismiss cookie/consent banners, newsletter popups, age/region gates and chat overlays.
Prefer "Accept all", "Alle akzeptieren", or "Alles akzeptieren". Re-check after every navigation.
3. ADD TO CART. If already on a product page, use it. Otherwise find and open a suitable product.
Choose required options such as size or color, then use the site's Add to Cart action.
4. VERIFY. Call verify_magento_cart as a tool/function call, NOT as Python code. For Magento,
continue only if the tool returns in_cart=true. If the platform is not Magento and the key is
absent, report the detected platform and finish honestly; do not fabricate Magento verification.
5. CHECKOUT. For a verified Magento cart, open the cart and proceed to checkout (Proceed to
Checkout / Zur Kasse / Checkout / Kasse). Reach the delivery/shipping address form containing
email, name, street, ZIP, city, country and phone. Do not fill any personal/address fields.
Scroll the form into view and leave the browser on that page.

Return a concise factual report: detected platform, page type, Cloudflare status, whether a
product was added, verification result, and whether the shipping form is visible.
""".strip()


async def detect_platform(page: Page) -> str:
    try:
        return str((await inspect_page(page)).get("platform") or "unknown")
    except Exception:
        return "unknown"


async def find_checkout_page(cdp_url: str, current_url: str) -> Page | None:
    playwright = await async_playwright().start()
    connected = None
    try:
        connected = await playwright.chromium.connect_over_cdp(cdp_url)
        current_host = urlparse(current_url).hostname or ""
        candidates: list[Page] = []
        for context in connected.contexts:
            for page in context.pages:
                host = urlparse(page.url).hostname or ""
                path = urlparse(page.url).path.lower()
                if host_matches(host, current_host) and any(
                    token in path for token in ("checkout", "onepage", "kasse", "cassa")
                ):
                    candidates.append(page)
        return candidates[-1] if candidates else None
    finally:
        # Keep the connection alive for the caller's independent screenshot connection.
        if connected is not None:
            await connected.close()
        await playwright.stop()


async def save_checkout_screenshot(
    cdp_url: str, current_url: str, screenshot_dir: Path, index: int
) -> str | None:
    playwright = await async_playwright().start()
    connected = None
    try:
        connected = await playwright.chromium.connect_over_cdp(cdp_url)
        current_host = urlparse(current_url).hostname or "shop"
        candidates: list[Page] = []
        for context in connected.contexts:
            for page in context.pages:
                host = urlparse(page.url).hostname or ""
                path = urlparse(page.url).path.lower()
                if host_matches(host, current_host) and any(
                    token in path for token in ("checkout", "onepage", "kasse", "cassa")
                ):
                    candidates.append(page)
        if not candidates:
            return None
        page = candidates[-1]
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        domain = (current_host or "shop").replace(":", "_")
        path = screenshot_dir / f"{index:02d}_{domain}.png"
        await page.screenshot(path=str(path), full_page=True)
        return str(path)
    finally:
        if connected is not None:
            await connected.close()
        await playwright.stop()


def load_environment(argv: list[str] | None) -> None:
    """Load --env-file before argparse consumes environment-backed defaults."""
    import sys
    raw = list(argv if argv is not None else sys.argv[1:])
    env_path = None
    for i, item in enumerate(raw):
        if item == "--env-file" and i + 1 < len(raw):
            env_path = raw[i + 1]
        elif item.startswith("--env-file="):
            env_path = item.split("=", 1)[1]
    if env_path:
        load_dotenv(env_path, override=False)
    else:
        load_dotenv(override=False)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    load_environment(argv)
    parser = argparse.ArgumentParser(description="AI browser agent for shop cart and checkout inspection")
    parser.add_argument("--urls", default="urls.txt", help="Text file with one shop URL per line")
    parser.add_argument("--llm", choices=("auto", "deepseek", "openai", "anthropic", "google"), default="auto")
    parser.add_argument("--model", default=os.getenv("MAGENTO_MODEL", os.getenv("DEEPSEEK_MODEL", "deepseek-flash")))
    parser.add_argument("--api-key", default=None, help="Optional API key override (prefer environment variables)")
    parser.add_argument("--cdp-port", type=int, default=int(os.getenv("MAGENTO_CDP_PORT", "0")))
    parser.add_argument("--profile-dir", default=None)
    parser.add_argument("--channel", choices=("chrome", "msedge"), default=None)
    parser.add_argument("--executable-path", default=None)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--user-agent", default=None)
    parser.add_argument("--cookies", default=None, help="JSON file exported from a browser")
    parser.add_argument("--stealth-js", action="store_true")
    parser.add_argument("--max-steps", type=int, default=35)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--stop-on-success", action="store_true")
    parser.add_argument("--screenshot-dir", default="checkout_screenshots")
    parser.add_argument("--output", default="magento_cart_results.json")
    parser.add_argument("--env-file", default=None)
    return parser.parse_args(argv)


def resolve_model(args: argparse.Namespace) -> str:
    if args.llm == "auto":
        if os.getenv("DEEPSEEK_API_KEY") or args.api_key:
            provider = "deepseek"
        else:
            raise RuntimeError("Set DEEPSEEK_API_KEY in .env or select a configured --llm provider.")
    else:
        provider = args.llm
    key_env = {
        "deepseek": "DEEPSEEK_API_KEY",
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "google": "GOOGLE_API_KEY",
    }[provider]
    if args.api_key:
        os.environ[key_env] = args.api_key
    if not os.getenv(key_env):
        raise RuntimeError(f"Missing {key_env}; set it in .env or the environment.")
    model = args.model
    if ":" in model:
        return model
    return f"{provider}:{model}"


async def run_one(
    index: int,
    url: str,
    context: BrowserContext,
    cdp_url: str,
    browser: Browser,
    args: argparse.Namespace,
    response_markers: list[dict[str, Any]],
) -> dict[str, Any]:
    global CURRENT_URL
    CURRENT_URL = url
    result: dict[str, Any] = {
        "url": url, "platform": "unknown", "cloudflare": False, "status": "error",
        "agent_success": False, "error": None, "final_result": None,
        "cart": None, "screenshot": None,
    }
    page = await context.new_page()
    response_markers.clear()

    def on_response(response: Any) -> None:
        try:
            headers = response.headers
            if response.status == 403 and "cloudflare" in headers.get("server", "").lower():
                response_markers.append({"http_status": 403, "marker": "HTTP 403 Server: cloudflare"})
        except Exception:
            pass

    page.on("response", on_response)
    try:
        LOG.info("[%s/%s] Opening %s", index, "?", url)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=int(args.timeout * 1000))
        await page.wait_for_timeout(1200)
        page_info = await inspect_page(page)
        result["platform"] = page_info.get("platform", "unknown")
        cf = await detect_cloudflare(page, response_markers)
        if response is not None and response.status == 403 and "cloudflare" in response.headers.get("server", "").lower():
            cf["blocked"] = True
            cf["markers"].append("HTTP 403 Server: cloudflare")
        result["cloudflare"] = bool(cf["blocked"])
        if cf["blocked"]:
            result["status"] = "blocked_by_cloudflare"
            result["error"] = "; ".join(str(x) for x in cf["markers"])
            return result

        tools = make_tools(cdp_url)
        agent = Agent(
            task=build_task_prompt(url),
            llm=resolve_model(args),
            browser=browser,
            tools=tools,
        )
        try:
            history = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
            result["final_result"] = history.final_result() if callable(getattr(history, "final_result", None)) else str(history)
            result["agent_success"] = bool(getattr(history, "success", False))
            if getattr(history, "error", None):
                result["error"] = str(history.error)
        finally:
            await agent.close()

        # Re-read ground truth independently; never trust the agent's verdict.
        final_cf = await detect_cloudflare(page, response_markers)
        if final_cf["blocked"]:
            result["cloudflare"] = True
            result["status"] = "blocked_by_cloudflare"
            result["error"] = "; ".join(str(x) for x in final_cf["markers"])
            return result

        result["platform"] = await detect_platform(page)
        cart = await read_cart_from_shared_browser(cdp_url, url)
        result["cart"] = cart
        if result["platform"] != "Magento":
            result["status"] = "platform_mismatch" if not cart.get("found") else "non_magento"
            return result
        if not cart.get("in_cart"):
            result["status"] = "cart_not_verified"
            return result

        screenshot = await save_checkout_screenshot(
            cdp_url, url, Path(args.screenshot_dir), index
        )
        result["screenshot"] = screenshot
        result["status"] = "success" if screenshot else "cart_verified_checkout_not_reached"
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["status"] = "error"
        LOG.exception("Failed processing %s", url)
        return result
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def async_main(args: argparse.Namespace) -> int:
    if args.channel and args.executable_path:
        raise ValueError("Use either --channel or --executable-path, not both.")
    urls = read_urls(Path(args.urls))
    if not urls:
        raise ValueError(f"No URLs found in {args.urls}")
    model = resolve_model(args)
    LOG.info("Using model %s; processing %d URL(s)", model, len(urls))

    profile_dir = args.profile_dir
    temporary_profile = profile_dir is None
    if temporary_profile:
        profile_dir = tempfile.mkdtemp(prefix="magento-cart-profile-")
    port = args.cdp_port or get_free_port()
    cdp_url = f"http://127.0.0.1:{port}"
    response_markers: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    print("DEBUG: starting Playwright", flush=True)
    playwright = await async_playwright().start()
    print("DEBUG: Playwright started", flush=True)
    context: BrowserContext | None = None
    browser: Browser | None = None
    try:
        launch_args = [
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        launch_options: dict[str, Any] = {
            "headless": args.headless,
            "args": launch_args,
            "viewport": {"width": 1440, "height": 1000},
        }
        if args.channel:
            launch_options["channel"] = args.channel
        if args.executable_path:
            launch_options["executable_path"] = args.executable_path
        if args.proxy:
            proxy = urlparse(args.proxy)
            if not proxy.scheme or not proxy.hostname:
                raise ValueError("--proxy must use scheme://[user:pass@]host[:port]")
            proxy_options = {
                "server": f"{proxy.scheme}://{proxy.hostname}" + (f":{proxy.port}" if proxy.port else "")
            }
            if proxy.username:
                from urllib.parse import unquote
                proxy_options["username"] = unquote(proxy.username)
            if proxy.password:
                from urllib.parse import unquote
                proxy_options["password"] = unquote(proxy.password)
            launch_options["proxy"] = proxy_options
        if args.user_agent:
            launch_options["user_agent"] = args.user_agent
        print("DEBUG: launching Chromium", flush=True)
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir), **launch_options
        )
        print("DEBUG: Chromium launched", flush=True)
        if args.stealth_js:
            await context.add_init_script(build_stealth_script())
        await load_cookies(context, args.cookies)
        await wait_for_cdp(port)
        print("DEBUG: CDP ready", flush=True)
        browser = Browser(cdp_url=cdp_url, keep_alive=True)
        print("DEBUG: Browser-Use initialized", flush=True)

        for index, url in enumerate(urls, start=1):
            LOG.info("[%d/%d] %s", index, len(urls), url)
            item = await run_one(
                index, url, context, cdp_url, browser, args, response_markers
            )
            results.append(item)
            LOG.info("Result: %s (%s)", item["status"], item["platform"])
            if args.stop_on_success and item.get("platform") == "Magento" and (item.get("cart") or {}).get("in_cart"):
                break
    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                LOG.exception("Browser-Use disconnect failed")
        if context is not None:
            await context.close()
        await playwright.stop()
        if temporary_profile and profile_dir:
            shutil.rmtree(profile_dir, ignore_errors=True)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    LOG.info("Wrote results to %s", output)
    return 0 if all(item["status"] != "error" for item in results) else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    try:
        return asyncio.run(async_main(args))
    except KeyboardInterrupt:
        LOG.warning("Interrupted")
        return 130
    except Exception as exc:
        LOG.error("%s: %s", type(exc).__name__, exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
