# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import os
import re
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from PySide6.QtCore import QDate, QDateTime, QItemSelectionModel, QLocale, QPoint, QProcess, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QTreeWidget, QTreeWidgetItem

from queue_gui_common import (
    RUNTIME_ROOT, SCRIPT, STATE_ROOT, compact_duration, file_signature, live_review_number,
    monitor_is_running, relative_time, status_belongs_to_repo, time_ago,
)
from queue_gui_tray import check_icon

WAITING_FOR_BOTS = "Waiting for bots"
# Rows the user can reorder; held PRs keep their place once released.
MOVABLE_STATUSES = {"Queued", WAITING_FOR_BOTS}
# A queue row's pin: "top", "bottom", or "".
PIN_ROLE = Qt.UserRole + 3
# The monitor takes a few seconds to pick up a check or cancel request. Stop
# treating it as pending after this long in case the request never arrived.
QUOTA_REQUEST_TIMEOUT = 60

def preserve_viewport(table_name):
    """Keep refreshes anchored to content, not selection or a stale row index."""
    def decorate(method):
        @wraps(method)
        def refresh(self, *args, **kwargs):
            tree = getattr(self, table_name)
            if not isinstance(tree, QTreeWidget):
                return method(self, *args, **kwargs)
            vertical = tree.verticalScrollBar().value()
            horizontal = tree.horizontalScrollBar().value()
            anchor = tree.itemAt(0, 0)
            number = anchor.data(0, Qt.UserRole) if anchor else None
            top = tree.visualItemRect(anchor).top() if anchor else 0
            result = method(self, *args, **kwargs)
            tree.doItemsLayout()
            # At the top, keep the top so newly inserted entries remain visible.
            if vertical and number is not None:
                for index in range(tree.topLevelItemCount()):
                    item = tree.topLevelItem(index)
                    if item.data(0, Qt.UserRole) == number:
                        tree.scrollToItem(item, QTreeWidget.PositionAtTop)
                        if tree.verticalScrollMode() == QTreeWidget.ScrollPerPixel:
                            tree.verticalScrollBar().setValue(
                                tree.verticalScrollBar().value() - top)
                        break
                else:
                    tree.verticalScrollBar().setValue(vertical)
            else:
                tree.verticalScrollBar().setValue(vertical)
            tree.horizontalScrollBar().setValue(horizontal)
            return result
        return refresh
    return decorate


def fill_slots(base: list[str], order: list[str]) -> list[str]:
    """Put `order` into the slots its items hold in `base`, appending the rest.

    Items of `base` missing from `order` keep their positions.
    """
    shown = set(order)
    pending = iter(order)
    merged = [
        next(pending) if number in shown else number
        for number in dict.fromkeys(base)
    ]
    return merged + list(pending)


def read_pins(path: Path) -> dict[str, str]:
    try:
        rows = [line.split("\t") for line in path.read_text().splitlines()]
    except OSError:
        return {}
    return {row[0]: row[1] for row in rows if len(row) == 2 and row[1] in {"top", "bottom"}}


def pin_rank(pin: str | None) -> int:
    return {"top": 0, "bottom": 2}.get(pin or "", 1)


def show_pin(item: QTreeWidgetItem, pin: str | None) -> None:
    item.setData(0, PIN_ROLE, pin or "")
    item.setIcon(0, QIcon.fromTheme("window-pin", QIcon.fromTheme("pin")) if pin else QIcon())
    item.setToolTip(0, f"Pinned to the {pin}" if pin else "")


