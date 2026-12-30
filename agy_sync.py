#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity 双机全量对齐同步工具（基于中转盒 Sync Box 架构）

设计目标：
1. 数据与运行目录严格隔离，绝不直接双向同步运行中的 SQLite 数据库；
2. 每台电脑向 <sync_box>/summaries/summaries_<machine_id>.db 独立写入干净快照，
   导入时按行无损合并并同步重建 FTS 全文搜索索引；
3. 支持通过手机（Syncthing-Fork / LocalSend / USB）或网盘搬运中转盒，
   安全对齐历史对话、全局配置（Skills/Rules/MCP）与项目代码；
4. 全程零第三方依赖，仅使用 Python 3.10+ 标准库。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

# SQLite 文件魔数
SQLITE_MAGIC = b"SQLite format 3\x00"

# 需要检测的 Antigravity 运行中进程名（Windows 小写匹配）
AGY_PROCESS_NAMES = {
    "antigravity.exe",
    "antigravity-ide.exe",
    "language_server.exe",
    "language_server_windows_x64.exe",
    "language_server_windows_arm64.exe",
}

# 严格禁止同步或触碰的本机专属项（相对于 agy_data_dir）
FORBIDDEN_AGY_DATA_ITEMS = {
    "antigravity_state.pbtxt",
    "installation_id",
    "daemon",
    "bin",
    "builtin",
    "cache",
    "crashes",
    "lib",
    "presence",
    "plugin_bin",
    "plugin_cli_shims",
}

# 全局配置中允许同步的普通项（相对于 agy_config_dir）
ALLOWED_CONFIG_DIRS = ("skills",)
ALLOWED_CONFIG_FILES = ("GEMINI.md", "AGENTS.md", "hooks.json")
SENSITIVE_CONFIG_FILES = ("mcp_config.json", "config.json")

# 全局配置中必须排除的目录/文件模式
EXCLUDED_CONFIG_NAMES = {
    "node_modules",
    "sidecars",
    "plugins",
    ".remote_plugin_sync_state.lock",
}

# brain/ 对话目录中属于一次性草稿与系统临时缓存、无需跨机同步的子目录
EXCLUDED_BRAIN_DIRS = {
    "scratch",
    ".system_generated",
    "browser_sandbox",
    ".tempmediaStorage",
}

# 项目代码同步时自动排除的目录名
EXCLUDED_PROJECT_DIRS = {
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
}

# 项目代码同步时自动排除的文件后缀
EXCLUDED_PROJECT_SUFFIXES = {".pyc", ".pyo", ".lock", ".tmp"}


@dataclasses.dataclass
class SyncConfig:
    """同步配置数据结构。"""

    machine_id: str
    sync_box: Path
    agy_data_dir: Path
    agy_config_dir: Path
    backup_root: Path
    project_root: Path | None = None
    path_mappings: dict[str, str] = dataclasses.field(default_factory=dict)
    sync_conversations: bool = True
    sync_deletions: bool = True
    sync_config: bool = True
    sync_sensitive_config: bool = False
    sync_projects: bool = True
    cloud_backend: str = "local_folder"
    rclone_remote: str = ""
    rclone_bin: str = "rclone"
    watch_interval_sec: float = 3.0
    settle_delay_sec: float = 4.0
    sync_on_watch_start: bool = True
    notify_on_sync: bool = True
    config_file_path: Path | None = None

    @classmethod
    def from_file(cls, path: Path) -> "SyncConfig":
        """从 JSON 配置文件加载并标准化路径。"""
        if not path.is_file():
            raise FileNotFoundError(
                f"找不到配置文件：{path}\n请先运行 同步工具.ps1 完成向导配置。"
            )
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        home = Path.home()
        agy_data_default = home / ".gemini" / "antigravity"
        agy_config_default = home / ".gemini" / "config"
        backup_default = home / ".gemini" / "antigravity_backups"

        machine_id = sanitize_machine_id(str(raw.get("machine_id", "")).strip())
        if not machine_id:
            raise ValueError("配置缺少有效的 machine_id。")

        sync_box_raw = str(raw.get("sync_box", "")).strip()
        if not sync_box_raw:
            raise ValueError("配置缺少有效的 sync_box 中转盒路径。")

        proj_raw = str(raw.get("project_root", "") or "").strip()
        raw_mappings = raw.get("path_mappings") or {}
        if not isinstance(raw_mappings, dict):
            raise ValueError("path_mappings 必须是 JSON 对象（字典）。")

        mappings = {
            str(k).strip(): str(v).strip()
            for k, v in raw_mappings.items()
            if str(k).strip() and str(v).strip()
        }

        return cls(
            machine_id=machine_id,
            sync_box=Path(os.path.expandvars(sync_box_raw)).expanduser().resolve(),
            agy_data_dir=Path(
                os.path.expandvars(str(raw.get("agy_data_dir") or agy_data_default))
            ).expanduser().resolve(),
            agy_config_dir=Path(
                os.path.expandvars(str(raw.get("agy_config_dir") or agy_config_default))
            ).expanduser().resolve(),
            backup_root=Path(
                os.path.expandvars(str(raw.get("backup_root") or backup_default))
            ).expanduser().resolve(),
            project_root=(
                Path(os.path.expandvars(proj_raw)).expanduser().resolve()
                if proj_raw
                else None
            ),
            path_mappings=mappings,
            sync_conversations=bool(raw.get("sync_conversations", True)),
            sync_deletions=bool(raw.get("sync_deletions", True)),
            sync_config=bool(raw.get("sync_config", True)),
            sync_sensitive_config=bool(raw.get("sync_sensitive_config", False)),
            sync_projects=bool(raw.get("sync_projects", True)),
            cloud_backend=str(raw.get("cloud_backend") or "local_folder").strip().lower(),
            rclone_remote=str(raw.get("rclone_remote") or "").strip(),
            rclone_bin=str(raw.get("rclone_bin") or "rclone").strip() or "rclone",
            watch_interval_sec=max(0.5, float(raw.get("watch_interval_sec", 3.0))),
            settle_delay_sec=max(0.0, float(raw.get("settle_delay_sec", 4.0))),
            sync_on_watch_start=bool(raw.get("sync_on_watch_start", True)),
            notify_on_sync=bool(raw.get("notify_on_sync", True)),
            config_file_path=path.resolve(),
        )


def sanitize_machine_id(raw: str) -> str:
    """将本机名称清洗为安全的文件名片段。"""
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", raw.strip())
    return cleaned.strip("_-")


