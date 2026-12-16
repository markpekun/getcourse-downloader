import asyncio
from dataclasses import fields
from types import SimpleNamespace

import flet as ft
import pytest

from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType
from getcourse_downloader.domain.models import DownloadSummary
from getcourse_downloader.infrastructure.platform import external_links
from getcourse_downloader.presentation.flet.screens.courses import view as courses_view
from getcourse_downloader.presentation.flet.screens.courses.state import CoursesViewState
from getcourse_downloader.presentation.flet.screens.courses.view import CoursesScreen
from getcourse_downloader.presentation.flet.transitions import OverlayTransition


def _walk(control):
    if not isinstance(control, ft.Control):
        return
    yield control
    for field in fields(control):
        value = getattr(control, field.name)
        if isinstance(value, ft.Control):
            yield from _walk(value)
        elif isinstance(value, (list, tuple)):
            for child in value:
                yield from _walk(child)


def _texts(screen):
    diagnostics = getattr(screen, "_diagnostics", None)
    content = (
        diagnostics.card.content
        if diagnostics is not None and diagnostics.control.visible
        else screen._overlay_card.content
    )
    return [c.value for c in _walk(content) if isinstance(c, ft.Text)]


def _content(screen):
    content = screen._overlay_card.content
    return content.content if isinstance(content, ft.AnimatedSwitcher) else content


def _action(screen, key):
    return next(c for c in _walk(screen._overlay_card.content) if c.key == key)


def _screen():
    screen = CoursesScreen.__new__(CoursesScreen)
    opened = []

    async def launch_url(url):
        opened.append(url)

    screen.page = SimpleNamespace(
        update=lambda *_: None,
        launch_url=launch_url,
        run_task=lambda handler, *args: asyncio.run(handler(*args)),
    )
    screen.state = CoursesViewState(save_path="D:/demo")
    screen.overlay = ft.Container(visible=False, content=ft.Container())
    screen._overlay_card = ft.Container(width=600, padding=24)
    screen._overlay_transition = OverlayTransition(
        screen.page, screen.overlay, screen._overlay_card
    )
    screen._diagnostic_reports_by_title = {}
    return screen, opened


def test_result_has_next_without_close_or_support_links():
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 2\nВсего выбрано: 2")

    assert screen.overlay.visible
    assert any(c.key == "completion-next" for c in _walk(screen._overlay_card.content))
    assert not any(c.key == "completion-close" for c in _walk(screen._overlay_card.content))
    assert not any(c.key == "completion-github" for c in _walk(screen._overlay_card.content))
    screen._close_completion_overlay()
    assert screen.overlay.visible


def test_auto_height_download_enters_result_without_size_tween_then_animates_next_steps():
    screen, _ = _screen()
    screen._overlay_card.height = None
    screen._overlay_card.animate = ft.Animation(300)

    screen._show_completion_overlay("Скачано: 1\nВсего выбрано: 1")

    # Flet cannot interpolate an intrinsic height into a fixed height: the
    # expanding result would occupy the viewport until the tween finishes.
    assert screen._overlay_card.height is not None
    assert screen._overlay_card.animate.duration == 0
    _action(screen, "completion-next").on_click(None)
    assert screen._overlay_card.animate.duration > 0
    _action(screen, "completion-help").on_click(None)
    assert screen._overlay_card.animate.duration > 0


def test_help_is_optional_and_back_preserves_the_result():
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1\nОшибки: 1", is_warning=True, failed=["✗ Урок"])
    result_content = _content(screen)
    _action(screen, "completion-next").on_click(None)
    support_content = _content(screen)
    assert any(c.key == "completion-close" for c in _walk(support_content))
    assert not any("Continue with Google" in str(t) for t in _texts(screen))

    _action(screen, "completion-help").on_click(None)
    assert any("Continue with Google" in str(t) for t in _texts(screen))
    _action(screen, "completion-back").on_click(None)
    assert _content(screen) is support_content
    assert screen._completion_flow.result_content is result_content


@pytest.mark.parametrize("instruction", [False, True])
def test_support_and_instruction_can_be_closed(instruction):
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)
    if instruction:
        _action(screen, "completion-help").on_click(None)
    _action(screen, "completion-close").on_click(None)
    assert not screen.overlay.visible


def test_links_open_existing_addresses_without_changing_step(monkeypatch):
    contact_url = "https://contact.example/help"
    project_url = "https://project.example/source"
    opened = []
    monkeypatch.setattr(courses_view, "_CONTACT_URL", contact_url)
    monkeypatch.setattr(courses_view, "_GITHUB_URL", project_url)
    monkeypatch.setattr(
        courses_view,
        "open_url_in_system_browser",
        lambda url: opened.append(url) or True,
    )
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)
    content = _content(screen)
    asyncio.run(_action(screen, "completion-contact").on_click(None))
    asyncio.run(_action(screen, "completion-github").on_click(None))
    assert opened == [contact_url, project_url]
    assert _content(screen) is content
    _action(screen, "completion-help").on_click(None)
    asyncio.run(_action(screen, "completion-github").on_click(None))
    assert opened[-1] == project_url


