"""Tests for the Windows desktop alert adapter (Nemotin R4 task).

All tests use mocks/fakes for ``subprocess.Popen``. Real Windows popups,
Telegram, SMTP and external network are NOT triggered.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.adapters import windows_alert
from app.adapters.windows_alert import (
    _CATEGORY_TEXTS,
    _validate_category,
    show_urgent_desktop_alert,
)

_ALLOWED = ("backup_failure", "backup_verify_error", "job_failure", "storage_limit")


class TestCategoryValidation:
    def test_all_allowed_categories_pass(self) -> None:
        for cat in _ALLOWED:
            assert _validate_category(cat) is True

    def test_unknown_category_fails(self) -> None:
        assert _validate_category("unknown_category") is False
        assert _validate_category("") is False

    def test_four_fixed_texts_present(self) -> None:
        assert set(_CATEGORY_TEXTS) == set(_ALLOWED)
        for cat in _ALLOWED:
            assert _CATEGORY_TEXTS[cat].strip()


class TestShowUrgentDesktopAlert:
    def test_non_windows_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "linux")
        assert show_urgent_desktop_alert("ev-1", "backup_failure") is False

    def test_empty_event_id_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen") as popen:
            popen.return_value = MagicMock()
            assert show_urgent_desktop_alert("", "backup_failure") is False
            assert show_urgent_desktop_alert("   ", "backup_failure") is False
            popen.assert_not_called()

    def test_unknown_category_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen") as popen:
            popen.return_value = MagicMock()
            assert show_urgent_desktop_alert("ev-1", "unknown_category") is False
            popen.assert_not_called()

    def test_successful_launch_calls_popen_once_with_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen") as popen, \
            patch("shutil.which", return_value="powershell.exe"), \
            patch("os.path.isfile", return_value=True):
            popen.return_value = MagicMock()
            result = show_urgent_desktop_alert("ev-123", "backup_failure")
            assert result is True
            popen.assert_called_once()
            args, kwargs = popen.call_args
            cmd = args[0]
            assert isinstance(cmd, list)
            assert cmd[0] == "powershell.exe"
            assert "-NoProfile" in cmd
            assert "-STA" in cmd
            assert "-File" in cmd
            assert "-EventId" in cmd
            assert "ev-123" in cmd
            assert kwargs.get("shell", False) is False

    def test_popen_error_returns_false_without_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen", side_effect=OSError("boom")), \
            patch("shutil.which", return_value="powershell.exe"), \
            patch("os.path.isfile", return_value=True):
            assert show_urgent_desktop_alert("ev-9", "job_failure") is False

    def test_does_not_wait_for_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen") as popen, \
            patch("shutil.which", return_value="powershell.exe"), \
            patch("os.path.isfile", return_value=True):
            proc = MagicMock()
            popen.return_value = proc
            assert show_urgent_desktop_alert("ev-5", "storage_limit") is True
            proc.wait.assert_not_called()
            proc.communicate.assert_not_called()

    def test_no_raw_exception_or_secret_in_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(windows_alert.sys, "platform", "win32")
        with patch("subprocess.Popen") as popen, \
            patch("shutil.which", return_value="powershell.exe"), \
            patch("os.path.isfile", return_value=True):
            popen.return_value = MagicMock()
            show_urgent_desktop_alert("ev-42", "backup_verify_error")
            cmd = popen.call_args[0][0]
            joined = " ".join(cmd)
            fixed_text = _CATEGORY_TEXTS["backup_verify_error"]
            assert fixed_text in cmd
            # No exception class names / tracebacks / token-ish patterns.
            for bad in ("Traceback", "Exception", "password", "token="):
                assert bad not in joined


class TestWpfScript:
    def test_script_has_required_properties(self) -> None:
        script = Path(windows_alert.__file__).with_name("windows_alert.ps1")
        text = script.read_text(encoding="utf-8")
        assert "$window.Topmost" in text
        assert "$true" in text
        assert "ShowActivated" in text
        assert "$false" in text
        assert "Закрыть" in text
        assert "Application" in text and "Run(" in text
