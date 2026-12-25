"""Background QThread workers so the PyQt6 UI stays responsive."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from adb_client import AdbClient, AdbError
from db_sync import DbUpdateResult, list_remote_dbs, sync_exported_db
from parser import MangaItem


class DeviceRefreshWorker(QThread):
    finished_ok = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, client: AdbClient, parent=None) -> None:
        super().__init__(parent)
        self.client = client

    def run(self) -> None:
        try:
            devices = self.client.list_devices()
            self.finished_ok.emit(devices)
        except Exception as exc:
            self.failed.emit(str(exc))


class MdnsWorker(QThread):
    finished_ok = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, client: AdbClient, parent=None) -> None:
        super().__init__(parent)
        self.client = client

    def run(self) -> None:
        try:
            self.finished_ok.emit(self.client.mdns_services())
        except Exception as exc:
            self.failed.emit(str(exc))


class PairWorker(QThread):
    done = pyqtSignal(bool, str)

    def __init__(self, client: AdbClient, ip_port: str, code: str, parent=None) -> None:
        super().__init__(parent)
        self.client = client
        self.ip_port = ip_port
        self.code = code

    def run(self) -> None:
        try:
            ok, msg = self.client.pair(self.ip_port, self.code)
            self.done.emit(ok, msg)
        except Exception as exc:
            self.done.emit(False, str(exc))


class ConnectWorker(QThread):
    done = pyqtSignal(bool, str)

    def __init__(self, client: AdbClient, ip_port: str, parent=None) -> None:
        super().__init__(parent)
        self.client = client
        self.ip_port = ip_port

    def run(self) -> None:
        try:
            ok, msg = self.client.connect(self.ip_port)
            self.done.emit(ok, msg)
        except Exception as exc:
            self.done.emit(False, str(exc))


class ScanWorker(QThread):
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(list, str, object)  # items, resolved_dir, storage_info
    failed = pyqtSignal(str)

    def __init__(self, client: AdbClient, serial: str, download_dir: str, parent=None) -> None:
        super().__init__(parent)
        self.client = client
        self.serial = serial
        self.download_dir = download_dir

    def run(self) -> None:
        try:
            target_dir = self.download_dir.strip()
            if not target_dir:
                self.progress.emit("正在自动探测 EhViewer 下载目录...")
                target_dir = self.client.detect_download_dir(self.serial)
            items = self.client.scan_downloads(self.serial, target_dir, progress_cb=self.progress.emit)
            storage = self.client.get_storage_info(self.serial, target_dir)
            self.finished_ok.emit(items, target_dir, storage)
        except Exception as exc:
            self.failed.emit(str(exc))


class MigrateWorker(QThread):
    item_started = pyqtSignal(int, int, object)     # index, total, MangaItem
    item_progress = pyqtSignal(int, int, str)       # done_bytes, total_bytes, stage_text
    item_finished = pyqtSignal(int, int, object, bool, str, object)  # idx, total, item, ok, msg, record
    all_done = pyqtSignal(int, int, int, list, list)  # ok, fail, freed_bytes, removed_gids, removed_folders

    def __init__(
        self,
        client: AdbClient,
        serial: str,
        download_dir: str,
        items: list[MangaItem],
        dest_root: Path,
        mode: str,
        verify: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.serial = serial
        self.download_dir = download_dir
        self.items = items
        self.dest_root = dest_root
        self.mode = mode
        self.verify = verify
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        total = len(self.items)
        ok_count = 0
        fail_count = 0
        freed_bytes = 0
        removed_gids: list[str] = []
        removed_folders: list[str] = []

        for idx, item in enumerate(self.items, start=1):
            if self._cancelled:
                break
            self.item_started.emit(idx, total, item)
            try:
                record = self.client.migrate_item(
                    serial=self.serial,
                    download_dir=self.download_dir,
                    item=item,
                    dest_root=self.dest_root,
                    mode=self.mode,
                    verify=self.verify,
                    progress_cb=lambda done, tot, stage: self.item_progress.emit(done, tot, stage),
                    is_cancelled=lambda: self._cancelled,
                )
                ok_count += 1
                if record.get("phone_action") in ("deleted", "trashed"):
                    freed_bytes += int(record.get("total_bytes", 0))
                    if item.gid:
                        removed_gids.append(item.gid)
                    if item.folder_name:
                        removed_folders.append(item.folder_name)
                self.item_finished.emit(idx, total, item, True, "完成", record)
            except AdbError as exc:
                fail_count += 1
                self.item_finished.emit(idx, total, item, False, str(exc), None)
            except Exception as exc:
                fail_count += 1
                self.item_finished.emit(idx, total, item, False, f"未知错误: {exc}", None)

        self.all_done.emit(ok_count, fail_count, freed_bytes, removed_gids, removed_folders)


class DbListWorker(QThread):
    finished_ok = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, client: AdbClient, serial: str, data_dir: str, parent=None) -> None:
        super().__init__(parent)
        self.client = client
        self.serial = serial
        self.data_dir = data_dir

    def run(self) -> None:
        try:
            self.finished_ok.emit(list_remote_dbs(self.client, self.serial, self.data_dir))
        except Exception as exc:
            self.failed.emit(str(exc))


class DbSyncWorker(QThread):
    finished_ok = pyqtSignal(object)  # DbUpdateResult
    failed = pyqtSignal(str)

    def __init__(
        self,
        client: AdbClient,
        serial: str,
        download_dir: str,
        dest_root: Path,
        removed_gids: set[str],
        removed_folders: set[str],
        overwrite_remote: bool = False,
        remote_db_override: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.serial = serial
        self.download_dir = download_dir
        self.dest_root = dest_root
        self.removed_gids = removed_gids
        self.removed_folders = removed_folders
        self.overwrite_remote = overwrite_remote
        self.remote_db_override = remote_db_override

    def run(self) -> None:
        try:
            res: DbUpdateResult = sync_exported_db(
                client=self.client,
                serial=self.serial,
                download_dir=self.download_dir,
                dest_root=self.dest_root,
                removed_gids=self.removed_gids,
                removed_folders=self.removed_folders,
                overwrite_remote=self.overwrite_remote,
                remote_db_override=self.remote_db_override,
            )
            self.finished_ok.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))