def now_stamp() -> str:
    """生成用于备份目录和冲突副本的时间戳。"""
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def is_subpath(child: Path, parent: Path) -> bool:
    """判断 child 是否位于 parent 内部（含相等）。"""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def file_sha256(path: Path) -> str:
    """计算文件 SHA-256 哈希。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_sqlite_file(path: Path) -> bool:
    """根据文件头判断是否有效 SQLite 数据库。"""
    try:
        if not path.is_file() or path.stat().st_size < len(SQLITE_MAGIC):
            return False
        with path.open("rb") as fh:
            return fh.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Windows 下隐藏控制台子进程窗口，避免 pythonw 守护进程每 3 秒闪现黑框。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def check_antigravity_running() -> list[str]:
    """检测本机是否仍有 Antigravity 相关进程在运行。"""
    running: list[str] = []
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **_hidden_subprocess_kwargs(),
            )
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line or not line.startswith('"'):
                    continue
                img = line.split('"', 2)[1].lower()
                if img in AGY_PROCESS_NAMES and img not in running:
                    running.append(img)
        except OSError:
            pass
    else:
        try:
            proc = subprocess.run(
                ["ps", "-A", "-o", "comm="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            for line in proc.stdout.splitlines():
                name = Path(line.strip()).name.lower()
                if ("antigravity" in name or "language_server" in name) and name not in running:
                    running.append(name)
        except OSError:
            pass
    return running


def ensure_antigravity_stopped(skip_check: bool, dry_run: bool) -> None:
    """在真正读写数据前强制确认客户端已完全退出。"""
    if skip_check or dry_run:
        return
    running = check_antigravity_running()
    if running:
        names = "、".join(running)
        raise RuntimeError(
            f"检测到 Antigravity 仍在运行（{names}）。\n"
            "为防止 SQLite 数据库损坏或索引丢失，请先完全退出客户端（含系统托盘）后再重试。"
        )


def tighten_file_acl(path: Path) -> None:
    """在 Windows 下使用 icacls 收紧敏感文件权限；类 Unix 使用 chmod 600。"""
    if not path.exists():
        return
    if os.name == "nt":
        user = os.environ.get("USERNAME", "").strip()
        domain = os.environ.get("USERDOMAIN", "").strip()
        principal = f"{domain}\\{user}" if domain and user else user
        if not principal:
            return
        try:
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **_hidden_subprocess_kwargs(),
            )
        except OSError:
            pass
    else:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def safe_copy_sqlite(src: Path, dst: Path, dry_run: bool = False) -> str:
    """
    安全拷贝 SQLite 数据库：通过 sqlite3 backup API 生成独立干净的单文件副本，
    自动合并 WAL 日志，绝不拷贝 -wal/-shm 脏锁文件。
    若源不是有效 SQLite 文件（例如旧版 .pb），退回常规文件拷贝。
    """
    if dry_run:
        return "dry-run"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not is_sqlite_file(src):
        shutil.copy2(src, dst)
        return "raw"

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".tmp_db_", suffix=".db", dir=str(dst.parent))
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        try:
            src_conn = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    # 清除目标旁可能残留的旧 WAL/SHM 文件，防止重放旧事务
    for sidecar in (Path(f"{dst}-wal"), Path(f"{dst}-shm")):
        if sidecar.exists():
            sidecar.unlink()
    os.replace(tmp_path, dst)
    # 同步源文件的修改时间，便于后续增量判断
    try:
        st = src.stat()
        os.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        pass
    return "sqlite"


def build_replacement_pairs(path_mappings: dict[str, str]) -> list[tuple[str, str]]:
    """
    将用户配置的路径映射扩展为多种常见格式（反斜杠、正斜杠、JSON 转义、file:// URI 与编码冒号）。
    按源字符串长度降序排列，避免短前缀抢先匹配。
    """
    pairs: dict[str, str] = {}
    for src_raw, dst_raw in path_mappings.items():
        s_clean = src_raw.rstrip("\\/")
        d_clean = dst_raw.rstrip("\\/")
        if not s_clean or not d_clean:
            continue

        s_win = s_clean.replace("/", "\\")
        d_win = d_clean.replace("/", "\\")
        s_posix = s_clean.replace("\\", "/")
        d_posix = d_clean.replace("\\", "/")

        variants = [
            (s_win, d_win),
            (s_win.replace("\\", "\\\\"), d_win.replace("\\", "\\\\")),
            (s_posix, d_posix),
        ]

        # Windows 盘符路径补充 file:/// 与 URL 编码冒号格式
        m_src = re.match(r"^([A-Za-z]):(/.*)?$", s_posix)
        m_dst = re.match(r"^([A-Za-z]):(/.*)?$", d_posix)
        if m_src and m_dst:
            s_drv, s_rest = m_src.group(1), m_src.group(2) or ""
            d_drv, d_rest = m_dst.group(1), m_dst.group(2) or ""
            variants.extend(
                [
                    (f"file:///{s_drv}:{s_rest}", f"file:///{d_drv}:{d_rest}"),
                    (
                        f"file:///{s_drv.lower()}%3A{s_rest}",
                        f"file:///{d_drv.lower()}%3A{d_rest}",
                    ),
                    (
                        f"file:///{s_drv.upper()}%3A{quote(s_rest, safe='/')}",
                        f"file:///{d_drv.upper()}%3A{quote(d_rest, safe='/')}",
                    ),
                ]
            )
        else:
            variants.append((f"file://{s_posix}", f"file://{d_posix}"))

        for s_var, d_var in variants:
            pairs[s_var] = d_var

    return sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True)


def rewrite_path_text(text: str | None, pairs: list[tuple[str, str]]) -> str | None:
    """对文本字段执行大小写不敏感的路径前缀替换。"""
    if not text or not pairs:
        return text
    result = text
    for src_var, dst_var in pairs:
        pattern = re.compile(re.escape(src_var), re.IGNORECASE)
        result = pattern.sub(lambda _m, rep=dst_var: rep, result)
    return result


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """判断 SQLite 数据库中是否存在指定表或虚拟表。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def get_table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    """获取表的所有列名（保持定义顺序）。"""
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return [str(r[1]) for r in rows]


def _record_is_newer(
    src_mtime: Any, src_steps: Any, dst_mtime: Any, dst_steps: Any
) -> bool:
    """判断源索引记录是否比目标更新（先比时间，再比步骤数）。"""
    s_t = str(src_mtime or "")
    d_t = str(dst_mtime or "")
    if s_t != d_t:
        return s_t > d_t
    try:
        s_n = int(src_steps or 0)
    except (TypeError, ValueError):
        s_n = 0
    try:
        d_n = int(dst_steps or 0)
    except (TypeError, ValueError):
        d_n = 0
    return s_n > d_n


def _row_to_rewrite(
    row_dict: dict[str, Any],
    dst_app_data_dir: Path,
    pairs: list[tuple[str, str]],
) -> dict[str, Any]:
    """对 conversation_summaries 单行记录做路径重写。"""
    updated = dict(row_dict)
    if "app_data_dir" in updated and updated["app_data_dir"]:
        updated["app_data_dir"] = str(dst_app_data_dir)
    if "workspace_uris" in updated and isinstance(updated["workspace_uris"], str):
        updated["workspace_uris"] = rewrite_path_text(updated["workspace_uris"], pairs)
    return updated


