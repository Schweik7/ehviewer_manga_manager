"""SQLite updater for EhViewer exported databases."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from adb_client import AdbClient, AdbError, MANIFEST_FILENAME, posix_quote


@dataclass
class DbUpdateResult:
    remote_source_path: str
    remote_dest_path: str
    local_backup_path: Path
    local_updated_path: Path
    before_downloads: int
    after_downloads: int
    removed_downloads: int
    before_dirnames: int
    after_dirnames: int
    removed_dirnames: int
    integrity_ok: bool
    user_version: int
    target_gids_count: int


def derive_data_dir(download_dir: str) -> str:
    """Derive EhViewer's exported DB directory from the download directory."""
    clean = download_dir.rstrip("/")
    if clean.endswith("/download"):
        return clean[: -len("/download")] + "/data"
    return "/sdcard/EhViewer/data"


def load_migrated_targets_from_manifest(manifest_path: Path) -> tuple[set[str], set[str]]:
    """Collect (gids, folder_names) whose phone files were deleted or trashed."""
    gids: set[str] = set()
    folders: set[str] = set()
    if not manifest_path.is_file():
        return gids, folders
    for raw in manifest_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("phone_action") not in ("deleted", "trashed"):
            continue
        gid = str(rec.get("gid", "")).strip()
        if gid.isdigit():
            gids.add(gid)
        folder = str(rec.get("folder_name", "")).strip()
        if folder:
            folders.add(folder)
    return gids, folders


