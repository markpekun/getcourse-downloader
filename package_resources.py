"""Stage Windows runtime files for both build.ps1 and the release workflow."""

import json
import os
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

from playwright.sync_api import sync_playwright


def main() -> None:
    resources = Path(__file__).resolve().parent / "resources"
    cache = resources / "ms-playwright"
    destination = Path(sys.argv[1]) / "resources"
    bundled = destination / "ms-playwright"

    # Keep every tool installed for Firefox by the locked driver, including winldd.
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cache)
    subprocess.run([sys.executable, "-m", "playwright", "install", "firefox"], check=True)

    destination.mkdir(parents=True, exist_ok=True)
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        shutil.copy2(resources / name, destination)
    # .links contains build-machine paths. A fresh validation stamp can mask
    # missing dependencies during the archive self-test for up to 30 days.
    shutil.copytree(
        cache, bundled, ignore=shutil.ignore_patterns(".links", "DEPENDENCIES_VALIDATED")
    )

    verify_playwright(bundled)


def verify_playwright(bundled: Path) -> None:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundled.resolve())
    with sync_playwright() as playwright:
        firefox = Path(playwright.firefox.executable_path)
        if not firefox.is_file():
            raise FileNotFoundError(f"Missing bundled Firefox: {firefox}")

    # A previous winldd revision in the cache cannot satisfy the current driver.
    manifest = files("playwright").joinpath("driver", "package", "browsers.json")
    browsers = json.loads(manifest.read_text(encoding="utf-8"))["browsers"]
    for tool in browsers:
        if tool["name"] == "winldd":
            helper = bundled / f"winldd-{tool['revision']}" / "PrintDeps.exe"
            if not helper.is_file():
                raise FileNotFoundError(f"Missing bundled Playwright dependency: {helper}")


if __name__ == "__main__":
    main()
