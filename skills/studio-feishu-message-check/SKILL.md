---
name: studio-feishu-message-check
description: 只读检查飞书群聊与私聊消息（如工作日报提交情况、付款截图、客人打卡截图、卫生照片及跨会话关键词搜索）。通过 lark-cli 拉取文字、话题回复与压缩图片后交由模型识字审阅，不额外调用第三方付费 API。
metadata:
  version: "26.12.4"
  status: active
  title: 飞书消息检查
---

# 飞书消息检查

## 1. 用途与交付

- **适用场景**：
  - 检查指定飞书群（日报群、收款群、打卡群、卫生检查群等）在某日或指定时间段内的消息提交情况（自动涵盖群主时间流与话题楼中楼回复 `thread_replies`），核对已交与漏交名单。
  - 下载群聊或私聊中的付款截图、客人打卡截图、卫生照片并本地压缩，交由当前对话模型（如 Codex / Antigravity）直接看图识字与核验。
  - 按关键词、时间范围或附件类型跨会话搜索历史消息。
  - **不适用场景**：双向同步飞书知识库文档请使用 `studio-feishu-wiki-sync`。
- **必要输入**：
  - 目标会话：配置文件中的别名（如 `daily-report`）、群名称关键词、`chat_id`（`oc_xxx`）或私聊对象的 `user_id`（`ou_xxx`）。
  - 时间范围：默认今天（`YYYY-MM-DD`），也可指定 `--date` 或 `--start` / `--end`（两者互斥）。
- **交付产物**：
  - 控制台输出结构化 JSON 摘要（含已发名单、漏交名单、图片落盘/失败统计、截断告警 `warnings` 与本地压缩图片路径）。
  - 在 `StudioData/outputs/feishu-message-check/<时间窗口>/<目标>/` 下原子落盘 `summary.json`、`summary.md` 以及按需下载的 `raw/` 与 `compressed/` 图片。

## 2. 环境、配置与边界

- **支持平台**：依赖本机已安装并登录授权的 `lark-cli`（macOS 已在真实飞书群完成端到端验收，自带 `sips` 零依赖压缩图片；Windows / Linux 具备 Python 3.9+ 与 `lark-cli` 环境时通用，装有 `Pillow` 时支持本地图片压缩，待实机验证）。
- **身份与最小只读权限**：
  - 默认统一使用 `--identity user`（对应 `lark-cli --as user`）代表当前登录用户读取其可见的群聊与私聊，无需把机器人拉进业务群。
  - 所需最小只读权限：
    - 核心读取（必选）：`im:chat:read`、`im:message:readonly`
    - 群成员列表（`list-members` / `fetch --check-members` 按需）：`im:chat.members:read`
    - 跨会话搜索（`search` 按需）：`search:message`
  - **两步扫码授权流程（Split-Flow）**：当 `doctor` 或子命令提示缺少上述只读权限时：
    1. 执行 `lark-cli auth login --scope "im:chat:read im:message:readonly im:chat.members:read search:message" --no-wait --json` 提取 `verification_url` 与 `device_code`；
    2. 执行 `lark-cli auth qrcode <verification_url> --output <png路径>` 生成二维码，将原始链接与二维码一并展示给用户并结束当前轮等待；
    3. 待用户回复已完成扫码后，由助手执行 `lark-cli auth login --device-code <device_code>` 完成登录（切勿授予 `im:message` 等写入权限；若为 `bot` 身份缺权限则严禁运行 `auth login`，改为提供 `console_url` 引导后台开通）。
- **外部配置与数据目录**：
  - 配置文件放仓库外：`~/Documents/ChatGPT/StudioData/config/feishu-message-check.json`（可通过 `--config` 或环境变量 `STUDIO_DATA_DIR` 指定），结构参考 [config.example.json](references/config.example.json)。
  - `expected_senders` / `exclude_senders` 支持填写纯姓名（`"员工A"`）、`open_id`（`"ou_xxx"`）或带 ID 消歧格式（`"员工A<ou_xxx>"`，用于区分同名员工）。
  - 下载的图片与汇总报告统一放仓库外 `StudioData/outputs/feishu-message-check/`，严禁写入本代码仓。
