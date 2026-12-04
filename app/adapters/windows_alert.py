"""Windows desktop alert adapter for urgent MES events (FR-10, MES-D241).

Shows a WPF popup window via PowerShell for four predefined categories of
urgent events. The window is topmost, non-modal, does not steal focus, and
remains open until the user closes it. Does not transmit personal data or
secrets.
"""

from __future__ import annotations

import sys
from typing import Optional


# Fixed texts per category (see task Section 1.2). No personal data or secrets.
_CATEGORY_TEXTS = {
    "backup_failure": "Не удалось создать обязательную резервную копию. Проверьте раздел «Требует внимания».",
    "backup_verify_error": "Проверка целостности резервной копии завершилась ошибкой. Проверьте раздел «Требует внимания».",
    "job_failure": "Критическая фоновая задача завершилась ошибкой. Проверьте раздел «Требует внимания».",
    "storage_limit": "Достигнут критический лимит хранилища. Проверьте свободное место.",
}


def _is_windows() -> bool:
    """Return True if the OS is Windows."""
    return sys.platform.startswith("win")


def _validate_category(category: str) -> bool:
    """Return True if category is one of the four allowed ones."""
    return category in _CATEGORY_TEXTS


def _build_powershell_command(
    powershell_path: str,
    script_path: str,
    event_id: str,
    category: str,
    message: str,
) -> list[str]:
    """Build the Popen argument list per task Section 2.2.

    The command follows the exact form specified; no shell=True is used.
    """
    return [
        powershell_path,
        "-NoProfile",
        "-STA",
        "-WindowStyle",
        "Hidden",
        "-File",
        script_path,
        "-EventId",
        event_id,
        "-Category",
        category,
        "-Message",
        message,
    ]


def show_urgent_desktop_alert(event_id: str, category: str) -> bool:
    """Show a Windows popup for an urgent event.

    Parameters
    ----------
    event_id: str
        Non-empty identifier of the event. Must not be empty after stripping.
    category: str
        Must be one of the four allowed categories:
        - backup_failure
        - backup_verify_error
        - job_failure
        - storage_limit

    Returns
    -------
    bool
        True if the PowerShell process was successfully launched.
        False if the OS is not Windows, the category is invalid,
        or PowerShell/script is not available.  Returns False without
        raising an exception in the calling process.

    Side effects
    ------------
    - On Windows, spawns a PowerShell process that shows a WPF window.
    - The window has `Topmost = true`, `ShowActivated = false`, and no
      auto-close timer.
    - No personal data, secrets, or raw exception text is included in
      the message shown to the user.
    - The calling process does NOT wait for the window to close; it returns
      immediately after launch.
    """
    # 1. OS check
    if not _is_windows():
        return False

    # 2. Category validation
    if not _validate_category(category):
        return False

    # 3. Empty event_id guard
    if not event_id or not event_id.strip():
        return False

    # 4. Resolve paths
    import shutil  # stdlib; available on Windows
    powershell_path = shutil.which("powershell.exe")
    if not powershell_path:
        # PowerShell not found — fail silently
        return False

    # 5. Locate the script next to this adapter module:
    #    .../app/adapters/windows_alert.ps1
    import os
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows_alert.ps1")
    if not os.path.isfile(script_path):
        # Script missing — fail silently
        return False

    # 6. Build the command (list; no shell=True)
    safe_message = _CATEGORY_TEXTS[category]
    args = _build_powershell_command(powershell_path, script_path, event_id, category, safe_message)

    # 7. Launch Popen with the specified flags
    import subprocess  # stdlib
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            # CREATE_NO_WINDOW if available
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # Return True meaning "process launched"; we do not wait/confirm display.
        return True
    except Exception:  # noqa: BLE001 — launch failure must not propagate
        return False