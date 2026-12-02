from collections import deque
from math import isfinite

from PyQt6.QtCore import QPointF, QRectF, QSignalBlocker, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLineEdit, QSizePolicy, QVBoxLayout, QWidget, QCheckBox
)


class MeasurementPlot(QFrame):
    """Независимый выбор параметра и график последних двух минут."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumWidth(320)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._parameters_by_device = {}
        self.device_combo = QComboBox(self)
        self.device_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.device_combo.addItem("Выберите прибор", None)
        self.device_combo.setAccessibleName("Прибор для графика")

        self.parameter_combo = QComboBox(self)
        self.parameter_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.parameter_combo.setMinimumContentsLength(14)
        self.parameter_combo.addItem("Выберите параметр", None)
        self.parameter_combo.setEnabled(False)
        self.parameter_combo.setAccessibleName("Параметр для графика")

        self.current_value = QLineEdit("—", self)
        self.current_value.setReadOnly(True)
        self.current_value.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.current_value.setFixedWidth(120)
        self.current_value.setAccessibleName("Текущее значение")
        self.current_value.setToolTip("Текущее значение выбранного параметра")

        self.checkbox = QCheckBox("Активировать блок",self)
        self.checkbox.setChecked(False)
        self.checkbox.toggled.connect(self.checkbox_toggled)

        layout = QVBoxLayout(self)
        layout.addWidget(self.checkbox)

        controls = QHBoxLayout()
        controls.addWidget(self.parameter_combo, 1)
        controls.addWidget(self.current_value)
        self.content = QWidget(self)
        self.content.setVisible(self.checkbox.isChecked())
        self.canvas = PlotCanvas(self.content)
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.addWidget(self.device_combo)
        content_layout.addLayout(controls)
        content_layout.addWidget(self.canvas, 1)
        layout.addWidget(self.content)
        self.device_combo.currentIndexChanged.connect(self._change_device)
        self.parameter_combo.currentIndexChanged.connect(self._change_parameter)

    def add_device(self, device_id, name, parameters):
        self._parameters_by_device[device_id] = parameters
        self.device_combo.addItem(name, device_id)

    def remove_device(self, device_id):
        index = self.device_combo.findData(device_id)
        if index < 0:
            return
        was_selected = self.device_combo.currentIndex() == index
        with QSignalBlocker(self.device_combo):
            self.device_combo.removeItem(index)
            if was_selected:
                self.device_combo.setCurrentIndex(0)
        del self._parameters_by_device[device_id]
        if was_selected:
            self._change_device()

    def _change_device(self):
        device_id = self.device_combo.currentData()
        self.device_combo.setToolTip(self.device_combo.currentText())
        with QSignalBlocker(self.parameter_combo):
            self.parameter_combo.clear()
            self.parameter_combo.addItem("Выберите параметр", None)
            for parameter in self._parameters_by_device.get(device_id, ()):
                title = f"{parameter.name}, {parameter.unit}" if parameter.unit else parameter.name
                self.parameter_combo.addItem(title, parameter)
        self.parameter_combo.setEnabled(self.parameter_combo.count() > 1)
        self._change_parameter()

    def _change_parameter(self):
        parameter = self.parameter_combo.currentData()
        self.parameter_combo.setToolTip(self.parameter_combo.currentText())
        self.canvas.clear(parameter.unit if parameter else "")
        self.current_value.setText("—")

    def clear(self):
        self.canvas.reset_time()
        self.canvas.clear(self.canvas.unit)
        self.current_value.setText("—")

    def add_sample(self, device_id, elapsed: float, values: dict):
        if not self.checkbox.isChecked():
            return
        if self.device_combo.currentData() != device_id:
            return
        parameter = self.parameter_combo.currentData()
        if parameter is not None:
            value = values.get(parameter.key)
            self.canvas.add_sample(elapsed, value)
            self.current_value.setText(
                f"{value:g}" if isinstance(value, (int, float)) and isfinite(value) else "—"
            )

    def advance_time(self, elapsed: float):
        if not self.checkbox.isChecked():
            return
        if self.parameter_combo.currentIndex() > 0:
            self.canvas.advance_time(elapsed)

    def checkbox_toggled(self,state: bool):
        self.content.setVisible(state)
        if not state:
            self.clear()


class PlotCanvas(QWidget):
    WINDOW_SECONDS = 120

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(180)
        self.unit = ""
        self._elapsed = 0.0
        self._points = deque()

    def clear(self, unit: str):
        self.unit = unit
        self._points.clear()
        self.update()

    def reset_time(self):
        self._elapsed = 0.0

    def add_sample(self, elapsed: float, value):
        if not isinstance(value, (int, float)) or not isfinite(value):
            value = None
        self._points.append((elapsed, value))
        self.advance_time(elapsed)

    def advance_time(self, elapsed: float):
        self._elapsed = max(self._elapsed, elapsed)
        while self._points and self._points[0][0] < self._elapsed - self.WINDOW_SECONDS:
            self._points.popleft()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        painter.fillRect(self.rect(), palette.base())
        area = QRectF(72, 20, self.width() - 88, self.height() - 58)
        painter.setPen(palette.mid().color())
        painter.drawRect(area)
        painter.setPen(palette.text().color())
        painter.drawText(QRectF(0, 0, 66, 20), Qt.AlignmentFlag.AlignCenter, self.unit)
        painter.drawText(
            QRectF(area.left(), area.bottom() + 20, area.width(), 18),
            Qt.AlignmentFlag.AlignCenter, "Время от начала испытания, с",
        )

        valid_values = [value for _, value in self._points if value is not None]
        if valid_values:
            minimum, maximum = min(valid_values), max(valid_values)
            padding = max((maximum - minimum) * 0.1, abs(maximum) * 0.01, 0.1)
            minimum -= padding
            maximum += padding
        end = max(self._elapsed, 10)
        start = max(0, end - self.WINDOW_SECONDS)

        for tick in range(5):
            fraction = tick / 4
            x = area.left() + fraction * area.width()
            painter.setPen(palette.mid().color())
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            painter.setPen(palette.text().color())
            painter.drawText(
                QRectF(x - 28, area.bottom() + 1, 56, 18),
                Qt.AlignmentFlag.AlignCenter, f"{start + fraction * (end - start):.4g}",
            )
            if valid_values:
                y = area.bottom() - fraction * area.height()
                painter.setPen(palette.mid().color())
                painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
                painter.setPen(palette.text().color())
                painter.drawText(
                    QRectF(0, y - 9, area.left() - 7, 18),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    f"{minimum + fraction * (maximum - minimum):.4g}",
                )

        if not valid_values:
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, "Ожидание измерений")
            return

        path = QPainterPath()
        connected = False
        last_point = None
        for elapsed, value in self._points:
            if value is None:
                connected = False
                continue
            point = QPointF(
                area.left() + (elapsed - start) / (end - start) * area.width(),
                area.bottom() - (value - minimum) / (maximum - minimum) * area.height(),
            )
            if connected:
                path.lineTo(point)
            else:
                path.moveTo(point)
            connected = True
            last_point = point
        painter.setClipRect(area.adjusted(-3, -3, 3, 3))
        painter.setPen(QPen(QColor("#3489df"), 2))
        painter.drawPath(path)
        if last_point is not None:
            painter.setBrush(QColor("#3489df"))
            painter.drawEllipse(last_point, 3, 3)
