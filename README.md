# agy-sync — Antigravity 双机全量对齐同步工具

A lossless cross-machine synchronization tool for Google Antigravity conversations, SQLite indexes, and global configs via Google Drive or a local relay folder.

采用 **「Google 云端 / 中转盒 + 退出自动守护 + SQLite 无损行级合并」** 架构，避免直接双向同步运行中的 SQLite 数据库导致损坏。

## 核心特性

- **无损同步对话与索引**：合并 `conversations/`、`brain/`、`annotations/`、`media_cas/` 与 `conversation_summaries.db`，支持跨电脑路径自动重写映射。
- **全局配置同步**：覆盖 `skills/`、`GEMINI.md`、`AGENTS.md`、`hooks.json` 及插件清单（敏感配置默认关闭同步）。
- **安全机制与回滚**：读写本地数据库前强制检测 Antigravity 已退出；导入前自动创建完整备份，随时支持一键回滚。
- **多种中转后端**：支持 Google Drive 桌面版、本地/手机中转盒（Syncthing / LocalSend / USB）以及 `rclone copy` 增量拷贝。

## 快速开始（Windows PowerShell）

```powershell
powershell -ExecutionPolicy Bypass -File ".\同步工具.ps1"
```

首次运行会自动弹出中文配置向导并生成本机 `sync_config.json`（已列入 `.gitignore`，不会提交到 Git）。如需参考配置结构，请查看 [sync_config.example.json](sync_config.example.json)。

## 运行单元测试

```powershell
python -m pytest test_agy_sync.py -v
```

## 详细文档

完整的方案对比、自动守护安装步骤、路径映射与回滚说明请参阅 [使用说明.md](使用说明.md)。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
