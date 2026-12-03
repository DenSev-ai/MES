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


BOILERPLATE_TAGS = frozenset({
    "script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg",
})
BLOCK_TAGS = frozenset({
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "tr", "td", "blockquote",
})


class _TextParser(HTMLParser):
    """Собирает текст страницы без служебных блоков (MES-D214)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in BOILERPLATE_TAGS:
            self.skip += 1
            return
        if not self.skip and name in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in BOILERPLATE_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if not self.skip and name in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip and data.strip():
            self.parts.append(data)


def extract_text(html: str) -> str:
    """Текст страницы без меню, рекламы и служебных блоков."""
    parser = _TextParser()
    try:
        parser.feed(html or "")
    except Exception:  # noqa: BLE001 - битая разметка не должна ломать проверку
        pass
    return "".join(parser.parts)


def normalize_text(text: str) -> str:
    """Нормализация: единые пробелы, без пустых строк и повторов."""
    result: list[str] = []
    for raw_line in (text or "").replace("\xa0", " ").splitlines():
        line = " ".join(raw_line.split())
        if not line or line in ("|", "-", "—"):
            continue
        if result and result[-1] == line:
            continue
        result.append(line)
    return "\n".join(result)


def paragraphs(text: str, *, minimum: int = 15) -> tuple[str, ...]:
    """Значимые абзацы: короткие строки (меню, подписи) не учитываются."""
    return tuple(line for line in normalize_text(text).splitlines() if len(line) >= minimum)


def diff_paragraphs(old: tuple[str, ...], new: tuple[str, ...]) -> dict[str, object]:
    """Существенные изменения по абзацам; два и более изменений — значимо."""
    old_set, new_set = set(old), set(new)
    added = [item for item in new if item not in old_set]
    removed = [item for item in old if item not in new_set]
    return {
        "added": added[:10],
        "removed": removed[:10],
        "added_count": len(added),
        "removed_count": len(removed),
        "significant": len(added) >= CHANGE_PARAGRAPH_THRESHOLD
        or len(removed) >= CHANGE_PARAGRAPH_THRESHOLD,
    }


def change_summary(diff: dict[str, object]) -> str:
    """Короткое описание изменения для наблюдения и отчёта."""
    added = int(diff.get("added_count") or 0)
    removed = int(diff.get("removed_count") or 0)
    if not added and not removed:
        return "Существенных изменений нет"
    parts = []
    if added:
        parts.append(f"новых абзацев: {added}")
    if removed:
        parts.append(f"исчезло абзацев: {removed}")
    return "Изменение текста (" + ", ".join(parts) + ")"


def _limits_line(limits: dict[str, object], label: str = "Лимиты недели") -> str:
    percent = limits.get("percent") or {}
    return (
        "{label}: источники {sources}%, запросы {queries}%, минуты {minutes}%."
        .format(
            label=label,
            sources=percent.get("sources", 0),
            queries=percent.get("queries", 0),
            minutes=percent.get("minutes", 0),
        )
    )


def weekly_report_text(
    *,
    business_name: str,
    period_start: str,
    period_end: str,
    generated_at: str,
    catch_up: bool,
    changes: list[dict[str, object]],
    unchanged: list[str],
    unavailable: list[dict[str, str]],
    limits: dict[str, object],
    conclusion: str | None = None,
) -> str:
    """Текст недельного отчёта конкурентов (MES-D216)."""
    lines = [
        "Мониторинг конкурентов",
        f"Бизнес: {business_name}",
        f"Период: {period_start} — {period_end}",
        f"Сформирован: {generated_at}",
    ]
    if catch_up:
        lines.append("Отметка: догоняющий запуск")
    lines.append("")
    lines.append("Изменения:")
    if changes:
        for item in changes:
            lines.append(
                f"- {item.get('label')}: {item.get('summary')}; значимость: "
                f"{item.get('significance') or 'не оценена'}; источник: {item.get('url')}"
            )
    else:
        lines.append("- Существенных изменений не обнаружено.")
    lines.append("")
    lines.append("Источники без существенных изменений:")
    if unchanged:
        for label in unchanged:
            lines.append(f"- {label}")
    else:
        lines.append("- нет")
    lines.append("")
    lines.append("Недоступные источники:")
    if unavailable:
        for item in unavailable:
            lines.append(f"- {item.get('label')}: {item.get('reason')}")
    else:
        lines.append("- нет")
    lines.append("")
    lines.append("Ограничения:")
    lines.append("- " + _limits_line(limits))
    if limits.get("stop"):
        lines.append("- Достигнут предел лимита: отчёт частичный.")
    lines.append("")
    lines.append("Вывод:")
    lines.append(conclusion or "Наблюдения без вывода: требуется проверка оператором.")
    return "\n".join(lines)


def monthly_report_text(
    *,
    business_name: str,
    period_start: str,
    period_end: str,
    generated_at: str,
    catch_up: bool,
    groups: list[dict[str, object]],
    unavailable: list[dict[str, str]],
    limits: dict[str, object],
    conclusion: str | None = None,
    gaps_note: str = "",
) -> str:
    """Текст месячного обзора рынка (MES-D217)."""
    lines = [
        "Обзор рынка Севастополя",
        f"Бизнес: {business_name}",
        f"Период: {period_start} — {period_end}",
        f"Сформирован: {generated_at}",
    ]
    if catch_up:
        lines.append("Отметка: догоняющий запуск")
    if gaps_note:
        lines.append(f"Пропуски: {gaps_note}")
    lines.append("")
    lines.append("Подтверждённые изменения по рыночным факторам:")
    if groups:
        for group in groups:
            lines.append(f"{group.get('title')}:")
            for item in group.get("items") or []:
                lines.append(f"- {item.get('label')}: {item.get('summary')}")
    else:
        lines.append("- Подтверждённых изменений нет.")
    lines.append("")
    lines.append("Недоступные источники:")
    if unavailable:
        for item in unavailable:
            lines.append(f"- {item.get('label')}: {item.get('reason')}")
    else:
        lines.append("- нет")
    lines.append("")
    lines.append("Ограничения:")
    lines.append("- " + _limits_line(
        limits, "Недельные лимиты мониторинга в периоде обзора"
    ))
    if limits.get("stop"):
        lines.append("- Достигнут предел лимита: обзор частичный.")
    lines.append("")
    lines.append("Выводы:")
    lines.append(conclusion or "Выводы не сформированы: требуется проверка оператором.")
    return "\n".join(lines)


def analysis_task_text(observations: list[str]) -> str:
    """Задание ИИ: только короткие сводки наблюдений без текста страниц (MES-D221)."""
    rows = "\n".join(f"- {item}" for item in observations if item)
    return (
        "Ниже перечислены подтверждённые изменения на страницах конкурентов. "
        "Сформулируй не более трёх коротких выводов для маркетинговых решений, "
        "только на основании списка, без предположений и без персональных данных.\n"
        f"{rows}"
    )
