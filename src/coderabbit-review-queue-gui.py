#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import re
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QDateTime, QPointF, QProcess, QRectF, QSignalBlocker, QSize, QTimer, Qt, QUrl
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QDesktopServices,
    QIcon,
    QPainter,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QSplitter,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from queue_gui_common import (
    REPOSITORY_CACHE_FILE, SCRIPT, SELECTED_REPO_FILE, STATE_ROOT,
    STATUS_CACHE_MAX_AGE, app_icon, monitor_is_running, monitor_pid_files,
    process_is_running, status_belongs_to_repo,
)
from queue_gui_icons import RepoIconsMixin, icon_root, repo_key
from queue_gui_monitor_host import MONITOR_MIRROR_SUFFIXES, REMOTE_MIRROR_ROOT, MonitorHostMixin
from queue_gui_pr_images import PrImageTooltips
from queue_gui_repo_order import RepoOrderMixin, order_file, ordered_repos
from queue_gui_settings import SettingsMixin
from queue_gui_status import StatusMixin
from queue_gui_tray import ANIMATED_TRAY_STATES, TRAY_FRAME_MS, render_tray_icon


def task_can_delegate(item: QTreeWidgetItem, steering: bool) -> bool:
    return bool(item.data(0, Qt.UserRole + 2)) and (
        not bool(item.data(0, Qt.UserRole + 1))
        or (steering and bool(item.data(0, Qt.UserRole + 3)))
    )


class PaddedDelegate(QStyledItemDelegate):
    """Keeps columns sized to their content from touching the next column."""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        return QSize(size.width() + 12, size.height())


def fit_columns(
    tree: QTreeWidget, fitted: tuple[int, ...], stretch: int, widths: dict[int, int] | None = None
) -> None:
    """Size short columns to their content and give the rest to one column."""
    tree.setItemDelegate(PaddedDelegate(tree))
    header = tree.header()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(stretch, QHeaderView.Stretch)
    for column in fitted:
        header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
    for column, width in (widths or {}).items():
        header.resizeSection(column, width)


# Short tables need no count; longer ones may scroll rows out of view.
COUNT_BADGE_MIN_ROWS = 6


class CountBadge(QWidget):
    """A table's row count, shown once the table is long."""

    def __init__(self, tree: QTreeWidget) -> None:
        super().__init__()
        bold = self.font()
        bold.setBold(True)
        self.setFont(bold)
        self.count_text = ""
        # The model, unlike the tree, still answers while the tree is destroyed.
        self.model = tree.model()
        for signal in (self.model.rowsInserted, self.model.rowsRemoved, self.model.modelReset):
            signal.connect(self.update_count)
        self.update_count()

    def text(self) -> str:
        return self.count_text

    def update_count(self) -> None:
        count = self.model.rowCount()
        self.count_text = str(count)
        self.setToolTip(f"{count} rows")
        self.setVisible(count >= COUNT_BADGE_MIN_ROWS)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        metrics = self.fontMetrics()
        height = metrics.height()
        return QSize(max(height, metrics.tightBoundingRect(self.count_text).width() + 12), height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.palette().highlight())
        bounds = QRectF(self.rect())
        painter.drawRoundedRect(bounds, bounds.height() / 2, bounds.height() / 2)
        # Center the digits' ink: their advance width ends in empty space,
        # which would push them left of center.
        ink = self.fontMetrics().tightBoundingRect(self.count_text)
        painter.setPen(self.palette().highlightedText().color())
        painter.drawText(
            QPointF((bounds.width() - ink.width()) / 2 - ink.left(),
                    (bounds.height() - ink.height()) / 2 - ink.top()),
            self.count_text,
        )


def counted_label(text: str, tree: QTreeWidget) -> QHBoxLayout:
    """The table's title, with a badge for its row count once the table is long."""
    row = QHBoxLayout()
    row.addWidget(QLabel(text))
    row.addWidget(CountBadge(tree))
    row.addStretch()
    return row


def write_state(path: Path, lines: list[str]) -> None:
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("".join(f"{line}\n" for line in lines))
    os.replace(temporary, path)


