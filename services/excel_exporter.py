from collections import defaultdict
from contextlib import closing
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PyQt6.QtCore import QThread

from accessors.measurement_journal import MeasurementJournal


class ExcelExporter:
    """Экспорт данных испытания в Excel."""

    @staticmethod
    def export(
        file_path: str,
        exp_data,
        comments: list[tuple],
        measurements=(),
    ):
        """
        Создаёт Excel-книгу с общими данными, комментариями и измерениями.

        Args:
            file_path: путь для сохранения XLSX-файла.
            exp_data: объект ExpData с данными испытания.
            comments: список комментариев из DatabaseAccessor.
                      Формат записи:
                      (id, created_at, last_edited, text).
        """

        workbook = Workbook()

        # Лист с общими данными испытания.
        general_sheet = workbook.active
        general_sheet.title = "Общие данные"

        general_sheet.append(["Параметр", "Значение"])

        general_data = [
            ("Номер испытания", exp_data.exp_id),
            ("Изделие", exp_data.product_name),
            ("Исполнитель", exp_data.executor_name),
            ("Дата испытания", exp_data.exp_date),
            ("Описание", exp_data.description),
        ]

        for parameter, value in general_data:
            general_sheet.append([parameter, value])

        # Лист с комментариями.
        comments_sheet = workbook.create_sheet("Комментарии")

        comments_sheet.append([
            "Время создания",
            "Последнее изменение",
            "Комментарий",
        ])

        for comment_id, created_at, last_edited, text in comments:
            comments_sheet.append([
                created_at,
                last_edited,
                text,
            ])

        groups = defaultdict(list)
        for row in measurements:
            groups[row.device].append(row)
        for device, rows in groups.items():
            title = re.sub(r"[\\/*?:\[\]]", " ", device.replace(" / ", " "))
            sheet = workbook.create_sheet(title[:31])
            columns = tuple(dict.fromkeys(column for row in rows for column in row.columns))
            sheet.append(("Временная метка", *columns, "Примечание"))
            for row in rows:
                sheet.append(row.cells(columns))

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(fill_type="solid", fgColor="4472C4")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        body_alignment = Alignment(vertical="top", wrap_text=True)
        for sheet in workbook.worksheets:
            widths = []
            for cell in sheet[1]:
                if cell.data_type in ("f", "e"):
                    cell.data_type = "s"
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_alignment
                widths.append(len(str(cell.value or "")))

            sheet.freeze_panes = "A2"

            for row in sheet.iter_rows(min_row=2):
                for index, cell in enumerate(row):
                    if cell.data_type in ("f", "e"):
                        cell.data_type = "s"
                    cell.alignment = body_alignment
                    widths[index] = max(widths[index], len(str(cell.value or "")))

            for index, width in enumerate(widths, start=1):
                sheet.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 15), 60)

        destination = Path(file_path)
        temporary_path = None
        try:
            with NamedTemporaryFile(dir=destination.parent, suffix=".xlsx", delete=False) as output:
                temporary_path = Path(output.name)
                workbook.save(output)
            temporary_path.replace(destination)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


class ExcelExportThread(QThread):
    """Формирует книгу из снимка испытания в отдельном потоке."""

    def __init__(self, file_path, exp_data, comments, snapshot, pending_rows, parent=None):
        super().__init__(parent)
        self.file_path = file_path
        self.error = None
        self._exp_data = exp_data
        self._comments = comments
        self._snapshot = snapshot
        self._pending_rows = pending_rows

    def run(self):
        try:
            with closing(self._snapshot) as snapshot:
                measurements = MeasurementJournal.merge_rows(snapshot, self._pending_rows)
            ExcelExporter.export(self.file_path, self._exp_data, self._comments, measurements)
        except Exception as error:
            self.error = str(error) or type(error).__name__
