# studio-audio-notes 更新记录

## 26.12.2（2026-12-03）· active

- 经真实录音整理、命名及归档验收通过，用户批准状态由 `draft` 正式启用为 `active`。

## 26.12.1（2026-12-03）

- 新增「门市周会原声自动归档」规则：核验转写与纪要后默认将原始录音按 `门市部会议录音YYYY-MM-DD.原扩展名` 移动至 `meeting_archive.storefront_weekly_directory`，并包含同名冲突防覆盖与内容一致性校验。

## 26.11.17（2026-11-30）

- 合并原始录音与视频命名规则，统一从录音整理助手调用。

## 26.11.16（2026-11-24 · 清洗迁入 studio-skills 新仓并与 StudioData 解耦）

- 迁入 `studio-skills` V2 仓库，修正标题残留的版本后缀（统一为「录音整理助手」），清理正文中所有旧目录名 `local/customer-audio-notes/` 引用，统一对齐至仓库外 `StudioData/models/`、`StudioData/references/studio-audio-notes/` 与 `StudioData/outputs/`。
- 移除重复分发的 `references/model-policy.md`，新增 `tests/test_record_correction.py` 单元测试校验纠错记录追加与时间区间防呆。

## 26.11.15 及以前（旧仓历史摘要）

- 由 `customer-audio-notes` 更名为 `studio-audio-notes`，支持 PyAV 内存解码 m4a/WAV、MOSS 离线识别、三类业务场景摘要及选片双文档自动归档。
