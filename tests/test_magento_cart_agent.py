"""Unit tests for the Task 4 URL and prompt helpers."""
from pathlib import Path

from magento_cart_agent import build_task_prompt, host_matches, normalize_url, read_urls


def test_normalize_url_adds_https_only_when_scheme_missing():
    assert normalize_url("shop.example") == "https://shop.example"
    assert normalize_url("http://shop.example") == "http://shop.example"


def test_read_urls_skips_comments_and_blank_lines(tmp_path: Path):
    source = tmp_path / "urls.txt"
    source.write_text("# comment\n\nshop.example\nhttps://other.example/path\n", encoding="utf-8")
    assert read_urls(source) == ["https://shop.example", "https://other.example/path"]


def test_host_matches_same_host_and_subdomains_only():
    assert host_matches("www.shop.example", "shop.example")
    assert host_matches("checkout.shop.example", "shop.example")
    assert host_matches("shop.example", "www.shop.example")
    assert not host_matches("notshop.example", "shop.example")
    assert not host_matches("other.example", "shop.example")


def test_agent_prompt_requires_tool_verification_and_checkout_form():
    prompt = build_task_prompt("https://shop.example")
    assert "tool/function call, NOT as Python code" in prompt
    assert "Do not fill any personal/address fields" in prompt
    assert "Cloudflare" in prompt
