import logging
import serial
import struct
import time
from io import BytesIO

from PyQt5.QtCore import pyqtSlot as Slot, QSortFilterProxyModel, QTimer
from PyQt5.QtWidgets import QMainWindow, QFileDialog, QAbstractItemView, QLabel

from .mainwindow_ui import Ui_MainWindow
from .devicemodel import DeviceTableModel
from .reportmodel import ReportTableModel
from .workers import ScanWorker, OTAWorker
from .appsettings import get_serial_config
from .settingsdialog import SettingsDialog
from ..utils import log_exception
from ..rpc.exceptions import RPCPktError
from ..rpc.protobuffer import ProtoBuffer
from ..rpc.rpc import GatewaySerialRPC, RPCMessage, PeerAddress, build_light_ctl_msg, build_channel_set_msg, \
    build_config_get_msg, build_config_set_msg, build_device_reboot_msg, parse_device_report
from ..rpc.constants import RPCMsgType, TARGET_BROADCAST, TARGET_BY_SELECT, TARGET_GROUP, TARGET_USB, \
    TARGET_LIGHT_GROUP, TARGET_GW_GROUP, CONFIG_NS_MAX_SIZE, CONFIG_KEY_MAX_SIZE, ConfigValType, LightState, \
    ESPNOW_CHANNEL_ALL, ESPNOW_CHANNEL_CURRENT, RadarLinkMode, RadarLinkModeOptions

LOG = logging.getLogger(__name__)

LightModeOptions = [
    ("灯暗(无人)", LightState.LIGHT_STATE_OFF),
    ("灯亮(有人)", LightState.LIGHT_STATE_ON),
    ("闪烁", LightState.LIGHT_STATE_BLINK),
    ("呼吸", LightState.LIGHT_STATE_BREATHE),
]

ChannelOptions = [
    ("通道1", 1),
    ("通道2", 2),
    ("通道3", 3),
    ("通道4", 4),
    ("通道5", 5),
    ("通道6", 6),
    ("通道7", 7),
    ("通道8", 8),
    ("通道9", 9),
    ("通道10", 10),
    ("通道11", 11),
    ("通道12", 12),
    ("通道13", 13),
]

TargetOptions = [
    ("广播", TARGET_BROADCAST),
    ("所选设备", TARGET_BY_SELECT),
    # ("组播", TARGET_GROUP),
    ("组播 - 灯具", TARGET_LIGHT_GROUP),
    ("组播 - 网关", TARGET_GW_GROUP),
    ("USB调试器", TARGET_USB),
]

DeviceTypeOptions = [
    ("全部", -1),
    ("灯具", 0),
    ("网关", 1),
]


