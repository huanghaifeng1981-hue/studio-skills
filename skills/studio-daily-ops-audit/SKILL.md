---
name: studio-daily-ops-audit
description: 基于 studio-feishu-message-check、ego-browser（ERP 选片表）与 NAS 目录校验执行影棚每日 4 项综合巡检与汇报：覆盖飞书日进群 5 区卫生截图、工作日报群在岗核对（自动排除助理与运营）、ERP 选片表与 NAS 选片录音文件核对、全部在岗门市三项汇报（朋友圈/日报/跟踪表），并支持将最终汇报定向推送至指定飞书联系人。
metadata:
  version: "26.12.6"
  status: active
  title: 门店每日巡检与汇报
---

# 门店每日巡检与汇报

## 1. 用途与交付

- **适用场景**：每日下班前或次日复盘时，一键汇总并核查门店 **4 项**日常执行情况，输出《门店每日巡检汇报》：
  1. **飞书日进群卫生检查**：核查 `daily-growth`（日进群）的 5 块卫生截图——门市一楼、门市楼梯、门市三楼、化妆区卫生图、数码卫生图（按部门/组核对，每区有图即可，不要求全员每人发送）。
  2. **工作日报检查**：核查 `daily-report`（工作日报群）当日在岗人员是否发送工作日报；自动排除摄影助理、化妆助理、运营及当日休假人员。
  3. **选片录音检查**：通过 `ego-browser` 登录本机外部配置中的 ERP 地址查询当日选片表，核对 NAS 选片录音对应月份目录中是否存在匹配客人姓名的有效（非 0 字节）音频文件。
  4. **门市三项汇报检查**：核查全部在岗门市是否发齐 3 样——① 朋友圈截图（日进群）、② 每日工作日报（日报群）、③ 跟踪表（日报群）。
- **必要输入**：
  - 巡检日期 `--date YYYY-MM-DD`（默认今天）。
  - 可选：当日休假/调休人员 `--off-duty "姓名1,姓名2"`（支持姓名、飞书群昵称或 `open_id`）。
  - 选片名单：由助手通过 `ego-browser` 查询外部配置中 `erp.base_url` 的当日选片表后，经 `--selection-names` / `--selection-file` 传入；若 ERP 当日确认 0 单选片，传入 `--empty-selection`。
- **交付产物**：
  - 确定性采集包：`StudioData/outputs/studio-daily-ops-audit/<日期>/audit_bundle.json` 与 `audit_draft.md`。
  - 最终《门店每日巡检汇报》：由当前对话模型审阅采集包中的所有压缩图片后，给出 4 项逐条核验结论、缺失名单与待复核项，保存为 `StudioData/outputs/studio-daily-ops-audit/<日期>/audit_report.md`；当外部配置启用 `feishu_notify.enabled: true` 时，经 `notify` 子命令定向推送至配置中指定的飞书联系人私聊。

## 2. 环境、配置与边界

- **支持平台**：依赖 Python 3.9+、已安装的 `studio-feishu-message-check`、`lark-cli`、`ego-browser` 及 NAS 挂载目录（macOS 已完成真实环境验收；Windows / Linux 需在外部配置中填写对应挂载路径后实测）。
- **外部配置与数据目录**：
  - 巡检业务配置放仓库外：`~/Documents/ChatGPT/StudioData/config/studio-daily-ops-audit.json`（可通过 `--config` 或环境变量 `STUDIO_DATA_DIR` 指定），结构见 [config.example.json](references/config.example.json)。
  - 人员配置支持 `"姓名<ou_xxx>"` 或多别名 `"通讯录名|群昵称<ou_xxx>"`；两边均含 `open_id` 时严格按 `open_id` 消歧，避免同名员工误合并。
  - 底层飞书群映射复用 `~/Documents/ChatGPT/StudioData/config/feishu-message-check.json`。
  - 采集产物与压缩图片统一落盘在仓库外 `StudioData/outputs/studio-daily-ops-audit/<日期>/`。
- **操作授权与安全边界**：
  - **严禁自动在业务飞书群（日进群 / 日报群）发消息**：对业务群严格只读，不自动在群内点名或催交。
  - **巡检结果定向私聊推送（可选）**：当外部配置启用 `feishu_notify.enabled: true` 并配置了 `user_ids`（支持 `ou_xxx` 或 `"姓名<ou_xxx>"`，兼容多接收人；也可按需配 `chat_ids`）时，仅在完成第 4 步看图核验、产出最终《门店每日巡检汇报》后，经 `notify` 子命令（底层调用 `lark-cli im +messages-send --markdown -`，每位接收方独立按日期与正文哈希生成 `idempotency-key` 防重复刷屏）发送给指定飞书联系人；严禁误把未看图的草稿 `audit_draft.md` 直接发出。若用户明确只要查账不发送，则跳过推送。
  - **零额外付费 API**：卫生分区识别、门市朋友圈/日报/跟踪表截图辨认全部由当前对话模型直接看 `compressed/` 压缩图完成。