def read_state(path: Path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except OSError:
        return []


def enable_column_menu(tree: QTreeWidget, name: str, stretch: int) -> None:
    """Right-clicking the header shows or hides columns. Hidden columns and the
    column order are saved by label, so they survive added or renamed columns."""
    header = tree.header()
    labels = [tree.headerItem().text(column) for column in range(tree.columnCount())]
    state_file = STATE_ROOT / f"hidden-columns-{name}"
    order_file = STATE_ROOT / f"column-order-{name}"

    def apply(hidden: set[str]) -> None:
        for column, label in enumerate(labels):
            header.setSectionHidden(column, label in hidden)
        # Without its stretching column, the last visible one fills the width.
        header.setStretchLastSection(header.isSectionHidden(stretch))

    def toggle(label: str, visible: bool) -> None:
        hidden = {labels[c] for c in range(len(labels)) if header.isSectionHidden(c)}
        hidden = hidden - {label} if visible else hidden | {label}
        apply(hidden)
        write_state(state_file, [label for label in labels if label in hidden])

    def show_menu(position) -> None:
        menu = QMenu(tree)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        visible_count = sum(not header.isSectionHidden(c) for c in range(len(labels)))
        for column, label in enumerate(labels):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(not header.isSectionHidden(column))
            # Keep at least one column visible.
            action.setEnabled(not (action.isChecked() and visible_count == 1))
            action.toggled.connect(lambda visible, label=label: toggle(label, visible))
        menu.popup(header.mapToGlobal(position))

    def save_order() -> None:
        write_state(order_file, [labels[header.logicalIndex(v)] for v in range(len(labels))])

    known = [label for label in read_state(order_file) if label in labels]
    for visual, label in enumerate(dict.fromkeys(known)):
        header.moveSection(header.visualIndex(labels.index(label)), visual)
    hidden = set(read_state(state_file)) & set(labels)
    apply(set() if hidden == set(labels) else hidden)
    header.setContextMenuPolicy(Qt.CustomContextMenu)
    header.customContextMenuRequested.connect(show_menu)
    header.sectionMoved.connect(save_order)


def forget_monitor(key: str) -> None:
    """A monitor stopped on purpose does not start again after a reboot."""
    (STATE_ROOT / f"{key}-monitor-wanted").unlink(missing_ok=True)


def rename_gui_state(old: str, new: str) -> None:
    """Point this window's own records for OLD at NEW; the CLI moved the rest."""
    def replace_lines(path: Path) -> None:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            return
        renamed = list(dict.fromkeys(new if line.strip().lower() == old.lower() else line for line in lines))
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text("".join(f"{line}\n" for line in renamed))
        os.replace(temporary, path)

    for path in (order_file(), REPOSITORY_CACHE_FILE, SELECTED_REPO_FILE):
        replace_lines(path)
    icon_settings = icon_root() / f"{repo_key(old)}.json"
    if icon_settings.is_file():
        os.replace(icon_settings, icon_root() / f"{repo_key(new)}.json")
    # The next poll of the monitor's device fills the new name's mirror.
    for suffix in MONITOR_MIRROR_SUFFIXES:
        (REMOTE_MIRROR_ROOT / f"{repo_key(old)}-{suffix}").unlink(missing_ok=True)


def connect_process(process: QProcess, finished: Callable[[int], None]) -> None:
    process.finished.connect(finished)

    # A program that fails to start never emits finished; report it as a
    # failure so the handler restores the controls it disabled.
    def failed_to_start(error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            finished(-1)

    process.errorOccurred.connect(failed_to_start)


class QueueWindow(SettingsMixin, StatusMixin, MonitorHostMixin, RepoIconsMixin, RepoOrderMixin, QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.base_window_title = "CodeRabbit Review Queue"
        self.setWindowTitle(self.base_window_title)
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        self.resize(
            min(1440, available.width()) if available else 1440,
            min(820, available.height()) if available else 820,
        )
        self.next_review_at: QDateTime | None = None
        self.has_queued_reviews = False
        self.active_reviews: list[tuple[str, str]] = []
        self.monitor_activity: tuple[str, str, str, int] | None = None
        self.status_process = QProcess(self)
        connect_process(self.status_process, self.status_finished)
        self.status_repo = ""
        self.displayed_repo = ""
        self.status_loading_repo = ""
        self.status_monitor_signature: tuple[int, int] | None = None
        self.status_completion_signature: tuple[int, int, int] | None = None
        self.status_failures = 0
        self.status_manual = False
        self.status_refresh_pending = False
        self.review_requests_signature: (
            tuple[
                str,
                tuple[int, int, int] | None,
                tuple[int, int, int] | None,
                tuple[int, int, int] | None,
            ]
            | None
        ) = None
        self.status_retry_timer = QTimer(self)
        self.status_retry_timer.setSingleShot(True)
        self.status_retry_timer.timeout.connect(self.retry_status)
        self.repo_process = QProcess(self)
        connect_process(self.repo_process, self.repos_finished)
        self.repo_validation_process = QProcess(self)
        connect_process(
            self.repo_validation_process, self.repository_validation_finished
        )
        self.pending_repository = ""
        self.rename_process = QProcess(self)
        connect_process(self.rename_process, self.rename_finished)
        self.rename_names = ("", "")
        self.delegate_process = QProcess(self)
        connect_process(self.delegate_process, self.delegate_finished)
        self.delegate_repo = ""
        self.delegate_pr = ""
        self.delegate_prs: list[str] = []
        self.starting_monitors: set[str] = set()
        self.init_monitor_host()
        # True after we have shown a future rate-limit countdown; used so the
        # availability ding fires on transition, not on startup already-open.
        self.waiting_for_review_window = False

        title_icon = QLabel()
        title_icon.setPixmap(app_icon().pixmap(32, 32))
        title = QLabel("CodeRabbit Review Queue")
        title.setObjectName("title")
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.setContentsMargins(0, 0, 0, 6)
        title_row.addWidget(title_icon, 0, Qt.AlignVCenter)
        title_row.addWidget(title, 1, Qt.AlignVCenter)

        repo_label = QLabel("Repository")
        self.repo_combo = QComboBox()
        self.repo_combo.setEditable(True)
        self.repo_combo.setInsertPolicy(QComboBox.NoInsert)
        self.repo_combo.setMinimumWidth(360)
        self.repo_combo.completer().setCaseSensitivity(Qt.CaseInsensitive)
        self.repo_combo.completer().setFilterMode(Qt.MatchContains)
        self.repo_combo.editTextChanged.connect(self.repository_text_changed)
        self.repo_combo.currentIndexChanged.connect(
            lambda _index: self.repo_changed(self.selected_repo())
        )
        self.repo_combo.lineEdit().editingFinished.connect(
            lambda: self.repo_changed(self.selected_repo())
        )
        self.repo_refresh_button = QPushButton(
            QIcon.fromTheme("folder-sync"),
            "Refresh repositories",
        )
        self.repo_refresh_button.clicked.connect(self.load_repos)

        self.init_repo_icons()
        self.init_repo_order()

        repo_row = QHBoxLayout()
        repo_row.addWidget(repo_label)
        repo_row.addWidget(self.repo_combo, 1)
        repo_row.addWidget(self.repo_icon_button)
        repo_row.addWidget(self.repo_order_button)
        repo_row.addWidget(self.repo_refresh_button)

        self.auto_delegate_label = QLabel("Auto-delegate unresolved feedback:")
        self.auto_delegate = QComboBox()
        self.auto_delegate.addItem("Disabled", "disabled")
        self.auto_delegate.addItem("Auto (Codex + Claude)", "auto")
        self.auto_delegate.addItem("Codex only", "codex")
        self.auto_delegate.addItem("Claude only", "claude")
        self.auto_delegate.setToolTip(
            "Per repository. A running matching task is never started again. "
            "Auto prefers an idle Codex match, then Claude."
        )
        self.auto_delegate.currentIndexChanged.connect(self.auto_delegate_changed)
        self.agent_host_button = QPushButton(
            QIcon.fromTheme("network-server"),
            "Agent host: Local",
        )
        self.agent_host_button.setToolTip(
            "Choose the computer where Codex or Claude tasks are running."
        )
        self.agent_host_button.clicked.connect(self.configure_agent_host)
        self.delegation_prompt_button = QPushButton(
            QIcon.fromTheme("document-edit"),
            "Delegation prompt…",
        )
        self.delegation_prompt_button.setToolTip(
            "Choose the prompt sent to Codex for this repository."
        )
        self.delegation_prompt_button.setEnabled(False)
        self.delegation_prompt_button.clicked.connect(
            self.configure_delegation_prompt
        )
        self.auto_merge_button = QPushButton(
            QIcon.fromTheme("configure"), "Configure approval actions…"
        )
        self.auto_merge_button.setToolTip(
            "Configure merging and Codex task archiving after a merge."
        )
        self.auto_merge_button.setEnabled(False)
        self.auto_merge_button.clicked.connect(self.configure_auto_merge)
        auto_delegate_row = QHBoxLayout()
        auto_delegate_row.addWidget(self.auto_delegate_label)
        auto_delegate_row.addWidget(self.auto_delegate, 1)
        auto_delegate_row.addWidget(self.agent_host_button)
        auto_delegate_row.addWidget(self.delegation_prompt_button)
        auto_delegate_row.addWidget(self.auto_merge_button)
        self.stop_when_empty = QCheckBox(
            "Stop monitor after the last queued review finishes"
        )
        self.stop_when_empty.setToolTip(
            "When disabled, an empty queue stays monitored for future PR updates."
        )
        self.stop_when_empty.toggled.connect(self.stop_when_empty_changed)
        self.ignore_drafts = QCheckBox("Ignore draft pull requests")
        self.ignore_drafts.setToolTip(
            "Per repository. When enabled, draft PRs are left out of the review queue."
        )
        self.ignore_drafts.setChecked(True)
        self.ignore_drafts.toggled.connect(self.ignore_drafts_changed)
        excluded_label = QLabel("Excluded &branches:")
        self.excluded_branches = QLineEdit()
        excluded_label.setBuddy(self.excluded_branches)
        self.excluded_branches.setPlaceholderText("e.g. weblate-translations")
        self.excluded_branches.setToolTip(
            "Per repository. Comma-separated head branch names. Open PRs whose "
            "head branch matches are left out of "
            "the review queue and unresolved-feedback list."
        )
        self.excluded_branches.editingFinished.connect(self.excluded_branches_changed)
        excluded_row = QHBoxLayout()
        excluded_row.setSpacing(12)
        excluded_row.addWidget(excluded_label)
        excluded_row.addWidget(self.excluded_branches, 1)
        authors_label = QLabel("Excluded &authors:")
        self.excluded_authors = QLineEdit()
        authors_label.setBuddy(self.excluded_authors)
        self.excluded_authors.setAccessibleName("Excluded authors")
        self.excluded_authors.setPlaceholderText("No authors excluded")
        self.excluded_authors.setToolTip(
            "Per repository. Comma-separated GitHub usernames. Defaults to pull "
            "and dependabot. Clear to include all authors. Changes apply to the "
            "review queue and unresolved-feedback list."
        )
        self.excluded_authors.editingFinished.connect(self.excluded_authors_changed)
        excluded_row.addWidget(authors_label)
        excluded_row.addWidget(self.excluded_authors, 1)
        titles_label = QLabel("Excluded &titles:")
        self.excluded_titles = QLineEdit()
        titles_label.setBuddy(self.excluded_titles)
        self.excluded_titles.setAccessibleName("Excluded titles")
        self.excluded_titles.setPlaceholderText("e.g. chore(deps)*, *[skip review]*")
        self.excluded_titles.setToolTip(
            "Per repository. Comma-separated title patterns, ignoring case. "
            "* matches any text and ? one character; without them the whole "
            "title must match. Matching PRs are left out of the review queue "
            "and unresolved-feedback list."
        )
        self.excluded_titles.editingFinished.connect(self.excluded_titles_changed)
        excluded_row.addWidget(titles_label)
        excluded_row.addWidget(self.excluded_titles, 1)
        self.notifications = QCheckBox("Show desktop notifications")
        self.notifications.setToolTip(
            "Per repository. When disabled, the monitor shows no desktop "
            "notifications. The review-available sound has its own setting."
        )
        self.notifications.setChecked(True)
        self.notifications.toggled.connect(self.notifications_changed)
        self.notify_sound = QCheckBox(
            "Play a sound when a new review becomes available"
        )
        self.notify_sound.setToolTip(
            "Per repository. Plays when the CodeRabbit rate-limit window opens "
            "(a new review can start), not when a review finishes."
        )
        self.notify_sound.setChecked(True)
        self.notify_sound.toggled.connect(self.notify_sound_changed)
        self.notify_sound_button = QPushButton(
            QIcon.fromTheme("audio-volume-high"), "Configure sound…"
        )
        self.notify_sound_button.setEnabled(False)
        self.notify_sound_button.clicked.connect(self.configure_notify_sound)
        monitor_options_row = QHBoxLayout()
        monitor_options_row.setSpacing(12)
        monitor_options_row.addWidget(self.stop_when_empty)
        monitor_options_row.addWidget(self.ignore_drafts)
        monitor_options_row.addWidget(self.notifications)
        monitor_options_row.addWidget(self.notify_sound)
        monitor_options_row.addStretch()
        monitor_options_row.addWidget(self.notify_sound_button)
        self.new_items_at_top = QCheckBox("Add new queue items at the top")
        self.new_items_at_top.setToolTip(
            "Per repository. When disabled, newly discovered PRs are appended at the bottom."
        )
        self.new_items_at_top.setChecked(True)
        self.new_items_at_top.toggled.connect(self.new_items_at_top_changed)
        self.requeued_items_at_top = QCheckBox("Requeue reviewed PRs at the top")
        self.requeued_items_at_top.setToolTip(
            "Per repository. Controls where a PR returns after its review; "
            "newly discovered PRs use the setting beside it."
        )
        self.requeued_items_at_top.setChecked(True)
        self.requeued_items_at_top.toggled.connect(
            self.requeued_items_at_top_changed
        )
        self.wait_for_other_bots = QCheckBox("Wait for other review bots")
        self.wait_for_other_bots.setToolTip(
            "Per repository. Asks CodeRabbit only after other review bots have "
            "finished the head and every other reviewer's thread is resolved."
        )
        self.wait_for_other_bots.toggled.connect(self.wait_for_other_bots_changed)
        queue_placement_row = QHBoxLayout()
        queue_placement_row.setSpacing(12)
        queue_placement_row.addWidget(self.new_items_at_top)
        queue_placement_row.addWidget(self.requeued_items_at_top)
        queue_placement_row.addWidget(self.wait_for_other_bots)
        queue_placement_row.addStretch()

        self.monitor_label = QLabel()
        self.timer_label = QLabel("Next review: —")
        # Rarely needed (after a plan change, for example), so it lives in the
        # countdown's context menu instead of a button.
        self.can_check_quota = False
        self.can_cancel_quota_check = False
        # (repo, monitor activity, deadline) of a check or cancel the monitor has not picked up yet.
        self.quota_request = None
        self.timer_label.setContextMenuPolicy(Qt.CustomContextMenu)
        self.timer_label.customContextMenuRequested.connect(self.show_countdown_menu)

        self.monitor_button = QPushButton(
            QIcon.fromTheme("media-playback-start"),
            "Start monitor",
        )
        self.refresh_button = QPushButton(
            QIcon.fromTheme("view-refresh"),
            "Refresh",
        )
        self.monitor_button.clicked.connect(self.toggle_monitor)
        self.move_monitor_button = QPushButton(
            QIcon.fromTheme("network-server"),
            "Move monitor…",
        )
        self.move_monitor_button.setToolTip(
            "Run this repository's monitor on another device over SSH, or bring it back"
        )
        self.move_monitor_button.clicked.connect(self.move_monitor)
        self.devices_button = QPushButton(QIcon.fromTheme("computer"), "Devices…")
        self.devices_button.setToolTip("Choose the SSH hosts that have the queue installed")
        self.devices_button.clicked.connect(self.configure_devices)
        self.sync_button = QPushButton(QIcon.fromTheme("folder-sync"), "Sync settings…")
        self.sync_button.setToolTip("Copy repository settings between this device and another one")
        self.sync_button.clicked.connect(self.sync_settings)
        self.refresh_button.clicked.connect(lambda: self.refresh(manual=True))

        header_buttons = QHBoxLayout()
        # Spaced like the " · " inside the timer text that follows.
        status_line = QHBoxLayout()
        status_line.setSpacing(0)
        status_line.addWidget(self.monitor_label)
        status_line.addWidget(QLabel(" · "))
        status_line.addWidget(self.timer_label)
        header_buttons.addLayout(status_line)
        header_buttons.addStretch()
        header_buttons.addWidget(self.devices_button)
        header_buttons.addWidget(self.sync_button)
        header_buttons.addWidget(self.move_monitor_button)
        header_buttons.addWidget(self.monitor_button)
        header_buttons.addWidget(self.refresh_button)

        self.queue = QTreeWidget()
        self.queue.setHeaderLabels(["PR", "Title", "Status", "Estimated review", "Opened"])
        # Shown after the title; added last so the other column numbers stay.
        self.queue.header().moveSection(4, 2)
        self.queue.setRootIsDecorated(False)
        self.queue.setAlternatingRowColors(True)
        self.queue.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.queue.setToolTip("Select multiple PRs with Ctrl-click or Shift-click to move them together.")
        # Status and estimate follow the title instead of sitting at the far
        # right; the cap keeps a very long title from pushing them out of view.
        fit_columns(self.queue, fitted=(0, 1, 2, 4), stretch=3)
        self.queue.header().setMaximumSectionSize(800)
        enable_column_menu(self.queue, "queue", stretch=3)
        self.queue.itemDoubleClicked.connect(
            lambda item, _column: self.open_pr_number(item.data(0, Qt.UserRole))
        )
        self.queue.itemSelectionChanged.connect(self.update_queue_buttons)

        self.tasks = QTreeWidget()
        self.tasks.setHeaderLabels(
            ["PR", "Title", "Result", "Checks", "Agent status", "Task", "Latest progress"]
        )
        self.tasks.setRootIsDecorated(False)
        self.tasks.setAlternatingRowColors(True)
        self.tasks.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.tasks.setToolTip(
            "Select multiple PRs with Ctrl-click or Shift-click. "
            "Delegate / steer selected acts on eligible selected PRs only."
        )
        fit_columns(self.tasks, fitted=(0, 2, 3, 4), stretch=6, widths={1: 380, 5: 280})
        enable_column_menu(self.tasks, "finished", stretch=6)
        self.tasks.itemDoubleClicked.connect(
            lambda item, _column: self.open_pr_number(item.data(0, Qt.UserRole))
        )
        self.tasks.itemSelectionChanged.connect(self.update_delegate_button)
        self.pr_image_tooltips = PrImageTooltips(self.selected_repo, [self.queue, self.tasks], self)

        self.up_button = QPushButton(QIcon.fromTheme("go-up"), "Move up")
        self.down_button = QPushButton(QIcon.fromTheme("go-down"), "Move down")
        self.top_button = QPushButton(QIcon.fromTheme("go-top"), "Move to top")
        self.bottom_button = QPushButton(QIcon.fromTheme("go-bottom"), "Move to bottom")
        self.up_button.setEnabled(False)
        self.down_button.setEnabled(False)
        self.top_button.setEnabled(False)
        self.bottom_button.setEnabled(False)
        self.up_button.clicked.connect(lambda: self.move_selected(-1))
        self.down_button.clicked.connect(lambda: self.move_selected(1))
        self.top_button.clicked.connect(lambda: self.move_selected(-1, to_edge=True))
        self.bottom_button.clicked.connect(lambda: self.move_selected(1, to_edge=True))

        queue_buttons = QHBoxLayout()
        queue_buttons.addStretch()
        queue_buttons.addWidget(self.top_button)
        queue_buttons.addWidget(self.up_button)
        queue_buttons.addWidget(self.down_button)
        queue_buttons.addWidget(self.bottom_button)

        self.delegate_button = QPushButton(
            QIcon.fromTheme("system-run"),
            "Delegate / steer selected",
        )
        self.delegate_button.setToolTip("Steers a supported running task when enabled in Delegation prompt settings; otherwise delegates only to an idle task.")
        self.delegate_button.setEnabled(False)
        self.delegate_button.clicked.connect(self.delegate_selected)
        self.delegate_all_button = QPushButton(
            QIcon.fromTheme("system-run"),
            "Delegate all idle",
        )
        self.delegate_all_button.setEnabled(False)
        self.delegate_all_button.clicked.connect(self.delegate_all_idle)
        task_buttons = QHBoxLayout()
        task_buttons.addStretch()
        task_buttons.addWidget(self.delegate_all_button)
        task_buttons.addWidget(self.delegate_button)

        queue_panel = QWidget()
        queue_layout = QVBoxLayout(queue_panel)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.addLayout(counted_label("CodeRabbit review queue", self.queue))
        queue_layout.addWidget(self.queue)
        queue_layout.addLayout(queue_buttons)

        task_panel = QWidget()
        task_layout = QVBoxLayout(task_panel)
        task_layout.setContentsMargins(0, 0, 0, 0)
        task_layout.addLayout(counted_label("Finished CodeRabbit reviews", self.tasks))
        task_layout.addWidget(self.tasks)
        task_layout.addLayout(task_buttons)

        self.table_splitter = QSplitter(Qt.Vertical)
        self.table_splitter.addWidget(queue_panel)
        self.table_splitter.addWidget(task_panel)
        self.table_splitter.setStretchFactor(0, 1)
        self.table_splitter.setStretchFactor(1, 1)
        self.table_splitter.setChildrenCollapsible(False)
        self.restore_splitter_sizes()
        self.table_splitter.splitterMoved.connect(self.save_splitter_sizes)

        layout = QVBoxLayout()
        layout.addLayout(title_row)
        layout.addLayout(repo_row)
        layout.addLayout(auto_delegate_row)
        layout.addLayout(monitor_options_row)
        layout.addLayout(excluded_row)
        layout.addLayout(queue_placement_row)
        layout.addLayout(header_buttons)
        layout.addWidget(self.table_splitter, 1)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)
        self.tray_icon = QSystemTrayIcon(app_icon(), self)
        tray_menu = QMenu(self)
        self.window_action = QAction("Hide CodeRabbit queue", self)
        self.window_action.triggered.connect(self.toggle_from_tray)
        refresh_action = QAction("Refresh status", self)
        refresh_action.triggered.connect(lambda: self.refresh(manual=True))
        quit_action = QAction("Quit queue window", self)
        quit_action.triggered.connect(QApplication.instance().quit)
        self.stop_all_monitors_action = QAction(
            "Quit and stop all monitors", self
        )
        self.stop_all_monitors_action.triggered.connect(
            self.stop_all_monitors_and_quit
        )
        self.stop_all_monitors_action.setVisible(False)
        tray_menu.addAction(self.window_action)
        self.tray_project_menu = tray_menu.addMenu("Switch project")
        self.tray_project_actions = QActionGroup(self.tray_project_menu)
        tray_menu.addAction(refresh_action)
        tray_menu.addSeparator()
        tray_menu.addAction(quit_action)
        tray_menu.addAction(self.stop_all_monitors_action)
        tray_menu.aboutToShow.connect(self.update_tray_window_action)
        tray_menu.aboutToShow.connect(self.update_tray_project_menu)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.tray_activated)
        self.tray_icon.setToolTip(self.base_window_title)
        self.tray_icon.show()
        self.show_transient_status("Ready", 2000)
        self.refresh_spinner = QLabel()
        self.refresh_spinner.hide()
        self.statusBar().addPermanentWidget(self.refresh_spinner)
        self.spinner_frames = tuple("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
        self.spinner_index = 0
        self.spinner_timer = QTimer(self)
        self.spinner_timer.setInterval(80)
        self.spinner_timer.timeout.connect(self.advance_spinner)
        self.setStyleSheet(
            """
            QLabel#title { font-size: 24px; font-weight: 600; }
            QTreeWidget { font-size: 14px; }
            QPushButton { min-height: 30px; padding: 0 12px; }
            """
        )

        self.monitor_timer = QTimer(self)
        self.monitor_timer.timeout.connect(self.update_monitor_state)
        self.monitor_timer.start(3000)
        self.auto_refresh = QTimer(self)
        self.auto_refresh.timeout.connect(self.refresh)
        self.auto_refresh.start(60000)
        self.countdown_timer = QTimer(self)
        self.countdown_timer.timeout.connect(self.update_countdown_display)
        # Keeps "now", the relative estimate tooltips, and the opened times current.
        self.countdown_timer.timeout.connect(self.apply_review_estimates)
        self.countdown_timer.start(1000)
        self.tray_state: tuple[str, str, int] | None = None
        self.tray_animation_started = time.monotonic()
        self.tray_animation_timer = QTimer(self)
        self.tray_animation_timer.setInterval(TRAY_FRAME_MS)
        self.tray_animation_timer.timeout.connect(self.draw_tray_icon)
        self.update_monitor_state()
        if not self.load_cached_repos():
            self.load_repos()

    def selected_repo(self) -> str:
        return self.repo_combo.currentText().strip()

    def repository_text_changed(self, _text: str) -> None:
        self.update_repo_icon_button()
        if self.selected_repo() == self.displayed_repo:
            return
        self.displayed_repo = ""
        self.status_loading_repo = self.selected_repo()
        self.queue.clear()
        self.tasks.clear()
        self.active_reviews = []
        self.finished_review_numbers = set()
        self.approved_review_numbers = set()
        self.has_queued_reviews = False
        self.next_review_at = None
        self.monitor_activity = None
        self.update_queue_buttons()
        self.update_delegate_button()
        self.update_countdown_display()

    def show_transient_status(self, message: str, timeout: int = 4000) -> None:
        self.statusBar().showMessage(message, timeout)

    def show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def window_is_shown(self) -> bool:
        return self.isVisible() and not self.isMinimized()

    def toggle_from_tray(self) -> None:
        if self.window_is_shown():
            self.hide()
        else:
            self.show_from_tray()

    def update_tray_window_action(self) -> None:
        self.window_action.setText(
            "Hide CodeRabbit queue"
            if self.window_is_shown()
            else "Show CodeRabbit queue"
        )
        self.stop_all_monitors_action.setVisible(self.any_monitor_running())

    def update_tray_project_menu(self) -> None:
        self.tray_project_menu.clear()
        repos = list(dict.fromkeys(
            self.repo_combo.itemText(index).strip()
            for index in range(self.repo_combo.count())
            if self.repo_combo.itemText(index).strip()
        ))
        selected = self.selected_repo()
        if selected and self.displayed_repo == selected and selected not in repos:
            repos.append(selected)
        self.tray_project_menu.setEnabled(bool(repos) and self.repo_combo.isEnabled())
        for repo in repos:
            action = self.tray_project_menu.addAction(self.repo_display_icon(repo), repo)
            action.setCheckable(True)
            self.tray_project_actions.addAction(action)
            action.setChecked(repo == selected)
            action.triggered.connect(
                lambda _checked, repo=repo: self.select_tray_project(repo)
            )

    def select_tray_project(self, repo: str) -> None:
        if not self.repo_combo.isEnabled() or repo == self.selected_repo():
            return
        index = self.repo_combo.findText(repo)
        with QSignalBlocker(self.repo_combo):
            if index >= 0:
                self.repo_combo.setCurrentIndex(index)
            else:
                self.repo_combo.setEditText(repo)
        self.repository_text_changed(repo)
        self.repo_changed(repo)

    def any_monitor_running(self) -> bool:
        for pid_file in monitor_pid_files():
            try:
                if pid_file.stat().st_uid != os.getuid():
                    continue
                pid = int(pid_file.read_text().strip())
            except (OSError, ValueError):
                continue
            if monitor_is_running(pid):
                return True
        return False

    def tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_from_tray()

    def set_tray_state(self, state: str, tooltip: str, label: str = "", count: int = 0) -> None:
        self.tray_icon.setToolTip(tooltip)
        if (state, label, count) == self.tray_state:
            return
        self.tray_state = (state, label, count)
        if state in ANIMATED_TRAY_STATES:
            if not self.tray_animation_timer.isActive():
                self.tray_animation_started = time.monotonic()
                self.tray_animation_timer.start()
        else:
            self.tray_animation_timer.stop()
        self.draw_tray_icon()

    def draw_tray_icon(self) -> None:
        state, label, count = self.tray_state
        if state == "idle":
            self.tray_icon.setIcon(app_icon())
            return
        phase = time.monotonic() - self.tray_animation_started
        self.tray_icon.setIcon(QIcon(render_tray_icon(state, label, count, phase)))

    def load_cached_repos(self) -> bool:
        try:
            repos = [
                line.strip()
                for line in REPOSITORY_CACHE_FILE.read_text().splitlines()
                if line.strip()
            ]
        except OSError:
            return False
        self.set_repositories(repos)
        self.apply_repo_icons(repos)
        self.show_transient_status(
            f"Loaded {len(repos)} cached CodeRabbit repositories"
        )
        return True

    def load_repos(self) -> None:
        if self.repo_process.state() != QProcess.NotRunning:
            return
        self.repo_refresh_button.setEnabled(False)
        self.statusBar().showMessage("Detecting CodeRabbit repositories…")
        self.repo_process.setProgram(SCRIPT)
        self.repo_process.setArguments(["--list-repos"])
        self.repo_process.start()

    def repos_finished(self, exit_code: int) -> None:
        stdout = bytes(self.repo_process.readAllStandardOutput()).decode(errors="replace")
        stderr = bytes(self.repo_process.readAllStandardError()).decode(errors="replace").strip()
        self.repo_refresh_button.setEnabled(True)
        if exit_code != 0:
            self.show_transient_status(
                "Could not detect CodeRabbit repositories",
                6000,
            )
            QMessageBox.warning(
                self,
                "Repository refresh failed",
                stderr or "GitHub CodeRabbit installation lookup failed",
            )
            return

        repos = list(dict.fromkeys(line.strip() for line in stdout.splitlines() if line.strip()))
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        temporary = REPOSITORY_CACHE_FILE.with_name(REPOSITORY_CACHE_FILE.name + ".tmp")
        temporary.write_text("\n".join(repos) + ("\n" if repos else ""))
        os.replace(temporary, REPOSITORY_CACHE_FILE)
        self.set_repositories(repos)
        # A refresh also looks for newly added or changed project icons.
        self.apply_repo_icons(repos, force=True)
        self.show_transient_status(
            f"Found and cached {len(repos)} CodeRabbit repositories"
        )

    def set_repositories(self, repos: list[str]) -> None:
        repos = ordered_repos(repos)
        try:
            selected = SELECTED_REPO_FILE.read_text().strip()
        except OSError:
            selected = ""
        # Keep a remembered or typed OWNER/NAME even when discovery missed it
        # (e.g. brand-new CodeRabbit install with no PR comments yet).
        if not selected and repos:
            selected = repos[0]

        self.repo_combo.blockSignals(True)
        self.repo_combo.clear()
        self.repo_combo.addItems(repos)
        if selected:
            index = self.repo_combo.findText(selected)
            if index >= 0:
                self.repo_combo.setCurrentIndex(index)
            else:
                self.repo_combo.setEditText(selected)
        self.repo_combo.blockSignals(False)
        if selected:
            self.repo_changed(selected)
        else:
            self.queue.clear()
            self.tasks.clear()
            self.statusBar().showMessage(
                "No detectable CodeRabbit repositories. "
                "Enter OWNER/NAME manually or refresh repositories."
            )

    def repo_changed(self, repo: str) -> None:
        if not repo:
            return
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            QMessageBox.warning(
                self,
                "Invalid repository",
                "Enter a repository as OWNER/NAME.",
            )
            self.restore_selected_repo()
            return
        # GitHub names are case-insensitive; reuse the listed spelling.
        listed = next(
            (
                self.repo_combo.itemText(index)
                for index in range(self.repo_combo.count())
                if self.repo_combo.itemText(index).lower() == repo.lower()
            ),
            None,
        )
        if listed is not None:
            if listed != repo:
                self.repo_combo.blockSignals(True)
                self.repo_combo.setCurrentText(listed)
                self.repo_combo.blockSignals(False)
            self.activate_repo(listed)
            return
        if self.repo_validation_process.state() != QProcess.NotRunning:
            return
        self.pending_repository = repo
        self.repo_combo.setEnabled(False)
        self.statusBar().showMessage(f"Validating {repo}…")
        self.repo_validation_process.setProgram(SCRIPT)
        self.repo_validation_process.setArguments(
            ["--repo", repo, "--validate-repo"]
        )
        self.repo_validation_process.start()

    def repository_validation_finished(self, exit_code: int) -> None:
        stdout = bytes(
            self.repo_validation_process.readAllStandardOutput()
        ).decode(errors="replace").strip()
        stderr = bytes(
            self.repo_validation_process.readAllStandardError()
        ).decode(errors="replace").strip()
        repo = self.pending_repository
        self.pending_repository = ""
        self.repo_combo.setEnabled(True)
        renamed = re.fullmatch(r"Repository name is (\S+), not (\S+)\.", stderr)
        if exit_code != 0 and renamed and renamed[2] == repo:
            self.offer_rename(repo, renamed[1])
            return
        if exit_code != 0:
            QMessageBox.warning(
                self,
                "Repository not found",
                stderr or f"GitHub could not find {repo}.",
            )
            self.restore_selected_repo()
            return
        # The CLI prints the name with the casing that owns existing state.
        repo = stdout or repo
        if self.repo_combo.findText(repo) < 0:
            self.repo_combo.blockSignals(True)
            self.repo_combo.addItem(repo)
            self.repo_combo.setCurrentText(repo)
            self.repo_combo.blockSignals(False)
            self.apply_repo_icons([repo])
        self.activate_repo(repo)

    def offer_rename(self, old: str, new: str) -> None:
        answer = QMessageBox.question(
            self,
            "Repository renamed",
            f"{old} is now {new} on GitHub.\n\nMove its settings, queue, and monitor to {new}? "
            "A running monitor stops and starts again under the new name.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes or self.rename_process.state() != QProcess.NotRunning:
            self.restore_selected_repo()
            return
        self.rename_names = (old, new)
        self.repo_combo.setEnabled(False)
        self.statusBar().showMessage(f"Renaming {old} to {new}…")
        self.rename_process.setProgram(SCRIPT)
        self.rename_process.setArguments(["--repo", old, "--rename-repo", new])
        self.rename_process.start()

    def rename_finished(self, exit_code: int) -> None:
        stdout = bytes(self.rename_process.readAllStandardOutput()).decode(errors="replace").strip()
        stderr = bytes(self.rename_process.readAllStandardError()).decode(errors="replace").strip()
        old, new = self.rename_names
        self.repo_combo.setEnabled(True)
        if exit_code != 0:
            QMessageBox.warning(self, "Rename failed", stderr or stdout or f"Could not rename {old}.")
            self.restore_selected_repo()
            return
        rename_gui_state(old, new)
        self.remote_monitors.pop(old, None)
        self.remote_monitor_errors.pop(old, None)
        repos = [new if repo == old else repo for repo in (
            self.repo_combo.itemText(index) for index in range(self.repo_combo.count())
        )]
        self.set_repositories(list(dict.fromkeys(repos + [new])))
        self.apply_repo_icons([new])
        self.show_transient_status(stdout.splitlines()[-1] if stdout else f"Renamed {old} to {new}")

    def restore_selected_repo(self) -> None:
        try:
            selected = SELECTED_REPO_FILE.read_text().strip()
        except OSError:
            selected = ""
        self.repo_combo.blockSignals(True)
        self.repo_combo.setCurrentText(selected)
        self.repo_combo.blockSignals(False)
        if selected:
            self.activate_repo(selected)

    def activate_repo(self, repo: str) -> None:
        if self.displayed_repo != repo:
            self.displayed_repo = repo
            self.status_loading_repo = repo
            self.queue.clear()
            self.tasks.clear()
            self.active_reviews = []
            self.finished_review_numbers = set()
            self.approved_review_numbers = set()
            self.has_queued_reviews = False
            self.next_review_at = None
            self.monitor_activity = None
            self.update_queue_buttons()
            self.update_delegate_button()
        self.status_retry_timer.stop()
        self.status_failures = 0
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        temporary = SELECTED_REPO_FILE.with_name(SELECTED_REPO_FILE.name + ".tmp")
        temporary.write_text(repo + "\n")
        os.replace(temporary, SELECTED_REPO_FILE)
        self.load_auto_delegate(repo)
        self.load_agent_host(repo)
        self.delegation_prompt_button.setEnabled(bool(repo))
        self.auto_merge_button.setEnabled(bool(repo))
        self.load_stop_when_empty(repo)
        self.load_ignore_drafts(repo)
        self.load_excluded_branches(repo)
        self.load_excluded_authors(repo)
        self.load_excluded_titles(repo)
        self.load_notifications(repo)
        self.load_notify_sound(repo)
        self.load_new_items_at_top(repo)
        self.load_requeued_items_at_top(repo)
        self.load_wait_for_other_bots(repo)
        cache_is_fresh = self.load_cached_status(repo)
        self.waiting_for_review_window = False
        self.update_monitor_state()
        if not cache_is_fresh:
            self.refresh()

    def auto_delegate_file(self, repo: str) -> Path:
        return STATE_ROOT / f"{repo.replace('/', '__')}-auto-delegate"

    def status_cache_file(self, repo: str) -> Path:
        return STATE_ROOT / f"{repo.replace('/', '__')}-status.txt"

    def load_cached_status(self, repo: str) -> bool:
        cache = self.status_cache_file(repo)
        try:
            status = cache.read_text()
            cache_mtime = cache.stat().st_mtime
            age = time.time() - cache_mtime
        except OSError:
            return False
        if not status_belongs_to_repo(status, repo):
            return False
        self.status_loading_repo = ""
        self.populate_queue(status)
        self.populate_tasks(status)
        newer_state_exists = False
        for path in (
            self.review_requests_file(repo),
            self.monitor_state_file(repo),
            self.review_completion_file(repo),
        ):
            try:
                if path.stat().st_mtime > cache_mtime:
                    newer_state_exists = True
                    break
            except (OSError, TypeError):
                continue
        return age <= STATUS_CACHE_MAX_AGE and not newer_state_exists

    def save_status_cache(self, repo: str, status: str) -> None:
        if not status_belongs_to_repo(status, repo):
            return
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        target = self.status_cache_file(repo)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(status.rstrip() + "\n")
        os.replace(temporary, target)

    def open_pr_number(self, number: str) -> None:
        repo = self.selected_repo()
        if not repo or not number:
            return
        QDesktopServices.openUrl(
            QUrl(f"https://github.com/{repo}/pull/{number}")
        )

    def update_delegate_button(self) -> None:
        process_idle = self.delegate_process.state() == QProcess.NotRunning
        steering = self.steer_running_agents_enabled(self.selected_repo())
        if process_idle:
            self.delegate_button.setText("Delegate / steer selected" if steering else "Delegate selected")
        self.delegate_button.setEnabled(
            any(task_can_delegate(item, steering) for item in self.tasks.selectedItems())
            and bool(self.selected_repo())
            and process_idle
        )
        has_idle = any(
            bool(self.tasks.topLevelItem(index).data(0, Qt.UserRole + 2))
            and not bool(self.tasks.topLevelItem(index).data(0, Qt.UserRole + 1))
            for index in range(self.tasks.topLevelItemCount())
        )
        self.delegate_all_button.setEnabled(
            bool(self.selected_repo()) and has_idle and process_idle
        )

    def delegate_selected(self) -> None:
        repo = self.selected_repo()
        if not repo or self.delegate_process.state() != QProcess.NotRunning:
            return
        steering = self.steer_running_agents_enabled(repo)
        numbers = [
            item.data(0, Qt.UserRole)
            for item in sorted(self.tasks.selectedItems(), key=self.tasks.indexOfTopLevelItem)
            if task_can_delegate(item, steering)
        ]
        if not numbers:
            return
        self.delegate_prs = numbers
        self.delegate_pr = numbers[0] if len(numbers) == 1 else ""
        self.delegate_repo = repo
        self.delegate_button.setEnabled(False)
        self.delegate_all_button.setEnabled(False)
        self.delegate_button.setText("Delegating…")
        self.statusBar().showMessage(
            "Delegating feedback for " + ", ".join(f"#{number}" for number in numbers) + "…"
        )
        self.delegate_process.setProgram(SCRIPT)
        self.delegate_process.setArguments(
            ["--repo", repo] + [arg for number in numbers for arg in ("--delegate", number)]
        )
        self.delegate_process.start()

    def delegate_all_idle(self) -> None:
        repo = self.selected_repo()
        if not repo or self.delegate_process.state() != QProcess.NotRunning:
            return
        self.delegate_pr = ""
        self.delegate_prs = []
        self.delegate_repo = repo
        self.delegate_button.setEnabled(False)
        self.delegate_all_button.setEnabled(False)
        self.delegate_all_button.setText("Delegating all…")
        self.statusBar().showMessage("Delegating all reachable idle tasks…")
        self.delegate_process.setProgram(SCRIPT)
        self.delegate_process.setArguments(["--repo", repo, "--delegate-all"])
        self.delegate_process.start()

    def mark_delegation_running(self, number: str) -> None:
        for index in range(self.tasks.topLevelItemCount()):
            item = self.tasks.topLevelItem(index)
            if item.data(0, Qt.UserRole) != number:
                continue
            agent = item.text(4).partition(" ")[0] or "Codex"
            item.setText(4, f"{agent} Running")
            item.setData(0, Qt.UserRole + 1, True)
            break
        self.update_delegate_button()

    def delegate_finished(self, exit_code: int) -> None:
        stdout = bytes(self.delegate_process.readAllStandardOutput()).decode(errors="replace")
        stderr = bytes(self.delegate_process.readAllStandardError()).decode(errors="replace").strip()
        self.delegate_button.setText("Delegate selected")
        self.delegate_all_button.setText("Delegate all idle")
        confirmed = set(re.findall(r"Delegation confirmed for PR #(\d+)\.", stdout))
        for number in set(re.findall(r"PR #(\d+)", stdout)):
            if (
                self.selected_repo() == self.delegate_repo
                and (number in confirmed
                     or "for PR #" + number + " is already running" in stdout)
            ):
                self.mark_delegation_running(number)
        if exit_code != 0:
            self.update_delegate_button()
            self.show_transient_status("Delegation failed", 6000)
            QMessageBox.warning(
                self,
                "Delegation failed",
                stderr or stdout.strip() or "Unknown delegation error",
            )
        elif len(self.delegate_prs) > 1:
            self.update_delegate_button()
            self.show_transient_status(
                f"Delegated {len(confirmed)} of {len(self.delegate_prs)} selected PRs"
            )
        elif not self.delegate_pr:
            self.update_delegate_button()
            started = len(confirmed)
            self.show_transient_status(
                f"Started {started} idle agent task{'' if started == 1 else 's'}"
            )
        elif (
            "already running" in stdout
            or "started while routing" in stdout
            or self.delegate_pr in confirmed
        ):
            if self.delegate_pr and self.selected_repo() == self.delegate_repo:
                self.mark_delegation_running(self.delegate_pr)
            if self.delegate_pr in confirmed:
                self.show_transient_status(
                    f"PR #{self.delegate_pr}: agent task started"
                )
            else:
                self.show_transient_status(
                    f"PR #{self.delegate_pr}: matching agent task is already running",
                    6000,
                )
        else:
            self.update_delegate_button()
            self.show_transient_status(
                f"PR #{self.delegate_pr}: delegation was not started",
                6000,
            )
        self.refresh()

    def toggle_monitor(self) -> None:
        if self.monitor_pid() is not None:
            self.stop_monitor()
        else:
            self.start_monitor()

    def start_monitor(self) -> None:
        repo = self.selected_repo()
        if (
            not repo
            or repo in self.starting_monitors
            or self.monitor_command_running(repo)
            or self.monitor_pid(repo) is not None
        ):
            return
        # The CLI first makes sure no other device already runs this monitor.
        self.start_monitor_via_cli(repo)

    def stop_monitor(self) -> None:
        repo = self.selected_repo()
        if self.monitor_pid(repo) is None:
            self.update_monitor_state()
            return
        if self.monitor_host(repo):
            self.stop_remote_monitor(repo)
            return
        answer = QMessageBox.question(
            self,
            "Stop monitor",
            "Stop the running CodeRabbit queue monitor?",
        )
        # Read the pid again: the monitor may have exited while the dialog was
        # open, and its pid could now belong to an unrelated process.
        pid = self.monitor_pid(repo)
        if answer == QMessageBox.Yes and pid is not None:
            forget_monitor(repo.replace("/", "__"))
            try:
                # Monitors are started in a new session, so kill the whole group
                # and any waiting sleep children that inherited the lock fd.
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self.show_transient_status("Monitor stopped")
            QTimer.singleShot(500, self.update_monitor_state)

    def stop_all_monitors_and_quit(self) -> None:
        answer = QMessageBox.question(
            self,
            "Quit and stop all monitors",
            "Stop every CodeRabbit queue monitor on this computer and quit?",
        )
        if answer != QMessageBox.Yes:
            return
        failed: list[int] = []
        for pid_file in monitor_pid_files():
            pid = 0
            try:
                if pid_file.stat().st_uid != os.getuid():
                    continue
                pid = int(pid_file.read_text().strip())
                if not monitor_is_running(pid):
                    continue
                forget_monitor(pid_file.stem.removeprefix("coderabbit-review-queue-"))
                process_group = os.getpgid(pid)
                if process_group == pid:
                    os.killpg(process_group, signal.SIGTERM)
                else:
                    os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 2
                while (
                    pid_file.exists()
                    and process_is_running(pid)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                if pid_file.exists() and process_is_running(pid):
                    failed.append(pid)
            except ProcessLookupError:
                continue
            except (OSError, ValueError, PermissionError):
                if pid:
                    failed.append(pid)
        if failed:
            QMessageBox.warning(
                self,
                "Could not stop every monitor",
                "The queue window is still open because these monitor processes "
                f"did not stop: {', '.join(str(pid) for pid in failed)}",
            )
            return
        QApplication.instance().quit()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("CodeRabbit Review Queue")
    app.setDesktopFileName("coderabbit-review-queue")
    window = QueueWindow()
    window.show()
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(500, app.quit)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
