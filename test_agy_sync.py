#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agy_sync.py 全量沙盒端到端测试套件。
所有文件与 SQLite 数据库均在临时目录中构造，绝不触碰用户真实的 ~/.gemini。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

import agy_sync

SCHEMA_SQL = """
CREATE TABLE `conversation_summaries` (
    `conversation_id` text,
    `title` text NOT NULL DEFAULT "",
    `preview` text NOT NULL DEFAULT "",
    `step_count` integer NOT NULL DEFAULT 0,
    `last_modified_time` datetime NOT NULL,
    `workspace_uris` text NOT NULL,
    `status` text NOT NULL DEFAULT "",
    `source` text NOT NULL DEFAULT "",
    `project_id` text NOT NULL DEFAULT "",
    `agent_name` text NOT NULL DEFAULT "",
    `parent_conversation_id` text NOT NULL DEFAULT "",
    `nesting_depth` integer NOT NULL DEFAULT 0,
    `battle_id` text NOT NULL DEFAULT "",
    `winning_conversation_id` text NOT NULL DEFAULT "",
    `not_fully_idle` numeric NOT NULL DEFAULT false,
    `killed` numeric NOT NULL DEFAULT false,
    `last_user_input_time` datetime NOT NULL,
    `last_user_input_step_index` integer NOT NULL DEFAULT -1,
    `app_data_dir` text NOT NULL DEFAULT "",
    `raw_summary` blob,
    `group_id` text NOT NULL DEFAULT "",
    PRIMARY KEY (`conversation_id`)
);
CREATE TABLE conversation_parents (
    conversation_id TEXT PRIMARY KEY,
    parent_id TEXT NOT NULL
) WITHOUT ROWID;
CREATE VIRTUAL TABLE conversations_fts USING fts5(
    conversation_id UNINDEXED,
    chunk_index UNINDEXED,
    chunk_first_step UNINDEXED,
    chunk_last_step UNINDEXED,
    last_modified_time UNINDEXED,
    step_count UNINDEXED,
    last_step_created_at UNINDEXED,
    archived UNINDEXED,
    user_step_byte_offsets UNINDEXED,
    agent_step_byte_offsets UNINDEXED,
    title,
    workspace,
    project,
    user_body,
    agent_body,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '1 2 3'
);
"""


