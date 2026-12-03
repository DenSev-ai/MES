"""T-FR07: доменные правила мониторинга рынка (MES-D212–MES-D226)."""

from __future__ import annotations

from datetime import date

import pytest

from app.domain.market import (
    MarketUrlError,
    analysis_task_text,
    change_summary,
    clean_url,
    diff_paragraphs,
    domain_of,
    extract_links,
    extract_text,
    limit_state,
    mask_url,
    monthly_report_text,
    normalize_text,
    paragraphs,
    robots_allows,
    source_label,
    week_bounds,
    weekly_report_text,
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


def test_extract_text_removes_boilerplate():
    html = (
        "<html><head><script>alert('x')</script></head>"
        "<body><nav>Меню сайта</nav>"
        "<h1>Заголовок страницы</h1>"
        "<p>Первый содержательный абзац текста страницы.</p>"
        "<footer>Подвал сайта</footer></body></html>"
    )
    text = extract_text(html)
    assert "Заголовок страницы" in text
    assert "Первый содержательный абзац" in text
    assert "Меню сайта" not in text
    assert "Подвал сайта" not in text
    assert "alert" not in text


def test_normalize_and_paragraphs():
    raw = "  Первый   абзац\n\n\nПервый   абзац\nКоротко\nВторой абзац текста страницы"
    assert normalize_text(raw) == "Первый абзац\nКоротко\nВторой абзац текста страницы"
    assert paragraphs(raw) == ("Второй абзац текста страницы",)


def test_diff_detects_significant_change_only():
    old = ("Первый абзац старого текста", "Второй абзац старого текста")
    same = ("Первый абзац старого текста", "Третий абзац нового текста")
    one_change = diff_paragraphs(old, same)
    assert one_change["significant"] is False
    assert one_change["added_count"] == 1 and one_change["removed_count"] == 1
    many = diff_paragraphs(old, ("Новый первый абзац", "Новый второй абзац"))
    assert many["significant"] is True
    assert "новых абзацев" in change_summary(many)


def test_weekly_report_has_sections():
    text = weekly_report_text(
        business_name="БАБА-КЛАВА",
        period_start="2026-11-23",
        period_end="2026-11-29",
        generated_at="2026-11-30T10:00:00+03:00",
        catch_up=True,
        changes=[{"label": "site.ru", "summary": "Изменение текста", "significance": "medium",
                  "url": "https://site.ru/"}],
        unchanged=["other.ru"],
        unavailable=[{"label": "bad.ru", "reason": "Источник не ответил вовремя"}],
        limits={"percent": {"sources": 100, "queries": 50, "minutes": 20}, "stop": True},
    )
    assert "Мониторинг конкурентов" in text
    assert "Изменения:" in text
    assert "Источники без существенных изменений:" in text
    assert "other.ru" in text
    assert "Недоступные источники:" in text
    assert "bad.ru" in text
    assert "догоняющий запуск" in text
    assert "отчёт частичный" in text
    assert "требуется проверка оператором" in text
    # Недельный отчёт сохраняет прежнюю подпись лимитов и значения (MES-D240).
    assert "- Лимиты недели: источники 100%, запросы 50%, минуты 20%." in text
    assert "Недельные лимиты мониторинга в периоде обзора" not in text


def test_monthly_report_groups_and_gaps():
    text = monthly_report_text(
        business_name="БАБА-КЛАВА",
        period_start="2026-11-01",
        period_end="2026-11-30",
        generated_at="2026-11-30T11:00:00+03:00",
        catch_up=False,
        groups=[{"title": "Конкуренты", "items": [{"label": "site.ru", "summary": "Новые группы"}]}],
        unavailable=[],
        limits={"percent": {"sources": 10, "queries": 5, "minutes": 2}, "stop": False},
        gaps_note="пропущен октябрь",
    )
    assert "Обзор рынка Севастополя" in text
    assert "Конкуренты:" in text
    assert "site.ru: Новые группы" in text
    assert "пропущен октябрь" in text
    assert "Выводы не сформированы" in text
    # Месячный обзор использует свою подпись лимитов, прежняя подпись не выводится (MES-D240).
    assert ("- Недельные лимиты мониторинга в периоде обзора: "
            "источники 10%, запросы 5%, минуты 2%.") in text
    assert "Лимиты недели" not in text


def test_analysis_task_contains_only_observations():
    task = analysis_task_text(["site.ru: новые абзацы: 2"])
    assert "site.ru: новые абзацы: 2" in task
    assert "без персональных данных" in task
