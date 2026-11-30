"""T-FR07: доменные правила мониторинга рынка (MES-D212–MES-D226)."""

from __future__ import annotations

from datetime import date

import pytest

from app.domain.market import (
    MarketUrlError,
    clean_url,
    domain_of,
    extract_links,
    limit_state,
    mask_url,
    robots_allows,
    source_label,
    week_bounds,
)


def test_clean_url_removes_query_and_fragment():
    assert clean_url("HTTPS://Example.COM/news?utm_source=x&token=secret#top") == (
        "https://example.com/news"
    )
    assert clean_url("http://example.com") == "http://example.com/"
    assert domain_of("https://example.com/news") == "example.com"


@pytest.mark.parametrize("bad", ["", "example.com", "ftp://example.com", "http://", "http://a b"])
def test_clean_url_rejects_invalid(bad):
    with pytest.raises(MarketUrlError):
        clean_url(bad)


def test_mask_url_hides_values():
    masked = mask_url("https://example.com/news?token=abc&id=42")
    assert masked == "https://example.com/news?token=***&id=***"
    assert "abc" not in masked and "42" not in masked
    assert mask_url("not a url") == "[адрес]"


def test_robots_disallow_and_allow():
    robots = (
        "User-agent: *\n"
        "Disallow: /private\n"
        "Allow: /private/open\n"
        "Disallow: /tmp\n"
    )
    assert robots_allows("/news", robots) is True
    assert robots_allows("/private/secret", robots) is False
    assert robots_allows("/private/open/page", robots) is True
    assert robots_allows("/tmp/file", robots) is False


def test_robots_absent_or_foreign_agent_allows():
    assert robots_allows("/any", None) is True
    assert robots_allows("/any", "") is True
    assert robots_allows("/secret", "User-agent: OtherBot\nDisallow: /secret\n") is True


def test_limit_state_thresholds():
    assert limit_state(0, 0, 0)["warn"] is False
    assert limit_state(8, 32, 48)["warn"] is True
    assert limit_state(8, 32, 48)["stop"] is False
    stopped = limit_state(10, 39, 50)
    assert stopped["stop"] is True
    assert stopped["stop_reason"] == "sources"
    assert limit_state(3, 40, 10)["stop_reason"] == "queries"


def test_week_bounds_monday_to_sunday():
    assert week_bounds(date(2026, 11, 30)) == (date(2026, 11, 30), date(2026, 12, 6))
    assert week_bounds(date(2026, 12, 6)) == (date(2026, 11, 30), date(2026, 12, 6))


def test_extract_links_external_only():
    html = (
        '<a href="/local">local</a>'
        '<a href="https://other.example/page?utm_source=x">other</a>'
        '<a href="https://other.example/page">dup</a>'
        '<a href="mailto:info@example.com">mail</a>'
        '<a href="javascript:void(0)">js</a>'
    )
    links = extract_links(html, "https://example.com/news")
    assert links == ["https://other.example/page"]


def test_source_label_has_domain_and_path():
    assert source_label("https://example.com/news") == "example.com/news"
