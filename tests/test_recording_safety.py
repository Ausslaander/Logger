import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from PyQt6.QtCore import QDate, QTimer, Qt
from openpyxl import load_workbook
from openpyxl.writer.excel import ExcelWriter

from accessors.database_accessor import DatabaseAccessor
from accessors.file_accessor import FileAccessor
from accessors.measurement_journal import MeasurementJournal, MeasurementRow
from hardware.devices import GLine_a1k0
from models.exp_data import ExpData
from services.excel_exporter import ExcelExporter
from services.internal_logger import InternalLogger
from views.MainWindow import MainWindow


class TestConnection:
    count = 0

    def __init__(self, *args):
        self.is_connected = False

    def connect(self):
        self.is_connected = True

    def disconnect(self):
        self.is_connected = False

    def check_connection(self):
        return True

    def read_measurements(self):
        type(self).count += 1
        return (self.count,) * len(GLine_a1k0.MEASUREMENT_COLUMNS)


class RecordingSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = str(Path(self.directory.name) / "experiment.sqlite")
        self.main = MainWindow()
        self.main.create_exp()
        self.main._save_sqlite(self.path, self.main.get_exp_data_from_ui())

    def tearDown(self):
        if self.main._measurements_window is not None:
            window = self.main._measurements_window
            window.stop_recording()
            self.until(lambda: not window.is_recording)
            window.close()
        for device in self.main._connected_devices.values():
            device.monitor.stop_monitoring()
        if self.main._measurement_writer is not None:
            self.main._measurement_writer.stop()
        self.main.database_accessor.close()
        self.main.hide()
        self.app.processEvents()
        self.directory.cleanup()

    def until(self, check, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if check():
                return
            time.sleep(0.005)
        self.assertTrue(check(), "Истекло время ожидания")

    def open_test_device(self):
        self.main._register_device(
            GLine_a1k0.DEVICE_ID, {"port": "TEST", "slave_id": 2, "model": "GLine.TEST"},
        )
        self.main.open_measurements_window()
        window = self.main._measurements_window
        self.until(window.StartRecordingButton.isEnabled)
        return window

    def test_second_process_cannot_overwrite_open_experiment(self):
        program = """
import sys
from accessors.database_accessor import DatabaseAccessor
database = DatabaseAccessor()
try:
    database.open_database(sys.argv[1])
except RuntimeError:
    sys.exit(23)
database.close()
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, self.path], timeout=10)
        self.assertEqual(result.returncode, 23)
        self.main.database_accessor.close()
        result = subprocess.run([sys.executable, "-B", "-c", program, self.path], timeout=10)
        self.assertEqual(result.returncode, 0)

    def test_file_lock_recovers_after_process_crash(self):
        self.main.database_accessor.close()
        program = """
import os, sys
from accessors.database_accessor import DatabaseAccessor
database = DatabaseAccessor()
database.open_database(sys.argv[1])
print('locked', flush=True)
sys.stdin.readline()
os._exit(31)
"""
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", program, self.path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            other = DatabaseAccessor()
            with self.assertRaises(RuntimeError):
                other.open_database(self.path)
            child.communicate("exit\n", timeout=10)
            self.assertEqual(child.returncode, 31)
            self.main.database_accessor.open_database(self.path)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def test_locked_journal_retries_without_losing_accepted_measurements(self):
        TestConnection.count = 0
        with patch("hardware.device_monitor.DeviceConnection", TestConnection):
            window = self.open_test_device()
            window._devices[GLine_a1k0.DEVICE_ID].monitor.interval = 0.02
            window.StartRecordingButton.click()
            journal = self.main.measurement_journal()
            disk = MeasurementJournal(self.path)
            self.until(lambda: disk.exists() and len(disk.pending_rows()) >= 2)
            with closing(sqlite3.connect(journal.path)) as locker:
                locker.execute("BEGIN EXCLUSIVE")
                before = TestConnection.count
                self.until(lambda: self.main._journal_notice is not None)
                self.until(lambda: TestConnection.count >= before + 10)
                self.assertTrue(window.is_recording)
                self.assertTrue(self.main._journal_notice.isVisible())
                self.assertFalse(self.main._journal_notice.isModal())
                self.assertGreaterEqual(len(journal.pending_rows()), 11)
                window.StopRecordingButton.click()
                self.until(lambda: not window.is_recording)
                expected_ids = [row.id for row in journal.pending_rows()]
                locker.rollback()
            self.until(lambda: len(disk.pending_rows()) == len(expected_ids))
            self.assertEqual([row.id for row in disk.pending_rows()], expected_ids)
            self.assertTrue(self.main.save_exp())
            self.assertFalse(journal.exists())
            self.assertEqual([row.id for row in self.main.measurement_rows()], expected_ids)

    def test_brief_journal_lock_does_not_open_warning_dialog(self):
        journal = self.main.measurement_journal()
        disk = MeasurementJournal(self.path)
        first = MeasurementRow(
            "first", "TEST", "2026-12-02T20:25:25+03:00", ("Power",), (10,), "",
        )
        second = MeasurementRow(
            "second", "TEST", "2026-12-02T20:25:26+03:00", ("Power",), (11,), "",
        )
        journal.append([first])
        self.until(lambda: not journal.has_unwritten())
        with closing(sqlite3.connect(journal.path)) as locker:
            locker.execute("BEGIN EXCLUSIVE")
            journal.append([second])
            self.until(lambda: self.main._journal_notice_timer.isActive())
            self.assertIsNone(self.main._journal_notice)
            self.assertIn("database is locked", self.main.InternalLoggerWindow.toPlainText())
            locker.rollback()

        self.until(lambda: not self.main._journal_notice_timer.isActive())
        self.assertIn("Запись во временный журнал возобновлена", self.main.statusBar().currentMessage())
        self.assertIsNone(self.main._journal_notice)
        self.assertEqual(disk.pending_rows(), [first, second])

    def test_stop_saves_measurement_waiting_in_the_gui_queue(self):
        with patch("hardware.device_monitor.DeviceConnection", TestConnection):
            window = self.open_test_device()
            monitor = window._devices[GLine_a1k0.DEVICE_ID].monitor
            received = threading.Event()
            monitor.measurement_read.connect(
                lambda *_: received.set(), Qt.ConnectionType.DirectConnection
            )
            window.StartRecordingButton.click()
            # Дожидаемся ответа прибора, не обрабатывая очередь событий окна.
            self.assertTrue(received.wait(timeout=3))
            window.StopRecordingButton.click()
            self.assertTrue(window.is_recording)
            self.until(lambda: not window.is_recording)
            rows = self.main.measurement_rows()
            self.assertEqual(rows[0].note, "Начало записи")
            self.assertTrue(rows[1].values)
            self.assertEqual(rows[-1].note, "Конец записи")

    def test_device_removal_resets_its_plot_and_keeps_recorded_rows(self):
        with patch("hardware.device_monitor.DeviceConnection", TestConnection):
            window = self.open_test_device()
            monitor = self.main._connected_devices[GLine_a1k0.DEVICE_ID].monitor
            plot = window.measurement_plots[0]
            plot.checkbox.setChecked(True)
            plot.device_combo.setCurrentIndex(1)
            plot.parameter_combo.setCurrentIndex(1)
            self.assertIn("GLine.TEST", self.main.ConnectedDevicesList.item(0).text())
            self.assertEqual(plot.device_combo.currentText(), "GLine.TEST")
            self.assertIn("На связи", self.main.ConnectedDevicesList.item(0).text())
            window.StartRecordingButton.click()
            self.assertFalse(self.main.RemoveDeviceButton.isEnabled())
            self.assertIn("Запись данных", self.main.ConnectedDevicesList.item(0).text())
            self.until(lambda: plot.current_value.text() != "—")
            window.StopRecordingButton.click()
            self.until(lambda: not window.is_recording)
            rows = self.main.measurement_rows()
            self.assertTrue(self.main.RemoveDeviceButton.isEnabled())
            dialogs = []

            def choose(role):
                dialog = self.app.activeModalWidget()
                if isinstance(dialog, QMessageBox):
                    dialogs.append(dialog.text())
                    next(button for button in dialog.buttons() if dialog.buttonRole(button) == role).click()

            QTimer.singleShot(0, lambda: choose(QMessageBox.ButtonRole.RejectRole))
            self.main.RemoveDeviceButton.click()
            self.assertTrue(monitor.isRunning())
            self.assertEqual(self.main.ConnectedDevicesList.count(), 1)

            QTimer.singleShot(0, lambda: choose(QMessageBox.ButtonRole.DestructiveRole))
            self.main.RemoveDeviceButton.click()
            self.assertFalse(monitor.isRunning())
            self.assertEqual(self.main.ConnectedDevicesList.count(), 0)
            self.assertFalse(self.main.MeasurementsWindowButton.isEnabled())
            self.assertIsNone(plot.device_combo.currentData())
            self.assertFalse(plot.parameter_combo.isEnabled())
            self.assertEqual(plot.current_value.text(), "—")
            self.assertEqual(self.main.measurement_rows(), rows)
            self.assertEqual(len(dialogs), 2)
            self.assertTrue(all("GLine.TEST" in text for text in dialogs))

    def test_bad_metadata_keeps_current_experiment_and_both_journals(self):
        target = str(Path(self.directory.name) / "invalid.sqlite")
        alternate = DatabaseAccessor()
        alternate.create_database()
        alternate.set_data(ExpData("OTHER", exp_date="02.12.2026"))
        alternate.insert_comment("Комментарий другого испытания")
        alternate.save_database_as(target)
        alternate.close()
        self.main.ExpId.setText("CURRENT")
        self.main.ExpDate.setDate(QDate(2026, 12, 1))
        writer = self.main.measurement_journal()
        row = MeasurementRow("pending", "TEST", "2026-12-01T10:00:00+03:00", ("Power",), (10,), "")
        writer.append([row])
        self.until(lambda: not writer.has_unwritten())
        target_journal = MeasurementJournal(target)
        target_journal.append([row])
        original_connection = self.main.database_accessor.connection
        original_lock = self.main.database_accessor.file_lock

        for value in (b"invalid", "31.02.2026", "02.12.2026"):
            with self.subTest(value=value):
                with closing(sqlite3.connect(target)) as db, db:
                    db.execute("UPDATE exp SET exp_date = ?", (value,))
                    if value == "02.12.2026":
                        db.execute("UPDATE comments SET text = ?", (b"invalid",))
                with patch.object(self.main.file_accessor, "select_open_file", return_value=target), \
                        patch.object(self.main, "_ask_measurement_recovery", return_value=False), \
                        patch.object(self.main, "_confirm_leave_experiment", return_value=True), \
                        patch.object(QMessageBox, "warning") as warning:
                    self.main.OpenExp.click()
                    warning.assert_called_once()
                self.assertIs(self.main.database_accessor.connection, original_connection)
                self.assertIs(self.main.database_accessor.file_lock, original_lock)
                self.assertIs(self.main.measurement_journal(), writer)
                self.assertEqual(self.main.current_file_path, self.path)
                self.assertEqual(self.main.ExpId.text(), "CURRENT")
                self.assertEqual(self.main.ExpDate.date(), QDate(2026, 12, 1))
                self.assertEqual(MeasurementJournal(self.path).pending_rows(), [row])
                self.assertEqual(target_journal.pending_rows(), [row])
                self.assertFalse(Path(target + ".logger-lock").exists())
        self.assertTrue(self.main.save_exp())

    def test_reopening_same_file_reads_latest_save_and_keeps_lock(self):
        self.main.ExpId.setText("CURRENT")
        with patch.object(self.main.file_accessor, "select_open_file", return_value=self.path), \
                patch.object(self.main, "_confirm_leave_experiment", side_effect=self.main.save_exp):
            self.main.OpenExp.click()
        self.assertEqual(self.main.ExpId.text(), "CURRENT")
        self.assertEqual(self.main.database_accessor.get_data().exp_id, "CURRENT")
        with self.assertRaises(RuntimeError):
            DatabaseAccessor().open_database(self.path)

    def test_excel_export_uses_snapshot_and_recording_keeps_writing(self):
        started = threading.Event()
        finish = threading.Event()
        export = ExcelExporter.export
        target = Path(self.directory.name) / "report.xlsx"

        def delayed_export(*args):
            started.set()
            if not finish.wait(5):
                raise TimeoutError("Не получено разрешение завершить тестовый экспорт")
            export(*args)

        with patch("hardware.device_monitor.DeviceConnection", TestConnection):
            window = self.open_test_device()
            self.main.ExpId.setText("Снимок испытания")
            window.StartRecordingButton.click()
            journal = MeasurementJournal(self.path)
            self.until(lambda: len(journal.pending_rows()) >= 2)
            expected_rows = len(self.main.measurement_rows())
            with patch.object(ExcelExporter, "export", side_effect=delayed_export), \
                    patch.object(self.main.file_accessor, "select_save_as_file", return_value=(str(target), "xlsx")):
                try:
                    self.main.SaveAsButton.click()
                    self.until(started.is_set)
                    self.assertFalse(self.main.SaveAsButton.isEnabled())
                    self.main.ExpId.setText("После запуска экспорта")
                    self.until(lambda: len(journal.pending_rows()) >= expected_rows + 4)
                    self.assertTrue(window.is_recording)
                    self.assertFalse(target.exists())
                finally:
                    finish.set()
                    self.until(lambda: self.main._excel_export is None)
            self.assertTrue(self.main.SaveAsButton.isEnabled())
            workbook = load_workbook(target, read_only=True)
            try:
                self.assertEqual(workbook.worksheets[0]["B2"].value, "Снимок испытания")
                self.assertEqual(workbook.worksheets[2].max_row, expected_rows + 1)
            finally:
                workbook.close()

    def test_excel_text_and_existing_file_survive_write_failure(self):
        destination = Path(self.directory.name) / "report.xlsx"
        exp_data = ExpData(exp_id="=1+1")
        comments = [(1, "", "", "=2+2"), (2, "", "", "#N/A")]
        ExcelExporter.export(destination, exp_data, comments)
        workbook = load_workbook(destination)
        try:
            for sheet, address, text in (
                ("Общие данные", "B2", "=1+1"),
                ("Комментарии", "C2", "=2+2"),
                ("Комментарии", "C3", "#N/A"),
            ):
                cell = workbook[sheet][address]
                self.assertEqual((cell.value, cell.data_type), (text, "s"))
        finally:
            workbook.close()

        def fail_write(_writer):
            raise OSError("Имитируем сбой записи")

        original = destination.read_bytes()
        with patch.object(ExcelWriter, "write_data", fail_write), self.assertRaises(OSError):
            ExcelExporter.export(destination, exp_data, [])
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(list(destination.parent.glob("*.xlsx")), [destination])

    def test_first_save_rejects_explicit_non_sqlite_extension(self):
        names = iter(("typed.xlsx", "typed.sqlite"))

        def select_file(dialog):
            dialog.setOption(QFileDialog.Option.DontUseNativeDialog)
            dialog.setDirectory(self.directory.name)
            dialog.selectFile(next(names))
            dialog.accept()
            return dialog.result()

        with patch.object(QFileDialog, "exec", select_file), patch.object(QMessageBox, "warning") as warning:
            path = FileAccessor().select_save_file(self.main)
        warning.assert_called_once()
        self.assertEqual(Path(path).resolve(), (Path(self.directory.name) / "typed.sqlite").resolve())

    def test_invalid_timestamp_is_rejected_before_experiment_switch(self):
        bad_path = str(Path(self.directory.name) / "bad.sqlite")
        other = DatabaseAccessor()
        other.create_database()
        with other.connection:
            MeasurementJournal._ensure_table(other.connection)
            MeasurementJournal._write(other.connection, MeasurementRow(
                "bad-time", "GLine", "invalid", ("Power",), (12,), "",
            ))
        # Создаём структурно корректную SQLite с неверными данными измерения.
        with closing(sqlite3.connect(bad_path)) as target:
            other.connection.backup(target)
        other.close()
        original = self.main.database_accessor.connection
        with patch.object(self.main.file_accessor, "select_open_file", return_value=bad_path):
            with patch.object(QMessageBox, "warning") as warning:
                self.main.OpenExp.click()
                warning.assert_called_once()
        self.assertIs(self.main.database_accessor.connection, original)
        self.assertEqual(self.main.current_file_path, self.path)
        self.assertFalse(Path(bad_path + ".logger-lock").exists())

    def test_save_as_keeps_queue_on_failure_and_transfers_it_on_retry(self):
        target = str(Path(self.directory.name) / "copy.sqlite")
        journal = self.main.measurement_journal()
        row = MeasurementRow("pending", "TEST", "2026-11-18T12:00:00+03:00", ("Power",), (12,), "")
        journal.append([row])
        with patch("accessors.database_accessor.os.replace", side_effect=PermissionError("test")):
            with self.assertRaises(PermissionError):
                self.main._save_sqlite(target, self.main.get_exp_data_from_ui())
        self.assertEqual(self.main.current_file_path, self.path)
        self.assertEqual(journal.pending_rows(), [row])
        self.main._save_sqlite(target, self.main.get_exp_data_from_ui())
        self.assertEqual(self.main.current_file_path, target)
        self.assertEqual(self.main.measurement_rows(), [row])
        self.assertFalse(MeasurementJournal(self.path).exists())
        self.assertFalse(journal.exists())
        original = DatabaseAccessor()
        original.open_database(self.path)
        self.assertEqual(MeasurementJournal(self.path).rows(original.connection), [])
        original.close()

    def test_log_retains_only_last_thousand_lines(self):
        for index in range(1100):
            InternalLogger.log(f"sample-{index}")
        output = self.main.InternalLoggerWindow
        self.assertEqual(output.document().blockCount(), 1000)
        self.assertNotIn("sample-0\n", output.toPlainText())
        self.assertIn("sample-1099", output.toPlainText())

    def test_disk_error_keeps_queue_available_for_save_as(self):
        journal = self.main.measurement_journal()
        row = MeasurementRow("buffered", "TEST", "2026-11-18T12:00:00+03:00", ("Power",), (42,), "")
        target = str(Path(self.directory.name) / "rescued.sqlite")
        with patch.object(MeasurementJournal, "append", side_effect=OSError("disk full")):
            journal.append([row])
            self.until(lambda: self.main._journal_notice is not None)
            self.assertEqual(journal.pending_rows(), [row])
            self.main._save_sqlite(target, self.main.get_exp_data_from_ui())
        self.assertEqual(self.main.current_file_path, target)
        self.assertEqual(self.main.measurement_rows(), [row])
        self.assertFalse(journal.exists())
        self.app.processEvents()
        self.assertFalse(self.main._journal_notice.isVisible())

    def test_cleanup_failure_does_not_leave_save_as_on_old_path(self):
        journal = self.main.measurement_journal()
        row = MeasurementRow("cleanup", "TEST", "2026-11-18T12:00:00+03:00", ("Power",), (42,), "")
        journal.append([row])
        disk = MeasurementJournal(self.path)
        self.until(lambda: disk.exists() and len(disk.pending_rows()) == 1)
        target = str(Path(self.directory.name) / "saved.sqlite")
        with patch.object(MeasurementJournal, "clear", side_effect=PermissionError("locked journal")):
            self.main._save_sqlite(target, self.main.get_exp_data_from_ui())
        self.assertEqual(self.main.current_file_path, target)
        self.assertEqual(self.main.measurement_rows(), [row])
        self.assertIn("прежний временный журнал не удалён", self.main.InternalLoggerWindow.toPlainText())
        second = DatabaseAccessor()
        second.open_database(self.path)
        second.close()
        with self.assertRaises(RuntimeError):
            second.open_database(target)

    def test_recover_journal_after_crash_then_save_without_duplicates(self):
        self.main.database_accessor.close()
        program = """
import os, sys
from accessors.database_accessor import DatabaseAccessor
from accessors.measurement_journal import MeasurementJournal, MeasurementRow
database = DatabaseAccessor()
database.open_database(sys.argv[1])
MeasurementJournal(sys.argv[1]).append([
    MeasurementRow('crashed', 'TEST', '2026-11-18T12:00:00+03:00', ('Power',), (42,), '')
])
os._exit(31)
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, self.path], timeout=10)
        self.assertEqual(result.returncode, 31)
        self.main = MainWindow()
        with patch.object(self.main.file_accessor, "select_open_file", return_value=self.path):
            with patch.object(self.main, "_ask_measurement_recovery", return_value=True) as prompt:
                self.main.OpenExp.click()
                prompt.assert_called_once()
        self.assertEqual([row.id for row in self.main.measurement_rows()], ["crashed"])
        self.assertTrue(self.main.save_exp())
        self.assertFalse(MeasurementJournal(self.path).exists())
        self.assertTrue(self.main.save_exp())
        self.assertEqual([row.id for row in self.main.measurement_rows()], ["crashed"])


if __name__ == "__main__":
    unittest.main()
