# Changelog

## 26.12.4 - 2026-12-06
- 完成真实飞书群（工作日报群、每日精进群）端到端拉取、图片压缩与白盒安全审查验收，经用户确认由 `draft` 正式启用为 `active`。

## 26.12.3 - 2026-12-04
- **安全与边界加固**：修复 `_safe_slug` 与 `build_time_window` 的路径穿越及中文目标名碰撞覆盖隐患；过滤 `missing_scopes` 候选集中的读写权限（仅引导最小只读权限 `im:chat:read`、`im:message:readonly`、`im:chat.members:read`、`search:message`，区分 `user` 与 `bot` 身份）；增加子进程超时、更新通知抑制与 `stderr` 错误信封优先提取。
- **防漏数与分页加固**：支持递归展开话题楼中楼回复（`thread_replies`）及超限补拉；打通 `fetch`、`list-members`、`list-chats`、`search` 分页与单页上限钳制，显式透传 `has_more` 与群成员安全截断 `truncations` 告警。
- **解析、对账与幂等增强**：修复交互卡片列表型 `content` 正文丢失与 `<file|video|audio|folder>` 标签解析；图片下载改用 `lark-cli` 自动推断真实扩展名并读取 `data.saved_path`，区分落盘成功/失败计数；压缩与摘要落盘全部改为临时文件原子替换；`reconcile_senders` 默认过滤群机器人并支持 `姓名<ou_xxx>` / `ou_xxx` 同名消歧。

## 26.12.2 - 2026-12-04
- 修复 `parse_message_content` 对 `lark-cli im +chat-messages-list` 预处理字符串格式（`[Image: img_xxx]`、`![Image](img_xxx)` 及图文混排 `post`）的解析，实测准确提取图片 key 与正文。

## 26.12.1 - 2026-12-04
- 新增 `studio-feishu-message-check` 技能（draft）：基于本机 `lark-cli im` 实现飞书群聊与私聊消息只读巡检、应交/漏交名单比对、图片幂等下载与省流缩放、跨会话关键词搜索。
- 新增外部配置示例 `references/config.example.json` 与单元测试 `tests/test_feishu_message_check.py`。
