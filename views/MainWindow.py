
from datetime import datetime
import logging
import os

from PyQt6 import uic
from PyQt6.QtCore import QDate, Qt, pyqtSlot, QThread, QTimer
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QMainWindow,
    QDialog,
    QTableWidgetItem,
    QAbstractItemView,
    QHeaderView,
    QListWidgetItem,
    QMessageBox,
)

from config import MAIN_WINDOW_UI
from accessors.file_accessor import FileAccessor
from accessors.database_accessor import DatabaseAccessor
from accessors.measurement_journal import MeasurementJournal
from services.internal_logger import InternalLogger as Logger
from services.internal_logger import LogLevel
from services.excel_exporter import ExcelExportThread
from services.measurement_writer import MeasurementWriter
from models.exp_data import ExpData
from views.CommentDialog import CommentDialog
from views.DeleteCommentDialog import DeleteCommentDialog
from views.DeviceWindow import DeviceWindow
from hardware.device_registry import (
    get_available_devices,
    get_device_module,
)
from hardware.device_search_worker import DeviceSearchWorker
from hardware.device_monitor import DeviceMonitor, MonitoredDevice
from hardware.device_state import DeviceState


_DEVICE_STATUS = {
    DeviceState.FOUND: ("Прибор найден", "#808080"),
    DeviceState.CONNECTING: ("Подключение...", "#d99000"),
    DeviceState.ONLINE: ("На связи", "#249447"),
    DeviceState.CHECKING: ("Проверка связи...", "#d99000"),
    DeviceState.OFFLINE: ("Нет связи", "#d63c3c"),
    DeviceState.RECONNECTING: ("Восстановление связи...", "#d99000"),
    DeviceState.CONNECTION_ERROR: ("Ошибка подключения", "#d63c3c"),
}