def test_links_fallback_to_url_launcher_and_notify_when_all_openers_fail(monkeypatch):
    project_url = "https://project.example/source"
    monkeypatch.setattr(courses_view, "_GITHUB_URL", project_url)
    monkeypatch.setattr(courses_view, "open_url_in_system_browser", lambda _url: False)
    screen, _ = _screen()
    fallback_calls = []

    class _FakeLauncher:
        async def launch_url(self, url, *, mode):
            fallback_calls.append((url, mode))

    screen._url_launcher = _FakeLauncher()
    snacks = []
    screen._show_snack = lambda message, is_error=False: snacks.append((message, is_error))
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)

    asyncio.run(_action(screen, "completion-github").on_click(None))
    assert fallback_calls == [(project_url, ft.LaunchMode.EXTERNAL_APPLICATION)]
    assert snacks == []

    class _FailingLauncher:
        async def launch_url(self, url, *, mode):
            raise RuntimeError("launcher failed")

    screen._url_launcher = _FailingLauncher()
    asyncio.run(_action(screen, "completion-github").on_click(None))
    assert len(snacks) == 1
    assert snacks[0][1] is True


@pytest.mark.parametrize(("exit_code", "opened"), [(0, True), (1, False)])
def test_windows_link_is_delegated_to_explorer_with_url_as_data(monkeypatch, exit_code, opened):
    url = "https://project.example/source?topic=a&view=b"
    monkeypatch.setattr(external_links.sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", "C:/Windows")

    def run(command, *, env, **_kwargs):
        assert command[0].endswith("powershell.exe")
        assert ".Document.Application.ShellExecute($env:GCD_EXTERNAL_URL" in command[-1]
        assert url not in command[-1]
        assert env["GCD_EXTERNAL_URL"] == url
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setattr(external_links.subprocess, "run", run)
    assert external_links.open_url_in_system_browser(url) is opened


def test_new_completion_starts_with_new_result():
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)
    _action(screen, "completion-help").on_click(None)
    screen._show_completion_overlay("Скачано: 3")
    assert "Скачано: 3" in _texts(screen)
    assert "Скачано: 1" not in _texts(screen)
    assert any(c.key == "completion-next" for c in _walk(screen._overlay_card.content))


def test_instructions_cannot_skip_the_result():
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1")
    result_content = _content(screen)
    screen._completion_flow.show_instructions()
    assert _content(screen) is result_content


def test_next_download_replaces_the_completion_and_resets_its_height():
    screen, _ = _screen()
    screen._auth_overlay_task = None
    screen._download_title = ft.Text()
    screen._download_rows_container = ft.Container()
    screen._continue_btn = ft.TextButton("Продолжить")
    screen._cancel_btn = ft.OutlinedButton("Отмена")
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)

    screen._switch_overlay_to_download()

    assert screen._completion_flow is None
    assert screen._overlay_card.height is None
    assert screen._download_title.value == "Подготовка"
    assert screen._cancel_btn in list(_walk(screen._overlay_card.content))
    assert not any(c.key == "completion-github" for c in _walk(screen._overlay_card.content))


@pytest.mark.parametrize(
    ("summary", "title"),
    [
        (DownloadSummary(total=2, downloaded=2), "Готово! Видео скачаны"),
        (DownloadSummary(total=2, downloaded=1, failed=("Урок",)), "Завершено с предупреждениями"),
        (DownloadSummary(total=1, downloaded=0, failed=("Урок",)), "Ошибка загрузки"),
        (DownloadSummary(total=1, downloaded=0, no_video=1), "Завершено с предупреждениями"),
        (DownloadSummary(total=1, downloaded=0, cancelled=1), "Загрузка отменена"),
    ],
)
def test_summary_outcomes_keep_accurate_titles_and_statistics(summary, title):
    screen, _ = _screen()
    screen._cancel_btn = ft.OutlinedButton("Отмена")
    screen._speed_text = ft.Text()
    screen._download_rows = {}
    screen._reset_download_follow = lambda: None
    screen._finish_summary(summary)
    assert title in _texts(screen)
    assert any(f"Скачано: {summary.downloaded}" in str(t) for t in _texts(screen))
    _action(screen, "completion-next").on_click(None)
    assert screen._completion_flow.result.message.startswith(f"Скачано: {summary.downloaded}")