@contextmanager
def queue_order_lock(order_file: Path):
    """The monitor changes the saved order and pins under the same lock."""
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    with order_file.with_suffix(order_file.suffix + ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def replace_file(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def parse_agent_task(progress: str) -> tuple[str, str, str]:
    """The state, task name, and latest message of an "Agent task: " line."""
    fields = progress.split("\t", 2)
    if len(fields) == 3:
        return fields[0], fields[1], fields[2]
    state, _, detail = progress.partition(" — ")
    return re.sub(r" \([0-9a-f]{8}\)$", "", state), "—", detail


def reviews_summary(active: list[tuple[str, str]]) -> str:
    if len(active) == 1:
        return f"Review in progress on #{active[0][0]}"
    return "Reviews in progress (" + ", ".join(f"#{number}" for number, _title in active) + ")"


class StatusMixin:
    def monitor_pid_file(self, repo: str | None = None) -> Path | None:
        repo = repo or self.selected_repo()
        if not repo:
            return None
        return RUNTIME_ROOT / f"coderabbit-review-queue-{repo.replace('/', '__')}.pid"

    def monitor_pid(self, repo: str | None = None) -> int | None:
        pid_file = self.monitor_pid_file(repo)
        if pid_file is None:
            return None
        if self.monitor_host(repo or self.selected_repo()):
            return self.remote_monitor_pid(repo or self.selected_repo())
        try:
            pid = int(pid_file.read_text().strip())
        except (OSError, ValueError):
            return None
        return pid if monitor_is_running(pid) else None

    def update_monitor_state(self) -> None:
        repo = self.selected_repo()
        if repo:
            self.poll_remote_monitor(repo)
        self.poll_other_remote_monitors()
        self.render_monitor_state()
        self.update_running_indicators()

    def render_monitor_state(self) -> None:
        repo = self.selected_repo()
        running = self.monitor_pid(repo) is not None
        starting = repo in self.starting_monitors
        busy = bool(repo) and self.monitor_command_running(repo)
        host = self.monitor_host(repo) if repo else ""
        location = self.monitor_location_label(repo) if repo else ""
        known = not host or (
            repo not in self.remote_monitor_errors
            and self.remote_monitors.get(repo, ("", None))[0] == host
        )
        if running:
            label = f"Monitor: Running{location}"
        elif starting:
            label = "Monitor: Starting…"
        elif busy:
            label = "Monitor: Updating…"
        elif not known:
            label = f"Monitor{location}"
        else:
            label = f"Monitor: Stopped{location}"
        self.monitor_label.setText(label)
        if running:
            self.monitor_button.setIcon(QIcon.fromTheme("media-playback-stop"))
            self.monitor_button.setText("Stop monitor")
            self.monitor_button.setEnabled(not busy)
        else:
            self.monitor_button.setIcon(QIcon.fromTheme("media-playback-start"))
            self.monitor_button.setText("Start monitor")
            self.monitor_button.setEnabled(not starting and not busy)
        self.move_monitor_button.setEnabled(bool(repo) and not busy)
        self.refresh_if_review_requests_changed()

    def review_requests_file(self, repo: str) -> Path:
        return self.repo_state_file(repo, "review-requests.tsv")

    def monitor_state_file(self, repo: str) -> Path:
        return self.repo_state_file(repo, "monitor-state.tsv")

    def review_completion_file(self, repo: str) -> Path:
        return self.repo_state_file(repo, "review-completion.tsv")

    def apply_recent_completion(self) -> None:
        repo = self.selected_repo()
        if not repo:
            return
        marker = self.review_completion_file(repo)
        try:
            marker_time = marker.stat().st_mtime_ns
            cache_time = self.status_cache_file(repo).stat().st_mtime_ns
            number, _head, title = marker.read_text().strip().split("\t", 2)
        except (OSError, ValueError):
            return
        if marker_time <= cache_time or not number.isdecimal():
            return
        if live_review_number(self.monitor_activity) == number:
            return
        self.active_reviews = [
            row for row in self.active_reviews if row[0] != number
        ]
        for index in range(self.queue.topLevelItemCount() - 1, -1, -1):
            item = self.queue.topLevelItem(index)
            if item.data(0, Qt.UserRole) == number:
                self.queue.takeTopLevelItem(index)
        if not any(
            self.tasks.topLevelItem(index).data(0, Qt.UserRole) == number
            for index in range(self.tasks.topLevelItemCount())
        ):
            # Looked up while the review ran; the next status can take a while.
            state, task_name, detail = self.agent_tasks.get(number, ("—", "—", "—"))
            item = QTreeWidgetItem(
                [f"#{number}", title, "Review completed; syncing details", "—",
                 state, task_name, detail]
            )
            item.setData(0, Qt.UserRole, number)
            item.setToolTip(6, detail)
            self.tasks.addTopLevelItem(item)
        self.update_queue_buttons()

    def read_monitor_activity(self, repo: str) -> None:
        if self.monitor_pid(repo) is None:
            self.monitor_activity = None
            return
        try:
            phase, number, title, expiry = (
                self.monitor_state_file(repo).read_text().strip().split("\t", 3)
            )
            parsed_expiry = int(expiry)
        except (OSError, ValueError):
            self.monitor_activity = None
            return
        self.monitor_activity = (phase, number, title, parsed_expiry)
        if phase == "waiting" and parsed_expiry > 0:
            self.next_review_at = QDateTime.fromSecsSinceEpoch(
                parsed_expiry
            ).toLocalTime()

    def refresh_if_review_requests_changed(self) -> None:
        repo = self.selected_repo()
        if not repo:
            self.review_requests_signature = None
            return
        self.read_monitor_activity(repo)
        self.apply_monitor_activity_to_queue()
        self.apply_recent_completion()
        self.update_countdown_display()
        signature = (
            repo,
            file_signature(self.review_requests_file(repo)),
            file_signature(self.monitor_state_file(repo)),
            file_signature(self.review_completion_file(repo)),
        )
        if self.review_requests_signature is None:
            self.review_requests_signature = signature
            return
        if signature == self.review_requests_signature:
            return
        if self.status_process.state() != QProcess.NotRunning:
            return
        self.review_requests_signature = signature
        self.refresh()

    def refresh(self, manual: bool = False, retry: bool = False) -> None:
        if self.status_process.state() != QProcess.NotRunning:
            # displayed_repo is empty while a repository name is being typed.
            if self.displayed_repo not in ("", self.status_repo):
                # Its result would be discarded; status_finished then queries
                # the repository shown now.
                self.status_process.kill()
            # A settings change must not be lost behind an older query.
            elif manual:
                self.status_refresh_pending = True
            return
        if self.status_retry_timer.isActive():
            if not manual:
                return
            self.status_retry_timer.stop()
        repo = self.selected_repo()
        if not repo or repo != self.displayed_repo:
            return
        if not retry:
            self.status_failures = 0
            self.status_manual = manual
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("Refreshing…")
        self.spinner_index = 0
        self.advance_spinner()
        self.refresh_spinner.show()
        self.spinner_timer.start()
        self.statusBar().showMessage("Refreshing GitHub status…")
        self.status_repo = repo
        self.status_monitor_signature = file_signature(self.monitor_state_file(repo))
        self.status_completion_signature = file_signature(self.review_completion_file(repo))
        self.status_process.setProgram(SCRIPT)
        status_action = "--status" if manual else "--cached-status"
        self.status_process.setArguments(["--repo", repo, status_action])
        self.status_process.start()

    def retry_status(self) -> None:
        self.refresh(manual=self.status_manual, retry=True)

    def status_finished(self, exit_code: int) -> None:
        stdout = bytes(self.status_process.readAllStandardOutput()).decode(errors="replace").strip()
        stderr = bytes(self.status_process.readAllStandardError()).decode(errors="replace").strip()
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("Refresh")
        self.spinner_timer.stop()
        self.refresh_spinner.hide()
        if self.status_refresh_pending:
            self.status_refresh_pending = False
            self.status_failures = 0
            self.refresh(manual=True)
            return
        if self.status_repo != self.selected_repo():
            self.status_failures = 0
            self.refresh()
            return
        if self.status_repo != self.displayed_repo:
            return
        monitor_changed = self.status_monitor_signature != file_signature(
            self.monitor_state_file(self.status_repo)
        )
        if self.status_completion_signature != file_signature(
            self.review_completion_file(self.status_repo)
        ):
            self.status_failures = 0
            self.refresh()
            return
        if exit_code != 0:
            quota = re.search(
                r"GITHUB_QUOTA_LOW\t(\d+)\t([^\t\r\n]+)\t(\d+)",
                stderr,
            )
            if quota:
                reset = int(quota.group(1))
                api = quota.group(2)
                remaining = quota.group(3)
                now = QDateTime.currentSecsSinceEpoch()
                delay = max(30, reset - now + 10)
                wake = QDateTime.fromSecsSinceEpoch(reset).toLocalTime()
                self.status_failures = 0
                self.statusBar().showMessage(
                    f"GitHub {api} quota low ({remaining} remaining); "
                    f"refreshing at {self.format_time(wake)}"
                )
                self.status_retry_timer.start(delay * 1000)
                return

            self.status_failures += 1
            if self.status_failures <= 3:
                delay = (5, 15, 30)[self.status_failures - 1]
                self.statusBar().showMessage(
                    f"GitHub refresh failed; retrying in {delay} seconds…"
                )
                self.status_retry_timer.start(delay * 1000)
                return

            message = stderr or stdout or "Unknown GitHub error"
            self.status_failures = 0
            if self.status_manual:
                QMessageBox.warning(self, "Status refresh failed", message)
            else:
                self.show_transient_status(
                    "GitHub status is temporarily unavailable",
                    6000,
                )
            return

        self.status_failures = 0
        if not status_belongs_to_repo(stdout, self.status_repo):
            self.statusBar().showMessage(
                "Status response belongs to another repository; retrying…"
            )
            self.status_retry_timer.start(5000)
            return
        self.save_status_cache(self.status_repo, stdout)
        self.status_loading_repo = ""
        self.populate_queue(stdout)
        self.populate_tasks(stdout)
        self.show_transient_status("Status refreshed", 3000)
        self.update_monitor_state()
        # A slow status query may overlap every monitor phase change. Apply
        # its fresh PR list first (removing merged PRs), then catch up; throwing
        # every such response away can leave the tables stale indefinitely.
        if monitor_changed:
            self.refresh()

    def advance_spinner(self) -> None:
        frame = self.spinner_frames[self.spinner_index]
        self.spinner_index = (self.spinner_index + 1) % len(self.spinner_frames)
        self.refresh_spinner.setText(f"{frame} Refreshing status…")

    def parse_expiry(self, line: str) -> QDateTime | None:
        raw = line.removeprefix(
            "Next outstanding rate limit expires at "
        ).removesuffix(".").removesuffix(" UTC")
        expiry = QDateTime.fromString(raw, Qt.ISODate)
        if not expiry.isValid():
            return None
        return expiry.toLocalTime()

    def format_time(self, local: QDateTime) -> str:
        return QLocale.system().toString(local.time(), QLocale.ShortFormat)

    def format_day(self, local: QDateTime) -> str:
        today = QDate.currentDate()
        if local.date() == today:
            return "Today"
        if local.date() == today.addDays(1):
            return "Tomorrow"
        return local.toString("ddd, d MMM")

    def format_expiry(self, local: QDateTime) -> str:
        seconds = QDateTime.currentDateTime().secsTo(local)
        remaining = "available now" if seconds <= 0 else relative_time(seconds)
        return f"{self.format_day(local)} at {self.format_time(local)} ({remaining})"

    def apply_review_estimates(self) -> None:
        """Give each waiting row the monitor's estimate for its queue position,
        and each row the time since its PR was opened."""
        starts = iter(getattr(self, "review_starts", []))
        opened_times = getattr(self, "pr_opened", {})
        now = QDateTime.currentSecsSinceEpoch()
        for index in range(self.queue.topLevelItemCount()):
            item = self.queue.topLevelItem(index)
            opened = opened_times.get(item.data(0, Qt.UserRole))
            if opened is None:
                item.setText(4, "")
                item.setToolTip(4, "")
            else:
                local = QDateTime.fromSecsSinceEpoch(opened)
                item.setText(4, time_ago(now - opened))
                day = self.format_day(local)
                day = "today" if day == "Today" else f"on {day}"
                item.setToolTip(4, f"Opened {day} at {self.format_time(local)}")
            start = None
            if item.data(0, Qt.UserRole + 1) not in {"In progress", WAITING_FOR_BOTS}:
                start = next(starts, None)
            if start is None:
                item.setText(3, "")
                item.setToolTip(3, "")
                continue
            local = QDateTime.fromSecsSinceEpoch(max(start, now))
            day = self.format_day(local)
            time = self.format_time(local)
            item.setText(3, time if day == "Today" else f"{day} {time}")
            relative = relative_time(start - now)
            item.setToolTip(3, f"Estimated review start: {relative}")

    def play_availability_sound(self) -> None:
        repo = self.selected_repo()
        if not repo:
            return
        QProcess.startDetached(SCRIPT, ["--repo", repo, "--play-notify-sound"])

    def maybe_play_availability_sound(self) -> None:
        if not self.waiting_for_review_window:
            return
        self.waiting_for_review_window = False
        if not self.notify_sound.isChecked():
            return
        # A local monitor plays the ding after its own wait_until; avoid a
        # double sound. A monitor on another device plays it there.
        if self.monitor_pid() is not None and not self.monitor_host():
            return
        self.play_availability_sound()

    def request_quota_action(self, flag: str, message: str) -> None:
        repo = self.selected_repo()
        if not repo:
            return
        QProcess.startDetached(SCRIPT, ["--repo", repo, flag])
        # Both menu entries stay disabled until the monitor's phase changes.
        self.quota_request = (
            repo, self.monitor_activity, time.monotonic() + QUOTA_REQUEST_TIMEOUT
        )
        self.can_check_quota = False
        self.can_cancel_quota_check = False
        self.show_transient_status(message)

    def check_quota_now(self) -> None:
        # The monitor's host ends its wait and asks CodeRabbit once.
        self.request_quota_action(
            "--check-quota-now", "Asking CodeRabbit whether reviews are available"
        )

    def cancel_quota_check(self) -> None:
        # The monitor stops waiting for CodeRabbit's answer, and its next check
        # posts a new rate limit comment.
        self.request_quota_action("--cancel-quota-check", "Cancelling the CodeRabbit check")

    def show_countdown_menu(self, position: QPoint) -> None:
        menu = QMenu(self.timer_label)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        action = menu.addAction(QIcon.fromTheme("view-refresh"), "Check CodeRabbit now")
        action.setToolTip("Posts one rate limit check on the first queued PR.")
        action.setEnabled(self.can_check_quota)
        action.triggered.connect(self.check_quota_now)
        cancel = menu.addAction(QIcon.fromTheme("process-stop"), "Cancel CodeRabbit check")
        cancel.setToolTip("Stops waiting for CodeRabbit's answer. The next check asks again.")
        cancel.setEnabled(self.can_cancel_quota_check)
        cancel.triggered.connect(self.cancel_quota_check)
        menu.popup(self.timer_label.mapToGlobal(position))

    def update_countdown_display(self) -> None:
        self.setWindowTitle(self.base_window_title)
        waiting = (
            self.has_queued_reviews
            and isinstance(self.next_review_at, QDateTime)
            and QDateTime.currentDateTime().secsTo(self.next_review_at) > 0
            and (self.monitor_activity is None
                 or self.monitor_activity[0] not in {"checking", "triggering"})
        )
        request = self.quota_request
        if request is not None and (
            request[:2] != (self.selected_repo(), self.monitor_activity)
            or time.monotonic() > request[2]
        ):
            request = self.quota_request = None
        self.can_check_quota = (
            request is None and bool(waiting) and self.monitor_pid() is not None
        )
        self.can_cancel_quota_check = (
            request is None
            and self.monitor_activity is not None and self.monitor_activity[0] == "checking"
            and self.monitor_pid() is not None
        )
        self.timer_label.setToolTip(
            "Right-click to ask CodeRabbit now instead of waiting, for example after a plan change."
            if self.can_check_quota else
            "Right-click to cancel the check if CodeRabbit does not answer."
            if self.can_cancel_quota_check else ""
        )
        repo = self.selected_repo() or self.base_window_title
        # The monitor writes one phase at a time, but several reviews can run
        # alongside it; keep every running review in the summary.
        active = list(self.active_reviews)
        live_number = ""
        live_phase = ""
        busy = ""
        detail = ""
        if self.monitor_activity is not None:
            phase, live_number, title, activity_expiry = self.monitor_activity
            live_phase = phase
            if (
                phase == "waiting"
                and activity_expiry <= QDateTime.currentSecsSinceEpoch()
            ):
                busy = "Preparing availability check"
            elif phase == "checking":
                busy, detail = f"Checking availability for #{live_number}", title
            elif phase == "triggering":
                busy, detail = f"Triggering review on #{live_number}", title
            elif phase == "reviewing" and live_number and all(
                number != live_number for number, _title in active
            ):
                active.insert(0, (live_number, title))
        if busy:
            running = [(number, title) for number, title in active if number != live_number]
            if running:
                busy += f" · {reviews_summary(running)}"
            self.timer_label.setText(f"Next review: {busy}")
            self.set_tray_state("busy", "\n".join(filter(None, [repo, busy, detail])))
            self.waiting_for_review_window = False
            return
        if (
            live_phase != "reviewing"
            and self.status_loading_repo
            and self.status_loading_repo == self.selected_repo()
        ):
            self.timer_label.setText("Next review: Loading status…")
            self.set_tray_state("busy", f"{repo}\nLoading status…")
            self.waiting_for_review_window = False
            return
        if active:
            summary = reviews_summary(active)
            tooltip = f"{repo}\n{summary}\n{active[0][1]}"
            # A pending countdown takes the badge; otherwise count parallel reviews.
            count = len(active) if len(active) > 1 else 0
            label = ""
            next_review = ""
            if self.has_queued_reviews:
                seconds = (
                    QDateTime.currentDateTime().secsTo(self.next_review_at)
                    if self.next_review_at is not None else 0
                )
                if seconds > 0:
                    label, count = compact_duration(seconds), 0
                    next_review = self.format_expiry(self.next_review_at)
                elif self.monitor_pid() is None:
                    next_review = "Availability unknown"
                else:
                    next_review = "Available now"
                tooltip += f"\nNext review: {next_review}"
            elif self.status_loading_repo and self.status_loading_repo == self.selected_repo():
                next_review = "Loading status…"
            else:
                next_review = "—"
            self.timer_label.setText(f"Next review: {next_review} · {summary}")
            self.set_tray_state("reviewing", tooltip, label, count)
            self.waiting_for_review_window = False
            return

        if not self.has_queued_reviews:
            self.timer_label.setText("Next review: —")
            self.set_tray_state("idle", f"{repo}\nNo reviews waiting")
            self.waiting_for_review_window = False
            return

        if self.next_review_at is None:
            if self.monitor_pid() is None:
                self.timer_label.setText("Next review: Availability unknown")
                self.set_tray_state("stopped", f"{repo}\nReview availability unknown")
            else:
                self.timer_label.setText("Next review: Available now")
                self.set_tray_state("available", f"{repo}\nReview available now")
                self.maybe_play_availability_sound()
            return

        seconds = QDateTime.currentDateTime().secsTo(self.next_review_at)
        if seconds <= 0:
            if self.monitor_pid() is None:
                self.timer_label.setText("Next review: Availability unknown")
                self.set_tray_state("stopped", f"{repo}\nReview availability unknown")
            else:
                self.timer_label.setText("Next review: Available now")
                self.set_tray_state("available", f"{repo}\nReview available now")
                self.maybe_play_availability_sound()
            return

        self.waiting_for_review_window = True
        detail = self.format_expiry(self.next_review_at)
        self.timer_label.setText("Next review: " + detail)
        self.set_tray_state("countdown", f"{repo}\nNext review: {detail}", compact_duration(seconds))

    @preserve_viewport("queue")
    def populate_queue(self, status: str) -> None:
        current_item = self.queue.currentItem()
        selected_numbers = {item.data(0, Qt.UserRole) for item in self.queue.selectedItems()}
        selected_number = (
            current_item.data(0, Qt.UserRole) if current_item is not None else None
        )
        queued: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        active: list[tuple[str, str]] = []
        finished_numbers: set[str] = set()
        approved_numbers: set[str] = set()
        current_finished_number = ""
        section = ""
        expiry: QDateTime | None = None
        review_starts: list[int] = []
        held_reasons: dict[str, str] = {}
        opened: dict[str, int] = {}
        for line in status.splitlines():
            if line.startswith("PRs opened: "):
                for value in line.removeprefix("PRs opened: ").split():
                    number, _, epoch = value.partition("=")
                    if epoch.isdigit():
                        opened[number] = int(epoch)
            elif line == "Skipped PRs:":
                section = "skipped"
            elif line == "Active reviews:":
                section = "active"
            elif line == "Queued PRs:":
                section = "queue"
            elif line.startswith("Finished CodeRabbit reviews:"):
                section = "finished"
            elif line.startswith("Next outstanding rate limit expires at "):
                expiry = self.parse_expiry(line)
            elif line.startswith("Estimated review starts: "):
                review_starts = [
                    int(value)
                    for value in line.removeprefix("Estimated review starts: ").split()
                    if value.isdigit()
                ]
            elif section == "finished" and line.startswith("  #"):
                number, _, _title = line.strip().partition(" ")
                current_finished_number = number.removeprefix("#")
                finished_numbers.add(current_finished_number)
            elif section == "finished" and line == "    Result: Approved":
                approved_numbers.add(current_finished_number)
            elif section == "skipped" and line.startswith("  #"):
                number, _, title = line.strip().partition(" ")
                skipped.append((number.removeprefix("#"), title))
            elif section in {"active", "queue"} and line.startswith("  #"):
                number, _, title = line.strip().partition(" ")
                number = number.removeprefix("#")
                title = re.sub(r" \(in progress\)$", "", title)
                held = re.search(r" \(waiting for other bots: (.*)\)$", title)
                if held:
                    title = title[: held.start()]
                    held_reasons[number] = held.group(1)
                if section == "active":
                    active.append((number, title))
                else:
                    queued.append((number, title))

        repo = self.selected_repo()
        pins: dict[str, str] = {}
        if repo:
            pins = read_pins(self.queue_pins_file(repo))
            try:
                saved_order = self.queue_order_file(repo).read_text().splitlines()
            except OSError:
                saved_order = []
            # The monitor already placed new and returning PRs. Apply only the
            # saved order, which can be newer than this status.
            titles = dict(queued)
            numbers = list(titles)
            saved = [number for number in dict.fromkeys(saved_order) if number in titles]
            queued = [(number, titles[number]) for number in fill_slots(numbers, saved)]
            queued.sort(key=lambda row: pin_rank(pins.get(row[0])))

        self.show_skipped(skipped)
        self.active_reviews = active
        self.approved_review_numbers = approved_numbers
        live_number = live_review_number(self.monitor_activity)
        if live_number and live_number not in approved_numbers:
            finished_numbers.discard(live_number)
        self.finished_review_numbers = finished_numbers
        self.has_queued_reviews = bool(queued)
        self.next_review_at = expiry
        self.review_starts = review_starts
        self.pr_opened = opened
        self.update_countdown_display()

        active_numbers = {number for number, _title in active}
        display_rows: list[tuple[str, str, str]] = [
            (number, title, "In progress") for number, title in active
        ]
        for number, title in queued:
            if number in active_numbers:
                continue
            display_rows.append(
                (number, title, WAITING_FOR_BOTS if number in held_reasons else "Queued")
            )

        self.queue.clear()
        for number, title, review_status in display_rows:
            item = QTreeWidgetItem([f"#{number}", title, review_status])
            if number in held_reasons:
                item.setToolTip(2, f"Not asking CodeRabbit yet: {held_reasons[number]}")
            item.setData(0, Qt.UserRole, number)
            item.setData(0, Qt.UserRole + 1, review_status)
            # Live monitor phases overlay this; an idle monitor restores it.
            item.setData(0, Qt.UserRole + 2, review_status)
            show_pin(item, pins.get(number))
            self.queue.addTopLevelItem(item)
            if number == selected_number:
                self.queue.setCurrentItem(item, 0, QItemSelectionModel.NoUpdate)
            item.setSelected(number in selected_numbers)
        if display_rows and self.queue.currentItem() is None:
            selected_items = self.queue.selectedItems()
            if selected_items:
                self.queue.setCurrentItem(selected_items[0], 0, QItemSelectionModel.NoUpdate)
            else:
                self.queue.setCurrentItem(self.queue.topLevelItem(0))
        self.apply_monitor_activity_to_queue()
        self.apply_review_estimates()
        self.update_queue_buttons()

    @preserve_viewport("queue")
    @preserve_viewport("tasks")
    def apply_monitor_activity_to_queue(self) -> None:
        if self.monitor_activity is None:
            return
        phase, number, title, _expiry = self.monitor_activity
        labels = {
            "checking": "Checking availability",
            "triggering": "Triggering review",
            "reviewing": "In progress",
        }
        status = labels.get(phase)
        transient_statuses = set(labels.values())
        if status is None:
            for index in range(self.queue.topLevelItemCount()):
                item = self.queue.topLevelItem(index)
                if item.text(2) not in transient_statuses:
                    continue
                base_status = item.data(0, Qt.UserRole + 2) or "Queued"
                item.setText(2, base_status)
                item.setData(0, Qt.UserRole + 1, base_status)
            self.update_queue_buttons()
            return
        if not number:
            return
        approved_numbers = getattr(self, "approved_review_numbers", None)
        if isinstance(approved_numbers, set) and number in approved_numbers:
            return
        self.finished_review_numbers.discard(number)
        if isinstance(self.tasks, QTreeWidget):
            for index in range(self.tasks.topLevelItemCount() - 1, -1, -1):
                if self.tasks.topLevelItem(index).data(0, Qt.UserRole) == number:
                    self.tasks.takeTopLevelItem(index)
        selected = self.queue.currentItem()
        selected_numbers = {item.data(0, Qt.UserRole) for item in self.queue.selectedItems()}
        selected_number = selected.data(0, Qt.UserRole) if selected else None
        base_status = "Queued"
        pin = ""
        for index in range(self.queue.topLevelItemCount()):
            item = self.queue.topLevelItem(index)
            if item.data(0, Qt.UserRole) == number:
                self.queue.takeTopLevelItem(index)
                if not title:
                    title = item.text(1)
                base_status = item.data(0, Qt.UserRole + 2) or item.data(
                    0, Qt.UserRole + 1
                )
                pin = item.data(0, PIN_ROLE)
                break
        live_item = QTreeWidgetItem([f"#{number}", title, status])
        live_item.setData(0, Qt.UserRole, number)
        live_item.setData(0, Qt.UserRole + 1, status)
        live_item.setData(0, Qt.UserRole + 2, base_status)
        show_pin(live_item, pin)
        self.queue.insertTopLevelItem(0, live_item)
        if selected_number == number:
            self.queue.setCurrentItem(live_item, 0, QItemSelectionModel.NoUpdate)
        live_item.setSelected(number in selected_numbers)
        # The replaced row had its estimate and opened time; fill them in before
        # the next paint instead of leaving the cells empty until the next tick.
        self.apply_review_estimates()

    def update_queue_buttons(self) -> None:
        can_move_up = bool(self.queue_move_rows(-1))
        can_move_down = bool(self.queue_move_rows(1))
        self.up_button.setEnabled(can_move_up)
        self.top_button.setEnabled(can_move_up)
        self.down_button.setEnabled(can_move_down)
        self.bottom_button.setEnabled(can_move_down)

    def queue_move_rows(self, offset: int) -> list[int]:
        selected = self.queue.selectedItems()
        if offset not in {-1, 1} or not selected or any(
            item.data(0, Qt.UserRole + 1) not in MOVABLE_STATUSES for item in selected
        ):
            return []
        rows = sorted(self.queue.indexOfTopLevelItem(item) for item in selected)
        if not any(
            0 <= row + offset < self.queue.topLevelItemCount()
            and not self.queue.topLevelItem(row + offset).isSelected()
            and self.queue.topLevelItem(row + offset).data(0, Qt.UserRole + 1)
            in MOVABLE_STATUSES
            # Moves stay among the PRs with the same pin.
            and self.queue.topLevelItem(row + offset).data(0, PIN_ROLE)
            == self.queue.topLevelItem(row).data(0, PIN_ROLE)
            for row in rows
        ):
            return []
        return rows

    def splitter_sizes_file(self) -> Path:
        return STATE_ROOT / "table-splitter-sizes"

    def save_splitter_sizes(self, *_args: object) -> None:
        sizes = self.table_splitter.sizes()
        if len(sizes) != 2 or any(size <= 0 for size in sizes):
            return
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        target = self.splitter_sizes_file()
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(f"{sizes[0]} {sizes[1]}\n")
        os.replace(temporary, target)

    def restore_splitter_sizes(self) -> None:
        try:
            values = [
                int(value) for value in self.splitter_sizes_file().read_text().split()
            ]
        except (OSError, ValueError):
            return
        if len(values) == 2 and all(value > 0 for value in values):
            self.table_splitter.setSizes(values)

    @preserve_viewport("tasks")
    def populate_tasks(self, status: str) -> None:
        current_item = self.tasks.currentItem()
        selected_numbers = {item.data(0, Qt.UserRole) for item in self.tasks.selectedItems()}
        selected_number = (
            current_item.data(0, Qt.UserRole) if current_item is not None else None
        )
        rows: list[tuple[str, str, str, str]] = []
        self.agent_tasks = {}
        current: tuple[str, str] | None = None
        result = ""
        checks = ""
        section = ""

        for line in status.splitlines():
            if line == "Active reviews:":
                section = "active"
            elif line == "Queued PRs:":
                section = ""
            elif line.startswith("Finished CodeRabbit reviews:"):
                section = "finished"
            if not section:
                continue

            review = re.fullmatch(r"  #(\d+) (.+)", line)
            if review:
                current = (review.group(1), review.group(2))
                result = ""
                checks = ""
                continue
            if current and line.startswith("    Result: "):
                result = line.removeprefix("    Result: ")
                continue
            if current and line.startswith("    Checks: "):
                checks = line.removeprefix("    Checks: ")
                continue
            if current and (
                line.startswith("    Agent task: ")
                or line.startswith("    Codex task: ")
            ):
                progress = line.removeprefix("    Agent task: ").removeprefix(
                    "    Codex task: "
                )
                self.agent_tasks[current[0]] = parse_agent_task(progress)
                if section == "finished":
                    rows.append((*current, result, checks))
                current = None

        self.tasks.clear()
        for number, title, result, checks in rows:
            if number == live_review_number(self.monitor_activity) and result != "Approved":
                continue
            state, task_name, detail = self.agent_tasks[number]
            checks_match = re.match(r"(\d+/\d+) passed", checks)
            item = QTreeWidgetItem(
                [
                    f"#{number}",
                    title,
                    result,
                    f"{checks_match.group(1)} checks" if checks_match else "—",
                    state,
                    task_name,
                    detail,
                ]
            )
            if checks_match:
                outcome = (
                    "failed" if " failed" in checks
                    else "pending" if " pending" in checks
                    else "passed"
                )
                item.setIcon(3, check_icon(outcome))
                item.setToolTip(3, checks)
            item.setData(0, Qt.UserRole, number)
            item.setToolTip(6, detail)
            self.tasks.addTopLevelItem(item)
            if number == selected_number:
                self.tasks.setCurrentItem(item, 0, QItemSelectionModel.NoUpdate)
            item.setSelected(number in selected_numbers)

    def move_selected(self, offset: int, *, to_edge: bool = False) -> None:
        rows = self.queue_move_rows(offset)
        if not rows:
            return
        current_item = self.queue.currentItem()
        scroll_position = self.queue.verticalScrollBar().value()
        while rows:
            for row in rows if offset < 0 else reversed(rows):
                target = row + offset
                if not 0 <= target < self.queue.topLevelItemCount():
                    continue
                other = self.queue.topLevelItem(target)
                if (
                    other.isSelected()
                    or other.data(0, Qt.UserRole + 1) not in MOVABLE_STATUSES
                    or other.data(0, PIN_ROLE)
                    != self.queue.topLevelItem(row).data(0, PIN_ROLE)
                ):
                    continue
                item = self.queue.takeTopLevelItem(row)
                self.queue.insertTopLevelItem(target, item)
                item.setSelected(True)
            if not to_edge:
                break
            rows = self.queue_move_rows(offset)
        if current_item is not None:
            self.queue.setCurrentItem(current_item, 0, QItemSelectionModel.NoUpdate)
        self.queue.verticalScrollBar().setValue(scroll_position)
        self.queue.doItemsLayout()
        selected = sorted(self.queue.selectedItems(), key=self.queue.indexOfTopLevelItem)
        first, last = selected[0], selected[-1]
        selection_height = (
            self.queue.visualItemRect(last).bottom()
            - self.queue.visualItemRect(first).top() + 1
        )
        horizontal_position = self.queue.horizontalScrollBar().value()
        # Reveal the whole selection if it fits; otherwise follow the edge
        # moving in the requested direction. Refreshes still preserve scroll.
        if selection_height <= self.queue.viewport().height():
            self.queue.scrollToItem(last if offset < 0 else first)
        self.queue.scrollToItem(first if offset < 0 else last)
        self.queue.horizontalScrollBar().setValue(horizontal_position)
        self.save_order()
        self.apply_review_estimates()
        self.update_queue_buttons()

    def show_queue_menu(self, position: QPoint) -> None:
        if self.queue.itemAt(position) is None:
            return
        selected = self.queue.selectedItems()
        pins = {item.data(0, PIN_ROLE) or "" for item in selected}
        menu = self.pr_menu(self.queue)
        menu.addSeparator()
        for pin, icon, label in (
            ("top", "go-top", "Pin to top"),
            ("bottom", "go-bottom", "Pin to bottom"),
            ("", "window-unpin", "Unpin"),
        ):
            action = menu.addAction(QIcon.fromTheme(icon), label)
            action.setEnabled(bool(pins - {pin}))
            action.triggered.connect(lambda _checked=False, pin=pin: self.pin_selected(pin))
        menu.addSeparator()
        skip = menu.addAction(QIcon.fromTheme("media-skip-forward"), "Skip until next push")
        skip.setEnabled(bool(selected) and all(
            item.data(0, Qt.UserRole + 1) in MOVABLE_STATUSES for item in selected))
        skip.triggered.connect(self.skip_selected)
        menu.popup(self.queue.viewport().mapToGlobal(position))

    def show_finished_menu(self, position: QPoint) -> None:
        if self.tasks.itemAt(position) is not None:
            self.pr_menu(self.tasks).popup(self.tasks.viewport().mapToGlobal(position))

    def pr_menu(self, tree: QTreeWidget) -> QMenu:
        """A menu for the selected PRs. A right click selects the row under it."""
        repo = self.selected_repo()
        selected = sorted(tree.selectedItems(), key=tree.indexOfTopLevelItem)
        numbers = [item.data(0, Qt.UserRole) for item in selected]
        menu = QMenu(tree)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        menu.addAction(QIcon.fromTheme("internet-services"), "Open on GitHub").triggered.connect(
            lambda: [self.open_pr_number(number) for number in numbers])
        links = "\n".join(f"https://github.com/{repo}/pull/{number}" for number in numbers)
        menu.addAction(
            QIcon.fromTheme("edit-copy"), "Copy links" if len(numbers) > 1 else "Copy link"
        ).triggered.connect(lambda: QApplication.clipboard().setText(links))
        return menu

    def skip_selected(self) -> None:
        numbers = [item.data(0, Qt.UserRole) for item in self.queue.selectedItems()]
        if numbers:
            self.change_skips("--skip", numbers)

    def change_skips(self, action: str, numbers: list[str]) -> None:
        """Skip PRs or put them back; the status shows the result."""
        repo = self.selected_repo()
        if not repo:
            return
        what = f"#{numbers[0]}" if len(numbers) == 1 else f"{len(numbers)} PRs"
        self.statusBar().showMessage(
            f"Skipping {what} until the next push…" if action == "--skip"
            else f"Putting {what} back into the queue…"
        )
        process = QProcess(self)

        def finished(exit_code: int) -> None:
            error = bytes(process.readAllStandardError()).decode(errors="replace").strip()
            process.deleteLater()
            if exit_code != 0:
                self.statusBar().clearMessage()
                QMessageBox.warning(self, "Could not change the queue", error or "Unknown error")
            elif repo == self.selected_repo():
                self.refresh(manual=True)

        process.finished.connect(finished)
        process.start(SCRIPT, ["--repo", repo, action, *numbers])

    def show_skipped(self, skipped: list[tuple[str, str]]) -> None:
        """List the PRs the user skipped in a button that is hidden without any."""
        menu = self.skipped_button.menu()
        menu.clear()
        for number, title in skipped:
            label = f"Put back #{number} {title}".replace("&", "&&")
            menu.addAction(QIcon.fromTheme("edit-undo"), label).triggered.connect(
                lambda _checked=False, number=number: self.change_skips("--unskip", [number]))
        self.skipped_button.setText(f"Skipped ({len(skipped)})")
        self.skipped_button.setVisible(bool(skipped))

    def pin_selected(self, pin: str) -> None:
        """Pin the selected PRs to the "top" or "bottom"; "" unpins them."""
        repo = self.selected_repo()
        selected = sorted(self.queue.selectedItems(), key=self.queue.indexOfTopLevelItem)
        numbers = [item.data(0, Qt.UserRole) for item in selected]
        if not repo or not numbers:
            return
        order_file = self.queue_order_file(repo)
        pins_file = self.queue_pins_file(repo)
        with queue_order_lock(order_file):
            pins = {number: value for number, value in read_pins(pins_file).items()
                    if number not in numbers}
            if pin:
                pins.update(dict.fromkeys(numbers, pin))
            replace_file(pins_file, "".join(f"{number}\t{value}\n" for number, value in pins.items()))
        if self.monitor_host(repo):
            QProcess.startDetached(SCRIPT, ["--repo", repo, "--pin", pin or "none", *numbers])

        for item in selected:
            show_pin(item, pin)
        current_item = self.queue.currentItem()
        scroll_position = self.queue.verticalScrollBar().value()
        items = [self.queue.takeTopLevelItem(0) for _ in range(self.queue.topLevelItemCount())]
        # Running reviews and checks stay first.
        items.sort(key=lambda item: pin_rank(item.data(0, PIN_ROLE))
                   if item.data(0, Qt.UserRole + 1) in MOVABLE_STATUSES else -1)
        self.queue.addTopLevelItems(items)
        for item in selected:
            item.setSelected(True)
        if current_item is not None:
            self.queue.setCurrentItem(current_item, 0, QItemSelectionModel.NoUpdate)
        self.queue.doItemsLayout()
        self.queue.verticalScrollBar().setValue(scroll_position)
        self.save_order()
        self.apply_review_estimates()
        self.update_queue_buttons()
        what = f"#{numbers[0]}" if len(numbers) == 1 else f"{len(numbers)} PRs"
        self.show_transient_status(f"Pinned {what} to the {pin}" if pin else f"Unpinned {what}")

    def save_order(self) -> None:
        numbers = [
            self.queue.topLevelItem(index).data(0, Qt.UserRole)
            for index in range(self.queue.topLevelItemCount())
            # A PR the monitor is checking or reviewing is shown first, but
            # keeps its saved slot.
            if self.queue.topLevelItem(index).data(0, Qt.UserRole + 1)
            in MOVABLE_STATUSES
        ]
        repo = self.selected_repo()
        if not repo:
            return
        order_file = self.queue_order_file(repo)
        with queue_order_lock(order_file):
            try:
                saved = order_file.read_text().splitlines()
            except OSError:
                saved = []
            # PRs not shown here, such as ones in review, keep their slots.
            merged = fill_slots(saved, numbers)
            replace_file(order_file, "".join(f"{number}\n" for number in merged))
        # The mirror shows the new order at once; the monitor's host keeps it
        # and merges it the same way.
        if self.monitor_host(repo):
            QProcess.startDetached(SCRIPT, ["--repo", repo, "--set-order", *numbers])
        self.show_transient_status("Queue order saved")

    def queue_order_file(self, repo: str) -> Path:
        return self.repo_state_file(repo, "order.txt")

    def queue_pins_file(self, repo: str) -> Path:
        return self.repo_state_file(repo, "pins.tsv")