## 3. 执行步骤

> 以下 `<skill_dir>` 指本 `SKILL.md` 所在的技能包目录。

1. **登录 ERP 查询当日选片表（第 3 项前置数据）**：
   - 读取本机 `StudioData/config/studio-daily-ops-audit.json` 中的 `erp.base_url` 与 `erp.shop_id`（默认 `"1"`），通过 `ego-browser` 打开 `<erp_base_url>/General/Order/AutoMPSSysList.aspx?ShopID=<shop_id>&Date=YYYY-MM-DD`（对应主页顶部「排控」→「选片表」）。
   - 若被重定向到登录页，立即调用 `await task.handOff()` 请用户手动登录，登录后再继续。
   - 核对首行日期标题与目标日期一致，在页面中定位表头同时包含「**实选片**」与「**看版时间**」的 `<table>`（避免误读上方的「摄影表」），提取全部选片客人的家长/宝宝姓名（按单号去重；若当日 0 单选片则下一步传 `--empty-selection`）。
2. **运行确定性巡检脚本采集数据与核对名单/录音**：
   ```sh
   python3 "<skill_dir>/scripts/daily_ops_audit.py" collect \
     --date 2026-12-05 \
     --off-duty "休假员工1,休假员工2" \
     --selection-names "客人A/宝宝A,客人B"
   ```
   - 当日 0 单选片时将 `--selection-names ...` 替换为 `--empty-selection`。
   - 仅需单独核对 NAS 选片录音时使用子命令 `check-recordings`。
3. **检查告警与数据完整性**：
   - 先查看输出 JSON 中的 `warnings`（含飞书分页截断、图片下载失败 `download_failed_retry_needed`、0 字节损坏录音、未登记发言人、NAS 未挂载等）；存在图片下载失败或分页截断时，**严禁直接将员工判定为漏发**，须先重跑或如实说明。
4. **模型看图审阅并产出《门店每日巡检汇报》**：
   - **第 1 项（日进群 5 区卫生图）**：逐张查看 `daily_growth` 下的压缩图片 `view_path`，识别画面分别属于「门市一楼 / 门市楼梯 / 门市三楼 / 化妆区 / 数码区」哪一区，核对 5 区是否均已有图。
   - **第 2 项（工作日报）**：结合脚本算出的在岗已交/漏交名单，核对日报群中的文字与日报截图是否为有效工作日报（已排除摄影助理、化妆助理、运营与休假人员；若有 `unregistered_senders` 一并提示）。
   - **第 3 项（选片录音）**：采用脚本对 NAS 音频文件的精确核对结果（区分当日匹配、跨月目录匹配、异日匹配、0 字节损坏与缺失）。
   - **第 4 项（门市三项汇报）**：结合 `daily_growth`（朋友圈截图）与 `daily_report`（工作日报 + 跟踪表）的压缩图片，逐位在岗门市核对三样是否齐全，列出缺项。
   - 将最终完整汇报写入 `StudioData/outputs/studio-daily-ops-audit/<日期>/audit_report.md`（若存在下载失败或分页截断等告警，须在汇报顶部醒目标注待复核项）。
5. **推送最终巡检汇报至指定飞书联系人**：
   - 检查第 2 步 `collect` 输出中的 `feishu_notify.enabled`：若为 `true`（或用户明确要求发送），执行 `notify` 子命令将最终汇报推送给配置中指定的飞书联系人（例如门店负责人私聊）：
     ```sh
     # 可先 dry-run 预览确认
     python3 "<skill_dir>/scripts/daily_ops_audit.py" notify --date 2026-12-08 --dry-run
     # 实际推送默认路径的 audit_report.md（也可通过 --report-file 或 --stdin 指定正文）
     python3 "<skill_dir>/scripts/daily_ops_audit.py" notify --date 2026-12-08
     ```
   - 如需临时改发其他联系人或群，可附加可重复参数 `--user-id "姓名<ou_xxx>"` / `--chat-id "oc_xxx"` 及 `--as bot|user`。

## 4. 验收与异常恢复

- **完成标准**：
  - 4 项检查均有明确状态（通过 / 缺项清单 / 当日无选片 / 下载待重试），不漏项。
  - 日报核对人数闭环：`在岗应交人数 = 已交人数 + 漏交人数`，免交人员与未知新员工发言分开统计。
  - 选片录音仅核对体积 `> 0` 的音频扩展名文件（忽略 `.md` 分析稿并自动剥离 `[家长]/[宝宝]` 与手机号标签）。
- **中断恢复与幂等**：
  - 底层复用 `studio-feishu-message-check` 的图片缓存，同日重跑不重复下载已落盘图片；采集结果经 `fsync` 临时文件原子替换落盘。
  - 若 ERP 未登录、NAS 未挂载或飞书限流，保留已完成部分并明确标注受阻项，支持补齐条件后单日重跑。