@pytest.mark.parametrize("report_state", ["valid", "missing", "invalid", "encoding"])
def test_failed_lesson_diagnostic_returns_to_same_result(tmp_path, report_state):
    screen, _ = _screen()
    screen._show_snack = lambda *_args, **_kwargs: None
    report = tmp_path / "report.json"
    if report_state == "valid":
        report.write_text('{"error_code":"HTTP_403"}', encoding="utf-8")
    elif report_state == "invalid":
        report.write_text('{"error_code":', encoding="utf-8")
    elif report_state == "encoding":
        report.write_bytes(b"\xff\xfeinvalid")
    screen._diagnostic_reports = {}
    screen._remember_diagnostic(
        DownloadEvent(
            DownloadEventType.ERROR,
            lesson="Урок",
            lesson_url="https://school.example/lesson/1?token=secret",
            message="Failed https://cdn.example/video?token=secret",
            stage="playlist",
            error_code="HTTP_403",
            diagnostic_report=str(report),
        )
    )
    screen._remember_diagnostic(
        DownloadEvent(
            DownloadEventType.LESSON_FAILED,
            lesson="Урок",
            diagnostic_report=str(report),
        )
    )
    screen._show_completion_overlay("Ошибки: 1", is_warning=True, failed=["✗ Урок"])
    _action(screen, "completion-details").on_click(None)
    original = screen._overlay_card.content
    details_content = _content(screen)
    row = next(c for c in _walk(original) if isinstance(c, ft.Container) and c.on_click)
    row.on_click(None)
    assert screen._overlay_card.content is original
    assert screen._diagnostics.control.visible
    assert any("HTTP_403" in text for text in _texts(screen))
    assert all("secret" not in text for text in _texts(screen))
    assert any("playlist" in text for text in _texts(screen))
    assert not any(c.key == "completion-next" for c in _walk(screen._overlay_card.content))
    screen._close_diagnostic_report()
    assert screen._overlay_card.content is original
    assert _content(screen) is details_content
    assert screen.overlay.visible
    _action(screen, "completion-result-back").on_click(None)
    assert "Ошибки: 1" in _texts(screen)
    assert any(c.key == "completion-next" for c in _walk(screen._overlay_card.content))


@pytest.mark.parametrize("cancelled", [False, True])
def test_report_back_shows_latest_result_when_download_finishes(tmp_path, cancelled):
    screen, _ = _screen()
    screen._cancel_btn = ft.OutlinedButton("Отмена")
    screen._speed_text = ft.Text()
    screen._download_rows = {}
    screen._reset_download_follow = lambda: None
    screen.state.downloading = True
    report = tmp_path / "lesson.json"
    screen._diagnostic_fallbacks = {report: '{"error_code":"LESSON_ACCESS_DENIED"}'}
    screen._show_diagnostic_report(report, "Отчёт по уроку")

    screen._finish_summary(
        DownloadSummary(total=2, downloaded=0 if cancelled else 2, cancelled=2 if cancelled else 0)
    )

    assert screen._diagnostics.control.visible
    assert screen._diagnostic_open
    assert not screen.state.downloading
    screen._close_diagnostic_report()
    assert not screen._diagnostics.control.visible
    assert screen.overlay.visible
    expected = "Загрузка отменена" if cancelled else "Готово! Видео скачаны"
    assert expected in _texts(screen)


def test_many_failures_live_in_separate_scroll_area_without_moving_summary():
    screen, _ = _screen()
    failures = [f"✗ Lesson {index}" for index in range(85)]
    screen._show_completion_overlay("Ошибки: 85", is_warning=True, failed=failures)
    original = _content(screen)
    assert not any(getattr(c, "scroll", None) for c in _walk(original))
    assert "Lesson 0" not in _texts(screen)
    _action(screen, "completion-details").on_click(None)
    assert "Ошибки: 85" not in _texts(screen)
    assert "Lesson 0" in _texts(screen) and "Lesson 84" in _texts(screen)
    assert len([c for c in _walk(_content(screen)) if getattr(c, "scroll", None)]) == 1
    _action(screen, "completion-result-back").on_click(None)
    assert _content(screen) is original


def test_no_video_reports_are_available_even_without_failed_titles(tmp_path):
    screen, _ = _screen()
    report = tmp_path / "report.json"
    report.write_text('{"error_code":"VIDEO_NOT_FOUND"}', encoding="utf-8")
    screen._diagnostic_reports_by_title["Lesson without video"] = report
    screen._show_completion_overlay("Без видео: 1", is_warning=True)
    _action(screen, "completion-details").on_click(None)
    assert "Lesson without video" in _texts(screen)


def test_late_completion_close_cannot_hide_active_download():
    screen, _ = _screen()
    screen._show_completion_overlay("Скачано: 1")
    _action(screen, "completion-next").on_click(None)
    late_close = _action(screen, "completion-close").on_click
    screen._completion_flow = None
    screen.state.downloading = True
    screen._overlay_card.content = ft.Text("Загрузка видео")
    late_close(None)
    assert screen.overlay.visible
    assert screen.state.downloading