def merge_summary_databases(
    cfg: SyncConfig,
    backup_dir: Path | None,
    dry_run: bool = False,
    deleted_cids: set[str] | None = None,
) -> dict[str, int]:
    """
    将中转盒 summaries/ 下除本机外的全部快照行级合并进本机 conversation_summaries.db。
    合并完成后清理 agyhub_summaries_proto.pb 缓存，迫使客户端重启重建侧边栏。
    """
    stats = {
        "sources": 0,
        "inserted": 0,
        "updated": 0,
        "parents_added": 0,
        "fts_added": 0,
        "cache_cleared": 0,
    }
    summaries_dir = cfg.sync_box / "summaries"
    if not summaries_dir.is_dir():
        return stats

    own_snapshot = f"summaries_{cfg.machine_id}.db".lower()
    src_files = sorted(
        p
        for p in summaries_dir.glob("summaries_*.db")
        if p.is_file() and p.name.lower() != own_snapshot
    )
    if not src_files:
        return stats

    dst_db = cfg.agy_data_dir / "conversation_summaries.db"
    if not dst_db.is_file():
        # 目标库不存在时直接复制第一个源库作为基底，再继续合并后续源库
        if not dry_run:
            safe_copy_sqlite(src_files[0], dst_db, dry_run=False)
        else:
            stats["sources"] = len(src_files)
            return stats

    pairs = build_replacement_pairs(cfg.path_mappings)

    if dry_run:
        dst_conn = sqlite3.connect(f"{dst_db.resolve().as_uri()}?mode=ro", uri=True)
    else:
        # 清理残留 WAL/SHM 前先确保备份已完成，连接时 SQLite 会自动恢复一致性
        dst_conn = sqlite3.connect(str(dst_db))

    try:
        if not table_exists(dst_conn, "conversation_summaries"):
            print("  [警告] 本机 conversation_summaries.db 缺少核心表，跳过索引合并。")
            return stats

        dst_cols = get_table_columns(dst_conn, "conversation_summaries")

        for src_db in src_files:
            if not is_sqlite_file(src_db):
                print(f"  [跳过] 非有效 SQLite 快照：{src_db.name}")
                continue
            stats["sources"] += 1
            src_conn = sqlite3.connect(f"{src_db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                if not table_exists(src_conn, "conversation_summaries"):
                    continue
                src_cols = get_table_columns(src_conn, "conversation_summaries")
                common_cols = [c for c in dst_cols if c in src_cols]
                if "conversation_id" not in common_cols:
                    print(f"  [跳过] 快照缺少 conversation_id 列：{src_db.name}")
                    continue

                quoted_cols = ", ".join(f'"{c}"' for c in common_cols)
                placeholders = ", ".join("?" for _ in common_cols)
                src_rows = src_conn.execute(
                    f'SELECT {quoted_cols} FROM "conversation_summaries"'
                ).fetchall()

                has_mtime = "last_modified_time" in common_cols
                has_steps = "step_count" in common_cols
                for row in src_rows:
                    row_map = dict(zip(common_cols, row))
                    cid = row_map["conversation_id"]
                    if deleted_cids and cid in deleted_cids:
                        continue
                    rewritten = _row_to_rewrite(row_map, cfg.agy_data_dir, pairs)

                    existing = dst_conn.execute(
                        'SELECT last_modified_time, step_count FROM "conversation_summaries" WHERE conversation_id = ?',
                        (cid,),
                    ).fetchone()
                    if existing is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            vals = [rewritten[c] for c in common_cols]
                            dst_conn.execute(
                                f'INSERT INTO "conversation_summaries" ({quoted_cols}) VALUES ({placeholders})',
                                vals,
                            )
                    else:
                        src_m = row_map["last_modified_time"] if has_mtime else ""
                        src_s = row_map["step_count"] if has_steps else 0
                        if _record_is_newer(src_m, src_s, existing[0], existing[1]):
                            stats["updated"] += 1
                            if not dry_run:
                                update_cols = [c for c in common_cols if c != "conversation_id"]
                                set_clause = ", ".join(f'"{c}" = ?' for c in update_cols)
                                vals = [rewritten[c] for c in update_cols] + [cid]
                                dst_conn.execute(
                                    f'UPDATE "conversation_summaries" SET {set_clause} WHERE conversation_id = ?',
                                    vals,
                                )

                # 合并 conversation_parents 父子关系表
                if table_exists(src_conn, "conversation_parents") and table_exists(
                    dst_conn, "conversation_parents"
                ):
                    p_dst_cols = get_table_columns(dst_conn, "conversation_parents")
                    p_src_cols = get_table_columns(src_conn, "conversation_parents")
                    p_common = [c for c in p_dst_cols if c in p_src_cols]
                    if "conversation_id" in p_common:
                        pq = ", ".join(f'"{c}"' for c in p_common)
                        pp = ", ".join("?" for _ in p_common)
                        for prow in src_conn.execute(
                            f'SELECT {pq} FROM "conversation_parents"'
                        ).fetchall():
                            cid_idx = p_common.index("conversation_id")
                            p_cid = str(prow[cid_idx])
                            parent_idx = p_common.index("parent_id") if "parent_id" in p_common else -1
                            p_parent = str(prow[parent_idx]) if parent_idx >= 0 else ""
                            if deleted_cids and (p_cid in deleted_cids or p_parent in deleted_cids):
                                continue
                            exists_p = dst_conn.execute(
                                'SELECT 1 FROM "conversation_parents" WHERE conversation_id = ?',
                                (prow[cid_idx],),
                            ).fetchone()
                            if exists_p is None:
                                stats["parents_added"] += 1
                                if not dry_run:
                                    dst_conn.execute(
                                        f'INSERT OR IGNORE INTO "conversation_parents" ({pq}) VALUES ({pp})',
                                        prow,
                                    )

                # 合并 conversations_fts 全文搜索虚拟表
                if table_exists(src_conn, "conversations_fts") and table_exists(
                    dst_conn, "conversations_fts"
                ):
                    f_dst_cols = get_table_columns(dst_conn, "conversations_fts")
                    f_src_cols = get_table_columns(src_conn, "conversations_fts")
                    f_common = [c for c in f_dst_cols if c in f_src_cols]
                    if "conversation_id" in f_common and "chunk_index" in f_common:
                        existing_chunks = {
                            (str(r[0]), str(r[1]))
                            for r in dst_conn.execute(
                                'SELECT conversation_id, chunk_index FROM "conversations_fts"'
                            ).fetchall()
                        }
                        fq = ", ".join(f'"{c}"' for c in f_common)
                        fp = ", ".join("?" for _ in f_common)
                        f_rows = src_conn.execute(
                            f'SELECT {fq} FROM "conversations_fts"'
                        ).fetchall()
                        for frow in f_rows:
                            fmap = dict(zip(f_common, frow))
                            if deleted_cids and str(fmap["conversation_id"]) in deleted_cids:
                                continue
                            key = (str(fmap["conversation_id"]), str(fmap["chunk_index"]))
                            if key in existing_chunks:
                                continue
                            if "workspace" in fmap and isinstance(fmap["workspace"], str):
                                fmap["workspace"] = rewrite_path_text(fmap["workspace"], pairs)
                            existing_chunks.add(key)
                            stats["fts_added"] += 1
                            if not dry_run:
                                fvals = [fmap[c] for c in f_common]
                                dst_conn.execute(
                                    f'INSERT INTO "conversations_fts" ({fq}) VALUES ({fp})',
                                    fvals,
                                )
            finally:
                src_conn.close()

        if not dry_run:
            dst_conn.commit()
    finally:
        dst_conn.close()

    # 合并后移除旧的侧边栏 Proto 缓存，迫使客户端重启刷新
    proto_cache = cfg.agy_data_dir / "agyhub_summaries_proto.pb"
    if proto_cache.is_file():
        stats["cache_cleared"] = 1
        if not dry_run:
            if backup_dir is not None:
                bk_target = backup_dir / "agy_data" / "agyhub_summaries_proto.pb"
                if not bk_target.exists():
                    bk_target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(proto_cache, bk_target)
            proto_cache.unlink()

    return stats


def _should_overwrite_file(src: Path, dst: Path) -> bool:
    """增量同步判断：目标不存在，或源修改时间更新（>1秒），或同秒但源更大。"""
    if not dst.exists():
        return True
    s_st = src.stat()
    d_st = dst.stat()
    if s_st.st_mtime > d_st.st_mtime + 1.0:
        return True
    if abs(s_st.st_mtime - d_st.st_mtime) <= 1.0 and s_st.st_size != d_st.st_size:
        return s_st.st_size > d_st.st_size
    return False


def _sync_conversation_dir(
    src_dir: Path,
    dst_dir: Path,
    backup_prefix: Path | None,
    dry_run: bool,
    is_sqlite_dir: bool = False,
    excluded_dirs: set[str] | None = None,
    label: str = "",
    skip_cids: set[str] | None = None,
    skip_cid_mode: str = "file",
) -> dict[str, int]:
    """同步 conversations/、brain/、annotations/ 等对话目录。"""
    counts = {"copied": 0, "skipped": 0}
    if not src_dir.is_dir():
        return counts

    scanned = 0
    last_tick = time.monotonic()
    for root, dirs, files in os.walk(src_dir):
        root_p = Path(root)
        rel_root = root_p.relative_to(src_dir)
        is_top_level = rel_root == Path(".")
        dirs[:] = [
            d
            for d in dirs
            if not d.endswith(".tmp")
            and (not excluded_dirs or d not in excluded_dirs)
            and not (is_top_level and skip_cids and skip_cid_mode == "top_dir" and d in skip_cids)
        ]
        for fname in files:
            lower = fname.lower()
            if lower.endswith((".lock", ".tmp", "-wal", "-shm")):
                continue
            if skip_cids and skip_cid_mode == "file" and Path(fname).stem in skip_cids:
                counts["skipped"] += 1
                continue
            scanned += 1
            src_file = root_p / fname
            rel_path = rel_root / fname
            dst_file = dst_dir / rel_path
            if not _should_overwrite_file(src_file, dst_file):
                counts["skipped"] += 1
            else:
                # 导入时先备份将被覆盖的旧版文件
                if dst_file.exists() and backup_prefix is not None and not dry_run:
                    bk_file = backup_prefix / rel_path
                    bk_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dst_file, bk_file)
                counts["copied"] += 1
                if not dry_run:
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    if is_sqlite_dir and lower.endswith(".db"):
                        safe_copy_sqlite(src_file, dst_file, dry_run=False)
                    else:
                        shutil.copy2(src_file, dst_file)
            if label:
                now_mono = time.monotonic()
                if scanned % 500 == 0 or (now_mono - last_tick) >= 2.0:
                    print(
                        f"    [{label}] 已扫描 {scanned} 个文件（待更新 {counts['copied']}）...",
                        flush=True,
                    )
                    last_tick = now_mono
    return counts


def _sync_media_cas(src_dir: Path, dst_dir: Path, dry_run: bool) -> dict[str, int]:
    """内容寻址目录同步：目标已存在即跳过，零重复拷贝。"""
    counts = {"copied": 0, "skipped": 0}
    if not src_dir.is_dir():
        return counts
    for root, _dirs, files in os.walk(src_dir):
        root_p = Path(root)
        rel_root = root_p.relative_to(src_dir)
        for fname in files:
            src_file = root_p / fname
            dst_file = dst_dir / rel_root / fname
            if dst_file.exists():
                counts["skipped"] += 1
                continue
            counts["copied"] += 1
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
    return counts


def _backup_existing_for_import(cfg: SyncConfig, backup_dir: Path, dry_run: bool) -> dict[str, Any]:
    """在执行 import 前强制创建核心数据备份并写入清单。"""
    manifest: dict[str, Any] = {
        "created_at": dt.datetime.now().isoformat(),
        "machine_id": cfg.machine_id,
        "agy_data_dir": str(cfg.agy_data_dir),
        "agy_config_dir": str(cfg.agy_config_dir),
        "items": [],
    }
    if dry_run:
        return manifest

    backup_dir.mkdir(parents=True, exist_ok=True)

    # 1. 备份 conversation_summaries.db
    sum_db = cfg.agy_data_dir / "conversation_summaries.db"
    if sum_db.is_file():
        bk_sum = backup_dir / "agy_data" / "conversation_summaries.db"
        safe_copy_sqlite(sum_db, bk_sum, dry_run=False)
        manifest["items"].append("agy_data/conversation_summaries.db")

    # 2. 备份 agyhub_summaries_proto.pb
    proto = cfg.agy_data_dir / "agyhub_summaries_proto.pb"
    if proto.is_file():
        bk_proto = backup_dir / "agy_data" / "agyhub_summaries_proto.pb"
        bk_proto.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(proto, bk_proto)
        manifest["items"].append("agy_data/agyhub_summaries_proto.pb")

    # 3. 备份 annotations/
    ann_dir = cfg.agy_data_dir / "annotations"
    if ann_dir.is_dir():
        bk_ann = backup_dir / "agy_data" / "annotations"
        shutil.copytree(ann_dir, bk_ann, dirs_exist_ok=True)
        manifest["items"].append("agy_data/annotations")

    # 4. 备份全局配置中会被覆盖的文件
    if cfg.sync_config and cfg.agy_config_dir.is_dir():
        bk_cfg = backup_dir / "agy_config"
        config_files = list(ALLOWED_CONFIG_FILES)
        if cfg.sync_sensitive_config:
            config_files.extend(SENSITIVE_CONFIG_FILES)
        for fname in config_files:
            src = cfg.agy_config_dir / fname
            if src.is_file():
                dst = bk_cfg / fname
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                manifest["items"].append(f"agy_config/{fname}")
        for dname in ALLOWED_CONFIG_DIRS:
            src_d = cfg.agy_config_dir / dname
            if src_d.is_dir():
                shutil.copytree(src_d, bk_cfg / dname, dirs_exist_ok=True)
                manifest["items"].append(f"agy_config/{dname}")

    manifest_path = backup_dir / "backup_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def _is_excluded_config_relpath(rel_path: Path) -> bool:
    """判断配置相对路径是否属于必须排除的内容。"""
    for part in rel_path.parts:
        if part in EXCLUDED_CONFIG_NAMES:
            return True
    if rel_path.name.endswith(".bak"):
        return True
    return False