class MainWindow(QMainWindow):
    """Главное окно приложения для работы с испытаниями."""

    JOURNAL_NOTICE_TITLE = "Задержка сохранения измерений"
    JOURNAL_NOTICE_DELAY_MS = 1000

    def __init__(self):
        """Загружает интерфейс и инициализирует компоненты приложения."""
        super().__init__()

        uic.loadUi(MAIN_WINDOW_UI, self)

        self.file_accessor = FileAccessor()
        self.database_accessor = DatabaseAccessor()
        self.current_file_path = None
        self._saved_exp_data = None
        self._saved_comments = []
        self._closing = False
        self._excel_export = None
        self._measurement_writer = None
        self._journal_notice = None
        self._journal_notice_text = None
        self._journal_notice_timer = QTimer(self)
        self._journal_notice_timer.setSingleShot(True)
        self._journal_notice_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._journal_notice_timer.setInterval(self.JOURNAL_NOTICE_DELAY_MS)
        self._journal_notice_timer.timeout.connect(self._show_journal_notice)

        self._device_search_thread = None
        self._device_search_worker = None
        self._search_device_id = None
        self._search_cancelled = False
        self._connected_devices: dict[str, MonitoredDevice] = {}
        self._device_items: dict[str, QListWidgetItem] = {}
        self._device_status_icons: dict[str, QIcon] = {}
        self._measurements_window = None

        Logger.initialize(self.InternalLoggerWindow)

        self.CreateExp.clicked.connect(self.create_exp)
        self.OpenExp.clicked.connect(self.open_exp)
        self.SaveExp.clicked.connect(self.save_exp)
        self.SaveAsButton.clicked.connect(self.save_as_exp)

        self.GenerateExpId.clicked.connect(self.generate_exp_id)
        self.TakeCurrentDate.clicked.connect(self.take_current_date)

        self.AddCommentButton.clicked.connect(self.add_comment)
        self.EditCommentButton.clicked.connect(self.edit_comment)
        self.DeleteCommentButton.clicked.connect(self.delete_comment)

        self.setup_comments_table()
        self.setup_device_search()
        self.set_exp_editable(False)

    def setup_comments_table(self):
        """Настраивает отображение таблицы комментариев."""
        self.CommentsTable.setColumnCount(2)
        self.CommentsTable.setHorizontalHeaderLabels(
            ["Последнее изменение", "Комментарий"]
        )

        self.CommentsTable.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.CommentsTable.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.CommentsTable.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )

        header = self.CommentsTable.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(0, 230)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        self.CommentsTable.setWordWrap(True)
        self.CommentsTable.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )

    def setup_device_search(self):
        """Настраивает список подключений и поиск нового прибора."""
        self.DeviceComboBox.addItem("Выберите подключаемый прибор", None)

        for device_id, display_name in get_available_devices():
            self.DeviceComboBox.addItem(display_name, device_id)

        self.DeviceSearchPanel.hide()
        self.DeviceSearchStatusLabel.hide()
        self.AddDeviceButton.clicked.connect(self._show_device_search)
        self.DeviceComboBox.currentIndexChanged.connect(self._on_device_selection_changed)
        self.DeviceSearchButton.clicked.connect(self.search_device)
        self.CancelDeviceSearchButton.clicked.connect(self._cancel_device_search)
        self.ConnectedDevicesList.itemSelectionChanged.connect(self._update_device_actions)
        self.RemoveDeviceButton.clicked.connect(self._remove_selected_device)
        self.StartReconnectingButton.clicked.connect(self._start_reconnecting)
        self.StopReconnectingButton.clicked.connect(self._stop_reconnecting)
        self.MeasurementsWindowButton.clicked.connect(self.open_measurements_window)
        self._update_device_search_controls()
        self._update_device_actions()

    def set_exp_editable(self, editable: bool):
        """Управляет доступностью интерфейса испытания."""
        self.TabWidget.setEnabled(editable)

        self.SaveExp.setEnabled(editable)
        self.SaveAsButton.setEnabled(editable and self._excel_export is None)

        self.ExpId.setReadOnly(not editable)
        self.ProductName.setReadOnly(not editable)
        self.ExecutorName.setReadOnly(not editable)
        self.ExpDescription.setReadOnly(not editable)

        self.GenerateExpId.setEnabled(editable)
        self.TakeCurrentDate.setEnabled(editable)
        self.ExpDate.setEnabled(editable)

        self.CommentsTable.setEnabled(editable)
        self.AddCommentButton.setEnabled(editable)
        self.EditCommentButton.setEnabled(editable)
        self.DeleteCommentButton.setEnabled(editable)

    def _confirm_leave_experiment(self) -> bool:
        if self._measurements_window is not None and self._measurements_window.is_recording:
            self._measurements_window.show_recording_notice()
            return False
        if not self.database_accessor.is_open():
            return True
        comments_changed = (
            self.database_accessor.comments_dirty
            and self.database_accessor.get_comments() != self._saved_comments
        )
        if (
            not self.measurement_journal().exists()
            and not comments_changed
            and self.get_exp_data_from_ui() == self._saved_exp_data
        ):
            return True

        dialog = QMessageBox(self)
        dialog.setWindowTitle("Несохранённое испытание")
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setText(
            "Изменения текущего испытания остались несохраненными. Сохранить изменения перед продолжением?"
        )
        roles = QMessageBox.ButtonRole
        save = dialog.addButton("Сохранить", roles.AcceptRole)
        discard = dialog.addButton("Продолжить без сохранения", roles.DestructiveRole)
        cancel = dialog.addButton("Отмена", roles.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        choice = dialog.clickedButton()
        if choice is save:
            return self.save_exp()
        return choice is discard

    def measurement_journal(self, *, pending_rows=None) -> MeasurementWriter:
        if self._measurement_writer is None:
            self._measurement_writer = MeasurementWriter(
                self.current_file_path, self, pending_rows=pending_rows,
            )
            self._measurement_writer.write_delayed.connect(self._on_journal_delayed)
            self._measurement_writer.write_resumed.connect(self._on_journal_resumed)
        return self._measurement_writer

    def _on_journal_delayed(self, path, message):
        writer = self._measurement_writer
        if writer is None or self.sender() is not writer or writer.path != path:
            return
        if not writer.has_unwritten():
            return
        text = (
            "Запись во временный журнал задерживается. Опрос продолжается, "
            "данные ожидают сохранения в памяти. "
            "Сохраните испытание после устранения причины.\n\n" + message
        )
        Logger.log(text, LogLevel.WARNING)
        self.statusBar().showMessage(self.JOURNAL_NOTICE_TITLE)
        self._journal_notice_text = text
        if self._journal_notice is not None and self._journal_notice.isVisible():
            self._journal_notice.setText(text)
        elif not self._journal_notice_timer.isActive():
            self._journal_notice_timer.start()

    def _show_journal_notice(self):
        writer = self._measurement_writer
        if self._journal_notice_text is None or writer is None or not writer.has_unwritten():
            return
        if self._journal_notice is None:
            self._journal_notice = QMessageBox(self)
            self._journal_notice.setWindowTitle(self.JOURNAL_NOTICE_TITLE)
            self._journal_notice.setIcon(QMessageBox.Icon.Warning)
            self._journal_notice.setModal(False)
            self._journal_notice.addButton("Понятно", QMessageBox.ButtonRole.AcceptRole)
        self._journal_notice.setText(self._journal_notice_text)
        self._journal_notice.show()

    def _on_journal_resumed(self, path):
        writer = self._measurement_writer
        if writer is None or self.sender() is not writer or writer.path != path:
            return
        Logger.log("Запись во временный журнал возобновлена.")
        self.statusBar().showMessage("Запись во временный журнал возобновлена", 10000)
        self._clear_journal_notice()

    def _clear_journal_notice(self):
        self._journal_notice_timer.stop()
        self._journal_notice_text = None
        if self._journal_notice is not None:
            self._journal_notice.close()
        if self.statusBar().currentMessage() == self.JOURNAL_NOTICE_TITLE:
            self.statusBar().clearMessage()

    def measurement_rows(self):
        return self.measurement_journal().rows(self.database_accessor.connection)

    def measurement_start_time(self) -> float | None:
        """Общая точка отсчёта по первой записи в истории испытания."""
        return min(
            (datetime.fromisoformat(row.timestamp).timestamp()
             for row in self.measurement_rows()),
            default=None,
        )

    def ensure_measurement_file(self) -> bool:
        return self.current_file_path is not None or self.save_exp()

    def _clear_measurement_journal(self, journal):
        try:
            journal.clear()
        except OSError as error:
            Logger.log(f"Не удалось удалить журнал измерений: {error}", LogLevel.WARNING)

    def _leave_measurements(self):
        if self._measurements_window is not None:
            self._measurements_window.close()
        journal = self.measurement_journal()
        journal.stop()
        self._clear_measurement_journal(journal)
        journal.deleteLater()
        self._measurement_writer = None
        self._clear_journal_notice()

    def create_exp(self):
        """Создаёт новое испытание в оперативной памяти."""
        if not self._confirm_leave_experiment():
            return

        # Старый файл остаётся заблокирован до очистки его журнала.
        previous_lock = self.database_accessor.file_lock
        try:
            self.database_accessor.create_database()
        except Exception as error:
            Logger.log(
                f"Ошибка при создании испытания: {error}",
                LogLevel.ERROR,
            )
            return

        self._leave_measurements()
        del previous_lock
        self.current_file_path = None
        self.CurrentExp.setText("Новый файл")

        self.ExpId.clear()
        self.ProductName.clear()
        self.ExecutorName.clear()
        self.ExpDescription.clear()
        self.ExpDate.setDate(QDate.currentDate())
        self._saved_exp_data = self.get_exp_data_from_ui()
        self._saved_comments = []

        self.set_comments_to_ui([])
        self.set_exp_editable(True)

        Logger.log("Создано новое испытание")

    def open_exp(self):
        """Открывает SQLite-файл и загружает данные испытания."""
        file_path = self.file_accessor.select_open_file(self)

        if not file_path:
            Logger.log("Открытие файла отменено")
            return

        try:
            file_lock = self.database_accessor.acquire_file_lock(file_path)
        except Exception as error:
            Logger.log(str(error), LogLevel.ERROR)
            QMessageBox.warning(self, "Файл испытания недоступен", str(error))
            return
        recovery = MeasurementJournal(file_path)
        restore = None
        if not self._same_file(file_path) and recovery.exists():
            restore = self._ask_measurement_recovery()
            if restore is None:
                return

        if not self._confirm_leave_experiment():
            return

        try:
            with self.database_accessor.opening_database(file_path, file_lock) as (exp_data, comments):
                date = self._date_for_opened_experiment(exp_data.exp_date)
                pending_rows = recovery.pending_rows() if restore else []
                if restore is False:
                    recovery.clear()
                self._leave_measurements()

            self.set_exp_data_to_ui(exp_data, date)
            self.set_comments_to_ui(comments)

            self.current_file_path = file_path
            self.measurement_journal(pending_rows=pending_rows)
            self._saved_exp_data = self.get_exp_data_from_ui()
            self._saved_comments = comments
            self.CurrentExp.setText(file_path)

            self.set_exp_editable(True)

            Logger.log(f"Открыто испытание: {file_path}")
            if restore:
                Logger.log("Строки из временного журнала восстановлены. Сохраните испытание.")

        except Exception as error:
            Logger.log(
                f"Ошибка при открытии файла: {error}",
                LogLevel.ERROR,
            )
            QMessageBox.warning(self, "Ошибка открытия испытания", str(error))

    def save_exp(self) -> bool:
        """Сохраняет испытание в текущий файл."""
        if not self.database_accessor.is_open():
            Logger.log(
                "Невозможно сохранить испытание: нет открытого испытания",
                LogLevel.ERROR,
            )
            return False

        file_path = self.current_file_path
        if file_path is None:
            file_path = self.file_accessor.select_save_file(self, self.ExpId.text())
            if not file_path:
                Logger.log("Сохранение отменено", LogLevel.WARNING)
                return False
        try:
            exp_data = self.get_exp_data_from_ui()
            self._save_sqlite(file_path, exp_data)
            return True

        except Exception as error:
            Logger.log(
                f"Ошибка при сохранении испытания: {error}",
                LogLevel.ERROR,
            )
            return False

    def _ask_measurement_recovery(self) -> bool | None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Восстановление измерений")
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setText("Найден временный журнал измерений. Восстановить строки?")
        roles = QMessageBox.ButtonRole
        restore = dialog.addButton("Восстановить", roles.AcceptRole)
        discard = dialog.addButton("Удалить журнал", roles.DestructiveRole)
        cancel = dialog.addButton("Отмена", roles.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() is restore:
            return True
        if dialog.clickedButton() is discard:
            return False
        return None

    def _same_file(self, file_path: str) -> bool:
        if self.current_file_path is None:
            return False
        try:
            return os.path.samefile(file_path, self.current_file_path)
        except OSError:
            return os.path.normcase(os.path.realpath(file_path)) == (
                os.path.normcase(os.path.realpath(self.current_file_path))
            )

    def _save_sqlite(self, file_path: str, exp_data: ExpData):
        previous_lock = self.database_accessor.file_lock
        file_lock = self.database_accessor.acquire_file_lock(file_path)
        same_file = self._same_file(file_path)
        if not same_file and MeasurementJournal(file_path).exists():
            raise ValueError("У файла назначения есть временный журнал. Откройте файл или выберите другой путь.")
        journal = self.measurement_journal()
        self.database_accessor.set_data(exp_data)
        with journal.suspend_writes():
            with self.database_accessor.stage_measurements(journal):
                if same_file:
                    self.database_accessor.save_database(file_path)
                else:
                    self.database_accessor.save_database_as(file_path, file_lock=file_lock)
            cleanup_error = journal.mark_saved(file_path)
        del previous_lock

        self.current_file_path = file_path
        self._saved_exp_data = exp_data
        self._saved_comments = self.database_accessor.get_comments()
        self.CurrentExp.setText(file_path)
        Logger.log(f"Испытание сохранено: {file_path}")
        self.statusBar().showMessage("Испытание сохранено", 5000)
        self._clear_journal_notice()
        if cleanup_error is not None:
            Logger.log(
                f"Файл сохранён, но прежний временный журнал не удалён: {cleanup_error}",
                LogLevel.WARNING,
            )

    def save_as_exp(self):
        """Сохраняет испытание в выбранном формате и месте."""
        if self._excel_export is not None:
            return
        if not self.database_accessor.is_open():
            Logger.log(
                "Невозможно сохранить испытание: нет открытого испытания",
                LogLevel.ERROR,
            )
            return

        file_path, file_format = self.file_accessor.select_save_as_file(
            self,
            self.ExpId.text(),
        )

        if not file_path:
            Logger.log("Сохранение отменено", LogLevel.WARNING)
            return

        try:
            exp_data = self.get_exp_data_from_ui()

            if file_format == "sqlite":
                self._save_sqlite(file_path, exp_data)

            elif file_format == "xlsx":
                comments = self.database_accessor.get_comments()
                pending_rows = self.measurement_journal().pending_rows()
                snapshot = self.database_accessor.snapshot()
                worker = ExcelExportThread(file_path, exp_data, comments, snapshot, pending_rows, self)
                self._excel_export = worker
                self.SaveAsButton.setEnabled(False)
                self.statusBar().showMessage("Выполняется экспорт в Excel…")
                worker.finished.connect(self._on_excel_export_finished)
                worker.start(QThread.Priority.LowPriority)

            else:
                raise ValueError(
                    f"Неподдерживаемый формат: {file_format}"
                )

        except Exception as error:
            Logger.log(
                f"Ошибка при сохранении испытания: {error}",
                LogLevel.ERROR,
            )

    @pyqtSlot()
    def _on_excel_export_finished(self):
        worker = self._excel_export
        self._excel_export = None
        self.SaveAsButton.setEnabled(self.database_accessor.is_open() and not self._closing)
        if worker.error is None:
            Logger.log(f"Экспорт в Excel завершён: {worker.file_path}")
            self.statusBar().showMessage("Экспорт в Excel завершён", 5000)
        else:
            Logger.log(f"Ошибка экспорта в Excel: {worker.error}", LogLevel.ERROR)
            self.statusBar().showMessage("Ошибка экспорта в Excel", 5000)
        worker.deleteLater()
        if self._closing:
            QTimer.singleShot(0, self.close)

    def get_exp_data_from_ui(self) -> ExpData:
        """Собирает общие данные испытания из интерфейса."""
        return ExpData(
            exp_id=self.ExpId.text(),
            product_name=self.ProductName.text(),
            executor_name=self.ExecutorName.text(),
            exp_date=self.ExpDate.date().toString("dd.MM.yyyy"),
            description=self.ExpDescription.toPlainText(),
        )

    def _date_for_opened_experiment(self, date_text: str) -> QDate:
        if not date_text:
            return QDate.currentDate()
        date = QDate.fromString(date_text, "dd.MM.yyyy")
        if not date.isValid() or not self.ExpDate.minimumDate() <= date <= self.ExpDate.maximumDate():
            raise ValueError(f"Некорректная дата испытания: {date_text!r}")
        return date

    def set_exp_data_to_ui(self, exp_data: ExpData, date: QDate):
        """Отображает общие данные испытания в интерфейсе."""
        self.ExpId.setText(exp_data.exp_id)
        self.ProductName.setText(exp_data.product_name)
        self.ExecutorName.setText(exp_data.executor_name)
        self.ExpDescription.setPlainText(exp_data.description)
        self.ExpDate.setDate(date)

    def generate_exp_id(self):
        """Генерирует номер испытания на основе текущих даты и времени."""
        exp_id = datetime.now().strftime("EXP-%Y%m%d-%H%M%S")
        self.ExpId.setText(exp_id)

        Logger.log(f"Сгенерирован номер испытания: {exp_id}")

    def take_current_date(self):
        """Устанавливает текущую дату в поле даты испытания."""
        current_date = QDate.currentDate()
        self.ExpDate.setDate(current_date)

        Logger.log(
            "Установлена текущая дата: "
            f"{current_date.toString('dd.MM.yyyy')}"
        )

    def set_comments_to_ui(self, comments):
        """Заполняет таблицу комментариев данными из базы."""
        self.CommentsTable.setRowCount(0)

        for comment_id, created_at, last_edited, text in comments:
            row = self.CommentsTable.rowCount()
            self.CommentsTable.insertRow(row)

            last_edited_item = QTableWidgetItem(last_edited)
            text_item = QTableWidgetItem(text)

            last_edited_item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter
            )
            text_item.setData(
                Qt.ItemDataRole.UserRole,
                comment_id,
            )

            self.CommentsTable.setItem(row, 0, last_edited_item)
            self.CommentsTable.setItem(row, 1, text_item)

    def add_comment(self):
        """Создаёт новый комментарий к испытанию."""
        if not self.database_accessor.is_open():
            return

        dialog = CommentDialog(
            parent=self,
            window_title="Новый комментарий",
        )

        if dialog.exec() != QDialog.DialogCode.Accepted:
            Logger.log("Создание комментария отменено")
            return

        text = dialog.CommentText.toPlainText()
        self.database_accessor.insert_comment(text)

        self.set_comments_to_ui(
            self.database_accessor.get_comments()
        )
        Logger.log("Успешно создан новый комментарий")

    def get_selected_comment_id(self):
        """Возвращает ID выбранного комментария либо None."""
        selected_row = self.CommentsTable.currentRow()

        if selected_row < 0:
            return None

        item = self.CommentsTable.item(selected_row, 1)

        if item is None:
            return None

        return item.data(Qt.ItemDataRole.UserRole)

    def edit_comment(self):
        """Редактирует выбранный комментарий."""
        selected_row = self.CommentsTable.currentRow()

        if selected_row < 0:
            Logger.log(
                "Комментарий для редактирования не выбран",
                LogLevel.WARNING,
            )
            return

        comment_id = self.get_selected_comment_id()

        if comment_id is None:
            Logger.log(
                "Не удалось определить ID комментария",
                LogLevel.ERROR,
            )
            return

        text_item = self.CommentsTable.item(selected_row, 1)

        if text_item is None:
            return

        dialog = CommentDialog(
            text=text_item.text(),
            parent=self,
            window_title="Редактирование комментария",
        )

        if dialog.exec() != QDialog.DialogCode.Accepted:
            Logger.log("Изменение комментария отменено")
            return

        new_text = dialog.CommentText.toPlainText()

        self.database_accessor.update_comment(
            comment_id,
            new_text,
        )

        self.set_comments_to_ui(
            self.database_accessor.get_comments()
        )
        Logger.log("Комментарий успешно изменён")

    def delete_comment(self):
        """Удаляет выбранный комментарий после подтверждения."""
        comment_id = self.get_selected_comment_id()

        if comment_id is None:
            Logger.log(
                "Комментарий для удаления не выбран",
                LogLevel.WARNING,
            )
            return

        selected_row = self.CommentsTable.currentRow()
        text_item = self.CommentsTable.item(selected_row, 1)

        if text_item is None:
            return

        if text_item.text().strip():
            dialog = DeleteCommentDialog()

            if dialog.exec() != QDialog.DialogCode.Accepted:
                return

        self.database_accessor.delete_comment(comment_id)

        self.set_comments_to_ui(
            self.database_accessor.get_comments()
        )
        Logger.log("Комментарий удалён")

    def _show_device_search(self):
        self.DeviceSearchStatusLabel.clear()
        self.DeviceSearchStatusLabel.hide()
        self.DeviceSearchPanel.show()
        self._update_device_search_controls()
        self.DeviceComboBox.setFocus()
        self.DeviceComboBox.showPopup()

    def _hide_device_search(self):
        self.DeviceSearchPanel.hide()
        self.DeviceComboBox.setCurrentIndex(0)
        self.DeviceSearchStatusLabel.clear()
        self.DeviceSearchStatusLabel.hide()
        self._update_device_search_controls()

    def _cancel_device_search(self):
        if self._device_search_thread is not None:
            self._search_cancelled = True
            self._device_search_thread.requestInterruption()
        self._hide_device_search()

    def _update_device_search_controls(self):
        searching = self._device_search_thread is not None
        panel_open = not self.DeviceSearchPanel.isHidden()
        self.AddDeviceButton.setEnabled(not panel_open and not searching)
        self.DeviceComboBox.setEnabled(not searching)
        self.DeviceSearchButton.setEnabled(
            panel_open and not searching and self.DeviceComboBox.currentData() is not None
        )

    @pyqtSlot(int)
    def _on_device_selection_changed(self, _index):
        device_id = self.DeviceComboBox.currentData()
        if device_id in self._connected_devices:
            self.DeviceComboBox.setCurrentIndex(0)
            self._warn_already_connected(device_id)
            return
        self._update_device_search_controls()

    def _warn_already_connected(self, device_id):
        QMessageBox.warning(
            self, "Прибор уже подключён",
            f"Прибор этого типа уже подключён.\n{get_device_module(device_id).DISPLAY_NAME}",
        )

    @pyqtSlot()
    def search_device(self):
        if self._device_search_thread is not None or self._closing:
            return

        device_id = self.DeviceComboBox.currentData()
        device_module = get_device_module(device_id)
        if device_module is None:
            return
        if device_id in self._connected_devices:
            self._warn_already_connected(device_id)
            return

        self.DeviceSearchStatusLabel.setText(f"Поиск: {device_module.DISPLAY_NAME}")
        self.DeviceSearchStatusLabel.show()

        excluded_ports = tuple(
            device.monitor.found_device["port"] for device in self._connected_devices.values()
        )
        thread = QThread(self)
        worker = DeviceSearchWorker(device_module, excluded_ports)
        worker.moveToThread(thread)
        self._device_search_thread = thread
        self._device_search_worker = worker
        self._search_device_id = device_id
        self._search_cancelled = False
        self._update_device_search_controls()
        self._update_device_actions()

        worker.log_message.connect(self._write_device_search_log)
        worker.finished.connect(self._on_device_search_finished)
        worker.failed.connect(self._on_device_search_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.started.connect(worker.run)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._on_device_search_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @pyqtSlot(str, object)
    def _write_device_search_log(self, message, level):
        if not self._search_cancelled:
            Logger.log(message, level)

    @pyqtSlot(list)
    def _on_device_search_finished(self, devices):
        if self._closing or self._search_cancelled:
            return
        if not devices:
            self.DeviceSearchStatusLabel.setText("Прибор не найден. Можно повторить поиск.")
            return

        try:
            self._register_device(self._search_device_id, devices[0])
        except Exception as error:
            self._on_device_search_failed(str(error))
            return
        self._hide_device_search()

    @pyqtSlot(str)
    def _on_device_search_failed(self, error_message):
        if not self._closing and not self._search_cancelled:
            self.DeviceSearchStatusLabel.setText("Ошибка поиска прибора")
            Logger.log(f"Ошибка поиска прибора: {error_message}", LogLevel.ERROR)

    @pyqtSlot()
    def _on_device_search_thread_finished(self):
        self._device_search_thread = None
        self._device_search_worker = None
        self._search_device_id = None
        self._search_cancelled = False

        if self._closing:
            QTimer.singleShot(0, self.close)
            return

        self._update_device_search_controls()
        self._update_device_actions()

    def _register_device(self, device_id, found_device):
        device_module = get_device_module(device_id)
        monitor = DeviceMonitor(device_module, found_device, parent=self)
        key = f"{device_id} / {found_device['port']} / {found_device['slave_id']}"
        device = MonitoredDevice(monitor, key)
        monitor.state_changed.connect(self._on_device_state_changed)
        monitor.manual_reconnect_changed.connect(self._on_device_reconnect_changed)
        monitor.error_occurred.connect(self._on_device_monitor_error)
        monitor.finished.connect(self._on_device_monitor_finished)

        if self._measurements_window is not None:
            self._measurements_window.add_device(device)
        self._connected_devices[device_id] = device
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, device_id)
        self._device_items[device_id] = item
        self.ConnectedDevicesList.addItem(item)
        self.ConnectedDevicesList.setCurrentItem(item)
        self._refresh_connected_devices()
        monitor.start_monitoring()

    def _device_for_signal(self):
        monitor = self.sender()
        if not isinstance(monitor, DeviceMonitor) or self._closing:
            return None
        device = self._connected_devices.get(monitor.device_module.DEVICE_ID)
        if device is not None and device.monitor is monitor:
            return device
        return None

    @pyqtSlot(object)
    def _on_device_state_changed(self, state):
        device = self._device_for_signal()
        if device is not None:
            device.state = state
            self._refresh_connected_devices()

    @pyqtSlot(bool)
    def _on_device_reconnect_changed(self, active):
        device = self._device_for_signal()
        if device is not None:
            device.manual_reconnect = active
            self._update_device_actions()

    @pyqtSlot(str)
    def _on_device_monitor_error(self, message):
        device = self._device_for_signal()
        if device is not None:
            logging.getLogger(__name__).warning("Ошибка связи с %s: %s", device.key, message)

    @pyqtSlot()
    def _on_device_monitor_finished(self):
        device = self._device_for_signal()
        if device is not None:
            device.state = DeviceState.OFFLINE
            device.manual_reconnect = False
            self._refresh_connected_devices()

    def _status_icon(self, color):
        if color not in self._device_status_icons:
            dot = QPixmap(14, 14)
            dot.fill(Qt.GlobalColor.transparent)
            with QPainter(dot) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color))
                painter.drawEllipse(1, 1, 12, 12)
            self._device_status_icons[color] = QIcon(dot)
        return self._device_status_icons[color]

    def _refresh_connected_devices(self):
        window = self._measurements_window
        for device_id, device in self._connected_devices.items():
            monitor = device.monitor
            info = monitor.found_device
            status, color = _DEVICE_STATUS[device.state]
            if window is not None:
                recording_status = window.recording_status(device_id)
                if recording_status is not None:
                    status, color = recording_status
            item = self._device_items[device_id]
            item.setText(
                f"{device.display_name}  ·  {info['port']}  ·  "
                f"Modbus ID {info['slave_id']}  ·  {status}"
            )
            item.setIcon(self._status_icon(color))

        if window is not None:
            window.update_recording_buttons()
        self._update_device_actions()

    def _selected_device_id(self):
        item = self.ConnectedDevicesList.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None and item.isSelected() else None

    def _update_device_actions(self):
        device = self._connected_devices.get(self._selected_device_id())
        recording = self._measurements_window is not None and self._measurements_window.is_recording
        can_change = device is not None and not recording and not self._closing
        self.RemoveDeviceButton.setEnabled(can_change and self._device_search_thread is None)
        self.StartReconnectingButton.setEnabled(
            can_change and device.state == DeviceState.OFFLINE and not device.manual_reconnect
        )
        self.StopReconnectingButton.setEnabled(can_change and device.manual_reconnect)
        self.MeasurementsWindowButton.setEnabled(bool(self._connected_devices))

    def _remove_selected_device(self):
        if not self.RemoveDeviceButton.isEnabled():
            return
        device_id = self._selected_device_id()
        if not self._confirm_device_removal(device_id):
            return
        if not self.RemoveDeviceButton.isEnabled():
            return
        device = self._connected_devices.pop(device_id)
        if self._measurements_window is not None:
            self._measurements_window.remove_device(device_id)
        item = self._device_items.pop(device_id)
        self.ConnectedDevicesList.takeItem(self.ConnectedDevicesList.row(item))
        device.monitor.stop_monitoring()
        device.monitor.deleteLater()
        self._update_device_actions()

    def _confirm_device_removal(self, device_id) -> bool:
        dialog = QMessageBox(self)
        device = self._connected_devices.get(device_id)
        device_name = device.display_name
        dialog.setWindowTitle("Подтверждение удаления прибора")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setText(f"Вы действительно хотите удалить прибор {device_name}?")
        dialog.setInformativeText("Записанные измерения останутся в испытании")

        delete_button = dialog.addButton("Удалить", QMessageBox.ButtonRole.DestructiveRole)
        reject_button = dialog.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(reject_button)
        dialog.setEscapeButton(reject_button)
        dialog.exec()

        if dialog.clickedButton() is delete_button:
            return True
        else:
            return False


    def _start_reconnecting(self):
        if not self.StartReconnectingButton.isEnabled():
            return
        device = self._connected_devices[self._selected_device_id()]
        if device.monitor.isRunning():
            device.monitor.start_reconnecting()
        else:
            device.state = DeviceState.CONNECTING
            device.monitor.start_monitoring()
            self._refresh_connected_devices()

    def _stop_reconnecting(self):
        if self.StopReconnectingButton.isEnabled():
            device = self._connected_devices[self._selected_device_id()]
            device.monitor.stop_reconnecting()

    def open_measurements_window(self):
        if not self._connected_devices or self._closing:
            return

        if self._measurements_window is None:
            window = None
            try:
                window = DeviceWindow(self)
                for device in self._connected_devices.values():
                    window.add_device(device)
            except Exception as error:
                if window is not None:
                    window.close()
                Logger.log(f"Не удалось открыть окно измерений: {error}", LogLevel.ERROR)
                return
            window.closed.connect(self._on_measurements_window_closed)
            window.recording_state_changed.connect(self._refresh_connected_devices)
            self._measurements_window = window

        self._measurements_window.show()
        self._measurements_window.raise_()
        self._measurements_window.activateWindow()

    def _on_measurements_window_closed(self):
        self._measurements_window = None
        self._refresh_connected_devices()

    def closeEvent(self, event):
        if not self._closing:
            if not self._confirm_leave_experiment():
                event.ignore()
                return
            self._closing = True

        if self._device_search_thread is not None:
            self._device_search_thread.requestInterruption()
            self.DeviceSearchStatusLabel.setText("Останавливается поиск...")
        if self._excel_export is not None or self._device_search_thread is not None:
            if self._excel_export is not None:
                self.statusBar().showMessage("Окно закроется после завершения экспорта в Excel")
            self.centralWidget().setEnabled(False)
            event.ignore()
            return

        self._leave_measurements()
        for device in self._connected_devices.values():
            device.monitor.stop_monitoring()
        self.database_accessor.close()
        super().closeEvent(event)
