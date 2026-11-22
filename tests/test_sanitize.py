"""T-NFR03/T-NFR05: санитизация и обезличивание."""

from app.infra.sanitize import anonymize_for_ai, contains_pii, sanitize_text


def test_sanitize_masks_phones_and_emails():
    text = "Позвонить +7 900 123-45-67 или написать parent@example.ru"
    cleaned = sanitize_text(text)
    assert "[ТЕЛЕФОН]" in cleaned
    assert "[EMAIL]" in cleaned
    assert "900" not in cleaned
    assert "parent@" not in cleaned


def test_sanitize_keeps_ordinary_text():
    assert sanitize_text("Группа 5 лет, понедельник 18:50") == "Группа 5 лет, понедельник 18:50"


def test_anonymize_replaces_known_names():
    text = "Мама Марии спрашивала про группу"
    anonymized = anonymize_for_ai(text, names=["Мария", "Марии"])
    assert "Мария" not in anonymized and "Марии" not in anonymized
    assert "[ИМЯ]" in anonymized


def test_contains_pii_detects_remaining_data():
    assert contains_pii("телефон 89001234567") is True
    assert contains_pii("обычный текст без данных") is False