class MainWindow(QMainWindow, Ui_MainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        # UI
        self.setupUi(self)

        self._serial_config = get_serial_config()
        self.gateway_rpc = None

        # 菜单
        menu_file = self.menubar.addMenu("文件")
        action_settings = menu_file.addAction("设置")
        action_settings.setShortcut("Ctrl+,")
        action_settings.triggered.connect(self._on_settings)

        for k, v in ChannelOptions:
            self.edit_channel.addItem(k, v)

        for k, v in LightModeOptions:
            self.edit_light_mode.addItem(k, v)

        for k,v in DeviceTypeOptions:
            self.edit_device_type_filter.addItem(k, v)

        for k,v in TargetOptions:
            self.edit_target_select.addItem(k, v)

        for k,v in RadarLinkModeOptions:
            self.edit_radar_link_mode.addItem(k, v)

        # 设备列表模型
        self.device_model = DeviceTableModel(self)
        self.device_proxy_model = QSortFilterProxyModel(self)
        self.device_proxy_model.setSourceModel(self.device_model)
        self.deviceListView.setModel(self.device_proxy_model)
        self.deviceListView.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.deviceListView.setSelectionMode(QAbstractItemView.MultiSelection)
        self.deviceListView.setSortingEnabled(True)

        # 工作线程
        self._scan_worker = None
        self._ota_worker = None

        self.ota_progress.setValue(0)

        # USB 调试器（网关自身）MAC 状态栏标签
        self._usb_debugger_mac = None
        self.label_usb_debugger = QLabel("USB调试器: 未知")
        self.statusbar.addPermanentWidget(self.label_usb_debugger)

        # 数据订阅
        self.report_model = ReportTableModel(self)
        self.reportListView.setModel(self.report_model)
        self.reportListView.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._report_count = 0
        self._report_timer = QTimer(self)
        self._report_timer.setInterval(200)
        self._report_timer.timeout.connect(self._on_report_poll)

        # 设备类型过滤
        self.edit_device_type_filter.currentIndexChanged.connect(self._on_device_type_filter_changed)

    @log_exception
    def _on_device_type_filter_changed(self):
        type_filter = self.edit_device_type_filter.currentData()
        if type_filter == -1:
            self.device_proxy_model.setFilterFixedString("")
        else:
            type_name = DeviceTableModel.DEVICE_TYPES.get(type_filter, "")
            self.device_proxy_model.setFilterKeyColumn(1)
            self.device_proxy_model.setFilterFixedString(type_name)

    def _ensure_rpc(self):
        """懒初始化串口连接。"""
        if self.gateway_rpc is None:
            cfg = self._serial_config
            self.gateway_rpc = GatewaySerialRPC(
                port=cfg["port"],
                baudrate=cfg["baudrate"],
                bytesize=cfg["bytesize"],
                parity=cfg["parity"],
                stopbits=cfg["stopbits"],
                timeout=cfg["timeout"],
            )
            self._query_usb_debugger_mac()
        return self.gateway_rpc

    def _query_usb_debugger_mac(self):
        """查询网关自身 MAC（USB 调试器身份）。旧固件回 CMD_ERROR 或超时则保持未知，不影响调用方。"""
        try:
            self.gateway_rpc.write_message(RPCMessage(mtype=RPCMsgType.CMD_DEVICE_INFO_REQ))
            msg = self.gateway_rpc.read_message()
            if msg is not None and msg.mtype == RPCMsgType.CMD_DEVICE_INFO_REP \
                    and msg.payload and len(msg.payload) >= 6:
                self._usb_debugger_mac = str(PeerAddress(msg.payload[:6]))
            else:
                LOG.warning("USB debugger info query: unexpected reply %s", msg)
        except Exception as e:
            LOG.warning("USB debugger info query failed: %s", e)
        self._update_usb_debugger_label()

    def _update_usb_debugger_label(self):
        if self._usb_debugger_mac:
            self.label_usb_debugger.setText(f"USB调试器: {self._usb_debugger_mac}")
        else:
            self.label_usb_debugger.setText("USB调试器: 未知")

    @staticmethod
    def _join_worker(worker):
        """阻塞等待工作线程真正退出。run() 返回后线程仍在收尾，此时丢弃引用会让 PyQt 析构
        仍在运行的 QThread（qFatal 闪退），所以置 None 之前必须 wait()。"""
        if worker is not None:
            worker.wait()

    @Slot()
    @log_exception
    def on_btn_scan_clicked(self):
        """扫描按钮 — 扫描设备。"""
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return
        if self._ota_worker is not None and self._ota_worker.isRunning():
            self.statusbar.showMessage("OTA 进行中，无法扫描")
            return

        try:
            rpc = self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        self.device_model.clear()
        self.btn_scan.setEnabled(False)
        self.btn_all_channel_scan.setEnabled(False)
        self.btn_scan.setText("扫描中...")
        self.btn_all_channel_scan.setText("扫描中...")

        self._scan_worker = ScanWorker(rpc, ESPNOW_CHANNEL_CURRENT)
        self._scan_worker.device_found.connect(self._on_device_found)
        self._scan_worker.scan_finished.connect(self._on_scan_finished)
        self._scan_worker.scan_error.connect(self._on_scan_error)
        self._scan_worker.start()

    @Slot()
    @log_exception
    def on_btn_all_channel_scan_clicked(self):
        """全频道扫描按钮 — 扫描设备。"""
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return
        if self._ota_worker is not None and self._ota_worker.isRunning():
            self.statusbar.showMessage("OTA 进行中，无法扫描")
            return

        try:
            rpc = self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        self.device_model.clear()
        self.btn_scan.setEnabled(False)
        self.btn_all_channel_scan.setEnabled(False)
        self.btn_scan.setText("扫描中...")
        self.btn_all_channel_scan.setText("扫描中...")

        self._scan_worker = ScanWorker(rpc, ESPNOW_CHANNEL_ALL)
        self._scan_worker.device_found.connect(self._on_device_found)
        self._scan_worker.scan_finished.connect(self._on_scan_finished)
        self._scan_worker.scan_error.connect(self._on_scan_error)
        self._scan_worker.start()

    @Slot(dict)
    @log_exception
    def _on_device_found(self, device):
        self.device_model.add_device(device)

    @Slot()
    @log_exception
    def _on_scan_finished(self):
        self.btn_scan.setEnabled(True)
        self.btn_all_channel_scan.setEnabled(True)
        self.btn_scan.setText("扫描")
        self.btn_all_channel_scan.setText("全频道扫描")
        self.statusbar.showMessage(f"扫描完成，发现 {self.device_model.rowCount()} 个设备")
        if self._usb_debugger_mac is None and self.device_model.rowCount() > 0:
            gw_addr = self.device_model.index(0, 8).data()
            if gw_addr:
                self._usb_debugger_mac = gw_addr
                self._update_usb_debugger_label()
        self._join_worker(self._scan_worker)
        self._scan_worker = None

    @Slot(str)
    @log_exception
    def _on_scan_error(self, err_msg):
        self.btn_scan.setEnabled(True)
        self.btn_all_channel_scan.setEnabled(True)
        self.btn_scan.setText("扫描")
        self.btn_all_channel_scan.setText("全频道扫描")
        self.statusbar.showMessage(f"扫描错误: {err_msg}")
        self._join_worker(self._scan_worker)
        self._scan_worker = None

    @Slot()
    @log_exception
    def on_btn_app_flash_clicked(self):
        """烧录按钮 — 开始 OTA 升级。"""
        if self._ota_worker is not None and self._ota_worker.isRunning():
            return
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self.statusbar.showMessage("扫描进行中，无法烧录")
            return

        # 获取选中的设备
        rows = set(idx.row() for idx in self.deviceListView.selectionModel().selectedRows())
        if not rows:
            self.statusbar.showMessage("请先选择要升级的设备")
            return

        firmware_path = self.edit_upgrade_rom.text().strip()
        if not firmware_path:
            self.statusbar.showMessage("请先选择固件文件")
            return

        try:
            rpc = self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        peer_addrs = self.device_model.get_peer_addresses(rows)
        self.ota_progress.setValue(0)
        self.ota_status_label.setText("")
        self.btn_app_flash.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.btn_all_channel_scan.setEnabled(False)

        self._ota_worker = OTAWorker(rpc, peer_addrs, firmware_path)
        self._ota_worker.progress_updated.connect(self.ota_progress.setValue)
        self._ota_worker.progress_detail.connect(self._on_ota_progress_detail)
        self._ota_worker.ota_finished.connect(self._on_ota_finished)
        self._ota_worker.ota_error.connect(self._on_ota_error)
        self._ota_worker.start()

    @Slot(dict)
    @log_exception
    def _on_ota_finished(self, result):
        self.btn_app_flash.setEnabled(True)
        self.btn_scan.setEnabled(True)
        self.btn_all_channel_scan.setEnabled(True)
        self.ota_status_label.setText("")
        n_ok = len(result["successed"])
        n_fail = len(result["unfinished"])
        self.statusbar.showMessage(f"烧录完成: 成功 {n_ok}, 失败 {n_fail}")
        self._join_worker(self._ota_worker)
        self._ota_worker = None

    @Slot(str)
    @log_exception
    def _on_ota_error(self, err_msg):
        self.btn_app_flash.setEnabled(True)
        self.btn_scan.setEnabled(True)
        self.btn_all_channel_scan.setEnabled(True)
        self.ota_status_label.setText("")
        self.statusbar.showMessage(f"烧录错误: {err_msg}")
        self._join_worker(self._ota_worker)
        self._ota_worker = None

    @Slot(int, str, str)
    @log_exception
    def _on_ota_progress_detail(self, pct, speed_text, eta_text):
        parts = []
        if speed_text:
            parts.append(speed_text)
        if eta_text:
            parts.append(eta_text)
        self.ota_status_label.setText("  |  ".join(parts))

    @Slot()
    @log_exception
    def on_btn_light_on_clicked(self):
        """灯亮"""
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = LightState.LIGHT_STATE_BASIC
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=100)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_light_off_clicked(self):
        """灯暗"""
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = LightState.LIGHT_STATE_BASIC
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=0)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_light_blink_clicked(self):
        """灯闪烁"""
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = LightState.LIGHT_STATE_BLINK
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=0)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_light_breathe_clicked(self):
        """灯呼吸"""
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = LightState.LIGHT_STATE_BREATHE
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=0)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_light_brightness_set_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = LightState.LIGHT_STATE_BASIC
        brightness = self.edit_light_brightness.value()
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=brightness)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()
        pass

    @Slot()
    @log_exception
    def on_btn_light_mode_set_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        pos_g = int(self.edit_pos_g.text() or "0")
        pos_x = int(self.edit_pos_x.text() or "0")
        pos_y = int(self.edit_pos_y.text() or "0")
        state = self.edit_light_mode.currentData()
        msg = build_light_ctl_msg(addrs, pos_g, pos_x, pos_y, state=state, duty=0)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_channel_set_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        channel = self.edit_channel.currentData()
        msg = build_channel_set_msg(addrs, channel)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    @Slot()
    @log_exception
    def on_btn_config_read_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        def parse_kv(msg: RPCMessage, defaultValue=None):
            if msg.mtype == RPCMsgType.CMD_ERROR:
                return None, None, None, defaultValue

            pb = ProtoBuffer(msg.payload)
            ns = pb.read_fix_string(CONFIG_NS_MAX_SIZE, "utf-8")
            key = pb.read_fix_string(CONFIG_KEY_MAX_SIZE, "utf-8")
            vtype = pb.read_uint8()
            value = defaultValue

            data_len = len(msg.payload) - CONFIG_NS_MAX_SIZE - CONFIG_KEY_MAX_SIZE - 1
            if vtype == ConfigValType.TYPE_I8:
                value = pb.read_int8()
            elif vtype == ConfigValType.TYPE_U8:
                value = pb.read_uint8()
            elif vtype == ConfigValType.TYPE_I16:
                value = pb.read_int16()
            elif vtype == ConfigValType.TYPE_U16:
                value = pb.read_uint16()
            elif vtype == ConfigValType.TYPE_I32:
                value = pb.read_int32()
            elif vtype == ConfigValType.TYPE_U32:
                value = pb.read_uint32()
            elif vtype == ConfigValType.TYPE_BLOB:
                value = pb.read_bytes(data_len)
            elif vtype == ConfigValType.TYPE_STR:
                value = pb.read_fix_string(data_len, "utf-8")

            return ns, key, vtype, value

        addrs = self._get_selected_addrs()
        if len(addrs) != 1:
            self.statusbar.showMessage(f"配置读写只能选择一个设备")
            return

        self.statusbar.showMessage(f"读取配置信息......")
        self.statusbar.repaint()

        msg = build_config_get_msg(addrs, "pos_g")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, "")
        self.edit_pos_g.setText(str(val))

        msg = build_config_get_msg(addrs, "pos_x")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, "")
        self.edit_pos_x.setText(str(val))

        msg = build_config_get_msg(addrs, "pos_y")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, "")
        self.edit_pos_y.setText(str(val))

        msg = build_config_get_msg(addrs, "led_on_duty")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 100)
        self.edit_light_on_duty.setValue(val)

        msg = build_config_get_msg(addrs, "led_off_duty")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 10)
        self.edit_light_off_duty.setValue(val)

        msg = build_config_get_msg(addrs, "led_off_delay")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_light_off_delay.setValue(val)

        msg = build_config_get_msg(addrs, "led_on_fade")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_led_on_fade.setValue(val)

        msg = build_config_get_msg(addrs, "led_off_fade")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_led_off_fade.setValue(val)

        msg = build_config_get_msg(addrs, "radar_lk_mode")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 3)
        idx = self.edit_radar_link_mode.findData(val)
        if idx != -1:
            self.edit_radar_link_mode.setCurrentIndex(idx)

        msg = build_config_get_msg(addrs, "radar_lk_range")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, -65)
        self.edit_radar_link_range.setValue(val)

        msg = build_config_get_msg(addrs, "radar_th")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_radar_threshold.setValue(val)

        msg = build_config_get_msg(addrs, "radar_lt_th")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_radar_light_threshold.setValue(val)

        msg = build_config_get_msg(addrs, "radar_delay")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg, 0)
        self.edit_radar_delay.setValue(val)

        msg = build_config_get_msg(addrs, "gateway_addr")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg)

        if val is None:
            val = "ff:ff:ff:ff:ff:ff"
        self.edit_gw_addr.setText(str(PeerAddress(val)))

        msg = build_config_get_msg(addrs, "radar_lk_items")
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()
        _, _, _, val = parse_kv(msg)

        offset = 0
        lines = []
        while val and len(val) >= offset + 3:
            g, x, y = struct.unpack_from("<BBB", val, offset)
            lines.append(f"{x},{y}")

            offset += 3

        self.edit_radar_link_items.setPlainText("\n".join(lines))

        self.statusbar.showMessage(f"读取配置完成")
        pass

    @Slot()
    @log_exception
    def on_btn_config_write_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_selected_addrs()
        if len(addrs) != 1:
            self.statusbar.showMessage(f"配置读写只能选择一个设备")
            return

        pos_g = int(self.edit_pos_g.text())
        pos_x = int(self.edit_pos_x.text())
        pos_y = int(self.edit_pos_y.text())
        light_on_duty = self.edit_light_on_duty.value()
        light_off_duty = self.edit_light_off_duty.value()
        light_off_delay = self.edit_light_off_delay.value()
        led_on_fade = self.edit_led_on_fade.value()
        led_off_fade = self.edit_led_off_fade.value()
        radar_link_mode = self.edit_radar_link_mode.currentData()
        radar_link_range = self.edit_radar_link_range.value()

        self.updateStatusMessage("写入配置...")
        msg = build_config_set_msg(addrs, "pos_g", ConfigValType.TYPE_U8, pos_g)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "pos_x", ConfigValType.TYPE_U8, pos_x)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "pos_y", ConfigValType.TYPE_U8, pos_y)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "led_on_duty", ConfigValType.TYPE_U8, light_on_duty)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "led_off_duty", ConfigValType.TYPE_U8, light_off_duty)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()


        msg = build_config_set_msg(addrs, "led_off_delay", ConfigValType.TYPE_U16, light_off_delay)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "led_on_fade", ConfigValType.TYPE_U16, led_on_fade)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "led_off_fade", ConfigValType.TYPE_U16, led_off_fade)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "radar_lk_mode", ConfigValType.TYPE_U8, radar_link_mode)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "radar_lk_range", ConfigValType.TYPE_I8, radar_link_range)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        radar_th = self.edit_radar_threshold.value()
        radar_lt_th = self.edit_radar_light_threshold.value()
        radar_delay = self.edit_radar_delay.value()

        msg = build_config_set_msg(addrs, "radar_th", ConfigValType.TYPE_U32, radar_th)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "radar_lt_th", ConfigValType.TYPE_U8, radar_lt_th)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        msg = build_config_set_msg(addrs, "radar_delay", ConfigValType.TYPE_U16, radar_delay)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()

        try:
            gw_addr = PeerAddress(self.edit_gw_addr.text())
        except Exception as e:
            self.updateStatusMessage("无效的网关地址")
            pass
        msg = build_config_set_msg(addrs, "gateway_addr", ConfigValType.TYPE_BLOB, gw_addr.peer_addr)
        self.gateway_rpc.write_message(msg)
        msg = self.gateway_rpc.read_message()


        try:
            lines = self.edit_radar_link_items.toPlainText().splitlines()
            buf = BytesIO()
            for line in lines:
                rx, ry = [int(v) for v in line.split(",")]
                buf.write(struct.pack("<BBB", 0, rx, ry))

            msg = build_config_set_msg(addrs, "radar_lk_items", ConfigValType.TYPE_BLOB, buf.getvalue())
            self.gateway_rpc.write_message(msg)
            msg = self.gateway_rpc.read_message()
        except Exception as e:
            LOG.exception(e)
            self.updateStatusMessage("雷达直接联动输入错误: 无效的灯具地址")
            return

        self.updateStatusMessage("配置写入完成")

        msg = build_device_reboot_msg(addrs, 100)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()

    def updateStatusMessage(self, msg, repaint=False):
        self.statusbar.showMessage(msg)
        self.statusbar.repaint()

    @Slot()
    @log_exception
    def on_btn_reboot_clicked(self):
        try:
            self._ensure_rpc()
        except Exception as e:
            self.statusbar.showMessage(f"串口打开失败: {e}")
            return

        addrs = self._get_target_addrs()
        msg = build_device_reboot_msg(addrs, 100)
        self.gateway_rpc.write_message(msg)
        self.gateway_rpc.read_message()
        pass

    def _get_target_addrs(self):
        """根据"""
        target_select = self.edit_target_select.currentData()
        if target_select == TARGET_BROADCAST:
            return [PeerAddress("ff:ff:ff:ff:ff:ff")]
        elif target_select == TARGET_LIGHT_GROUP:
            return [PeerAddress(b"ESP\x00\xff\xff")]
        elif target_select == TARGET_GW_GROUP:
            return [PeerAddress(b"ESP\x01\xff\xff")]
        elif target_select == TARGET_USB:
            return [PeerAddress("00:00:00:00:00:00")]
        elif target_select == TARGET_BY_SELECT:
            rows = set(self.device_proxy_model.mapToSource(idx).row()
                       for idx in self.deviceListView.selectionModel().selectedRows())
            if rows:
                return self.device_model.get_peer_addresses(rows)
        return []

    def _get_selected_addrs(self):
        """获取选中设备的 PeerAddress 列表，未选中则为空列表（广播）。"""
        rows = set(self.device_proxy_model.mapToSource(idx).row()
                   for idx in self.deviceListView.selectionModel().selectedRows())
        if rows:
            return self.device_model.get_peer_addresses(rows)
        return []

    @Slot()
    @log_exception
    def on_btn_select_file_clicked(self):
        filename, _ = QFileDialog.getOpenFileName(self, "选择固件文件")
        if filename:
            self.edit_upgrade_rom.setText(filename)

    @Slot()
    @log_exception
    def _on_settings(self):
        dlg = SettingsDialog(self)
        if dlg.exec_() == SettingsDialog.Accepted:
            if self.btn_report_subscribe.isChecked():
                self.btn_report_subscribe.setChecked(False)  # 触发 UNSUB，再关闭串口
            if self.gateway_rpc is not None:
                if self.gateway_rpc.serial.is_open:
                    self.gateway_rpc.serial.close()
                self.gateway_rpc = None
            self._serial_config = get_serial_config()
            self.statusbar.showMessage(f"设置已更新，串口: {self._serial_config['port']}")

    @Slot(bool)
    @log_exception
    def on_btn_report_subscribe_toggled(self, checked):
        """订阅按钮 — 开始/停止接收设备状态上报。SUB/UNSUB 网关无应答，不读回复。"""
        if not checked:
            self._stop_report_subscription()
            return
        try:
            rpc = self._ensure_rpc()
            rpc.poll()  # 丢弃订阅前缓冲区中残留的报文
            rpc.write_message(RPCMessage(mtype=RPCMsgType.CMD_DEVICE_REPORT_SUB))
        except Exception as e:
            LOG.exception("订阅失败")
            self.statusbar.showMessage(f"订阅失败: {e}")
            self._reset_subscribe_button()
            self.label_report_status.setText("未订阅")
            return
        self.btn_report_subscribe.setText("停止订阅")
        self.label_report_status.setText("订阅中，等待设备上报...")
        self._report_timer.start()

    def _stop_report_subscription(self):
        self._report_timer.stop()
        if self.gateway_rpc is not None:
            try:
                self.gateway_rpc.write_message(RPCMessage(mtype=RPCMsgType.CMD_DEVICE_REPORT_UNSUB))
            except Exception as e:
                LOG.warning("发送取消订阅失败: %s", e)
            self._on_report_poll()
        self._reset_subscribe_button()
        self.label_report_status.setText(f"未订阅，共接收 {self._report_count} 条上报")

    def _reset_subscribe_button(self):
        self.btn_report_subscribe.blockSignals(True)
        self.btn_report_subscribe.setChecked(False)
        self.btn_report_subscribe.blockSignals(False)
        self.btn_report_subscribe.setText("开始订阅")

    @Slot()
    @log_exception
    def _on_report_poll(self):
        """QTimer 槽：非阻塞取回 PUB 帧并刷新订阅表。扫描/OTA 线程持有串口期间跳过（PUB 由 read_message 缓存，下次取回）。"""
        rpc = self.gateway_rpc
        if rpc is None or not rpc.serial.is_open:
            return
        if (self._scan_worker is not None and self._scan_worker.isRunning()) or \
                (self._ota_worker is not None and self._ota_worker.isRunning()):
            return
        try:
            msgs = rpc.poll()
        except serial.SerialException as e:
            self.statusbar.showMessage(f"串口读取失败: {e}")
            self.btn_report_subscribe.setChecked(False)
            return
        for msg in msgs:
            if msg.mtype != RPCMsgType.CMD_DEVICE_REPORT_PUB:
                LOG.debug("忽略未请求的报文: type=%d", msg.mtype)
                continue
            try:
                report = parse_device_report(msg.payload)
            except RPCPktError as e:
                LOG.warning("设备上报解析失败: %s", e)
                continue
            self.report_model.upsert(report)
            self._report_count += 1
        if self.btn_report_subscribe.isChecked():
            self.label_report_status.setText(
                f"订阅中，已接收 {self._report_count} 条，{self.report_model.rowCount()} 个设备")

    def closeEvent(self, event):
        if self.btn_report_subscribe.isChecked():
            self.btn_report_subscribe.setChecked(False)
        # 关窗时扫描/OTA 可能仍在运行：等线程退出，否则窗口析构会连带销毁运行中的 QThread
        if self._ota_worker is not None and self._ota_worker.isRunning():
            self._ota_worker.requestInterruption()  # OTA 在下一个分片边界尽快退出，不再等全程
        self._join_worker(self._scan_worker)
        self._join_worker(self._ota_worker)
        super().closeEvent(event)
