import os
from functools import partial
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDateTime, QProcess, Qt
from PySide6.QtWidgets import QApplication, QDialog

import importlib.util


GUI_PATH = Path(__file__).resolve().parents[1] / "src/coderabbit-review-queue-gui.py"
SPEC = importlib.util.spec_from_file_location("queue_gui", GUI_PATH)
assert SPEC and SPEC.loader
queue_gui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue_gui)
import queue_gui_common
import queue_gui_monitor_host
import queue_gui_settings
import queue_gui_status


class ReviewRequestRefreshTests(unittest.TestCase):
    def test_gui_starts_monitor_through_the_cli_duplicate_check(self):
        window = Mock()
        window.selected_repo.return_value = 'example/repo'
        window.monitor_pid.return_value = None
        window.monitor_command_running.return_value = False
        window.starting_monitors = set()
        queue_gui.QueueWindow.start_monitor(window)
        window.start_monitor_via_cli.assert_called_once_with('example/repo')

    def test_remote_monitor_state_is_read_from_its_mirror(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            window = Mock()
            window.monitor_host.side_effect = lambda repo=None: 'pi'
            window.selected_repo.return_value = 'example/repo'
            mirror = root / 'remote-monitors'
            with patch.object(queue_gui_monitor_host, 'STATE_ROOT', root), \
                 patch.object(queue_gui_monitor_host, 'REMOTE_MIRROR_ROOT', mirror):
                path = queue_gui_monitor_host.MonitorHostMixin.repo_state_file(
                    window, 'example/repo', 'monitor-state.tsv')
                self.assertEqual(path, mirror / 'example__repo-monitor-state.tsv')
                setting = queue_gui_monitor_host.MonitorHostMixin.repo_state_file(
                    window, 'example/repo', 'auto-merge')
                self.assertEqual(setting, root / 'example__repo-auto-merge')
                queue_gui_monitor_host.MonitorHostMixin.write_remote_mirror(window, 'example/repo', {
                    'monitor-state.tsv': {'text': 'waiting\t\t\t0\n', 'mtime': 1000},
                })
                self.assertEqual(path.read_text(), 'waiting\t\t\t0\n')
                self.assertEqual(path.stat().st_mtime, 1000)
                self.assertFalse((mirror / 'example__repo-order.txt').exists())
                queue_gui_monitor_host.MonitorHostMixin.write_remote_mirror(window, 'example/repo', {})
                self.assertFalse(path.exists())

    def test_queue_hosts_file_ignores_invalid_and_duplicate_hosts(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts_file = Path(directory) / 'queue-hosts'
            with patch.object(queue_gui_monitor_host, 'QUEUE_HOSTS_FILE', hosts_file), \
                 patch.object(queue_gui_monitor_host, 'STATE_ROOT', Path(directory)):
                self.assertEqual(queue_gui_monitor_host.queue_hosts(), [])
                queue_gui_monitor_host.save_queue_hosts(['pi', 'nico-laptop'])
                hosts_file.write_text(hosts_file.read_text() + 'pi\nbad host\n')
                self.assertEqual(queue_gui_monitor_host.queue_hosts(), ['pi', 'nico-laptop'])

    def test_move_batch_uses_checked_repositories_or_all_running_ones(self):
        repos = ['example/one', 'example/two', 'example/three']
        self.assertEqual(
            queue_gui_monitor_host.move_batch(repos, ['example/two', 'example/three'], False, 'pi'),
            [('example/two', ['--move-monitor', 'pi']), ('example/three', ['--move-monitor', 'pi'])],
        )
        self.assertEqual(
            queue_gui_monitor_host.move_batch(repos, ['example/two'], True, 'local'),
            [(repo, ['--move-monitor', 'local', '--if-running']) for repo in repos],
        )

    def test_batch_move_reports_moved_monitors_and_failures_together(self):
        window = Mock()
        window.selected_repo.return_value = 'example/one'
        window.starting_monitors = set()
        window.remote_monitors, window.remote_monitor_errors, window.pushed_settings = {}, {}, {}
        window.move_results, window.move_failed = [], False
        window.monitor_command_kind = 'move'
        outputs = [
            ('example/one', 0, b'Stopped the monitor\nThe monitor for example/one now belongs to pi.\nStarted it\n', b''),
            ('example/two', 0, b'The monitor for example/two is not running; it stays on this device.\n', b''),
            ('example/three', 1, b'', b'Could not reach the queue on pi.\n'),
        ]
        for repo, code, stdout, stderr in outputs:
            window.monitor_command_repo = repo
            window.monitor_command_process.readAllStandardOutput.return_value = stdout
            window.monitor_command_process.readAllStandardError.return_value = stderr
            queue_gui_monitor_host.MonitorHostMixin.monitor_command_finished(window, code)
        self.assertEqual(window.move_results, [
            'The monitor for example/one now belongs to pi.',
            'example/three: Could not reach the queue on pi.',
        ])
        self.assertTrue(window.move_failed)
        self.assertEqual(window.start_next_move.call_count, 3)

    def test_remote_monitor_pid_comes_from_the_last_poll_of_its_host(self):
        window = Mock()
        window.monitor_host.return_value = 'pi'
        window.remote_monitors = {'example/repo': ('pi', 42)}
        self.assertEqual(
            queue_gui_monitor_host.MonitorHostMixin.remote_monitor_pid(window, 'example/repo'), 42)
        window.remote_monitors = {'example/repo': ('laptop', 42)}
        self.assertIsNone(
            queue_gui_monitor_host.MonitorHostMixin.remote_monitor_pid(window, 'example/repo'))

    def test_claude_delegation_is_running_only_after_delivery_confirmation(self):
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                window = Mock()
                window.delegate_pr = '42'
                window.delegate_prs = ['42']
                window.delegate_repo = 'example/repo'
                window.selected_repo.return_value = 'example/repo'
                output = 'Routing unresolved CodeRabbit review on PR #42 to Claude session session.\n'
                if confirmed:
                    output += 'Delegation confirmed for PR #42.\n'
                window.delegate_process.readAllStandardOutput.return_value = output.encode()
                window.delegate_process.readAllStandardError.return_value = b''
                queue_gui.QueueWindow.delegate_finished(window, 0)
                self.assertEqual(window.mark_delegation_running.called, confirmed)

    def test_header_menu_hides_columns_and_remembers_them(self):
        app = QApplication.instance() or QApplication([])
        from PySide6.QtCore import QPoint

        def pick(window, tree, label):
            before = set(tree.findChildren(queue_gui.QMenu))
            tree.header().customContextMenuRequested.emit(QPoint(0, 0))
            [menu] = [m for m in tree.findChildren(queue_gui.QMenu) if m not in before]
            action = next(a for a in menu.actions() if a.text() == label)
            if action.isEnabled():
                action.trigger()
            menu.close()
            app.processEvents()

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(queue_gui, 'STATE_ROOT', Path(directory)), \
                patch.object(queue_gui.QueueWindow, 'load_cached_repos', return_value=True):
            window = queue_gui.QueueWindow()
            header = window.tasks.header()
            pick(window, window.tasks, 'Checks')
            pick(window, window.tasks, 'Latest progress')
            self.assertTrue(header.isSectionHidden(3))
            self.assertTrue(header.isSectionHidden(6))
            self.assertTrue(header.stretchLastSection())
            self.assertFalse(window.queue.header().isSectionHidden(2))
            window.close()

            window = queue_gui.QueueWindow()
            header = window.tasks.header()
            self.assertEqual([header.isSectionHidden(c) for c in range(7)],
                             [False, False, False, True, False, False, True])
            pick(window, window.tasks, 'Latest progress')
            self.assertFalse(header.isSectionHidden(6))
            self.assertFalse(header.stretchLastSection())
            header.moveSection(header.visualIndex(3), 1)
            header.moveSection(header.visualIndex(5), 2)
            window.close()

            window = queue_gui.QueueWindow()
            header = window.tasks.header()
            self.assertEqual([window.tasks.headerItem().text(header.logicalIndex(v)) for v in range(7)],
                             ['PR', 'Checks', 'Task', 'Title', 'Result', 'Agent status', 'Latest progress'])
            self.assertTrue(header.isSectionHidden(3))

            for label in ['PR', 'Title', 'Opened', 'Status']:
                pick(window, window.queue, label)
            pick(window, window.queue, 'Estimated review')
            self.assertEqual([window.queue.header().isSectionHidden(c) for c in range(5)],
                             [True, True, True, False, True])
            window.close()

    def test_finished_reviews_support_ctrl_and_shift_selection(self):
        app = QApplication.instance() or QApplication([])
        from PySide6.QtTest import QTest
        with patch.object(queue_gui.QueueWindow, 'load_cached_repos', return_value=True):
            window = queue_gui.QueueWindow()
        try:
            self.assertEqual(window.tasks.selectionMode(), window.queue.selectionMode())
            window.tasks.resize(600, 200)
            for number in range(4):
                window.tasks.addTopLevelItem(queue_gui.QTreeWidgetItem([str(number)]))
            window.show()
            app.processEvents()
            def click(index, modifiers=Qt.NoModifier):
                point = window.tasks.visualItemRect(window.tasks.topLevelItem(index)).center()
                QTest.mouseClick(window.tasks.viewport(), Qt.LeftButton, modifiers, point)
            click(0)
            click(2, Qt.ControlModifier)
            self.assertEqual({item.text(0) for item in window.tasks.selectedItems()}, {'0', '2'})
            click(3, Qt.ShiftModifier)
            self.assertEqual({item.text(0) for item in window.tasks.selectedItems()}, {'0', '2', '3'})
        finally:
            window.hide()
            window.deleteLater()
            app.processEvents()

    def test_finished_refresh_preserves_selection_and_current_without_scrolling(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.tasks = queue_gui.QTreeWidget()
        window.tasks.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
        window.tasks.resize(400, 120)
        window.tasks.show()
        window.monitor_activity = None
        def refresh(numbers):
            status = 'Finished CodeRabbit reviews:\n' + ''.join(
                f'  #{n} PR {n}\n    Result: 2 unresolved\n    Agent task: Codex Idle\tTask\tDone\n'
                for n in numbers)
            queue_gui.QueueWindow.populate_tasks(window, status)
            app.processEvents()
        try:
            refresh(range(40))
            window.tasks.setCurrentItem(window.tasks.topLevelItem(30))
            window.tasks.topLevelItem(35).setSelected(True)
            window.tasks.verticalScrollBar().setValue(10)
            before = window.tasks.itemAt(5, 0).data(0, Qt.UserRole)
            refresh([99] + list(reversed(range(40))))
            self.assertEqual({i.data(0, Qt.UserRole) for i in window.tasks.selectedItems()}, {'30', '35'})
            self.assertEqual(window.tasks.currentItem().data(0, Qt.UserRole), '30')
            self.assertEqual(window.tasks.itemAt(5, 0).data(0, Qt.UserRole), before)
            refresh(n for n in range(40) if n != 30)
            self.assertEqual({i.data(0, Qt.UserRole) for i in window.tasks.selectedItems()}, {'35'})
            self.assertEqual(window.tasks.currentItem().data(0, Qt.UserRole), '35')
            window.tasks.clearSelection()
            refresh(range(40))
            self.assertFalse(window.tasks.selectedItems())
        finally:
            window.tasks.close()

    def test_delegate_selected_uses_only_eligible_selected_prs(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.tasks = queue_gui.QTreeWidget()
        window.tasks.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
        window.delegate_button = queue_gui.QPushButton()
        window.delegate_all_button = queue_gui.QPushButton()
        window.selected_repo.return_value = 'example/repo'
        window.delegate_process.state.return_value = QProcess.NotRunning
        window.steer_running_agents_enabled.return_value = True
        for number, actionable, running, steerable in (
            ('1', True, False, False), ('2', True, False, False),
            ('3', True, True, True), ('4', False, False, False),
            ('5', True, True, False),
        ):
            item = queue_gui.QTreeWidgetItem([number])
            for role, value in enumerate((number, running, actionable, steerable)):
                item.setData(0, Qt.UserRole + role, value)
            window.tasks.addTopLevelItem(item)
            item.setSelected(number != '1')
        queue_gui.QueueWindow.update_delegate_button(window)
        self.assertTrue(window.delegate_button.isEnabled())
        queue_gui.QueueWindow.delegate_selected(window)
        self.assertEqual(window.delegate_prs, ['2', '3'])
        self.assertEqual(window.delegate_repo, 'example/repo')
        window.delegate_process.setArguments.assert_called_once_with(
            ['--repo', 'example/repo', '--delegate', '2', '--delegate', '3'])
        self.assertFalse(window.delegate_button.isEnabled())
        self.assertFalse(window.delegate_all_button.isEnabled())
        window.steer_running_agents_enabled.return_value = False
        queue_gui.QueueWindow.delegate_selected(window)
        self.assertEqual(window.delegate_prs, ['2'])
        window.delegate_process.state.return_value = QProcess.Running
        window.delegate_process.start.reset_mock()
        queue_gui.QueueWindow.update_delegate_button(window)
        queue_gui.QueueWindow.delegate_selected(window)
        self.assertFalse(window.delegate_button.isEnabled())
        window.delegate_process.start.assert_not_called()
        window.delegate_process.state.return_value = QProcess.NotRunning
        window.tasks.clearSelection()
        queue_gui.QueueWindow.update_delegate_button(window)
        self.assertFalse(window.delegate_button.isEnabled())
        window.delegate_process.start.reset_mock()
        queue_gui.QueueWindow.delegate_selected(window)
        window.delegate_process.start.assert_not_called()
        app.processEvents()

    def test_batch_delegation_confirms_only_delivered_prs_in_original_repository(self):
        for current_repo, exit_code in (('example/repo', 0), ('other/repo', 0), ('example/repo', 1)):
            window = Mock()
            window.delegate_repo = 'example/repo'
            window.selected_repo.return_value = current_repo
            window.delegate_pr = ''
            window.delegate_prs = ['1', '2']
            window.delegate_process.readAllStandardOutput.return_value = (
                b'Delegation confirmed for PR #1.\nRouting PR #2.\n')
            window.delegate_process.readAllStandardError.return_value = b''
            with patch.object(queue_gui.QMessageBox, 'warning') as warning:
                queue_gui.QueueWindow.delegate_finished(window, exit_code)
            self.assertEqual(warning.called, exit_code != 0)
            if current_repo == window.delegate_repo:
                window.mark_delegation_running.assert_called_once_with('1')
            else:
                window.mark_delegation_running.assert_not_called()
            if exit_code == 0:
                window.show_transient_status.assert_called_with('Delegated 1 of 2 selected PRs')
            else:
                window.show_transient_status.assert_called_with('Delegation failed', 6000)

    def test_monitor_activity_does_not_starve_successful_status_updates(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_repo = "example/repo"
        window.displayed_repo = "example/repo"
        window.selected_repo.return_value = "example/repo"
        window.status_monitor_signature = (1, 1)
        window.status_completion_signature = None
        window.status_process.readAllStandardOutput.return_value = (
            b"Repository: example/repo\nNo eligible open PR has an outstanding CodeRabbit review request.\n"
        )
        window.status_process.readAllStandardError.return_value = b""
        with patch.object(queue_gui_status, 'file_signature', side_effect=[(2, 2), None]):
            queue_gui.QueueWindow.status_finished(window, 0)
        window.populate_tasks.assert_called_once()
        self.assertNotIn('#2115', window.populate_tasks.call_args.args[0])
        window.save_status_cache.assert_called_once()
        window.refresh.assert_called_once_with()

    def test_move_dialog_defaults_to_all_running_monitors_on_another_device(self):
        app = QApplication.instance() or QApplication([])
        seen = {}

        class InspectDialog(queue_gui_monitor_host.QDialog):
            def __init__(self, _parent):
                super().__init__()

            def exec(self):
                seen['device'] = self.findChild(queue_gui_monitor_host.QComboBox).currentText()
                seen['all'] = next(box for box in self.findChildren(queue_gui_monitor_host.QCheckBox)
                                   if box.text() == "All running monitors").isChecked()
                projects = self.findChild(queue_gui_monitor_host.QListWidget)
                seen['checked'] = [projects.item(index).data(Qt.UserRole)
                                   for index in range(projects.count())
                                   if projects.item(index).checkState() == Qt.Checked]
                return InspectDialog.Rejected

        for host, device in (('', 'pi'), ('pi', queue_gui_monitor_host.THIS_DEVICE)):
            with self.subTest(host=host):
                window = Mock()
                window.selected_repo.return_value = 'example/one'
                window.monitor_command_process.state.return_value = QProcess.NotRunning
                window.monitor_host.side_effect = lambda repo=None: host if repo == 'example/one' else ''
                window.repo_combo.count.return_value = 2
                window.repo_combo.itemText.side_effect = ['example/one', 'example/two'].__getitem__
                window.monitor_pid.side_effect = lambda repo: 42 if repo == 'example/two' else None
                with patch.object(queue_gui_monitor_host, 'queue_hosts', return_value=['pi', 'nico-laptop']), \
                     patch.object(queue_gui_monitor_host, 'QDialog', InspectDialog), \
                     patch.object(queue_gui_monitor_host.QProcess, 'start'):
                    queue_gui_monitor_host.MonitorHostMixin.move_monitor(window)
                self.assertEqual(seen, {'device': device, 'all': True, 'checked': ['example/two']})
        app.processEvents()

    def test_delegation_dialog_saves_repository_steering_preference(self):
        app = QApplication.instance() or QApplication([])
        class SaveDialog(queue_gui_settings.QDialog):
            def __init__(self, _parent):
                super().__init__()

            def exec(self):
                steering = next(box for box in self.findChildren(queue_gui_settings.QCheckBox)
                                if box.text() == "Steer running agents")
                assert steering.isChecked()
                steering.setChecked(False)
                return SaveDialog.Accepted

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            window = Mock()
            window.selected_repo.return_value = "example/repo"
            window.delegation_prompt_settings.return_value = ("short", "")
            window.delegation_prompt_mode_file.return_value = root / "prompt-mode"
            window.steer_running_agents_file = lambda repo: root / (repo.replace('/', '__') + '-steer-running-agents')
            window.steer_running_agents_enabled = lambda repo: queue_gui.QueueWindow.steer_running_agents_enabled(window, repo)
            self.assertTrue(window.steer_running_agents_enabled("example/repo"))
            with patch.object(queue_gui_settings, "STATE_ROOT", root), \
                 patch.object(queue_gui_settings, "QDialog", SaveDialog):
                queue_gui.QueueWindow.configure_delegation_prompt(window)
            self.assertFalse(window.steer_running_agents_enabled("example/repo"))
            self.assertTrue(window.steer_running_agents_enabled("other/repo"))
            window.update_delegate_button.assert_called_once()
        app.processEvents()

    def test_selected_running_t3_task_can_be_steered_but_not_bulk_delegated(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = None
        window.selected_repo.return_value = "example/repo"
        window.delegate_process.state.return_value = QProcess.NotRunning
        window.delegate_button = queue_gui.QPushButton()
        window.delegate_all_button = queue_gui.QPushButton()
        for steerable in (False, True):
            status = "Finished CodeRabbit reviews:\n  #1 PR\n    Result: 2 unresolved\n    Agent task: Codex Running" + (" (steerable)" if steerable else "") + "\tTask\tWorking\n"
            queue_gui.QueueWindow.populate_tasks(window, status)
            window.tasks.setCurrentItem(window.tasks.topLevelItem(0))
            queue_gui.QueueWindow.update_delegate_button(window)
            self.assertEqual(window.delegate_button.isEnabled(), steerable)
            self.assertFalse(window.delegate_all_button.isEnabled())
            self.assertEqual(window.delegate_button.text(), "Delegate / steer selected")
            window.steer_running_agents_enabled.return_value = False
            queue_gui.QueueWindow.update_delegate_button(window)
            self.assertFalse(window.delegate_button.isEnabled())
            self.assertEqual(window.delegate_button.text(), "Delegate selected")
            window.steer_running_agents_enabled.return_value = True
        app.processEvents()

    def test_refresh_keeps_visible_pr_when_rows_above_change(self):
        app = QApplication.instance() or QApplication([])
        for table, pixel_scroll in (("queue", False), ("tasks", False), ("queue", True), ("tasks", True)):
            with self.subTest(table=table, pixel_scroll=pixel_scroll):
                window = Mock()
                tree = queue_gui.QTreeWidget()
                setattr(window, table, tree)
                if pixel_scroll:
                    tree.setVerticalScrollMode(queue_gui.QTreeWidget.ScrollPerPixel)
                tree.resize(400, 120)
                tree.show()
                window.monitor_activity = None
                window.selected_repo.return_value = ""
                window.apply_monitor_activity_to_queue = lambda: None
                def refresh(numbers):
                    if table == "queue":
                        status = "Queued PRs:\n" + "".join(f"  #{n} PR {n}\n" for n in numbers)
                        queue_gui.QueueWindow.populate_queue(window, status)
                    else:
                        status = "Finished CodeRabbit reviews:\n" + "".join(
                            f"  #{n} PR {n}\n    Result: Approved\n    Agent task: Codex Idle\tTask\tDone\n" for n in numbers)
                        queue_gui.QueueWindow.populate_tasks(window, status)
                    app.processEvents()
                refresh(range(40))
                tree.setCurrentItem(tree.topLevelItem(30))
                tree.verticalScrollBar().setValue(143 if pixel_scroll else 10)
                app.processEvents()
                before = tree.itemAt(5, 0).data(0, Qt.UserRole)
                before_top = tree.visualItemRect(tree.itemAt(5, 0)).top()
                refresh(range(1, 40))
                self.assertEqual(tree.itemAt(5, 0).data(0, Qt.UserRole), before)
                self.assertEqual(tree.visualItemRect(tree.itemAt(5, 0)).top(), before_top)
                refresh([99] + list(range(1, 40)))
                self.assertEqual(tree.itemAt(5, 0).data(0, Qt.UserRole), before)
                tree.close()

    def test_live_status_refresh_does_not_scroll_to_offscreen_selected_pr(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.tasks = queue_gui.QTreeWidget()
        window.queue.resize(400, 120)
        window.queue.show()
        window.monitor_activity = ("reviewing", "0", "PR 0", 0)
        window.finished_review_numbers = set()
        window.approved_review_numbers = set()
        for n in range(40):
            item = queue_gui.QTreeWidgetItem([str(n), f"PR {n}", "Queued"])
            item.setData(0, Qt.UserRole, str(n))
            item.setData(0, Qt.UserRole + 1, "Queued")
            window.queue.addTopLevelItem(item)
        window.queue.setCurrentItem(window.queue.topLevelItem(0))
        app.processEvents()
        window.queue.verticalScrollBar().setValue(10)
        app.processEvents()
        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        app.processEvents()
        self.assertEqual(window.queue.verticalScrollBar().value(), 10)
        window.queue.close()

    def test_refresh_after_move_preserves_manually_scrolled_viewport(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
        window.queue.resize(400, 120)
        window.queue.show()
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.apply_monitor_activity_to_queue = lambda: None
        window.queue_move_rows = lambda direction: queue_gui.QueueWindow.queue_move_rows(window, direction)
        status = "Queued PRs:\n" + "".join(f"  #{n} PR {n}\n" for n in range(40))
        queue_gui.QueueWindow.populate_queue(window, status)
        app.processEvents()
        window.queue.setCurrentItem(window.queue.topLevelItem(20))
        queue_gui.QueueWindow.move_selected(window, 1, to_edge=True)
        app.processEvents()
        window.queue.verticalScrollBar().setValue(10)
        app.processEvents()
        before = window.queue.verticalScrollBar().value()
        queue_gui.QueueWindow.populate_queue(window, status)
        app.processEvents()
        self.assertEqual(window.queue.verticalScrollBar().value(), before)
        window.queue.close()

    def test_queue_order_follows_saved_order_and_keeps_hidden_prs(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            order_file = root / "order.txt"
            # PR 7 is in review, so the queue does not show it.
            order_file.write_text("7\n2\n1\n")
            window = Mock()
            window.queue = queue_gui.QTreeWidget()
            window.new_items_at_top = queue_gui.QCheckBox()
            window.monitor_activity = None
            window.selected_repo.return_value = "example/repo"
            window.monitor_host.return_value = ""
            window.queue_order_file.return_value = order_file
            window.new_items_at_top_file.return_value = root / "new-items-at-top"
            window.save_order = lambda: queue_gui.QueueWindow.save_order(window)
            shown = lambda: [window.queue.topLevelItem(i).text(0) for i in range(window.queue.topLevelItemCount())]
            with patch.object(queue_gui_status, "STATE_ROOT", root), patch.object(queue_gui_settings, "STATE_ROOT", root):
                # A toggle during initial loading must not erase saved order.
                queue_gui.QueueWindow.new_items_at_top_changed(window, True)
                self.assertEqual(order_file.read_text(), "7\n2\n1\n")
                # The monitor placed new PR 3; its status predates the saved order.
                queue_gui.QueueWindow.populate_queue(window, "Queued PRs:\n  #3 New\n  #1 First\n  #2 Second\n")
                self.assertEqual(shown(), ["#3", "#2", "#1"])
                queue_gui.QueueWindow.new_items_at_top_changed(window, False)
                self.assertEqual(order_file.read_text().split(), ["7", "3", "2", "1"])
                queue_gui.QueueWindow.populate_queue(
                    window, "Queued PRs:\n  #3 New\n  #2 Second\n  #1 First\n  #4 Newer\n")
                self.assertEqual(shown(), ["#3", "#2", "#1", "#4"])
        app.processEvents()

    def test_saving_the_order_keeps_the_slot_of_the_pr_being_checked(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            order_file = root / "order.txt"
            order_file.write_text("1\n2\n3\n")
            window = Mock()
            window.queue = queue_gui.QTreeWidget()
            window.selected_repo.return_value = "example/repo"
            window.monitor_host.return_value = ""
            window.queue_order_file.return_value = order_file
            # The monitor checks #3, so the window shows it first.
            for number, status in (("3", "Checking availability"), ("2", "Queued"), ("1", "Queued")):
                item = queue_gui.QTreeWidgetItem([f"#{number}", "", status])
                item.setData(0, Qt.UserRole, number)
                item.setData(0, Qt.UserRole + 1, status)
                window.queue.addTopLevelItem(item)
            with patch.object(queue_gui_status, "STATE_ROOT", root):
                queue_gui.QueueWindow.save_order(window)
            self.assertEqual(order_file.read_text().split(), ["2", "1", "3"])
        app.processEvents()

    def test_repository_list_marks_projects_with_a_running_monitor(self):
        app = QApplication.instance() or QApplication([])
        import queue_gui_icons
        window = Mock()
        window.repo_combo = queue_gui.QComboBox()
        window.repo_combo.addItems(["me/local", "me/remote", "me/stopped"])
        window.repo_icons.icon = queue_gui_icons.initials_icon
        window.running_repos = set()
        running = {"me/local": 11, "me/remote": 22}
        window.monitor_pid = lambda repo: running.get(repo)
        window.monitor_host = lambda repo: "pi" if repo == "me/remote" else ""
        for name in ("repo_display_icon", "set_repo_item_icon", "repos_with_running_monitor"):
            setattr(window, name, getattr(queue_gui.QueueWindow, name).__get__(window))
        icons = lambda: [window.repo_combo.itemIcon(i).pixmap(64, 64).toImage() for i in range(3)]
        tips = lambda: [window.repo_combo.itemData(i, Qt.ToolTipRole) for i in range(3)]
        plain = [queue_gui_icons.initials_icon(repo).pixmap(64, 64).toImage()
                 for repo in ("me/local", "me/remote", "me/stopped")]
        queue_gui.QueueWindow.apply_repo_icons(window, [])
        self.assertEqual(window.running_repos, {"me/local", "me/remote"})
        self.assertEqual(tips(), ["Monitor running", "Monitor running on pi", None])
        self.assertEqual([a == b for a, b in zip(icons(), plain)], [False, False, True])
        del running["me/local"]
        queue_gui.QueueWindow.update_running_indicators(window)
        self.assertEqual(tips(), [None, "Monitor running on pi", None])
        self.assertEqual(icons()[0], plain[0])
        app.processEvents()

    def test_rename_points_the_windows_own_records_at_the_new_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "repository-order.txt").write_text("me/a\nme/Old\n")
            (root / "repositories.txt").write_text("me/old\nme/new\nme/a\n")
            (root / "selected-repo").write_text("me/old\n")
            (root / "repo-icons").mkdir()
            (root / "repo-icons/me__old.json").write_text('{"choice": "initials"}')
            (root / "remote-monitors").mkdir()
            (root / "remote-monitors/me__old-order.txt").write_text("1\n")
            with patch.object(queue_gui_common, "STATE_ROOT", root), \
                    patch.object(queue_gui, "REPOSITORY_CACHE_FILE", root / "repositories.txt"), \
                    patch.object(queue_gui, "SELECTED_REPO_FILE", root / "selected-repo"), \
                    patch.object(queue_gui, "REMOTE_MIRROR_ROOT", root / "remote-monitors"):
                queue_gui.rename_gui_state("me/old", "me/new")
            self.assertEqual((root / "repository-order.txt").read_text(), "me/a\nme/new\n")
            self.assertEqual((root / "repositories.txt").read_text(), "me/new\nme/a\n")
            self.assertEqual((root / "selected-repo").read_text(), "me/new\n")
            self.assertEqual((root / "repo-icons/me__new.json").read_text(), '{"choice": "initials"}')
            self.assertEqual(list((root / "remote-monitors").iterdir()), [])

    def test_entering_a_renamed_repository_offers_to_move_it(self):
        window = Mock()
        window.pending_repository = "me/old"
        window.repo_validation_process.readAllStandardOutput.return_value = b""
        window.repo_validation_process.readAllStandardError.return_value = (
            b"Repository name is me/new, not me/old.\n")
        queue_gui.QueueWindow.repository_validation_finished(window, 1)
        window.offer_rename.assert_called_once_with("me/old", "me/new")

    def test_queue_shows_estimated_review_start_per_position(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setColumnCount(4)
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.format_day = lambda local: queue_gui.QueueWindow.format_day(window, local)
        window.format_time = lambda local: queue_gui.QueueWindow.format_time(window, local)
        window.apply_review_estimates = lambda: queue_gui.QueueWindow.apply_review_estimates(window)
        now = QDateTime.currentSecsSinceEpoch()
        status = (
            "Active reviews:\n  #7 Reviewing\nQueued PRs:\n  #7 Reviewing (in progress)\n"
            f"  #1 First\n  #2 Second\n  #3 Third\nEstimated review starts: {now - 5} {now + 3600}\n"
            f"PRs opened: 7={now - 30} 1={now - 3 * 3600 - 5} 2={now - 9 * 86400}\n"
        )
        queue_gui.QueueWindow.populate_queue(window, status)
        rows = [window.queue.topLevelItem(i) for i in range(4)]
        self.assertEqual([row.text(4) for row in rows], ["just now", "3 hours ago", "9 days ago", ""])
        self.assertTrue(rows[0].toolTip(4).startswith("Opened today at "))
        self.assertEqual([row.text(0) for row in rows], ["#7", "#1", "#2", "#3"])
        self.assertEqual(rows[0].text(3), "")
        self.assertEqual(rows[1].toolTip(3), "Estimated review start: now")
        later = QDateTime.fromSecsSinceEpoch(now + 3600)
        self.assertTrue(rows[2].text(3).endswith(queue_gui.QueueWindow.format_time(window, later)))
        self.assertEqual(rows[2].toolTip(3), "Estimated review start: in 1h 0m")
        self.assertEqual(rows[3].text(3), "")
        # A moved PR takes the estimate of its new position.
        window.queue.insertTopLevelItem(1, window.queue.takeTopLevelItem(2))
        queue_gui.QueueWindow.apply_review_estimates(window)
        self.assertEqual(window.queue.topLevelItem(1).text(0), "#2")
        self.assertEqual(window.queue.topLevelItem(1).toolTip(3), "Estimated review start: now")
        self.assertEqual(window.queue.topLevelItem(2).toolTip(3), "Estimated review start: in 1h 0m")
        app.processEvents()

    def test_table_title_counts_rows_once_the_table_is_long(self):
        app = QApplication.instance() or QApplication([])
        tree = queue_gui.QTreeWidget()
        row = queue_gui.counted_label("Queue", tree)
        container = queue_gui.QWidget()
        container.setLayout(row)
        badge = row.itemAt(1).widget()
        for n in range(5):
            tree.addTopLevelItem(queue_gui.QTreeWidgetItem([str(n)]))
        self.assertTrue(badge.isHidden())
        tree.addTopLevelItem(queue_gui.QTreeWidgetItem(["5"]))
        self.assertFalse(badge.isHidden())
        self.assertEqual(badge.text(), "6")
        tree.takeTopLevelItem(0)
        self.assertTrue(badge.isHidden())
        tree.clear()
        self.assertEqual(badge.text(), "0")
        app.processEvents()

    def test_live_monitor_row_keeps_its_estimate_and_opened_time(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setColumnCount(5)
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.format_day = lambda local: queue_gui.QueueWindow.format_day(window, local)
        window.format_time = lambda local: queue_gui.QueueWindow.format_time(window, local)
        window.apply_review_estimates = lambda: queue_gui.QueueWindow.apply_review_estimates(window)
        window.apply_monitor_activity_to_queue = lambda: queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        now = QDateTime.currentSecsSinceEpoch()
        queue_gui.QueueWindow.populate_queue(window, (
            f"Queued PRs:\n  #1 First\n  #2 Second\nEstimated review starts: {now + 60} {now + 1800}\n"
            f"PRs opened: 1={now - 7200} 2={now - 3600}\n"
        ))
        # The monitor checks the second PR first; it moves to the top.
        window.monitor_activity = ("checking", "2", "Second", 0)
        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        live = window.queue.topLevelItem(0)
        self.assertEqual((live.text(0), live.text(2), live.text(4)), ("#2", "Checking availability", "1 hour ago"))
        self.assertEqual(live.toolTip(3), "Estimated review start: in 1 minute")
        app.processEvents()

    def test_queue_shows_prs_held_for_other_bots(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setColumnCount(4)
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.format_day = lambda local: queue_gui.QueueWindow.format_day(window, local)
        window.format_time = lambda local: queue_gui.QueueWindow.format_time(window, local)
        window.apply_review_estimates = lambda: queue_gui.QueueWindow.apply_review_estimates(window)
        now = QDateTime.currentSecsSinceEpoch()
        status = (
            "Queued PRs:\n  #2 Ready\n"
            "  #1 Fix (sync) (waiting for other bots: 1 unresolved thread from cubic-dev-ai)\n"
            f"Estimated review starts: {now - 5}\n"
        )
        queue_gui.QueueWindow.populate_queue(window, status)
        ready, held = (window.queue.topLevelItem(i) for i in range(2))
        self.assertEqual([held.text(1), held.text(2)], ["Fix (sync)", "Waiting for bots"])
        self.assertEqual(
            held.toolTip(2), "Not asking CodeRabbit yet: 1 unresolved thread from cubic-dev-ai")
        self.assertEqual(ready.toolTip(3), "Estimated review start: now")
        self.assertEqual(held.text(3), "")
        # A held PR can still be reordered.
        window.queue.setCurrentItem(held)
        self.assertEqual(queue_gui.QueueWindow.queue_move_rows(window, -1), [1])
        app.processEvents()

    def test_move_buttons_scroll_selected_prs_into_view(self):
        app = QApplication.instance() or QApplication([])
        for offset, to_edge, selected in (
            (-1, True, [10, 11]), (1, True, [10, 11]),
            (-1, False, [3, 25]), (1, False, [3, 25]),
        ):
            with self.subTest(offset=offset, to_edge=to_edge, selected=selected):
                window = Mock()
                window.queue = queue_gui.QTreeWidget()
                window.queue.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
                window.queue.resize(400, 120)
                for number in range(30):
                    item = queue_gui.QTreeWidgetItem([str(number)])
                    item.setData(0, Qt.UserRole + 1, "Queued")
                    window.queue.addTopLevelItem(item)
                window.queue.show()
                window.queue.setCurrentItem(window.queue.topLevelItem(selected[0]))
                for row in selected:
                    window.queue.topLevelItem(row).setSelected(True)
                window.queue.verticalScrollBar().setValue(10)
                app.processEvents()
                window.queue_move_rows = lambda direction: queue_gui.QueueWindow.queue_move_rows(window, direction)
                queue_gui.QueueWindow.move_selected(window, offset, to_edge=to_edge)
                app.processEvents()
                items = sorted(window.queue.selectedItems(), key=window.queue.indexOfTopLevelItem)
                visible_items = items if to_edge else [items[0] if offset < 0 else items[-1]]
                for item in visible_items:
                    rect = window.queue.visualItemRect(item)
                    self.assertGreaterEqual(rect.top(), 0)
                    self.assertLess(rect.bottom(), window.queue.viewport().height())
                window.queue.close()

    def test_move_multiple_prs_preserves_order_and_selection(self):
        app = QApplication.instance() or QApplication([])
        for selected, offset, expected, to_edge in (
            ([1, 2], -1, [1, 2, 0, 3, 4], False),
            ([1, 2], 1, [0, 3, 1, 2, 4], False),
            ([1, 3], -1, [1, 0, 3, 2, 4], False),
            ([1, 3], 1, [0, 2, 1, 4, 3], False),
            ([0, 3], -1, [0, 1, 3, 2, 4], False),
            ([1, 4], 1, [0, 2, 1, 3, 4], False),
            ([1, 3], -1, [1, 3, 0, 2, 4], True),
            ([1, 3], 1, [0, 2, 4, 1, 3], True),
            ([3], -1, [3, 0, 1, 2, 4], True),
            ([1], 1, [0, 2, 3, 4, 1], True),
        ):
            with self.subTest(selected=selected, offset=offset):
                window = Mock()
                window.queue = queue_gui.QTreeWidget()
                window.queue.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
                for number in range(5):
                    item = queue_gui.QTreeWidgetItem([f"#{number}", "Title", "Queued"])
                    item.setData(0, Qt.UserRole, str(number))
                    item.setData(0, Qt.UserRole + 1, "Queued")
                    window.queue.addTopLevelItem(item)
                window.queue.setCurrentItem(window.queue.topLevelItem(selected[0]))
                for index in selected:
                    window.queue.topLevelItem(index).setSelected(True)
                window.queue_move_rows = lambda direction: queue_gui.QueueWindow.queue_move_rows(window, direction)
                queue_gui.QueueWindow.move_selected(window, offset, to_edge=to_edge)
                self.assertEqual(
                    [int(window.queue.topLevelItem(i).data(0, Qt.UserRole)) for i in range(5)],
                    expected,
                )
                self.assertEqual(
                    {int(item.data(0, Qt.UserRole)) for item in window.queue.selectedItems()},
                    set(selected),
                )
                self.assertEqual(window.queue.currentItem().data(0, Qt.UserRole), str(selected[0]))
                window.save_order.assert_called_once()
        app.processEvents()

    def test_multi_move_cannot_cross_active_review_or_move_mixed_selection(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
        for number, status in enumerate(("In progress", "Queued", "Queued")):
            item = queue_gui.QTreeWidgetItem([str(number), "Title", status])
            item.setData(0, Qt.UserRole + 1, status)
            window.queue.addTopLevelItem(item)
        window.queue.topLevelItem(1).setSelected(True)
        window.queue.topLevelItem(2).setSelected(True)
        window.queue_move_rows = lambda direction: queue_gui.QueueWindow.queue_move_rows(window, direction)
        queue_gui.QueueWindow.update_queue_buttons(window)
        window.up_button.setEnabled.assert_called_with(False)
        window.down_button.setEnabled.assert_called_with(False)
        window.top_button.setEnabled.assert_called_with(False)
        window.bottom_button.setEnabled.assert_called_with(False)
        queue_gui.QueueWindow.move_selected(window, -1, to_edge=True)
        window.save_order.assert_not_called()
        window.queue.topLevelItem(0).setSelected(True)
        self.assertEqual(window.queue_move_rows(1), [])
        window.queue.clearSelection()
        queue_gui.QueueWindow.update_queue_buttons(window)
        window.up_button.setEnabled.assert_called_with(False)
        app.processEvents()

    def test_refresh_and_live_overlay_preserve_multiple_selected_prs(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setSelectionMode(queue_gui.QTreeWidget.ExtendedSelection)
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.apply_monitor_activity_to_queue = lambda: queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        status = "Queued PRs:\n  #1 First\n  #2 Second\n  #3 Third\n"
        queue_gui.QueueWindow.populate_queue(window, status)
        window.queue.topLevelItem(2).setSelected(True)
        queue_gui.QueueWindow.populate_queue(window, status)
        self.assertEqual({item.data(0, Qt.UserRole) for item in window.queue.selectedItems()}, {"1", "3"})
        window.monitor_activity = ("reviewing", "3", "Third", 0)
        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        self.assertEqual({item.data(0, Qt.UserRole) for item in window.queue.selectedItems()}, {"1", "3"})
        app.processEvents()

    def test_idle_monitor_keeps_active_reviews_in_progress(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = ("idle", "", "", 0)
        window.selected_repo.return_value = ""
        window.apply_monitor_activity_to_queue = lambda: queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        status = "Active reviews:\n  #1 First\nQueued PRs:\n  #1 First (in progress)\n  #2 Second\n"
        queue_gui.QueueWindow.populate_queue(window, status)
        self.assertEqual(
            [window.queue.topLevelItem(index).text(2) for index in range(2)],
            ["In progress", "Queued"],
        )
        window.monitor_activity = ("checking", "2", "Second", 0)
        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        window.monitor_activity = ("idle", "", "", 0)
        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        statuses = {
            window.queue.topLevelItem(index).data(0, Qt.UserRole): window.queue.topLevelItem(index).text(2)
            for index in range(window.queue.topLevelItemCount())
        }
        self.assertEqual(statuses, {"1": "In progress", "2": "Queued"})
        app.processEvents()

    def test_requeue_setting_inherits_old_choice_once_then_stays_independent(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            setting = Path(directory) / "requeued-items-at-top"
            window = Mock()
            window.new_items_at_top = queue_gui.QCheckBox()
            window.new_items_at_top.setChecked(False)
            window.requeued_items_at_top = queue_gui.QCheckBox()
            window.requeued_items_at_top_file.return_value = setting

            queue_gui.QueueWindow.load_requeued_items_at_top(window, "example/repo")
            self.assertFalse(window.requeued_items_at_top.isChecked())
            self.assertEqual(setting.read_text(), "0\n")

            window.new_items_at_top.setChecked(True)
            queue_gui.QueueWindow.load_requeued_items_at_top(window, "example/repo")
            self.assertFalse(window.requeued_items_at_top.isChecked())
            app.processEvents()

    def test_source_checkout_finds_moved_app_icon(self):
        self.assertTrue(queue_gui_common.APP_ICON_PATH.is_file())
        self.assertFalse(queue_gui.app_icon().isNull())

    def test_delegated_review_mode_preserves_saved_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            setting = Path(directory) / "merge-after-delegation"
            window = Mock()
            window.merge_after_delegation_file.return_value = setting
            self.assertEqual(
                queue_gui.QueueWindow.post_delegation_review_mode(window, "example/repo"),
                "1",
            )
            setting.write_text("0\n")
            self.assertEqual(
                queue_gui.QueueWindow.post_delegation_review_mode(window, "example/repo"),
                "0",
            )
            setting.write_text("agent\n")
            self.assertEqual(
                queue_gui.QueueWindow.post_delegation_review_mode(window, "example/repo"),
                "agent",
            )

    def test_approval_dialog_saves_agent_review_choice(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            window = queue_gui.QMainWindow()
            window.selected_repo = lambda: "example/repo"
            window.show_transient_status = Mock()
            for name in (
                "auto_merge_file", "merge_method_file", "delete_branch_file",
                "merge_after_delegation_file", "merge_after_approval_file",
                "merge_admin_file", "archive_after_merge_file", "resolve_merge_conflicts_file",
            ):
                setattr(window, name, lambda repo, name=name: Path(directory) / name)
            window.post_delegation_review_mode = lambda repo: (
                queue_gui.QueueWindow.post_delegation_review_mode(window, repo)
            )

            def choose_agent(dialog):
                conflict_box = next(
                    box for box in dialog.findChildren(queue_gui.QCheckBox)
                    if 'resolve merge conflicts' in box.text()
                )
                self.assertTrue(conflict_box.isChecked())
                self.assertFalse(conflict_box.isEnabled())
                enabled_box = next(
                    box for box in dialog.findChildren(queue_gui.QCheckBox)
                    if box.text() == 'Automatically merge pull requests'
                )
                enabled_box.setChecked(True)
                self.assertTrue(conflict_box.isEnabled())
                conflict_box.setChecked(False)
                review_select = next(
                    combo for combo in dialog.findChildren(queue_gui.QComboBox)
                    if combo.findData("agent") >= 0
                )
                self.assertEqual(review_select.count(), 3)
                review_select.setCurrentIndex(review_select.findData("agent"))
                return QDialog.Accepted

            with patch.object(QDialog, "exec", choose_agent):
                queue_gui.QueueWindow.configure_auto_merge(window)

            self.assertEqual(
                (Path(directory) / "merge_after_delegation_file").read_text(),
                "agent\n",
            )
            self.assertEqual(
                (Path(directory) / "resolve_merge_conflicts_file").read_text(), "0\n"
            )
            app.processEvents()

    def test_switch_to_uncached_repository_clears_both_tables_before_refresh(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            window = Mock()
            window.queue = queue_gui.QTreeWidget()
            window.tasks = queue_gui.QTreeWidget()
            window.queue.addTopLevelItem(queue_gui.QTreeWidgetItem(["#1", "old queue"]))
            window.tasks.addTopLevelItem(queue_gui.QTreeWidgetItem(["#2", "old review"]))
            window.status_cache_file.return_value = Path(directory) / "uncached-status.txt"
            window.load_cached_status = lambda repo: queue_gui.QueueWindow.load_cached_status(window, repo)
            window.active_reviews = [("1", "old queue")]
            window.finished_review_numbers = {"2"}
            window.has_queued_reviews = True

            with patch.object(queue_gui, "STATE_ROOT", Path(directory)), patch.object(
                queue_gui, "SELECTED_REPO_FILE", Path(directory) / "selected-repo"
            ):
                queue_gui.QueueWindow.activate_repo(window, "new/repo")

            self.assertEqual(window.queue.topLevelItemCount(), 0)
            self.assertEqual(window.tasks.topLevelItemCount(), 0)
            window.refresh.assert_called_once_with()
            app.processEvents()

    def test_old_repository_refresh_cannot_fill_new_repository_tables(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_repo = "old/repo"
        window.selected_repo.return_value = "new/repo"
        window.status_process.readAllStandardOutput.return_value = (
            b"Repository: old/repo\nQueued PRs:\n  #1 old PR\n"
        )
        window.status_process.readAllStandardError.return_value = b""

        queue_gui.QueueWindow.status_finished(window, 0)

        window.populate_queue.assert_not_called()
        window.populate_tasks.assert_not_called()
        window.refresh.assert_called_once_with()

    def test_refresh_during_repository_switch_cannot_fill_previous_tables(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_repo = "new/repo"
        window.displayed_repo = "old/repo"
        window.status_monitor_signature = None
        window.status_completion_signature = None
        window.monitor_state_file.return_value = Path("/nonexistent-monitor-state")
        window.review_completion_file.return_value = Path("/nonexistent-completion")
        window.selected_repo.return_value = "new/repo"
        window.status_process.readAllStandardOutput.return_value = (
            b"Repository: new/repo\nQueued PRs:\n  #2 new PR\n"
        )
        window.status_process.readAllStandardError.return_value = b""

        queue_gui.QueueWindow.status_finished(window, 0)

        window.populate_queue.assert_not_called()
        window.populate_tasks.assert_not_called()

    def test_status_result_for_other_repository_is_never_cached_or_displayed(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_repo = "new/repo"
        window.displayed_repo = "new/repo"
        window.selected_repo.return_value = "new/repo"
        window.status_monitor_signature = None
        window.monitor_state_file.return_value = Path("/nonexistent-monitor-state")
        window.status_process.readAllStandardOutput.return_value = (
            b"Repository: old/repo\nQueued PRs:\n  #42 old PR\n"
        )
        window.status_process.readAllStandardError.return_value = b""

        queue_gui.QueueWindow.status_finished(window, 0)

        window.save_status_cache.assert_not_called()
        window.populate_queue.assert_not_called()

    def test_finished_status_applies_before_monitor_update_can_start_new_refresh(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_repo = "old/repo"
        window.displayed_repo = "old/repo"
        window.selected_repo.return_value = "old/repo"
        window.status_monitor_signature = None
        window.status_completion_signature = None
        window.monitor_state_file.return_value = Path("/nonexistent-monitor-state")
        window.review_completion_file.return_value = Path("/nonexistent-completion")
        window.status_process.readAllStandardOutput.return_value = (
            b"Repository: old/repo\nQueued PRs:\n  #42 old PR\n"
        )
        window.status_process.readAllStandardError.return_value = b""
        window.update_monitor_state.side_effect = lambda: setattr(
            window, "status_repo", "new/repo"
        )

        queue_gui.QueueWindow.status_finished(window, 0)

        window.save_status_cache.assert_called_once_with(
            "old/repo", "Repository: old/repo\nQueued PRs:\n  #42 old PR"
        )

    def test_changing_repository_text_hides_previous_tables_immediately(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        window.repo_combo.setEditText("old/repo")
        window.displayed_repo = "old/repo"
        window.queue.addTopLevelItem(queue_gui.QTreeWidgetItem(["#42", "old PR"]))
        window.tasks.addTopLevelItem(queue_gui.QTreeWidgetItem(["#43", "old review"]))

        window.repo_combo.setEditText("new/repo")

        self.assertEqual(window.queue.topLevelItemCount(), 0)
        self.assertEqual(window.tasks.topLevelItemCount(), 0)
        window.close()
        app.processEvents()

    def test_running_reviews_badge_count_when_parallel(self):
        app = QApplication.instance() or QApplication([])
        soon = queue_gui.QDateTime.currentDateTime().addSecs(12 * 60)
        for active, next_review_at, label, count in [
            ([("1", "One")], None, "", 0),
            ([("1", "One"), ("2", "Two")], None, "", 2),
            ([("1", "One"), ("2", "Two")], soon, "12m", 0),
        ]:
            with self.subTest(active=len(active), countdown=bool(next_review_at)):
                window = Mock()
                window.base_window_title = "CodeRabbit Review Queue"
                window.status_loading_repo = None
                window.monitor_activity = None
                window.selected_repo.return_value = "example/repo"
                window.active_reviews = active
                window.has_queued_reviews = next_review_at is not None
                window.next_review_at = next_review_at
                window.format_expiry.return_value = "Today"
                window.quota_request = None
                queue_gui.QueueWindow.update_countdown_display(window)
                state, _tooltip, drawn_label, drawn_count = window.set_tray_state.call_args.args
                self.assertEqual((state, drawn_label, drawn_count), ("reviewing", label, count))
                status_line = window.timer_label.setText.call_args.args[0]
                if next_review_at is None:
                    self.assertTrue(status_line.startswith("Next review: — · Review"), status_line)
                else:
                    self.assertTrue(status_line.startswith("Next review: Today · Reviews in progress"), status_line)
        app.processEvents()

    def test_live_monitor_phase_keeps_other_running_reviews_in_status(self):
        for activity, expected, tray in [
            (("reviewing", "3", "Three", 0), "Next review: — · Reviews in progress (#3, #1, #2)", "reviewing"),
            (("reviewing", "1", "One", 0), "Next review: — · Reviews in progress (#1, #2)", "reviewing"),
            (("checking", "4", "Four", 0),
             "Next review: Checking availability for #4 · Reviews in progress (#1, #2)", "busy"),
            (("triggering", "2", "Two", 0),
             "Next review: Triggering review on #2 · Review in progress on #1", "busy"),
        ]:
            with self.subTest(activity=activity):
                window = Mock()
                window.base_window_title = "CodeRabbit Review Queue"
                window.status_loading_repo = None
                window.monitor_activity = activity
                window.selected_repo.return_value = "example/repo"
                window.active_reviews = [("1", "One"), ("2", "Two")]
                window.has_queued_reviews = False
                window.quota_request = None
                queue_gui.QueueWindow.update_countdown_display(window)
                window.timer_label.setText.assert_called_once_with(expected)
                self.assertEqual(window.set_tray_state.call_args.args[0], tray)

    def test_running_reviews_status_mentions_available_queue(self):
        for pid, expected in [(123, "Available now"), (None, "Availability unknown")]:
            with self.subTest(monitor=pid):
                window = Mock()
                window.base_window_title = "CodeRabbit Review Queue"
                window.status_loading_repo = None
                window.monitor_activity = None
                window.selected_repo.return_value = "example/repo"
                window.active_reviews = [("1", "One"), ("2", "Two")]
                window.has_queued_reviews = True
                window.next_review_at = None
                window.monitor_pid.return_value = pid
                window.quota_request = None
                queue_gui.QueueWindow.update_countdown_display(window)
                window.timer_label.setText.assert_called_once_with(
                    f"Next review: {expected} · Reviews in progress (#1, #2)"
                )

    def test_check_now_offered_in_countdown_menu_only_while_a_running_monitor_waits(self):
        later = queue_gui.QDateTime.currentDateTime().addSecs(53 * 60)
        for queued, next_review_at, activity, pid, visible in [
            (True, later, ("waiting", "", "", 0), 123, True),
            (True, later, ("waiting", "", "", 0), None, False),
            (True, later, ("checking", "4", "Four", 0), 123, False),
            (True, later, ("checking", "4", "Four", 0), None, False),
            (True, None, None, 123, False),
            (False, later, None, 123, False),
        ]:
            with self.subTest(queued=queued, later=bool(next_review_at), activity=activity, pid=pid):
                window = Mock()
                window.base_window_title = "CodeRabbit Review Queue"
                window.status_loading_repo = None
                window.monitor_activity = activity
                window.selected_repo.return_value = "example/repo"
                window.active_reviews = []
                window.has_queued_reviews = queued
                window.next_review_at = next_review_at
                window.monitor_pid.return_value = pid
                window.format_expiry.return_value = "Today"
                window.quota_request = None
                queue_gui.QueueWindow.update_countdown_display(window)
                self.assertIs(window.can_check_quota, visible)
                checking = activity is not None and activity[0] == "checking" and pid is not None
                self.assertIs(window.can_cancel_quota_check, checking)
                tooltip = window.timer_label.setToolTip.call_args.args[0]
                self.assertEqual(tooltip.startswith("Right-click"), visible or checking)
                self.assertEqual("cancel" in tooltip, checking)

    def test_quota_menu_stays_disabled_until_the_monitor_picks_up_the_request(self):
        later = queue_gui.QDateTime.currentDateTime().addSecs(53 * 60)
        waiting = ("waiting", "", "", later.toSecsSinceEpoch())
        checking = ("checking", "4", "Four", 0)
        window = Mock()
        window.base_window_title = "CodeRabbit Review Queue"
        window.status_loading_repo = None
        window.selected_repo.return_value = "example/repo"
        window.active_reviews = []
        window.has_queued_reviews = True
        window.next_review_at = later
        window.monitor_pid.return_value = 123
        window.format_expiry.return_value = "Today"
        window.monitor_activity = waiting
        window.request_quota_action = partial(queue_gui.QueueWindow.request_quota_action, window)
        with patch.object(queue_gui_status.QProcess, "startDetached") as start:
            queue_gui.QueueWindow.check_quota_now(window)
        start.assert_called_once_with(queue_gui_status.SCRIPT, ["--repo", "example/repo", "--check-quota-now"])
        # The countdown ticks before the monitor answers; the entry stays off.
        queue_gui.QueueWindow.update_countdown_display(window)
        self.assertFalse(window.can_check_quota)
        window.monitor_activity = checking
        queue_gui.QueueWindow.update_countdown_display(window)
        self.assertIsNone(window.quota_request)
        self.assertTrue(window.can_cancel_quota_check)

        with patch.object(queue_gui_status.QProcess, "startDetached") as start:
            queue_gui.QueueWindow.cancel_quota_check(window)
        start.assert_called_once_with(
            queue_gui_status.SCRIPT, ["--repo", "example/repo", "--cancel-quota-check"])
        queue_gui.QueueWindow.update_countdown_display(window)
        self.assertFalse(window.can_cancel_quota_check)
        # A request the monitor never picks up stops blocking the menu.
        with patch.object(queue_gui_status.time, "monotonic",
                          return_value=window.quota_request[2] + 1):
            queue_gui.QueueWindow.update_countdown_display(window)
        self.assertTrue(window.can_cancel_quota_check)

    def test_countdown_menu_checks_coderabbit_now_or_cancels_the_check(self):
        app = QApplication.instance() or QApplication([])
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                window = Mock()
                window.timer_label = queue_gui.QLabel("Next review: Today at 16:52")
                window.can_check_quota = enabled
                window.can_cancel_quota_check = not enabled
                with patch.object(queue_gui_status.QMenu, "popup"):
                    queue_gui.QueueWindow.show_countdown_menu(window, queue_gui_status.QPoint(0, 0))
                menu = window.timer_label.findChild(queue_gui_status.QMenu)
                action, cancel = menu.actions()
                self.assertEqual(action.text(), "Check CodeRabbit now")
                self.assertEqual(action.isEnabled(), enabled)
                self.assertEqual(cancel.text(), "Cancel CodeRabbit check")
                self.assertEqual(cancel.isEnabled(), not enabled)
                (action if enabled else cancel).trigger()
                if enabled:
                    window.check_quota_now.assert_called_once()
                else:
                    window.cancel_quota_check.assert_called_once()
                menu.deleteLater()
        app.processEvents()

    def test_running_review_while_status_loads_says_so(self):
        window = Mock()
        window.base_window_title = "CodeRabbit Review Queue"
        window.status_loading_repo = "example/repo"
        window.monitor_activity = ("reviewing", "3", "Three", 0)
        window.selected_repo.return_value = "example/repo"
        window.active_reviews = []
        window.has_queued_reviews = False
        window.quota_request = None
        queue_gui.QueueWindow.update_countdown_display(window)
        window.timer_label.setText.assert_called_once_with(
            "Next review: Loading status… · Review in progress on #3"
        )

    def test_uncached_repository_shows_loading_instead_of_old_availability(self):
        window = Mock()
        window.base_window_title = "CodeRabbit Review Queue"
        window.status_loading_repo = "new/repo"
        window.monitor_activity = None
        window.selected_repo.return_value = "new/repo"
        window.active_reviews = []

        window.quota_request = None
        queue_gui.QueueWindow.update_countdown_display(window)

        window.timer_label.setText.assert_called_once_with(
            "Next review: Loading status…"
        )
        window.set_tray_state.assert_called_once_with(
            "busy", "new/repo\nLoading status…"
        )

    def test_tray_states_render_distinct_icons(self):
        app = QApplication.instance() or QApplication([])
        from queue_gui_tray import render_tray_icon
        images = {
            key: render_tray_icon(*key).toImage()
            for key in [
                ("countdown", "12m", 0, 0.0),
                ("countdown", "1h 5m", 0, 0.0),
                ("available", "", 0, 0.0),
                ("stopped", "", 0, 0.0),
                ("busy", "", 0, 0.0),
                ("busy", "", 0, 0.7),
                ("reviewing", "", 0, 0.0),
                ("reviewing", "", 0, 0.3),
                ("reviewing", "", 2, 0.0),
                ("reviewing", "12m", 0, 0.0),
            ]
        }
        self.assertEqual(len({image.bits().tobytes() for image in images.values()}), len(images))
        stopped = images[("stopped", "", 0, 0.0)]
        rabbit = stopped.pixelColor(20, 32)
        self.assertEqual(rabbit.red(), rabbit.green())
        self.assertLess(rabbit.alpha(), 255)
        app.processEvents()

    def test_animated_tray_state_runs_timer_only_while_needed(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.tray_state = None
        window.tray_animation_timer = queue_gui.QTimer()
        window.draw_tray_icon = lambda: queue_gui.QueueWindow.draw_tray_icon(window)
        queue_gui.QueueWindow.set_tray_state(window, "reviewing", "tip", count=2)
        self.assertTrue(window.tray_animation_timer.isActive())
        window.tray_icon.setIcon.assert_called_once()
        queue_gui.QueueWindow.set_tray_state(window, "reviewing", "tip", count=2)
        window.tray_icon.setIcon.assert_called_once()
        queue_gui.QueueWindow.set_tray_state(window, "countdown", "tip", "12m")
        self.assertFalse(window.tray_animation_timer.isActive())
        queue_gui.QueueWindow.set_tray_state(window, "idle", "tip")
        idle_icon = window.tray_icon.setIcon.call_args.args[0]
        self.assertEqual(idle_icon.availableSizes(), queue_gui.app_icon().availableSizes())
        app.processEvents()

    def test_notification_sound_settings_default_to_30_percent(self):
        with tempfile.TemporaryDirectory() as directory:
            window = Mock()
            window.notify_sound_path_file.return_value = Path(directory) / "missing-path"
            window.notify_sound_volume_file.return_value = Path(directory) / "missing-volume"

            self.assertEqual(
                queue_gui.QueueWindow.notify_sound_settings(window, "example/repo"),
                ("", 30),
            )

    def test_notification_sound_settings_clamp_saved_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            path_file = Path(directory) / "sound-path"
            volume_file = Path(directory) / "sound-volume"
            path_file.write_text("/tmp/complete.oga\n")
            volume_file.write_text("140\n")
            window = Mock()
            window.notify_sound_path_file.return_value = path_file
            window.notify_sound_volume_file.return_value = volume_file

            settings = queue_gui.QueueWindow.notify_sound_settings(
                window, "example/repo"
            )

            self.assertEqual(settings, ("/tmp/complete.oga", 100))

    def test_babysit_delegation_prompt_mode_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            mode_file = Path(directory) / "prompt-mode"
            custom_file = Path(directory) / "prompt-custom"
            mode_file.write_text("babysit\n")
            window = Mock()
            window.delegation_prompt_mode_file.return_value = mode_file
            window.delegation_prompt_template_file.return_value = custom_file

            mode, custom = queue_gui.QueueWindow.delegation_prompt_settings(
                window, "example/repo"
            )

            self.assertEqual(mode, "babysit")
            self.assertEqual(custom, "")

    def test_zombie_monitor_is_not_considered_running(self):
        self.assertFalse(queue_gui_common.proc_stat_is_running("1040817 (bash) Z 1 2 3"))
        self.assertTrue(queue_gui_common.proc_stat_is_running("1040817 (bash) S 1 2 3"))

    def test_reused_monitor_pid_is_not_considered_running(self):
        # This test process is alive but is not the queue script.
        self.assertFalse(queue_gui.monitor_is_running(os.getpid()))

    def test_tray_click_hides_visible_window(self):
        window = Mock()
        window.window_is_shown.return_value = True

        queue_gui.QueueWindow.toggle_from_tray(window)

        window.hide.assert_called_once_with()
        window.show_from_tray.assert_not_called()

    def test_tray_click_restores_minimized_window(self):
        window = Mock()
        window.window_is_shown.return_value = False

        queue_gui.QueueWindow.toggle_from_tray(window)

        window.show_from_tray.assert_called_once_with()
        window.hide.assert_not_called()

    def test_tray_menu_action_matches_window_visibility(self):
        window = Mock()
        window.isVisible.return_value = True
        window.isMinimized.return_value = False
        window.any_monitor_running.return_value = False

        queue_gui.QueueWindow.update_tray_window_action(window)

        window.window_action.setText.assert_called_once_with("Hide CodeRabbit queue")
        window.stop_all_monitors_action.setVisible.assert_called_once_with(False)

    def test_tray_stop_all_action_is_visible_with_running_monitor(self):
        window = Mock()
        window.isVisible.return_value = False
        window.isMinimized.return_value = False
        window.any_monitor_running.return_value = True

        queue_gui.QueueWindow.update_tray_window_action(window)

        window.stop_all_monitors_action.setVisible.assert_called_once_with(True)

    def test_tray_project_menu_switches_via_existing_repository_selector(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        window.repo_combo.blockSignals(True)
        window.repo_combo.addItems(["first/repo", "second/repo"])
        window.repo_combo.blockSignals(False)
        window.displayed_repo = "first/repo"
        window.queue.addTopLevelItem(queue_gui.QTreeWidgetItem(["#42", "old PR"]))
        window.hide()
        try:
            window.tray_icon.contextMenu().aboutToShow.emit()
            actions = window.tray_project_menu.actions()
            self.assertEqual([action.text() for action in actions], ["first/repo", "second/repo"])
            self.assertEqual([action.isChecked() for action in actions], [True, False])
            with patch.object(window, "activate_repo") as activate:
                actions[1].trigger()
                activate.assert_called_once_with("second/repo")
            self.assertEqual(window.selected_repo(), "second/repo")
            self.assertEqual(window.repo_combo.currentIndex(), 1)
            self.assertEqual(window.queue.topLevelItemCount(), 0)
            self.assertFalse(window.isVisible())
            window.tray_icon.contextMenu().aboutToShow.emit()
            self.assertEqual([action.isChecked() for action in window.tray_project_menu.actions()], [False, True])
            self.assertEqual(len(window.tray_project_actions.actions()), 2)
        finally:
            window.close()
            app.processEvents()

    def test_tray_project_menu_tracks_repository_list_and_validation(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        try:
            window.update_tray_project_menu()
            self.assertFalse(window.tray_project_menu.isEnabled())
            window.repo_combo.blockSignals(True)
            window.repo_combo.addItems(["first/repo", "first/repo", "stale/repo"])
            window.repo_combo.setEditText("manual/repo")
            window.displayed_repo = "manual/repo"
            window.update_tray_project_menu()
            self.assertEqual([action.text() for action in window.tray_project_menu.actions()],
                             ["first/repo", "stale/repo", "manual/repo"])
            self.assertTrue(window.tray_project_menu.actions()[-1].isChecked())
            window.repo_combo.clear()
            window.repo_combo.addItem("new/repo")
            window.displayed_repo = "new/repo"
            window.update_tray_project_menu()
            self.assertEqual([action.text() for action in window.tray_project_menu.actions()], ["new/repo"])
            window.repo_combo.setEnabled(False)
            window.update_tray_project_menu()
            self.assertFalse(window.tray_project_menu.isEnabled())
            with patch.object(window, "repo_changed") as changed:
                window.select_tray_project("other/repo")
                changed.assert_not_called()
            window.repo_combo.setEnabled(True)
            window.update_tray_project_menu()
            self.assertTrue(window.tray_project_menu.isEnabled())
            with patch.object(window, "repo_changed") as changed:
                window.select_tray_project("new/repo")
                changed.assert_not_called()
        finally:
            window.close()
            app.processEvents()

    def test_recent_complete_status_cache_skips_startup_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "status.txt"
            cache.write_text("Repository: example/repo\nQueued PRs:\n  #42 cached\n")
            window = Mock()
            window.status_cache_file.return_value = cache

            fresh = queue_gui.QueueWindow.load_cached_status(
                window, "example/repo"
            )

            self.assertTrue(fresh)
            window.populate_queue.assert_called_once_with(cache.read_text())
            window.populate_tasks.assert_called_once_with(cache.read_text())

    def test_cache_with_other_repository_header_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "status.txt"
            cache.write_text("Repository: old/repo\nQueued PRs:\n  #42 old PR\n")
            window = Mock()
            window.status_cache_file.return_value = cache

            fresh = queue_gui.QueueWindow.load_cached_status(window, "new/repo")

            self.assertFalse(fresh)
            window.populate_queue.assert_not_called()
            window.populate_tasks.assert_not_called()

    def test_status_cache_write_rejects_other_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "status.txt"
            window = Mock()
            window.status_cache_file.return_value = cache

            queue_gui.QueueWindow.save_status_cache(
                window, "new/repo", "Repository: old/repo\nQueued PRs:\n  #42 old PR"
            )

            self.assertFalse(cache.exists())

    def test_old_complete_status_cache_displays_before_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "status.txt"
            cache.write_text("Repository: example/repo\n")
            old = time.time() - 120
            os.utime(cache, (old, old))
            window = Mock()
            window.status_cache_file.return_value = cache

            fresh = queue_gui.QueueWindow.load_cached_status(
                window, "example/repo"
            )

            self.assertFalse(fresh)
            window.populate_queue.assert_called_once_with(cache.read_text())
            window.populate_tasks.assert_called_once_with(cache.read_text())

    def test_review_request_change_invalidates_complete_status_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "status.txt"
            request = Path(directory) / "requests.tsv"
            cache.write_text("Repository: example/repo\n")
            request.write_text("42\thead\t123\n")
            newer = time.time() + 1
            os.utime(request, (newer, newer))
            window = Mock()
            window.status_cache_file.return_value = cache
            window.review_requests_file.return_value = request
            window.monitor_state_file.return_value = Path(directory) / "missing"

            fresh = queue_gui.QueueWindow.load_cached_status(
                window, "example/repo"
            )

            self.assertFalse(fresh)
            window.populate_queue.assert_called_once_with(cache.read_text())

    def test_automatic_refresh_uses_shared_snapshot_cache(self):
        window = Mock()
        window.status_process.state.return_value = QProcess.NotRunning
        window.status_retry_timer.isActive.return_value = False
        window.selected_repo.return_value = "example/repo"
        window.displayed_repo = "example/repo"

        queue_gui.QueueWindow.refresh(window)

        window.status_process.setArguments.assert_called_once_with(
            ["--repo", "example/repo", "--cached-status"]
        )

    def test_manual_refresh_requests_recent_status(self):
        window = Mock()
        window.status_process.state.return_value = QProcess.NotRunning
        window.status_retry_timer.isActive.return_value = False
        window.selected_repo.return_value = "example/repo"
        window.displayed_repo = "example/repo"

        queue_gui.QueueWindow.refresh(window, manual=True)

        window.status_process.setArguments.assert_called_once_with(
            ["--repo", "example/repo", "--status"]
        )

    def test_ssh_hosts_exclude_patterns_and_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            config.write_text(
                "Host desktop *.example !blocked\n"
                "Host laptop desktop\n"
            )
            self.assertEqual(
                queue_gui_common.ssh_config_hosts(config),
                ["desktop", "laptop"],
            )

    def test_helper_that_fails_to_start_still_reports_completion(self):
        QApplication.instance() or QApplication([])
        process = QProcess()
        finished = Mock()
        queue_gui.connect_process(process, finished)
        process.setProgram("/nonexistent/coderabbit-review-queue")
        process.start()
        process.waitForStarted(1000)
        QApplication.processEvents()
        finished.assert_called_once_with(-1)

    def test_differently_cased_listed_repository_reuses_listed_name(self):
        window = Mock()
        window.repo_combo.count.return_value = 1
        window.repo_combo.itemText.return_value = "Example/Repo"

        queue_gui.QueueWindow.repo_changed(window, "example/repo")

        window.activate_repo.assert_called_once_with("Example/Repo")
        window.repo_validation_process.start.assert_not_called()

    def test_status_ownership_ignores_repository_casing(self):
        self.assertTrue(queue_gui_common.status_belongs_to_repo(
            "Repository: example/repo\n", "Example/Repo"))
        self.assertFalse(queue_gui_common.status_belongs_to_repo(
            "Repository: example/other\n", "Example/Repo"))

    def test_validated_repository_uses_canonical_name_from_cli(self):
        window = Mock()
        window.pending_repository = "example/repo"
        window.repo_validation_process.readAllStandardOutput.return_value = b"Example/Repo\n"
        window.repo_validation_process.readAllStandardError.return_value = b""
        window.repo_combo.findText.return_value = -1

        queue_gui.QueueWindow.repository_validation_finished(window, 0)

        window.repo_combo.addItem.assert_called_once_with("Example/Repo")
        window.activate_repo.assert_called_once_with("Example/Repo")

    def test_manual_refresh_during_running_refresh_runs_afterwards(self):
        window = Mock()
        window.status_refresh_pending = False
        window.status_process.state.return_value = QProcess.Running

        queue_gui.QueueWindow.refresh(window, manual=True)
        self.assertTrue(window.status_refresh_pending)

        window.status_process.readAllStandardOutput.return_value = b""
        window.status_process.readAllStandardError.return_value = b""
        queue_gui.QueueWindow.status_finished(window, 0)

        self.assertFalse(window.status_refresh_pending)
        window.refresh.assert_called_once_with(manual=True)
        window.populate_queue.assert_not_called()

    def test_stop_monitor_rechecks_pid_after_confirmation(self):
        window = Mock()
        window.monitor_pid.side_effect = [1234, None]
        with patch.object(queue_gui.QMessageBox, "question", return_value=queue_gui.QMessageBox.Yes), \
             patch.object(queue_gui.os, "killpg") as killpg, \
             patch.object(queue_gui.os, "kill") as kill:
            queue_gui.QueueWindow.stop_monitor(window)
        killpg.assert_not_called()
        kill.assert_not_called()

    def test_stopping_a_monitor_keeps_it_from_starting_after_a_reboot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wanted = root / "me__repo-monitor-wanted"
            wanted.touch()
            window = Mock()
            window.selected_repo.return_value = "me/repo"
            window.monitor_host.return_value = ""
            window.monitor_pid.return_value = 1234
            with patch.object(queue_gui, "STATE_ROOT", root), \
                 patch.object(queue_gui.QMessageBox, "question", return_value=queue_gui.QMessageBox.Yes), \
                 patch.object(queue_gui.os, "killpg") as killpg:
                queue_gui.QueueWindow.stop_monitor(window)
            killpg.assert_called_once()
            self.assertFalse(wanted.exists())

    def test_settings_temp_file_is_unique_for_dotted_repository_names(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "example__site.js-column-state"
            # A suffix-based temp name would be shared by every file of the repo.
            (Path(directory) / "example__site.tmp").mkdir()
            with patch.object(queue_gui, "STATE_ROOT", Path(directory)):
                queue_gui.write_state(target, ["one"])
            self.assertEqual(target.read_text(), "one\n")
        source = "".join(
            (GUI_PATH.parent / name).read_text()
            for name in ("coderabbit-review-queue-gui.py", "queue_gui_settings.py", "queue_gui_status.py")
        )
        self.assertNotIn('with_suffix(".tmp")', source)

    def test_unlisted_repository_is_validated_before_activation(self):
        window = Mock()
        window.repo_combo.count.return_value = 1
        window.repo_combo.itemText.return_value = "example/repo"
        window.repo_validation_process.state.return_value = QProcess.NotRunning

        queue_gui.QueueWindow.repo_changed(window, "example/missing")

        window.activate_repo.assert_not_called()
        window.repo_validation_process.start.assert_called_once_with()

    def test_monitor_state_overrides_expired_countdown(self):
        window = Mock()
        window.monitor_activity = ("checking", "42", "fix the queue", 0)
        window.active_reviews = []
        window.has_queued_reviews = True
        window.selected_repo.return_value = "example/repo"

        window.quota_request = None
        queue_gui.QueueWindow.update_countdown_display(window)

        window.timer_label.setText.assert_called_with(
            "Next review: Checking availability for #42"
        )

    def test_expired_monitor_wait_does_not_claim_availability(self):
        window = Mock()
        window.monitor_activity = ("waiting", "", "", 0)
        window.active_reviews = []
        window.has_queued_reviews = True
        window.selected_repo.return_value = "example/repo"

        window.quota_request = None
        queue_gui.QueueWindow.update_countdown_display(window)

        window.timer_label.setText.assert_called_once_with(
            "Next review: Preparing availability check"
        )

    def test_stopped_monitor_does_not_claim_review_is_available(self):
        window = Mock()
        window.monitor_activity = None
        window.active_reviews = []
        window.has_queued_reviews = True
        window.next_review_at = None
        window.selected_repo.return_value = "example/repo"
        window.monitor_pid.return_value = None

        window.quota_request = None
        queue_gui.QueueWindow.update_countdown_display(window)

        window.timer_label.setText.assert_called_once_with(
            "Next review: Availability unknown"
        )

    def test_request_file_change_triggers_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            request_file = Path(directory) / "requests.tsv"
            request_file.write_text("1\thead\t100\n")
            window = Mock()
            window.selected_repo.return_value = "example/repo"
            window.review_requests_file.return_value = request_file
            window.monitor_state_file.return_value = Path(directory) / "monitor.tsv"
            window.review_completion_file.return_value = Path(directory) / "completion.tsv"
            window.monitor_pid.return_value = None
            window.review_requests_signature = (
                "example/repo",
                queue_gui_common.file_signature(request_file),
                None,
                None,
            )
            window.status_process.state.return_value = QProcess.NotRunning

            request_file.write_text("1\thead\t100\n2\thead\t200\n")
            queue_gui.QueueWindow.refresh_if_review_requests_changed(window)

            window.refresh.assert_called_once_with()
            self.assertEqual(
                window.review_requests_signature,
                ("example/repo", queue_gui_common.file_signature(request_file), None, None),
            )

    def test_completion_marker_moves_stale_active_row_immediately(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "status.txt"
            cache.write_text("stale status")
            marker = root / "completion.tsv"
            marker.write_text("1535\thead\tFinished PR\n")
            window = Mock()
            window.queue = queue_gui.QTreeWidget()
            window.tasks = queue_gui.QTreeWidget()
            window.queue.addTopLevelItem(
                queue_gui.QTreeWidgetItem(["#1535", "Finished PR", "In progress"])
            )
            window.queue.topLevelItem(0).setData(0, Qt.UserRole, "1535")
            window.active_reviews = [("1535", "Finished PR")]
            window.selected_repo.return_value = "example/repo"
            window.review_completion_file.return_value = marker
            window.status_cache_file.return_value = cache

            queue_gui.QueueWindow.apply_recent_completion(window)

            self.assertEqual(window.queue.topLevelItemCount(), 0)
            self.assertEqual(window.tasks.topLevelItemCount(), 1)
            self.assertEqual(window.tasks.topLevelItem(0).text(2), "Review completed; syncing details")
            self.assertEqual(window.active_reviews, [])

    def test_status_refresh_records_monitor_state_version(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = Path(directory) / "monitor.tsv"
            monitor.write_text("reviewing\t42\ttitle\t0\n")
            window = Mock()
            window.status_process.state.return_value = QProcess.NotRunning
            window.status_retry_timer.isActive.return_value = False
            window.selected_repo.return_value = "example/repo"
            window.displayed_repo = "example/repo"
            window.monitor_state_file.return_value = monitor

            queue_gui.QueueWindow.refresh(window)

            self.assertEqual(
                window.status_monitor_signature,
                queue_gui_common.file_signature(monitor),
            )

    def test_tables_are_separated_by_vertical_splitter(self):
        app = QApplication.instance() or QApplication([])
        with unittest.mock.patch.object(
            queue_gui.QueueWindow, "load_cached_repos", return_value=True
        ):
            window = queue_gui.QueueWindow()
        self.assertEqual(window.table_splitter.orientation(), Qt.Vertical)
        self.assertEqual(window.table_splitter.count(), 2)
        window.close()
        app.processEvents()

    def test_queue_placement_settings_are_side_by_side(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        layout = window.centralWidget().layout()
        rows = [layout.itemAt(i).layout() for i in range(layout.count())]
        placement_row = next(
            row for row in rows
            if row is not None and row.indexOf(window.new_items_at_top) >= 0
        )
        self.assertEqual(placement_row.indexOf(window.new_items_at_top), 0)
        self.assertEqual(placement_row.indexOf(window.requeued_items_at_top), 1)
        window.close()
        app.processEvents()

    def test_monitor_options_share_one_row_in_keyboard_order(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        layout = window.centralWidget().layout()
        rows = [layout.itemAt(i).layout() for i in range(layout.count())]
        options_row = next(
            row for row in rows
            if row is not None and row.indexOf(window.stop_when_empty) >= 0
        )
        for index, widget in enumerate((
            window.stop_when_empty,
            window.ignore_drafts,
            window.notifications,
            window.notify_sound,
        )):
            self.assertEqual(options_row.indexOf(widget), index)
        self.assertEqual(options_row.indexOf(window.notify_sound_button), 5)
        window.show()
        app.processEvents()
        button_right = window.notify_sound_button.mapTo(
            window.centralWidget(), window.notify_sound_button.rect().topRight()
        ).x()
        self.assertGreaterEqual(button_right, window.centralWidget().width() - 20)
        window.close()
        app.processEvents()

    def test_excluded_branches_authors_and_titles_share_one_row(self):
        app = QApplication.instance() or QApplication([])
        with patch.object(queue_gui.QueueWindow, "load_cached_repos", return_value=True):
            window = queue_gui.QueueWindow()
        layout = window.centralWidget().layout()
        rows = [layout.itemAt(i).layout() for i in range(layout.count())]
        excluded_row = next(
            row for row in rows
            if row is not None and row.indexOf(window.excluded_branches) >= 0
        )
        self.assertEqual(excluded_row.indexOf(window.excluded_branches), 1)
        self.assertEqual(excluded_row.indexOf(window.excluded_authors), 3)
        self.assertEqual(excluded_row.indexOf(window.excluded_titles), 5)
        window.show()
        app.processEvents()
        self.assertGreater(window.excluded_branches.width(), 150)
        self.assertGreater(window.excluded_authors.width(), 150)
        self.assertGreater(window.excluded_titles.width(), 150)
        window.close()
        app.processEvents()

    def test_excluded_titles_are_saved_per_repository(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue_gui.QueueWindow, "load_cached_repos", return_value=True
        ), patch.object(queue_gui_settings, "STATE_ROOT", Path(directory)):
            window = queue_gui.QueueWindow()
            window.selected_repo = lambda: "example/repo"
            window.show_transient_status = Mock()
            window.refresh = Mock()
            target = Path(directory) / "example__repo-excluded-titles"
            window.excluded_titles.setText(" chore(deps)*, *[skip review]*,CHORE(deps)*, ")
            window.excluded_titles_changed()
            self.assertEqual(target.read_text(), "chore(deps)*\n*[skip review]*\n")
            self.assertEqual(window.excluded_titles.text(), "chore(deps)*, *[skip review]*")
            window.refresh.assert_called_once_with(manual=True)
            window.excluded_titles_changed()
            window.refresh.assert_called_once_with(manual=True)
            window.load_excluded_titles("")
            self.assertEqual(window.excluded_titles.text(), "")
            self.assertFalse(window.excluded_titles.isEnabled())
            window.load_excluded_titles("example/repo")
            self.assertEqual(window.excluded_titles.text(), "chore(deps)*, *[skip review]*")
            window.close()
            app.processEvents()

    def test_notifications_toggle_is_saved_per_repository(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue_gui.QueueWindow, "load_cached_repos", return_value=True
        ), patch.object(queue_gui_settings, "STATE_ROOT", Path(directory)):
            window = queue_gui.QueueWindow()
            window.selected_repo = lambda: "example/repo"
            window.show_transient_status = Mock()
            target = Path(directory) / "example__repo-notifications"
            window.load_notifications("example/repo")
            self.assertTrue(window.notifications.isChecked())
            window.notifications.setChecked(False)
            self.assertEqual(target.read_text(), "0\n")
            window.load_notifications("example/repo")
            self.assertFalse(window.notifications.isChecked())
            window.load_notifications("")
            self.assertFalse(window.notifications.isEnabled())
            self.assertEqual(target.read_text(), "0\n")
            window.close()
            app.processEvents()

    def test_configure_sound_follows_saved_and_live_sound_toggle(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue_gui.QueueWindow, "load_cached_repos", return_value=True
        ), patch.object(queue_gui_settings, "STATE_ROOT", Path(directory)):
            window = queue_gui.QueueWindow()
            window.selected_repo = lambda: "example/repo"
            window.notify_sound_file = lambda repo: Path(directory) / "sound-enabled"
            window.show_transient_status = Mock()
            window.notify_sound_file("example/repo").write_text("0\n")
            window.load_notify_sound("example/repo")
            self.assertFalse(window.notify_sound_button.isEnabled())

            window.notify_sound.setChecked(True)
            self.assertTrue(window.notify_sound_button.isEnabled())
            self.assertEqual(window.notify_sound_file("example/repo").read_text(), "1\n")
            window.notify_sound.setChecked(False)
            self.assertFalse(window.notify_sound_button.isEnabled())
            window.load_notify_sound("")
            self.assertFalse(window.notify_sound_button.isEnabled())
            window.close()
            app.processEvents()

    def test_move_buttons_start_disabled_without_selection(self):
        app = QApplication.instance() or QApplication([])
        with unittest.mock.patch.object(
            queue_gui.QueueWindow, "load_cached_repos", return_value=True
        ):
            window = queue_gui.QueueWindow()
        self.assertFalse(window.up_button.isEnabled())
        self.assertFalse(window.down_button.isEnabled())
        window.close()
        app.processEvents()

    def test_splitter_sizes_are_saved_and_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "splitter-sizes"
            window = Mock()
            window.splitter_sizes_file.return_value = state_file
            window.table_splitter.sizes.return_value = [420, 180]

            queue_gui.QueueWindow.save_splitter_sizes(window)
            self.assertEqual(state_file.read_text(), "420 180\n")

            restored = Mock()
            restored.splitter_sizes_file.return_value = state_file
            queue_gui.QueueWindow.restore_splitter_sizes(restored)
            restored.table_splitter.setSizes.assert_called_once_with([420, 180])

    def test_finished_reviews_include_approved_and_feedback_rows(self):
        app = QApplication.instance() or QApplication([])
        from queue_gui_tray import check_icon

        window = Mock()
        window.tasks = queue_gui.QTreeWidget()
        window.update_delegate_button = Mock()
        queue_gui.QueueWindow.populate_tasks(
            window,
            """Finished CodeRabbit reviews:
  #10 approved change
    Result: Approved
    Checks: 12/12 passed
    Agent task: —
  #11 needs fixes
    Result: 2 unresolved
    Checks: 4/12 passed, 1 failed, 7 pending
    Agent task: Codex Idle\tResolve review feedback\tLatest task update
  #12 waiting
    Result: Approved
    Checks: 4/12 passed, 8 pending
    Agent task: —
  #13 no checks
    Result: Approved
    Agent task: —
""",
        )
        self.assertEqual(window.tasks.topLevelItemCount(), 4)
        approved, feedback, waiting, unchecked = (
            window.tasks.topLevelItem(index) for index in range(4)
        )
        self.assertEqual(approved.text(2), "Approved")
        self.assertFalse(approved.data(0, Qt.UserRole + 2))
        self.assertEqual(approved.text(3), "12/12 checks")
        self.assertEqual(feedback.text(2), "2 unresolved")
        self.assertEqual(feedback.text(3), "4/12 checks")
        self.assertEqual(feedback.toolTip(3), "4/12 passed, 1 failed, 7 pending")
        self.assertEqual(feedback.text(4), "Codex Idle")
        self.assertEqual(feedback.text(5), "Resolve review feedback")
        self.assertEqual(feedback.text(6), "Latest task update")
        self.assertEqual(approved.icon(3).cacheKey(), check_icon("passed").cacheKey())
        self.assertEqual(feedback.icon(3).cacheKey(), check_icon("failed").cacheKey())
        self.assertEqual(waiting.icon(3).cacheKey(), check_icon("pending").cacheKey())
        self.assertEqual(unchecked.text(3), "—")
        self.assertTrue(unchecked.icon(3).isNull())
        self.assertTrue(feedback.data(0, Qt.UserRole + 2))
        app.processEvents()

    def test_successful_delegation_immediately_marks_task_running(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.tasks = queue_gui.QTreeWidget()
        item = queue_gui.QTreeWidgetItem(
            ["#1292", "fix menus", "1 unresolved", "—", "Codex Idle", "task", ""]
        )
        item.setData(0, Qt.UserRole, "1292")
        item.setData(0, Qt.UserRole + 1, False)
        item.setData(0, Qt.UserRole + 2, True)
        window.tasks.addTopLevelItem(item)
        window.update_delegate_button = Mock()

        queue_gui.QueueWindow.mark_delegation_running(window, "1292")

        self.assertEqual(item.text(4), "Codex Running")
        self.assertTrue(item.data(0, Qt.UserRole + 1))
        window.update_delegate_button.assert_called_once_with()
        app.processEvents()

    def test_live_review_state_keeps_pr_at_top_of_queue(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.monitor_activity = ("reviewing", "42", "live review", 0)
        window.selected_repo.return_value = ""
        window.update_countdown_display = Mock()
        window.update_queue_buttons = Mock()
        window.apply_monitor_activity_to_queue = lambda: (
            queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        )

        queue_gui.QueueWindow.populate_queue(window, "Repository: example/repo\n")

        self.assertEqual(window.queue.topLevelItemCount(), 1)
        item = window.queue.topLevelItem(0)
        self.assertEqual(item.text(0), "#42")
        self.assertEqual(item.text(2), "In progress")

    def test_checking_state_replaces_queued_row_without_duplicate(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.monitor_activity = ("checking", "42", "live review", 0)
        window.selected_repo.return_value = ""
        window.update_countdown_display = Mock()
        window.update_queue_buttons = Mock()
        window.apply_monitor_activity_to_queue = lambda: (
            queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        )

        queue_gui.QueueWindow.populate_queue(
            window,
            "Repository: example/repo\nQueued PRs:\n  #7 other\n  #42 live review\n",
        )

        self.assertEqual(window.queue.topLevelItemCount(), 2)
        self.assertEqual(window.queue.topLevelItem(0).text(0), "#42")
        self.assertEqual(window.queue.topLevelItem(0).text(2), "Checking availability")

    def test_waiting_state_clears_previous_checking_status(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.monitor_activity = ("waiting", "", "", 123)
        window.update_queue_buttons = Mock()
        item = queue_gui.QTreeWidgetItem(
            ["#42", "live review", "Checking availability"]
        )
        item.setData(0, Qt.UserRole, "42")
        item.setData(0, Qt.UserRole + 1, "Checking availability")
        item.setData(0, Qt.UserRole + 2, "Queued")
        window.queue.addTopLevelItem(item)

        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)

        self.assertEqual(item.text(2), "Queued")
        self.assertEqual(item.data(0, Qt.UserRole + 1), "Queued")
        window.update_queue_buttons.assert_called_once_with()
        app.processEvents()

    def test_live_review_displaces_stale_finished_row(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = ("reviewing", "42", "live review", 0)
        window.selected_repo.return_value = ""
        window.update_countdown_display = Mock()
        window.update_queue_buttons = Mock()
        window.update_delegate_button = Mock()
        window.apply_monitor_activity_to_queue = lambda: (
            queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        )
        status = """Repository: example/repo
Finished CodeRabbit reviews:
  #42 live review
    Result: Agent completed review
    Agent task: Codex Idle\tReview task\tdone
"""

        queue_gui.QueueWindow.populate_queue(window, status)
        queue_gui.QueueWindow.populate_tasks(window, status)

        self.assertEqual(window.queue.topLevelItemCount(), 1)
        self.assertEqual(window.queue.topLevelItem(0).text(2), "In progress")
        self.assertEqual(window.tasks.topLevelItemCount(), 0)
        app.processEvents()

    def test_monitor_transition_moves_existing_finished_row_immediately(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.tasks = queue_gui.QTreeWidget()
        window.monitor_activity = ("reviewing", "42", "live review", 0)
        window.finished_review_numbers = {"42"}
        window.approved_review_numbers = set()
        task = queue_gui.QTreeWidgetItem(["#42", "live review"])
        task.setData(0, Qt.UserRole, "42")
        window.tasks.addTopLevelItem(task)

        queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)

        self.assertEqual(window.queue.topLevelItemCount(), 1)
        self.assertEqual(window.tasks.topLevelItemCount(), 0)
        app.processEvents()

    def test_refresh_preserves_scroll_position_for_offscreen_selection(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.queue.setFixedHeight(100)
        window.queue.show()
        window.monitor_activity = None
        window.selected_repo.return_value = ""
        window.update_countdown_display = Mock()
        window.update_queue_buttons = Mock()
        window.apply_monitor_activity_to_queue = lambda: None
        status = "Repository: example/repo\nQueued PRs:\n" + "".join(
            f"  #{number} PR {number}\n" for number in range(30)
        )
        queue_gui.QueueWindow.populate_queue(window, status)
        window.queue.setCurrentItem(window.queue.topLevelItem(25))
        window.queue.verticalScrollBar().setValue(0)
        app.processEvents()

        queue_gui.QueueWindow.populate_queue(window, status)
        app.processEvents()

        self.assertEqual(window.queue.currentItem().text(0), "#25")
        self.assertEqual(window.queue.verticalScrollBar().value(), 0)
        window.queue.close()

    def test_finished_review_suppresses_stale_live_overlay(self):
        app = QApplication.instance() or QApplication([])
        window = Mock()
        window.queue = queue_gui.QTreeWidget()
        window.monitor_activity = ("reviewing", "42", "live review", 0)
        window.selected_repo.return_value = ""
        window.update_countdown_display = Mock()
        window.update_queue_buttons = Mock()
        window.apply_monitor_activity_to_queue = lambda: (
            queue_gui.QueueWindow.apply_monitor_activity_to_queue(window)
        )

        queue_gui.QueueWindow.populate_queue(
            window,
            """Repository: example/repo
Finished CodeRabbit reviews:
  #42 live review
    Result: Approved
    Agent task: —
""",
        )

        self.assertEqual(window.queue.topLevelItemCount(), 0)


if __name__ == "__main__":
    unittest.main()
