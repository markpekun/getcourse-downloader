import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

# Ask the interactive desktop to launch the URL using its user's browser association.
_OPEN_FROM_DESKTOP = """
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject Shell.Application
$handle = 0
# SWC_DESKTOP = 8, SWFO_NEEDDISPATCH = 1.
$desktop = $shell.Windows().FindWindowSW(0, 0, 8, [ref]$handle, 1)
if ($null -eq $desktop) { throw 'Windows desktop shell was not found' }
$desktop.Document.Application.ShellExecute($env:GCD_EXTERNAL_URL, '', '', 'open', 1)
"""


def open_url_in_system_browser(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return False
    try:
        if sys.platform != "win32":
            return webbrowser.open(url, new=2)

        system_root = Path(os.environ["SYSTEMROOT"])
        powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _OPEN_FROM_DESKTOP],
            env={**os.environ, "GCD_EXTERNAL_URL": url},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
            check=False,
        )
        return result.returncode == 0
    except (KeyError, OSError, subprocess.TimeoutExpired, webbrowser.Error):
        return False
