from datetime import datetime

from PyQt5.QtCore import Qt, QAbstractTableModel, QModelIndex

from ..rpc.constants import LightState
from .devicemodel import DeviceTableModel

LIGHT_STATES = {
    LightState.LIGHT_STATE_OFF: "关",
    LightState.LIGHT_STATE_ON: "开",
    LightState.LIGHT_STATE_BASIC: "基础",
    LightState.LIGHT_STATE_BREATHE: "呼吸",
    LightState.LIGHT_STATE_BLINK: "闪烁",
}
RADAR_STATUS = {0: "无检测", 1: "检测到"}


class ReportTableModel(QAbstractTableModel):
    """订阅上报表：按 MAC 去重，每行保存该设备最新一条上报。"""
    COLUMNS = ["MAC 地址", "类型", "位置(G,X,Y)", "设备状态", "灯光状态", "亮度(%)", "雷达", "更新时间"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._reports = []
        self._rows = {}  # mac -> row

    def rowCount(self, parent=QModelIndex()):
        return len(self._reports)

    def columnCount(self, parent=QModelIndex()):
        return len(self.COLUMNS)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or role != Qt.DisplayRole:
            return None
        report = self._reports[index.row()]
        col = index.column()
        if col == 0:
            return report["mac"]
        if col == 1:
            return DeviceTableModel.DEVICE_TYPES.get(report["device_type"], str(report["device_type"]))
        if col == 2:
            return f"({report['pos_g']}, {report['pos_x']}, {report['pos_y']})"
        if col == 3:
            return DeviceTableModel.DEVICE_STATES.get(report["device_state"], str(report["device_state"]))
        if col == 4:
            return LIGHT_STATES.get(report["light_state"], str(report["light_state"]))
        if col == 5:
            return str(report["light_duty"])
        if col == 6:
            return RADAR_STATUS.get(report["radar_status"], str(report["radar_status"]))
        if col == 7:
            return report["updated_at"]

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLUMNS[section]

    def upsert(self, report: dict):
        """按 mac 更新已有行（dataChanged）或追加新行。"""
        report["updated_at"] = datetime.now().strftime("%H:%M:%S")
        row = self._rows.get(report["mac"])
        if row is None:
            row = len(self._reports)
            self.beginInsertRows(QModelIndex(), row, row)
            self._rows[report["mac"]] = row
            self._reports.append(report)
            self.endInsertRows()
        else:
            self._reports[row].update(report)
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.COLUMNS) - 1))