def _sync_config_tree(
    src_cfg_dir: Path,
    dst_cfg_dir: Path,
    include_sensitive: bool,
    dry_run: bool,
    is_import: bool,
) -> dict[str, int]:
    """安全同步全局配置（仅限白名单项，严格排除 node_modules/sidecars/plugins）。"""
    counts = {"copied": 0, "skipped": 0, "sensitive_copied": 0}
    if not src_cfg_dir.is_dir():
        return counts

    # 同步目录（skills/）
    for dname in ALLOWED_CONFIG_DIRS:
        s_d = src_cfg_dir / dname
        if not s_d.is_dir():
            continue
        for root, dirs, files in os.walk(s_d):
            root_p = Path(root)
            dirs[:] = [d for d in dirs if d not in EXCLUDED_CONFIG_NAMES]
            for fname in files:
                src_f = root_p / fname
                rel = src_f.relative_to(src_cfg_dir)
                if _is_excluded_config_relpath(rel):
                    continue
                dst_f = dst_cfg_dir / rel
                if not _should_overwrite_file(src_f, dst_f):
                    counts["skipped"] += 1
                    continue
                counts["copied"] += 1
                if not dry_run:
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_f, dst_f)

    # 同步普通单文件
    for fname in ALLOWED_CONFIG_FILES:
        src_f = src_cfg_dir / fname
        if not src_f.is_file():
            continue
        dst_f = dst_cfg_dir / fname
        if not _should_overwrite_file(src_f, dst_f):
            counts["skipped"] += 1
            continue
        counts["copied"] += 1
        if not dry_run:
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)

    # 按开关同步敏感配置
    if include_sensitive:
        for fname in SENSITIVE_CONFIG_FILES:
            src_f = src_cfg_dir / fname
            if not src_f.is_file():
                continue
            dst_f = dst_cfg_dir / fname
            if not _should_overwrite_file(src_f, dst_f):
                counts["skipped"] += 1
                continue
            counts["sensitive_copied"] += 1
            if not dry_run:
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)
                if is_import:
                    tighten_file_acl(dst_f)

    return counts


def _export_plugins_manifest(cfg: SyncConfig, dry_run: bool) -> int:
    """仅导出已安装插件名称清单供对端对照，不直接拷贝插件二进制。"""
    plugins_dir = cfg.agy_config_dir / "plugins"
    if not plugins_dir.is_dir():
        return 0
    names = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())
    if not dry_run:
        out = cfg.sync_box / "config" / "plugins_manifest.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "machine_id": cfg.machine_id,
            "exported_at": dt.datetime.now().isoformat(),
            "plugins": names,
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(names)


def _should_skip_project_file(
    src_file: Path,
    src_root: Path,
    sync_box: Path,
    self_config_path: Path | None,
    exclude_sync_box: bool = True,
) -> bool:
    """判定项目文件是否应排除（含递归嵌套防护与本机私有配置保护）。"""
    resolved = src_file.resolve()
    if exclude_sync_box and is_subpath(resolved, sync_box):
        return True
    if self_config_path is not None and resolved == self_config_path.resolve():
        return True
    rel = src_file.relative_to(src_root)
    for part in rel.parts[:-1]:
        if part in EXCLUDED_PROJECT_DIRS:
            return True
    # 无论位于哪一级，都排除 sync_config.json 本机私有配置
    if rel.name.lower() == "sync_config.json" and "agy_sync" in [p.lower() for p in rel.parts]:
        return True
    if src_file.suffix.lower() in EXCLUDED_PROJECT_SUFFIXES:
        return True
    return False


def _sync_project_tree(
    src_root: Path,
    dst_root: Path,
    sync_box: Path,
    machine_tag: str,
    self_config_path: Path | None,
    dry_run: bool,
    exclude_sync_box: bool = True,
) -> dict[str, int]:
    """
    增量同步项目代码目录：
    - 自动排除依赖/构建目录与中转盒自身（仅导出方向开启防嵌套排除）；
    - 对内容不一致的并发修改保留 .conflict_<tag>_<ts> 备份，绝不静默丢代码。
    """
    counts = {"copied": 0, "skipped": 0, "conflicts": 0}
    if not src_root.is_dir():
        return counts

    ts = now_stamp()
    for root, dirs, files in os.walk(src_root):
        root_p = Path(root)
        # 提前剪枝排除目录与中转盒自身，避免扫描巨型 node_modules / .venv
        kept_dirs: list[str] = []
        for d in dirs:
            if d in EXCLUDED_PROJECT_DIRS:
                continue
            cand = root_p / d
            if exclude_sync_box and is_subpath(cand, sync_box):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in files:
            src_f = root_p / fname
            if _should_skip_project_file(
                src_f, src_root, sync_box, self_config_path, exclude_sync_box=exclude_sync_box
            ):
                continue
            rel = src_f.relative_to(src_root)
            dst_f = dst_root / rel

            if not dst_f.exists():
                counts["copied"] += 1
                if not dry_run:
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_f, dst_f)
                continue

            # 内容完全一致直接跳过
            if src_f.stat().st_size == dst_f.stat().st_size and file_sha256(src_f) == file_sha256(dst_f):
                counts["skipped"] += 1
                continue

            # 内容不同：判定谁更新，较旧版本保留为冲突副本，避免代码丢失
            s_mtime = src_f.stat().st_mtime
            d_mtime = dst_f.stat().st_mtime
            if s_mtime >= d_mtime:
                conflict_name = f"{dst_f.stem}.conflict_{machine_tag}_{ts}{dst_f.suffix}"
                conflict_path = dst_f.with_name(conflict_name)
                counts["conflicts"] += 1
                counts["copied"] += 1
                if not dry_run:
                    shutil.copy2(dst_f, conflict_path)
                    shutil.copy2(src_f, dst_f)
            else:
                conflict_name = f"{dst_f.stem}.conflict_src_{machine_tag}_{ts}{dst_f.suffix}"
                conflict_path = dst_f.with_name(conflict_name)
                counts["conflicts"] += 1
                if not dry_run:
                    shutil.copy2(src_f, conflict_path)
    return counts


def _watcher_lock_path(cfg: SyncConfig) -> Path:
    """返回后台守护进程单实例锁文件路径。"""
    return cfg.agy_data_dir.parent / "agy_sync_watcher.lock"


def _sync_op_lock_path(cfg: SyncConfig) -> Path:
    """返回同步作业互斥锁文件路径（防止手动与后台守护并发抢库）。"""
    return cfg.agy_data_dir.parent / "agy_sync_op.lock"


@contextlib.contextmanager
def _acquire_sync_op_lock(cfg: SyncConfig, dry_run: bool, op_name: str):
    """获取可重入的同步作业互斥锁；dry_run 模式不加锁。"""
    if dry_run:
        yield
        return

    lock_path = _sync_op_lock_path(cfg)
    my_pid = os.getpid()
    acquired = False

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_file():
        old_pid = -1
        try:
            raw = lock_path.read_text(encoding="utf-8").strip()
            pid_part = raw.split("|", 1)[0].strip()
            old_pid = int(pid_part)
        except (OSError, ValueError):
            old_pid = -1
        if old_pid == my_pid:
            # 同一进程重入（如 run_sync 内部调用 run_import/run_export），复用外层锁
            yield
            return
        if old_pid > 0 and _is_pid_alive(old_pid):
            raise RuntimeError(
                f"检测到另一个同步任务正在执行（PID={old_pid}），"
                "请稍候片刻再试或通过状态/日志查看进度。"
            )

    lock_path.write_text(f"{my_pid}|{op_name}", encoding="utf-8")
    acquired = True
    try:
        yield
    finally:
        if acquired:
            try:
                if lock_path.is_file():
                    raw = lock_path.read_text(encoding="utf-8").strip()
                    pid_part = raw.split("|", 1)[0].strip()
                    if pid_part == str(my_pid):
                        lock_path.unlink()
            except OSError:
                pass


