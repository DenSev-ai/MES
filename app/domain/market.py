"""Правила мониторинга рынка (FR-07, MES-D212–MES-D226).

Домен не выполняет ввод-вывод: очистка и маскирование URL, разбор robots.txt,
лимиты MES-D105, извлечение ссылок для предложений источников, подписи.
"""

from __future__ import annotations

import hashlib
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

LIMIT_SOURCES = 10
LIMIT_QUERIES = 40
LIMIT_MINUTES = 60
WARN_PERCENT = 80
MAX_SNAPSHOTS_PER_SOURCE = 4
MAX_SNAPSHOT_CHARS = 200 * 1024
RETENTION_DAYS = 30
CHANGE_PARAGRAPH_THRESHOLD = 2

TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "yclid", "ref", "from", "token", "key", "signature",
})

SOURCE_STATUSES: tuple[str, ...] = ("suggested", "active", "paused", "rejected")
SOURCE_STATUS_LABELS: dict[str, str] = {
    "suggested": "Предложен",
    "active": "Активен",
    "paused": "Приостановлен",
    "rejected": "Отклонён",
}
CHECK_STATUS_LABELS: dict[str, str] = {
    "ok": "доступен",
    "unavailable": "недоступен",
    "blocked": "запрещён robots.txt",
    "unknown": "не проверялся",
}


class MarketUrlError(ValueError):
    """Некорректный адрес источника."""


def clean_url(raw: str) -> str:
    """Адрес без query-параметров и фрагмента: в БД не попадают токены (MES-D223)."""
    text = (raw or "").strip()
    if not text:
        raise MarketUrlError("Укажите адрес источника")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise MarketUrlError("Адрес должен начинаться с http:// или https://")
    if any(ch.isspace() for ch in text):
        raise MarketUrlError("Адрес не должен содержать пробелов")
    path = parts.path or "/"
    return urlunsplit((parts.scheme, parts.netloc.lower(), path, "", ""))


def mask_url(raw: str) -> str:
    """Адрес для журналов: значения параметров скрываются, текст страниц не пишется."""
    parts = urlsplit((raw or "").strip())
    if not parts.netloc:
        return "[адрес]"
    query = ""
    if parts.query:
        keys = [chunk.split("=", 1)[0][:40] for chunk in parts.query.split("&") if chunk]
        query = "&".join(f"{key}=***" for key in keys[:5])
    return urlunsplit((parts.scheme or "http", parts.netloc, parts.path or "/", query, ""))


def domain_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


def week_bounds(day: date) -> tuple[date, date]:
    """Неделя мониторинга: понедельник–воскресенье по Москве (MES-D218)."""
    monday = day.fromordinal(day.toordinal() - day.weekday())
    return monday, monday.fromordinal(monday.toordinal() + 6)


def percent_used(used: int | None, limit: int) -> int:
    if not limit or limit <= 0:
        return 100
    return int(round((used or 0) * 100 / limit))


def limit_state(sources: int, queries: int, minutes: int) -> dict[str, object]:
    """Состояние лимитов MES-D105: порог 80 % — предупреждение, 100 % — остановка."""
    values = {
        "sources": (sources, LIMIT_SOURCES),
        "queries": (queries, LIMIT_QUERIES),
        "minutes": (minutes, LIMIT_MINUTES),
    }
    percent = {key: percent_used(used, limit) for key, (used, limit) in values.items()}
    stop = any(value >= 100 for value in percent.values())
    warn = any(value >= WARN_PERCENT for value in percent.values())
    reason = ""
    for key, (used, limit) in values.items():
        if used >= limit:
            reason = key
            break
    return {
        "sources": sources,
        "queries": queries,
        "minutes": minutes,
        "percent": percent,
        "warn": warn,
        "stop": stop,
        "stop_reason": reason,
    }


def parse_robots(text: str | None) -> list[tuple[tuple[str, ...], list[tuple[bool, str]]]]:
    """Минимальный разбор robots.txt: группы агентов и правила Allow/Disallow."""
    if not text:
        return []
    groups: list[tuple[tuple[str, ...], list[tuple[bool, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if rules and agents:
                groups.append((tuple(agents), rules))
                agents, rules = [], []
            if value:
                agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            rules.append((key == "allow", value))
    if agents:
        groups.append((tuple(agents), rules))
    return groups


def robots_allows(path: str, text: str | None, user_agent: str = "MES") -> bool:
    """Разрешает ли robots.txt путь; при отсутствии файла доступ разрешён."""
    if not text:
        return True
    ua = user_agent.lower()
    selected: list[tuple[bool, str]] = []
    for agents, rules in parse_robots(text):
        if "*" in agents or any(agent and agent in ua for agent in agents if agent != "*"):
            selected.extend(rules)
    if not selected:
        return True
    best_length = -1
    allowed = True
    for allow, rule in selected:
        if not rule:
            continue
        prefix = rule.split("*", 1)[0]
        if path.startswith(prefix):
            length = len(prefix)
            if length > best_length or (length == best_length and allow):
                best_length = length
                allowed = allow
    return allowed if best_length >= 0 else True


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if name.lower() == "href" and value:
                self.links.append(value)


def extract_links(html: str, base_url: str) -> list[str]:
    """Внешние http(s)-ссылки страницы: основа предложений источников (MES-D226)."""
    parser = _LinkParser()
    try:
        parser.feed(html or "")
    except Exception:  # noqa: BLE001 - битая разметка не должна останавливать проверку
        pass
    base_domain = domain_of(base_url)
    result: list[str] = []
    seen: set[str] = set()
    for href in parser.links:
        try:
            absolute = urljoin(base_url, href.strip())
            cleaned = clean_url(absolute)
        except (MarketUrlError, ValueError):
            continue
        domain = domain_of(cleaned)
        if not domain or domain == base_domain or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def source_label(url: str) -> str:
    """Короткая подпись источника: домен и путь без параметров."""
    parts = urlsplit(url)
    return f"{parts.netloc}{parts.path}"[:120]


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()