def _init_sandbox_machine(
    root: Path,
    machine_id: str,
    sync_box: Path,
    *,
    path_mappings: dict[str, str] | None = None,
    project_root: Path | None = None,
    sync_sensitive: bool = True,
) -> tuple[agy_sync.SyncConfig, Path]:
    """初始化一套完整的沙盒机器目录和配置。"""
    agy_data = root / ".gemini" / "antigravity"
    agy_cfg = root / ".gemini" / "config"
    backup_root = root / ".gemini" / "antigravity_backups"
    proj = project_root if project_root is not None else (root / "projects")
    for d in (
        agy_data / "conversations",
        agy_data / "brain",
        agy_data / "annotations",
        agy_data / "media_cas",
        agy_cfg / "skills" / "demo_skill",
        agy_cfg / "node_modules" / "pkg",
        agy_cfg / "plugins" / "plugin_alpha",
        proj,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # 创建 SQLite 索引库并启用 WAL 模式以贴近真实环境
    db_path = agy_data / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()

    # 模拟本机专属缓存与受保护文件
    (agy_data / "agyhub_summaries_proto.pb").write_bytes(f"proto-{machine_id}".encode("utf-8"))
    (agy_data / "installation_id").write_text(f"install-{machine_id}", encoding="utf-8")

    # 写入本机配置与排除项
    (agy_cfg / "GEMINI.md").write_text(f"# 规则 {machine_id}\n", encoding="utf-8")
    (agy_cfg / "mcp_config.json").write_text(
        json.dumps({"machine": machine_id, "servers": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (agy_cfg / "node_modules" / "pkg" / "index.js").write_text("module.exports={}", encoding="utf-8")

    cfg_path = root / "sync_config.json"
    cfg_payload = {
        "machine_id": machine_id,
        "sync_box": str(sync_box),
        "agy_data_dir": str(agy_data),
        "agy_config_dir": str(agy_cfg),
        "backup_root": str(backup_root),
        "project_root": str(proj),
        "path_mappings": path_mappings or {},
        "sync_conversations": True,
        "sync_config": True,
        "sync_sensitive_config": sync_sensitive,
        "sync_projects": True,
    }
    cfg_path.write_text(json.dumps(cfg_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return agy_sync.SyncConfig.from_file(cfg_path), cfg_path


def _add_conversation(
    cfg: agy_sync.SyncConfig,
    cid: str,
    *,
    title: str,
    step_count: int,
    mtime: str,
    workspace_uri: str,
    workspace_fts: str,
    user_body: str,
    parent_id: str | None = None,
    media_name: str | None = None,
) -> None:
    """向指定沙盒机器写入一条完整对话（含 DB、brain、annotations、FTS）。"""
    # 1. conversations/<cid>.db
    conv_db = cfg.agy_data_dir / "conversations" / f"{cid}.db"
    c_conn = sqlite3.connect(str(conv_db))
    c_conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, body TEXT)")
    c_conn.execute("INSERT OR REPLACE INTO steps VALUES (?, ?)", (step_count, user_body))
    c_conn.commit()
    c_conn.close()

    # 2. brain/<cid>/note.md & annotations/<cid>.pbtxt
    bdir = cfg.agy_data_dir / "brain" / cid
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "note.md").write_text(f"# {title}\n{user_body}\n", encoding="utf-8")
    (cfg.agy_data_dir / "annotations" / f"{cid}.pbtxt").write_text(
        f'title: "{title}"\n', encoding="utf-8"
    )
    if media_name:
        (cfg.agy_data_dir / "media_cas" / media_name).write_bytes(b"img-bytes-" + media_name.encode())

    # 3. conversation_summaries.db
    db_path = cfg.agy_data_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        INSERT INTO conversation_summaries (
            conversation_id, title, preview, step_count, last_modified_time,
            workspace_uris, last_user_input_time, app_data_dir
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (cid, title, user_body[:30], step_count, mtime, workspace_uri, mtime, str(cfg.agy_data_dir)),
    )
    if parent_id:
        conn.execute(
            "INSERT OR IGNORE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
            (cid, parent_id),
        )
    conn.execute(
        """
        INSERT INTO conversations_fts (
            conversation_id, chunk_index, chunk_first_step, chunk_last_step,
            last_modified_time, step_count, last_step_created_at, archived,
            user_step_byte_offsets, agent_step_byte_offsets,
            title, workspace, project, user_body, agent_body
        ) VALUES (?, 0, 0, ?, ?, ?, ?, 0, '', '', ?, ?, 'demo', ?, 'ok')
        """,
        (cid, step_count, mtime, step_count, mtime, title, workspace_fts, user_body),
    )
    conn.commit()
    conn.close()


class TestAgySyncEndToEnd(unittest.TestCase):
    """覆盖双机同步工具核心安全与无损合并场景。"""

    def test_01_full_bidirectional_sync_and_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "AGY_Sync_Box"
            home_proj = base / "home_proj"
            work_proj = base / "work_proj"

            home_cfg, _ = _init_sandbox_machine(
                base / "PC_HOME",
                "PC_HOME",
                sync_box,
                project_root=home_proj,
                path_mappings={str(work_proj): str(home_proj)},
            )
            work_cfg, _ = _init_sandbox_machine(
                base / "PC_WORK",
                "PC_WORK",
                sync_box,
                project_root=work_proj,
                path_mappings={
                    "D:\\home_proj": str(work_proj),
                    str(home_proj): str(work_proj),
                },
            )

            # 写入家里独有对话（含 D:\home_proj 编码 URI）+ 共有对话（较旧）
            _add_conversation(
                home_cfg,
                "cid-home-1",
                title="家里电路调试",
                step_count=5,
                mtime="2026-12-27T10:00:00Z",
                workspace_uri="file:///d%3A/home_proj/esp32",
                workspace_fts="D:\\home_proj\\esp32",
                user_body="esp32 homealpha 固件烧录",
                parent_id="cid-shared",
                media_name="cas_home.png",
            )
            _add_conversation(
                home_cfg,
                "cid-shared",
                title="共有任务旧版",
                step_count=2,
                mtime="2026-12-26T08:00:00Z",
                workspace_uri=f"file:///{str(home_proj).replace(os.sep, '/')}",
                workspace_fts=str(home_proj),
                user_body="sharedold",
            )

            # 写入公司独有对话 + 共有对话（更新版本）
            _add_conversation(
                work_cfg,
                "cid-work-1",
                title="公司网关开发",
                step_count=8,
                mtime="2026-12-27T18:00:00Z",
                workspace_uri=f"file:///{str(work_proj).replace(os.sep, '/')}",
                workspace_fts=str(work_proj),
                user_body="workbeta 接口联调",
            )
            _add_conversation(
                work_cfg,
                "cid-shared",
                title="共有任务新版",
                step_count=10,
                mtime="2026-12-27T20:00:00Z",
                workspace_uri=f"file:///{str(work_proj).replace(os.sep, '/')}",
                workspace_fts=str(work_proj),
                user_body="sharednew",
            )

            # 写入项目代码与需要排除的 .venv、skills
            (home_proj / "app_home.py").write_text("print('home')\n", encoding="utf-8")
            (home_proj / ".venv").mkdir(exist_ok=True)
            (home_proj / ".venv" / "junk.py").write_text("junk", encoding="utf-8")
            (home_cfg.agy_config_dir / "skills" / "demo_skill" / "SKILL.md").write_text(
                "# home skill\n", encoding="utf-8"
            )
            (work_proj / "app_work.py").write_text("print('work')\n", encoding="utf-8")

            # 执行：HOME export -> WORK sync -> HOME import
            agy_sync.run_export(home_cfg, skip_process_check=True)
            agy_sync.run_import(work_cfg, skip_process_check=True)
            agy_sync.run_export(work_cfg, skip_process_check=True)
            agy_sync.run_import(home_cfg, skip_process_check=True)

            # 验证两边索引、共有 UUID 取新版、父子关系、FTS、路径映射
            for cfg_chk in (work_cfg, home_cfg):
                conn = sqlite3.connect(str(cfg_chk.agy_data_dir / "conversation_summaries.db"))
                rows = dict(
                    conn.execute(
                        "SELECT conversation_id, title FROM conversation_summaries"
                    ).fetchall()
                )
                self.assertEqual(set(rows.keys()), {"cid-home-1", "cid-work-1", "cid-shared"})
                self.assertEqual(rows["cid-shared"], "共有任务新版")

                parents = conn.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ).fetchall()
                self.assertIn(("cid-home-1", "cid-shared"), parents)

                fts_home = conn.execute(
                    "SELECT conversation_id FROM conversations_fts WHERE conversations_fts MATCH 'homealpha'"
                ).fetchall()
                fts_work = conn.execute(
                    "SELECT conversation_id FROM conversations_fts WHERE conversations_fts MATCH 'workbeta'"
                ).fetchall()
                self.assertEqual(len(fts_home), 1)
                self.assertEqual(len(fts_work), 1)
                conn.close()

                # agyhub_summaries_proto.pb 已被清理
                self.assertFalse((cfg_chk.agy_data_dir / "agyhub_summaries_proto.pb").exists())
                # 媒体检查
                self.assertTrue((cfg_chk.agy_data_dir / "media_cas" / "cas_home.png").is_file())

            # 特别检查 work 侧路径映射重写（兼容 %3a 编码冒号与长短路径）
            w_conn = sqlite3.connect(str(work_cfg.agy_data_dir / "conversation_summaries.db"))
            uri, app_dir = w_conn.execute(
                "SELECT workspace_uris, app_data_dir FROM conversation_summaries WHERE conversation_id='cid-home-1'"
            ).fetchone()
            w_conn.close()
            self.assertIn(
                str(work_proj).replace("\\", "/").lower(),
                unquote(uri).replace("\\", "/").lower(),
            )
            self.assertEqual(app_dir, str(work_cfg.agy_data_dir))

            # 项目代码与排除目录检查
            self.assertTrue((work_proj / "app_home.py").is_file())
            self.assertTrue((home_proj / "app_work.py").is_file())
            self.assertFalse((work_proj / ".venv").exists())
            self.assertFalse((sync_box / "config" / "node_modules").exists())
            self.assertTrue((sync_box / "config" / "plugins_manifest.json").is_file())
            self.assertTrue((work_cfg.agy_config_dir / "skills" / "demo_skill" / "SKILL.md").is_file())

    def test_02_project_conflict_preserves_older_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            proj_a = base / "proj_a"
            proj_b = base / "proj_b"
            cfg_a, _ = _init_sandbox_machine(base / "A", "PC_A", sync_box, project_root=proj_a)
            cfg_b, _ = _init_sandbox_machine(base / "B", "PC_B", sync_box, project_root=proj_b)

            f_b = proj_b / "shared.py"
            f_b.write_text("version = 'old_b'\n", encoding="utf-8")
            old_ts = time.time() - 120
            os.utime(f_b, (old_ts, old_ts))

            f_a = proj_a / "shared.py"
            f_a.write_text("version = 'new_a'\n", encoding="utf-8")
            new_ts = time.time()
            os.utime(f_a, (new_ts, new_ts))

            agy_sync.run_export(cfg_a, skip_process_check=True)
            agy_sync.run_import(cfg_b, skip_process_check=True)

            self.assertEqual(f_b.read_text(encoding="utf-8"), "version = 'new_a'\n")
            conflicts = list(proj_b.glob("shared.conflict_PC_B_*.py"))
            self.assertEqual(len(conflicts), 1)
            self.assertEqual(conflicts[0].read_text(encoding="utf-8"), "version = 'old_b'\n")

    def test_03_dry_run_makes_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_a, _ = _init_sandbox_machine(base / "A", "PC_A", sync_box)
            cfg_b, _ = _init_sandbox_machine(base / "B", "PC_B", sync_box)

            _add_conversation(
                cfg_a,
                "cid-dry",
                title="演练对话",
                step_count=1,
                mtime="2026-12-27T12:00:00Z",
                workspace_uri="file:///e:/demo",
                workspace_fts="e:\\demo",
                user_body="dryruncontent",
            )
            agy_sync.run_export(cfg_a, skip_process_check=True)
            agy_sync.run_import(cfg_b, dry_run=True, skip_process_check=True)

            # 演练后目标库仍为 0 条，缓存未删，备份目录未创建
            conn = sqlite3.connect(str(cfg_b.agy_data_dir / "conversation_summaries.db"))
            cnt = conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 0)
            self.assertTrue((cfg_b.agy_data_dir / "agyhub_summaries_proto.pb").is_file())
            self.assertFalse(cfg_b.backup_root.exists())

    def test_04_backup_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_a, _ = _init_sandbox_machine(base / "A", "PC_A", sync_box)
            cfg_b, _ = _init_sandbox_machine(base / "B", "PC_B", sync_box)

            _add_conversation(
                cfg_a,
                "cid-new",
                title="将被回滚的对话",
                step_count=3,
                mtime="2026-12-27T15:00:00Z",
                workspace_uri="file:///e:/demo",
                workspace_fts="e:\\demo",
                user_body="rollbacktest",
            )
            agy_sync.run_export(cfg_a, skip_process_check=True)
            bk_dir = agy_sync.run_import(cfg_b, skip_process_check=True)
            self.assertIsNotNone(bk_dir)
            self.assertFalse((cfg_b.agy_data_dir / "agyhub_summaries_proto.pb").exists())

            agy_sync.restore_backup(cfg_b, backup_dir=bk_dir, skip_process_check=True)
            conn = sqlite3.connect(str(cfg_b.agy_data_dir / "conversation_summaries.db"))
            cnt = conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 0)
            self.assertEqual(
                (cfg_b.agy_data_dir / "agyhub_summaries_proto.pb").read_bytes(),
                b"proto-PC_B",
            )

    def test_05_prevent_sync_box_nesting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "workspace"
            nested_box = proj / "AGY_Sync_Box"
            cfg, _ = _init_sandbox_machine(
                base / "A", "PC_A", nested_box, project_root=proj
            )
            (proj / "main.py").write_text("x = 1\n", encoding="utf-8")

            agy_sync.run_export(cfg, skip_process_check=True)
            # 确认没有把 AGY_Sync_Box 自身拷进 projects/AGY_Sync_Box
            self.assertTrue((nested_box / "projects" / "main.py").is_file())
            self.assertFalse((nested_box / "projects" / "AGY_Sync_Box").exists())

    def test_06_schema_column_difference_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_b, _ = _init_sandbox_machine(base / "B", "PC_B", sync_box)

            # 手动构造一个列结构略有不同的源快照（少了 group_id，多了 extra_col）
            sum_dir = sync_box / "summaries"
            sum_dir.mkdir(parents=True, exist_ok=True)
            src_snap = sum_dir / "summaries_OLDVER.db"
            conn = sqlite3.connect(str(src_snap))
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    step_count INTEGER,
                    last_modified_time TEXT,
                    workspace_uris TEXT,
                    last_user_input_time TEXT,
                    app_data_dir TEXT,
                    extra_col TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "cid-legacy",
                    "旧版列结构对话",
                    4,
                    "2026-12-20T09:00:00Z",
                    "file:///c:/old",
                    "2026-12-20T09:00:00Z",
                    "C:\\old",
                    "ignored-extra",
                ),
            )
            conn.commit()
            conn.close()

            stats = agy_sync.merge_summary_databases(cfg_b, backup_dir=None, dry_run=False)
            self.assertEqual(stats["inserted"], 1)

            b_conn = sqlite3.connect(str(cfg_b.agy_data_dir / "conversation_summaries.db"))
            row = b_conn.execute(
                "SELECT title FROM conversation_summaries WHERE conversation_id='cid-legacy'"
            ).fetchone()
            b_conn.close()
            self.assertEqual(row[0], "旧版列结构对话")

    def test_07_rclone_cloud_bridge_order_and_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg, _ = _init_sandbox_machine(base / "A", "PC_A", sync_box)
            cfg.cloud_backend = "rclone"
            cfg.rclone_remote = "gdrive:AGY_Sync_Box"
            cfg.rclone_bin = "rclone"

            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("shutil.which", return_value="C:\\tools\\rclone.exe"), mock.patch(
                "subprocess.run", side_effect=fake_run
            ):
                agy_sync.run_sync(cfg, dry_run=False, skip_process_check=True)

            self.assertEqual(len(calls), 2)
            # 第一次必须为 rclone copy <remote> <local>
            self.assertEqual(calls[0][1], "copy")
            self.assertEqual(calls[0][2], "gdrive:AGY_Sync_Box")
            self.assertEqual(calls[0][3], str(sync_box.resolve()))
            # 第二次必须为 rclone copy <local> <remote>
            self.assertEqual(calls[1][1], "copy")
            self.assertEqual(calls[1][2], str(sync_box.resolve()))
            self.assertEqual(calls[1][3], "gdrive:AGY_Sync_Box")
            # 严禁使用 rclone sync
            for c in calls:
                self.assertNotIn("sync", c)

    def test_08_watch_state_machine_triggers_only_after_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_home, _ = _init_sandbox_machine(base / "HOME", "PC_HOME", sync_box)
            cfg_work, _ = _init_sandbox_machine(base / "WORK", "PC_WORK", sync_box)
            cfg_work.watch_interval_sec = 0.01
            cfg_work.settle_delay_sec = 0.01
            cfg_work.notify_on_sync = False

            _add_conversation(
                cfg_home,
                "cid-from-home",
                title="家里新对话",
                step_count=2,
                mtime="2026-12-28T09:00:00Z",
                workspace_uri="file:///d:/home",
                workspace_fts="d:\\home",
                user_body="homewatchmsg",
            )
            agy_sync.run_export(cfg_home, skip_process_check=True)

            states = iter([["antigravity.exe"], ["antigravity.exe"], [], []])
            rc = agy_sync.run_watch(
                cfg_work,
                once_after_exit=True,
                process_checker=lambda: next(states),
                sleep_fn=lambda _sec: None,
            )
            self.assertEqual(rc, 0)

            # 退出后应自动合并远端对话并生成本机快照
            conn = sqlite3.connect(str(cfg_work.agy_data_dir / "conversation_summaries.db"))
            row = conn.execute(
                "SELECT title FROM conversation_summaries WHERE conversation_id='cid-from-home'"
            ).fetchone()
            conn.close()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "家里新对话")
            self.assertTrue((sync_box / "summaries" / "summaries_PC_WORK.db").is_file())
            # 退出后锁文件必须已清理
            self.assertFalse(agy_sync._watcher_lock_path(cfg_work).exists())

    def test_09_brain_excludes_temp_and_scratch_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_home, _ = _init_sandbox_machine(base / "HOME", "PC_HOME", sync_box)
            cfg_work, _ = _init_sandbox_machine(base / "WORK", "PC_WORK", sync_box)

            conv_brain = cfg_home.agy_data_dir / "brain" / "cid-brain"
            keep_files = [
                conv_brain / "plan.md",
                conv_brain / ".user_uploaded" / "img.png",
                conv_brain / "browser_evidence" / "shot.png",
            ]
            skip_files = [
                conv_brain / "scratch" / "tmp.txt",
                conv_brain / ".system_generated" / "log.txt",
                conv_brain / "browser_sandbox" / "cache.bin",
                conv_brain / ".tempmediaStorage" / "frame.png",
            ]
            for fp in keep_files + skip_files:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("data", encoding="utf-8")

            agy_sync.run_export(cfg_home, skip_process_check=True)
            for fp in keep_files:
                rel = fp.relative_to(cfg_home.agy_data_dir / "brain")
                self.assertTrue((sync_box / "brain" / rel).is_file(), f"应导出: {rel}")
            for fp in skip_files:
                rel = fp.relative_to(cfg_home.agy_data_dir / "brain")
                self.assertFalse((sync_box / "brain" / rel).exists(), f"不应导出: {rel}")

            # 即使中转盒中残留了临时目录，导入端也应跳过它们
            for fp in skip_files:
                rel = fp.relative_to(cfg_home.agy_data_dir / "brain")
                box_fp = sync_box / "brain" / rel
                box_fp.parent.mkdir(parents=True, exist_ok=True)
                box_fp.write_text("stale", encoding="utf-8")

            agy_sync.run_import(cfg_work, skip_process_check=True)
            for fp in keep_files:
                rel = fp.relative_to(cfg_home.agy_data_dir / "brain")
                self.assertTrue((cfg_work.agy_data_dir / "brain" / rel).is_file(), f"应导入: {rel}")
            for fp in skip_files:
                rel = fp.relative_to(cfg_home.agy_data_dir / "brain")
                self.assertFalse((cfg_work.agy_data_dir / "brain" / rel).exists(), f"不应导入: {rel}")

    def test_10_sync_op_lock_blocks_concurrent_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_home, _ = _init_sandbox_machine(base / "HOME", "PC_HOME", sync_box)
            lock_path = agy_sync._sync_op_lock_path(cfg_home)
            lock_path.parent.mkdir(parents=True, exist_ok=True)

            # 启动一个真实存活的外部进程模拟并发同步
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                lock_path.write_text(f"{sleeper.pid}|sync", encoding="utf-8")
                with self.assertRaises(RuntimeError) as ctx:
                    agy_sync.run_sync(cfg_home, skip_process_check=True)
                self.assertIn(str(sleeper.pid), str(ctx.exception))

                # dry_run 模式不应被互斥锁阻挡
                agy_sync.run_sync(cfg_home, dry_run=True, skip_process_check=True)
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

            # 模拟陈旧死 PID 锁，应自动清理并正常执行
            lock_path.write_text("999999999|sync", encoding="utf-8")
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            self.assertFalse(lock_path.exists())

    def test_11_windows_subprocess_hides_console_window(self) -> None:
        calls: list[dict] = []

        def fake_run(_cmd, **kwargs):
            calls.append(kwargs)
            return mock.Mock(returncode=0, stdout="", stderr="")

        expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with mock.patch("os.name", "nt"), mock.patch(
            "subprocess.run", side_effect=fake_run
        ):
            agy_sync.check_antigravity_running()
            agy_sync._is_pid_alive(1234)

        self.assertEqual(len(calls), 2)
        for kw in calls:
            self.assertEqual(kw.get("creationflags"), expected_flag)

    def test_12_delete_sync_propagates_to_box_and_peer_without_affecting_new_peer_convs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_home, _ = _init_sandbox_machine(base / "HOME", "PC_HOME", sync_box)
            cfg_work, _ = _init_sandbox_machine(base / "WORK", "PC_WORK", sync_box)

            for cid, title in [("cid-keep", "保留对话"), ("cid-del", "即将删除的对话")]:
                _add_conversation(
                    cfg_home,
                    cid,
                    title=title,
                    step_count=2,
                    mtime="2026-12-28T09:00:00Z",
                    workspace_uri="file:///d:/home",
                    workspace_fts="d:\\home",
                    user_body=f"body-{cid}",
                )

            # 1. 首次双端对齐：两边都拿到 cid-keep 与 cid-del
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            agy_sync.run_sync(cfg_work, skip_process_check=True)
            self.assertTrue((cfg_work.agy_data_dir / "conversations" / "cid-del.db").is_file())
            self.assertTrue((sync_box / "conversations" / "cid-del.db").is_file())

            # 2. 离线状态：PC_HOME 删掉 cid-del；PC_WORK 新建 cid-new-work
            for p in (
                cfg_home.agy_data_dir / "conversations" / "cid-del.db",
                cfg_home.agy_data_dir / "annotations" / "cid-del.pbtxt",
            ):
                p.unlink()
            import shutil as _shutil
            _shutil.rmtree(cfg_home.agy_data_dir / "brain" / "cid-del")
            conn_h = sqlite3.connect(str(cfg_home.agy_data_dir / "conversation_summaries.db"))
            conn_h.execute("DELETE FROM conversation_summaries WHERE conversation_id='cid-del'")
            conn_h.execute("DELETE FROM conversations_fts WHERE conversation_id='cid-del'")
            conn_h.commit()
            conn_h.close()

            _add_conversation(
                cfg_work,
                "cid-new-work",
                title="公司端离线新建对话",
                step_count=1,
                mtime="2026-12-29T10:00:00Z",
                workspace_uri="file:///e:/work",
                workspace_fts="e:\\work",
                user_body="new-work-body",
            )

            # 3. PC_HOME 同步：cid-del 写入墓碑并从云端中转盒彻底删除，且不在 PC_HOME 复活
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            self.assertFalse((sync_box / "conversations" / "cid-del.db").exists())
            self.assertFalse((sync_box / "brain" / "cid-del").exists())
            self.assertFalse((sync_box / "annotations" / "cid-del.pbtxt").exists())
            self.assertFalse((cfg_home.agy_data_dir / "conversations" / "cid-del.db").exists())
            self.assertIn("cid-del", agy_sync._load_tombstones(cfg_home))

            # 4. PC_WORK 同步：cid-del 被同步删除，但离线新建的 cid-new-work 毫发无损并上云
            agy_sync.run_sync(cfg_work, skip_process_check=True)
            self.assertFalse((cfg_work.agy_data_dir / "conversations" / "cid-del.db").exists())
            self.assertFalse((cfg_work.agy_data_dir / "brain" / "cid-del").exists())
            self.assertFalse((cfg_work.agy_data_dir / "annotations" / "cid-del.pbtxt").exists())
            self.assertTrue((cfg_work.agy_data_dir / "conversations" / "cid-keep.db").is_file())
            self.assertTrue((cfg_work.agy_data_dir / "conversations" / "cid-new-work.db").is_file())
            self.assertTrue((sync_box / "conversations" / "cid-new-work.db").is_file())

            conn_w = sqlite3.connect(str(cfg_work.agy_data_dir / "conversation_summaries.db"))
            w_cids = {r[0] for r in conn_w.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            w_fts = {r[0] for r in conn_w.execute("SELECT conversation_id FROM conversations_fts").fetchall()}
            conn_w.close()
            self.assertNotIn("cid-del", w_cids)
            self.assertNotIn("cid-del", w_fts)
            self.assertIn("cid-keep", w_cids)
            self.assertIn("cid-new-work", w_cids)

            # 5. PC_HOME 再次同步：收到 cid-new-work，cid-del 保持删除不复活
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            self.assertTrue((cfg_home.agy_data_dir / "conversations" / "cid-new-work.db").is_file())
            self.assertFalse((cfg_home.agy_data_dir / "conversations" / "cid-del.db").exists())

    def test_13_restore_backup_resurrects_deleted_conversation_from_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sync_box = base / "sync_box"
            cfg_home, _ = _init_sandbox_machine(base / "HOME", "PC_HOME", sync_box)
            cfg_work, _ = _init_sandbox_machine(base / "WORK", "PC_WORK", sync_box)

            _add_conversation(
                cfg_home,
                "cid-resurrect",
                title="误删后回滚的对话",
                step_count=1,
                mtime="2026-12-28T09:00:00Z",
                workspace_uri="file:///d:/home",
                workspace_fts="d:\\home",
                user_body="resurrect-body",
            )
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            agy_sync.run_sync(cfg_work, skip_process_check=True)

            # PC_HOME 删除并同步，PC_WORK 同步后删除该对话（删除前自动生成了备份）
            (cfg_home.agy_data_dir / "conversations" / "cid-resurrect.db").unlink()
            conn_h = sqlite3.connect(str(cfg_home.agy_data_dir / "conversation_summaries.db"))
            conn_h.execute("DELETE FROM conversation_summaries WHERE conversation_id='cid-resurrect'")
            conn_h.commit()
            conn_h.close()
            agy_sync.run_sync(cfg_home, skip_process_check=True)
            agy_sync.run_sync(cfg_work, skip_process_check=True)
            self.assertFalse((cfg_work.agy_data_dir / "conversations" / "cid-resurrect.db").exists())
            self.assertIn("cid-resurrect", agy_sync._load_tombstones(cfg_work))

            # PC_WORK 一键回滚：对话恢复且从墓碑中移除，再次同步不再被删除
            agy_sync.restore_backup(cfg_work, skip_process_check=True)
            self.assertTrue((cfg_work.agy_data_dir / "conversations" / "cid-resurrect.db").is_file())
            self.assertNotIn("cid-resurrect", agy_sync._load_tombstones(cfg_work))
            agy_sync.run_sync(cfg_work, skip_process_check=True)
            self.assertTrue((cfg_work.agy_data_dir / "conversations" / "cid-resurrect.db").is_file())
            self.assertTrue((sync_box / "conversations" / "cid-resurrect.db").is_file())


if __name__ == "__main__":
    unittest.main()