- **操作授权与安全边界**：
  - **严格只读，绝不自动发消息**：本技能仅读取消息与下载附件；**严禁助手绕过本脚本直接调用 `lark-cli im +messages-send`、`+messages-reply`、`+messages-edit`、`messages delete`、`messages urgent_*` 等任何飞书写入接口**。若查出漏交员工，仅生成提醒名单与建议话术供用户确认后手动处理。
  - **零额外付费 API**：所有文字理解、截图识字、金额提取、卫生合格度审核均由当前对话模型直接完成，不调用外部付费 OCR 或第三方大模型 API。

## 3. 执行步骤

> 以下 `<skill_dir>` 指本 `SKILL.md` 所在的技能包目录（在任意业务工作区调用时均使用 `<skill_dir>/scripts/feishu_message_check.py`，不依赖当前工作目录）。

1. **检查环境与只读权限（首次或报错时）**：
   ```sh
   python3 "<skill_dir>/scripts/feishu_message_check.py" doctor
   ```
   核对输出中的 `im_read_ready` 与 `capabilities`；若缺权限则按第 2 节两步扫码流程完成授权。

2. **定位目标群聊与成员（首次配置或未登记的群）**：
   ```sh
   python3 "<skill_dir>/scripts/feishu_message_check.py" list-chats --query "日报"
   python3 "<skill_dir>/scripts/feishu_message_check.py" list-members --chat-id <oc_xxx>
   ```
   将常用群的 `chat_id`、必交名单（`expected_senders`）、排除名单（`exclude_senders`）及核验要点登记到本机 `StudioData/config/feishu-message-check.json`。

3. **确定性脚本拉取消息与图片**：
   - 按配置文件别名查指定日期消息（推荐）：
     ```sh
     python3 "<skill_dir>/scripts/feishu_message_check.py" fetch --target daily-report --date 2026-12-04
     ```
   - 临时查任意群并下载压缩图片（默认长边缩至 1200px 省视觉额度）：
     ```sh
     python3 "<skill_dir>/scripts/feishu_message_check.py" fetch --chat-id <oc_xxx> --date 2026-12-04 --download-images
     ```
   - 查某人私聊消息（仅 `--identity user` 支持 `--user-id`）：
     ```sh
     python3 "<skill_dir>/scripts/feishu_message_check.py" fetch --user-id <ou_xxx> --date 2026-12-04 --download-images
     ```
   - 跨会话按关键词搜消息：
     ```sh
     python3 "<skill_dir>/scripts/feishu_message_check.py" search --query "付款" --date 2026-12-04
     ```

4. **模型审阅与汇总交付**：
   - **先核查 `warnings`**：若返回 JSON 或 `summary.md` 顶部存在分页截断、服务端群成员截断或图片下载失败告警，必须向用户如实说明边界，不得在数据截断时武断宣称某员工漏交。
   - **纯文字类（如工作日报）**：读取 `summary.md` / JSON 中各员工的发言正文（含话题回复），结合岗位要求判断是否属于有效日报（过滤“收到”“好的”等水贴），列出「已交 / 漏交 / 内容不完整」名单。
   - **图片类（付款截图、客人打卡截图、卫生照片）**：直接读取每张图片条目的 `view_path`，识别提取文字/金额/时间或按门店标准核验画面，输出结构化核对表与异常项（如截图模糊、金额存疑、卫生漏拍）。

## 4. 验收与异常恢复

- **完成标准**：
  - 准确区分有效消息与已撤回消息（`deleted: true` 不计入已提交），默认过滤群机器人自动通知（`sender_type: app/bot`）。
  - 人员核对数量闭环：`应交人数 = 已交人数 + 漏交人数`；未登记在应交名单中的真人发言单独归入“其他发言人”列出。
  - 图片计数闭环：清晰区分 `image_count`（总图数）、`saved_image_count`（成功落盘数）与 `failed_image_count`（下载失败数）。
- **中断恢复与幂等**：
  - 图片下载按 `message_id + 序号 + image_key` 命名缓存（自动匹配服务端真实图片后缀），压缩图片与 `summary.json` / `summary.md` 均经临时文件原子替换写入；重复执行 `fetch` 时已存在的有效图片自动跳过，不重复消耗飞书 API 额度。
  - 若遇飞书限流（`429` / `99991403`）、超时或网络中断，保留已落盘文件并如实报错提示，不盲目死循环重试。
