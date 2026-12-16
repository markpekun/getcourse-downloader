import asyncio
import concurrent.futures
import contextlib
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import flet as ft

from getcourse_downloader.domain.errors import DownloaderError
from getcourse_downloader.domain.events import DownloadEvent, DownloadEventType
from getcourse_downloader.domain.models import Course, DownloadSummary, Lesson, SelectedLesson
from getcourse_downloader.infrastructure.diagnostics.ui_lifecycle import trace_operation
from getcourse_downloader.infrastructure.platform.external_links import (
    open_url_in_system_browser,
)
from getcourse_downloader.presentation.flet.lifecycle import UiCallbacks
from getcourse_downloader.presentation.flet.screens.courses.completion import CompletionFlow
from getcourse_downloader.presentation.flet.screens.courses.components import (
    CourseFolderRow,
    CourseTreeView,
    DownloadLessonRow,
    build_course_tree,
    build_download_lesson_row,
    folder_badge_text,
    iter_course_lessons,
    selected_course_lessons,
)
from getcourse_downloader.presentation.flet.screens.courses.confirmations import (
    ClearTarget,
    build_clear_confirmation,
    build_removal_confirmation,
)
from getcourse_downloader.presentation.flet.screens.courses.controller import CoursesController
from getcourse_downloader.presentation.flet.screens.courses.diagnostics import DiagnosticOverlay
from getcourse_downloader.presentation.flet.screens.courses.download_follow import (
    DownloadListFollow,
)
from getcourse_downloader.presentation.flet.screens.courses.duplicates import DuplicateDialog
from getcourse_downloader.presentation.flet.screens.courses.remove_menu import RemoveMenu
from getcourse_downloader.presentation.flet.screens.courses.state import (
    CompletionResult,
    CompletionStep,
    CoursesViewState,
)
from getcourse_downloader.presentation.flet.theme import (
    Color,
    Glass,
    Gradient,
    Shadow,
    accent_button,
    body_text,
    divider,
    glass_container,
)
from getcourse_downloader.presentation.flet.transitions import (
    OverlayTransition,
    PreparationReveal,
    RowTransitions,
)

_GITHUB_URL = "https://github.com/markpekun/getcourse-downloader"
_CONTACT_URL = "https://t.me/No_Resp_404"
_DOWNLOAD_FOLLOW_PAUSE_SECONDS = 10.0
_LOGGER = logging.getLogger("getcourse_downloader.ui")


_PROCESSING_STAGES = {
    "prepare": ("Подготовка сегментов", "Подготовка"),
    "ffmpeg": ("Сборка видео", "Сборка видео"),
    "audio_ffmpeg": ("Сборка звука", "Сборка звука"),
    "merge": ("Объединение видео и звука", "Объединение"),
    "finalizing": ("Сохранение файла", "Сохранение"),
}


