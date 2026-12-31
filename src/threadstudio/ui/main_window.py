"""Main Desktop Studio Window built on Fluent Blue (PyQt6) & Impeccable Operate principles."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import inspect
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
import uuid

from fluent_blue import (
    Badge,
    Button,
    Checkbox,
    Column,
    Command,
    CommandPalette,
    DataTable,
    Divider,
    FilePicker,
    FluentWindow,
    FormField,
    IconButton,
    Input,
    LogViewer,
    Modal,
    MultiSelect,
    NumberInput,
    Panel,
    PasswordInput,
    ProgressBar,
    ScrollArea,
    SegmentedControl,
    Select,
    Sidebar,
    Slider,
    Splitter,
    Stack,
    Switch,
    Tabs,
    Text,
    TextArea,
    ThemeManager,
    Toast,
    VideoPlayer,
)
from fluent_blue.compatibility import qt as _qt
from fluent_blue.compatibility.qt import (
    QApplication,
    QAudioOutput,
    QDesktopServices,
    QHBoxLayout,
    QMediaPlayer,
    QObject,
    QStackedWidget,
    Qt,
    QtCore,
    QUrl,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..core.config import AppSettings
from ..core.models import (
    CommentMode,
    JobStage,
    LayoutConfig,
    PresetProfile,
    STAGE_LABELS_VI,
    SegmentItem,
    VideoJob,
    VoiceAssignMode,
)
from ..core.ota_updater import (
    DEFAULT_OTA_MANIFEST_URL,
    UpdateCheckResult,
    apply_source_git_update,
    check_for_update,
    consume_just_updated_marker,
    download_and_stage_update,
    format_bytes,
    is_frozen_app,
    launch_windows_ota_swap,
    relaunch_current_app,
)
from ..core.pipeline import BatchPipelineManager
from ..render.ffmpeg_compositor import nvenc_available
from ..scrapers import threads_scraper as _threads_scraper
from ..scrapers.threads_scraper import (
    clear_threads_login_session,
    discover_viral_vietnamese_threads,
    get_threads_session_status,
    open_threads_login_session,
    sample_video1_script,
    save_pasted_threads_cookies,
)
from ..tts.router import TTSRouter, VoiceOption
from .widgets.stage_canvas import InteractiveStageCanvas

_QtWidgets = getattr(_qt, "QtWidgets", None)
QLineEdit = getattr(_qt, "QLineEdit", None) or getattr(_QtWidgets, "QLineEdit", None)
QSizeGrip = getattr(_qt, "QSizeGrip", None) or getattr(_QtWidgets, "QSizeGrip", None)

Signal = getattr(QtCore, "pyqtSignal", None) or getattr(QtCore, "Signal")
logger = logging.getLogger("threadstudio")
logger.setLevel(logging.INFO)


class _AsyncUiBridge(QObject):
    voice_preview_ready = Signal(str)
    voice_preview_failed = Signal(str)
    login_done = Signal(bool, str)
    auto_discover_ready = Signal(list, bool)
    auto_discover_failed = Signal(str)
    renorm_done = Signal(str)
    renorm_failed = Signal(str)
    nvenc_probed = Signal(bool)
    ota_check_done = Signal(object, bool)  # (UpdateCheckResult, silent_bool)
    ota_download_progress = Signal(int, int, float)  # (downloaded_bytes, total_bytes, speed_bps)
    ota_download_done = Signal(object, object)  # (UpdateCheckResult, extracted_Path)
    ota_download_failed = Signal(str)
    ota_source_done = Signal(bool, str)


class ThreadsStudioWindow(FluentWindow):
    """Three-zone production shell: Sidebar Rail | Task Workspace | 9:16 Interactive Stage."""

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(title="Threads Studio Pro — Tạo Video Đọc Bình Luận Đa Luồng", icon_name="layers")
        self.settings = settings
        self.pipeline = BatchPipelineManager(settings, self)
        self._ui_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ts-ui-helper")
        self._bridge = _AsyncUiBridge(self)

        self._voices: list[VoiceOption] = TTSRouter.available_voices()
        self._voice_label_by_id: dict[str, str] = {v.full_id: f"[{v.badge}] {v.display_name}" for v in self._voices}
        self._current_inspect_job_id: str | None = None
        self._current_seg_idx: int = 0
        self._syncing_layout_controls = False
        self._syncing_segment_editor = False
        self._last_auto_enqueued_text: str = ""
        self._preview_files: list[Path] = []
        self._pending_previews: int = 0
        self._login_running: bool = False
        self._renorm_running: bool = False
        self._pending_renorm_results: dict[str, dict[str, str]] = {}
        self._nvenc_supported: bool | None = None
        self._inspector_dropdown_sig: list[tuple[str, str]] = []
        self._refreshing_inspector_dropdown: bool = False
        self._log_handler: logging.Handler | None = None
        self._closing: bool = False
        self._latest_update_result: UpdateCheckResult | None = None
        self._latest_update_manifest_url: str = ""
        self._ota_checking: bool = False
        self._ota_downloading: bool = False
        self._ota_cancel_event: threading.Event | None = None
        self._ota_modal_refs: dict[str, Any] = {}

        # Debounced canvas texture refresh for text typing (raw card text & banner copy)
        self._card_refresh_timer = QtCore.QTimer(self)
        self._card_refresh_timer.setSingleShot(True)
        self._card_refresh_timer.setInterval(160)
        self._card_refresh_timer.timeout.connect(self._flush_debounced_canvas_refresh)

        # Audio preview player (guarded when QtMultimedia is unavailable)
        self._audio_player = None
        self._audio_out = None
        if QMediaPlayer is not None and QAudioOutput is not None:
            try:
                self._audio_player = QMediaPlayer(self)
                self._audio_out = QAudioOutput(self)
                self._audio_player.setAudioOutput(self._audio_out)
                self._audio_out.setVolume(0.95)
                if hasattr(self._audio_player, "errorOccurred"):
                    self._audio_player.errorOccurred.connect(self._on_audio_player_error)
            except Exception as exc:
                logger.warning("Không thể khởi tạo QtMultimedia audio preview: %s", exc)
                self._audio_player = None
                self._audio_out = None

        # Fit initial window size cleanly within available screen geometry
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(1460, max(1024, avail.width() - 40))
            target_h = min(900, max(680, avail.height() - 50))
            self.resize(target_w, target_h)
        else:
            self.resize(1280, 820)

        self._build_shell()
        self._wire_signals()
        self._install_command_palette()
        self._refresh_queue_table()
        self._sync_layout_spinners_from_cfg()
        self._update_inspector_editability()

        logger.info("Threads Studio Pro khởi động thành công · %d giọng AI · Đang kiểm tra GPU...", len(self._voices))

        def _probe_nvenc() -> None:
            try:
                avail = bool(nvenc_available())
            except Exception:
                avail = False
            self._bridge.nvenc_probed.emit(avail)

        self._ui_pool.submit(_probe_nvenc)

        QtCore.QTimer.singleShot(800, self._show_post_update_notice)
        if bool(getattr(self.settings, "auto_check_updates", True)):
            QtCore.QTimer.singleShot(3000, lambda: self._start_ota_check(silent=True))

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        try:
            self._collect_live_settings()
            self.settings.save()
        except Exception:
            pass

        if getattr(self, "_ota_cancel_event", None) is not None:
            try:
                self._ota_cancel_event.set()
            except Exception:
                pass
        self._ota_modal_refs.clear()

        if getattr(self, "_card_refresh_timer", None) is not None:
            self._card_refresh_timer.stop()

        try:
            ThemeManager.theme_changed.disconnect(self._on_external_theme_changed)
        except Exception:
            pass

        if getattr(self, "_log_handler", None) is not None:
            try:
                logging.getLogger("threadstudio").removeHandler(self._log_handler)
            except Exception:
                pass
            self._log_handler = None

        if getattr(self, "_audio_player", None) is not None:
            try:
                self._audio_player.stop()
                self._audio_player.setSource(QUrl())
            except Exception:
                pass

        self._cleanup_preview_files()

        if getattr(self, "_video_player", None) is not None and hasattr(self._video_player, "release"):
            try:
                self._video_player.release()
            except Exception:
                pass

        try:
            if hasattr(self.pipeline, "shutdown"):
                self.pipeline.shutdown(wait=False)
            else:
                self.pipeline.cancel_all_active()
        except Exception:
            pass

        try:
            self._ui_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Shell Construction
    # ------------------------------------------------------------------

    def _build_shell(self) -> None:
        root = QWidget()
        root_col = QVBoxLayout(root)
        pad = ThemeManager.spacing(2)
        root_col.setContentsMargins(pad, pad, pad, pad)
        root_col.setSpacing(ThemeManager.spacing(2))

        # 1. Top Operational Action Bar
        root_col.addWidget(self._build_top_bar())

        # 2. Main Body + Collapsible Log Splitter (Vertical)
        self._body_log_splitter = Splitter(orientation="vertical", collapsible=True)

        # Horizontal 3-Zone Workspace: Sidebar | Center Pages | Right 9:16 Stage
        workspace_holder = QWidget()
        ws_row = QHBoxLayout(workspace_holder)
        ws_row.setContentsMargins(0, 0, 0, 0)
        ws_row.setSpacing(ThemeManager.spacing(2))

        self._sidebar = Sidebar(width=216, collapsed_width=56)
        self._sidebar.add_section("Sản Xuất")
        self._nav_queue = self._sidebar.add_item("Tạo Lô · Hàng Đợi", key="queue", icon="layers")
        self._nav_inspector = self._sidebar.add_item("Duyệt Kịch Bản", key="inspector", icon="edit")
        self._sidebar.add_section("Cấu Hình Studio")
        self._nav_voices = self._sidebar.add_item("Giọng Đọc AI", key="voices", icon="volume")
        self._nav_media = self._sidebar.add_item("Nguồn Video · Nhạc", key="media", icon="folder")
        self._nav_settings = self._sidebar.add_item("Cài Đặt · Đa Luồng", key="settings", icon="settings")
        ws_row.addWidget(self._sidebar)

        self._pages = QStackedWidget()
        self._page_keys = ["queue", "inspector", "voices", "media", "settings"]
        self._pages.addWidget(self._build_queue_page())
        self._pages.addWidget(self._build_inspector_page())
        self._pages.addWidget(self._build_voices_page())
        self._pages.addWidget(self._build_media_page())
        self._pages.addWidget(self._build_settings_page())

        self._center_stage_splitter = Splitter(
            widgets=[self._pages, self._build_right_stage_panel()],
            orientation="horizontal",
            sizes=[850, 390],
            collapsible=False,
        )
        ws_row.addWidget(self._center_stage_splitter, 1)

        # Bottom Multi-Threaded Log Panel
        log_panel = self._build_log_panel()
        self._body_log_splitter.addWidget(workspace_holder)
        self._body_log_splitter.addWidget(log_panel)
        self._body_log_splitter.setSizes([665, 195])

        root_col.addWidget(self._body_log_splitter, 1)
        if QSizeGrip is not None:
            grip = QSizeGrip(self)
            grip.setFixedSize(14, 14)
            root_col.addWidget(grip, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self.set_central_widget(root)

    def _build_top_bar(self) -> QWidget:
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(ThemeManager.spacing(1), 0, ThemeManager.spacing(1), 0)
        row.setSpacing(ThemeManager.spacing(2))

        self._btn_collapse_nav = IconButton(icon="sidebar", tooltip="Thu gọn / mở rộng thanh điều hướng")
        row.addWidget(self._btn_collapse_nav)

        title_lbl = Text("Threads Studio Pro", style="heading-4")
        row.addWidget(title_lbl)

        self._encoder_badge = Badge("Đang kiểm tra GPU...", variant="info")
        row.addWidget(self._encoder_badge)

        self._btn_check_update = Button(
            f"v{__version__} · Cập nhật",
            size="small",
            variant="ghost",
            icon="refresh",
        )
        row.addWidget(self._btn_check_update)

        row.addStretch(1)

        preset_opts = [(p.name, i) for i, p in enumerate(self.settings.presets)]
        self._preset_select = Select(
            options=preset_opts,
            value=0 if preset_opts else None,
            placeholder="Chọn Preset chủ đề…",
            size="small",
        )
        self._preset_select.setMinimumWidth(250)
        row.addWidget(self._preset_select)

        self._btn_apply_preset = Button("Nạp Preset", size="small", variant="secondary", icon="wand")
        row.addWidget(self._btn_apply_preset)

        self._btn_cmd_palette = Button("Lệnh nhanh (Ctrl+K)", size="small", variant="ghost", icon="search")
        row.addWidget(self._btn_cmd_palette)

        self._switch_dark = Switch(
            "Giao diện tối",
            checked=(ThemeManager.current() in ("dark", "high-contrast")),
        )
        row.addWidget(self._switch_dark)

        self._btn_open_outputs = Button("Kết quả", size="small", variant="outline", icon="folder-open")
        row.addWidget(self._btn_open_outputs)
        return bar

    # ------------------------------------------------------------------
    # Page 1: Batch Ingestion & Multi-Threaded Queue
    # ------------------------------------------------------------------

    def _build_queue_page(self) -> QWidget:
        scroll = ScrollArea()
        container = QWidget()
        col = QVBoxLayout(container)
        col.setContentsMargins(0, 0, ThemeManager.spacing(2), 0)
        col.setSpacing(ThemeManager.spacing(3))

        # Section A: Batch Input Panel
        self._btn_auto_hunt = Button("Tự Kiếm Link Hot", size="small", variant="primary", icon="search")
        btn_demo = Button("Bài Mẫu Video 1", size="small", variant="secondary", icon="zap")
        btn_paste = Button("Dán Link", size="small", variant="ghost", icon="copy")
        self._btn_login_quick = Button("Đăng nhập (Tuỳ chọn)", size="small", variant="outline", icon="user")
        ingest_panel = Panel(
            title="Nhập Bài Threads Hoặc Để Trống Để Tự Săn Bài Hot",
            actions=[self._btn_auto_hunt, btn_demo, btn_paste, self._btn_login_quick],
            padding=3,
        )

        self._input_mode_seg = SegmentedControl(
            options=[
                ("Tự Săn / Dán Link Threads (Không Cần Đăng Nhập)", "urls"),
                ("Tự Nhập Kịch Bản", "manual"),
            ],
            value="urls",
        )
        ingest_panel.add(self._input_mode_seg)

        # Auto-Discovery Row: Topic + Optional Keyword + Number of viral posts to hunt
        auto_row = Stack(direction="horizontal", spacing=3, align="center")
        self._auto_topic_select = Select(
            options=[
                ("Ngẫu nhiên Hot Tiếng Việt", "hot_mix"),
                ("Tiết kiệm · Chi tiêu · Săn deal", "money_shopping"),
                ("Chuyện công sở · Đi làm", "office_work"),
                ("Tâm sự · Chữa lành · Tình cảm", "life_healing"),
                ("Học sinh · Sinh viên · GenZ", "student_genz"),
                ("Tin nóng · Giải trí cộng đồng", "news_viral"),
            ],
            value="hot_mix",
        )
        auto_row.add(FormField("Chủ đề tự săn bài", self._auto_topic_select), 2)

        self._auto_kw_input = Input(
            placeholder="Từ khoá phụ (VD: sinhvien, tietkiem, @vietcetera) — để trống = tự chọn",
        )
        auto_row.add(FormField("Từ khoá / Kênh (tuỳ chọn)", self._auto_kw_input), 2)

        self._auto_count_spin = NumberInput(
            value=1,
            minimum=1,
            maximum=15,
            step=1,
            decimals=0,
        )
        auto_row.add(FormField("Số bài tự kiếm", self._auto_count_spin), 1)
        ingest_panel.add(auto_row)

        self._batch_input_area = TextArea(
            placeholder=(
                "💡 KHÔNG CẦN ĐĂNG NHẬP & CÓ THỂ ĐỂ TRỐNG Ô NÀY: Bấm thẳng 'Tạo Video Đa Luồng' bên dưới, "
                "tool sẽ TỰ ĐỘNG săn bài Threads tiếng Việt đang nhiều bình luận và làm ra video cho bạn!\n"
                "Hoặc bấm 'Tự Kiếm Link Hot' / dán sẵn 1–50 link bài Threads vào đây (mỗi dòng 1 link)."
            ),
            rows=4,
        )
        ingest_panel.add(self._batch_input_area)

        # Quick row: Comment mode, comment count, speed
        opts_row = Stack(direction="horizontal", spacing=3, align="center")

        cmt_mode_opts = [
            ("Nhiều tim · Gồm cả tác giả", CommentMode.TOP_LIKES_WITH_AUTHOR.value),
            ("Nhiều tim · Không lấy tác giả", CommentMode.TOP_LIKES_NO_AUTHOR.value),
            ("Chỉ bình luận của tác giả (Kể chuyện)", CommentMode.AUTHOR_ONLY.value),
        ]
        self._cmt_mode_select = Select(
            options=cmt_mode_opts,
            value=self._safe_option_value(
                cmt_mode_opts,
                self.settings.comment_mode,
                CommentMode.TOP_LIKES_WITH_AUTHOR.value,
            ),
        )
        opts_row.add(FormField("Chế độ lấy bình luận", self._cmt_mode_select), 3)

        self._cmt_count_spin = NumberInput(
            value=self.settings.max_comments,
            minimum=1,
            maximum=40,
            step=1,
            decimals=0,
        )
        opts_row.add(FormField("Số bình luận", self._cmt_count_spin), 1)

        self._target_dur_spin = NumberInput(
            value=self.settings.target_duration_sec,
            minimum=0,
            maximum=180,
            step=5,
            decimals=0,
        )
        opts_row.add(FormField("Mục tiêu giây (0=tắt)", self._target_dur_spin), 1)

        self._speed_quick_spin = NumberInput(
            value=self.settings.voice_speed,
            minimum=0.75,
            maximum=1.80,
            step=0.05,
            decimals=2,
        )
        opts_row.add(FormField("Tốc độ đọc", self._speed_quick_spin), 1)
        ingest_panel.add(opts_row)

        pr_row = Stack(direction="horizontal", spacing=3, align="center")
        self._chk_mesale_banner = Checkbox(
            "Gắn Banner Mê Sale (Safe-Zone)",
            checked=self.settings.layout.mesale_banner_enabled,
        )
        self._chk_mesale_cta = Checkbox(
            "Tự chèn câu kết CTA Mê Sale",
            checked=self.settings.layout.mesale_cta_outro_enabled,
        )
        self._chk_safezone_guide = Checkbox(
            "Hiện khung đo vùng che TikTok",
            checked=self.settings.layout.show_tiktok_safezone,
        )
        pr_row.add(self._chk_mesale_banner)
        pr_row.add(self._chk_mesale_cta)
        pr_row.add(self._chk_safezone_guide)
        pr_row.add_stretch(1)
        ingest_panel.add(pr_row)

        flags_cta_row = Stack(direction="horizontal", spacing=3, align="center")
        self._chk_hide_name = Checkbox("Che tên tài khoản", checked=self.settings.layout.hide_username)
        self._chk_require_review = Checkbox(
            "Duyệt và sửa từ viết tắt trước khi xuất",
            checked=self.settings.require_review_default,
        )
        flags_cta_row.add(self._chk_hide_name)
        flags_cta_row.add(self._chk_require_review)
        flags_cta_row.add_stretch(1)

        self._btn_enqueue = Button(
            "Tạo Video Đa Luồng",
            variant="primary",
            size="medium",
            icon="play",
        )
        flags_cta_row.add(self._btn_enqueue)
        ingest_panel.add(flags_cta_row)
        col.addWidget(ingest_panel)

        # Section B: Batch Queue DataTable
        self._btn_approve_all = Button("Duyệt Tất Cả Chờ", size="small", variant="primary", icon="check-circle")
        self._btn_retry_selected = Button("Chạy Lại", size="small", variant="secondary", icon="refresh")
        self._btn_inspect_selected = Button("Sửa Kịch Bản", size="small", variant="secondary", icon="edit")
        self._btn_watch_selected = Button("Xem MP4", size="small", variant="outline", icon="play")
        self._btn_stop_all = Button("Dừng Lô", size="small", variant="danger", icon="stop")

        queue_panel = Panel(
            title="Hàng Đợi Xử Lý Đa Luồng",
            actions=[
                self._btn_inspect_selected,
                self._btn_retry_selected,
                self._btn_approve_all,
                self._btn_watch_selected,
                self._btn_stop_all,
            ],
            padding=3,
        )

        self._batch_progress = ProgressBar(value=0, show_label=True, thickness=6)
        queue_panel.add(self._batch_progress)

        self._queue_table = DataTable(
            columns=[
                Column("job_id", "Mã", width=82),
                Column("slug", "Bài viết / Chủ đề", width=185),
                Column("segments", "Số đoạn", width=80, align="center"),
                Column("stage_label", "Khâu hiện tại", width=155),
                Column("progress", "Tiến độ", width=85, align="right", formatter=lambda v: f"{int(v)}%"),
                Column("detail", "Chi tiết trạng thái", width=260),
            ],
            rows=[],
            page_size=None,
            selection="single",
            searchable=True,
            exportable=False,
            empty_title="Chưa có video nào trong hàng đợi",
            empty_description="Bấm thẳng 'Tạo Video Đa Luồng' (tool tự kiếm bài Threads Việt hot không cần đăng nhập) hoặc dán link riêng.",
        )
        self._queue_table.setMinimumHeight(290)
        queue_panel.add(self._queue_table)
        col.addWidget(queue_panel, 1)

        # Wire local buttons
        self._btn_auto_hunt.clicked.connect(lambda: self._start_auto_discover(auto_enqueue=False))
        btn_demo.clicked.connect(self._load_demo_script)
        btn_paste.clicked.connect(self._paste_links_from_clipboard)
        self._btn_login_quick.clicked.connect(self._open_threads_login_dialog)

        scroll.setWidget(container)
        return scroll

    # ------------------------------------------------------------------
    # Page 2: Inline Script & Teencode Inspector (No Blocking Modal!)
    # ------------------------------------------------------------------

    def _build_inspector_page(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, ThemeManager.spacing(2), 0)
        col.setSpacing(ThemeManager.spacing(2))

        self._btn_re_normalize = Button("Bung Lại Từ Viết Tắt", size="small", variant="secondary", icon="wand")
        self._btn_approve_current = Button(
            "Duyệt Xong · Xuất Video Ngay",
            size="medium",
            variant="primary",
            icon="check",
        )
        header_panel = Panel(
            title="Duyệt · Chỉnh Sửa Kịch Bản Trước Khi Xuất",
            actions=[self._btn_re_normalize, self._btn_approve_current],
            padding=3,
        )

        job_pick_row = Stack(direction="horizontal", spacing=2, align="center")
        job_pick_row.add(Text("Đang kiểm tra Job:", style="label", color="text-secondary"))
        self._inspect_job_select = Select(options=[], placeholder="Chọn một Job trong hàng đợi…")
        job_pick_row.add(self._inspect_job_select, 1)
        header_panel.add(job_pick_row)
        col.addWidget(header_panel)

        # Split left segment table vs right text & voice editor
        split = Splitter(orientation="horizontal", collapsible=False)

        left_box = Panel(title="Thứ Tự Xuất Hiện", padding=3)
        self._seg_table = DataTable(
            columns=[
                Column("idx_label", "#", width=54, sortable=False),
                Column("meta", "Tác giả / Tim", width=110, sortable=False),
                Column("snippet", "Nội dung", width=170, sortable=False),
            ],
            rows=[],
            page_size=None,
            selection="single",
            searchable=False,
            column_menu=False,
            exportable=False,
            empty_title="Chưa chọn Job",
            empty_description="Chọn 1 bài trong Hàng Đợi để sửa lời đọc.",
            row_height=34,
        )
        left_box.add(self._seg_table, 1)

        order_btns = Stack(direction="horizontal", spacing=2)
        self._btn_seg_up = Button("Lên", size="small", icon="arrow-up", full_width=True)
        self._btn_seg_down = Button("Xuống", size="small", icon="arrow-down", full_width=True)
        order_btns.add(self._btn_seg_up, 1)
        order_btns.add(self._btn_seg_down, 1)
        left_box.add(order_btns)

        right_box = Panel(title="Chi Tiết Đoạn · Lời Đọc TTS", padding=3)
        top_seg_flags = Stack(direction="horizontal", spacing=2, align="center")
        self._chk_seg_enabled = Checkbox("Đọc và hiển thị đoạn này trong video", checked=True)
        top_seg_flags.add(self._chk_seg_enabled)
        top_seg_flags.add_stretch(1)
        self._btn_preview_seg_voice = Button("Nghe thử đoạn này", size="small", variant="outline", icon="volume")
        top_seg_flags.add(self._btn_preview_seg_voice)
        right_box.add(top_seg_flags)

        voice_opts = [(lbl, vid) for vid, lbl in self._voice_label_by_id.items()]
        self._seg_voice_select = Select(options=voice_opts, placeholder="Chọn giọng đọc riêng cho đoạn này…")
        right_box.add(FormField("Giọng đọc của đoạn này", self._seg_voice_select))

        self._seg_spoken_area = TextArea(
            placeholder="Lời đọc TTS (đã tự sửa từ viết tắt ko -> không, đc -> được)...",
            rows=4,
        )
        right_box.add(
            FormField(
                "Lời đọc AI (Có thể chỉnh sửa trực tiếp để máy đọc chuẩn 100%)",
                self._seg_spoken_area,
            )
        )

        self._seg_raw_area = TextArea(
            placeholder="Chữ hiển thị trên thẻ bình luận trắng/tối...",
            rows=4,
        )
        right_box.add(FormField("Chữ hiển thị trên Thẻ Threads (Xem trực tiếp bên phải)", self._seg_raw_area))

        nav_seg_btns = Stack(direction="horizontal", spacing=2)
        self._btn_prev_seg = Button("Đoạn trước", size="small", icon="chevron-left")
        self._btn_next_seg = Button("Đoạn tiếp", size="small", icon="chevron-right", icon_position="right")
        nav_seg_btns.add(self._btn_prev_seg)
        nav_seg_btns.add(self._btn_next_seg)
        nav_seg_btns.add_stretch(1)
        right_box.add(nav_seg_btns)

        split.addWidget(left_box)
        split.addWidget(right_box)
        split.setSizes([335, 495])
        col.addWidget(split, 1)
        return page

    # ------------------------------------------------------------------
    # Page 3: Multi-Engine AI Voice Studio (CapCut + Edge + VieNeu)
    # ------------------------------------------------------------------

    def _build_voices_page(self) -> QWidget:
        scroll = ScrollArea()
        container = QWidget()
        col = QVBoxLayout(container)
        col.setContentsMargins(0, 0, ThemeManager.spacing(2), 0)
        col.setSpacing(ThemeManager.spacing(3))

        # Voice Audition Panel
        audition_panel = Panel(title="Nghe Thử Giọng Đọc AI (CapCut · Edge · VieNeu-TTS)", padding=4)
        voice_opts = [(f"[{v.badge}] {v.display_name}", v.full_id) for v in self._voices]
        valid_preview = (
            self.settings.preview_voice_id
            if self.settings.preview_voice_id in self._voice_label_by_id
            else (voice_opts[0][1] if voice_opts else None)
        )
        self._audition_voice_select = Select(options=voice_opts, value=valid_preview)
        audition_panel.add(FormField("Chọn giọng nghe thử", self._audition_voice_select))

        sample_row = Stack(direction="horizontal", spacing=2, align="center")
        self._audition_input = Input(
            text="Có ai thích từ nức nở trong tiếng Việt giống mình không, nghe vừa sâu lắng vừa da diết.",
            clearable=True,
        )
        sample_row.add(self._audition_input, 1)
        self._btn_audition_play = Button("Nghe thử", variant="primary", icon="volume")
        sample_row.add(self._btn_audition_play)
        audition_panel.add(sample_row)
        col.addWidget(audition_panel)

        # Multi-Voice Pool Selection for Video Conversations
        pool_panel = Panel(title="Bộ Giọng Phối Hợp Trong Video (Đọc Đa Giọng Tự Nhiên)", padding=4)
        valid_selected = [v for v in self.settings.selected_voices if v in self._voice_label_by_id]
        if not valid_selected and voice_opts:
            valid_selected = [voice_opts[0][1]]

        self._voice_pool_multiselect = MultiSelect(
            options=voice_opts,
            values=valid_selected,
            placeholder="Tích chọn các giọng muốn phối hợp trong video…",
            max_labels=3,
        )
        pool_panel.add(
            FormField(
                "Tích chọn bao nhiêu giọng tuỳ thích (CapCut TTS + Edge + VieNeu có thể trộn chung)",
                self._voice_pool_multiselect,
            )
        )

        mix_row = Stack(direction="horizontal", spacing=3)
        voice_assign_opts = [
            ("Ngẫu nhiên đổi giọng mỗi bình luận", VoiceAssignMode.RANDOM.value),
            ("Luân phiên theo vòng lặp", VoiceAssignMode.ROUND_ROBIN.value),
            ("Giữ 1 giọng duy nhất (Hợp kể chuyện)", VoiceAssignMode.SINGLE.value),
        ]
        self._voice_assign_select = Select(
            options=voice_assign_opts,
            value=self._safe_option_value(
                voice_assign_opts,
                self.settings.voice_assign_mode,
                VoiceAssignMode.RANDOM.value,
            ),
        )
        mix_row.add(FormField("Cách phối giọng giữa các thẻ", self._voice_assign_select), 2)
        pool_panel.add(mix_row)
        col.addWidget(pool_panel)

        # VieNeu-TTS v3 Turbo Instant Voice Cloning Panel
        vieneu_status = "Đã cài SDK vieneu" if TTSRouter.vieneu_installed() else "Chạy qua Local Endpoint hoặc cài `pip install vieneu`"
        clone_panel = Panel(
            title="Nhân Bản Giọng Đọc Riêng (VieNeu-TTS Instant Clone 3–8s)",
            actions=[Badge(vieneu_status, variant="info")],
            padding=4,
        )
        self._clone_audio_picker = FilePicker(
            mode="open",
            filter="Audio (*.wav *.mp3 *.flac *.m4a)",
            placeholder="Chọn mẫu ghi âm 3–8 giây giọng gốc sạch nhiễu…",
            button_text="Chọn file mẫu",
        )
        if self.settings.vieneu_clone_ref_audio:
            self._clone_audio_picker.set_paths([self.settings.vieneu_clone_ref_audio])
        clone_panel.add(FormField("File âm thanh mẫu (Reference Audio)", self._clone_audio_picker))

        self._clone_ref_text = Input(
            text=self.settings.vieneu_clone_ref_text,
            placeholder="Nhập đúng câu thoại nói trong file mẫu 3–8s ở trên…",
            clearable=True,
        )
        clone_panel.add(FormField("Nội dung chữ của file mẫu (Reference Transcript)", self._clone_ref_text))

        self._vieneu_endpoint_input = Input(
            text=self.settings.vieneu_endpoint,
            placeholder="Để trống nếu dùng SDK Python `vieneu` trực tiếp, hoặc nhập http://127.0.0.1:8000",
            clearable=True,
        )
        clone_panel.add(FormField("VieNeu HTTP Server (Tuỳ chọn)", self._vieneu_endpoint_input))
        col.addWidget(clone_panel)
        col.addStretch(1)

        scroll.setWidget(container)
        return scroll

    # ------------------------------------------------------------------
    # Page 4: Media Folders & Audio Mixing Presets
    # ------------------------------------------------------------------

    def _build_media_page(self) -> QWidget:
        scroll = ScrollArea()
        container = QWidget()
        col = QVBoxLayout(container)
        col.setContentsMargins(0, 0, ThemeManager.spacing(2), 0)
        col.setSpacing(ThemeManager.spacing(3))

        btn_save_preset = Button("Lưu Thành Preset Mới", size="small", variant="primary", icon="save")
        folders_panel = Panel(
            title="Nguồn Video & Âm Thanh (Tự Chọn Ngẫu Nhiên & Tự Lặp Đủ Thời Lượng)",
            actions=[btn_save_preset],
            padding=4,
        )

        self._picker_bg = FilePicker(mode="directory", button_text="Chọn thư mục")
        self._picker_bg.set_paths([self.settings.media.bg_video_dir])
        folders_panel.add(FormField("Thư mục Video Nền 9:16 (Ví dụ: nền lưới 3D, sóng hạt, mưa đêm)", self._picker_bg))

        self._chk_multi_bg = Checkbox(
            "Tự động đổi nhiều Video Nền liên tục trong 1 bài (chống nhàm chán)",
            checked=self.settings.media.multi_bg_switch,
        )
        folders_panel.add(self._chk_multi_bg)

        self._chk_sub_video = Checkbox(
            "Bật Video Phụ (Meme / Anime / Gameplay tắt tiếng gốc)",
            checked=self.settings.layout.sub_enabled,
        )
        folders_panel.add(self._chk_sub_video)

        self._picker_sub = FilePicker(mode="directory", button_text="Chọn thư mục")
        self._picker_sub.set_paths([self.settings.media.sub_video_dir])
        folders_panel.add(FormField("Thư mục Video Phụ (Tự cắt ghép ngẫu nhiên)", self._picker_sub))

        cut_pace_row = Stack(direction="horizontal", spacing=3)
        self._spin_fast_cut = NumberInput(
            value=self.settings.media.fast_sub_cut_sec, minimum=1.5, maximum=12.0, step=0.5, decimals=1
        )
        self._spin_bg_cut = NumberInput(
            value=self.settings.media.bg_switch_sec, minimum=2.0, maximum=16.0, step=0.5, decimals=1
        )
        cut_pace_row.add(FormField("Nhịp đổi cảnh Video Phụ (giây/cảnh)", self._spin_fast_cut), 1)
        cut_pace_row.add(FormField("Nhịp đổi Video Nền 9:16 (giây)", self._spin_bg_cut), 1)
        folders_panel.add(cut_pace_row)

        folders_panel.add(Divider())

        self._picker_bgm = FilePicker(mode="directory", button_text="Chọn thư mục")
        self._picker_bgm.set_paths([self.settings.media.bgm_dir])
        folders_panel.add(FormField("Thư mục Nhạc Nền (Kể chuyện / Hài hước)", self._picker_bgm))

        bgm_mix_row = Stack(direction="horizontal", spacing=3, align="center")
        self._chk_bgm = Checkbox("Bật Nhạc Nền", checked=self.settings.media.bgm_enabled)
        self._slider_bgm = Slider(value=self.settings.media.bgm_volume_pct, minimum=0, maximum=100)
        self._spin_bgm = NumberInput(value=self.settings.media.bgm_volume_pct, minimum=0, maximum=100, step=5)
        self._spin_bgm.setMaximumWidth(95)
        bgm_mix_row.add(self._chk_bgm)
        bgm_mix_row.add(self._slider_bgm, 1)
        bgm_mix_row.add(self._spin_bgm)
        bgm_mix_row.add(Text("%", color="text-secondary"))
        folders_panel.add(bgm_mix_row)

        self._picker_sfx = FilePicker(mode="directory", button_text="Chọn thư mục")
        self._picker_sfx.set_paths([self.settings.media.sfx_dir])
        folders_panel.add(
            FormField(
                "Thư mục Hiệu Ứng Chuyển Cảnh SFX (Tắt mục này nếu làm video kể chuyện trầm lắng)",
                self._picker_sfx,
            )
        )

        sfx_mix_row = Stack(direction="horizontal", spacing=3, align="center")
        self._chk_sfx = Checkbox("Bật Hiệu Ứng Chuyển Cảnh", checked=self.settings.media.sfx_enabled)
        self._slider_sfx = Slider(value=self.settings.media.sfx_volume_pct, minimum=0, maximum=100)
        self._spin_sfx = NumberInput(value=self.settings.media.sfx_volume_pct, minimum=0, maximum=100, step=5)
        self._spin_sfx.setMaximumWidth(95)
        sfx_mix_row.add(self._chk_sfx)
        sfx_mix_row.add(self._slider_sfx, 1)
        sfx_mix_row.add(self._spin_sfx)
        sfx_mix_row.add(Text("%", color="text-secondary"))
        folders_panel.add(sfx_mix_row)

        preset_save_row = Stack(direction="horizontal", spacing=2, align="center")
        self._new_preset_name = Input(placeholder="Đặt tên Preset mới (VD: Kênh Tâm Sự Đêm Khuya)…", clearable=True)
        preset_save_row.add(self._new_preset_name, 1)
        folders_panel.add(preset_save_row)

        col.addWidget(folders_panel)
        col.addStretch(1)

        btn_save_preset.clicked.connect(self._save_current_as_preset)
        scroll.setWidget(container)
        return scroll

    # ------------------------------------------------------------------
    # Page 5: Credentials, Threads Session & Multi-Thread Worker Pool
    # ------------------------------------------------------------------

    def _build_settings_page(self) -> QWidget:
        scroll = ScrollArea()
        container = QWidget()
        col = QVBoxLayout(container)
        col.setContentsMargins(0, 0, ThemeManager.spacing(2), 0)
        col.setSpacing(ThemeManager.spacing(3))

        auth_panel = Panel(title="Tài Khoản Threads & AI Chuẩn Hóa Teencode", padding=4)
        login_row = Stack(direction="horizontal", spacing=3, align="center")
        self._btn_login_threads = Button("Đăng Nhập / Dán Cookie Threads", variant="primary", icon="user")
        login_row.add(self._btn_login_threads)
        self._lbl_login_status = Text(
            "Hỗ trợ 2 cách: dán Cookie Threads trực tiếp (siêu nhanh) hoặc mở Chrome/Edge đăng nhập.",
            color="text-secondary",
            wrap=True,
        )
        login_row.add(self._lbl_login_status, 1)
        auth_panel.add(login_row)

        self._gemini_key_input = PasswordInput(
            text=self.settings.gemini_api_key,
            placeholder="AIzaSy... (Để trống vẫn chạy tốt bằng bộ từ điển Teencode nội bộ)",
            clearable=True,
        )
        auth_panel.add(
            FormField(
                "Gemini API Key (Nâng độ chính xác sửa viết tắt lên 98% + Đọc chữ trong ảnh meme chat)",
                self._gemini_key_input,
            )
        )

        self._capcut_dev_picker = FilePicker(
            mode="open",
            filter="JSON (*.json)",
            placeholder="Mặc định tự cấp thiết bị ảo CapCut (chỉ chọn nếu muốn dùng device.json riêng)",
            button_text="Chọn JSON",
        )
        if self.settings.capcut_device_json:
            self._capcut_dev_picker.set_paths([self.settings.capcut_device_json])
        auth_panel.add(FormField("CapCut Device Config (Tuỳ chọn)", self._capcut_dev_picker))
        col.addWidget(auth_panel)

        # Concurrency & Hardware Acceleration Panel
        perf_panel = Panel(title="Cấu Hình Đa Luồng & Tăng Tốc Phần Cứng GPU", padding=4)
        workers_row = Stack(direction="horizontal", spacing=3)

        self._spin_w_scrape = NumberInput(value=self.settings.max_scrape_workers, minimum=1, maximum=6, step=1)
        self._spin_w_ai = NumberInput(value=self.settings.max_ai_workers, minimum=1, maximum=12, step=1)
        self._spin_w_tts = NumberInput(value=self.settings.max_tts_workers, minimum=1, maximum=12, step=1)
        self._spin_w_render = NumberInput(value=self.settings.max_render_workers, minimum=1, maximum=6, step=1)

        workers_row.add(FormField("Luồng Cào Threads", self._spin_w_scrape), 1)
        workers_row.add(FormField("Luồng Gemini AI", self._spin_w_ai), 1)
        workers_row.add(FormField("Luồng Tạo Voice TTS", self._spin_w_tts), 1)
        workers_row.add(FormField("Luồng Ghép FFmpeg", self._spin_w_render), 1)
        perf_panel.add(workers_row)

        self._switch_nvenc = Switch(
            "Ưu tiên mã hóa phần cứng NVIDIA NVENC (h264_nvenc) khi xuất hàng loạt",
            checked=self.settings.prefer_nvenc,
        )
        perf_panel.add(self._switch_nvenc)

        self._picker_out_root = FilePicker(mode="directory", button_text="Đổi thư mục")
        self._picker_out_root.set_paths([str(self.settings.resolved_output_root())])
        perf_panel.add(FormField("Thư mục lưu Video xuất ra", self._picker_out_root))
        col.addWidget(perf_panel)

        # OTA Auto-Update Panel
        ota_panel = Panel(title="Cập Nhật Phần Mềm Tự Động (OTA)", padding=4)
        ota_header_row = Stack(direction="horizontal", spacing=2, align="center")
        ota_header_row.add(Badge(f"Phiên bản hiện tại: v{__version__}", variant="info"))
        ota_header_row.add(
            Badge(
                "Bản Portable EXE" if is_frozen_app() else "Bản Mã Nguồn (.venv)",
                variant="neutral",
            )
        )
        ota_header_row.add_stretch(1)
        self._btn_settings_check_update = Button(
            "Kiểm tra cập nhật ngay",
            size="small",
            variant="primary",
            icon="refresh",
        )
        ota_header_row.add(self._btn_settings_check_update)
        ota_panel.add(ota_header_row)

        self._lbl_ota_status = Text("Chưa kiểm tra cập nhật.", color="text-secondary", wrap=True)
        ota_panel.add(self._lbl_ota_status)

        self._switch_auto_update = Switch(
            "Tự động kiểm tra bản cập nhật mới mỗi khi mở ứng dụng",
            checked=bool(getattr(self.settings, "auto_check_updates", True)),
        )
        ota_panel.add(self._switch_auto_update)

        self._ota_manifest_input = Input(
            text=str(getattr(self.settings, "ota_manifest_url", DEFAULT_OTA_MANIFEST_URL) or DEFAULT_OTA_MANIFEST_URL),
            placeholder=DEFAULT_OTA_MANIFEST_URL,
            clearable=True,
        )
        ota_panel.add(
            FormField(
                "Link Manifest OTA (Mặc định dùng GitHub Releases chính thức)",
                self._ota_manifest_input,
            )
        )
        col.addWidget(ota_panel)

        self._btn_save_settings = Button("Lưu Toàn Bộ Cài Đặt", variant="primary", icon="save")
        col.addWidget(self._btn_save_settings)
        col.addStretch(1)

        scroll.setWidget(container)
        return scroll

    # ------------------------------------------------------------------
    # Persistent Right 9:16 Stage & Layout Inspector
    # ------------------------------------------------------------------

    def _build_right_stage_panel(self) -> QWidget:
        btn_snap = Button("Chụp thử ảnh", size="small", variant="ghost", icon="image")
        btn_reset_layout = Button("Đặt lại", size="small", variant="ghost", icon="refresh")
        stage_panel = Panel(
            title="Sân Khấu 9:16 · 1080p",
            actions=[btn_snap, btn_reset_layout],
            padding=3,
        )

        self._stage_tabs = Tabs()
        # Tab 1: Interactive 9:16 Canvas
        self._canvas = InteractiveStageCanvas(self.settings.layout)
        self._stage_tabs.add_tab(self._canvas, "Bố Cục Kéo-Thả", icon="layout")

        # Tab 2: Built-in VideoPlayer for watching rendered MP4s
        self._video_player = VideoPlayer()
        self._stage_tabs.add_tab(self._video_player, "Xem Thành Phẩm", icon="play")
        stage_panel.add(self._stage_tabs, 1)

        # Compact coordinate & style tabs below canvas (matching & upgrading Video 2)
        self._geom_tabs = Tabs()

        # Geometry Tab A: Comment Card
        card_tab = QWidget()
        c_col = QVBoxLayout(card_tab)
        c_col.setContentsMargins(4, 6, 4, 4)
        c_col.setSpacing(ThemeManager.spacing(2))

        c_row1 = Stack(direction="horizontal", spacing=2)
        self._spin_card_x = NumberInput(value=self.settings.layout.card_x_pct, minimum=5, maximum=95, step=1, decimals=1)
        self._spin_card_y = NumberInput(value=self.settings.layout.card_y_pct, minimum=5, maximum=95, step=1, decimals=1)
        self._spin_card_scale = NumberInput(
            value=max(50.0, min(120.0, float(self.settings.layout.card_scale_pct))),
            minimum=50,
            maximum=120,
            step=2,
            decimals=1,
        )
        c_row1.add(FormField("X %", self._spin_card_x), 1)
        c_row1.add(FormField("Y %", self._spin_card_y), 1)
        c_row1.add(FormField("Cỡ %", self._spin_card_scale), 1)
        c_col.addWidget(c_row1)

        c_row2 = Stack(direction="horizontal", spacing=2)
        self._spin_card_rad = NumberInput(value=self.settings.layout.card_radius_px, minimum=0, maximum=48, step=2)
        card_theme_opts = [("Trắng (Chuẩn Threads)", "light"), ("Tối (Dark Card)", "dark")]
        self._sel_card_theme = Select(
            options=card_theme_opts,
            value=self._safe_option_value(card_theme_opts, self.settings.layout.card_theme, "light"),
        )
        c_row2.add(FormField("Bo góc (px)", self._spin_card_rad), 1)
        c_row2.add(FormField("Nền thẻ", self._sel_card_theme), 2)
        c_col.addWidget(c_row2)
        self._geom_tabs.add_tab(card_tab, "Thẻ bình luận")

        # Geometry Tab B: Sub-video
        sub_tab = QWidget()
        s_col = QVBoxLayout(sub_tab)
        s_col.setContentsMargins(4, 6, 4, 4)
        s_col.setSpacing(ThemeManager.spacing(2))

        s_row1 = Stack(direction="horizontal", spacing=2)
        self._spin_sub_x = NumberInput(value=self.settings.layout.sub_x_pct, minimum=5, maximum=95, step=1, decimals=1)
        self._spin_sub_y = NumberInput(value=self.settings.layout.sub_y_pct, minimum=5, maximum=95, step=1, decimals=1)
        self._spin_sub_w = NumberInput(value=self.settings.layout.sub_w_pct, minimum=25, maximum=100, step=2, decimals=1)
        self._spin_sub_h = NumberInput(value=self.settings.layout.sub_h_pct, minimum=12, maximum=65, step=2, decimals=1)
        s_row1.add(FormField("X %", self._spin_sub_x), 1)
        s_row1.add(FormField("Y %", self._spin_sub_y), 1)
        s_row1.add(FormField("Rộng %", self._spin_sub_w), 1)
        s_row1.add(FormField("Cao %", self._spin_sub_h), 1)
        s_col.addWidget(s_row1)

        s_row2 = Stack(direction="horizontal", spacing=2)
        self._spin_sub_rad = NumberInput(value=self.settings.layout.sub_radius_px, minimum=0, maximum=48, step=2)
        sub_fit_opts = [("Lấp đầy khung (Cover)", "cover"), ("Vừa khít khung (Contain)", "contain")]
        self._sel_sub_fit = Select(
            options=sub_fit_opts,
            value=self._safe_option_value(sub_fit_opts, self.settings.layout.sub_fit, "cover"),
        )
        s_row2.add(FormField("Bo góc (px)", self._spin_sub_rad), 1)
        s_row2.add(FormField("Tỉ lệ khung", self._sel_sub_fit), 2)
        s_col.addWidget(s_row2)
        self._geom_tabs.add_tab(sub_tab, "Video phụ")

        # Geometry Tab C: PR Mê Sale Safe-Zone Banner (Kiểu Fix 1, 2-line clean)
        ban_tab = QWidget()
        b_col = QVBoxLayout(ban_tab)
        b_col.setContentsMargins(4, 6, 4, 4)
        b_col.setSpacing(ThemeManager.spacing(2))

        b_row1 = Stack(direction="horizontal", spacing=2)
        self._spin_ban_x = NumberInput(
            value=self.settings.layout.mesale_banner_x_pct, minimum=5, maximum=95, step=1, decimals=1
        )
        self._spin_ban_y = NumberInput(
            value=self.settings.layout.mesale_banner_y_pct, minimum=5, maximum=95, step=1, decimals=1
        )
        self._spin_ban_w = NumberInput(
            value=self.settings.layout.mesale_banner_w_pct, minimum=55, maximum=94, step=2, decimals=1
        )
        self._spin_ban_delay = NumberInput(
            value=self.settings.layout.mesale_banner_delay_sec, minimum=0.0, maximum=10.0, step=0.5, decimals=1
        )
        b_row1.add(FormField("X %", self._spin_ban_x), 1)
        b_row1.add(FormField("Y %", self._spin_ban_y), 1)
        b_row1.add(FormField("Rộng %", self._spin_ban_w), 1)
        b_row1.add(FormField("Trễ (s)", self._spin_ban_delay), 1)
        b_col.addWidget(b_row1)

        b_row2 = Stack(direction="horizontal", spacing=2, align="center")
        ban_theme_opts = [("Nền Tối Sang Trọng", "dark"), ("Nền Trắng Sáng", "light")]
        self._sel_ban_theme = Select(
            options=ban_theme_opts,
            value=self._safe_option_value(ban_theme_opts, self.settings.layout.mesale_banner_theme, "dark"),
        )
        self._chk_ban_shimmer = Checkbox("Vệt sáng lướt", checked=self.settings.layout.mesale_banner_shimmer)
        b_row2.add(FormField("Màu banner", self._sel_ban_theme), 2)
        b_row2.add(self._chk_ban_shimmer)
        b_col.addWidget(b_row2)

        self._inp_ban_title = Input(
            text=self.settings.layout.mesale_banner_title,
            placeholder="Mê Sale: Săn Deal & Hoàn Lúa",
            clearable=True,
        )
        b_col.addWidget(FormField("Tiêu đề Dòng 1", self._inp_ban_title))

        self._inp_ban_sub = Input(
            text=self.settings.layout.mesale_banner_subtitle,
            placeholder="Dán link 3 giây trước khi đặt",
            clearable=True,
        )
        b_col.addWidget(FormField("Phụ đề Dòng 2 (cạnh ★★★★★ 4.9)", self._inp_ban_sub))
        self._geom_tabs.add_tab(ban_tab, "PR Mê Sale")

        stage_panel.add(self._geom_tabs)

        btn_snap.clicked.connect(self._export_stage_snapshot)
        btn_reset_layout.clicked.connect(self._reset_layout_defaults)
        return stage_panel

    def _build_log_panel(self) -> QWidget:
        panel = Panel(title="Nhật Ký Xử Lý Đa Luồng", padding=2)
        self._log_viewer = LogViewer(max_entries=10000, timestamps=True)
        self._log_viewer.setMinimumHeight(110)
        self._log_handler = self._log_viewer.attach_logger(logger, level=logging.INFO)
        panel.add(self._log_viewer, 1)
        return panel

    # ------------------------------------------------------------------
    # Signal Wiring & Live Synchronization
    # ------------------------------------------------------------------

    def _wire_signals(self) -> None:
        self._btn_collapse_nav.clicked.connect(
            lambda: self._sidebar.set_collapsed(not self._sidebar.is_collapsed())
        )
        self._sidebar.current_changed.connect(self._on_nav_changed)
        self._switch_dark.toggled.connect(self._on_theme_toggled)
        ThemeManager.theme_changed.connect(self._on_external_theme_changed)
        self._btn_apply_preset.clicked.connect(self._apply_selected_preset)
        self._btn_open_outputs.clicked.connect(self._open_output_root)
        self._btn_check_update.clicked.connect(lambda: self._open_ota_update_modal(auto_check=True))

        # Queue & Batch actions
        self._btn_enqueue.clicked.connect(self._on_enqueue_clicked)
        self._btn_approve_all.clicked.connect(self._on_approve_all_clicked)
        self._btn_retry_selected.clicked.connect(self._on_retry_selected_clicked)
        self._btn_inspect_selected.clicked.connect(self._open_selected_job_in_inspector)
        self._btn_watch_selected.clicked.connect(self._watch_selected_job_video)
        self._btn_stop_all.clicked.connect(self._on_stop_all_clicked)
        self._queue_table.row_activated.connect(self._on_queue_row_activated)

        # Pipeline signals
        self.pipeline.job_changed.connect(self._on_pipeline_job_changed)
        self.pipeline.review_ready.connect(self._on_pipeline_review_ready)
        self.pipeline.job_finished.connect(self._on_pipeline_job_finished)
        self.pipeline.counts_changed.connect(self._update_badges_and_progress)

        # Inspector signals (split by field to avoid unnecessary card QImage rebuilds)
        self._inspect_job_select.value_changed.connect(self._load_job_into_inspector)
        self._seg_table.selection_changed.connect(self._on_inspector_table_selected)
        self._chk_seg_enabled.toggled.connect(self._on_segment_enabled_toggled)
        self._seg_voice_select.value_changed.connect(self._on_segment_voice_changed)
        self._seg_spoken_area.text_changed.connect(self._on_segment_spoken_edited)
        self._seg_raw_area.text_changed.connect(self._on_segment_raw_edited)
        self._btn_seg_up.clicked.connect(lambda: self._move_current_segment(-1))
        self._btn_seg_down.clicked.connect(lambda: self._move_current_segment(1))
        self._btn_prev_seg.clicked.connect(lambda: self._step_segment_selection(-1))
        self._btn_next_seg.clicked.connect(lambda: self._step_segment_selection(1))
        self._btn_re_normalize.clicked.connect(self._renormalize_current_job)
        self._btn_approve_current.clicked.connect(self._approve_current_inspected_job)
        self._btn_preview_seg_voice.clicked.connect(self._preview_current_segment_audio)

        # Async UI helper bridge signals
        self._btn_audition_play.clicked.connect(self._play_voice_audition)
        self._bridge.voice_preview_ready.connect(self._on_voice_preview_ready)
        self._bridge.voice_preview_failed.connect(self._on_voice_preview_failed)
        self._bridge.login_done.connect(self._on_login_done)
        self._bridge.auto_discover_ready.connect(self._on_auto_discover_ready)
        self._bridge.auto_discover_failed.connect(self._on_auto_discover_failed)
        self._bridge.renorm_done.connect(self._on_renorm_done)
        self._bridge.renorm_failed.connect(self._on_renorm_failed)
        self._bridge.nvenc_probed.connect(self._on_nvenc_probed)
        self._bridge.ota_check_done.connect(self._on_ota_check_done)
        self._bridge.ota_download_progress.connect(self._on_ota_download_progress)
        self._bridge.ota_download_done.connect(self._on_ota_download_done)
        self._bridge.ota_download_failed.connect(self._on_ota_download_failed)
        self._bridge.ota_source_done.connect(self._on_ota_source_done)

        # Layout & Canvas live sync
        self._canvas.layout_edited.connect(self._sync_layout_spinners_from_cfg)
        self._canvas.layer_selected.connect(
            lambda layer: self._geom_tabs.setCurrentIndex(
                {"card": 0, "sub": 1, "banner": 2}.get(layer, 0)
            )
        )

        # Controls that only affect placement / sub-video / safe-zone overlay (fast canvas.update() only)
        for chk in (
            self._chk_sub_video,
            self._chk_mesale_cta,
            self._chk_safezone_guide,
        ):
            chk.toggled.connect(lambda *_a: self._on_layout_controls_changed(rebuild="none"))
        for sp in (
            self._spin_card_x,
            self._spin_card_y,
            self._spin_card_scale,
            self._spin_sub_x,
            self._spin_sub_y,
            self._spin_sub_w,
            self._spin_sub_h,
            self._spin_sub_rad,
            self._spin_ban_x,
            self._spin_ban_y,
            self._spin_ban_delay,
        ):
            sp.value_changed.connect(lambda *_a: self._on_layout_controls_changed(rebuild="none"))
        self._sel_sub_fit.value_changed.connect(lambda *_a: self._on_layout_controls_changed(rebuild="none"))

        # Controls that change rendered card or banner textures (immediate rebuild)
        for chk in (
            self._chk_hide_name,
            self._chk_mesale_banner,
            self._chk_ban_shimmer,
        ):
            chk.toggled.connect(lambda *_a: self._on_layout_controls_changed(rebuild="immediate"))
        for sp in (
            self._spin_card_rad,
            self._spin_ban_w,
        ):
            sp.value_changed.connect(lambda *_a: self._on_layout_controls_changed(rebuild="immediate"))
        self._sel_card_theme.value_changed.connect(lambda *_a: self._on_layout_controls_changed(rebuild="immediate"))
        self._sel_ban_theme.value_changed.connect(lambda *_a: self._on_layout_controls_changed(rebuild="immediate"))

        # Text inputs that change banner copy (debounced 160ms rebuild)
        self._inp_ban_title.textChanged.connect(lambda *_a: self._on_layout_controls_changed(rebuild="debounced"))
        self._inp_ban_sub.textChanged.connect(lambda *_a: self._on_layout_controls_changed(rebuild="debounced"))

        # Audio sliders <-> spinners sync (block signals on partner to prevent redundant echoes)
        self._slider_bgm.valueChanged.connect(lambda v: self._sync_slider_to_spin(self._spin_bgm, v))
        self._spin_bgm.value_changed.connect(lambda v: self._sync_spin_to_slider(self._slider_bgm, v))
        self._slider_sfx.valueChanged.connect(lambda v: self._sync_slider_to_spin(self._spin_sfx, v))
        self._spin_sfx.value_changed.connect(lambda v: self._sync_spin_to_slider(self._slider_sfx, v))

        # Settings actions
        self._btn_login_threads.clicked.connect(self._open_threads_login_dialog)
        self._btn_settings_check_update.clicked.connect(lambda: self._open_ota_update_modal(auto_check=True))
        self._btn_save_settings.clicked.connect(self._persist_all_settings)
        self._refresh_login_status_ui()

    @staticmethod
    def _make_command(
        cmd_id: str,
        label: str,
        *,
        icon: str,
        action: Any,
        keywords: list[str],
    ) -> Command:
        kwargs: dict[str, Any] = {"icon": icon, "action": action}
        try:
            if "keywords" in inspect.signature(Command).parameters:
                kwargs["keywords"] = list(keywords)
        except Exception:
            pass
        return Command(cmd_id, label, **kwargs)

    def _install_command_palette(self) -> None:
        commands = [
            self._make_command(
                "demo",
                "Nạp bài mẫu Video 1 (“nức nở”, “thương”…)",
                icon="zap",
                action=self._load_demo_script,
                keywords=["demo", "mau", "nap mau", "sample", "video 1", "script"],
            ),
            self._make_command(
                "enqueue",
                "Chạy tạo video đa luồng ngay",
                icon="play",
                action=self._on_enqueue_clicked,
                keywords=["enqueue", "run", "tao video", "chay", "start", "batch", "render"],
            ),
            self._make_command(
                "approve_all",
                "Duyệt tất cả bài đang chờ",
                icon="check-circle",
                action=self._on_approve_all_clicked,
                keywords=["approve", "duyet", "duyet tat ca", "all", "render"],
            ),
            self._make_command(
                "open_out",
                "Mở thư mục Kết quả xuất MP4",
                icon="folder-open",
                action=self._open_output_root,
                keywords=["output", "folder", "mo thu muc", "ket qua", "mp4", "open"],
            ),
            self._make_command(
                "theme",
                "Chuyển đổi giao diện Sáng / Tối",
                icon="moon",
                action=ThemeManager.toggle,
                keywords=["theme", "dark", "light", "giao dien", "sang", "toi"],
            ),
            self._make_command(
                "save",
                "Lưu toàn bộ cài đặt hiện tại",
                icon="save",
                action=self._persist_all_settings,
                keywords=["save", "luu", "settings", "cai dat", "config"],
            ),
            self._make_command(
                "ota_update",
                "Kiểm tra cập nhật phần mềm (OTA)",
                icon="download",
                action=lambda: self._open_ota_update_modal(auto_check=True),
                keywords=["update", "ota", "cap nhat", "version", "phien ban", "moi"],
            ),
        ]
        self._palette = CommandPalette(
            parent=self,
            commands=commands,
            shortcut="Ctrl+K",
            placeholder="Gõ lệnh nhanh (VD: demo, duyet, output, update, theme, save…)",
        )
        self._btn_cmd_palette.clicked.connect(self._palette.open_palette)

    # ------------------------------------------------------------------
    # Safe Widget Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_option_value(options: list[tuple[str, Any]], desired: Any, fallback: Any = None) -> Any:
        valid = {v for _, v in options}
        if desired in valid:
            return desired
        if fallback is not None and fallback in valid:
            return fallback
        return options[0][1] if options else None

    @staticmethod
    def _safe_select_value(select_widget: Select, value: object, *, block_signals: bool = False) -> bool:
        prev = select_widget.blockSignals(True) if block_signals else False
        try:
            select_widget.set_value(value)
            return True
        except (ValueError, TypeError, KeyError):
            return False
        finally:
            if block_signals:
                select_widget.blockSignals(prev)

    @staticmethod
    def _clear_select_value(select_widget: Select) -> None:
        prev = select_widget.blockSignals(True)
        try:
            if hasattr(select_widget, "clear_selection"):
                select_widget.clear_selection()
                return
            try:
                select_widget.set_value(None)
                return
            except (ValueError, TypeError, KeyError):
                pass
            if hasattr(select_widget, "setCurrentIndex"):
                select_widget.setCurrentIndex(-1)
            elif hasattr(select_widget, "_combo") and hasattr(select_widget._combo, "setCurrentIndex"):
                select_widget._combo.setCurrentIndex(-1)
            elif hasattr(select_widget, "_value"):
                select_widget._value = None
                if hasattr(select_widget, "update"):
                    select_widget.update()
        finally:
            select_widget.blockSignals(prev)

    @staticmethod
    def _sync_slider_to_spin(spin: NumberInput, val: int) -> None:
        prev = spin.blockSignals(True)
        try:
            spin.set_value(float(val))
        finally:
            spin.blockSignals(prev)

    @staticmethod
    def _sync_spin_to_slider(slider: Slider, val: float) -> None:
        prev = slider.blockSignals(True)
        try:
            slider.setValue(int(round(val)))
        finally:
            slider.blockSignals(prev)

    def _commit_number_inputs(self) -> None:
        """Flush pending text inside focused/modified NumberInput fields (Button uses TabFocus)."""
        focus_w = QApplication.focusWidget()
        for ni in self.findChildren(NumberInput):
            edits = (
                ni.findChildren(QLineEdit)
                if QLineEdit is not None
                else [c for c in ni.findChildren(QWidget) if hasattr(c, "editingFinished")]
            )
            for le in edits:
                is_mod = bool(le.isModified()) if hasattr(le, "isModified") else False
                if le is focus_w or le.hasFocus() or is_mod:
                    try:
                        le.editingFinished.emit()
                    except Exception:
                        pass

    def _schedule_card_refresh(self) -> None:
        self._card_refresh_timer.start()

    def _flush_debounced_canvas_refresh(self) -> None:
        self._canvas.refresh_card()

    def _update_encoder_badge(self) -> None:
        if self._nvenc_supported is None:
            self._encoder_badge.setText("Đang kiểm tra GPU...")
            self._encoder_badge.set_variant("info")
            return
        has_gpu = self._nvenc_supported and self.settings.prefer_nvenc
        self._encoder_badge.setText("NVENC 1080p" if has_gpu else "CPU x264 1080p")
        self._encoder_badge.set_variant("success" if has_gpu else "info")

    def _on_nvenc_probed(self, available: bool) -> None:
        self._nvenc_supported = available
        self._update_encoder_badge()
        gpu_str = "GPU NVIDIA NVENC Sẵn sàng" if available else "CPU libx264 (Không phát hiện NVENC)"
        logger.info("Kiểm tra bộ mã hóa video hoàn tất: %s", gpu_str)

    def _on_audio_player_error(self, error: object, error_string: str = "") -> None:
        msg = error_string or str(error)
        logger.warning("Lỗi phát âm thanh nghe thử: %s", msg)
        Toast.show(f"Không phát được file âm thanh: {msg}", parent=self, variant="warning")

    def _cleanup_preview_files(self, *, keep: Path | None = None) -> None:
        remaining: list[Path] = []
        for p in self._preview_files:
            if keep is not None and p == keep:
                remaining.append(p)
                continue
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                remaining.append(p)
        self._preview_files = remaining

    def _is_job_mutable(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        if hasattr(self.pipeline, "is_job_mutable"):
            return bool(self.pipeline.is_job_mutable(job_id))
        job = self.pipeline.jobs.get(job_id)
        if not job:
            return False
        return job.stage in (JobStage.AWAITING_REVIEW.value, JobStage.FAILED.value)

    def _update_inspector_editability(self) -> None:
        mutable = self._is_job_mutable(self._current_inspect_job_id)
        editable = mutable and not self._renorm_running
        self._chk_seg_enabled.setEnabled(editable)
        self._seg_voice_select.setEnabled(editable)
        self._seg_spoken_area.setEnabled(editable)
        self._seg_raw_area.setEnabled(editable)
        self._btn_seg_up.setEnabled(editable)
        self._btn_seg_down.setEnabled(editable)
        self._btn_re_normalize.setEnabled(editable)
        self._btn_approve_current.setEnabled(editable)

    # ------------------------------------------------------------------
    # Actions & Event Handlers
    # ------------------------------------------------------------------

    def _on_nav_changed(self, key: str) -> None:
        if key in self._page_keys:
            self._pages.setCurrentIndex(self._page_keys.index(key))

    def _on_theme_toggled(self, is_dark: bool) -> None:
        target = "dark" if is_dark else "light"
        if ThemeManager.current() != target:
            ThemeManager.set_theme(target)
        self.settings.theme = ThemeManager.current()

    def _on_external_theme_changed(self, theme_name: str = "") -> None:
        cur = theme_name or ThemeManager.current()
        self.settings.theme = cur
        is_dark = cur in ("dark", "high-contrast")
        prev = self._switch_dark.blockSignals(True)
        try:
            self._switch_dark.setChecked(is_dark)
        finally:
            self._switch_dark.blockSignals(prev)

    def _collect_live_settings(self) -> None:
        self._commit_number_inputs()
        self.settings.comment_mode = str(self._cmt_mode_select.value() or CommentMode.TOP_LIKES_WITH_AUTHOR.value)
        self.settings.max_comments = int(self._cmt_count_spin.value())
        self.settings.target_duration_sec = int(self._target_dur_spin.value())
        self.settings.voice_speed = float(self._speed_quick_spin.value())
        self.settings.require_review_default = self._chk_require_review.isChecked()
        self.settings.voice_assign_mode = str(self._voice_assign_select.value() or VoiceAssignMode.RANDOM.value)
        preview_v = self._audition_voice_select.value()
        if preview_v:
            self.settings.preview_voice_id = str(preview_v)
        chosen_voices = [str(v) for v in self._voice_pool_multiselect.values()]
        if chosen_voices:
            self.settings.selected_voices = chosen_voices

        self.settings.media.bg_video_dir = self._picker_bg.path()
        self.settings.media.sub_video_dir = self._picker_sub.path()
        self.settings.media.bgm_dir = self._picker_bgm.path()
        self.settings.media.sfx_dir = self._picker_sfx.path()
        self.settings.media.multi_bg_switch = self._chk_multi_bg.isChecked()
        self.settings.media.bg_switch_sec = float(self._spin_bg_cut.value())
        self.settings.media.fast_sub_cut_sec = float(self._spin_fast_cut.value())
        self.settings.media.bgm_enabled = self._chk_bgm.isChecked()
        self.settings.media.bgm_volume_pct = int(self._spin_bgm.value())
        self.settings.media.sfx_enabled = self._chk_sfx.isChecked()
        self.settings.media.sfx_volume_pct = int(self._spin_sfx.value())

        self.settings.gemini_api_key = self._gemini_key_input.text().strip()
        self.settings.capcut_device_json = self._capcut_dev_picker.path()
        self.settings.vieneu_clone_ref_audio = self._clone_audio_picker.path()
        self.settings.vieneu_clone_ref_text = self._clone_ref_text.text().strip()
        self.settings.vieneu_endpoint = self._vieneu_endpoint_input.text().strip()
        self.settings.max_scrape_workers = int(self._spin_w_scrape.value())
        self.settings.max_ai_workers = int(self._spin_w_ai.value())
        self.settings.max_tts_workers = int(self._spin_w_tts.value())
        self.settings.max_render_workers = int(self._spin_w_render.value())
        self.settings.prefer_nvenc = self._switch_nvenc.isChecked()
        self.settings.auto_check_updates = self._switch_auto_update.isChecked()
        self.settings.ota_manifest_url = self._ota_manifest_input.text().strip() or DEFAULT_OTA_MANIFEST_URL

        picked_out = self._picker_out_root.path().strip()
        if picked_out:
            if self.settings.output_root:
                self.settings.output_root = picked_out
            else:
                default_out = self.settings.resolved_output_root()
                try:
                    changed = Path(picked_out).resolve() != default_out.resolve()
                except Exception:
                    changed = os.path.normcase(os.path.normpath(picked_out)) != os.path.normcase(
                        os.path.normpath(str(default_out))
                    )
                if changed:
                    self.settings.output_root = picked_out

    def _persist_all_settings(self) -> None:
        self._commit_number_inputs()
        self._collect_live_settings()
        self.pipeline._rebuild_semaphores()
        self.settings.save()
        self._update_encoder_badge()
        Toast.show("Đã lưu toàn bộ cấu hình Threads Studio Pro.", parent=self, variant="success")

    def _load_demo_script(self) -> None:
        self._input_mode_seg.set_value("manual")
        self._batch_input_area.set_text(sample_video1_script())
        self._last_auto_enqueued_text = ""
        self._sidebar.set_current("queue")
        Toast.show("Đã nạp kịch bản mẫu chuẩn ~1 phút — bấm Tạo Video Đa Luồng để chạy!", parent=self, variant="info")

    def _paste_links_from_clipboard(self) -> None:
        cb = QApplication.clipboard().text().strip()
        if not cb:
            Toast.show("Clipboard hiện đang trống.", parent=self, variant="warning")
            return
        self._input_mode_seg.set_value("urls")
        cur = self._batch_input_area.text().strip()
        merged = f"{cur}\n{cb}".strip() if cur else cb
        self._batch_input_area.set_text(merged)
        self._last_auto_enqueued_text = ""

    def _start_auto_discover(self, *, auto_enqueue: bool = False) -> None:
        if not self._btn_auto_hunt.isEnabled():
            return
        self._commit_number_inputs()
        self._collect_live_settings()
        topic_key = str(self._auto_topic_select.value() or "hot_mix")
        custom_kw = self._auto_kw_input.text().strip()
        count = max(1, int(self._auto_count_spin.value()))
        history_dir = self.settings.user_data_dir()

        self._btn_auto_hunt.setEnabled(False)
        self._btn_enqueue.setEnabled(False)
        msg = (
            f"Đang tự động săn {count} bài Threads tiếng Việt đang hot (không cần đăng nhập) để tạo video..."
            if auto_enqueue
            else f"Đang tự động kiếm {count} link bài Threads tiếng Việt nhiều bình luận..."
        )
        logger.info(msg)
        Toast.show(msg, parent=self, variant="info", duration=3800)

        def _worker() -> None:
            try:
                urls = discover_viral_vietnamese_threads(
                    topic_key=topic_key,
                    custom_keyword=custom_kw,
                    count=count,
                    history_dir=history_dir,
                )
                self._bridge.auto_discover_ready.emit(urls, auto_enqueue)
            except Exception as exc:
                self._bridge.auto_discover_failed.emit(str(exc))

        self._ui_pool.submit(_worker)

    def _on_auto_discover_ready(self, urls: list, auto_enqueue: bool) -> None:
        self._btn_auto_hunt.setEnabled(True)
        self._btn_enqueue.setEnabled(True)
        if not urls:
            Toast.show("Chưa tìm được bài phù hợp, hãy bấm thử lại hoặc chọn chủ đề khác.", parent=self, variant="warning")
            return
        self._input_mode_seg.set_value("urls")
        joined = "\n".join(str(u) for u in urls)
        self._batch_input_area.set_text(joined)
        logger.info("Đã tự động săn được %d bài Threads hot: %s", len(urls), ", ".join(str(u) for u in urls))
        if auto_enqueue:
            self._last_auto_enqueued_text = joined.strip()
            self._enqueue_current_input()
        else:
            self._last_auto_enqueued_text = ""
            Toast.show(
                f"Đã tự kiếm được {len(urls)} link Threads hot! Bấm 'Tạo Video Đa Luồng' để xuất MP4 ngay.",
                parent=self,
                variant="success",
            )

    def _on_auto_discover_failed(self, err_msg: str) -> None:
        self._btn_auto_hunt.setEnabled(True)
        self._btn_enqueue.setEnabled(True)
        logger.error("Tự săn bài Threads thất bại: %s", err_msg)
        Toast.show(f"Không kết nối được Threads để tự kiếm bài: {err_msg}", parent=self, variant="error")

    def _on_enqueue_clicked(self) -> None:
        if not self._btn_enqueue.isEnabled():
            Toast.show("Đang tìm bài Threads hot, vui lòng chờ hoàn tất...", parent=self, variant="info")
            return
        self._commit_number_inputs()
        self._collect_live_settings()
        mode = str(self._input_mode_seg.value() or "urls")
        raw = self._batch_input_area.text().strip()
        if mode == "manual":
            if not raw:
                Toast.show(
                    "Bạn đang ở chế độ Tự Nhập Kịch Bản — hãy nhập nội dung hoặc bấm 'Bài Mẫu Video 1'.",
                    parent=self,
                    variant="warning",
                )
                return
            self._last_auto_enqueued_text = ""
            self._enqueue_current_input()
            return
        if not raw or (self._last_auto_enqueued_text and raw == self._last_auto_enqueued_text):
            # Zero-link & zero-login magic: automatically discover fresh viral Vietnamese Threads posts and render!
            self._start_auto_discover(auto_enqueue=True)
            return
        self._last_auto_enqueued_text = ""
        self._enqueue_current_input()

    def _enqueue_current_input(self) -> None:
        raw = self._batch_input_area.text().strip()
        if not raw:
            return
        mode = self._input_mode_seg.value()
        new_jobs: list[VideoJob] = []

        if mode == "manual":
            scripts = [s.strip() for s in raw.split("===") if s.strip()]
            for sc in scripts:
                new_jobs.append(self._snapshot_new_job(manual_script=sc))
        else:
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            urls: list[str] = []
            for ln in lines:
                low = ln.lower()
                if low.startswith(("http://", "https://")):
                    urls.append(ln)
                elif low.startswith(("threads.com/", "www.threads.com/", "threads.net/", "www.threads.net/")):
                    urls.append(f"https://{ln}")
            if not urls:
                new_jobs.append(self._snapshot_new_job(manual_script=raw))
            else:
                for u in urls:
                    new_jobs.append(self._snapshot_new_job(source_url=u))

        self.pipeline.enqueue_jobs(new_jobs)
        self._refresh_queue_table()
        Toast.show(f"Đã đẩy {len(new_jobs)} bài vào luồng tạo video tự động!", parent=self, variant="success")

    def _snapshot_new_job(self, *, source_url: str = "", manual_script: str = "") -> VideoJob:
        return VideoJob(
            source_url=source_url,
            manual_script=manual_script,
            require_review=self.settings.require_review_default,
            comment_mode=self.settings.comment_mode,
            max_comments=self.settings.max_comments,
            target_duration_sec=self.settings.target_duration_sec,
            voice_speed=self.settings.voice_speed,
            voice_assign_mode=self.settings.voice_assign_mode,
            selected_voices=list(self.settings.selected_voices),
            layout=copy.deepcopy(self.settings.layout),
            media=copy.deepcopy(self.settings.media),
        )

    # ------------------------------------------------------------------
    # Pipeline Callbacks & Queue Table Updates
    # ------------------------------------------------------------------

    def _on_pipeline_job_changed(self, job_id: str) -> None:
        self._refresh_queue_table()
        self._refresh_inspector_job_dropdown()
        if self._current_inspect_job_id == job_id:
            job = self.pipeline.jobs.get(job_id)
            if job and job.stage == JobStage.AWAITING_REVIEW.value and not self._seg_table.rows():
                self._populate_inspector_segments(job)
            self._update_inspector_editability()

    def _on_pipeline_review_ready(self, job_id: str) -> None:
        self._refresh_inspector_job_dropdown()
        # Automatically load the first ready job into the inspector if none open yet
        if self._current_inspect_job_id is None:
            self._safe_select_value(self._inspect_job_select, job_id, block_signals=True)
            self._load_job_into_inspector(job_id)
            if len(self.pipeline.job_order) == 1:
                self._sidebar.set_current("inspector")
        Toast.show(f"Job #{job_id} đã chuẩn hóa xong — sẵn sàng duyệt kịch bản!", parent=self, variant="info")

    def _on_pipeline_job_finished(self, job_id: str, mp4_path: str) -> None:
        Toast.show(f"Xuất xong MP4 cho Job #{job_id}!", parent=self, variant="success")
        if Path(mp4_path).exists():
            self._video_player.set_source(mp4_path)
            cur_idx = self._pages.currentIndex()
            on_inspector = 0 <= cur_idx < len(self._page_keys) and self._page_keys[cur_idx] == "inspector"
            if not self._canvas.is_dragging() and not on_inspector:
                self._stage_tabs.setCurrentIndex(1)

    def _update_badges_and_progress(self) -> None:
        active = self.pipeline.active_count()
        review = self.pipeline.review_count()
        self._nav_queue.set_badge(active if active > 0 else None)
        self._nav_inspector.set_badge(review if review > 0 else None)

        if not self.pipeline.jobs:
            self._batch_progress.set_value(0)
            return
        avg = sum(j.progress_pct for j in self.pipeline.jobs.values()) / len(self.pipeline.jobs)
        self._batch_progress.set_value(avg)

    def _refresh_queue_table(self) -> None:
        prev_sel = self._queue_table.selected_rows()
        prev_job_id = str(prev_sel[0]["job_id"]) if prev_sel else None

        rows = []
        for jid in reversed(self.pipeline.job_order):
            j = self.pipeline.jobs[jid]
            rows.append(
                {
                    "job_id": j.job_id,
                    "slug": j.title_slug,
                    "segments": len(j.enabled_segments) if j.segments else j.max_comments + 1,
                    "stage_label": STAGE_LABELS_VI.get(j.stage, j.stage),
                    "progress": j.progress_pct,
                    "detail": j.status_detail,
                }
            )
        self._queue_table.set_rows(rows)
        if prev_job_id is not None:
            new_idx = next((i for i, r in enumerate(rows) if r["job_id"] == prev_job_id), None)
            if new_idx is not None:
                prev_block = self._queue_table.blockSignals(True)
                try:
                    self._queue_table.select_rows([new_idx])
                finally:
                    self._queue_table.blockSignals(prev_block)

    def _selected_queue_job_id(self) -> str | None:
        sel = self._queue_table.selected_rows()
        if sel:
            return str(sel[0]["job_id"])
        if self.pipeline.job_order:
            return self.pipeline.job_order[-1]
        return None

    def _on_queue_row_activated(self, row: dict) -> None:
        jid = str(row.get("job_id", ""))
        job = self.pipeline.jobs.get(jid)
        if not job:
            return
        if job.stage == JobStage.COMPLETED.value and job.output_mp4 and Path(job.output_mp4).exists():
            self._video_player.set_source(job.output_mp4)
            self._stage_tabs.setCurrentIndex(1)
            self._video_player.play()
        elif job.segments:
            self._open_job_in_inspector(jid)

    def _open_selected_job_in_inspector(self) -> None:
        jid = self._selected_queue_job_id()
        if jid:
            self._open_job_in_inspector(jid)

    def _open_job_in_inspector(self, job_id: str) -> None:
        self._refresh_inspector_job_dropdown()
        job = self.pipeline.jobs.get(job_id)
        if not job or not job.segments:
            Toast.show("Job này đang cào dữ liệu, chờ vài giây để tải kịch bản.", parent=self, variant="info")
            return
        self._safe_select_value(self._inspect_job_select, job_id, block_signals=True)
        self._load_job_into_inspector(job_id)
        self._sidebar.set_current("inspector")

    def _watch_selected_job_video(self) -> None:
        jid = self._selected_queue_job_id()
        job = self.pipeline.jobs.get(jid or "")
        if job and job.output_mp4 and Path(job.output_mp4).exists():
            self._video_player.set_source(job.output_mp4)
            self._stage_tabs.setCurrentIndex(1)
            self._video_player.play()
        else:
            Toast.show("Job này chưa xuất file MP4.", parent=self, variant="warning")

    def _on_approve_all_clicked(self) -> None:
        self._collect_live_settings()
        count = self.pipeline.approve_all_waiting(layout_override=copy.deepcopy(self.settings.layout))
        if count:
            self._update_inspector_editability()
            Toast.show(f"Đã duyệt & đẩy {count} video vào lò xuất MP4!", parent=self, variant="success")
        else:
            Toast.show("Không có bài nào đang ở trạng thái Chờ duyệt.", parent=self, variant="info")

    def _on_retry_selected_clicked(self) -> None:
        jid = self._selected_queue_job_id()
        if not jid:
            Toast.show("Chưa có bài nào trong hàng đợi để chạy lại.", parent=self, variant="info")
            return
        job = self.pipeline.jobs.get(jid)
        if not job:
            return
        if job.stage not in (JobStage.FAILED.value, JobStage.CANCELLED.value, JobStage.AWAITING_REVIEW.value):
            Toast.show(
                f"Job #{jid} hiện đang ở trạng thái '{STAGE_LABELS_VI.get(job.stage, job.stage)}' — không cần chạy lại.",
                parent=self,
                variant="info",
            )
            return
        self._collect_live_settings()
        job.layout = copy.deepcopy(self.settings.layout)
        if self.pipeline.approve_and_render(jid):
            self._refresh_queue_table()
            self._update_inspector_editability()
            Toast.show(f"Đang chạy lại Job #{jid}...", parent=self, variant="success")
        else:
            Toast.show(f"Không thể chạy lại Job #{jid}.", parent=self, variant="warning")

    def _on_stop_all_clicked(self) -> None:
        self.pipeline.cancel_all_active()
        self._update_inspector_editability()
        Toast.show("Đã dừng toàn bộ tác vụ đang chạy.", parent=self, variant="warning")

    # ------------------------------------------------------------------
    # Inspector Editing Logic
    # ------------------------------------------------------------------

    def _refresh_inspector_job_dropdown(self) -> None:
        opts = [
            (
                f"#{jid} · {self.pipeline.jobs[jid].title_slug} ({STAGE_LABELS_VI.get(self.pipeline.jobs[jid].stage, '')})",
                jid,
            )
            for jid in reversed(self.pipeline.job_order)
            if self.pipeline.jobs[jid].segments
        ]
        if opts == self._inspector_dropdown_sig:
            return
        self._inspector_dropdown_sig = list(opts)
        self._refreshing_inspector_dropdown = True
        prev_block = self._inspect_job_select.blockSignals(True)
        try:
            self._inspect_job_select.set_options(opts)
            if self._current_inspect_job_id and any(v == self._current_inspect_job_id for _, v in opts):
                self._safe_select_value(self._inspect_job_select, self._current_inspect_job_id)
        finally:
            self._inspect_job_select.blockSignals(prev_block)
            self._refreshing_inspector_dropdown = False

    def _load_job_into_inspector(self, job_id: object) -> None:
        if self._refreshing_inspector_dropdown:
            return
        jid = str(job_id or "")
        job = self.pipeline.jobs.get(jid)
        if not job:
            self._current_inspect_job_id = None
            self._update_inspector_editability()
            return
        self._current_inspect_job_id = jid
        self._populate_inspector_segments(job)

    @staticmethod
    def _build_segment_row(idx: int, seg: SegmentItem) -> dict[str, Any]:
        mark = "✓" if seg.enabled else "✕"
        if seg.seg_id == "cta_mesale":
            idx_lbl = f"{mark} CTA"
            meta = "PR Mê Sale"
        elif seg.is_root_post:
            idx_lbl = f"{mark} Gốc"
            meta = f"@{seg.username}"
        else:
            idx_lbl = f"{mark} #{idx}"
            meta = f"♥ {seg.likes}"
        return {
            "row_idx": idx,
            "idx_label": idx_lbl,
            "meta": meta,
            "snippet": seg.raw_text.replace("\n", " ")[:48],
        }

    def _refresh_inspector_table_silent(self, job: VideoJob, keep_idx: int) -> None:
        focus_before = QApplication.focusWidget()
        rows = [self._build_segment_row(idx, seg) for idx, seg in enumerate(job.segments)]
        prev_block = self._seg_table.blockSignals(True)
        try:
            self._seg_table.set_rows(rows)
            if rows:
                clamped = max(0, min(len(rows) - 1, keep_idx))
                self._seg_table.select_rows([clamped])
        finally:
            self._seg_table.blockSignals(prev_block)
        if focus_before is not None and QApplication.focusWidget() is not focus_before:
            try:
                focus_before.setFocus()
            except Exception:
                pass

    def _populate_inspector_segments(self, job: VideoJob, select_idx: int = 0) -> None:
        rows = [self._build_segment_row(idx, seg) for idx, seg in enumerate(job.segments)]
        clamped = max(0, min(len(rows) - 1, select_idx)) if rows else 0
        prev_block = self._seg_table.blockSignals(True)
        try:
            self._seg_table.set_rows(rows)
            if rows:
                self._seg_table.select_rows([clamped])
        finally:
            self._seg_table.blockSignals(prev_block)
        if rows:
            self._on_inspector_row_selected(clamped)
        self._update_inspector_editability()

    def _on_inspector_table_selected(self, selected_rows: list[dict]) -> None:
        if not selected_rows:
            return
        self._on_inspector_row_selected(int(selected_rows[0]["row_idx"]))

    def _on_inspector_row_selected(self, row_idx: int) -> None:
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        if not job or not (0 <= row_idx < len(job.segments)):
            return
        self._current_seg_idx = row_idx
        seg = job.segments[row_idx]
        self._syncing_segment_editor = True
        try:
            self._chk_seg_enabled.setChecked(seg.enabled)
            if seg.voice_id and seg.voice_id in self._voice_label_by_id:
                self._safe_select_value(self._seg_voice_select, seg.voice_id, block_signals=True)
            else:
                self._clear_select_value(self._seg_voice_select)
            self._seg_spoken_area.set_text(seg.spoken_text)
            self._seg_raw_area.set_text(seg.raw_text)
        finally:
            self._syncing_segment_editor = False

        self._card_refresh_timer.stop()
        self._stage_tabs.setCurrentIndex(0)
        self._canvas.set_preview_segment(seg)
        self._update_inspector_editability()

    def _on_segment_enabled_toggled(self, *_args) -> None:
        if self._syncing_segment_editor:
            return
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        row = self._current_seg_idx
        if not job or not (0 <= row < len(job.segments)) or not self._is_job_mutable(job.job_id):
            return
        seg = job.segments[row]
        new_enabled = self._chk_seg_enabled.isChecked()
        if seg.enabled != new_enabled:
            seg.enabled = new_enabled
            self._refresh_inspector_table_silent(job, keep_idx=row)

    def _on_segment_voice_changed(self, *_args) -> None:
        if self._syncing_segment_editor:
            return
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        row = self._current_seg_idx
        if not job or not (0 <= row < len(job.segments)) or not self._is_job_mutable(job.job_id):
            return
        val = self._seg_voice_select.value()
        job.segments[row].voice_id = str(val) if val else ""

    def _on_segment_spoken_edited(self, *_args) -> None:
        if self._syncing_segment_editor:
            return
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        row = self._current_seg_idx
        if not job or not (0 <= row < len(job.segments)) or not self._is_job_mutable(job.job_id):
            return
        job.segments[row].spoken_text = self._seg_spoken_area.text()

    def _on_segment_raw_edited(self, *_args) -> None:
        if self._syncing_segment_editor:
            return
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        row = self._current_seg_idx
        if not job or not (0 <= row < len(job.segments)) or not self._is_job_mutable(job.job_id):
            return
        seg = job.segments[row]
        old_snippet = seg.raw_text.replace("\n", " ")[:48]
        new_raw = self._seg_raw_area.text()
        seg.raw_text = new_raw
        new_snippet = new_raw.replace("\n", " ")[:48]
        if new_snippet != old_snippet:
            self._refresh_inspector_table_silent(job, keep_idx=row)
        self._canvas.set_preview_segment(seg, refresh=False)
        self._schedule_card_refresh()

    def _move_current_segment(self, delta: int) -> None:
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        row = self._current_seg_idx
        if not job or not (0 <= row < len(job.segments)):
            return
        if not self._is_job_mutable(job.job_id):
            Toast.show("Job đang xử lý hoặc đã xuất xong — không thể thay đổi thứ tự đoạn.", parent=self, variant="warning")
            return
        if row == 0:
            Toast.show("Bài viết chính luôn nằm ở đầu video.", parent=self, variant="info")
            return
        if job.segments[row].seg_id == "cta_mesale":
            Toast.show(
                "Đoạn CTA Mê Sale phải luôn ở cuối video để chạy hiệu ứng showcase.",
                parent=self,
                variant="info",
            )
            return
        target = row + delta
        if target < 1 or target >= len(job.segments):
            return
        if job.segments[target].seg_id == "cta_mesale":
            Toast.show(
                "Không thể chuyển đoạn xuống dưới đoạn CTA Mê Sale ở cuối video.",
                parent=self,
                variant="info",
            )
            return
        job.segments[row], job.segments[target] = job.segments[target], job.segments[row]
        self._populate_inspector_segments(job, select_idx=target)

    def _step_segment_selection(self, delta: int) -> None:
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        if not job or not job.segments:
            return
        nxt = max(0, min(len(job.segments) - 1, self._current_seg_idx + delta))
        prev_block = self._seg_table.blockSignals(True)
        try:
            self._seg_table.select_rows([nxt])
        finally:
            self._seg_table.blockSignals(prev_block)
        self._on_inspector_row_selected(nxt)

    def _renormalize_current_job(self) -> None:
        from ..ai.text_normalizer import normalize_segments_batch

        if self._renorm_running:
            return
        job = self.pipeline.jobs.get(self._current_inspect_job_id or "")
        if not job:
            return
        if not self._is_job_mutable(job.job_id):
            Toast.show("Job đang xử lý hoặc đã xuất xong — không thể chuẩn hóa lại.", parent=self, variant="warning")
            return

        jid = job.job_id
        segments_copy = copy.deepcopy(job.segments)
        gemini_key = self._gemini_key_input.text().strip()
        gemini_model = self.settings.gemini_model
        include_emotion = any(v.startswith("vieneu:") for v in job.selected_voices)

        self._renorm_running = True
        self._btn_re_normalize.set_loading(True)
        self._update_inspector_editability()
        Toast.show(f"Đang chuẩn hóa lại từ viết tắt cho Job #{jid}...", parent=self, variant="info")

        def _worker() -> None:
            try:
                trans_map = normalize_segments_batch(
                    segments_copy,
                    gemini_api_key=gemini_key,
                    gemini_model=gemini_model,
                    include_emotion_cues=include_emotion,
                )
                self._pending_renorm_results[jid] = trans_map
                self._bridge.renorm_done.emit(jid)
            except Exception as exc:
                self._bridge.renorm_failed.emit(str(exc))

        self._ui_pool.submit(_worker)

    def _on_renorm_done(self, job_id: str) -> None:
        self._renorm_running = False
        self._btn_re_normalize.set_loading(False)
        trans_map = self._pending_renorm_results.pop(job_id, None)
        job = self.pipeline.jobs.get(job_id)
        if job and trans_map and self._is_job_mutable(job_id):
            for seg in job.segments:
                if seg.seg_id in trans_map and trans_map[seg.seg_id].strip():
                    seg.spoken_text = trans_map[seg.seg_id].strip()
            if self._current_inspect_job_id == job_id:
                self._on_inspector_row_selected(self._current_seg_idx)
            Toast.show("Đã chuẩn hóa lại từ viết tắt cho toàn bộ các đoạn.", parent=self, variant="success")
        else:
            Toast.show(
                f"Bỏ qua kết quả chuẩn hóa vì Job #{job_id} đã chuyển trạng thái.",
                parent=self,
                variant="warning",
            )
        self._update_inspector_editability()

    def _on_renorm_failed(self, err_msg: str) -> None:
        self._renorm_running = False
        self._btn_re_normalize.set_loading(False)
        self._update_inspector_editability()
        logger.error("Chuẩn hóa lại từ viết tắt thất bại: %s", err_msg)
        Toast.show(f"Không chuẩn hóa lại được kịch bản: {err_msg}", parent=self, variant="error")

    def _approve_current_inspected_job(self) -> None:
        self._commit_number_inputs()
        jid = self._current_inspect_job_id
        if not jid or jid not in self.pipeline.jobs:
            return
        if self._renorm_running:
            Toast.show("Đang chuẩn hóa lại từ viết tắt, vui lòng chờ hoàn tất trước khi duyệt.", parent=self, variant="warning")
            return
        if not self._is_job_mutable(jid):
            Toast.show(f"Job #{jid} hiện không ở trạng thái cho phép duyệt.", parent=self, variant="warning")
            return
        job = self.pipeline.jobs[jid]
        job.layout = copy.deepcopy(self.settings.layout)
        ok = self.pipeline.approve_and_render(jid)
        if ok:
            self._update_inspector_editability()
            self._sidebar.set_current("queue")
            Toast.show(f"Job #{jid} đã chuyển sang tạo giọng đọc & ghép MP4!", parent=self, variant="success")
        else:
            Toast.show(f"Không thể duyệt Job #{jid} (trạng thái hiện tại không hợp lệ).", parent=self, variant="warning")

    # ------------------------------------------------------------------
    # Voice Audition & Preview
    # ------------------------------------------------------------------

    def _play_voice_audition(self) -> None:
        vid = str(self._audition_voice_select.value() or "capcut:BV421_vivn_streaming")
        txt = self._audition_input.text().strip() or "Xin chào từ Threads Studio Pro."
        self.settings.preview_voice_id = vid
        self._synth_and_play_preview(txt, vid, self._btn_audition_play)

    def _preview_current_segment_audio(self) -> None:
        txt = self._seg_spoken_area.text().strip() or self._seg_raw_area.text().strip()
        vid = str(self._seg_voice_select.value() or "capcut:BV421_vivn_streaming")
        if txt:
            self._synth_and_play_preview(txt, vid, self._btn_preview_seg_voice)

    def _synth_and_play_preview(self, text: str, voice_id: str, btn: Button) -> None:
        if self._audio_player is None:
            Toast.show("Trình phát âm thanh QtMultimedia chưa khả dụng trên máy này.", parent=self, variant="warning")
            return
        self._collect_live_settings()
        try:
            self._audio_player.stop()
            self._audio_player.setSource(QUrl())
        except Exception:
            pass
        self._cleanup_preview_files()

        btn.set_loading(True)
        self._pending_previews += 1
        preview_wav = self.settings.user_data_dir() / f"preview_voice_{uuid.uuid4().hex[:8]}.wav"
        self._preview_files.append(preview_wav)

        def _worker() -> None:
            try:
                router = self.pipeline._make_tts_router()
                router.synthesize_single(text, voice_id, preview_wav, speed=self.settings.voice_speed)
                self._bridge.voice_preview_ready.emit(str(preview_wav))
            except Exception as exc:
                self._bridge.voice_preview_failed.emit(str(exc))

        self._ui_pool.submit(_worker)

    def _on_voice_preview_ready(self, wav_path: str) -> None:
        self._pending_previews = max(0, self._pending_previews - 1)
        if self._pending_previews == 0:
            self._btn_audition_play.set_loading(False)
            self._btn_preview_seg_voice.set_loading(False)
        if self._audio_player is None:
            return
        wav = Path(wav_path)
        if self._pending_previews > 0:
            self._cleanup_preview_files()
            return
        try:
            self._audio_player.stop()
            self._audio_player.setSource(QUrl())
            self._cleanup_preview_files(keep=wav)
            self._audio_player.setSource(QUrl.fromLocalFile(wav_path))
            self._audio_player.play()
        except Exception as exc:
            logger.warning("Không phát được giọng thử: %s", exc)
            Toast.show(f"Không phát được giọng thử: {exc}", parent=self, variant="error")

    def _on_voice_preview_failed(self, err: str) -> None:
        self._pending_previews = max(0, self._pending_previews - 1)
        if self._pending_previews == 0:
            self._btn_audition_play.set_loading(False)
            self._btn_preview_seg_voice.set_loading(False)
        Toast.show(f"Không phát được giọng thử: {err}", parent=self, variant="error")

    # ------------------------------------------------------------------
    # Stage Layout Sync & Presets
    # ------------------------------------------------------------------

    def _sync_layout_spinners_from_cfg(self) -> None:
        self._syncing_layout_controls = True
        try:
            cfg = self.settings.layout
            self._spin_card_x.set_value(cfg.card_x_pct)
            self._spin_card_y.set_value(cfg.card_y_pct)
            self._spin_card_scale.set_value(max(50.0, min(120.0, float(cfg.card_scale_pct))))
            self._spin_card_rad.set_value(cfg.card_radius_px)
            self._safe_select_value(self._sel_card_theme, cfg.card_theme, block_signals=True)
            self._chk_hide_name.setChecked(cfg.hide_username)

            self._chk_sub_video.setChecked(cfg.sub_enabled)
            self._spin_sub_x.set_value(cfg.sub_x_pct)
            self._spin_sub_y.set_value(cfg.sub_y_pct)
            self._spin_sub_w.set_value(cfg.sub_w_pct)
            self._spin_sub_h.set_value(cfg.sub_h_pct)
            self._spin_sub_rad.set_value(cfg.sub_radius_px)
            self._safe_select_value(self._sel_sub_fit, cfg.sub_fit, block_signals=True)

            self._chk_mesale_banner.setChecked(cfg.mesale_banner_enabled)
            self._chk_mesale_cta.setChecked(cfg.mesale_cta_outro_enabled)
            self._chk_safezone_guide.setChecked(cfg.show_tiktok_safezone)
            self._spin_ban_x.set_value(cfg.mesale_banner_x_pct)
            self._spin_ban_y.set_value(cfg.mesale_banner_y_pct)
            self._spin_ban_w.set_value(cfg.mesale_banner_w_pct)
            self._spin_ban_delay.set_value(cfg.mesale_banner_delay_sec)
            self._safe_select_value(self._sel_ban_theme, cfg.mesale_banner_theme, block_signals=True)
            self._chk_ban_shimmer.setChecked(cfg.mesale_banner_shimmer)
            if self._inp_ban_title.text() != cfg.mesale_banner_title:
                self._inp_ban_title.setText(cfg.mesale_banner_title)
            if self._inp_ban_sub.text() != cfg.mesale_banner_subtitle:
                self._inp_ban_sub.setText(cfg.mesale_banner_subtitle)
        finally:
            self._syncing_layout_controls = False

    def _on_layout_controls_changed(self, *_args, rebuild: str = "none") -> None:
        if self._syncing_layout_controls:
            return
        cfg = self.settings.layout
        cfg.card_x_pct = float(self._spin_card_x.value())
        cfg.card_y_pct = float(self._spin_card_y.value())
        cfg.card_scale_pct = float(self._spin_card_scale.value())
        cfg.card_radius_px = int(self._spin_card_rad.value())
        cfg.card_theme = str(self._sel_card_theme.value() or "light")
        cfg.hide_username = self._chk_hide_name.isChecked()

        cfg.sub_enabled = self._chk_sub_video.isChecked()
        cfg.sub_x_pct = float(self._spin_sub_x.value())
        cfg.sub_y_pct = float(self._spin_sub_y.value())
        cfg.sub_w_pct = float(self._spin_sub_w.value())
        cfg.sub_h_pct = float(self._spin_sub_h.value())
        cfg.sub_radius_px = int(self._spin_sub_rad.value())
        cfg.sub_fit = str(self._sel_sub_fit.value() or "cover")

        cfg.mesale_banner_enabled = self._chk_mesale_banner.isChecked()
        cfg.mesale_cta_outro_enabled = self._chk_mesale_cta.isChecked()
        cfg.show_tiktok_safezone = self._chk_safezone_guide.isChecked()
        cfg.mesale_banner_x_pct = float(self._spin_ban_x.value())
        cfg.mesale_banner_y_pct = float(self._spin_ban_y.value())
        cfg.mesale_banner_w_pct = float(self._spin_ban_w.value())
        cfg.mesale_banner_delay_sec = float(self._spin_ban_delay.value())
        cfg.mesale_banner_theme = str(self._sel_ban_theme.value() or "dark")
        cfg.mesale_banner_shimmer = self._chk_ban_shimmer.isChecked()
        cfg.mesale_banner_title = self._inp_ban_title.text()
        cfg.mesale_banner_subtitle = self._inp_ban_sub.text()

        if rebuild == "immediate":
            self._card_refresh_timer.stop()
            self._canvas.refresh_card()
        elif rebuild == "debounced":
            self._schedule_card_refresh()
        else:
            self._canvas.update()

    def _reset_layout_defaults(self) -> None:
        self._card_refresh_timer.stop()
        self.settings.layout = LayoutConfig()
        self._canvas.set_layout_config(self.settings.layout)
        self._sync_layout_spinners_from_cfg()

    def _export_stage_snapshot(self) -> None:
        if self._card_refresh_timer.isActive():
            self._card_refresh_timer.stop()
            self._canvas.refresh_card()
        out_png = self.settings.resolved_output_root() / "preview_snapshot_9x16.png"
        self._canvas.export_snapshot(str(out_png))
        Toast.show(f"Đã lưu ảnh chụp bố cục: {out_png.name}", parent=self, variant="success")

    def _apply_selected_preset(self) -> None:
        idx = self._preset_select.value()
        if idx is None or not (0 <= int(idx) < len(self.settings.presets)):
            return
        p = self.settings.presets[int(idx)]
        self._safe_select_value(self._cmt_mode_select, p.comment_mode)
        self._cmt_count_spin.set_value(p.max_comments)
        self._target_dur_spin.set_value(p.target_duration_sec)
        self._speed_quick_spin.set_value(p.voice_speed)
        self._safe_select_value(self._voice_assign_select, p.voice_assign_mode)
        valid_v = [v for v in p.selected_voices if v in self._voice_label_by_id]
        if valid_v:
            self._voice_pool_multiselect.set_values(valid_v)

        self.settings.media = copy.deepcopy(p.media)
        self._picker_bg.set_paths([p.media.bg_video_dir])
        self._picker_sub.set_paths([p.media.sub_video_dir])
        self._picker_bgm.set_paths([p.media.bgm_dir])
        self._picker_sfx.set_paths([p.media.sfx_dir])
        self._chk_multi_bg.setChecked(p.media.multi_bg_switch)
        self._spin_bg_cut.set_value(p.media.bg_switch_sec)
        self._spin_fast_cut.set_value(p.media.fast_sub_cut_sec)
        self._chk_bgm.setChecked(p.media.bgm_enabled)
        self._spin_bgm.set_value(p.media.bgm_volume_pct)
        self._chk_sfx.setChecked(p.media.sfx_enabled)
        self._spin_sfx.set_value(p.media.sfx_volume_pct)

        self._card_refresh_timer.stop()
        self.settings.layout = copy.deepcopy(p.layout)
        self._canvas.set_layout_config(self.settings.layout)
        self._sync_layout_spinners_from_cfg()
        Toast.show(f"Đã nạp Preset: {p.name}", parent=self, variant="success")

    def _save_current_as_preset(self) -> None:
        name = self._new_preset_name.text().strip()
        if not name:
            Toast.show("Hãy nhập tên cho Preset mới trước khi lưu.", parent=self, variant="warning")
            return
        self._collect_live_settings()
        new_p = PresetProfile(
            name=name,
            comment_mode=self.settings.comment_mode,
            max_comments=self.settings.max_comments,
            target_duration_sec=self.settings.target_duration_sec,
            voice_speed=self.settings.voice_speed,
            voice_assign_mode=self.settings.voice_assign_mode,
            selected_voices=list(self.settings.selected_voices),
            media=copy.deepcopy(self.settings.media),
            layout=copy.deepcopy(self.settings.layout),
        )
        existing_idx = next(
            (i for i, p in enumerate(self.settings.presets) if p.name.strip().lower() == name.lower()),
            None,
        )
        if existing_idx is not None:
            self.settings.presets[existing_idx] = new_p
            selected_idx = existing_idx
            action_msg = f"Đã cập nhật Preset '{name}'!"
        else:
            self.settings.presets.append(new_p)
            selected_idx = len(self.settings.presets) - 1
            action_msg = f"Đã lưu Preset '{name}'!"
        self.settings.save()
        opts = [(p.name, i) for i, p in enumerate(self.settings.presets)]
        self._preset_select.set_options(opts)
        self._safe_select_value(self._preset_select, selected_idx, block_signals=True)
        self._new_preset_name.clear_text()
        Toast.show(action_msg, parent=self, variant="success")

    def _refresh_login_status_ui(self) -> None:
        profile_dir = self.settings.user_data_dir() / "threads_profile"
        st = get_threads_session_status(profile_dir)
        mode = st.get("mode", "none")
        if mode == "cookie":
            self._btn_login_quick.setText("Cookie Threads ✓")
        elif mode == "browser":
            self._btn_login_quick.setText("Chrome Threads ✓")
        else:
            self._btn_login_quick.setText("Đăng nhập (Tuỳ chọn)")
        if hasattr(self, "_lbl_login_status"):
            self._lbl_login_status.setText(st.get("label", ""))

    def _open_threads_login_dialog(self) -> None:
        if self._login_running:
            Toast.show("Cửa sổ trình duyệt đăng nhập Threads đang được mở.", parent=self, variant="info")
            return

        profile_dir = self.settings.user_data_dir() / "threads_profile"
        st = get_threads_session_status(profile_dir)

        modal = Modal(self, title="Đăng Nhập Threads (Tuỳ Chọn)", width=600)

        # Live session status row + optional Logout button
        status_row = Stack(direction="horizontal", spacing=2, align="center")
        status_badge = Badge(
            "Đã đăng nhập" if st["logged_in"] else "Chưa đăng nhập",
            variant="success" if st["logged_in"] else "neutral",
        )
        status_text = Text(st["label"], color="text-secondary", wrap=True)
        btn_logout = Button("Xoá phiên", size="small", variant="danger", icon="trash")
        btn_logout.setVisible(bool(st["logged_in"]))
        status_row.add(status_badge)
        status_row.add(status_text, 1)
        status_row.add(btn_logout)
        modal.body.addWidget(status_row)
        modal.body.addWidget(Divider())

        # 2-option selector: Paste Cookie vs Open Chrome/Edge
        mode_seg = SegmentedControl(
            options=[
                ("Dán Cookie Threads (Nhanh)", "cookie"),
                ("Mở Chrome / Edge Đăng Nhập", "browser"),
            ],
            value="cookie",
        )
        modal.body.addWidget(mode_seg)

        pages = QStackedWidget()

        # Page 0: Paste Cookie Threads
        cookie_page = QWidget()
        c_col = QVBoxLayout(cookie_page)
        c_col.setContentsMargins(0, 6, 0, 0)
        c_col.setSpacing(8)

        cookie_header = Stack(direction="horizontal", spacing=2, align="center")
        cookie_header.add(
            Text(
                "Hỗ trợ chuỗi Cookie (sessionid=...; ds_user_id=...; csrftoken=...), JSON từ Cookie-Editor / J2TEAM, hoặc Netscape cookies.txt.",
                color="text-secondary",
                wrap=True,
            ),
            1,
        )
        btn_paste_clip = Button("Dán Clipboard", size="small", variant="outline", icon="copy")
        cookie_header.add(btn_paste_clip)
        c_col.addWidget(cookie_header)

        cookie_area = TextArea(
            placeholder=(
                "Dán Cookie Threads vào đây...\n"
                "Ví dụ 1: sessionid=123456%3Axxxx; ds_user_id=123456; csrftoken=yyyy; mid=zzzz\n"
                'Ví dụ 2: [{"name": "sessionid", "value": "...", "domain": ".threads.com"}, ...]'
            ),
            rows=6,
        )
        c_col.addWidget(cookie_area)
        c_col.addWidget(
            Text(
                "💡 Ưu điểm: Cào được bài & bình luận cần đăng nhập siêu nhanh qua HTTP/Playwright mà không cần mở cửa sổ Chrome.",
                color="text-secondary",
                wrap=True,
            )
        )
        pages.addWidget(cookie_page)

        # Page 1: Open Chrome / Edge Browser
        browser_page = QWidget()
        b_col = QVBoxLayout(browser_page)
        b_col.setContentsMargins(0, 10, 0, 6)
        b_col.setSpacing(10)
        b_col.addWidget(
            Text(
                "Mở cửa sổ trình duyệt Chrome / Edge / Chromium truy cập thẳng https://www.threads.com/login.\n\n"
                "• Đăng nhập tài khoản Threads/Instagram như bình thường (hỗ trợ cả 2FA).\n"
                "• Đăng nhập xong hãy đóng cửa sổ trình duyệt để phần mềm tự động lưu phiên vào user_data/threads_profile.",
                color="text-secondary",
                wrap=True,
            )
        )
        b_col.addStretch(1)
        pages.addWidget(browser_page)

        modal.body.addWidget(pages)

        btn_cancel = Button("Đóng", variant="ghost")
        btn_primary = Button("Lưu Cookie Threads", variant="primary", icon="check")
        modal.add_action(btn_cancel)
        modal.add_action(btn_primary)

        launch_browser = {"go": False}

        def _sync_tab(val: Any) -> None:
            is_cookie = str(val) != "browser"
            pages.setCurrentIndex(0 if is_cookie else 1)
            if is_cookie:
                btn_primary.setText("Lưu Cookie Threads")
            else:
                btn_primary.setText("Mở Trình Duyệt Đăng Nhập")

        mode_seg.value_changed.connect(_sync_tab)

        def _paste_clip() -> None:
            clip = QApplication.clipboard()
            txt = clip.text().strip() if clip else ""
            if not txt:
                Toast.show("Clipboard đang trống.", parent=self, variant="warning")
                return
            cookie_area.set_text(txt)

        btn_paste_clip.clicked.connect(_paste_clip)

        def _do_logout() -> None:
            clear_threads_login_session(profile_dir)
            self._refresh_login_status_ui()
            new_st = get_threads_session_status(profile_dir)
            status_badge.setText("Chưa đăng nhập")
            status_text.setText(new_st["label"])
            btn_logout.setVisible(False)
            Toast.show("Đã xoá cookie và phiên đăng nhập Threads.", parent=self, variant="info")

        btn_logout.clicked.connect(_do_logout)
        btn_cancel.clicked.connect(modal.reject)

        def _on_primary() -> None:
            if pages.currentIndex() == 0:
                raw_cookie = cookie_area.text().strip()
                if not raw_cookie:
                    Toast.show("Hãy dán Cookie Threads trước khi bấm Lưu.", parent=self, variant="warning")
                    return
                try:
                    info = save_pasted_threads_cookies(profile_dir, raw_cookie)
                except ValueError as exc:
                    Toast.show(str(exc), parent=self, variant="error")
                    return
                self._refresh_login_status_ui()
                modal.accept()
                if info["has_sessionid"]:
                    Toast.show(
                        f"Đã lưu {info['count']} cookie Threads (có sessionid) thành công!",
                        parent=self,
                        variant="success",
                    )
                else:
                    Toast.show(
                        f"Đã lưu {info['count']} cookie, nhưng chưa thấy `sessionid` — nếu bài bị khoá hãy copy đủ cookie gồm `sessionid`.",
                        parent=self,
                        variant="warning",
                        duration=6000,
                    )
            else:
                launch_browser["go"] = True
                modal.accept()

        btn_primary.clicked.connect(_on_primary)

        if modal.exec() and launch_browser["go"]:
            self._start_threads_login()

    def _start_threads_login(self) -> None:
        if self._login_running:
            Toast.show("Cửa sổ đăng nhập Threads đang được mở.", parent=self, variant="info")
            return
        self._login_running = True
        self._btn_login_quick.setEnabled(False)
        self._btn_login_threads.setEnabled(False)
        profile_dir = self.settings.user_data_dir() / "threads_profile"
        Toast.show(
            "Đang mở trình duyệt đăng nhập Threads. Đăng nhập xong hãy đóng cửa sổ trình duyệt để lưu phiên.",
            parent=self,
            variant="info",
            duration=5500,
        )

        def _run() -> None:
            try:
                open_threads_login_session(profile_dir)
                check_fn = getattr(_threads_scraper, "has_browser_login_session", None) or getattr(
                    _threads_scraper, "has_valid_login_session", None
                )
                if callable(check_fn):
                    if bool(check_fn(profile_dir)):
                        self._bridge.login_done.emit(True, "Đã lưu phiên đăng nhập Chrome/Edge Threads thành công!")
                    else:
                        self._bridge.login_done.emit(
                            False,
                            "Chưa phát hiện phiên đăng nhập Threads hợp lệ (hãy đăng nhập xong trước khi đóng trình duyệt).",
                        )
                else:
                    self._bridge.login_done.emit(True, "Đã lưu phiên đăng nhập Threads thành công!")
            except Exception as exc:
                logger.error("Lỗi mở trình duyệt đăng nhập: %s", exc)
                self._bridge.login_done.emit(False, f"Lỗi mở trình duyệt đăng nhập: {exc}")

        self._ui_pool.submit(_run)

    def _on_login_done(self, ok: bool, msg: str) -> None:
        self._login_running = False
        self._btn_login_quick.setEnabled(True)
        self._btn_login_threads.setEnabled(True)
        self._refresh_login_status_ui()
        variant = "success" if ok else ("error" if msg.startswith("Lỗi") else "warning")
        Toast.show(msg, parent=self, variant=variant)

    def _open_output_root(self) -> None:
        out = self.settings.resolved_output_root()
        if sys.platform == "win32":
            os.startfile(str(out))  # noqa: S606
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(out)))

    # ------------------------------------------------------------------
    # OTA Auto-Update Flow & Interactive Modal
    # ------------------------------------------------------------------

    def _ota_manifest_url(self) -> str:
        raw = self._ota_manifest_input.text().strip() if hasattr(self, "_ota_manifest_input") else ""
        if not raw:
            raw = str(getattr(self.settings, "ota_manifest_url", "") or "").strip()
        return raw or DEFAULT_OTA_MANIFEST_URL

    @staticmethod
    def _extract_ota_result_info(result: Any) -> dict[str, Any]:
        release = getattr(result, "release", None)
        has_update = bool(getattr(result, "has_update", False))
        current_ver = str(getattr(result, "current_version", "") or __version__).lstrip("vV")
        latest_ver = str(
            getattr(release, "version", "") or getattr(result, "latest_version", "") or ""
        ).lstrip("vV")
        error = str(getattr(result, "error", "") or "").strip()
        message = str(getattr(result, "message", "") or "").strip()
        package_kind = str(
            getattr(result, "package_kind", "") or ("ota" if is_frozen_app() else "source")
        ).strip().lower()
        download_url = str(getattr(result, "download_url", "") or "").strip()

        package_size = 0
        for attr in ("download_size_bytes", "package_size", "download_size", "size_bytes", "expected_size"):
            val = getattr(result, attr, 0)
            if val:
                try:
                    package_size = int(val)
                    break
                except (TypeError, ValueError):
                    pass
        if not package_size and release is not None:
            size_attrs = (
                ("ota_size_bytes", "patch_size", "size_bytes", "download_size")
                if package_kind in ("ota", "patch")
                else ("full_size_bytes", "full_size", "size_bytes", "download_size")
            )
            for attr in size_attrs:
                val = getattr(release, attr, 0)
                if val:
                    try:
                        package_size = int(val)
                        break
                    except (TypeError, ValueError):
                        pass

        raw_changelog = getattr(release, "changelog", None) if release is not None else None
        changelog_lines: list[str] = []
        if isinstance(raw_changelog, (list, tuple)):
            for item in raw_changelog:
                s = str(item).strip()
                if s:
                    changelog_lines.append(f"• {s.lstrip('•-* ').strip()}")
        elif isinstance(raw_changelog, str) and raw_changelog.strip():
            for ln in raw_changelog.strip().splitlines():
                s = ln.strip()
                if s:
                    changelog_lines.append(s if s.startswith(("•", "-", "*")) else f"• {s}")

        published_at = ""
        if release is not None:
            published_at = str(
                getattr(release, "published_at", "") or getattr(release, "release_date", "") or ""
            ).strip()

        return {
            "release": release,
            "has_update": has_update,
            "current_ver": current_ver,
            "latest_ver": latest_ver,
            "error": error,
            "message": message,
            "package_kind": package_kind,
            "package_size": package_size,
            "download_url": download_url,
            "changelog_lines": changelog_lines,
            "published_at": published_at,
        }

    def _show_post_update_notice(self) -> None:
        if self._closing:
            return
        try:
            marker = consume_just_updated_marker()
        except Exception as exc:
            logger.debug("Không đọc được trạng thái sau cập nhật OTA: %s", exc)
            return
        if not marker:
            return

        if isinstance(marker, dict):
            ok = bool(marker.get("ok", True))
            ver = str(
                marker.get("version")
                or marker.get("new_version")
                or marker.get("target_version")
                or __version__
            ).lstrip("vV")
            detail = str(marker.get("message") or marker.get("error") or marker.get("reason") or "").strip()
        else:
            ok = bool(getattr(marker, "ok", True))
            ver = str(
                getattr(marker, "version", None)
                or getattr(marker, "new_version", None)
                or getattr(marker, "target_version", None)
                or __version__
            ).lstrip("vV")
            detail = str(
                getattr(marker, "message", None)
                or getattr(marker, "error", None)
                or getattr(marker, "reason", None)
                or ""
            ).strip()

        if ok:
            msg = f"Đã cập nhật thành công lên Threads Studio Pro v{ver}!"
            logger.info(msg)
            Toast.show(msg, parent=self, variant="success", duration=6000)
        else:
            suffix = f" ({detail})" if detail else ""
            msg = (
                f"Cập nhật lên v{ver} không thành công — phần mềm đã tự động khôi phục (rollback) "
                f"về bản v{__version__} an toàn{suffix}."
            )
            logger.warning(msg)
            Toast.show(msg, parent=self, variant="warning", duration=7500)

    def _update_ota_entrypoints(self, result: Any) -> None:
        info = self._extract_ota_result_info(result)
        has_update = info["has_update"]
        latest_ver = info["latest_ver"]
        error = info["error"]

        if has_update and latest_ver:
            self._btn_check_update.setText(f"Bản mới v{latest_ver} ⬆")
            if hasattr(self._btn_check_update, "set_variant"):
                self._btn_check_update.set_variant("primary")
            if hasattr(self._btn_check_update, "set_icon"):
                self._btn_check_update.set_icon("download")
            if hasattr(self, "_lbl_ota_status"):
                self._lbl_ota_status.setText(
                    f"Phát hiện bản cập nhật mới v{latest_ver}! Bấm 'Kiểm tra cập nhật ngay' để xem thay đổi và cài đặt."
                )
        else:
            self._btn_check_update.setText(f"v{__version__} · Cập nhật")
            if hasattr(self._btn_check_update, "set_variant"):
                self._btn_check_update.set_variant("ghost")
            if hasattr(self._btn_check_update, "set_icon"):
                self._btn_check_update.set_icon("refresh")
            if hasattr(self, "_lbl_ota_status"):
                if error:
                    self._lbl_ota_status.setText(f"Không kiểm tra được cập nhật: {error}")
                else:
                    self._lbl_ota_status.setText(f"Bạn đang dùng phiên bản mới nhất (v{__version__}).")

    def _start_ota_check(self, *, silent: bool = False) -> None:
        if self._closing or self._ota_checking or self._ota_downloading:
            return
        manifest_url = self._ota_manifest_url()
        self._ota_checking = True
        self._latest_update_manifest_url = manifest_url
        if not silent and hasattr(self, "_btn_settings_check_update"):
            self._btn_settings_check_update.set_loading(True)
        if hasattr(self, "_lbl_ota_status"):
            self._lbl_ota_status.setText("Đang kiểm tra bản cập nhật mới...")
        self._sync_ota_modal_ui()

        def _worker() -> None:
            try:
                res = check_for_update(
                    manifest_url=manifest_url,
                    current_version=__version__,
                )
            except Exception as exc:
                res = UpdateCheckResult(
                    current_version=__version__,
                    has_update=False,
                    release=None,
                    package_kind="ota" if is_frozen_app() else "source",
                    error=str(exc),
                )
            if not self._closing:
                self._bridge.ota_check_done.emit(res, silent)

        try:
            self._ui_pool.submit(_worker)
        except RuntimeError:
            self._ota_checking = False
            if hasattr(self, "_btn_settings_check_update"):
                self._btn_settings_check_update.set_loading(False)

    def _on_ota_check_done(self, result: Any, silent: bool) -> None:
        self._ota_checking = False
        if hasattr(self, "_btn_settings_check_update"):
            self._btn_settings_check_update.set_loading(False)
        if self._closing:
            return

        self._latest_update_result = result
        self._update_ota_entrypoints(result)
        self._sync_ota_modal_ui()

        info = self._extract_ota_result_info(result)
        has_update = info["has_update"]
        latest_ver = info["latest_ver"]
        error = info["error"]

        if has_update and latest_ver:
            logger.info("Phát hiện bản cập nhật OTA mới: v%s (hiện tại v%s)", latest_ver, __version__)
            if silent and not self._ota_modal_refs:
                Toast.show(
                    f"Đã có bản mới Threads Studio Pro v{latest_ver}! Bấm 'Bản mới v{latest_ver} ⬆' trên thanh công cụ để nâng cấp.",
                    parent=self,
                    variant="info",
                    duration=6000,
                )
        elif error:
            if silent:
                logger.debug("Kiểm tra cập nhật nền chưa thành công: %s", error)
            else:
                logger.warning("Kiểm tra cập nhật OTA thất bại: %s", error)
                if not self._ota_modal_refs:
                    Toast.show(f"Không kiểm tra được cập nhật: {error}", parent=self, variant="warning")
        else:
            logger.info("Threads Studio Pro đang ở phiên bản mới nhất (v%s).", __version__)
            if not silent and not self._ota_modal_refs:
                Toast.show(f"Bạn đang dùng phiên bản mới nhất (v{__version__}).", parent=self, variant="success")

    def _open_ota_update_modal(self, *, auto_check: bool = True) -> None:
        existing = self._ota_modal_refs.get("modal")
        if existing is not None:
            try:
                existing.raise_()
                existing.activateWindow()
                return
            except RuntimeError:
                self._ota_modal_refs.clear()

        modal = Modal(self, title="Cập Nhật Phần Mềm (OTA)", width=600)

        # Top row: version comparison + package kind badge
        ver_row = Stack(direction="horizontal", spacing=2, align="center")
        lbl_version = Text(f"Phiên bản hiện tại: v{__version__}", style="heading-4")
        pkg_badge = Badge("Đang kiểm tra...", variant="info")
        ver_row.add(lbl_version, 1)
        ver_row.add(pkg_badge)
        modal.body.addWidget(ver_row)
        modal.body.addWidget(Divider())

        # Changelog / status area
        changelog_area = TextArea(
            text="Đang chuẩn bị kiểm tra phiên bản mới...",
            read_only=True,
            rows=6,
        )
        modal.body.addWidget(FormField("Chi tiết phiên bản & Thay đổi (Changelog)", changelog_area))

        # Safety reassurance note
        modal.body.addWidget(
            Text(
                "🔒 An toàn 100%: Giữ nguyên Cookie Threads, Gemini API Key, Preset, Cài đặt và toàn bộ video MP4 trong thư mục output.",
                color="text-secondary",
                wrap=True,
            )
        )

        # Live download progress widgets (hidden until downloading)
        progress_bar = ProgressBar(value=0, show_label=True, thickness=8)
        progress_bar.setVisible(False)
        lbl_progress_detail = Text("", color="text-secondary", wrap=True)
        lbl_progress_detail.setVisible(False)
        modal.body.addWidget(progress_bar)
        modal.body.addWidget(lbl_progress_detail)

        # Footer action buttons
        btn_close = Button("Đóng", variant="ghost")
        btn_recheck = Button("Kiểm tra lại", variant="outline", icon="refresh")
        btn_install = Button("Cập nhật ngay", variant="primary", icon="check")
        btn_install.setEnabled(False)
        modal.add_action(btn_close)
        modal.add_action(btn_recheck)
        modal.add_action(btn_install)

        self._ota_modal_refs = {
            "modal": modal,
            "lbl_version": lbl_version,
            "pkg_badge": pkg_badge,
            "changelog_area": changelog_area,
            "progress_bar": progress_bar,
            "lbl_progress_detail": lbl_progress_detail,
            "btn_close": btn_close,
            "btn_recheck": btn_recheck,
            "btn_install": btn_install,
            "closing_for_swap": False,
        }

        def _on_close_clicked() -> None:
            if self._ota_downloading:
                if self._ota_cancel_event is not None:
                    self._ota_cancel_event.set()
                try:
                    btn_close.setEnabled(False)
                    btn_close.setText("Đang huỷ...")
                    lbl_progress_detail.setVisible(True)
                    lbl_progress_detail.setText("Đang huỷ tiến trình tải bản cập nhật...")
                except RuntimeError:
                    pass
                return
            modal.reject()

        def _on_modal_closed() -> None:
            if self._ota_downloading and not self._ota_modal_refs.get("closing_for_swap"):
                if self._ota_cancel_event is not None:
                    self._ota_cancel_event.set()
            self._ota_modal_refs.clear()

        btn_close.clicked.connect(_on_close_clicked)
        btn_recheck.clicked.connect(lambda: self._start_ota_check(silent=False))
        btn_install.clicked.connect(self._start_ota_install)
        modal.closed.connect(_on_modal_closed)

        self._sync_ota_modal_ui()

        current_manifest = self._ota_manifest_url()
        cached = self._latest_update_result
        cached_info = self._extract_ota_result_info(cached) if cached is not None else None
        needs_fresh_check = (
            auto_check
            and not self._ota_checking
            and not self._ota_downloading
            and (
                cached is None
                or self._latest_update_manifest_url != current_manifest
                or not (cached_info and cached_info["has_update"] and not cached_info["error"])
            )
        )
        if needs_fresh_check:
            QtCore.QTimer.singleShot(50, lambda: self._start_ota_check(silent=False))

        try:
            modal.exec()
        finally:
            self._ota_modal_refs.clear()

    def _sync_ota_modal_ui(self) -> None:
        refs = self._ota_modal_refs
        if not refs:
            return
        try:
            lbl_version: Text = refs["lbl_version"]
            pkg_badge: Badge = refs["pkg_badge"]
            changelog_area: TextArea = refs["changelog_area"]
            progress_bar: ProgressBar = refs["progress_bar"]
            lbl_progress_detail: Text = refs["lbl_progress_detail"]
            btn_close: Button = refs["btn_close"]
            btn_recheck: Button = refs["btn_recheck"]
            btn_install: Button = refs["btn_install"]

            if self._ota_checking:
                lbl_version.setText(f"v{__version__} · Đang kiểm tra bản mới...")
                pkg_badge.setText("Đang kiểm tra...")
                pkg_badge.set_variant("info")
                changelog_area.set_text(
                    "Đang kết nối tới máy chủ phát hành để kiểm tra phiên bản Threads Studio Pro mới nhất..."
                )
                btn_recheck.set_loading(True)
                btn_recheck.setEnabled(False)
                btn_install.setEnabled(False)
                btn_install.set_loading(False)
                btn_close.setText("Đóng")
                btn_close.setEnabled(True)
                return

            btn_recheck.set_loading(False)
            result = self._latest_update_result
            if result is None:
                lbl_version.setText(f"Phiên bản hiện tại: v{__version__}")
                pkg_badge.setText("Chưa kiểm tra")
                pkg_badge.set_variant("neutral")
                changelog_area.set_text("Bấm 'Kiểm tra lại' để kiểm tra bản cập nhật mới nhất.")
                btn_recheck.setEnabled(not self._ota_downloading)
                btn_install.setEnabled(False)
                btn_install.set_loading(False)
                btn_close.setText("Đóng")
                btn_close.setEnabled(True)
                return

            info = self._extract_ota_result_info(result)
            has_update = info["has_update"]
            latest_ver = info["latest_ver"]
            error = info["error"]
            pkg_kind = info["package_kind"]
            pkg_size = info["package_size"]
            changelog_lines = info["changelog_lines"]
            published_at = info["published_at"]

            if error:
                lbl_version.setText(f"v{__version__} · Không thể kiểm tra cập nhật")
                pkg_badge.setText("Lỗi kết nối")
                pkg_badge.set_variant("warning")
                changelog_area.set_text(
                    f"Không thể kết nối máy chủ cập nhật OTA.\n"
                    f"Chi tiết: {error}\n\n"
                    "Hãy kiểm tra kết nối Internet hoặc đường dẫn Link Manifest OTA trong trang Cài Đặt."
                )
            elif has_update and latest_ver:
                lbl_version.setText(f"v{__version__} → v{latest_ver}")
                if not is_frozen_app() or pkg_kind in ("git", "source"):
                    pkg_badge.setText("Cập nhật Git (.venv)")
                    pkg_badge.set_variant("info")
                elif pkg_kind in ("ota", "patch"):
                    size_str = f" ~{format_bytes(pkg_size)}" if pkg_size > 0 else ""
                    pkg_badge.setText(f"Gói Patch nhẹ{size_str}")
                    pkg_badge.set_variant("success")
                else:
                    size_str = f" (~{format_bytes(pkg_size)})" if pkg_size > 0 else ""
                    pkg_badge.setText(f"Gói Full{size_str}")
                    pkg_badge.set_variant("info")

                header = f"Có gì mới ở phiên bản v{latest_ver}" + (f" ({published_at})" if published_at else "") + ":\n\n"
                body_lines = changelog_lines or ["• Cải thiện hiệu năng, độ ổn định và tính năng mới."]
                changelog_area.set_text(header + "\n".join(body_lines))
            else:
                lbl_version.setText(f"v{__version__} · Đang dùng bản mới nhất")
                pkg_badge.setText("Bản mới nhất")
                pkg_badge.set_variant("success")
                if changelog_lines:
                    changelog_area.set_text(
                        f"Bạn đang dùng phiên bản mới nhất (v{__version__}).\n\n"
                        f"Ghi chú phiên bản hiện tại:\n" + "\n".join(changelog_lines)
                    )
                else:
                    changelog_area.set_text(
                        f"Bạn đang dùng phiên bản mới nhất (v{__version__}). Chưa có bản cập nhật mới nào."
                    )

            if self._ota_downloading:
                progress_bar.setVisible(True)
                lbl_progress_detail.setVisible(True)
                btn_recheck.setEnabled(False)
                btn_install.setEnabled(False)
                btn_install.set_loading(True)
                btn_close.setText("Huỷ tải")
                btn_close.setEnabled(not (self._ota_cancel_event is not None and self._ota_cancel_event.is_set()))
            else:
                btn_recheck.setEnabled(True)
                btn_install.set_loading(False)
                btn_install.setEnabled(bool(has_update and not error))
                btn_close.setText("Đóng")
                btn_close.setEnabled(True)
        except RuntimeError:
            self._ota_modal_refs.clear()

    def _start_ota_install(self) -> None:
        if self._ota_downloading or self._ota_checking:
            return
        if self.pipeline.active_count() > 0:
            Toast.show(
                "Đang có video trong hàng đợi đang xuất — vui lòng chờ xong hoặc bấm 'Dừng Lô' trước khi cập nhật!",
                parent=self,
                variant="warning",
                duration=5500,
            )
            return

        result = self._latest_update_result
        info = self._extract_ota_result_info(result) if result is not None else None
        if result is None or not info or not info["has_update"]:
            Toast.show("Chưa có bản cập nhật mới để cài đặt.", parent=self, variant="info")
            return
        if is_frozen_app() and not info["download_url"]:
            Toast.show(
                "Bản phát hành mới chưa đính kèm tệp .zip để tải tự động — hãy kiểm tra trang Releases.",
                parent=self,
                variant="warning",
                duration=6000,
            )
            return

        cancel_ev = threading.Event()
        self._ota_cancel_event = cancel_ev
        self._ota_downloading = True
        self._sync_ota_modal_ui()

        refs = self._ota_modal_refs
        if refs:
            try:
                pb: ProgressBar = refs["progress_bar"]
                lbl: Text = refs["lbl_progress_detail"]
                pb.setVisible(True)
                lbl.setVisible(True)
                if is_frozen_app():
                    pb.set_indeterminate(False)
                    pb.set_value(0)
                    lbl.setText("Đang kết nối máy chủ để tải gói cập nhật...")
                else:
                    pb.set_indeterminate(True)
                    lbl.setText("Đang kéo mã nguồn mới từ Git (.venv) và kiểm tra phụ thuộc...")
                refs["modal"].adjustSize()
            except RuntimeError:
                self._ota_modal_refs.clear()

        if is_frozen_app():
            def _frozen_worker() -> None:
                last_emit = [0.0]

                def _on_prog(downloaded: int, total: int = 0, speed_bps: float = 0.0) -> None:
                    now = time.monotonic()
                    done = total > 0 and downloaded >= total
                    if not done and (now - last_emit[0]) < 0.075:
                        return
                    last_emit[0] = now
                    dl_i = max(0, min(int(downloaded), 2_000_000_000))
                    tot_i = max(0, min(int(total), 2_000_000_000))
                    if not self._closing:
                        self._bridge.ota_download_progress.emit(dl_i, tot_i, float(speed_bps or 0.0))

                try:
                    extracted = download_and_stage_update(
                        result,
                        on_progress=_on_prog,
                        cancel_event=cancel_ev,
                    )
                    if cancel_ev.is_set():
                        if not self._closing:
                            self._bridge.ota_download_failed.emit("Đã huỷ tải bản cập nhật.")
                        return
                    extracted_path = Path(extracted) if not isinstance(extracted, Path) else extracted
                    if not self._closing:
                        self._bridge.ota_download_done.emit(result, extracted_path)
                except Exception as exc:
                    if not self._closing:
                        self._bridge.ota_download_failed.emit(str(exc))

            self._ui_pool.submit(_frozen_worker)
        else:
            def _source_worker() -> None:
                try:
                    ok, msg = apply_source_git_update(cancel_event=cancel_ev)
                    if not self._closing:
                        self._bridge.ota_source_done.emit(bool(ok), str(msg))
                except Exception as exc:
                    if not self._closing:
                        self._bridge.ota_source_done.emit(False, str(exc))

            self._ui_pool.submit(_source_worker)

    def _on_ota_download_progress(self, downloaded: int, total: int, speed_bps: float) -> None:
        refs = self._ota_modal_refs
        if not refs or not self._ota_downloading:
            return
        try:
            pb: ProgressBar = refs["progress_bar"]
            lbl: Text = refs["lbl_progress_detail"]
            pb.setVisible(True)
            lbl.setVisible(True)
            speed_str = f" · {format_bytes(int(speed_bps))}/s" if speed_bps > 0 else ""
            if total > 0:
                pb.set_indeterminate(False)
                pct = max(0.0, min(100.0, (downloaded / total) * 100.0))
                pb.set_value(pct)
                if downloaded >= total:
                    lbl.setText(
                        f"Đã tải xong {format_bytes(total)} — đang xác thực SHA-256 & giải nén gói cập nhật..."
                    )
                else:
                    lbl.setText(
                        f"Đang tải gói cập nhật: {format_bytes(downloaded)} / {format_bytes(total)}{speed_str}"
                    )
            else:
                pb.set_indeterminate(True)
                lbl.setText(f"Đang tải gói cập nhật: {format_bytes(downloaded)}{speed_str}")
        except RuntimeError:
            self._ota_modal_refs.clear()

    def _on_ota_download_done(self, result: Any, extracted_dir: Any) -> None:
        self._ota_downloading = False
        was_cancelled = self._ota_cancel_event is not None and self._ota_cancel_event.is_set()
        self._ota_cancel_event = None
        if self._closing or was_cancelled:
            self._sync_ota_modal_ui()
            return

        info = self._extract_ota_result_info(result)
        new_version = info["latest_ver"] or getattr(getattr(result, "release", None), "version", "")
        pkg_kind = getattr(result, "package_kind", None) or info["package_kind"] or "ota"
        extracted_path = Path(extracted_dir) if not isinstance(extracted_dir, Path) else extracted_dir

        try:
            launch_windows_ota_swap(
                extracted_path,
                package_kind=pkg_kind,
                new_version=new_version,
            )
        except Exception as exc:
            logger.error("Không thể khởi chạy tiến trình thay thế OTA: %s", exc)
            Toast.show(f"Không thể hoàn tất cài đặt cập nhật: {exc}", parent=self, variant="error", duration=6500)
            refs = self._ota_modal_refs
            if refs:
                try:
                    refs["progress_bar"].set_indeterminate(False)
                    refs["progress_bar"].setVisible(False)
                    refs["lbl_progress_detail"].setVisible(True)
                    refs["lbl_progress_detail"].setText(f"Lỗi khởi chạy cập nhật: {exc}")
                except RuntimeError:
                    self._ota_modal_refs.clear()
            self._sync_ota_modal_ui()
            return

        logger.info("Đã tải & xác thực SHA-256 cho v%s (%s) — khởi chạy hoán đổi OTA và mở lại app.", new_version, pkg_kind)
        Toast.show(
            "Đã tải & xác thực SHA-256 xong — đang cập nhật và tự mở lại app...",
            parent=self,
            variant="info",
            duration=4500,
        )
        refs = self._ota_modal_refs
        if refs:
            refs["closing_for_swap"] = True
            modal = refs.get("modal")
            self._ota_modal_refs.clear()
            if modal is not None:
                try:
                    modal.accept()
                except RuntimeError:
                    pass
        QtCore.QTimer.singleShot(250, self.close)

    def _on_ota_download_failed(self, err_msg: str) -> None:
        was_cancelled = self._ota_cancel_event is not None and self._ota_cancel_event.is_set()
        self._ota_downloading = False
        self._ota_cancel_event = None
        if self._closing:
            return

        low_err = err_msg.lower()
        is_cancel = was_cancelled or ("huỷ" in low_err) or ("hủy" in low_err) or ("cancel" in low_err)
        refs = self._ota_modal_refs
        if refs:
            try:
                refs["progress_bar"].set_indeterminate(False)
                refs["progress_bar"].set_value(0)
                refs["progress_bar"].setVisible(False)
                refs["lbl_progress_detail"].setVisible(True)
                refs["lbl_progress_detail"].setText(
                    "Đã huỷ tải bản cập nhật." if is_cancel else f"Lỗi tải cập nhật: {err_msg}"
                )
            except RuntimeError:
                self._ota_modal_refs.clear()

        if is_cancel:
            logger.info("Người dùng đã huỷ tải bản cập nhật OTA.")
            Toast.show("Đã huỷ tải bản cập nhật.", parent=self, variant="info")
        else:
            logger.error("Tải bản cập nhật OTA thất bại: %s", err_msg)
            Toast.show(f"Tải bản cập nhật thất bại: {err_msg}", parent=self, variant="error", duration=6000)

        self._sync_ota_modal_ui()

    def _on_ota_source_done(self, ok: bool, msg: str) -> None:
        was_cancelled = self._ota_cancel_event is not None and self._ota_cancel_event.is_set()
        self._ota_downloading = False
        self._ota_cancel_event = None
        if self._closing:
            return

        if ok:
            summary = msg.strip() or "Đã cập nhật mã nguồn từ Git thành công!"
            logger.info("Cập nhật OTA mã nguồn (.venv) thành công: %s", summary)
            try:
                relaunch_current_app()
            except Exception as exc:
                logger.warning("Không thể tự khởi động lại ứng dụng sau git pull: %s", exc)
                Toast.show(
                    f"{summary} Vui lòng đóng và mở lại ứng dụng thủ công.",
                    parent=self,
                    variant="warning",
                    duration=7000,
                )
                refs = self._ota_modal_refs
                if refs:
                    try:
                        refs["progress_bar"].set_indeterminate(False)
                        refs["progress_bar"].setVisible(False)
                        refs["lbl_progress_detail"].setVisible(True)
                        refs["lbl_progress_detail"].setText(f"{summary} (Hãy mở lại app thủ công)")
                        refs["modal"].adjustSize()
                    except RuntimeError:
                        self._ota_modal_refs.clear()
                self._sync_ota_modal_ui()
                return

            Toast.show(
                "Đã cập nhật mã nguồn thành công — đang tự khởi động lại ứng dụng...",
                parent=self,
                variant="success",
                duration=4500,
            )
            refs = self._ota_modal_refs
            if refs:
                refs["closing_for_swap"] = True
                modal = refs.get("modal")
                self._ota_modal_refs.clear()
                if modal is not None:
                    try:
                        modal.accept()
                    except RuntimeError:
                        pass
            QtCore.QTimer.singleShot(250, self.close)
        else:
            err_detail = msg.strip() or "Không thể cập nhật mã nguồn qua Git."
            low_err = err_detail.lower()
            is_cancel = was_cancelled or ("huỷ" in low_err) or ("hủy" in low_err) or ("cancel" in low_err)
            if is_cancel:
                logger.info("Người dùng đã huỷ cập nhật mã nguồn OTA.")
                Toast.show("Đã huỷ cập nhật mã nguồn.", parent=self, variant="info")
            else:
                logger.error("Cập nhật OTA mã nguồn (.venv) thất bại: %s", err_detail)
                Toast.show(f"Cập nhật mã nguồn thất bại: {err_detail}", parent=self, variant="error", duration=6500)
            refs = self._ota_modal_refs
            if refs:
                try:
                    refs["progress_bar"].set_indeterminate(False)
                    refs["progress_bar"].setVisible(False)
                    refs["lbl_progress_detail"].setVisible(True)
                    refs["lbl_progress_detail"].setText(
                        "Đã huỷ cập nhật mã nguồn." if is_cancel else f"Cập nhật Git thất bại: {err_detail}"
                    )
                    refs["modal"].adjustSize()
                except RuntimeError:
                    self._ota_modal_refs.clear()
            self._sync_ota_modal_ui()
