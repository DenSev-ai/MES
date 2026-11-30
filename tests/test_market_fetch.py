"""T-FR07: адаптер загрузки страниц мониторинга (MES-D212, MES-D220)."""

from __future__ import annotations

import httpx
import pytest

from app.adapters.web_fetch import (
    FetchError,
    fetch_robots,
    fetch_text,
    robots_url,
)


def _transport(handler):
    return httpx.MockTransport(handler)


def test_fetch_text_returns_page():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"].startswith("MES/")
        return httpx.Response(200, text="<html>ok</html>")

    result = fetch_text("https://example.com/news", transport=_transport(handler))
    assert result.status_code == 200
    assert "ok" in result.text


def test_fetch_server_error_is_transient():
    handler = lambda request: httpx.Response(503)  # noqa: E731
    with pytest.raises(FetchError) as error:
        fetch_text("https://example.com/", transport=_transport(handler))
    assert error.value.code == "server_error"
    assert error.value.transient is True


def test_fetch_timeout_is_transient():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timeout")

    with pytest.raises(FetchError) as error:
        fetch_text("https://example.com/", transport=_transport(handler))
    assert error.value.code == "timeout"
    assert error.value.transient is True


@pytest.mark.parametrize(
    "status,code",
    [(404, "not_found"), (410, "not_found"), (403, "forbidden"), (429, "rate_limited")],
)
def test_permanent_errors_are_not_transient(status, code):
    handler = lambda request: httpx.Response(status)  # noqa: E731
    with pytest.raises(FetchError) as error:
        fetch_text("https://example.com/", transport=_transport(handler))
    assert error.value.code == code
    assert error.value.transient is False


def test_fetch_limits_size():
    handler = lambda request: httpx.Response(200, content=b"x" * 100)  # noqa: E731
    with pytest.raises(FetchError) as error:
        fetch_text("https://example.com/", transport=_transport(handler), max_bytes=10)
    assert error.value.code == "too_large"


def test_robots_url_strips_query():
    assert robots_url("https://example.com/news?x=1") == "https://example.com/robots.txt"


def test_robots_missing_returns_none():
    handler = lambda request: httpx.Response(404)  # noqa: E731
    assert fetch_robots("https://example.com/news", transport=_transport(handler)) is None


def test_robots_text_returned():
    handler = lambda request: httpx.Response(200, text="User-agent: *\nDisallow: /x\n")  # noqa: E731
    text = fetch_robots("https://example.com/", transport=_transport(handler))
    assert "Disallow: /x" in (text or "")


def test_robots_error_propagates():
    handler = lambda request: httpx.Response(500)  # noqa: E731
    with pytest.raises(FetchError):
        fetch_robots("https://example.com/", transport=_transport(handler))