def _processing_details(event: DownloadEvent) -> str:
    if event.media_time_us:
        minutes, seconds = divmod(event.media_time_us // 1_000_000, 60)
        hours, minutes = divmod(minutes, 60)
        return f"Обработано {hours:02}:{minutes:02}:{seconds:02}"
    size = event.processed_bytes or event.input_bytes
    if size:
        return f"{size / 1024**2:.1f} МиБ"
    if event.frame:
        return f"Кадров обработано: {event.frame}"
    return "В процессе…"


class CoursesScreen:
    def __init__(
        self,
        page: ft.Page,
        controller: CoursesController,
        on_navigate_start: Callable[[], Awaitable[None]],
    ):
        self.page = page
        self._controller = controller
        self._on_navigate_start = on_navigate_start
        self._disposed = False
        self._ui_callbacks = UiCallbacks(page, self.dispose, screen_id=id(self))
        self._row_transitions = RowTransitions(page)
        _LOGGER.info("courses_screen_created screen=%x", id(self))
        self.state = CoursesViewState(save_path=controller.load_save_path())
        self._confirmation_dialog: ft.AlertDialog | None = None
        self._remove_menu = RemoveMenu(page, self._request_remove_item)
        self._duplicates = DuplicateDialog(page, controller)
        self._active_lesson_url: str | None = None
        self._completion_flow: CompletionFlow | None = None
        self._diagnostic_reports: dict[str, Path] = {}
        self._diagnostic_reports_by_title: dict[str, Path] = {}
        self._diagnostic_fallbacks: dict[Path, str] = {}
        self._diagnostic_open = False
        self._download_view_active = True
        self._diagnostics = DiagnosticOverlay(page, self._close_diagnostic_report)
        self._active_download_id = 0
        self._download_folder: Path | None = None
        self._preparation_task: concurrent.futures.Future[None] | None = None
        self._preparing_download = False
        self._preparation_total = 0
        self._download_title = ft.Text(
            "Подготовка",
            size=18,
            weight=ft.FontWeight.W_600,
            color=Color.TEXT,
        )

        self.data = controller.load_courses()
        self.state.expanded_course_urls.update(course.url for course in self.data)
        self.lesson_refs: dict[str, ft.Checkbox] = {}
        self.folder_refs: dict[str, ft.Checkbox] = {}
        self.folder_badges: dict[str, ft.Text] = {}
        self._folder_rows: dict[str, CourseFolderRow] = {}
        self._course_trees: dict[int, CourseTreeView] = {}

        self.file_picker = ft.FilePicker()
        self._url_launcher = ft.UrlLauncher()

        self._search_query = ft.TextField(
            hint_text="Поиск уроков...",
            hint_style=ft.TextStyle(color=Glass.TEXT_MUTED, size=14),
            color=Color.TEXT,
            bgcolor=Glass.SEARCH,
            border_color=Glass.BORDER_LIGHT,
            border_width=1,
            border_radius=10,
            focused_border_color=Color.ACCENT,
            focused_bgcolor="#A11B2135",
            cursor_color=Color.ACCENT,
            text_style=ft.TextStyle(size=14),
            prefix_icon=ft.Icons.SEARCH_ROUNDED,
            prefix_style=ft.TextStyle(color=Glass.TEXT_MUTED),
            height=46,
            expand=True,
            on_change=self._on_search,
        )

        self.selected_label = ft.Text(
            "0",
            size=24,
            weight=ft.FontWeight.W_800,
            color=Color.ACCENT_LIGHT,
        )

        self.selected_hint = body_text("уроков выбрано", size=13)
        self._speed_text = ft.Text(
            "Средняя: —",
            size=12,
            color=Color.TEXT_SECONDARY,
            weight=ft.FontWeight.W_500,
        )
        self.course_list = ft.Column(
            spacing=14,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        self._build_course_list()

        self.side_content = ft.Column(spacing=16)
        self._build_side_panel()

        self.log_lines: list[str] = []
        self._log_column = ft.Column(scroll=ft.ScrollMode.AUTO, auto_scroll=True, spacing=1)
        self._log_container = ft.Container(
            width=440,
            height=180,
            border_radius=10,
            bgcolor="rgba(0,0,0,0.3)",
            border=ft.Border.all(1, "rgba(255,255,255,0.06)"),
            padding=ft.Padding.all(12),
            content=self._log_column,
        )
        self._download_rows: dict[str, DownloadLessonRow] = {}
        self._create_download_list()
        self._preparation_status = ft.Text(size=13, color=Color.TEXT_SECONDARY)
        self._preparation_cover = ft.Container(
            left=0,
            right=0,
            top=0,
            bottom=0,
            visible=False,
            bgcolor=Color.BG_CARD,
            alignment=ft.Alignment.CENTER,
            content=ft.Column(
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.ProgressRing(width=30, height=30, stroke_width=3, color=Color.ACCENT_LIGHT),
                    self._preparation_status,
                ],
            ),
        )
        self._preparation_reveal = PreparationReveal(page, self._preparation_cover)
        self._download_rows_stack = ft.Stack(
            fit=ft.StackFit.EXPAND,
            controls=[self._download_rows_column, self._preparation_cover],
        )
        self._download_rows_container = ft.Container(
            width=540,
            height=290,
            border_radius=10,
            bgcolor="rgba(0,0,0,0.25)",
            border=ft.Border.all(1, "rgba(255,255,255,0.06)"),
            padding=ft.Padding.all(10),
            on_tap_down=self._on_download_rows_interaction,
            content=self._download_rows_stack,
        )
        self._continue_btn = ft.Container(
            visible=False,
            padding=ft.Padding.symmetric(horizontal=20, vertical=8),
            border_radius=8,
            gradient=Gradient.ACCENT,
            ink=True,
            on_click=self._send_continue,
            content=ft.Text("Продолжить", size=14, weight=ft.FontWeight.W_600, color=Color.TEXT),
        )
        self._cancel_btn = ft.OutlinedButton(
            "Отмена",
            icon=ft.Icons.STOP_CIRCLE_OUTLINED,
            on_click=self._cancel_download,
            style=ft.ButtonStyle(
                color=Color.RED,
                side=ft.BorderSide(1, "rgba(239,68,68,0.55)"),
                padding=ft.Padding.symmetric(horizontal=20, vertical=9),
            ),
        )
        self._auth_icon = ft.Container(
            width=38,
            height=38,
            border_radius=11,
            gradient=Gradient.ACCENT,
            shadow=Shadow.GLOW_PRIMARY,
            content=ft.Icon(ft.Icons.LOCK_ROUNDED, size=19, color=Color.TEXT),
        )
        self._auth_title = ft.Text(
            "Требуется вход",
            size=17,
            weight=ft.FontWeight.W_700,
            color=Color.TEXT,
        )
        self._auth_desc = ft.Text(
            "Для доступа к материалам необходимо\nвыполнить вход в аккаунт.",
            size=12,
            color=Color.TEXT_SECONDARY,
            text_align=ft.TextAlign.CENTER,
        )
        _auth_steps = [
            "Дождитесь открытия браузера.",
            "Выполните вход в аккаунт.",
            "Вернитесь в приложение.",
            "Нажмите «Продолжить».",
        ]
        self._auth_instructions = ft.Container(
            padding=ft.Padding.symmetric(vertical=2),
            content=ft.Column(
                spacing=2,
                controls=[
                    ft.Row(
                        spacing=6,
                        controls=[
                            ft.Text(
                                f"{i + 1}.",
                                size=12,
                                color=Color.ACCENT_LIGHT,
                                weight=ft.FontWeight.W_600,
                            ),
                            ft.Text(step, size=12, color=Color.TEXT_SECONDARY),
                        ],
                    )
                    for i, step in enumerate(_auth_steps)
                ],
            ),
        )
        self._auth_status = ft.Text(
            "Ожидаем вход в браузере...",
            size=13,
            color=Color.ACCENT_LIGHT,
            weight=ft.FontWeight.W_500,
            text_align=ft.TextAlign.CENTER,
            height=20,
        )

        self._auth_overlay_task: asyncio.Task | None = None

        self._download_overlay_content = ft.Column(
            tight=True,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=12,
            controls=[
                ft.Icon(ft.Icons.VIDEO_LIBRARY_ROUNDED, size=38, color=Color.ACCENT_LIGHT),
                self._download_title,
                self._download_rows_container,
                self._continue_btn,
                self._cancel_btn,
            ],
        )
        self._overlay_card = ft.Container(
            width=600,
            padding=ft.Padding.all(24),
            border_radius=20,
            bgcolor=Color.BG_CARD,
            border=ft.Border.all(1, Color.ACCENT_GLOW),
            shadow=ft.BoxShadow(
                blur_radius=40,
                color=Color.ACCENT_GLOW,
                offset=ft.Offset(0, 8),
            ),
            gradient=Gradient.CARD,
            opacity=0,
            offset=ft.Offset(0, 0.15),
            animate_opacity=ft.Animation(350, ft.AnimationCurve.EASE_OUT),
            animate_offset=ft.Animation(350, ft.AnimationCurve.EASE_OUT),
            animate=ft.Animation(300, ft.AnimationCurve.EASE_OUT),
            content=self._download_overlay_content,
        )

        self.overlay = ft.Container(
            expand=True,
            left=0,
            right=0,
            top=0,
            bottom=0,
            bgcolor=ft.Colors.with_opacity(0.7, ft.Colors.BLACK),
            visible=False,
            content=ft.Container(
                expand=True,
                padding=16,
                alignment=ft.Alignment.CENTER,
                content=self._overlay_card,
            ),
        )
        self._overlay_transition = OverlayTransition(page, self.overlay, self._overlay_card)

        self.error_overlay = ft.Container(
            expand=True,
            bgcolor="rgba(0,0,0,0.7)",
            visible=False,
            content=ft.Row(
                expand=True,
                alignment=ft.MainAxisAlignment.CENTER,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Column(
                        alignment=ft.MainAxisAlignment.CENTER,
                        controls=[
                            ft.Container(
                                width=420,
                                padding=ft.Padding.all(24),
                                border_radius=20,
                                bgcolor=Color.BG_CARD,
                                border=ft.Border.all(1, Color.BORDER),
                                shadow=Shadow.CARD,
                                gradient=Gradient.CARD,
                                content=ft.Column(
                                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                                    spacing=20,
                                    controls=[
                                        ft.Row(
                                            alignment=ft.MainAxisAlignment.END,
                                            controls=[
                                                ft.Container(
                                                    content=ft.Icon(
                                                        ft.Icons.CLOSE,
                                                        size=20,
                                                        color=Color.TEXT_SECONDARY,
                                                    ),
                                                    padding=ft.Padding.all(4),
                                                    border_radius=6,
                                                    ink=True,
                                                    on_click=self._dismiss_error,
                                                ),
                                            ],
                                        ),
                                        ft.Icon(ft.Icons.ERROR_OUTLINE, size=56, color=Color.RED),
                                        ft.Text(
                                            "Папка сохранения не найдена!",
                                            size=20,
                                            weight=ft.FontWeight.W_600,
                                            color=Color.TEXT,
                                            text_align=ft.TextAlign.CENTER,
                                        ),
                                        ft.Text(
                                            f"Путь: {self.state.save_path}",
                                            size=13,
                                            color=Color.TEXT_MUTED,
                                            text_align=ft.TextAlign.CENTER,
                                        ),
                                        ft.Container(
                                            content=ft.Text(
                                                "Выбрать другую папку",
                                                size=15,
                                                weight=ft.FontWeight.W_600,
                                                color=Color.TEXT,
                                            ),
                                            padding=ft.Padding.symmetric(
                                                horizontal=24, vertical=12
                                            ),
                                            border_radius=10,
                                            gradient=Gradient.ACCENT,
                                            ink=True,
                                            on_click=self._dismiss_error_and_pick,
                                        ),
                                    ],
                                ),
                            ),
                        ],
                    ),
                ],
            ),
        )

        self.view = ft.Container(
            expand=True,
            gradient=Glass.BACKGROUND,
            content=ft.Stack(
                expand=True,
                controls=[
                    ft.Column(
                        spacing=0,
                        controls=[
                            self._build_header(),
                            divider(Glass.DIVIDER),
                            ft.Container(
                                expand=True,
                                padding=ft.Padding.only(left=32, right=32, top=20, bottom=20),
                                content=ft.Row(
                                    spacing=24,
                                    controls=[
                                        ft.Container(
                                            width=320,
                                            content=self.side_content,
                                        ),
                                        ft.Container(
                                            expand=True,
                                            content=ft.Column(
                                                spacing=16,
                                                controls=[
                                                    self._build_toolbar(),
                                                    self.course_list,
                                                ],
                                            ),
                                        ),
                                    ],
                                ),
                            ),
                        ],
                    ),
                    self._remove_menu.control,
                    self.overlay,
                    self._diagnostics.control,
                    self.error_overlay,
                ],
            ),
        )
        self._update_selected_count()

    def _build_header(self) -> ft.Container:
        total_lessons = sum(course.lesson_count for course in self.data)
        self._course_title = ft.Text(
            "Мои курсы",
            size=24,
            weight=ft.FontWeight.W_700,
            color=Color.TEXT,
            tooltip=f"{len(self.data)} курсов · {total_lessons} уроков",
        )
        self._clear_courses_button = ft.IconButton(
            icon=ft.Icons.PLAYLIST_REMOVE_ROUNDED,
            icon_color=Color.RED,
            icon_size=20,
            bgcolor=ft.Colors.TRANSPARENT,
            tooltip="Очистить список курсов и уроков",
            on_click=self._delete_courses,
        )
        self._clear_authorization_button = ft.IconButton(
            icon=ft.Icons.COOKIE_OUTLINED,
            icon_color=Color.YELLOW,
            icon_size=20,
            bgcolor=ft.Colors.TRANSPARENT,
            tooltip="Очистить авторизацию (cookies)",
            on_click=self._clear_authorization,
        )
        return ft.Container(
            padding=ft.Padding.symmetric(horizontal=32, vertical=16),
            bgcolor="#26090D19",
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Row(
                        spacing=16,
                        controls=[
                            ft.Container(
                                width=42,
                                height=42,
                                border_radius=12,
                                bgcolor="#46101626",
                                border=ft.Border.all(1, Glass.BORDER_LIGHT),
                                content=ft.Icon(
                                    ft.Icons.FILE_DOWNLOAD_OUTLINED,
                                    size=24,
                                    color=Glass.FOLDER,
                                ),
                            ),
                            self._course_title,
                        ],
                    ),
                    ft.Container(
                        content=ft.Row(
                            spacing=8,
                            controls=[
                                ft.Container(
                                    content=ft.Row(
                                        [
                                            ft.Icon(
                                                ft.Icons.SPEED_ROUNDED,
                                                size=15,
                                                color=Color.GREEN,
                                            ),
                                            self._speed_text,
                                        ],
                                        spacing=5,
                                    ),
                                    padding=ft.Padding.symmetric(horizontal=10, vertical=5),
                                    border_radius=8,
                                    bgcolor=ft.Colors.TRANSPARENT,
                                    tooltip=(
                                        "Средняя скорость загрузки видео "
                                        "(обновляется раз в 3 секунды)"
                                    ),
                                ),
                                self._clear_courses_button,
                                self._clear_authorization_button,
                            ],
                        ),
                    ),
                ],
            ),
        )

    def _build_toolbar(self) -> ft.Container:
        return ft.Container(
            padding=ft.Padding.symmetric(vertical=2),
            content=ft.Row(
                spacing=10,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[self._search_query],
            ),
        )

    def _build_course_list(self, *, reuse_existing: bool = False) -> None:
        previous = self._course_trees
        trees: dict[int, CourseTreeView] = {}
        self.lesson_refs.clear()
        self.folder_refs.clear()
        self.folder_badges.clear()
        self._folder_rows.clear()
        for course in self.data:
            key = id(course)
            tree = previous.get(key) if reuse_existing else None
            if tree is None:
                tree = build_course_tree(
                    course,
                    accent=Glass.FOLDER,
                    selected_urls=self.state.selected_lesson_urls,
                    expanded_urls=self.state.expanded_course_urls,
                    query=self.state.search_query,
                    on_folder_toggle=self._toggle_course,
                    on_folder_selection=self._set_course_selection,
                    on_lesson_selection=self._set_lesson_selection,
                    on_context_menu=self._open_course_menu,
                )
            trees[key] = tree
            self.lesson_refs.update(tree.lesson_checkboxes)
            self.folder_refs.update(tree.folder_checkboxes)
            self.folder_badges.update(tree.folder_badges)
            self._folder_rows.update(tree.folder_rows)

        if reuse_existing:
            retained: list[ft.Control] = [
                tree.control for key, tree in previous.items() if key in trees
            ]
            if len(retained) < min(len(previous), len(trees)):
                # Flet otherwise compares every unmounted control with every replacement.
                self.course_list.controls = retained
                self.page.update(self.course_list)
        self._course_trees = trees
        self.course_list.controls = [tree.control for tree in trees.values()]

    @trace_operation("course_expand_toggle")
    def _toggle_course(self, course_url: str, expanded: bool):
        ft.context.disable_auto_update()
        if expanded:
            self.state.expanded_course_urls.add(course_url)
        else:
            self.state.expanded_course_urls.discard(course_url)
        row = self._folder_rows.get(course_url)
        if row is not None:
            row.set_expanded(expanded)
            self.page.update(row.tile)

    @trace_operation("course_search")
    def _on_search(self, e):
        self.state.search_query = e.control.value.strip()
        self._build_course_list()
        self.page.update()

    @trace_operation("lesson_selection")
    def _set_lesson_selection(self, lesson: Lesson, selected: bool) -> None:
        ft.context.disable_auto_update()
        if selected:
            self.state.selected_lesson_urls.add(lesson.url)
        else:
            self.state.selected_lesson_urls.discard(lesson.url)
        self._update_selected_count()

    @trace_operation("course_selection")
    def _set_course_selection(self, course: Course, selected: bool) -> None:
        ft.context.disable_auto_update()
        urls = {item.lesson.url for item in iter_course_lessons(course)}
        if selected:
            self.state.selected_lesson_urls.update(urls)
        else:
            self.state.selected_lesson_urls.difference_update(urls)
        self._update_selected_count()

    def _build_side_panel(self):
        total_lessons = sum(course.lesson_count for course in self.data)

        self._total_label = ft.Text(
            f"/ {total_lessons}",
            size=18,
            color=Color.TEXT_MUTED,
            weight=ft.FontWeight.W_500,
        )

        def _stat_card() -> ft.Container:
            return glass_container(
                content=ft.Column(
                    spacing=16,
                    controls=[
                        ft.Row(
                            spacing=14,
                            controls=[
                                ft.Container(
                                    width=4,
                                    height=28,
                                    border_radius=2,
                                    bgcolor=Color.ACCENT_LIGHT,
                                ),
                                ft.Icon(
                                    ft.Icons.FILE_DOWNLOAD_OUTLINED,
                                    size=25,
                                    color=Glass.FOLDER,
                                ),
                                ft.Text(
                                    "Загрузка",
                                    size=18,
                                    weight=ft.FontWeight.W_700,
                                    color=Color.TEXT,
                                ),
                            ],
                        ),
                        divider(Glass.DIVIDER),
                        ft.Container(
                            height=70,
                            padding=16,
                            border_radius=12,
                            bgcolor=Glass.INSET,
                            border=ft.Border.all(1, "#BF080B16"),
                            content=ft.Column(
                                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                                spacing=4,
                                controls=[
                                    ft.Row(
                                        alignment=ft.MainAxisAlignment.CENTER,
                                        spacing=6,
                                        controls=[
                                            self.selected_label,
                                            self._total_label,
                                        ],
                                    ),
                                ],
                            ),
                        ),
                    ],
                ),
            )

        def _quality_card() -> ft.Container:
            option_style = ft.ButtonStyle(
                bgcolor={
                    ft.ControlState.HOVERED: Glass.MENU_HOVER,
                    ft.ControlState.FOCUSED: Glass.MENU_HOVER,
                },
                color=Color.TEXT,
            )
            return glass_container(
                content=ft.Column(
                    spacing=12,
                    controls=[
                        ft.Text(
                            "Качество видео",
                            size=16,
                            weight=ft.FontWeight.W_600,
                            color=Color.TEXT,
                        ),
                        divider(Glass.DIVIDER),
                        ft.Dropdown(
                            width=280,
                            value=self.state.quality,
                            options=[
                                ft.DropdownOption(key=key, text=label, style=option_style)
                                for key, label in (
                                    ("auto", "Авто (максимальное)"),
                                    ("1080", "1080p"),
                                    ("720", "720p"),
                                    ("480", "480p"),
                                    ("360", "360p"),
                                )
                            ],
                            on_select=self._on_quality_change,
                            text_style=ft.TextStyle(size=14, color=Color.TEXT),
                            bgcolor=Glass.MENU_SURFACE,
                            menu_style=ft.MenuStyle(
                                bgcolor=Glass.MENU_SURFACE,
                                elevation=12,
                                shadow_color="#B3000000",
                                side=ft.BorderSide(1, Glass.BORDER_LIGHT),
                                shape=ft.RoundedRectangleBorder(radius=10),
                            ),
                            border_color="#BF080B16",
                            border_width=1,
                            border_radius=10,
                            focused_border_color=Color.ACCENT,
                            color=Color.TEXT,
                            height=48,
                        ),
                    ],
                ),
            )

        def _save_path_card() -> ft.Container:
            return glass_container(
                content=ft.Column(
                    spacing=12,
                    controls=[
                        ft.Text(
                            "Папка сохранения",
                            size=16,
                            weight=ft.FontWeight.W_600,
                            color=Color.TEXT,
                        ),
                        divider(Glass.DIVIDER),
                        ft.Row(
                            spacing=8,
                            controls=[
                                ft.TextField(
                                    value=self.state.save_path,
                                    read_only=True,
                                    expand=True,
                                    hint_text="Выберите папку...",
                                    hint_style=ft.TextStyle(color=Color.TEXT_MUTED, size=13),
                                    color=Color.TEXT,
                                    bgcolor=Glass.FIELD,
                                    border_color=Glass.BORDER_LIGHT,
                                    border_width=1,
                                    border_radius=10,
                                    text_style=ft.TextStyle(size=13),
                                    height=44,
                                ),
                                ft.Container(
                                    content=ft.Icon(
                                        ft.Icons.FOLDER_OPEN_ROUNDED,
                                        size=20,
                                        color=Color.TEXT,
                                    ),
                                    width=44,
                                    height=44,
                                    border_radius=10,
                                    gradient=Glass.BUTTON,
                                    border=ft.Border.all(1, "#668D57F2"),
                                    ink=True,
                                    on_click=self._pick_directory,
                                ),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                    ],
                ),
            )

        def _actions_card() -> ft.Container:
            return glass_container(
                content=ft.Column(
                    spacing=10,
                    controls=[
                        ft.Text(
                            "Действия",
                            size=16,
                            weight=ft.FontWeight.W_600,
                            color=Color.TEXT,
                        ),
                        divider(Glass.DIVIDER),
                        ft.Container(
                            content=ft.Row(
                                spacing=10,
                                controls=[
                                    ft.Container(
                                        content=ft.Row(
                                            [
                                                ft.Icon(
                                                    ft.Icons.SELECT_ALL_ROUNDED,
                                                    size=18,
                                                    color=Color.TEXT_SECONDARY,
                                                ),
                                                ft.Text(
                                                    "Выбрать все",
                                                    size=14,
                                                    weight=ft.FontWeight.W_500,
                                                    color=Color.TEXT,
                                                ),
                                            ],
                                            spacing=6,
                                            alignment=ft.MainAxisAlignment.CENTER,
                                        ),
                                        padding=ft.Padding.symmetric(horizontal=16, vertical=10),
                                        border_radius=10,
                                        border=ft.Border.all(1, "#BF080B16"),
                                        bgcolor=Glass.INSET,
                                        ink=True,
                                        on_click=self._select_all,
                                        expand=True,
                                    ),
                                    ft.Container(
                                        content=ft.Row(
                                            [
                                                ft.Icon(
                                                    ft.Icons.DESELECT_ROUNDED,
                                                    size=18,
                                                    color=Color.TEXT_SECONDARY,
                                                ),
                                                ft.Text(
                                                    "Убрать все",
                                                    size=14,
                                                    weight=ft.FontWeight.W_500,
                                                    color=Color.TEXT,
                                                ),
                                            ],
                                            spacing=6,
                                            alignment=ft.MainAxisAlignment.CENTER,
                                        ),
                                        padding=ft.Padding.symmetric(horizontal=16, vertical=10),
                                        border_radius=10,
                                        border=ft.Border.all(1, "#BF080B16"),
                                        bgcolor=Glass.INSET,
                                        ink=True,
                                        on_click=self._unselect_all,
                                        expand=True,
                                    ),
                                ],
                            ),
                        ),
                        accent_button(
                            "Скачать выбранное",
                            on_click=self._start_download,
                            icon=ft.Icons.DOWNLOAD_ROUNDED,
                            height=48,
                            glass=True,
                        ),
                    ],
                ),
            )

        self.side_content.controls = [
            _stat_card(),
            _quality_card(),
            _save_path_card(),
            _actions_card(),
        ]

    def _on_quality_change(self, e):
        self.state.quality = e.control.value

    async def _pick_directory(self, e):
        kwargs = {"dialog_title": "Выберите папку для сохранения видео"}
        if Path(self.state.save_path).is_absolute():
            kwargs["initial_directory"] = self.state.save_path
        try:
            path = await self.file_picker.get_directory_path(**kwargs)
        except Exception:
            kwargs.pop("initial_directory", None)
            path = await self.file_picker.get_directory_path(**kwargs)
        if path:
            self.state.save_path = path
            self._controller.save_save_path(path)
            self._build_side_panel()
            self.page.update()

    async def _find_duplicates(self, folder: Path, run_id: int, _event) -> None:
        ft.context.disable_auto_update()
        if (
            self._disposed
            or run_id != self._active_download_id
            or self._completion_flow is None
            or self._completion_flow.state.step is not CompletionStep.RESULT
            or self._confirmation_dialog is not None
            or self._clear_is_blocked()
        ):
            return
        await self._duplicates.open(folder)

    def _delete_courses(self, e=None) -> None:
        self._request_clear("courses")

    def _clear_authorization(self, e=None) -> None:
        self._request_clear("authorization")

    def _clear_is_blocked(self) -> bool:
        duplicates = getattr(self, "_duplicates", None)
        return (
            self.state.downloading
            or self.state.cancelling
            or self.state.clearing
            or (duplicates is not None and duplicates.active)
        )

    def _refresh_clear_actions(self) -> None:
        for name in ("_clear_courses_button", "_clear_authorization_button"):
            button = getattr(self, name, None)
            if button is not None:
                button.disabled = self._clear_is_blocked()

    async def _open_course_menu(
        self, course: Course, lesson: Lesson | None, position: ft.Offset
    ) -> None:
        if (
            not self._disposed
            and self._confirmation_dialog is None
            and not self._clear_is_blocked()
        ):
            await self._remove_menu.show(course, lesson, position)

    def _request_remove_item(self, course: Course, lesson: Lesson | None) -> None:
        if self._disposed or self._confirmation_dialog is not None:
            return
        if self._clear_is_blocked():
            self._show_snack("Дождитесь завершения текущей операции", is_error=True)
            return

        async def confirm(_event) -> None:
            if self._confirmation_dialog is dialog:
                await self._confirm_remove_item(course, lesson)

        dialog = build_removal_confirmation(
            course.title if lesson is None else lesson.title,
            is_folder=lesson is None,
            on_confirm=confirm,
            on_cancel=self._close_clear_confirmation,
            on_dismiss=self._on_clear_confirmation_dismissed,
        )
        self._confirmation_dialog = dialog
        self.page.show_dialog(dialog)

    async def _confirm_remove_item(self, course: Course, lesson: Lesson | None) -> None:
        ft.context.disable_auto_update()
        self._close_clear_confirmation()
        if self._disposed:
            return
        if self._clear_is_blocked():
            self._show_snack("Дождитесь завершения текущей операции", is_error=True)
            return

        self.state.clearing = True
        changed: list[ft.Control] = [self._clear_courses_button, self._clear_authorization_button]
        self._refresh_clear_actions()
        self.page.update(*changed)
        try:
            remaining = await asyncio.to_thread(
                self._controller.remove_course_item, self.data, course, lesson
            )
        except (DownloaderError, OSError):
            if not self._disposed:
                self._show_snack("Не удалось сохранить список курсов", is_error=True)
            return
        else:
            if self._disposed:
                return
            self.data = remaining
            remaining_urls = {
                item.lesson.url for root in remaining for item in iter_course_lessons(root)
            }
            self.state.selected_lesson_urls.intersection_update(remaining_urls)
            self._build_course_list(reuse_existing=True)
            total = sum(root.lesson_count for root in remaining)
            self.selected_label.value = str(len(self.state.selected_lesson_urls))
            self._total_label.value = f"/ {total}"
            self._course_title.tooltip = f"{len(remaining)} курсов · {total} уроков"
            changed.extend(
                (self.course_list, self.selected_label, self._total_label, self._course_title)
            )
        finally:
            self.state.clearing = False
            if not self._disposed:
                self._refresh_clear_actions()
                self.page.update(*changed)
        if not remaining:
            await self._on_navigate_start()

    @trace_operation("clear_confirmation_open")
    def _request_clear(self, target: ClearTarget) -> None:
        if self._confirmation_dialog is not None:
            return
        if self._clear_is_blocked():
            self._show_snack("Дождитесь завершения текущей операции", is_error=True)
            return

        async def confirm(_event):
            await self._confirm_clear(target)

        self._confirmation_dialog = build_clear_confirmation(
            target,
            on_confirm=confirm,
            on_cancel=self._close_clear_confirmation,
            on_dismiss=self._on_clear_confirmation_dismissed,
        )
        self.page.show_dialog(self._confirmation_dialog)

    def _close_clear_confirmation(self, _event=None) -> None:
        if self._confirmation_dialog is not None:
            self.page.pop_dialog()
            self._confirmation_dialog = None

    def _on_clear_confirmation_dismissed(self, _event=None) -> None:
        if _event is None or _event.control is self._confirmation_dialog:
            self._confirmation_dialog = None

    async def _confirm_clear(self, target: ClearTarget) -> None:
        if self._confirmation_dialog is None:
            return
        self._close_clear_confirmation()
        if self._clear_is_blocked():
            self._show_snack("Дождитесь завершения текущей операции", is_error=True)
            return
        self.state.clearing = True
        self._refresh_clear_actions()
        self.page.update()
        succeeded = False
        try:
            if target == "courses":
                await asyncio.to_thread(self._controller.delete_courses)
            else:
                await self._controller.clear_authorization()
            succeeded = True
        except DownloaderError as error:
            self._show_snack(str(error), is_error=True)
        except OSError:
            self._show_snack(
                "Не удалось выполнить очистку. Проверьте права доступа и повторите попытку.",
                is_error=True,
            )
        finally:
            self.state.clearing = False
            self._refresh_clear_actions()
            self.page.update()
        if succeeded:
            if target == "courses":
                await self._on_navigate_start()
            else:
                self._show_snack(
                    "Авторизация очищена. При следующем открытии курса войдите заново."
                )

    def _update_selected_count(self, e=None):
        self.selected_label.value = str(len(self.state.selected_lesson_urls))
        changed: list[ft.Control] = [self.selected_label]
        for row in self._folder_rows.values():
            for checkbox, badge in zip(row.lesson_checkboxes, row.lesson_badges, strict=True):
                selected = checkbox.data in self.state.selected_lesson_urls
                if checkbox.value != selected:
                    checkbox.value = selected
                    changed.append(checkbox)
                text = "1 из 1" if selected else "1 урок"
                if badge.value != text:
                    badge.value = text
                    changed.append(badge)
            selected_count = len(row.lesson_urls & self.state.selected_lesson_urls)
            selected = bool(row.lesson_urls and selected_count == len(row.lesson_urls))
            if row.checkbox.value != selected:
                row.checkbox.value = selected
                changed.append(row.checkbox)
            text = folder_badge_text(selected_count, len(row.lesson_urls))
            if row.badge.value != text:
                row.badge.value = text
                changed.append(row.badge)
        self.page.update(*changed)

    @trace_operation("lessons_select_all")
    def _select_all(self, e):
        ft.context.disable_auto_update()
        self.state.selected_lesson_urls = {
            item.lesson.url for course in self.data for item in iter_course_lessons(course)
        }
        self._update_selected_count()

    @trace_operation("lessons_unselect_all")
    def _unselect_all(self, e):
        ft.context.disable_auto_update()
        self.state.selected_lesson_urls.clear()
        self._update_selected_count()

    def _dismiss_error(self, e):
        self.error_overlay.visible = False
        self.page.update()

    async def _dismiss_error_and_pick(self, e):
        self.error_overlay.visible = False
        await self._pick_directory(None)
        self.page.update()

    @staticmethod
    def _log_color(line: str) -> str:
        if "Сегменты" in line or "сегмент" in line.lower():
            return "#F59E0B"
        if line.startswith(("✅", "✓")):
            return Color.GREEN
        if line.startswith("❌") or "Ошибка" in line:
            return Color.RED
        return Color.TEXT_SECONDARY

    @staticmethod
    def _parse_summary(summary_lines: list[str]) -> tuple[list[str], list[str]]:
        header: list[str] = []
        failed: list[str] = []
        for line in summary_lines:
            if line.startswith("✗"):
                failed.append(line)
            else:
                header.append(line)
        return header, failed

    def _can_follow_download_rows(self) -> bool:
        return bool(
            self.state.downloading
            and not self._preparing_download
            and self._download_view_active
            and not self._disposed
        )

    def _download_target_index(self, lesson_url: str) -> int:
        for index, candidate_url in enumerate(self._download_rows, start=1):
            if candidate_url == lesson_url:
                return index
        return 0

    def _follow_download_lesson(self, lesson_url: str) -> None:
        self._active_lesson_url = lesson_url
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.follow(lesson_url)

    def _on_download_rows_interaction(self, _event) -> None:
        ft.context.disable_auto_update()
        if self._can_follow_download_rows():
            self._download_follow.pause_for_interaction("tap")

    def _download_scroll_target(self, lesson_url: str) -> str:
        previous_url = lesson_url
        for candidate_url in self._download_rows:
            if candidate_url == lesson_url:
                return previous_url
            previous_url = candidate_url
        return lesson_url

    def _on_download_rows_scroll(self, event: ft.OnScrollEvent) -> None:
        # Scroll notifications change follow state, not controls; skip Flet's page-wide patch.
        ft.context.disable_auto_update()
        if not self._can_follow_download_rows() or event.event_type is not ft.ScrollType.USER:
            return
        self._download_follow.pause_for_interaction("scroll")

    def _reset_download_follow(self) -> None:
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.reset()
        self._active_lesson_url = None

    def _create_download_list(self) -> None:
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.dispose()
        self._active_lesson_url = None
        self._download_rows_column = ft.Column(
            spacing=5,
            scroll=ft.ScrollMode.AUTO,
            scroll_interval=100,
            on_scroll=self._on_download_rows_scroll,
        )
        self._download_follow = DownloadListFollow(
            self.page,
            self._download_rows_column,
            can_follow=self._can_follow_download_rows,
            target_for=self._download_scroll_target,
            target_index=self._download_target_index,
            screen_id=id(self),
            logger=_LOGGER,
            pause_seconds=_DOWNLOAD_FOLLOW_PAUSE_SECONDS,
        )

    @staticmethod
    def _is_progress_line(text: str) -> bool:
        return "Сегменты:" in text or "Сегментов:" in text

    def _should_log(self, line: str) -> bool:
        stripped = line.lstrip()
        if stripped.startswith(("Старт скачивания", "✓", "❌")):
            return True
        if "▶" in line:
            return True
        return self._is_progress_line(line) or "Ошибка" in line

    def _update_download_title(self, line: str) -> bool:
        check = line.lower()
        if "сегмент" in check and "нет" not in check:
            title = "Загрузка видео"
        elif "не получен" in check:
            title = "Плейлист не найден"
        elif "получение запроса" in check:
            title = "Получение запроса"
        elif "▶" in line:
            title = "Загрузка страницы урока"
        elif "авторизац" in check:
            title = "Проверка авторизации"
        else:
            return False
        if self._download_title.value != title:
            self._download_title.value = title
            return True
        return False

    def _refresh_title(self, changed: bool):
        if changed and getattr(self, "_download_view_active", True):
            with contextlib.suppress(IndexError, RuntimeError):
                self.page.update(self._download_title)

    def _add_log(self, line: str):
        title_changed = self._update_download_title(line)
        if not self._should_log(line):
            self._refresh_title(title_changed)
            return
        self.log_lines.append(line)
        color = self._log_color(line)
        self._log_column.controls.append(ft.Text(line, size=13, color=color, selectable=False))
        del self.log_lines[:-200]
        del self._log_column.controls[:-200]
        self._refresh_title(title_changed)

    def _update_last_log(self, line: str):
        title_changed = self._update_download_title(line)
        if not self._should_log(line):
            self._refresh_title(title_changed)
            return
        if self._log_column.controls:
            last = self._log_column.controls[-1]
            if (
                isinstance(last, ft.Text)
                and self._is_progress_line(line)
                and self._is_progress_line(last.value)
            ):
                last.value = line
                last.color = self._log_color(line)
                if self.log_lines:
                    self.log_lines[-1] = line
                self._refresh_title(title_changed)
                return
        self._add_log(line)

    def _show_continue_btn(self):
        self._continue_btn.visible = True
        self.page.update()

    def _update_overlay(self) -> None:
        controls: list[ft.Control] = [self.overlay]
        for name in ("_clear_courses_button", "_clear_authorization_button", "_speed_text"):
            button = getattr(self, name, None)
            if button is not None:
                controls.append(button)
        self.page.update(*controls)

    def _download_overlay_layout(self) -> ft.Column:
        layout = getattr(self, "_download_overlay_content", None)
        if layout is None:
            layout = ft.Column(
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
                controls=[
                    ft.Icon(ft.Icons.VIDEO_LIBRARY_ROUNDED, size=38, color=Color.ACCENT_LIGHT),
                    self._download_title,
                    self._download_rows_container,
                    self._continue_btn,
                    self._cancel_btn,
                ],
            )
            self._download_overlay_content = layout
        return layout

    @trace_operation("overlay_download")
    def _switch_overlay_to_download(self, *, update: bool = True):
        layout = self._download_overlay_layout()
        if self._download_view_active and self._overlay_card.content is layout:
            return
        self._download_view_active = True
        self._completion_flow = None
        self._overlay_card.width = 600
        self._overlay_card.height = None
        if self._auth_overlay_task is not None:
            self._auth_overlay_task.cancel()
            self._auth_overlay_task = None

        self._download_title.value = "Подготовка"
        self._overlay_card.content = layout
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.refresh()
        if update:
            self._update_overlay()

    @trace_operation("overlay_authentication")
    def _switch_overlay_to_auth(self):
        self._download_view_active = False
        self._download_follow.refresh()
        if self._auth_overlay_task is not None:
            self._auth_overlay_task.cancel()
            self._auth_overlay_task = None

        self._continue_btn.visible = False
        self._auth_status.value = "Требуется авторизация"
        self._overlay_card.content = ft.Column(
            tight=True,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=8,
            controls=[
                self._auth_icon,
                self._auth_title,
                self._auth_desc,
                self._auth_instructions,
                self._auth_status,
                self._continue_btn,
                self._cancel_btn,
            ],
        )
        self._update_overlay()

        try:
            loop = asyncio.get_running_loop()
            self._auth_overlay_task = loop.create_task(self._auth_overlay_countdown())
        except RuntimeError:
            self._continue_btn.visible = True
            self.page.update(self._continue_btn)

    async def _auth_overlay_countdown(self):
        try:
            for i in range(5, 0, -1):
                self._auth_status.value = f"Браузер откроется через {i} сек."
                try:
                    self.page.update(self._auth_status)
                except Exception:
                    return
                await asyncio.sleep(1)

            self._auth_status.value = "Войдите в аккаунт в браузере"
            self._continue_btn.visible = True
            with contextlib.suppress(Exception):
                self.page.update(self._auth_status, self._continue_btn)
        except asyncio.CancelledError:
            pass

    @trace_operation("authentication_continue_click")
    def _send_continue(self, e):
        self._continue_btn.visible = False
        self._switch_overlay_to_download()
        self._controller.continue_authentication()

    @trace_operation("download_start")
    def _start_download(self, e):
        ft.context.disable_auto_update()
        if self._clear_is_blocked():
            return
        lessons_to_download = selected_course_lessons(
            self.data,
            self.state.selected_lesson_urls,
        )
        if not lessons_to_download:
            self._show_snack("Нет выбранных уроков", is_error=True)
            return

        self.state.downloading = True
        self.state.cancelling = False
        self._preparing_download = True
        self._preparation_total = len(lessons_to_download)
        self._refresh_clear_actions()
        self._active_download_id += 1
        run_id = self._active_download_id
        save_path = self.state.save_path
        self._download_folder = Path(save_path).absolute()
        _LOGGER.info(
            "download_started screen=%x run=%s lessons=%s",
            id(self),
            run_id,
            len(lessons_to_download),
        )
        self._row_transitions.reset()
        self._cancel_btn.disabled = False
        self._cancel_btn.content = "Отмена"
        self._speed_text.value = "Средняя: —"
        self.log_lines.clear()
        self._log_column.controls.clear()
        self._diagnostic_reports.clear()
        self._diagnostic_reports_by_title.clear()
        self._diagnostic_fallbacks.clear()
        self._diagnostics.close(update=False)
        self._diagnostic_open = False
        self._download_rows.clear()
        # A remounted list must not reuse Flet's snapshots from the previous queue.
        self._create_download_list()
        self._download_rows_stack.controls[0] = self._download_rows_column
        groups = [ft.Column(spacing=5) for _ in range(0, len(lessons_to_download), 24)]
        self._download_rows_column.controls.extend(groups)
        self._preparation_status.value = f"Подготовлено: 0 из {len(lessons_to_download)}"
        self._preparation_reveal.show()
        self._continue_btn.visible = False
        self._switch_overlay_to_download(update=False)
        self._download_title.value = "Подготавливаем очередь…"
        self._overlay_transition.show()
        self.page.update(
            self._clear_courses_button, self._clear_authorization_button, self._speed_text
        )
        _LOGGER.info("download_preparation_shown screen=%x run=%s", id(self), run_id)
        self._preparation_task = self.page.run_task(
            self._prepare_download,
            lessons_to_download,
            groups,
            self.state.quality,
            save_path,
            run_id,
        )

    async def _prepare_download(
        self,
        lessons: list[SelectedLesson],
        groups: list[ft.Column],
        quality: str,
        save_path: str,
        run_id: int,
    ) -> None:
        try:
            await asyncio.sleep(0.025)
            if not await asyncio.to_thread(Path(save_path).is_dir):
                if self._disposed or run_id != self._active_download_id:
                    return
                self._preparing_download = False
                self.state.downloading = False
                self._overlay_transition.close(update=False)
                self.error_overlay.visible = True
                self._refresh_clear_actions()
                self.page.update(self.overlay, self.error_overlay)
                self.page.update(self._clear_courses_button, self._clear_authorization_button)
                return
            with trace_operation("download_prepare_queue", lessons=len(lessons), run=run_id):
                for group_index, group in enumerate(groups):
                    if self._disposed or run_id != self._active_download_id:
                        return
                    for item in lessons[group_index * 24 : (group_index + 1) * 24]:
                        row = build_download_lesson_row(
                            item,
                            on_details=partial(self._show_lesson_diagnostics, item.lesson.url),
                        )
                        self._download_rows[item.lesson.url] = row
                        group.controls.append(row.control)
                    self._preparation_status.value = (
                        f"Подготовлено: {len(self._download_rows)} из {len(lessons)}"
                    )
                    self.page.update(group, self._preparation_status)
                    await asyncio.sleep(0.008)
            if self._disposed or run_id != self._active_download_id:
                return
            self._download_title.value = "Подготовка"
            self._preparation_reveal.reveal()
            self.page.update(self._download_title)
            request = self._controller.make_request(lessons, quality, save_path)
            self._preparing_download = False
            self._preparation_task = None
            self._add_log(f"Старт скачивания: {len(lessons)} уроков")
            self._launch_download(request, run_id)
        except asyncio.CancelledError:
            return
        except Exception as error:
            _LOGGER.error("download_preparation_failed error_type=%s", type(error).__name__)
            self._preparing_download = False
            self._preparation_task = None
            if self._disposed or run_id != self._active_download_id:
                return
            self._finish_download("Не удалось подготовить очередь загрузки.", True, run_id=run_id)

    def _launch_download(self, request, run_id: int) -> None:
        self._controller.start_download(
            request,
            on_event=lambda event: self._ui_callbacks.post(
                partial(self._handle_download_event, event, run_id=run_id),
                kind="event",
                replace_key=(run_id, event.lesson_url, event.video_index, event.stage)
                if event.type is DownloadEventType.PROGRESS
                else None,
            ),
            on_finished=lambda summary: self._ui_callbacks.post(
                partial(self._finish_summary, summary, run_id=run_id), kind="finished"
            ),
            on_failed=lambda error: self._ui_callbacks.post(
                partial(self._finish_download, f"Ошибка: {error}", True, run_id=run_id),
                kind="failed",
            ),
        )

    def _handle_download_event(self, event: DownloadEvent, *, run_id: int | None = None) -> None:
        if run_id is not None and run_id != self._active_download_id:
            return
        if not self.state.downloading:
            return
        _LOGGER.log(
            logging.DEBUG if event.type is DownloadEventType.PROGRESS else logging.INFO,
            "download_event screen=%x run=%s type=%s",
            id(self),
            self._active_download_id,
            event.type.value,
        )
        self._remember_diagnostic(event)
        if event.type is DownloadEventType.AUTH_REQUIRED:
            self._switch_overlay_to_auth()
            return
        if event.type is DownloadEventType.AUTHENTICATED:
            self._switch_overlay_to_download()
        elif event.type is DownloadEventType.PROGRESS:
            if event.stage in _PROCESSING_STAGES:
                self._download_title.value = _PROCESSING_STAGES[event.stage][0]
                self._speed_text.value = "Средняя: —"
            else:
                self._update_last_log(event.message)
                self._download_title.value = (
                    "Загрузка звука" if event.stage == "audio_segments" else "Загрузка видео"
                )
                if event.speed_bps is not None:
                    self._speed_text.value = f"Средняя: {self._format_speed(event.speed_bps)}"
            self._update_download_row(event, update_header=True)
            return
        elif event.type is DownloadEventType.LESSON_STARTED:
            self._download_title.value = "Проверяем видео"
            self._speed_text.value = "Средняя: —"
            self._add_log(f"▶ {event.lesson}")
            self._update_download_row(event, update_header=True)
            if event.lesson_url:
                self._follow_download_lesson(event.lesson_url)
            return
        elif event.type is DownloadEventType.VIDEO_FOUND:
            self._download_title.value = (
                "Загрузка звука" if event.stage == "audio_segments" else "Загрузка видео"
            )
            self._speed_text.value = "Средняя: —"
            self._update_download_row(event, update_header=True)
        elif event.type in {
            DownloadEventType.LESSON_COMPLETED,
            DownloadEventType.LESSON_SKIPPED,
            DownloadEventType.LESSON_NO_VIDEO,
        }:
            self._update_download_row(event, update_header=True)
        elif event.type is DownloadEventType.LESSON_FAILED or event.type is DownloadEventType.ERROR:
            self._update_download_row(event, update_header=True)
            self._add_log(f"❌ {event.message}")
            return
        elif event.message:
            prefix = "✓ " if event.type is DownloadEventType.LESSON_COMPLETED else ""
            self._add_log(f"{prefix}{event.message}")

    def _remember_diagnostic(self, event: DownloadEvent) -> None:
        if not event.diagnostic_report:
            return
        report = Path(event.diagnostic_report)
        if event.type is DownloadEventType.SUMMARY:
            return
        if not hasattr(self, "_diagnostic_fallbacks"):
            self._diagnostic_fallbacks = {}
        if report not in self._diagnostic_fallbacks:
            self._diagnostic_fallbacks[report] = CoursesController.describe_diagnostic(event)
        if event.lesson_url:
            self._diagnostic_reports[event.lesson_url] = report
        if event.lesson:
            self._diagnostic_reports_by_title[event.lesson] = report

    def _show_lesson_diagnostics(self, lesson_url: str) -> None:
        report = self._diagnostic_reports.get(lesson_url)
        if report is None:
            self._show_snack("Для этого урока нет отчёта", is_error=True)
            return
        self._show_diagnostic_report(report, "Отчёт по уроку")

    @trace_operation("lesson_report_open")
    def _show_diagnostic_report(self, path: Path, title: str) -> None:
        ft.context.disable_auto_update()
        if getattr(self, "_diagnostic_open", False):
            return
        if not hasattr(self, "_diagnostics"):
            self._diagnostics = DiagnosticOverlay(self.page, self._close_diagnostic_report)
        _LOGGER.info("lesson_report_open_requested screen=%x", id(self))
        cached = getattr(self, "_diagnostic_fallbacks", {}).get(path, "")
        self._diagnostic_open = True
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.set_report_open(True)
        self._diagnostics.show(path, title, cached)
        _LOGGER.info("lesson_report_opened screen=%x cached=%s", id(self), bool(cached))

    @trace_operation("lesson_report_back")
    def _close_diagnostic_report(self, _event=None) -> None:
        ft.context.disable_auto_update()
        if not self._diagnostic_open:
            return
        self._diagnostic_open = False
        self._diagnostics.close()
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.set_report_open(False)
            if self.state.downloading:
                follow.pause_for_interaction("report_back")
        _LOGGER.info("lesson_report_closed screen=%x", id(self))

    @staticmethod
    def _format_speed(speed_bps: float) -> str:
        if speed_bps >= 1024 * 1024:
            return f"{speed_bps / (1024 * 1024):.1f} МБ/с"
        if speed_bps >= 1024:
            return f"{speed_bps / 1024:.0f} КБ/с"
        return f"{speed_bps:.0f} Б/с"

    def _update_download_row(self, event: DownloadEvent, *, update_header: bool = False) -> None:
        if not event.lesson_url:
            return
        row = self._download_rows.get(event.lesson_url)
        if row is None:
            return

        motions: tuple[ft.Container, ...] = ()
        controls: list[ft.Control] = [row.control]
        if event.type is DownloadEventType.LESSON_STARTED:
            previous = self._download_rows.get(getattr(self, "_active_lesson_url", None) or "")
            if previous is not None and previous is not row and previous.set_active(False):
                controls.append(previous.control)
            row.set_active(True)
            motions = row.set_status(
                ft.Icons.VIDEO_FILE_ROUNDED, "Проверяем видео…", Color.ACCENT_LIGHT
            )
        elif event.type in {DownloadEventType.VIDEO_FOUND, DownloadEventType.PROGRESS}:
            row.set_active(True)
            if event.stage in _PROCESSING_STAGES:
                motions = row.set_status(
                    ft.Icons.MOVIE_ROUNDED, _PROCESSING_STAGES[event.stage][1], Color.ACCENT_LIGHT
                )
            else:
                status = "Загрузка звука" if event.stage == "audio_segments" else "Загрузка"
                motions = row.set_status(ft.Icons.DOWNLOADING_ROUNDED, status, Color.ACCENT_LIGHT)
            row.progress.visible = True
            processing = event.stage in _PROCESSING_STAGES
            row.progress_text.visible = processing or bool(event.total)
            row.progress_text.width = 136 if processing and not event.total else 34
            if event.total:
                current = min(event.current or 0, event.total)
                row.progress.value = current / event.total
                row.progress_text.value = f"{current * 100 // event.total}%"
            else:
                row.progress.value = None
                row.progress_text.value = _processing_details(event) if processing else ""
        elif event.type is DownloadEventType.LESSON_COMPLETED:
            row.set_active(False)
            motions = row.set_status(
                ft.Icons.CHECK_CIRCLE_ROUNDED,
                f"Готово · {event.quality}" if event.quality else "Готово",
                Color.GREEN,
            )
            row.progress.visible = False
            row.progress_text.visible = False
        elif event.type is DownloadEventType.LESSON_SKIPPED:
            row.set_active(False)
            motions = row.set_status(
                ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED,
                f"Уже скачано · {event.quality}" if event.quality else "Уже скачано",
                Color.GREEN,
            )
            row.progress.visible = False
            row.progress_text.visible = False
        elif event.type is DownloadEventType.LESSON_NO_VIDEO:
            row.set_active(False)
            motions = row.set_status(ft.Icons.CANCEL_ROUNDED, "Видео не найдено", Color.RED)
            if event.diagnostic_report:
                motions += row.show_details()
            row.progress.visible = False
            row.progress_text.visible = False
        elif event.type in {DownloadEventType.LESSON_FAILED, DownloadEventType.ERROR}:
            row.set_active(False)
            motions = row.set_status(ft.Icons.ERROR_ROUNDED, "Ошибка", Color.YELLOW)
            if event.diagnostic_report:
                motions += row.show_details()
            row.progress.visible = False
            row.progress_text.visible = False
        if not getattr(self, "_download_view_active", True):
            return
        if update_header:
            controls.extend((self._download_title, self._speed_text))
        self.page.update(*controls)
        transitions = getattr(self, "_row_transitions", None)
        if transitions is not None:
            transitions.reveal(event.lesson_url, motions)

    def _finish_summary(self, summary: DownloadSummary, *, run_id: int | None = None) -> None:
        if run_id is not None and run_id != self._active_download_id:
            return
        if summary.cancelled:
            self._mark_unfinished_rows(
                "Остановлено",
                Color.TEXT_MUTED,
                ft.Icons.STOP_CIRCLE_OUTLINED,
            )
        lines = [f"Скачано: {summary.downloaded}"]
        if summary.already_present:
            lines.append(f"Уже было на диске: {summary.already_present}")
        if summary.no_video:
            lines.append(f"Без видео: {summary.no_video}")
        if summary.failed:
            lines.append(f"Ошибки: {len(summary.failed)}")
        if summary.cancelled:
            lines.append(f"Отменено: {summary.cancelled}")
        lines.append(f"Всего выбрано: {summary.total}")
        message = "\n".join(lines)
        failed = [f"✗ {title}" for title in summary.failed]
        self._finish_download(
            message,
            is_error=bool(summary.failed)
            and not (summary.downloaded or summary.already_present or summary.cancelled),
            is_warning=bool(summary.no_video or summary.failed or summary.cancelled),
            failed=failed,
            run_id=run_id,
            cancelled=bool(summary.cancelled),
        )

    @trace_operation("download_finish")
    def _finish_download(
        self,
        message: str,
        is_error: bool = False,
        is_warning: bool = False,
        failed: list[str] | None = None,
        *,
        run_id: int | None = None,
        cancelled: bool = False,
    ):
        if run_id is not None and run_id != self._active_download_id:
            return
        self.state.downloading = False
        transitions = getattr(self, "_row_transitions", None)
        if transitions is not None:
            transitions.reset()
        _LOGGER.info(
            "download_finished screen=%x run=%s error=%s diagnostic_open=%s",
            id(self),
            run_id,
            is_error,
            getattr(self, "_diagnostic_open", False),
        )
        self.state.cancelling = False
        auth_task = getattr(self, "_auth_overlay_task", None)
        if auth_task is not None:
            auth_task.cancel()
            self._auth_overlay_task = None
        self._refresh_clear_actions()
        self._reset_download_follow()
        self._cancel_btn.disabled = False
        self._cancel_btn.content = "Отмена"
        self._speed_text.value = "Средняя: —"
        if is_error:
            self._mark_unfinished_rows("Ошибка", Color.YELLOW, ft.Icons.ERROR_ROUNDED)
        self._show_completion_overlay(message, is_error, is_warning, failed, cancelled=cancelled)

    @trace_operation("download_cancel")
    def _cancel_download(self, _event=None) -> None:
        ft.context.disable_auto_update()
        if not self.state.downloading or self.state.cancelling:
            return
        self.state.cancelling = True
        self._cancel_btn.disabled = True
        self._cancel_btn.content = "Останавливаем…"
        self._download_title.value = "Останавливаем загрузку"
        if self._preparing_download:
            self._preparing_download = False
            task, self._preparation_task = self._preparation_task, None
            if task is not None:
                task.cancel()
            self._finish_summary(
                DownloadSummary(
                    total=self._preparation_total,
                    downloaded=0,
                    cancelled=self._preparation_total,
                ),
                run_id=self._active_download_id,
            )
            return
        self._controller.cancel()
        self.page.update(self._cancel_btn)

    def _mark_unfinished_rows(self, text: str, color: str, icon: ft.IconData) -> None:
        terminal_prefixes = ("Готово", "Уже скачано", "Видео не найдено", "Ошибка")
        for row in self._download_rows.values():
            if str(row.status_text.value).startswith(terminal_prefixes):
                continue
            row.set_active(False)
            row.set_status(icon, text, color, animate=False)
            row.progress.visible = False
            row.progress_text.visible = False

    def shutdown(self, timeout: float = 6.0) -> None:
        self._controller.shutdown(timeout)

    def dispose(self) -> None:
        if getattr(self, "_disposed", False):
            return
        self._disposed = True
        remove_menu = getattr(self, "_remove_menu", None)
        if remove_menu is not None:
            remove_menu.dispose()
        duplicates = getattr(self, "_duplicates", None)
        if duplicates is not None:
            duplicates.dispose()
        preparation = getattr(self, "_preparation_task", None)
        if preparation is not None:
            preparation.cancel()
            self._preparation_task = None
        transition = getattr(self, "_overlay_transition", None)
        if transition is not None:
            transition.dispose()
        row_transitions = getattr(self, "_row_transitions", None)
        if row_transitions is not None:
            row_transitions.dispose()
        preparation_reveal = getattr(self, "_preparation_reveal", None)
        if preparation_reveal is not None:
            preparation_reveal.dispose()
        callbacks = getattr(self, "_ui_callbacks", None)
        if callbacks is not None:
            callbacks.close()
        diagnostics = getattr(self, "_diagnostics", None)
        if diagnostics is not None:
            diagnostics.dispose()
        auth_task = getattr(self, "_auth_overlay_task", None)
        if auth_task is not None:
            auth_task.cancel()
            self._auth_overlay_task = None
        _LOGGER.info("courses_screen_disposed screen=%x", id(self))
        follow = getattr(self, "_download_follow", None)
        if follow is not None:
            follow.dispose()
        self._reset_download_follow()
        if self.state.downloading and not getattr(self, "_preparing_download", False):
            self._controller.cancel()

    def _show_completion_overlay(
        self,
        message: str,
        is_error: bool = False,
        is_warning: bool = False,
        failed: list[str] | None = None,
        *,
        cancelled: bool = False,
    ) -> None:
        self._download_view_active = False
        self._overlay_card.opacity = 1
        self._overlay_card.offset = ft.Offset(0, 0)
        detail_titles = list(
            dict.fromkeys(
                [
                    *(
                        line[1:].strip() if line.startswith("✗") else line
                        for line in (failed or [])
                    ),
                    *getattr(self, "_diagnostic_reports_by_title", {}),
                ]
            )
        )
        folder = getattr(self, "_download_folder", None)
        self._completion_flow = CompletionFlow(
            CompletionResult(message, is_error, is_warning, cancelled),
            self._overlay_card,
            on_change=self._update_overlay,
            on_close=self._close_completion_overlay,
            on_github=self._open_github,
            on_contact=self._open_contact,
            on_find_duplicates=(
                partial(self._find_duplicates, folder, self._active_download_id)
                if folder is not None
                else None
            ),
            failed_details=self._build_failed_lessons(detail_titles) if detail_titles else None,
        )
        self.overlay.visible = True
        self._update_overlay()

    def _build_failed_lessons(self, failed: list[str]) -> ft.Container:
        rows: list[ft.Control] = []
        reports_by_title = getattr(self, "_diagnostic_reports_by_title", {})
        for line in failed:
            title = line[1:].strip() if line.startswith("✗") else line
            report = reports_by_title.get(title)
            rows.append(
                ft.Container(
                    padding=ft.Padding.symmetric(horizontal=4, vertical=3),
                    border_radius=6,
                    ink=report is not None,
                    on_click=(
                        lambda _event, current=report, name=title: (
                            self._show_diagnostic_report(current, f"Отчёт: {name}")
                            if current is not None
                            else None
                        )
                    ),
                    content=ft.Row(
                        spacing=8,
                        controls=[
                            ft.Icon(ft.Icons.CLOSE_ROUNDED, size=14, color=Color.RED),
                            ft.Text(
                                title,
                                size=13,
                                color=Color.TEXT_SECONDARY,
                                selectable=False,
                                expand=True,
                            ),
                            ft.Text(
                                "Подробнее" if report is not None else "",
                                size=11,
                                color=Color.ACCENT_LIGHT,
                            ),
                        ],
                    ),
                )
            )
        return ft.Container(
            expand=True,
            border_radius=10,
            bgcolor="rgba(0,0,0,0.3)",
            border=ft.Border.all(1, "rgba(255,255,255,0.06)"),
            padding=ft.Padding.all(12),
            content=ft.ListView(
                key="completion-lessons",
                spacing=4,
                controls=rows,
                expand=True,
                scroll=ft.Scrollbar(thumb_visibility=True, thickness=4, interactive=True),
            ),
        )

    async def _open_external_url(self, url: str, *, target: str) -> None:
        ft.context.disable_auto_update()
        if not url.startswith(("https://", "http://")):
            return
        opened = await asyncio.to_thread(open_url_in_system_browser, url)
        if not opened:
            launcher = getattr(self, "_url_launcher", None)
            if launcher is not None:
                try:
                    await launcher.launch_url(url, mode=ft.LaunchMode.EXTERNAL_APPLICATION)
                    opened = True
                except Exception as error:
                    _LOGGER.warning(
                        "external_link_launcher_failed target=%s error_type=%s",
                        target,
                        type(error).__name__,
                    )
        _LOGGER.info("external_link_open target=%s opened=%s", target, opened)
        if not opened:
            self._show_snack("Не удалось открыть ссылку в браузере", is_error=True)

    async def _open_github(self, _event=None) -> None:
        await self._open_external_url(_GITHUB_URL, target="github")

    async def _open_contact(self, _event=None) -> None:
        await self._open_external_url(_CONTACT_URL, target="contact")

    @trace_operation("completion_close")
    def _close_completion_overlay(self, _event=None) -> None:
        ft.context.disable_auto_update()
        if self.state.downloading or self.state.cancelling:
            return
        flow = getattr(self, "_completion_flow", None)
        if flow is None or flow.state.step in {CompletionStep.RESULT, CompletionStep.DETAILS}:
            return
        self._overlay_transition.close()
        _LOGGER.info("completion_overlay_closed screen=%x", id(self))

    def _show_snack(self, message: str, is_error: bool = False):
        bg = "#1A0A0A" if is_error else "#0A1A15"
        icon = ft.Icons.ERROR_OUTLINE if is_error else ft.Icons.CHECK_CIRCLE_OUTLINE
        icon_color = Color.RED if is_error else Color.GREEN

        snack_bar = ft.SnackBar(
            content=ft.Row(
                [
                    ft.Icon(icon, color=icon_color, size=18),
                    ft.Text(message, color=Color.TEXT, size=13, expand=True),
                ],
                spacing=6,
            ),
            bgcolor=bg,
            shape=ft.RoundedRectangleBorder(radius=10),
            duration=4000,
            margin=ft.Margin.only(bottom=16, left=16, right=16),
            behavior=ft.SnackBarBehavior.FLOATING,
            elevation=8,
        )
        self.page.show_dialog(snack_bar)
