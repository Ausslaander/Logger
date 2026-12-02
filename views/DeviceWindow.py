from datetime import datetime
from uuid import uuid4

from PyQt6 import uic
from PyQt6.QtCore import Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QMainWindow, QMessageBox

from accessors.measurement_journal import MeasurementRow
from config import DEVICE_WINDOW_UI
from hardware.device_monitor import DeviceMonitor, MonitoredDevice
from hardware.device_state import DeviceState
from services.internal_logger import InternalLogger
from views.MeasurementPlot import MeasurementPlot


class DeviceWindow(QMainWindow):
    """Общее окно наблюдения и записи для подключённых приборов."""

    closed = pyqtSignal()
    recording_state_changed = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._devices: dict[str, MonitoredDevice] = {}
        self._recording_session = None
        self._recording_devices: set[str] = set()
        self._stopping_recording = False
        self._recording_error = False
        self._closing = False
        self._recording_notice = None
        self._experiment_start_time = 0.0
        self._plot_elapsed = 0.0

        uic.loadUi(DEVICE_WINDOW_UI, self)
        self.measurement_plots = []
        for index in range(16):
            plot = MeasurementPlot(self)
            self.PlotsLayout.addWidget(plot, index // 2, index % 2)
            self.measurement_plots.append(plot)
        self.PlotsLayout.setColumnStretch(0, 1)
        self.PlotsLayout.setColumnStretch(1, 1)

        self.StartRecordingButton.clicked.connect(self._start_recording)
        self.StopRecordingButton.clicked.connect(self.stop_recording)
        self.update_recording_buttons()

    def add_device(self, device: MonitoredDevice):
        monitor = device.monitor
        device_module = monitor.device_module
        device_id = device_module.DEVICE_ID
        if device_id in self._devices:
            return

        parameters = device_module.PLOT_PARAMETERS
        self._devices[device_id] = device
        monitor.measurement_read.connect(self._on_measurement_read)
        monitor.recording_finished.connect(self._on_recording_finished)
        monitor.finished.connect(self._on_monitor_finished)

        for plot in self.measurement_plots:
            plot.add_device(device_id, device.display_name, parameters)
        self.update_recording_buttons()

    def remove_device(self, device_id):
        monitor = self._devices.pop(device_id).monitor
        monitor.measurement_read.disconnect(self._on_measurement_read)
        monitor.recording_finished.disconnect(self._on_recording_finished)
        monitor.finished.disconnect(self._on_monitor_finished)
        for plot in self.measurement_plots:
            plot.remove_device(device_id)
        self.update_recording_buttons()

    @property
    def is_recording(self) -> bool:
        return self._recording_session is not None

    def recording_status(self, device_id: str) -> tuple[str, str] | None:
        if device_id not in self._recording_devices:
            return None
        if self._stopping_recording:
            return "Завершение записи...", "#d99000"
        if self._devices[device_id].state == DeviceState.ONLINE:
            return "Запись данных", "#3489df"
        return "Нет связи. Ожидание прибора", "#d63c3c"

    def update_recording_buttons(self):
        self.StartRecordingButton.setEnabled(
            not self._closing and not self.is_recording
            and any(device.state == DeviceState.ONLINE for device in self._devices.values())
        )
        self.StopRecordingButton.setEnabled(self.is_recording and not self._stopping_recording)

    def _start_recording(self):
        if not self.StartRecordingButton.isEnabled() or not self.parent().ensure_measurement_file():
            return
        if self._closing or not self.StartRecordingButton.isEnabled():
            return
        devices = {
            device_id: device for device_id, device in self._devices.items()
            if device.state == DeviceState.ONLINE or device.monitor.isRunning()
        }
        started = datetime.now().astimezone().isoformat(timespec="milliseconds")
        try:
            start_time = self.parent().measurement_start_time()
            if start_time is None:
                start_time = datetime.fromisoformat(started).timestamp()
        except Exception as error:
            QMessageBox.warning(self, "Ошибка истории измерений", str(error))
            return

        self._recording_error = False
        if not self._append_rows([
            self._new_row(device, started, note="Начало записи") for device in devices.values()
        ]):
            return

        self._experiment_start_time = start_time
        self._plot_elapsed = 0.0
        for plot in self.measurement_plots:
            plot.clear()
        self._recording_session = object()
        self._recording_devices = set(devices)
        for device in devices.values():
            device.link_lost = False
            device.elapsed = 0.0
            device.monitor.recording_session = self._recording_session
        self.update_recording_buttons()
        self.recording_state_changed.emit()

    def stop_recording(self):
        if not self.is_recording or self._stopping_recording:
            return

        self._stopping_recording = True
        for device_id in self._recording_devices:
            self._devices[device_id].monitor.finish_recording()
        self.update_recording_buttons()
        self.recording_state_changed.emit()

    @pyqtSlot(object)
    def _on_recording_finished(self, session):
        monitor = self.sender()
        if session is self._recording_session and isinstance(monitor, DeviceMonitor):
            self._finish_device_recording(monitor.device_module.DEVICE_ID)

    def _finish_device_recording(self, device_id):
        if device_id not in self._recording_devices:
            return
        self._recording_devices.remove(device_id)
        if not self._recording_devices:
            self._recording_session = None
            self._stopping_recording = False
            if self._recording_notice is not None:
                self._recording_notice.close()
        self._append_rows([self._new_row(self._devices[device_id], note="Конец записи")])
        self.update_recording_buttons()
        self.recording_state_changed.emit()

    def _new_row(self, device, timestamp=None, values=(), note=""):
        return MeasurementRow(
            uuid4().hex, device.key,
            timestamp or datetime.now().astimezone().isoformat(timespec="milliseconds"),
            device.monitor.device_module.MEASUREMENT_COLUMNS, values, note,
        )

    def _append_rows(self, rows):
        try:
            self.parent().measurement_journal().append(rows)
        except Exception as error:
            if not self._recording_error:
                self._recording_error = True
                self.stop_recording()
                QMessageBox.warning(self, "Ошибка журнала измерений", str(error))
            return False
        for row in rows:
            message = row.note or "; ".join(
                f"{column} = {value}"
                for column, value in zip(row.columns, row.values)
            )
            InternalLogger.log(f"{row.device} [{row.timestamp}] {message}")
        return True

    @pyqtSlot(object, str, object)
    def _on_measurement_read(self, session, timestamp, values):
        if session is not self._recording_session or self._recording_error:
            return
        monitor = self.sender()
        if not isinstance(monitor, DeviceMonitor):
            return
        device_id = monitor.device_module.DEVICE_ID
        if device_id not in self._recording_devices:
            return
        device = self._devices[device_id]
        rows = []
        if values is None:
            if not device.link_lost:
                rows.append(self._new_row(device, timestamp, note="Связь потеряна"))
            device.link_lost = True
        else:
            if device.link_lost:
                rows.append(self._new_row(device, timestamp, note="Связь восстановлена после обрыва"))
            device.link_lost = False
            rows.append(self._new_row(device, timestamp, values))

        if rows and not self._append_rows(rows):
            return
        self._update_plots(device_id, device, timestamp, values)

    def _update_plots(self, device_id, device, timestamp, values):
        elapsed = datetime.fromisoformat(timestamp).timestamp() - self._experiment_start_time
        device.elapsed = max(device.elapsed, elapsed)
        self._plot_elapsed = max(self._plot_elapsed, device.elapsed)
        readings = dict(zip(device.monitor.device_module.MEASUREMENT_COLUMNS, values or ()))
        for plot in self.measurement_plots:
            plot.add_sample(device_id, device.elapsed, readings)
            plot.advance_time(self._plot_elapsed)

    @pyqtSlot()
    def _on_monitor_finished(self):
        monitor = self.sender()
        if isinstance(monitor, DeviceMonitor) and not self._closing:
            device = self._devices.get(monitor.device_module.DEVICE_ID)
            if device is not None and device.monitor is monitor:
                self._finish_device_recording(monitor.device_module.DEVICE_ID)

    def show_recording_notice(self):
        if self._recording_notice is None:
            self._recording_notice = QMessageBox(self)
            self._recording_notice.setWindowTitle("Идёт запись измерений")
            self._recording_notice.setIcon(QMessageBox.Icon.Information)
            self._recording_notice.setModal(False)
            self._recording_notice.addButton("Понятно", QMessageBox.ButtonRole.AcceptRole)
        if self._stopping_recording:
            text = "Дождитесь завершения записи измерений."
        else:
            text = (
                "Идёт активная запись измерений. Закрыть окно невозможно. "
                "Сначала нажмите «Остановить запись»."
            )
        self._recording_notice.setText(text)
        self._recording_notice.show()
        self._recording_notice.raise_()
        self._recording_notice.activateWindow()

    def closeEvent(self, event):
        if self.is_recording:
            event.ignore()
            self.show_recording_notice()
            return
        if not self._closing:
            self._closing = True
            self.closed.emit()
        super().closeEvent(event)
