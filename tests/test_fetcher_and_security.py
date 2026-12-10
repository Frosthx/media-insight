"""Tests for URL normalization SSRF protection, prompt path traversal guard, and auth files."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from core.sources.bilibili_auth import _save_netscape_cookies, _write_private_file
from core.sources.bilibili_fetcher import FetchError, normalize_source
from core.writer import load_prompt_template

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "bili-summarizer" / "resources" / "prompts"


@pytest.mark.parametrize(
    "bad_source",
    [
        "",
        "   ",
        "http://127.0.0.1:8787/api/health",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/video/BV1xx411c7mD",
        "https://bilibili.com.evil.test/video/123",
        "file:///etc/passwd",
        "not a url at all",
    ],
)
def test_normalize_source_rejects_untrusted_or_invalid(bad_source: str) -> None:
    with pytest.raises(FetchError):
        normalize_source(bad_source)


def test_normalize_source_accepts_bilibili_formats() -> None:
    url1, bv1, p1 = normalize_source("BV1xx411c7mD")
    assert url1 == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert bv1 == "BV1xx411c7mD" and p1 is None

    url2, bv2, p2 = normalize_source("b23.tv/abc1234")
    assert url2 == "https://b23.tv/abc1234" and bv2 is None and p2 is None

    url3, bv3, p3 = normalize_source("【好片推荐】https://b23.tv/xyz999，快来看！")
    assert url3 == "https://b23.tv/xyz999" and bv3 is None and p3 is None

    url4, bv4, p4 = normalize_source("https://www.bilibili.com/video/BV1xx411c7mD?p=3&vd_source=abc")
    assert url4 == "https://www.bilibili.com/video/BV1xx411c7mD?p=3"
    assert bv4 == "BV1xx411c7mD" and p4 == 3


def test_load_prompt_template_blocks_path_traversal() -> None:
    name, body = load_prompt_template("auto", PROMPTS_DIR, allow_custom_path=False)
    assert name == "auto"
    assert "{{INSIGHT_FILE}}" in body

    for bad in ("/etc/passwd", "../README", "auto/../auto", "../../pyproject.toml"):
        with pytest.raises(FileNotFoundError):
            load_prompt_template(bad, PROMPTS_DIR, allow_custom_path=False)


def test_private_credential_file_permissions_and_sanitization(tmp_path: Path) -> None:
    cred = tmp_path / "creds" / "bilibili_cookies.txt"
    _write_private_file(cred, "secret=1\n")
    assert stat.S_IMODE(cred.stat().st_mode) == 0o600
    assert stat.S_IMODE(cred.parent.stat().st_mode) == 0o700

    _save_netscape_cookies({"SESSDATA": "abc\t\r\ndef", "bili_jct": "csrf123"}, cred)
    text = cred.read_text(encoding="utf-8")
    assert "abcdef" in text
    assert "\r" not in text
    assert stat.S_IMODE(cred.stat().st_mode) == 0o600
