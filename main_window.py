"""PyQt6 GUI for EhViewer Manga Migrator."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from adb_client import AdbClient, AdbDevice, MdnsService, find_default_adb
from db_sync import (
    DbUpdateResult,
    derive_data_dir,
    get_manifest_path,
    load_migrated_targets_from_manifest,
)
from parser import MangaItem, format_size
from workers import (
    ConnectWorker,
    DbListWorker,
    DbSyncWorker,
    DeviceRefreshWorker,
    MdnsWorker,
    MigrateWorker,
    PairWorker,
    ScanWorker,
)

CONFIG_PATH = Path(__file__).with_name("config.json")
CHECK_SVG_PATH = Path(__file__).with_name("check.svg").as_posix()

MODE_ITEMS = [
    ("移动（校验后删除手机原文件，释放空间）", "move_delete"),
    ("安全移动（校验后挪到 _archived_trash，稍后手动删）", "move_trash"),
    ("仅复制（保留手机原文件）", "copy_only"),
]

STYLESHEET = """
QMainWindow, QDialog {
    background-color: #f6f8fa;
}
QGroupBox {
    font-weight: 600;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    margin-top: 8px;
    padding-top: 10px;
    background-color: #ffffff;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #24292f;
}
QPushButton {
    border: 1px solid #d0d7de;
    border-radius: 5px;
    padding: 5px 12px;
    background-color: #f6f8fa;
    color: #24292f;
}
QPushButton:hover {
    background-color: #eaeef2;
}
QPushButton:disabled {
    color: #8c959f;
    background-color: #f6f8fa;
}
QPushButton#primaryBtn {
    background-color: #0969da;
    color: #ffffff;
    border-color: #0969da;
    font-weight: 600;
}
QPushButton#primaryBtn:hover {
    background-color: #0858b8;
}
QPushButton#primaryBtn:disabled {
    background-color: #94c0f0;
    border-color: #94c0f0;
}
QPushButton#dangerBtn {
    background-color: #cf222e;
    color: #ffffff;
    border-color: #cf222e;
    font-weight: 600;
}
QPushButton#dangerBtn:hover {
    background-color: #a40e26;
}
QLineEdit, QComboBox, QSpinBox {
    border: 1px solid #d0d7de;
    border-radius: 4px;
    padding: 4px 6px;
    background-color: #ffffff;
}
QTableWidget {
    border: 1px solid #d0d7de;
    border-radius: 6px;
    background-color: #ffffff;
    gridline-color: #eaeef2;
    selection-background-color: #ddf4ff;
    selection-color: #24292f;
}
QHeaderView::section {
    background-color: #f6f8fa;
    border: none;
    border-right: 1px solid #d0d7de;
    border-bottom: 1px solid #d0d7de;
    padding: 6px 6px;
    font-weight: 600;
    color: #24292f;
}
QPlainTextEdit {
    border: 1px solid #d0d7de;
    border-radius: 6px;
    background-color: #ffffff;
    font-family: Consolas, "Microsoft YaHei Mono", monospace;
    font-size: 12px;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1.5px solid #8c959f;
    border-radius: 3px;
    background-color: #ffffff;
}
QCheckBox::indicator:hover {
    border-color: #0969da;
}
QCheckBox::indicator:checked {
    background-color: #0969da;
    border-color: #0969da;
    image: url("__CHECK_SVG__");
}
QCheckBox::indicator:disabled {
    background-color: #eaeef2;
    border-color: #d0d7de;
}
""".replace("__CHECK_SVG__", CHECK_SVG_PATH)


class NumericSortItem(QTableWidgetItem):
    """QTableWidgetItem that sorts by numeric/custom value stored in UserRole."""

    def __init__(self, text: str, sort_value) -> None:
        super().__init__(text)
        self.setData(Qt.ItemDataRole.UserRole, sort_value)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        a = self.data(Qt.ItemDataRole.UserRole)
        b = other.data(Qt.ItemDataRole.UserRole)
        if a is None or b is None:
            return super().__lt__(other)
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


class WirelessDialog(QDialog):
    """Dialog for wireless ADB mDNS discovery, pairing, and connecting."""

    def __init__(self, client: AdbClient, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.connected_any = False
        self._workers: list = []

        self.setWindowTitle("无线 ADB 配对与连接")
        self.resize(540, 440)
        self._build_ui()
        self._start_mdns()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        tip = QLabel(
            "<b>提示：</b>Android 11+ 无线调试有<b>两个不同端口</b>：<br>"
            "• <b>配对端口</b>：点开「使用配对码配对设备」弹窗里显示的 IP:端口（弹窗必须保持打开）。<br>"
            "• <b>连接端口</b>：无线调试<b>主页面</b>显示的 IP:端口（配对完成后用来连接）。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet(
            "background-color: #ddf4ff; border: 1px solid #54aeff; "
            "border-radius: 6px; padding: 8px; color: #0a3069;"
        )
        layout.addWidget(tip)

        # mDNS discovery
        mdns_box = QGroupBox("局域网自动发现 (mDNS)")
        mdns_layout = QVBoxLayout(mdns_box)
        self.mdns_list = QListWidget()
        self.mdns_list.itemClicked.connect(self._on_mdns_clicked)
        mdns_layout.addWidget(self.mdns_list)

        mdns_btn_row = QHBoxLayout()
        self.btn_mdns = QPushButton("重新扫描 mDNS")
        self.btn_mdns.clicked.connect(self._start_mdns)
        mdns_btn_row.addWidget(self.btn_mdns)
        self.mdns_hint = QLabel("点击列表项可自动填入下方对应输入框")
        self.mdns_hint.setStyleSheet("color: #57606a;")
        mdns_btn_row.addWidget(self.mdns_hint, 1)
        mdns_layout.addLayout(mdns_btn_row)
        layout.addWidget(mdns_box)

        # Pair section
        pair_box = QGroupBox("1. 首次配对（已配对过可跳过）")
        pair_form = QFormLayout(pair_box)
        self.pair_endpoint = QLineEdit()
        self.pair_endpoint.setPlaceholderText("例如 192.168.31.128:37123（弹窗里的端口）")
        self.pair_code = QLineEdit()
        self.pair_code.setPlaceholderText("6 位配对码")
        pair_row = QHBoxLayout()
        pair_row.addWidget(self.pair_code, 1)
        self.btn_pair = QPushButton("执行配对")
        self.btn_pair.clicked.connect(self._do_pair)
        pair_row.addWidget(self.btn_pair)
        pair_form.addRow("配对地址:", self.pair_endpoint)
        pair_form.addRow("配对码:", pair_row)
        layout.addWidget(pair_box)

        # Connect section
        conn_box = QGroupBox("2. 连接设备")
        conn_form = QFormLayout(conn_box)
        self.conn_endpoint = QLineEdit()
        self.conn_endpoint.setPlaceholderText("例如 192.168.31.128:42047（主页面的端口）")
        conn_row = QHBoxLayout()
        conn_row.addWidget(self.conn_endpoint, 1)
        self.btn_connect = QPushButton("连接")
        self.btn_connect.setObjectName("primaryBtn")
        self.btn_connect.clicked.connect(self._do_connect)
        conn_row.addWidget(self.btn_connect)
        conn_form.addRow("连接地址:", conn_row)
        layout.addWidget(conn_box)

        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)

        close_row = QHBoxLayout()
        close_row.addStretch()
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        close_row.addWidget(btn_close)
        layout.addLayout(close_row)

    def _track_worker(self, w) -> None:
        self._workers.append(w)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)

    def done(self, result: int) -> None:
        for w in list(self._workers):
            if w.isRunning():
                w.quit()
                w.wait(1500)
        super().done(result)

    def _set_status(self, text: str, ok: bool | None = None) -> None:
        self.result_label.setText(text)
        if ok is True:
            self.result_label.setStyleSheet("color: #1a7f37; font-weight: 600;")
        elif ok is False:
            self.result_label.setStyleSheet("color: #cf222e; font-weight: 600;")
        else:
            self.result_label.setStyleSheet("color: #57606a;")

    def _start_mdns(self) -> None:
        self.btn_mdns.setEnabled(False)
        self.mdns_list.clear()
        self.mdns_hint.setText("正在扫描局域网...")
        w = MdnsWorker(self.client, self)
        self._track_worker(w)
        w.finished_ok.connect(self._on_mdns_done)
        w.failed.connect(self._on_mdns_failed)
        w.start()

    def _on_mdns_done(self, services: list[MdnsService]) -> None:
        self.btn_mdns.setEnabled(True)
        if not services:
            self.mdns_hint.setText(
                "未发现 mDNS 服务（若后台有手机助手占用 5037 端口，可尝试把主窗口端口改为 5038）"
            )
            return
        self.mdns_hint.setText(f"发现 {len(services)} 个服务，点击自动填入：")
        for svc in services:
            tag = "[配对]" if svc.is_pairing else "[连接]"
            item = QListWidgetItem(f"{tag} {svc.endpoint}  ({svc.instance})")
            item.setData(Qt.ItemDataRole.UserRole, svc)
            self.mdns_list.addItem(item)

    def _on_mdns_failed(self, err: str) -> None:
        self.btn_mdns.setEnabled(True)
        self.mdns_hint.setText(f"mDNS 扫描失败: {err}")

    def _on_mdns_clicked(self, item: QListWidgetItem) -> None:
        svc: MdnsService = item.data(Qt.ItemDataRole.UserRole)
        if svc.is_pairing:
            self.pair_endpoint.setText(svc.endpoint)
            self.pair_code.setFocus()
        else:
            self.conn_endpoint.setText(svc.endpoint)

    def _do_pair(self) -> None:
        ep = self.pair_endpoint.text().strip()
        code = self.pair_code.text().strip()
        if not ep or not code:
            self._set_status("请填写配对地址和 6 位配对码", False)
            return
        self.btn_pair.setEnabled(False)
        self._set_status(f"正在配对 {ep} ...")
        w = PairWorker(self.client, ep, code, self)
        self._track_worker(w)
        w.done.connect(self._on_pair_done)
        w.start()

    def _on_pair_done(self, ok: bool, msg: str) -> None:
        self.btn_pair.setEnabled(True)
        self._set_status(msg, ok)
        if ok:
            self._start_mdns()

    def _do_connect(self) -> None:
        ep = self.conn_endpoint.text().strip()
        if not ep:
            self._set_status("请填写连接地址（ip:端口）", False)
            return
        self.btn_connect.setEnabled(False)
        self._set_status(f"正在连接 {ep} ...")
        w = ConnectWorker(self.client, ep, self)
        self._track_worker(w)
        w.done.connect(self._on_connect_done)
        w.start()

    def _on_connect_done(self, ok: bool, msg: str) -> None:
        self.btn_connect.setEnabled(True)
        self._set_status(msg, ok)
        if ok:
            self.connected_any = True


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("EhViewer 漫画进度迁移工具 (ADB / PyQt6)")
        self.resize(1180, 760)
        self.setStyleSheet(STYLESHEET)

        self.config = self._load_config()
        self.items: list[MangaItem] = []
        self.row_by_path: dict[str, int] = {}
        self.storage_info: tuple[int, int] | None = None
        self.devices: list[AdbDevice] = []
        self._workers: list = []
        self._migrate_worker: MigrateWorker | None = None
        self._updating_checks = False

        self._build_ui()
        self._apply_config()
        QTimer.singleShot(150, self.refresh_devices)

    # ---- Config ----
    def _load_config(self) -> dict:
        if CONFIG_PATH.is_file():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_config(self) -> None:
        data = {
            "adb_path": self.adb_edit.text().strip(),
            "server_port": self.port_spin.value(),
            "download_dir": self.remote_dir_edit.text().strip(),
            "dest_dir": self.dest_edit.text().strip(),
            "threshold": self.threshold_spin.value(),
            "exclude_unread": self.chk_exclude_unread.isChecked(),
            "mode": self.mode_combo.currentData(),
            "auto_sync_db": self.chk_sync_db.isChecked(),
            "db_overwrite": self.db_mode_combo.currentData() == "overwrite",
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _apply_config(self) -> None:
        adb_default = self.config.get("adb_path") or find_default_adb()
        self.adb_edit.setText(adb_default)
        self.port_spin.setValue(int(self.config.get("server_port", 5037)))
        self.remote_dir_edit.setText(self.config.get("download_dir", "/sdcard/EhViewer/download"))
        default_dest = self.config.get("dest_dir") or str(Path.home() / "EhViewer_Archive")
        self.dest_edit.setText(default_dest)
        threshold = int(self.config.get("threshold", 90))
        self.threshold_spin.setValue(threshold)
        self.threshold_slider.setValue(threshold)
        self.chk_exclude_unread.setChecked(bool(self.config.get("exclude_unread", True)))
        saved_mode = self.config.get("mode", "move_delete")
        idx = self.mode_combo.findData(saved_mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        self.chk_sync_db.setChecked(bool(self.config.get("auto_sync_db", True)))
        db_mode = "overwrite" if self.config.get("db_overwrite", False) else "updated_copy"
        didx = self.db_mode_combo.findData(db_mode)
        if didx >= 0:
            self.db_mode_combo.setCurrentIndex(didx)

    def _client(self) -> AdbClient:
        return AdbClient(
            adb_path=self.adb_edit.text().strip() or find_default_adb(),
            server_port=self.port_spin.value(),
        )

    def _selected_serial(self) -> str:
        dev: AdbDevice | None = self.device_combo.currentData()
        if dev and dev.state == "device":
            return dev.serial
        return ""

    # ---- UI Build ----
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # 1. Device group
        dev_box = QGroupBox("设备连接（支持 USB 有线 / 无线 ADB）")
        dev_layout = QVBoxLayout(dev_box)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("设备:"))
        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(340)
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        row1.addWidget(self.device_combo, 1)

        self.btn_refresh = QPushButton("刷新设备")
        self.btn_refresh.clicked.connect(self.refresh_devices)
        row1.addWidget(self.btn_refresh)

        self.btn_wireless = QPushButton("无线连接 / 配对...")
        self.btn_wireless.clicked.connect(self.open_wireless_dialog)
        row1.addWidget(self.btn_wireless)

        self.btn_disconnect = QPushButton("断开无线")
        self.btn_disconnect.clicked.connect(self.disconnect_selected)
        row1.addWidget(self.btn_disconnect)

        self.storage_label = QLabel("手机存储: -")
        self.storage_label.setStyleSheet("color: #57606a; padding-left: 8px;")
        row1.addWidget(self.storage_label)
        dev_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("手机下载目录:"))
        self.remote_dir_edit = QLineEdit()
        self.remote_dir_edit.setPlaceholderText("留空可自动探测，例如 /sdcard/EhViewer/download")
        row2.addWidget(self.remote_dir_edit, 2)

        row2.addWidget(QLabel("ADB:"))
        self.adb_edit = QLineEdit()
        self.adb_edit.setMinimumWidth(200)
        row2.addWidget(self.adb_edit, 1)
        btn_adb = QPushButton("...")
        btn_adb.setFixedWidth(30)
        btn_adb.clicked.connect(self._browse_adb)
        row2.addWidget(btn_adb)

        row2.addWidget(QLabel("端口:"))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(5037)
        self.port_spin.setFixedWidth(72)
        row2.addWidget(self.port_spin)

        dev_layout.addLayout(row2)
        root.addWidget(dev_box)

        # 2. Filter & Destination group
        ctrl_box = QGroupBox("筛选与迁移设置")
        ctrl_layout = QVBoxLayout(ctrl_box)

        frow1 = QHBoxLayout()
        frow1.addWidget(QLabel("阅读进度阈值:"))
        self.threshold_slider = QSlider(Qt.Orientation.Horizontal)
        self.threshold_slider.setRange(1, 100)
        self.threshold_slider.setValue(90)
        self.threshold_slider.setMinimumWidth(180)
        self.threshold_slider.valueChanged.connect(self._on_slider_changed)
        frow1.addWidget(self.threshold_slider)

        self.threshold_spin = QSpinBox()
        self.threshold_spin.setRange(1, 100)
        self.threshold_spin.setSuffix(" %")
        self.threshold_spin.setValue(90)
        self.threshold_spin.setFixedWidth(72)
        self.threshold_spin.valueChanged.connect(self._on_spin_changed)
        frow1.addWidget(self.threshold_spin)

        self.chk_exclude_unread = QCheckBox("排除未读 (第1页)")
        self.chk_exclude_unread.setChecked(True)
        self.chk_exclude_unread.setToolTip("避免 1~10 页的未读短篇因 (0+1)/pages >= 90% 被误选中")
        self.chk_exclude_unread.stateChanged.connect(self._apply_threshold_selection)
        frow1.addWidget(self.chk_exclude_unread)

        self.chk_only_matched = QCheckBox("仅显示达标")
        self.chk_only_matched.stateChanged.connect(self._apply_filter_visibility)
        frow1.addWidget(self.chk_only_matched)

        frow1.addSpacing(12)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索标题 / GID ...")
        self.search_edit.textChanged.connect(self._apply_filter_visibility)
        frow1.addWidget(self.search_edit, 1)

        self.btn_scan = QPushButton("扫描手机漫画")
        self.btn_scan.setObjectName("primaryBtn")
        self.btn_scan.clicked.connect(self.start_scan)
        frow1.addWidget(self.btn_scan)
        ctrl_layout.addLayout(frow1)

        frow2 = QHBoxLayout()
        frow2.addWidget(QLabel("电脑归档目录:"))
        self.dest_edit = QLineEdit()
        frow2.addWidget(self.dest_edit, 2)
        btn_dest = QPushButton("选择...")
        btn_dest.clicked.connect(self._browse_dest)
        frow2.addWidget(btn_dest)
        btn_open_dest = QPushButton("打开目录")
        btn_open_dest.clicked.connect(self._open_dest)
        frow2.addWidget(btn_open_dest)

        frow2.addSpacing(10)
        frow2.addWidget(QLabel("模式:"))
        self.mode_combo = QComboBox()
        for label, key in MODE_ITEMS:
            self.mode_combo.addItem(label, key)
        frow2.addWidget(self.mode_combo, 1)
        ctrl_layout.addLayout(frow2)

        frow3 = QHBoxLayout()
        self.chk_sync_db = QCheckBox("迁移结束后自动更新手机导出的数据库 (.db) 并推回同目录")
        self.chk_sync_db.setChecked(True)
        self.chk_sync_db.setToolTip(
            "自动从 /sdcard/EhViewer/data/ 拉取最新导出的 .db，备份原库到电脑，\n"
            "仅删除 DOWNLOADS / DOWNLOAD_DIRNAME 中本次迁移的记录，保留历史和收藏，然后推回原目录。"
        )
        frow3.addWidget(self.chk_sync_db)

        self.db_mode_combo = QComboBox()
        self.db_mode_combo.addItem("推回为 *_updated.db（保留手机原库）", "updated_copy")
        self.db_mode_combo.addItem("覆盖手机原 .db（原库已备份到电脑）", "overwrite")
        frow3.addWidget(self.db_mode_combo)

        self.db_status_label = QLabel("导出库: 未检测")
        self.db_status_label.setStyleSheet("color: #57606a;")
        frow3.addWidget(self.db_status_label, 1)

        self.btn_sync_db = QPushButton("立即更新数据库")
        self.btn_sync_db.setToolTip("读取归档清单 ehviewer_archive_manifest.jsonl，立即更新并推回手机导出库")
        self.btn_sync_db.clicked.connect(self.manual_sync_db)
        frow3.addWidget(self.btn_sync_db)
        ctrl_layout.addLayout(frow3)
        root.addWidget(ctrl_box)

        # 3. Splitter: Table + Log
        splitter = QSplitter(Qt.Orientation.Vertical)

        table_container = QWidget()
        tc_layout = QVBoxLayout(table_container)
        tc_layout.setContentsMargins(0, 0, 0, 0)
        tc_layout.setSpacing(6)

        sel_row = QHBoxLayout()
        self.summary_label = QLabel("请点击「扫描手机漫画」读取当前阅读进度。")
        self.summary_label.setStyleSheet("font-weight: 600; color: #24292f;")
        sel_row.addWidget(self.summary_label, 1)

        btn_sel_match = QPushButton("勾选全部达标")
        btn_sel_match.clicked.connect(self._apply_threshold_selection)
        sel_row.addWidget(btn_sel_match)

        btn_sel_visible = QPushButton("全选可见")
        btn_sel_visible.clicked.connect(lambda: self._set_visible_checks(True))
        sel_row.addWidget(btn_sel_visible)

        btn_sel_none = QPushButton("全不选")
        btn_sel_none.clicked.connect(lambda: self._set_all_checks(False))
        sel_row.addWidget(btn_sel_none)
        tc_layout.addLayout(sel_row)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["选", "GID", "标题 / 目录名", "进度", "百分比", "大小", "状态"]
        )
        self.table.setAlternatingRowColors(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.itemChanged.connect(self._on_table_item_changed)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 40)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 140)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 72)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(5, 98)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(6, 130)

        tc_layout.addWidget(self.table)
        splitter.addWidget(table_container)

        log_box = QGroupBox("运行日志")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(6, 6, 6, 6)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(1000)
        log_layout.addWidget(self.log_edit)
        splitter.addWidget(log_box)

        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        # 4. Bottom progress & actions
        bottom = QHBoxLayout()
        bars_col = QVBoxLayout()
        bars_col.setSpacing(4)

        total_row = QHBoxLayout()
        lbl_total = QLabel("总进度:")
        lbl_total.setFixedWidth(68)
        lbl_total.setStyleSheet("color: #24292f; font-weight: 600;")
        total_row.addWidget(lbl_total)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("就绪")
        self.progress_bar.setStyleSheet(
            "QProgressBar { border: 1px solid #d0d7de; border-radius: 4px; background: #eaeef2; "
            "text-align: center; height: 20px; color: #24292f; }"
            "QProgressBar::chunk { background-color: #0969da; border-radius: 3px; }"
        )
        total_row.addWidget(self.progress_bar, 1)
        bars_col.addLayout(total_row)

        item_row = QHBoxLayout()
        lbl_item = QLabel("单本进度:")
        lbl_item.setFixedWidth(68)
        lbl_item.setStyleSheet("color: #57606a;")
        item_row.addWidget(lbl_item)
        self.item_progress_bar = QProgressBar()
        self.item_progress_bar.setRange(0, 100)
        self.item_progress_bar.setValue(0)
        self.item_progress_bar.setFormat("空闲")
        self.item_progress_bar.setStyleSheet(
            "QProgressBar { border: 1px solid #d0d7de; border-radius: 4px; background: #eaeef2; "
            "text-align: center; height: 18px; color: #24292f; font-size: 11px; }"
            "QProgressBar::chunk { background-color: #1a7f37; border-radius: 3px; }"
        )
        item_row.addWidget(self.item_progress_bar, 1)
        bars_col.addLayout(item_row)

        bottom.addLayout(bars_col, 1)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("dangerBtn")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setMinimumHeight(40)
        self.btn_stop.clicked.connect(self.stop_migrate)
        bottom.addWidget(self.btn_stop)

        self.btn_migrate = QPushButton("开始迁移所选")
        self.btn_migrate.setObjectName("primaryBtn")
        self.btn_migrate.setEnabled(False)
        self.btn_migrate.setMinimumHeight(40)
        self.btn_migrate.clicked.connect(self.start_migrate)
        bottom.addWidget(self.btn_migrate)
        root.addLayout(bottom)

    # ---- Helpers ----
    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_edit.appendPlainText(f"[{ts}] {msg}")

    def _track_worker(self, w) -> None:
        self._workers.append(w)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)

    def _browse_adb(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb 可执行文件", self.adb_edit.text(), "adb (adb.exe adb);;All (*)"
        )
        if path:
            self.adb_edit.setText(path)

    def _browse_dest(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择电脑归档目录", self.dest_edit.text())
        if path:
            self.dest_edit.setText(path)
            self._save_config()

    def _open_dest(self) -> None:
        dest = Path(self.dest_edit.text().strip())
        if not dest.exists():
            dest.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(dest))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(dest)])

    # ---- Devices ----
    def refresh_devices(self) -> None:
        self.btn_refresh.setEnabled(False)
        w = DeviceRefreshWorker(self._client(), self)
        self._track_worker(w)
        w.finished_ok.connect(self._on_devices_loaded)
        w.failed.connect(self._on_devices_failed)
        w.start()

    def _on_devices_loaded(self, devices: list[AdbDevice]) -> None:
        self.btn_refresh.setEnabled(True)
        prev_serial = self._selected_serial()
        self.devices = devices
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        restore_idx = 0
        for i, dev in enumerate(devices):
            self.device_combo.addItem(dev.display_text, dev)
            if dev.serial == prev_serial:
                restore_idx = i
        if devices:
            self.device_combo.setCurrentIndex(restore_idx)
        else:
            self.device_combo.addItem("（未检测到已连接设备）", None)
        self.device_combo.blockSignals(False)
        self._on_device_changed()
        ready = sum(1 for d in devices if d.state == "device")
        self.log(f"已刷新设备列表：共 {len(devices)} 台（可用 {ready} 台）")

    def _on_devices_failed(self, err: str) -> None:
        self.btn_refresh.setEnabled(True)
        self.log(f"刷新设备失败: {err}")
        QMessageBox.warning(self, "ADB 错误", f"无法读取设备列表：\n{err}")

    def _on_device_changed(self) -> None:
        dev: AdbDevice | None = self.device_combo.currentData()
        has_device = dev is not None and dev.state == "device"
        self.btn_scan.setEnabled(has_device and self._migrate_worker is None)
        self.btn_disconnect.setEnabled(dev is not None and dev.is_wireless)
        self.btn_sync_db.setEnabled(has_device and self._migrate_worker is None)

    def open_wireless_dialog(self) -> None:
        dlg = WirelessDialog(self._client(), self)
        dlg.exec()
        if dlg.connected_any:
            self.refresh_devices()

    def disconnect_selected(self) -> None:
        dev: AdbDevice | None = self.device_combo.currentData()
        if not dev or not dev.is_wireless:
            return
        ok, msg = self._client().disconnect(dev.serial)
        self.log(msg or ("已断开" if ok else "断开失败"))
        self.refresh_devices()

    # ---- Scanning ----
    def start_scan(self) -> None:
        serial = self._selected_serial()
        if not serial:
            QMessageBox.information(self, "提示", "请先连接一台可用的手机（有线或无线）。")
            return
        self._save_config()
        self.btn_scan.setEnabled(False)
        self.btn_migrate.setEnabled(False)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat("正在扫描手机漫画...")
        self.log(f"开始扫描设备 {serial} ...")

        w = ScanWorker(self._client(), serial, self.remote_dir_edit.text().strip(), self)
        self._track_worker(w)
        w.progress.connect(self.log)
        w.finished_ok.connect(self._on_scan_done)
        w.failed.connect(self._on_scan_failed)
        w.start()

    def _on_scan_done(self, items: list[MangaItem], resolved_dir: str, storage) -> None:
        self.btn_scan.setEnabled(bool(self._selected_serial()))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("扫描完成")
        self.remote_dir_edit.setText(resolved_dir)
        self.storage_info = storage
        if storage:
            free_b, total_b = storage
            self.storage_label.setText(f"手机可用: {format_size(free_b)} / {format_size(total_b)}")
        else:
            self.storage_label.setText("手机存储: -")

        self.items = items
        self._populate_table()
        self._apply_threshold_selection()
        self._save_config()

        v2 = sum(1 for x in items if x.info_format in ("VERSION2", "VERSION1"))
        missing = sum(1 for x in items if x.info_format == "missing")
        self.log(f"扫描完成：{len(items)} 个目录（有效进度 {v2} 本，缺失 .ehviewer {missing} 本）")
        self._refresh_remote_db_hint(resolved_dir)

    def _on_scan_failed(self, err: str) -> None:
        self.btn_scan.setEnabled(bool(self._selected_serial()))
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("扫描失败")
        self.log(f"扫描失败: {err}")
        QMessageBox.critical(self, "扫描失败", err)

    # ---- Table ----
    def _populate_table(self) -> None:
        self._updating_checks = True
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.row_by_path.clear()

        for row, item in enumerate(self.items):
            self.table.insertRow(row)
            self.row_by_path[item.remote_path] = row

            # 0: Real centered QCheckBox widget + NumericSortItem for sorting/data
            chk_item = NumericSortItem("", 0)
            chk_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk_item.setData(Qt.ItemDataRole.UserRole + 1, item.remote_path)
            self.table.setItem(row, 0, chk_item)

            cb_wrap = QWidget()
            cb_wrap.setStyleSheet("background: transparent;")
            cb_layout = QHBoxLayout(cb_wrap)
            cb_layout.setContentsMargins(0, 0, 0, 0)
            cb_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cb = QCheckBox()
            cb.setProperty("remote_path", item.remote_path)
            cb.stateChanged.connect(lambda _st, p=item.remote_path: self._on_row_checkbox_changed(p))
            cb_layout.addWidget(cb)
            self.table.setCellWidget(row, 0, cb_wrap)

            # 1: GID
            gid_num = int(item.gid) if item.gid.isdigit() else -1
            gid_item = NumericSortItem(item.gid or "-", gid_num)
            gid_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 1, gid_item)

            # 2: Title
            title_item = QTableWidgetItem(item.title)
            title_item.setToolTip(item.folder_name)
            self.table.setItem(row, 2, title_item)

            # 3: Progress bar cell
            sort_prog = item.progress if item.has_valid_progress else -1.0
            prog_item = NumericSortItem("", sort_prog)
            self.table.setItem(row, 3, prog_item)
            if item.has_valid_progress:
                bar = QProgressBar()
                bar.setRange(0, 1000)
                bar.setValue(int(round(item.progress * 1000)))
                bar.setTextVisible(True)
                bar.setFormat(f"{item.read_page} / {item.pages}")
                bar.setStyleSheet(self._progress_bar_style(item.progress_percent))
                self.table.setCellWidget(row, 3, bar)
            else:
                prog_item.setText("-")
                prog_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            # 4: Percent
            pct_text = f"{item.progress_percent:.1f}%" if item.has_valid_progress else "-"
            pct_item = NumericSortItem(pct_text, sort_prog)
            pct_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 4, pct_item)

            # 5: Size
            sz_item = NumericSortItem(format_size(item.size_bytes_approx), item.size_kb)
            sz_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 5, sz_item)

            # 6: Status
            st_item = QTableWidgetItem(item.status)
            st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 6, st_item)

        self.table.setSortingEnabled(True)
        self._updating_checks = False

    def _progress_bar_style(self, percent: float) -> str:
        threshold = self.threshold_spin.value()
        color = "#1a7f37" if percent + 1e-9 >= threshold else "#0969da"
        return (
            "QProgressBar { border: 1px solid #d0d7de; border-radius: 4px; "
            "background: #eaeef2; text-align: center; height: 18px; font-size: 11px; color: #24292f; }"
            f"QProgressBar::chunk {{ background-color: {color}; border-radius: 3px; }}"
        )

    def _item_for_row(self, row: int) -> MangaItem | None:
        chk = self.table.item(row, 0)
        if not chk:
            return None
        path = chk.data(Qt.ItemDataRole.UserRole + 1)
        for it in self.items:
            if it.remote_path == path:
                return it
        return None

    def _find_row_by_path(self, remote_path: str) -> int:
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk and chk.data(Qt.ItemDataRole.UserRole + 1) == remote_path:
                return row
        return -1

    def _on_slider_changed(self, val: int) -> None:
        if self.threshold_spin.value() != val:
            self.threshold_spin.blockSignals(True)
            self.threshold_spin.setValue(val)
            self.threshold_spin.blockSignals(False)
        self._apply_threshold_selection()

    def _on_spin_changed(self, val: int) -> None:
        if self.threshold_slider.value() != val:
            self.threshold_slider.blockSignals(True)
            self.threshold_slider.setValue(val)
            self.threshold_slider.blockSignals(False)
        self._apply_threshold_selection()

    def _checkbox_for_row(self, row: int) -> QCheckBox | None:
        wrap = self.table.cellWidget(row, 0)
        if wrap is None:
            return None
        return wrap.findChild(QCheckBox)

    def _on_row_checkbox_changed(self, remote_path: str) -> None:
        row = self._find_row_by_path(remote_path)
        if row >= 0:
            cb = self._checkbox_for_row(row)
            chk_item = self.table.item(row, 0)
            if cb and chk_item:
                chk_item.setData(Qt.ItemDataRole.UserRole, 1 if cb.isChecked() else 0)
        if not self._updating_checks:
            self._update_summary()

    def _apply_threshold_selection(self) -> None:
        threshold = float(self.threshold_spin.value())
        exclude_unread = self.chk_exclude_unread.isChecked()

        self._updating_checks = True
        for row in range(self.table.rowCount()):
            item = self._item_for_row(row)
            if not item:
                continue
            matched = item.matches_threshold(threshold, exclude_unread)
            chk = self.table.item(row, 0)
            cb = self._checkbox_for_row(row)
            st_item = self.table.item(row, 6)
            if not item.migrated:
                if cb:
                    cb.blockSignals(True)
                    cb.setChecked(matched)
                    cb.blockSignals(False)
                if chk:
                    chk.setData(Qt.ItemDataRole.UserRole, 1 if matched else 0)
                if item.error:
                    st_item.setText("失败")
                    st_item.setForeground(QColor("#cf222e"))
                elif matched:
                    st_item.setText("达标")
                    st_item.setForeground(QColor("#1a7f37"))
                elif item.info_format == "missing":
                    st_item.setText("缺失 .ehviewer")
                    st_item.setForeground(QColor("#9a6700"))
                elif item.info_format == "other":
                    st_item.setText("格式异常")
                    st_item.setForeground(QColor("#9a6700"))
                elif item.is_unread:
                    st_item.setText("未读")
                    st_item.setForeground(QColor("#57606a"))
                else:
                    st_item.setText("未达标")
                    st_item.setForeground(QColor("#57606a"))

            bg = QColor("#dafbe1") if (matched and not item.migrated) else (
                QColor("#f6f8fa") if item.migrated else QColor("#ffffff")
            )
            for col in range(self.table.columnCount()):
                cell = self.table.item(row, col)
                if cell:
                    cell.setBackground(bg)

            bar = self.table.cellWidget(row, 3)
            if isinstance(bar, QProgressBar):
                bar.setStyleSheet(self._progress_bar_style(item.progress_percent))

        self._updating_checks = False
        self._apply_filter_visibility()
        self._update_summary()

    def _apply_filter_visibility(self) -> None:
        only_matched = self.chk_only_matched.isChecked()
        keyword = self.search_edit.text().strip().lower()
        threshold = float(self.threshold_spin.value())
        exclude_unread = self.chk_exclude_unread.isChecked()

        for row in range(self.table.rowCount()):
            item = self._item_for_row(row)
            if not item:
                continue
            visible = True
            if only_matched and not item.matches_threshold(threshold, exclude_unread):
                visible = False
            if visible and keyword:
                if keyword not in item.folder_name.lower() and keyword not in item.gid.lower():
                    visible = False
            self.table.setRowHidden(row, not visible)

    def _set_visible_checks(self, checked: bool) -> None:
        self._updating_checks = True
        for row in range(self.table.rowCount()):
            if self.table.isRowHidden(row):
                continue
            item = self._item_for_row(row)
            if item and not item.migrated:
                cb = self._checkbox_for_row(row)
                if cb:
                    cb.blockSignals(True)
                    cb.setChecked(checked)
                    cb.blockSignals(False)
                self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, 1 if checked else 0)
        self._updating_checks = False
        self._update_summary()

    def _set_all_checks(self, checked: bool) -> None:
        self._updating_checks = True
        for row in range(self.table.rowCount()):
            item = self._item_for_row(row)
            if item and not item.migrated:
                cb = self._checkbox_for_row(row)
                if cb:
                    cb.blockSignals(True)
                    cb.setChecked(checked)
                    cb.blockSignals(False)
                self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, 1 if checked else 0)
        self._updating_checks = False
        self._update_summary()

    def _on_table_item_changed(self, cell: QTableWidgetItem) -> None:
        pass

    def _checked_items(self) -> list[MangaItem]:
        selected: list[MangaItem] = []
        for row in range(self.table.rowCount()):
            cb = self._checkbox_for_row(row)
            if cb and cb.isChecked():
                item = self._item_for_row(row)
                if item and not item.migrated:
                    selected.append(item)
        return selected

    def _update_summary(self) -> None:
        if not self.items:
            self.summary_label.setText("请点击「扫描手机漫画」读取当前阅读进度。")
            self.btn_migrate.setEnabled(False)
            return
        threshold = float(self.threshold_spin.value())
        exclude_unread = self.chk_exclude_unread.isChecked()
        total_kb = sum(x.size_kb for x in self.items if not x.migrated)
        matched = [x for x in self.items if x.matches_threshold(threshold, exclude_unread)]
        matched_kb = sum(x.size_kb for x in matched)
        checked = self._checked_items()
        checked_kb = sum(x.size_kb for x in checked)

        self.summary_label.setText(
            f"共 {len(self.items)} 本 ({format_size(total_kb * 1024)})  |  "
            f"达标(≥{int(threshold)}%) {len(matched)} 本 ({format_size(matched_kb * 1024)})  |  "
            f"已勾选 {len(checked)} 本 ({format_size(checked_kb * 1024)})"
        )
        self.btn_migrate.setEnabled(
            bool(checked) and bool(self._selected_serial()) and self._migrate_worker is None
        )

    # ---- Migration ----
    def start_migrate(self) -> None:
        serial = self._selected_serial()
        if not serial:
            QMessageBox.warning(self, "未连接设备", "请先连接手机。")
            return
        targets = self._checked_items()
        if not targets:
            QMessageBox.information(self, "未选择", "请先勾选要迁移的漫画。")
            return
        dest_text = self.dest_edit.text().strip()
        if not dest_text:
            QMessageBox.warning(self, "未设置目录", "请先选择电脑归档目录。")
            return

        dest_root = Path(dest_text)
        mode = self.mode_combo.currentData()
        mode_text = self.mode_combo.currentText()
        est_size = format_size(sum(x.size_kb for x in targets) * 1024)

        reply = QMessageBox.question(
            self,
            "确认迁移",
            f"即将处理 <b>{len(targets)}</b> 本漫画（约 {est_size}）<br>"
            f"目标目录：{dest_root}<br>"
            f"操作模式：{mode_text}<br><br>"
            "每本都会在电脑端校验<b>文件数 + 总字节数</b>完全一致后，才执行手机端清理。<br>"
            "确认开始吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._save_config()
        self.btn_migrate.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress_bar.setRange(0, len(targets))
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(f"准备迁移 0 / {len(targets)}")

        self._migrate_worker = MigrateWorker(
            client=self._client(),
            serial=serial,
            download_dir=self.remote_dir_edit.text().strip(),
            items=targets,
            dest_root=dest_root,
            mode=mode,
            verify=True,
            parent=self,
        )
        self._migrate_worker.item_started.connect(self._on_migrate_item_started)
        self._migrate_worker.item_progress.connect(self._on_migrate_item_progress)
        self._migrate_worker.item_finished.connect(self._on_migrate_item_finished)
        self._migrate_worker.all_done.connect(self._on_migrate_all_done)
        self._migrate_worker.start()

    def stop_migrate(self) -> None:
        if self._migrate_worker:
            self._migrate_worker.cancel()
            self.btn_stop.setEnabled(False)
            self.log("已请求停止（正在终止当前拉取并清理临时文件）...")

    def _on_migrate_item_started(self, idx: int, total: int, item: MangaItem) -> None:
        self.progress_bar.setValue(idx - 1)
        short = item.title[:36] + ("…" if len(item.title) > 36 else "")
        self.progress_bar.setFormat(f"[{idx}/{total}] 迁移中: {short}")
        self.item_progress_bar.setRange(0, 100)
        self.item_progress_bar.setValue(0)
        self.item_progress_bar.setFormat("准备中...")
        self.log(f"[{idx}/{total}] 开始迁移: {item.folder_name}")

    def _on_migrate_item_progress(self, done_bytes: int, total_bytes: int, stage: str) -> None:
        if total_bytes <= 0:
            self.item_progress_bar.setRange(0, 0)
            self.item_progress_bar.setFormat(stage)
            return
        self.item_progress_bar.setRange(0, 100)
        pct = min(100, int(done_bytes * 100 / total_bytes))
        self.item_progress_bar.setValue(pct)
        if stage == "正在拉取...":
            self.item_progress_bar.setFormat(
                f"{stage} {format_size(done_bytes)} / {format_size(total_bytes)} ({pct}%)"
            )
        else:
            self.item_progress_bar.setFormat(f"{stage} ({pct}%)")

    def _on_migrate_item_finished(
        self, idx: int, total: int, item: MangaItem, ok: bool, msg: str, record
    ) -> None:
        self.progress_bar.setValue(idx)
        self.item_progress_bar.setRange(0, 100)
        self.item_progress_bar.setValue(100 if ok else 0)
        self.item_progress_bar.setFormat("本条完成" if ok else f"失败: {msg[:30]}")
        row = self._find_row_by_path(item.remote_path)
        self._updating_checks = True
        if ok:
            item.migrated = True
            item.error = ""
            action_map = {"deleted": "已移动(已删)", "trashed": "已移至暂存", "kept": "已复制"}
            status_txt = action_map.get(record.get("phone_action", ""), "已完成")
            if record.get("already_existed"):
                status_txt += "(秒传)"
            item.status = status_txt
            if row >= 0:
                cb = self._checkbox_for_row(row)
                if cb:
                    cb.blockSignals(True)
                    cb.setChecked(False)
                    cb.setEnabled(False)
                    cb.blockSignals(False)
                self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, 0)
                st = self.table.item(row, 6)
                st.setText(status_txt)
                st.setForeground(QColor("#0969da"))
                for col in range(self.table.columnCount()):
                    c = self.table.item(row, col)
                    if c:
                        c.setBackground(QColor("#f6f8fa"))
            self.log(
                f"[{idx}/{total}] ✓ {status_txt}: {record.get('local_name')} "
                f"({record.get('file_count')} 文件, {format_size(record.get('total_bytes', 0))})"
            )
        else:
            item.error = msg
            if row >= 0:
                st = self.table.item(row, 6)
                st.setText("失败")
                st.setToolTip(msg)
                st.setForeground(QColor("#cf222e"))
            self.log(f"[{idx}/{total}] ✗ 失败: {item.folder_name} -> {msg}")
        self._updating_checks = False
        self._update_summary()

    def _refresh_remote_db_hint(self, download_dir: str) -> None:
        serial = self._selected_serial()
        if not serial:
            return
        data_dir = derive_data_dir(download_dir)
        w = DbListWorker(self._client(), serial, data_dir, self)
        self._track_worker(w)

        def _on_list(dbs: list[str]) -> None:
            if dbs:
                latest_name = dbs[0].rsplit("/", 1)[-1]
                self.db_status_label.setText(f"最新导出库: {latest_name}")
                self.db_status_label.setToolTip("\n".join(dbs))
                self.log(f"检测到手机导出数据库: {dbs[0]}")
            else:
                self.db_status_label.setText(f"未在 {data_dir} 找到 .db")
                self.db_status_label.setToolTip("请先在 EhViewer 设置 → 高级 → 导出数据 中导出数据库")

        w.finished_ok.connect(_on_list)
        w.start()

    def manual_sync_db(self) -> None:
        serial = self._selected_serial()
        if not serial:
            QMessageBox.information(self, "提示", "请先连接手机。")
            return
        dest_text = self.dest_edit.text().strip()
        if not dest_text:
            QMessageBox.warning(self, "未设置目录", "请先选择电脑归档目录。")
            return
        dest_root = Path(dest_text)
        manifest_path = get_manifest_path(dest_root)
        gids, folders = load_migrated_targets_from_manifest(manifest_path)
        if not gids and not folders:
            QMessageBox.information(
                self,
                "无迁移记录",
                f"在归档清单中未找到已移出手机的漫画记录：\n{manifest_path}\n\n"
                "请先执行一次迁移（移动模式），或确认电脑归档目录设置正确。",
            )
            return
        self._start_db_sync(
            gids=gids,
            folders=folders,
            prefix_summary=f"准备按归档清单清理 {len(gids)} 条 GID 记录并推回手机数据库。",
            show_popup=True,
        )

    def _start_db_sync(
        self,
        gids: set[str],
        folders: set[str],
        prefix_summary: str,
        show_popup: bool = True,
    ) -> None:
        serial = self._selected_serial()
        if not serial:
            return
        dest_root = Path(self.dest_edit.text().strip())
        overwrite = self.db_mode_combo.currentData() == "overwrite"
        self.btn_sync_db.setEnabled(False)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat("正在更新并推回数据库...")
        self.log(prefix_summary)

        w = DbSyncWorker(
            client=self._client(),
            serial=serial,
            download_dir=self.remote_dir_edit.text().strip(),
            dest_root=dest_root,
            removed_gids=gids,
            removed_folders=folders,
            overwrite_remote=overwrite,
            parent=self,
        )
        self._track_worker(w)

        def _on_ok(res: DbUpdateResult) -> None:
            self.btn_sync_db.setEnabled(bool(self._selected_serial()))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("数据库已同步")
            self.db_status_label.setText(f"已更新: {res.remote_dest_path.rsplit('/', 1)[-1]}")
            msg = (
                f"数据库已更新并推回手机！\n\n"
                f"来源: {res.remote_source_path}\n"
                f"推回: {res.remote_dest_path}\n"
                f"电脑备份: {res.local_backup_path}\n"
                f"DOWNLOADS: {res.before_downloads} → {res.after_downloads}（删除 {res.removed_downloads} 条）\n"
                f"DOWNLOAD_DIRNAME: {res.before_dirnames} → {res.after_dirnames}（删除 {res.removed_dirnames} 条）\n"
                f"schema 版本: {res.user_version}（integrity_check: OK）\n\n"
                f"重要提示：EhViewer 的「导入数据」为只增不删（合并导入）。\n"
                f"若要彻底去掉手机里残留的旧下载记录，需先清空下载记录或清除应用数据后再导入该文件\n"
                f"（注意清除应用数据会重置设置并需重新登录）。\n"
                f"历史记录、本地收藏等表均已完整保留。"
            )
            self.log(msg.replace("\n\n", "\n"))
            if show_popup:
                QMessageBox.information(self, "数据库更新完成", msg)

        def _on_fail(err: str) -> None:
            self.btn_sync_db.setEnabled(bool(self._selected_serial()))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("数据库同步失败")
            self.log(f"数据库同步失败: {err}")
            if show_popup:
                QMessageBox.warning(self, "数据库同步失败", err)

        w.finished_ok.connect(_on_ok)
        w.failed.connect(_on_fail)
        w.start()

    def _on_migrate_all_done(
        self,
        ok_count: int,
        fail_count: int,
        freed_bytes: int,
        removed_gids: list[str],
        removed_folders: list[str],
    ) -> None:
        self._migrate_worker = None
        self.btn_stop.setEnabled(False)
        self.btn_scan.setEnabled(bool(self._selected_serial()))
        self.btn_sync_db.setEnabled(bool(self._selected_serial()))
        self._update_summary()
        self.progress_bar.setFormat(f"完成: 成功 {ok_count}, 失败 {fail_count}")
        dest_root = Path(self.dest_edit.text().strip())
        summary = f"迁移结束！成功 {ok_count} 本，失败 {fail_count} 本，释放手机空间约 {format_size(freed_bytes)}。"
        self.log(summary)
        manifest_path = get_manifest_path(dest_root)
        self.log(f"归档清单已记录至: {manifest_path}")

        if self.chk_sync_db.isChecked() and (removed_gids or removed_folders):
            # Combine manifest history + current run so repeated migrations stay in sync
            all_gids, all_folders = load_migrated_targets_from_manifest(manifest_path)
            all_gids.update(g for g in removed_gids if str(g).isdigit())
            all_folders.update(f for f in removed_folders if f)
            self._start_db_sync(
                gids=all_gids,
                folders=all_folders,
                prefix_summary=f"{summary} 正在自动更新并推回手机导出数据库（累计 {len(all_gids)} 条 GID）...",
                show_popup=True,
            )
        else:
            QMessageBox.information(self, "迁移完成", summary)

    def closeEvent(self, event) -> None:
        self._save_config()
        if self._migrate_worker and self._migrate_worker.isRunning():
            reply = QMessageBox.question(
                self,
                "正在迁移",
                "当前仍有迁移任务在运行，确定退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._migrate_worker.cancel()
            self._migrate_worker.wait(2000)
        for w in list(self._workers):
            if w.isRunning():
                w.quit()
                w.wait(1500)
        event.accept()