def _table_exists(cur: sqlite3.Cursor, name: str) -> bool:
    row = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _count_rows(cur: sqlite3.Cursor, table: str) -> int:
    if not _table_exists(cur, table):
        return 0
    return int(cur.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def clean_exported_db(
    source_db: Path,
    output_db: Path,
    removed_gids: set[str],
    removed_folders: set[str] | None = None,
) -> dict:
    """Create an updated copy of an exported EhViewer DB with migrated items removed.

    Only touches DOWNLOADS and DOWNLOAD_DIRNAME; preserves HISTORY, LOCAL_FAVORITES,
    QUICK_SEARCH, DOWNLOAD_LABELS, FILTER, etc.
    """
    folders = removed_folders or set()
    gids_int = sorted({int(g) for g in removed_gids if str(g).isdigit()})

    output_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_db, output_db)

    conn = sqlite3.connect(str(output_db))
    try:
        cur = conn.cursor()
        check = cur.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"原始数据库完整性校验失败: {check}")

        user_version = int(cur.execute("PRAGMA user_version").fetchone()[0])
        before_dl = _count_rows(cur, "DOWNLOADS")
        before_dn = _count_rows(cur, "DOWNLOAD_DIRNAME")

        matched_gids = set(gids_int)

        # Also catch GIDs referenced by folder name in DOWNLOAD_DIRNAME
        if folders and _table_exists(cur, "DOWNLOAD_DIRNAME"):
            rows = cur.execute('SELECT "GID", "DIRNAME" FROM "DOWNLOAD_DIRNAME"').fetchall()
            for gid_val, dirname_val in rows:
                if dirname_val in folders and gid_val is not None:
                    matched_gids.add(int(gid_val))

        gid_list = sorted(matched_gids)
        if gid_list:
            # Chunk deletes to stay well below SQLite's variable limit
            for i in range(0, len(gid_list), 500):
                chunk = gid_list[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                if _table_exists(cur, "DOWNLOADS"):
                    cur.execute(
                        f'DELETE FROM "DOWNLOADS" WHERE "GID" IN ({placeholders})',
                        chunk,
                    )
                if _table_exists(cur, "DOWNLOAD_DIRNAME"):
                    cur.execute(
                        f'DELETE FROM "DOWNLOAD_DIRNAME" WHERE "GID" IN ({placeholders})',
                        chunk,
                    )

        if folders and _table_exists(cur, "DOWNLOAD_DIRNAME"):
            folder_list = sorted(folders)
            for i in range(0, len(folder_list), 500):
                chunk = folder_list[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur.execute(
                    f'DELETE FROM "DOWNLOAD_DIRNAME" WHERE "DIRNAME" IN ({placeholders})',
                    chunk,
                )

        conn.commit()
        after_dl = _count_rows(cur, "DOWNLOADS")
        after_dn = _count_rows(cur, "DOWNLOAD_DIRNAME")

        # Keep schema version & journal mode clean for Android SQLiteOpenHelper
        cur.execute("VACUUM")
        cur.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()

        after_check = cur.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(after_check and after_check[0] == "ok")
        if not integrity_ok:
            raise RuntimeError(f"更新后的数据库完整性校验失败: {after_check}")
    finally:
        conn.close()

    return {
        "before_downloads": before_dl,
        "after_downloads": after_dl,
        "removed_downloads": before_dl - after_dl,
        "before_dirnames": before_dn,
        "after_dirnames": after_dn,
        "removed_dirnames": before_dn - after_dn,
        "integrity_ok": integrity_ok,
        "user_version": user_version,
        "target_gids_count": len(gid_list),
    }


def list_remote_dbs(client: AdbClient, serial: str, data_dir: str) -> list[str]:
    """Return remote `.db` filenames sorted newest-first, excluding helper outputs."""
    q_dir = posix_quote(data_dir.rstrip("/"))
    # ls -1t sorts newest first on Android toybox
    script = (
        f"d={q_dir}\n"
        '[ -d "$d" ] || exit 0\n'
        'ls -1t "$d"/*.db 2>/dev/null\n'
    )
    res = client.run(["shell", script], serial=serial, timeout=20)
    if res.returncode != 0:
        return []
    files: list[str] = []
    for raw in res.stdout.splitlines():
        path = raw.strip().rstrip("\r")
        if not path.endswith(".db"):
            continue
        name = path.rsplit("/", 1)[-1]
        if name.endswith("_updated.db") or name.startswith("."):
            continue
        files.append(path)
    return files


def sync_exported_db(
    client: AdbClient,
    serial: str,
    download_dir: str,
    dest_root: Path,
    removed_gids: set[str],
    removed_folders: set[str],
    overwrite_remote: bool = False,
    remote_db_override: str = "",
) -> DbUpdateResult:
    """Pull newest exported DB from phone, back it up, remove migrated entries, and push back."""
    data_dir = derive_data_dir(download_dir)
    if remote_db_override.strip():
        remote_src = remote_db_override.strip()
    else:
        candidates = list_remote_dbs(client, serial, data_dir)
        if not candidates:
            raise AdbError(
                f"未在手机 {data_dir} 中找到导出的 .db 文件。\n"
                "请先在 EhViewer 设置 → 高级 → 导出数据 中导出一次数据库。"
            )
        remote_src = candidates[0]

    src_name = remote_src.rsplit("/", 1)[-1]
    remote_dir = remote_src.rsplit("/", 1)[0]

    backup_dir = dest_root / "db_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    local_backup = backup_dir / f"{Path(src_name).stem}_orig_{ts}.db"

    pull_res = client.run(["pull", remote_src, str(local_backup)], serial=serial, timeout=60)
    if pull_res.returncode != 0 or not local_backup.is_file():
        raise AdbError(f"拉取数据库失败: {(pull_res.stderr or pull_res.stdout).strip()}")

    if overwrite_remote:
        remote_dest_name = src_name
    else:
        remote_dest_name = f"{Path(src_name).stem}_updated.db"

    local_updated = backup_dir / remote_dest_name
    stats = clean_exported_db(
        source_db=local_backup,
        output_db=local_updated,
        removed_gids=removed_gids,
        removed_folders=removed_folders,
    )

    remote_dest = f"{remote_dir}/{remote_dest_name}"
    remote_tmp = f"{remote_dir}/.eh_tmp_{int(time.time() * 1000)}.db"

    push_res = client.run(["push", str(local_updated), remote_tmp], serial=serial, timeout=60)
    if push_res.returncode != 0:
        raise AdbError(f"推送更新后的数据库失败: {(push_res.stderr or push_res.stdout).strip()}")

    # Verify pushed file size, then atomically rename into place
    expected_size = local_updated.stat().st_size
    q_tmp = posix_quote(remote_tmp)
    q_dest = posix_quote(remote_dest)
    stat_res = client.run(["shell", f'stat -c "%s" {q_tmp}'], serial=serial, timeout=20)
    remote_size_str = stat_res.stdout.strip()
    if not remote_size_str.isdigit() or int(remote_size_str) != expected_size:
        client.run(["shell", f"rm -f {q_tmp}"], serial=serial, timeout=15)
        raise AdbError(
            f"推回数据库字节校验失败 (本地: {expected_size} B, 手机: {remote_size_str!r})"
        )

    mv_res = client.run(["shell", f"mv -f {q_tmp} {q_dest}"], serial=serial, timeout=20)
    if mv_res.returncode != 0:
        client.run(["shell", f"rm -f {q_tmp}"], serial=serial, timeout=15)
        raise AdbError(f"重命名手机数据库失败: {(mv_res.stderr or mv_res.stdout).strip()}")

    return DbUpdateResult(
        remote_source_path=remote_src,
        remote_dest_path=remote_dest,
        local_backup_path=local_backup,
        local_updated_path=local_updated,
        before_downloads=stats["before_downloads"],
        after_downloads=stats["after_downloads"],
        removed_downloads=stats["removed_downloads"],
        before_dirnames=stats["before_dirnames"],
        after_dirnames=stats["after_dirnames"],
        removed_dirnames=stats["removed_dirnames"],
        integrity_ok=stats["integrity_ok"],
        user_version=stats["user_version"],
        target_gids_count=stats["target_gids_count"],
    )


def get_manifest_path(dest_root: Path) -> Path:
    return dest_root / MANIFEST_FILENAME