def _watcher_log_path() -> Path:
    """返回后台守护进程日志文件路径。"""
    return Path(__file__).resolve().parent / "watcher.log"


def _append_log(msg: str, log_path: Path | None = None) -> None:
    """写入守护日志（超 2MB 自动轮转），有控制台时同步输出。"""
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    target = log_path or _watcher_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size > 2 * 1024 * 1024:
            rotated = target.with_name(f"{target.name}.1")
            if rotated.exists():
                rotated.unlink()
            target.replace(rotated)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except OSError:
            pass


def _is_pid_alive(pid: int) -> bool:
    """判断指定 PID 进程是否仍在运行。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **_hidden_subprocess_kwargs(),
            )
            for line in proc.stdout.splitlines():
                line = line.strip()
                if line.startswith('"') and f'"{pid}"' in line:
                    return True
            return False
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _send_notification(title: str, message: str) -> None:
    """在 Windows 下发送轻量非阻塞系统通知，失败静默忽略。"""
    if os.name != "nt":
        return
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")
    ps_script = (
        "try { "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $tpl.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($tpl.CreateTextNode('{safe_title}')) > $null; "
        f"$nodes.Item(1).AppendChild($tpl.CreateTextNode('{safe_msg}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('AntigravitySync').Show($toast) "
        "} catch { }"
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        pass


def _ensure_rclone_available(cfg: SyncConfig) -> str:
    """检查 rclone 可执行文件是否可用。"""
    resolved = shutil.which(cfg.rclone_bin)
    if not resolved:
        raise RuntimeError(
            f"未找到 rclone 可执行文件（{cfg.rclone_bin}）。\n"
            "请先安装 rclone：winget install Rclone.Rclone\n"
            "安装后执行 rclone config 添加名为 gdrive 的 Google Drive 远程配置。"
        )
    return resolved


def cloud_pull(cfg: SyncConfig, dry_run: bool = False) -> bool:
    """当使用 rclone 云端后端时，增量拉取云端中转盒到本地（严禁使用 rclone sync）。"""
    if cfg.cloud_backend != "rclone" or not cfg.rclone_remote:
        return False
    rclone_exe = _ensure_rclone_available(cfg)
    if not dry_run:
        cfg.sync_box.mkdir(parents=True, exist_ok=True)
    cmd = [
        rclone_exe,
        "copy",
        cfg.rclone_remote,
        str(cfg.sync_box),
        "--create-empty-src-dirs",
    ]
    if dry_run:
        cmd.append("--dry-run")
    print(f"{'[演练 Dry-Run] ' if dry_run else ''}正在从云端拉取：{cfg.rclone_remote} → {cfg.sync_box}")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **_hidden_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"rclone 拉取失败（退出码 {proc.returncode}）：{detail}")
    return True


def cloud_push(cfg: SyncConfig, dry_run: bool = False) -> bool:
    """当使用 rclone 云端后端时，增量上传本地中转盒到云端（严禁使用 rclone sync 防止误删对端快照）。"""
    if cfg.cloud_backend != "rclone" or not cfg.rclone_remote:
        return False
    rclone_exe = _ensure_rclone_available(cfg)
    if not cfg.sync_box.is_dir():
        if dry_run:
            return True
        cfg.sync_box.mkdir(parents=True, exist_ok=True)
    cmd = [
        rclone_exe,
        "copy",
        str(cfg.sync_box),
        cfg.rclone_remote,
    ]
    if dry_run:
        cmd.append("--dry-run")
    print(f"{'[演练 Dry-Run] ' if dry_run else ''}正在上传到云端：{cfg.sync_box} → {cfg.rclone_remote}")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **_hidden_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"rclone 上传失败（退出码 {proc.returncode}）：{detail}")
    return True


def _machine_state_path(cfg: SyncConfig) -> Path:
    """返回本机上次同步已知对话集合的状态文件路径。"""
    return cfg.agy_data_dir.parent / f"agy_sync_state_{cfg.machine_id}.json"


def _tombstones_path(cfg: SyncConfig) -> Path:
    """返回中转盒全局删除墓碑文件路径。"""
    return cfg.sync_box / "tombstones.json"


def _collect_db_conversation_ids(db_path: Path) -> set[str]:
    """只读读取指定 SQLite 数据库中 conversation_summaries 表的全部对话 ID。"""
    if not db_path.is_file() or not is_sqlite_file(db_path):
        return set()
    conn: sqlite3.Connection | None = None
    try:
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path))
        if not table_exists(conn, "conversation_summaries"):
            return set()
        return {
            str(r[0]).strip()
            for r in conn.execute('SELECT conversation_id FROM "conversation_summaries"').fetchall()
            if r and str(r[0]).strip()
        }
    except sqlite3.Error:
        return set()
    finally:
        if conn is not None:
            conn.close()


def _collect_local_conversation_ids(cfg: SyncConfig) -> set[str]:
    """收集当前本机存活的对话 ID 集合（索引表与对话文件并集）。"""
    cids = _collect_db_conversation_ids(cfg.agy_data_dir / "conversation_summaries.db")
    conv_dir = cfg.agy_data_dir / "conversations"
    if conv_dir.is_dir():
        for ext in ("*.db", "*.pb"):
            for fp in conv_dir.glob(ext):
                if fp.is_file() and fp.stem:
                    cids.add(fp.stem)
    return cids


def _load_previous_known_cids(cfg: SyncConfig) -> set[str]:
    """读取本机上次同步结束时的已知对话集合（无状态文件时回退读本机云端旧快照）。"""
    state_path = _machine_state_path(cfg)
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8-sig"))
            known = raw.get("known_cids")
            if isinstance(known, list):
                return {str(x).strip() for x in known if str(x).strip()}
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    own_snap = cfg.sync_box / "summaries" / f"summaries_{cfg.machine_id}.db"
    return _collect_db_conversation_ids(own_snap)


def _save_known_cids(cfg: SyncConfig, cids: set[str], dry_run: bool) -> None:
    """持久化本机最新已知存活对话集合，作为下次检测删除的基线。"""
    if dry_run:
        return
    state_path = _machine_state_path(cfg)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "machine_id": cfg.machine_id,
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "known_cids": sorted(cids),
    }
    state_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _load_tombstones(cfg: SyncConfig) -> dict[str, dict[str, str]]:
    """读取中转盒中的删除墓碑记录。"""
    tpath = _tombstones_path(cfg)
    if not tpath.is_file():
        return {}
    try:
        raw = json.loads(tpath.read_text(encoding="utf-8-sig"))
        deleted = raw.get("deleted") if isinstance(raw, dict) else None
        if isinstance(deleted, dict):
            return {
                str(k).strip(): v
                for k, v in deleted.items()
                if str(k).strip() and isinstance(v, dict)
            }
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_tombstones(
    cfg: SyncConfig,
    tombstones: dict[str, dict[str, str]],
    dry_run: bool,
) -> None:
    """保存删除墓碑到中转盒 tombstones.json。"""
    if dry_run:
        return
    tpath = _tombstones_path(cfg)
    tpath.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "deleted": {k: tombstones[k] for k in sorted(tombstones)},
    }
    tpath.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _detect_and_record_local_deletions(
    cfg: SyncConfig,
    dry_run: bool,
) -> tuple[set[str], set[str]]:
    """对比上次基线与当前本机对话集合，将新删除的对话写入中转盒墓碑。"""
    tombstones = _load_tombstones(cfg)
    prev_cids = _load_previous_known_cids(cfg)
    curr_cids = _collect_local_conversation_ids(cfg)
    newly_deleted = prev_cids - curr_cids

    if newly_deleted:
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        changed = False
        for cid in sorted(newly_deleted):
            if cid not in tombstones:
                tombstones[cid] = {
                    "deleted_at": now_iso,
                    "deleted_by": cfg.machine_id,
                }
                changed = True
        if changed:
            _save_tombstones(cfg, tombstones, dry_run=dry_run)

    return set(tombstones.keys()), newly_deleted


def _copy_brain_for_backup(src_brain: Path, dst_brain: Path) -> None:
    """备份单个对话 brain 目录（跳过 EXCLUDED_BRAIN_DIRS 临时缓存）。"""
    for root, dirs, files in os.walk(src_brain):
        root_p = Path(root)
        rel_root = root_p.relative_to(src_brain)
        dirs[:] = [
            d
            for d in dirs
            if not d.endswith(".tmp") and d not in EXCLUDED_BRAIN_DIRS
        ]
        for fname in files:
            src_f = root_p / fname
            dst_f = dst_brain / rel_root / fname
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)


def _remove_conversation_artifacts(
    base_dir: Path,
    cid: str,
    backup_base: Path | None,
    dry_run: bool,
) -> bool:
    """删除指定目录下某对话对应的 conversations / annotations / brain 文件。"""
    hit = False
    conv_dir = base_dir / "conversations"
    for suffix in (".db", ".pb", ".db-wal", ".db-shm"):
        fp = conv_dir / f"{cid}{suffix}"
        if fp.is_file():
            hit = True
            if not dry_run:
                if backup_base is not None and suffix in (".db", ".pb"):
                    bk = backup_base / "conversations" / fp.name
                    bk.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, bk)
                try:
                    fp.unlink()
                except OSError:
                    pass

    ann_fp = base_dir / "annotations" / f"{cid}.pbtxt"
    if ann_fp.is_file():
        hit = True
        if not dry_run:
            if backup_base is not None:
                bk = backup_base / "annotations" / ann_fp.name
                bk.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ann_fp, bk)
            try:
                ann_fp.unlink()
            except OSError:
                pass

    brain_dir = base_dir / "brain" / cid
    if brain_dir.is_dir():
        hit = True
        if not dry_run:
            if backup_base is not None:
                _copy_brain_for_backup(brain_dir, backup_base / "brain" / cid)
            shutil.rmtree(brain_dir, ignore_errors=True)

    return hit


def _purge_cids_from_sync_box(
    cfg: SyncConfig,
    cids: set[str],
    dry_run: bool,
) -> int:
    """从中转盒清理已被墓碑标记删除的对话文件。"""
    if not cids or not cfg.sync_box.is_dir():
        return 0
    purged = 0
    for cid in sorted(cids):
        if _remove_conversation_artifacts(cfg.sync_box, cid, backup_base=None, dry_run=dry_run):
            purged += 1
    return purged


def _purge_cids_from_local(
    cfg: SyncConfig,
    cids: set[str],
    backup_dir: Path | None,
    dry_run: bool,
) -> dict[str, int]:
    """按云端墓碑同步删除本机对应对话的文件与索引记录（删前自动备份）。"""
    stats = {"files_removed": 0, "db_rows_removed": 0}
    if not cids:
        return stats

    backup_base = (backup_dir / "agy_data") if (backup_dir is not None and not dry_run) else None
    for cid in sorted(cids):
        if _remove_conversation_artifacts(cfg.agy_data_dir, cid, backup_base=backup_base, dry_run=dry_run):
            stats["files_removed"] += 1

    dst_db = cfg.agy_data_dir / "conversation_summaries.db"
    if dst_db.is_file() and is_sqlite_file(dst_db):
        conn = (
            sqlite3.connect(f"{dst_db.resolve().as_uri()}?mode=ro", uri=True)
            if dry_run
            else sqlite3.connect(str(dst_db))
        )
        try:
            has_sum = table_exists(conn, "conversation_summaries")
            has_par = table_exists(conn, "conversation_parents")
            has_fts = table_exists(conn, "conversations_fts")
            if has_sum:
                for cid in sorted(cids):
                    row = conn.execute(
                        'SELECT 1 FROM "conversation_summaries" WHERE conversation_id = ?',
                        (cid,),
                    ).fetchone()
                    if row is not None:
                        stats["db_rows_removed"] += 1
                    if not dry_run:
                        conn.execute(
                            'DELETE FROM "conversation_summaries" WHERE conversation_id = ?',
                            (cid,),
                        )
                        if has_par:
                            conn.execute(
                                'DELETE FROM "conversation_parents" WHERE conversation_id = ? OR parent_id = ?',
                                (cid, cid),
                            )
                        if has_fts:
                            conn.execute(
                                'DELETE FROM "conversations_fts" WHERE conversation_id = ?',
                                (cid,),
                            )
            if not dry_run:
                conn.commit()
        finally:
            conn.close()

    if (stats["files_removed"] > 0 or stats["db_rows_removed"] > 0) and not dry_run:
        proto_cache = cfg.agy_data_dir / "agyhub_summaries_proto.pb"
        if proto_cache.is_file():
            try:
                proto_cache.unlink()
            except OSError:
                pass

    return stats


def run_export(
    cfg: SyncConfig,
    dry_run: bool = False,
    skip_process_check: bool = False,
    skip_cloud_push: bool = False,
    skip_deletion_detect: bool = False,
    precomputed_deleted_cids: set[str] | None = None,
) -> None:
    """将本机增量数据导出到中转盒。"""
    ensure_antigravity_stopped(skip_process_check, dry_run)
    with _acquire_sync_op_lock(cfg, dry_run, "export"):
        prefix = "[演练 Dry-Run] " if dry_run else ""
        print(f"{prefix}开始导出本机 [{cfg.machine_id}] → 中转盒：{cfg.sync_box}", flush=True)

        if not dry_run:
            cfg.sync_box.mkdir(parents=True, exist_ok=True)

        deleted_cids: set[str] = set()
        if cfg.sync_conversations:
            if cfg.sync_deletions:
                if precomputed_deleted_cids is not None:
                    deleted_cids = set(precomputed_deleted_cids)
                elif skip_deletion_detect:
                    deleted_cids = set(_load_tombstones(cfg).keys())
                else:
                    deleted_cids, newly_deleted = _detect_and_record_local_deletions(cfg, dry_run=dry_run)
                    purged = _purge_cids_from_sync_box(cfg, deleted_cids, dry_run=dry_run)
                    if newly_deleted or purged:
                        print(
                            f"{prefix}  删除同步：本机新增删除 {len(newly_deleted)} 个 / 清理中转盒 {purged} 个",
                            flush=True,
                        )
            c1 = _sync_conversation_dir(
                cfg.agy_data_dir / "conversations",
                cfg.sync_box / "conversations",
                backup_prefix=None,
                dry_run=dry_run,
                is_sqlite_dir=True,
                label="conversations",
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="file",
            )
            c2 = _sync_conversation_dir(
                cfg.agy_data_dir / "brain",
                cfg.sync_box / "brain",
                backup_prefix=None,
                dry_run=dry_run,
                excluded_dirs=EXCLUDED_BRAIN_DIRS,
                label="brain",
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="top_dir",
            )
            c3 = _sync_conversation_dir(
                cfg.agy_data_dir / "annotations",
                cfg.sync_box / "annotations",
                backup_prefix=None,
                dry_run=dry_run,
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="file",
            )
            c4 = _sync_media_cas(
                cfg.agy_data_dir / "media_cas",
                cfg.sync_box / "media_cas",
                dry_run=dry_run,
            )
            print(f"{prefix}  正在生成索引快照...", flush=True)
            sum_src = cfg.agy_data_dir / "conversation_summaries.db"
            sum_dst = cfg.sync_box / "summaries" / f"summaries_{cfg.machine_id}.db"
            snap_status = "未找到索引库"
            if sum_src.is_file():
                safe_copy_sqlite(sum_src, sum_dst, dry_run=dry_run)
                snap_status = f"已写入 {sum_dst.name}"
            print(
                f"  对话数据：conversations 更新 {c1['copied']} / brain 更新 {c2['copied']} / "
                f"annotations 更新 {c3['copied']} / media_cas 新增 {c4['copied']} / 索引快照：{snap_status}",
                flush=True,
            )
            _save_known_cids(cfg, _collect_local_conversation_ids(cfg), dry_run=dry_run)

        if cfg.sync_config:
            print(f"{prefix}  正在导出全局配置...", flush=True)
            cc = _sync_config_tree(
                cfg.agy_config_dir,
                cfg.sync_box / "config",
                include_sensitive=cfg.sync_sensitive_config,
                dry_run=dry_run,
                is_import=False,
            )
            p_cnt = _export_plugins_manifest(cfg, dry_run=dry_run)
            print(
                f"  全局配置：普通文件更新 {cc['copied']} / 敏感配置更新 {cc['sensitive_copied']} / "
                f"已记录插件清单 {p_cnt} 个",
                flush=True,
            )

        if cfg.sync_projects and cfg.project_root is not None:
            print(f"{prefix}  正在导出项目代码...", flush=True)
            cp = _sync_project_tree(
                cfg.project_root,
                cfg.sync_box / "projects",
                sync_box=cfg.sync_box,
                machine_tag=cfg.machine_id,
                self_config_path=cfg.config_file_path,
                dry_run=dry_run,
            )
            print(
                f"  项目代码：更新 {cp['copied']} / 跳过一致 {cp['skipped']} / 冲突副本 {cp['conflicts']}",
                flush=True,
            )

        if not skip_cloud_push:
            cloud_push(cfg, dry_run=dry_run)

        print(f"{prefix}导出完成。", flush=True)


def run_import(
    cfg: SyncConfig,
    dry_run: bool = False,
    skip_process_check: bool = False,
    skip_cloud_pull: bool = False,
    skip_deletion_detect: bool = False,
    precomputed_deleted_cids: set[str] | None = None,
) -> Path | None:
    """从中转盒无损合并数据到本机（导入前自动备份）。"""
    ensure_antigravity_stopped(skip_process_check, dry_run)
    with _acquire_sync_op_lock(cfg, dry_run, "import"):
        if not skip_cloud_pull:
            cloud_pull(cfg, dry_run=dry_run)
        prefix = "[演练 Dry-Run] " if dry_run else ""
        print(f"{prefix}开始导入中转盒：{cfg.sync_box} → 本机 [{cfg.machine_id}]", flush=True)

        if not cfg.sync_box.is_dir():
            raise FileNotFoundError(f"中转盒目录不存在：{cfg.sync_box}")

        backup_dir: Path | None = cfg.backup_root / now_stamp()
        if not dry_run:
            print(f"  正在创建合并前备份：{backup_dir}...", flush=True)
        _backup_existing_for_import(cfg, backup_dir, dry_run=dry_run)
        if not dry_run:
            print(f"  已创建合并前自动备份：{backup_dir}", flush=True)

        if cfg.sync_conversations:
            deleted_cids: set[str] = set()
            if cfg.sync_deletions:
                if precomputed_deleted_cids is not None:
                    deleted_cids = set(precomputed_deleted_cids)
                elif skip_deletion_detect:
                    deleted_cids = set(_load_tombstones(cfg).keys())
                else:
                    deleted_cids, newly_deleted = _detect_and_record_local_deletions(cfg, dry_run=dry_run)
                    purged_box = _purge_cids_from_sync_box(cfg, deleted_cids, dry_run=dry_run)
                    if newly_deleted or purged_box:
                        print(
                            f"{prefix}  删除同步：本机新增删除 {len(newly_deleted)} 个 / 清理中转盒 {purged_box} 个",
                            flush=True,
                        )
                local_del = _purge_cids_from_local(cfg, deleted_cids, backup_dir=backup_dir, dry_run=dry_run)
                if local_del["files_removed"] > 0 or local_del["db_rows_removed"] > 0:
                    print(
                        f"{prefix}  同步删除本机对话：文件 {local_del['files_removed']} 个 / 索引行 {local_del['db_rows_removed']} 条",
                        flush=True,
                    )

            bk_conv = backup_dir / "agy_data" / "conversations" if not dry_run else None
            bk_brain = backup_dir / "agy_data" / "brain" if not dry_run else None
            c1 = _sync_conversation_dir(
                cfg.sync_box / "conversations",
                cfg.agy_data_dir / "conversations",
                backup_prefix=bk_conv,
                dry_run=dry_run,
                is_sqlite_dir=True,
                label="conversations",
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="file",
            )
            c2 = _sync_conversation_dir(
                cfg.sync_box / "brain",
                cfg.agy_data_dir / "brain",
                backup_prefix=bk_brain,
                dry_run=dry_run,
                excluded_dirs=EXCLUDED_BRAIN_DIRS,
                label="brain",
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="top_dir",
            )
            c3 = _sync_conversation_dir(
                cfg.sync_box / "annotations",
                cfg.agy_data_dir / "annotations",
                backup_prefix=None,
                dry_run=dry_run,
                skip_cids=deleted_cids if cfg.sync_deletions else None,
                skip_cid_mode="file",
            )
            c4 = _sync_media_cas(
                cfg.sync_box / "media_cas",
                cfg.agy_data_dir / "media_cas",
                dry_run=dry_run,
            )
            print(f"{prefix}  正在合并索引库...", flush=True)
            ms = merge_summary_databases(
                cfg,
                backup_dir=backup_dir,
                dry_run=dry_run,
                deleted_cids=deleted_cids if cfg.sync_deletions else None,
            )
            print(
                f"  对话合并：conversations {c1['copied']} / brain {c2['copied']} / "
                f"annotations {c3['copied']} / media_cas {c4['copied']}",
                flush=True,
            )
            print(
                f"  索引合并：扫描源快照 {ms['sources']} 份 / 新增对话 {ms['inserted']} / "
                f"更新对话 {ms['updated']} / 新增父子关系 {ms['parents_added']} / "
                f"补全搜索分块 {ms['fts_added']} / 清理旧缓存 {ms['cache_cleared']}",
                flush=True,
            )
            _save_known_cids(cfg, _collect_local_conversation_ids(cfg), dry_run=dry_run)

        if cfg.sync_config:
            print(f"{prefix}  正在合并全局配置...", flush=True)
            cc = _sync_config_tree(
                cfg.sync_box / "config",
                cfg.agy_config_dir,
                include_sensitive=cfg.sync_sensitive_config,
                dry_run=dry_run,
                is_import=True,
            )
            print(
                f"  全局配置：普通文件更新 {cc['copied']} / 敏感配置更新 {cc['sensitive_copied']}",
                flush=True,
            )

        if cfg.sync_projects and cfg.project_root is not None:
            print(f"{prefix}  正在合并项目代码...", flush=True)
            cp = _sync_project_tree(
                cfg.sync_box / "projects",
                cfg.project_root,
                sync_box=cfg.sync_box,
                machine_tag=cfg.machine_id,
                self_config_path=cfg.config_file_path,
                dry_run=dry_run,
                exclude_sync_box=False,
            )
            print(
                f"  项目代码：更新 {cp['copied']} / 跳过一致 {cp['skipped']} / 冲突副本 {cp['conflicts']}",
                flush=True,
            )

        print(f"{prefix}导入完成。", flush=True)
        return backup_dir if not dry_run else None


def run_sync(
    cfg: SyncConfig,
    dry_run: bool = False,
    skip_process_check: bool = False,
) -> None:
    """统一双向对齐流程：云端拉取 → 记录本机删除 → 无损导入 → 本机导出 → 云端上传。"""
    ensure_antigravity_stopped(skip_process_check, dry_run)
    with _acquire_sync_op_lock(cfg, dry_run, "sync"):
        prefix = "[演练 Dry-Run] " if dry_run else ""
        cloud_pull(cfg, dry_run=dry_run)
        deleted_cids: set[str] | None = None
        if cfg.sync_conversations and cfg.sync_deletions and cfg.sync_box.is_dir():
            deleted_cids, newly_deleted = _detect_and_record_local_deletions(cfg, dry_run=dry_run)
            purged_box = _purge_cids_from_sync_box(cfg, deleted_cids, dry_run=dry_run)
            if newly_deleted or purged_box:
                print(
                    f"{prefix}删除同步：本机新增删除 {len(newly_deleted)} 个 / 清理中转盒 {purged_box} 个",
                    flush=True,
                )
        if cfg.sync_box.is_dir():
            run_import(
                cfg,
                dry_run=dry_run,
                skip_process_check=True,
                skip_cloud_pull=True,
                skip_deletion_detect=True,
                precomputed_deleted_cids=deleted_cids,
            )
        else:
            print("提示：中转盒尚不存在，将跳过导入直接执行首次导出。", flush=True)
        run_export(
            cfg,
            dry_run=dry_run,
            skip_process_check=True,
            skip_cloud_push=True,
            skip_deletion_detect=True,
            precomputed_deleted_cids=deleted_cids,
        )
        cloud_push(cfg, dry_run=dry_run)


def run_watch(
    cfg: SyncConfig,
    *,
    once_after_exit: bool = False,
    max_loops: int | None = None,
    process_checker: Callable[[], list[str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """
    后台守护进程：监测 Antigravity 退出后自动拉取云端、无损合并并上传最新快照。
    使用单实例锁防止重复启动；捕获单次同步异常仅记录日志不崩溃。
    """
    lock_path = _watcher_lock_path(cfg)
    log_path = _watcher_log_path()
    my_pid = os.getpid()

    # 单实例检查
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_file():
        try:
            old_pid = int(lock_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old_pid = -1
        if old_pid != my_pid and _is_pid_alive(old_pid):
            _append_log(f"守护进程已在运行（PID={old_pid}），本实例退出。", log_path)
            return 0

    lock_path.write_text(str(my_pid), encoding="utf-8")
    checker = process_checker or check_antigravity_running
    _append_log(
        f"自动同步守护已启动（PID={my_pid}，本机={cfg.machine_id}，云端={cfg.cloud_backend}，"
        f"轮询={cfg.watch_interval_sec}s，防抖={cfg.settle_delay_sec}s）",
        log_path,
    )

    try:
        was_running = bool(checker())
        if not was_running and cfg.sync_on_watch_start:
            _append_log("启动时 Antigravity 未运行，先执行一次云端双向对齐。", log_path)
            try:
                run_sync(cfg, dry_run=False, skip_process_check=True)
                _append_log("启动时对齐成功。", log_path)
                if cfg.notify_on_sync:
                    _send_notification("Antigravity 自动同步", "启动对齐完成，可打开客户端继续工作。")
            except Exception as exc:
                _append_log(f"启动时对齐失败：{exc}", log_path)
        elif was_running:
            _append_log("检测到 Antigravity 正在运行，等待其退出后自动同步。", log_path)

        loops = 0
        while True:
            if max_loops is not None and loops >= max_loops:
                _append_log("达到最大循环次数，守护进程正常退出。", log_path)
                break
            loops += 1
            sleep_fn(cfg.watch_interval_sec)

            running_now = bool(checker())
            if running_now:
                if not was_running:
                    _append_log("检测到 Antigravity 已启动，进入静默等待。", log_path)
                was_running = True
                continue

            if was_running and not running_now:
                _append_log(
                    f"检测到 Antigravity 退出，等待 {cfg.settle_delay_sec}s 确认 SQLite 落盘...",
                    log_path,
                )
                sleep_fn(cfg.settle_delay_sec)
                if bool(checker()):
                    _append_log("复查发现 Antigravity 已重新启动，取消本次同步。", log_path)
                    continue
                was_running = False
                try:
                    run_sync(cfg, dry_run=False, skip_process_check=True)
                    _append_log("退出后自动双向对齐完成。", log_path)
                    if cfg.notify_on_sync:
                        _send_notification("Antigravity 自动同步", "检测到客户端退出，已自动合并并同步到云端。")
                except Exception as exc:
                    _append_log(f"退出后自动同步失败：{exc}", log_path)
                    if cfg.notify_on_sync:
                        _send_notification("Antigravity 自动同步失败", str(exc)[:120])
                if once_after_exit:
                    break
        return 0
    except KeyboardInterrupt:
        _append_log("收到中断信号，守护进程已停止。", log_path)
        return 0
    finally:
        try:
            if lock_path.is_file() and lock_path.read_text(encoding="utf-8").strip() == str(my_pid):
                lock_path.unlink()
        except OSError:
            pass


def list_backups(cfg: SyncConfig) -> list[Path]:
    """按时间倒序列出全部备份目录。"""
    if not cfg.backup_root.is_dir():
        return []
    return sorted(
        (p for p in cfg.backup_root.iterdir() if p.is_dir() and (p / "backup_manifest.json").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )


def restore_backup(
    cfg: SyncConfig,
    backup_dir: Path | None = None,
    skip_process_check: bool = False,
) -> Path:
    """将本机还原到指定（或最近一次）自动备份。"""
    ensure_antigravity_stopped(skip_process_check, dry_run=False)
    backups = list_backups(cfg)
    if backup_dir is None:
        if not backups:
            raise FileNotFoundError(f"未在备份目录找到任何可还原记录：{cfg.backup_root}")
        target = backups[0]
    else:
        target = backup_dir.resolve()
        if not (target / "backup_manifest.json").is_file():
            raise FileNotFoundError(f"指定目录不是有效的备份目录：{target}")

    print(f"正在从备份还原：{target}")
    bk_agy = target / "agy_data"
    if bk_agy.is_dir():
        bk_sum = bk_agy / "conversation_summaries.db"
        if bk_sum.is_file():
            safe_copy_sqlite(bk_sum, cfg.agy_data_dir / "conversation_summaries.db", dry_run=False)
        bk_proto = bk_agy / "agyhub_summaries_proto.pb"
        if bk_proto.is_file():
            shutil.copy2(bk_proto, cfg.agy_data_dir / "agyhub_summaries_proto.pb")
        for sub in ("annotations", "conversations", "brain"):
            bk_sub = bk_agy / sub
            if bk_sub.is_dir():
                shutil.copytree(bk_sub, cfg.agy_data_dir / sub, dirs_exist_ok=True)

    bk_cfg = target / "agy_config"
    if bk_cfg.is_dir():
        shutil.copytree(bk_cfg, cfg.agy_config_dir, dirs_exist_ok=True)
        for sname in SENSITIVE_CONFIG_FILES:
            sp = cfg.agy_config_dir / sname
            if sp.is_file():
                tighten_file_acl(sp)

    # 回滚后自动将已恢复的对话从云端墓碑移除并刷新本机基线，防止下次同步重新删掉
    restored_cids = _collect_local_conversation_ids(cfg)
    tombstones = _load_tombstones(cfg)
    resurrected = [cid for cid in restored_cids if cid in tombstones]
    if resurrected:
        for cid in resurrected:
            tombstones.pop(cid, None)
        _save_tombstones(cfg, tombstones, dry_run=False)
        print(f"已从云端删除记录中恢复 {len(resurrected)} 个对话，防止下次同步被重新删除。")
    _save_known_cids(cfg, restored_cids, dry_run=False)

    print("还原完成。")
    return target


def show_status(cfg: SyncConfig) -> None:
    """输出当前本机与中转盒的概览状态。"""
    print(f"本机名称：{cfg.machine_id}")
    print(f"中转盒路径：{cfg.sync_box}（{'已存在' if cfg.sync_box.is_dir() else '尚未创建'}）")
    print(f"Antigravity 数据目录：{cfg.agy_data_dir}")
    print(f"全局配置目录：{cfg.agy_config_dir}")
    print(f"项目根目录：{cfg.project_root or '（未启用）'}")
    print(f"路径映射：{cfg.path_mappings or '（无）'}")
    print(
        f"同步开关：对话={cfg.sync_conversations} / 删除同步={cfg.sync_deletions} / "
        f"全局配置={cfg.sync_config} / 敏感配置={cfg.sync_sensitive_config} / 项目代码={cfg.sync_projects}"
    )
    cloud_desc = cfg.cloud_backend
    if cfg.cloud_backend == "rclone":
        cloud_desc += f"（远程：{cfg.rclone_remote or '未配置'}）"
    print(f"云端后端：{cloud_desc}")
    lock_path = _watcher_lock_path(cfg)
    watcher_state = "未运行"
    if lock_path.is_file():
        try:
            wpid = int(lock_path.read_text(encoding="utf-8").strip())
            if _is_pid_alive(wpid):
                watcher_state = f"运行中（PID={wpid}）"
            else:
                watcher_state = f"存在过期锁（PID={wpid}）"
        except (OSError, ValueError):
            watcher_state = "锁文件异常"
    print(f"自动守护状态：{watcher_state}")

    conv_dir = cfg.agy_data_dir / "conversations"
    local_convs = len(list(conv_dir.glob("*.db"))) + len(list(conv_dir.glob("*.pb"))) if conv_dir.is_dir() else 0
    box_conv_dir = cfg.sync_box / "conversations"
    box_convs = len(list(box_conv_dir.glob("*.db"))) + len(list(box_conv_dir.glob("*.pb"))) if box_conv_dir.is_dir() else 0
    sum_dir = cfg.sync_box / "summaries"
    snaps = sorted(p.name for p in sum_dir.glob("summaries_*.db")) if sum_dir.is_dir() else []
    backups = list_backups(cfg)

    tomb_count = len(_load_tombstones(cfg))
    print(f"本机对话文件数：{local_convs} ｜ 中转盒对话文件数：{box_convs} ｜ 已记录同步删除：{tomb_count}")
    print(f"中转盒索引快照：{', '.join(snaps) if snaps else '（暂无）'}")
    print(f"可回滚备份数：{len(backups)}" + (f"（最新：{backups[0].name}）" if backups else ""))
    running = check_antigravity_running()
    print(f"客户端运行状态：{'运行中（' + '、'.join(running) + '）' if running else '已退出（可安全操作）'}")


def build_parser() -> argparse.ArgumentParser:
    """构建中文命令行解析器。"""
    default_cfg = Path(__file__).resolve().parent / "sync_config.json"
    parser = argparse.ArgumentParser(
        prog="agy_sync.py",
        description="Antigravity 双机全量对齐同步工具（支持手机/网盘中转盒）",
    )
    parser.add_argument(
        "command",
        choices=["export", "import", "sync", "watch", "restore", "status"],
        help="执行操作：export 导出 / import 合并导入 / sync 双向对齐 / watch 自动守护 / restore 回滚 / status 状态",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="watch 模式下仅在检测到一次客户端退出并完成同步后退出",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=default_cfg,
        help="指定配置文件路径（默认：脚本同目录 sync_config.json）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练预检模式：仅统计将要变更的项目，不实际写入任何文件",
    )
    parser.add_argument(
        "--skip-process-check",
        action="store_true",
        help="跳过 Antigravity 进程运行检测（仅建议在自动化测试时使用）",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="restore 时指定要还原的备份目录（默认使用最新一次备份）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行主入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = SyncConfig.from_file(args.config)
        if args.command == "status":
            show_status(cfg)
        elif args.command == "export":
            run_export(cfg, dry_run=args.dry_run, skip_process_check=args.skip_process_check)
        elif args.command == "import":
            run_import(cfg, dry_run=args.dry_run, skip_process_check=args.skip_process_check)
        elif args.command == "sync":
            run_sync(cfg, dry_run=args.dry_run, skip_process_check=args.skip_process_check)
        elif args.command == "watch":
            return run_watch(cfg, once_after_exit=args.once)
        elif args.command == "restore":
            restore_backup(
                cfg,
                backup_dir=args.backup_dir,
                skip_process_check=args.skip_process_check,
            )
        return 0
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
