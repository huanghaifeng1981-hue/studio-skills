# studio-jianying-bts-editor 更新记录

## 26.12.6（2026-12-23 · macOS 快速替换通道）

- 新增 `scripts/mac_fast_replace.py`：`orca computer` 直控逐槽替换——左键选槽 + `⌘⇧Y` 替换片段快捷键（弃用 CEF 自绘右键菜单）、原生 NSOpenPanel `set-value` 绝对路径 + Return 链（前往选中/默认按钮导入）、替换确认弹窗用默认按钮 Return 确认（「复用原视频效果」默认勾选）、小区域青色像素检测弹窗出现/消失。单槽实测 10 秒上下（旧菜单+全屏扫描流程 30–50 秒）。
- 实测要点写入 ui-automation-notes 第 9 节：CGEvent 合成组合键不能可靠到达剪映 CEF（改用 System Events keystroke）、确认弹窗 AX 不可见、AX 快照在大媒体库下变慢且截断、几何须按当前缩放标定。
- 明确本技能仅支持 macOS，不适配 Windows。
- 待办：下次真实订单按新通道补记整单 22 槽 `slot_metrics` 端到端计时。

## 26.12.5（2026-12-19）

- 增加最终收尾仅保留指定源母版的本地草稿清理流程。

## 26.12.4（2026-12-19）

- 补充 MCP 改绑失败后的界面接续、逐槽验收和原音乐核对。

## 26.12.3（2026-12-18）

- 剪映界面自动复制母版并按单重命名，断点续用已核实副本，MCP 查回后按槽换图和导出。

## 26.12.2（2026-12-18）

- 打卡导出后保留副本并继续下一单。清理限已授权选中项，禁用最近删除顶部清空按钮。

## 26.12.1（2026-12-18 · 剪映 MCP 套版）

- 新增多轨 MCP 套版流程，绑定独立副本、分批导入 22 张照片、核对槽位并按原请求跟进导出。

## 26.11.11（2026-11-25 · 更正导出成功页按钮名称）

- 将「发布」旁边的灰色按钮名称更正为「关闭」。

## 26.11.10（2026-11-25 · 补充导出成功页的取消入口）

- 新增「发布」旁边灰色「取消」的关闭路径，确认回到编辑窗口后继续批次。移除覆盖弹窗的回车操作与导出成功页的固定坐标提示。

## 26.11.9（2026-11-24 · 统一命名、清理死代码并迁入 studio-skills 新仓）

- 技能 ID 由 `jianying-bts-editor` 统一更名为 `studio-jianying-bts-editor`，同步更新 `SKILL.md` 与 `agents/openai.yaml` 调用标识。
- 彻底移除失效的上古跨目录 Python 依赖锁与僵尸脚本（`runtime-dependencies.json`、`model_request.py`、`batch_plan.py`、`LOCAL_DEPLOYMENT.md`、`references/ollama.md`）以及重复的 `README.md`、`recording-workflow.md`、`existing-draft-workflow.md`、`model-policy.md`。
- 完整保留经真实批次验证的 7 个 `.mjs` 界面分段状态机脚本、6 份自动化测试及 5 份核心模板与 UI 避坑参考文档。

## 26.11.8 及以前（旧仓历史摘要）

- 建立 22 槽母版 `batch_workflow.mjs` 分段断点循环、导出与安全清理适配器，实测完成 1080×1920 / 30fps 批量导出与母版保护清理。
