"""ADB client wrapper supporting USB/wireless devices, mDNS discovery, fast scanning, and verified migration."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from parser import (
    MangaItem,
    compute_local_dir_stats,
    parse_ehviewer_header,
    sanitize_windows_name,
    split_folder_name,
)

DEFAULT_CANDIDATE_DIRS = [
    "/sdcard/EhViewer/download",
    "/sdcard/Android/data/com.xjs.ehviewer/files/download",
    "/sdcard/Android/data/com.hippo.ehviewer/files/download",
    "/sdcard/Download/EhViewer",
]

TRASH_DIRNAME = "_archived_trash"
MANIFEST_FILENAME = "ehviewer_archive_manifest.jsonl"

# Marker tokens unlikely to appear in manga titles
SEC_DU = "__EH_SEC_DU__"
SEC_META = "__EH_SEC_META__"
REC_START = "__EH_ITEM_START__"
REC_NAME = "__EH_NAME__:"
REC_NOINFO = "__EH_NOINFO__"
REC_END = "__EH_ITEM_END__"

# Avoid flashing console windows on Windows GUI
_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    transport_id: str = ""

    @property
    def is_wireless(self) -> bool:
        return bool(re.match(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$", self.serial)) or (
            self.serial.startswith("adb-") and "_adb-tls-connect._tcp" in self.serial
        )

    @property
    def display_text(self) -> str:
        kind = "无线" if self.is_wireless else "有线"
        label = self.model or self.product or "Android"
        state_suffix = "" if self.state == "device" else f" [{self.state}]"
        return f"[{kind}] {label} ({self.serial}){state_suffix}"


@dataclass
class MdnsService:
    instance: str
    service_type: str  # "_adb-tls-connect._tcp" or "_adb-tls-pairing._tcp"
    endpoint: str      # "ip:port"

    @property
    def is_pairing(self) -> bool:
        return "pairing" in self.service_type


def find_default_adb() -> str:
    """Locate adb executable from PATH, WinGet, or Android SDK."""
    found = shutil.which("adb")
    if found:
        return found

    home = Path.home()
    patterns = [
        str(home / "AppData/Local/Microsoft/WinGet/Packages/Google.PlatformTools*/platform-tools/adb.exe"),
        str(home / "AppData/Local/Android/Sdk/platform-tools/adb.exe"),
        r"C:\platform-tools\adb.exe",
    ]
    for pattern in patterns:
        matches = glob.glob(pattern)
        if matches:
            return matches[0]
    return "adb"


def posix_quote(path: str) -> str:
    """Safely single-quote a string for Android POSIX sh."""
    return "'" + path.replace("'", "'\"'\"'") + "'"


class AdbError(RuntimeError):
    """Raised when an adb command fails."""


class AdbClient:
    def __init__(self, adb_path: str | None = None, server_port: int = 5037) -> None:
        self.adb_path = adb_path or find_default_adb()
        self.server_port = int(server_port) if server_port else 5037

    def _base_cmd(self, serial: str | None = None) -> list[str]:
        cmd = [self.adb_path]
        if self.server_port != 5037:
            cmd.extend(["-P", str(self.server_port)])
        if serial:
            cmd.extend(["-s", serial])
        return cmd

    def run(
        self,
        args: list[str],
        serial: str | None = None,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self._base_cmd(serial) + args
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
        except FileNotFoundError as exc:
            raise AdbError(f"找不到 adb 可执行文件: {self.adb_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"ADB 命令超时 ({timeout}s): {' '.join(args[:3])}") from exc

    def list_devices(self) -> list[AdbDevice]:
        res = self.run(["devices", "-l"], timeout=15)
        if res.returncode != 0:
            raise AdbError((res.stderr or res.stdout or "adb devices 失败").strip())
        devices: list[AdbDevice] = []
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            kv = {}
            for p in parts[2:]:
                if ":" in p:
                    k, v = p.split(":", 1)
                    kv[k] = v
            devices.append(
                AdbDevice(
                    serial=serial,
                    state=state,
                    model=kv.get("model", ""),
                    product=kv.get("product", ""),
                    transport_id=kv.get("transport_id", ""),
                )
            )
        return devices

    def mdns_services(self) -> list[MdnsService]:
        res = self.run(["mdns", "services"], timeout=15)
        if res.returncode != 0:
            return []
        services: list[MdnsService] = []
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line or line.startswith("List of discovered") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 3:
                services.append(MdnsService(parts[0], parts[1], parts[2]))
        return services

    def pair(self, ip_port: str, code: str) -> tuple[bool, str]:
        res = self.run(["pair", ip_port.strip(), code.strip()], timeout=25)
        msg = (res.stdout + "\n" + res.stderr).strip()
        ok = res.returncode == 0 and "successfully paired" in msg.lower()
        return ok, msg or ("配对成功" if ok else "配对失败")

    def connect(self, ip_port: str) -> tuple[bool, str]:
        res = self.run(["connect", ip_port.strip()], timeout=20)
        msg = (res.stdout + "\n" + res.stderr).strip()
        low = msg.lower()
        ok = res.returncode == 0 and ("connected to" in low or "already connected" in low)
        return ok, msg or ("连接成功" if ok else "连接失败")

    def disconnect(self, serial: str | None = None) -> tuple[bool, str]:
        args = ["disconnect", serial] if serial else ["disconnect"]
        res = self.run(args, timeout=15)
        msg = (res.stdout + "\n" + res.stderr).strip()
        return res.returncode == 0, msg

    def detect_download_dir(self, serial: str) -> str:
        """Probe common EhViewer download directories on device."""
        checks = " ".join(posix_quote(d) for d in DEFAULT_CANDIDATE_DIRS)
        script = f'for d in {checks}; do [ -d "$d" ] && echo "$d" && break; done'
        res = self.run(["shell", script], serial=serial, timeout=15)
        path = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
        return path or DEFAULT_CANDIDATE_DIRS[0]

    def get_storage_info(self, serial: str, path: str = "/sdcard") -> tuple[int, int] | None:
        """Return (free_bytes, total_bytes) for storage hosting `path`, or None."""
        script = f"df -k {posix_quote(path)} 2>/dev/null | tail -n 1"
        res = self.run(["shell", script], serial=serial, timeout=15)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        parts = res.stdout.strip().split()
        if len(parts) >= 4:
            try:
                total_kb = int(parts[1])
                avail_kb = int(parts[3])
                return avail_kb * 1024, total_kb * 1024
            except ValueError:
                return None
        return None

    def scan_downloads(
        self,
        serial: str,
        download_dir: str,
        progress_cb: Callable[[str], None] | None = None,
    ) -> list[MangaItem]:
        """Scan all manga subdirectories in a single fast `adb shell` call."""
        clean_root = download_dir.rstrip("/")
        if progress_cb:
            progress_cb(f"正在扫描手机目录: {clean_root}")

        q_root = posix_quote(clean_root)
        # Bulk `du -sk` avoids spawning hundreds of subshells; zero awk quoting tricks.
        script = (
            f"root={q_root}\n"
            'if [ ! -d "$root" ]; then echo "__EH_ERR__:目录不存在"; exit 2; fi\n'
            f'echo "{SEC_DU}"\n'
            'du -sk "$root"/* 2>/dev/null\n'
            f'echo "{SEC_META}"\n'
            'for d in "$root"/*; do\n'
            '  [ -d "$d" ] || continue\n'
            '  name="${d##*/}"\n'
            f'  [ "$name" = "{TRASH_DIRNAME}" ] && continue\n'
            f'  echo "{REC_START}"\n'
            f'  printf "{REC_NAME}%s\\n" "$name"\n'
            '  if [ -f "$d/.ehviewer" ]; then\n'
            '    head -n 8 "$d/.ehviewer" 2>/dev/null\n'
            '  else\n'
            f'    echo "{REC_NOINFO}"\n'
            '  fi\n'
            f'  echo "{REC_END}"\n'
            'done\n'
        )
        res = self.run(["shell", script], serial=serial, timeout=180)
        if res.returncode != 0:
            if "__EH_ERR__:" in res.stdout:
                err_msg = res.stdout.split("__EH_ERR__:", 1)[1].strip()
                raise AdbError(f"{err_msg}: {clean_root}")
            raise AdbError((res.stderr or res.stdout or "扫描失败").strip())

        items = self._parse_scan_output(res.stdout, clean_root)
        if progress_cb:
            progress_cb(f"扫描完成，共发现 {len(items)} 本漫画目录")
        return items

    def _parse_scan_output(self, output: str, clean_root: str) -> list[MangaItem]:
        size_map: dict[str, int] = {}
        items: list[MangaItem] = []
        section = ""
        in_item = False
        name = ""
        head_lines: list[str] = []
        no_info = False

        for raw in output.splitlines():
            line = raw.rstrip("\r")
            if line == SEC_DU:
                section = "du"
                continue
            if line == SEC_META:
                section = "meta"
                continue

            if section == "du":
                if "\t" in line:
                    kb_str, path = line.split("\t", 1)
                    kb_str = kb_str.strip()
                    if kb_str.isdigit():
                        folder = path.rsplit("/", 1)[-1]
                        size_map[folder] = int(kb_str)
                continue

            if section != "meta":
                continue

            if line == REC_START:
                in_item = True
                name = ""
                head_lines = []
                no_info = False
            elif not in_item:
                continue
            elif line.startswith(REC_NAME) and not name:
                name = line[len(REC_NAME):]
            elif line == REC_NOINFO and not head_lines:
                no_info = True
            elif line == REC_END:
                in_item = False
                if not name:
                    continue
                folder_gid, title = split_folder_name(name)
                item = MangaItem(
                    folder_name=name,
                    remote_path=f"{clean_root}/{name}",
                    gid=folder_gid,
                    title=title,
                    size_kb=size_map.get(name, 0),
                )
                if no_info or not head_lines:
                    item.info_format = "missing"
                    item.status = "缺失 .ehviewer"
                else:
                    info = parse_ehviewer_header(head_lines)
                    fmt = info.get("format", "other")
                    item.info_format = fmt
                    if fmt in ("VERSION2", "VERSION1"):
                        item.start_page = info["start_page"]
                        item.pages = info["pages"]
                        item.token = info.get("token", "")
                        if not item.gid:
                            item.gid = info.get("gid", "")
                        item.status = "未读" if item.is_unread else "正常"
                    else:
                        item.status = "格式异常"
                items.append(item)
            else:
                head_lines.append(line)

        items.sort(key=lambda x: (-x.progress, -x.size_kb, x.folder_name.lower()))
        return items

    def get_remote_dir_stats(self, serial: str, remote_dir: str) -> tuple[int, int]:
        """Accurately compute (file_count, total_bytes) for all regular files in `remote_dir`."""
        q = posix_quote(remote_dir)
        # Sum in Python to avoid shell/awk quoting differences across Android builds.
        script = (
            f"d={q}\n"
            'if [ ! -d "$d" ]; then echo "__EH_MISSING__"; exit 1; fi\n'
            'find "$d" -type f -exec stat -c "%s" {} + 2>/dev/null\n'
        )
        res = self.run(["shell", script], serial=serial, timeout=60)
        if res.returncode != 0:
            raise AdbError(f"无法读取远程目录统计信息: {remote_dir}")
        count = 0
        total = 0
        for raw in res.stdout.splitlines():
            val = raw.strip()
            if val.isdigit():
                count += 1
                total += int(val)
        return count, total

    def _choose_local_dest(self, dest_root: Path, item: MangaItem) -> Path:
        """Compute collision-safe destination path under `dest_root`."""
        safe = sanitize_windows_name(item.folder_name)
        candidate = dest_root / safe
        if not candidate.exists():
            return candidate
        # If same GID already archived here, reuse it (or allow caller to check)
        eh_file = candidate / ".ehviewer"
        if eh_file.is_file() and item.gid:
            info = parse_ehviewer_header(eh_file.read_text(encoding="utf-8", errors="replace").splitlines()[:8])
            if info.get("gid") == item.gid:
                return candidate
        suffix = f"_{item.gid}" if item.gid else "_dup"
        alt = dest_root / sanitize_windows_name(f"{safe}{suffix}")
        idx = 2
        while alt.exists():
            alt = dest_root / sanitize_windows_name(f"{safe}{suffix}_{idx}")
            idx += 1
        return alt

    def migrate_item(
        self,
        serial: str,
        download_dir: str,
        item: MangaItem,
        dest_root: Path,
        mode: str = "move_delete",  # "move_delete" | "move_trash" | "copy_only"
        verify: bool = True,
        progress_cb: Callable[[int, int, str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> dict:
        """Pull a single manga folder, verify integrity, optionally remove from phone, and log manifest."""
        dest_root.mkdir(parents=True, exist_ok=True)
        if progress_cb:
            progress_cb(0, 1, "正在统计手机端文件...")
        remote_count, remote_bytes = self.get_remote_dir_stats(serial, item.remote_path)
        if remote_count == 0:
            raise AdbError("手机端目录为空或不存在")

        final_dest = self._choose_local_dest(dest_root, item)
        already_complete = False
        if final_dest.is_dir():
            lc, lb = compute_local_dir_stats(final_dest)
            if lc == remote_count and lb == remote_bytes:
                already_complete = True

        if not already_complete:
            staging_name = f".eh_staging_{item.gid or int(time.time() * 1000)}"
            staging_dir = dest_root / staging_name
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

            # Run adb pull with Popen so we can poll real byte progress and cancel immediately.
            cmd = self._base_cmd(serial) + ["pull", item.remote_path, str(staging_dir)]
            if progress_cb:
                progress_cb(0, remote_bytes, "正在拉取...")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_CREATE_NO_WINDOW,
                )
            except FileNotFoundError as exc:
                raise AdbError(f"找不到 adb 可执行文件: {self.adb_path}") from exc

            start_t = time.monotonic()
            while proc.poll() is None:
                if is_cancelled and is_cancelled():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    raise AdbError("已取消")
                if time.monotonic() - start_t > 600:
                    proc.kill()
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    raise AdbError("adb pull 超时 (600s)")
                if progress_cb:
                    _, cur_bytes = compute_local_dir_stats(staging_dir)
                    progress_cb(min(cur_bytes, remote_bytes), remote_bytes, "正在拉取...")
                time.sleep(0.15)

            stdout, stderr = proc.communicate()
            if proc.returncode != 0:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise AdbError(f"adb pull 失败: {(stderr or stdout).strip()}")

            # Verify integrity
            if progress_cb:
                progress_cb(remote_bytes, remote_bytes, "正在校验文件完整性...")
            local_count, local_bytes = compute_local_dir_stats(staging_dir)
            if verify and (local_count != remote_count or local_bytes != remote_bytes):
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise AdbError(
                    f"校验不一致，已取消删除 (手机: {remote_count} 文件 / {remote_bytes} B, "
                    f"电脑: {local_count} 文件 / {local_bytes} B)"
                )

            if final_dest.exists():
                shutil.rmtree(final_dest, ignore_errors=True)
            staging_dir.rename(final_dest)
        else:
            local_count, local_bytes = remote_count, remote_bytes
            if progress_cb:
                progress_cb(remote_bytes, remote_bytes, "电脑已存在完整副本，跳过拉取")

        # Handle phone-side cleanup after verified copy
        removed_action = "kept"
        if mode == "move_delete":
            if progress_cb:
                progress_cb(remote_bytes, remote_bytes, "正在删除手机原目录...")
            q_remote = posix_quote(item.remote_path)
            rm_res = self.run(
                ["shell", f"rm -rf {q_remote} && [ ! -e {q_remote} ]"],
                serial=serial,
                timeout=60,
            )
            if rm_res.returncode != 0:
                raise AdbError(f"电脑已保存并校验通过，但删除手机目录失败: {(rm_res.stderr or rm_res.stdout).strip()}")
            removed_action = "deleted"
        elif mode == "move_trash":
            if progress_cb:
                progress_cb(remote_bytes, remote_bytes, "正在移入手机暂存目录...")
            trash_dir = f"{download_dir.rstrip('/')}/{TRASH_DIRNAME}"
            q_trash = posix_quote(trash_dir)
            q_remote = posix_quote(item.remote_path)
            q_target = posix_quote(f"{trash_dir}/{item.folder_name}")
            mv_res = self.run(
                ["shell", f"mkdir -p {q_trash} && mv {q_remote} {q_target}"],
                serial=serial,
                timeout=60,
            )
            if mv_res.returncode != 0:
                raise AdbError(f"电脑已保存并校验通过，但移入暂存目录失败: {(mv_res.stderr or mv_res.stdout).strip()}")
            removed_action = "trashed"

        if progress_cb:
            progress_cb(remote_bytes, remote_bytes, "完成")

        record = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "gid": item.gid,
            "folder_name": item.folder_name,
            "local_name": final_dest.name,
            "local_path": str(final_dest),
            "remote_path": item.remote_path,
            "read_page": item.read_page,
            "pages": item.pages,
            "progress_percent": round(item.progress_percent, 2),
            "file_count": local_count,
            "total_bytes": local_bytes,
            "mode": mode,
            "phone_action": removed_action,
            "already_existed": already_complete,
        }
        manifest = dest_root / MANIFEST_FILENAME
        with manifest.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record
