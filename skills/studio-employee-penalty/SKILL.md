---
name: studio-employee-penalty
description: 登记员工未完成工作或违规扣款到飞书多维表格「02员工扣款表」（默认未扣款，金额由用户口述，支持口述改已扣款状态），自动补全员工人员字段/部门/职务/主管并做防重校验，随后通过 ego-browser 打开看板视图按人精准裁切「部门栏头 + 单人扣款卡片」PNG 截图返回给用户。
metadata:
  version: "26.12.6"
  status: active
  title: 员工扣款登记与卡片出图
---

# 员工扣款登记与卡片出图

## 1. 用途与交付

- **适用场景**：
  - 用户口述单条或多条员工扣款（例如“张三今天卫生没打扫干净扣 10 块”“张三、李四今天没交日报各扣 20”），或承接 `studio-daily-ops-audit` 每日巡检结果批量登记扣款。
  - 将记录精准写入飞书知识库多维表格（`10内部管理表格 → 02员工扣款表`，新增默认固定 `罚款状态=未扣款`），并输出**一人一张**的飞书看板独立卡片截图（带所属部门栏头，方便核对或转发工作群）。
  - 员工转账或财务结算后，按用户口述将指定记录的 `罚款状态` 从 `未扣款` 更新为 `已扣款`（或反向回改）。
  - **不适用场景**：只读查询飞书群消息请用 `studio-feishu-message-check`；同步飞书知识库 Markdown 文档请用 `studio-feishu-wiki-sync`。
- **必要输入**：
  - 员工姓名（1 人或多人）、扣款缘由、罚款金额（必须由用户明确提供有限正数，绝不静默猜测金额）；日期默认按 `Asia/Shanghai` 当天（`YYYY-MM-DD`），备注可选。
- **交付产物**：
  - 写入并按精确 `record_id` 逐字段回读核验后的飞书多维表格记录与本地回执（保存于 `StudioData/outputs/studio-employee-penalty/receipts/`）。
  - 按人生成的独立看板卡片 PNG 截图（保存于 `StudioData/outputs/studio-employee-penalty/<YYYY-MM-DD>/`，文件名含 `record_id` 防覆盖，每人一张，经视觉核验 5 要素无误后交付）。

## 2. 环境、配置与边界

- **支持平台**：macOS 需 Python 3.9+、已授权的 `lark-cli`、`ego-browser` 和 Apple 命令行开发工具。卡片文字由本机 Vision 识别。Windows 使用 UNC 共享根目录，本地 OCR 需安装带 `chi_sim` 和 `eng` 的 Tesseract，尚待实机验证。
- **外部配置与数据目录**：
  - 配置文件放仓库外：`~/Documents/ChatGPT/StudioData/config/studio-employee-penalty.json`（可通过 `--config` 或环境变量 `STUDIO_DATA_DIR` 覆盖），格式见 [config.example.json](references/config.example.json)。必须配置 `defaults.issuer`（开单人）和 `smb_share_root`（指定 SMB 共享的挂载根目录）。所有登记电脑须使用同一个在线共享和本版本，其他程序直接写飞书不受此协调。
  - 共享占号目录为共享根下的 `StudioData/penalty-numbers/<表摘要>/`。表摘要取 UTF-8 字符串 `base_token/table_id` 的 SHA-256 十六进制摘要。部署时由管理员一次性建立该目录，各端复用；连接失败时写入会中止。共享端仅保存编号和确认计划摘要对应的空目录，明细与回执保存在登记电脑。
  - 严禁在技能包内硬编码真实多维表格 token、员工 `open_id`、真实姓名或默认开单人；脚本内置路径守卫，自动拦截任何指向代码仓内的写入。
- **操作授权与安全边界**：
  - **确认载荷绑定（必做）**：员工扣款与改状态均属于敏感写入。每次新增必须先运行 `prepare` 生成带 `plan_sha256` 的不可变确认计划文件并展示明细（姓名、日期、部门、职务、主管、金额、缘由、防重告警），经用户确认后使用 `add --plan-file <plan_file> --apply` 提交同一份冻结载荷。
  - **改状态精确 ID 绑定**：`update-status` 不带 `--apply` 仅预览；带 `--apply` 时**必须传精确 `--record-id`** 并校验原状态一致，禁止仅凭姓名/日期现场重筛直写；多条批量更新须加 `--allow-batch`。
  - **绝不自动发群**：本技能只负责写表并把裁切好的单人卡片图返回给用户，严禁调用飞书消息接口自动转发。
  - **防重与并发锁**：按 `(open_id, date)` 检查全分页线上记录及同批次内部重复；同缘由重复需 `--allow-duplicate`，同日追加不同缘由需 `--allow-same-day`；正式写入在共享目录原子占用计划摘要和编号，其他进程读到旧表快照或重复计划时会停止。

## 3. 执行步骤

> 以下 `<skill_dir>` 指本 `SKILL.md` 所在的技能包目录。

1. **环境检查（首次运行或报错时）**：
   ```sh
   python3 "<skill_dir>/scripts/employee_penalty.py" doctor
   ```
   确认 `ok: true`、`config_exists: true`、`has_default_issuer: true` 且 `missing_scopes` 为空。若新员工不在本地花名册中，可先运行 `sync-roster --dry-run` 预览（若存在同名员工冲突会直接中止并提示人工按 `open_id` 消歧）。

2. **预检并生成不可变确认计划（不写入）**：
   - 单条预检：
     ```sh
     python3 "<skill_dir>/scripts/employee_penalty.py" prepare \
       --employee "张三" --reason "卫生没打扫干净" --amount 10 --date 2026-12-07
     ```
   - 批量预检：
     ```sh
     python3 "<skill_dir>/scripts/employee_penalty.py" prepare \
       --items-json '[{"employee":"张三","reason":"卫生没打扫干净","amount":10},{"employee":"李四","reason":"卫生没打扫干净","amount":10}]'
     ```
   - 将输出整理为清晰确认表展示给用户（明确标出同日重复/同日追加提示），记录返回的 `plan_file`，等待用户确认。

3. **按冻结计划写入飞书并按精确 ID 回读核验**：
   用户确认后执行：
   ```sh
   python3 "<skill_dir>/scripts/employee_penalty.py" add \
     --plan-file "<第2步返回的plan_file>" --apply
   ```
   - 新增记录使用文本字段「扣款编号」，从 `0001` 顺序分配。各登记电脑共用占号目录，正式编号以写入回执为准。历史空号保留，满 `9999` 时停止。收到编号时使用 `list --number 0001` 精确查询，再按返回的记录 ID 预览和更新状态。
   - 脚本持互斥锁复检最新全量记录后写入，并仅使用创建响应返回的精确 `record_id` 调用 `+record-get` 逐字段回读核验（绝不把旧记录误认成新记录），提交前保存本地回执，取得返回 ID 后立即更新同一回执，再查询表和看板。
   - 若回读未全部通过（退出码 `3`，`state: "submitted_unverified"`），**严禁重跑 `add`**，应根据 `receipt_file` 中的 `record_id` 稍后用 `list` 或 `+record-get` 核对。

4. **通过 `ego-browser` 截取浅色模式看板整页（受限临时目录）**：
   - 使用 `ego-browser nodejs` 打开上一步返回的 `kanban_url`（确保为浅色模式、无额外筛选或隐藏列，等待看板 `<canvas>` 渲染稳定约 6–8 秒；若复用已有页面须先 `reload()`）。
   - 用 `page.cdp("Page.captureScreenshot", { format: "png" })` 保存整页 PNG 到仓外受限临时目录（权限 `0700`，避免保留其他员工卡片），随后关闭 Agent 新建的页面。

5. **按人裁切独立卡片 PNG 并逐张视觉核验后交付**：
   将第 3 步的 `targets` 传给 `crop-cards`：
   ```sh
   python3 "<skill_dir>/scripts/employee_penalty.py" crop-cards \
     --screenshot "<受限临时目录/kanban_full.png>" \
     --targets-json '<第3步返回的targets数组>'
   ```
   - 裁切器先按 `record_id` 查线上原记录，本地 OCR 分别核对栏头和卡内姓名、日期、金额、缘由。同样内容能匹配多条时，目标编号也须在卡片内清晰可见。识别失败时先调整显示或重截。核验成功后才写入目标 PNG。
   - 裁切器会自动校验可见列数与配置一致、阻断首屏底部截断的残卡，并在同部门多人时自动无缝拼接顶部部门栏头，输出带 `record_id` 的独立 PNG。
   - **交付前必做视觉核验**：用 `read_file` 逐张核对图片上的 **部门栏头、日期、姓名、金额、扣款缘由** 是否与第 3 步写入回执 100% 一致且完整无截断；确认无误后清理临时整页全图，再向用户返回个人卡片图。若发现错位或残卡，立即中止交付并滚动/调整视图后重截。

6. **按口述更新罚款状态（`未扣款` → `已扣款`）**：
   - 先预览匹配记录（不加 `--apply` 不修改）：
     ```sh
     python3 "<skill_dir>/scripts/employee_penalty.py" update-status \
       --employee "张三" --date 2026-12-07 --status "已扣款"
     ```
   - 向用户展示命中的记录明细（含 `record_id`、日期、金额、缘由、当前状态），确认后使用精确 `--record-id` 执行更新（多条须额外加 `--allow-batch`）：
     ```sh
     python3 "<skill_dir>/scripts/employee_penalty.py" update-status \
       --record-id <rec_id> --from-status "未扣款" --status "已扣款" --apply
     ```

## 4. 验收与异常恢复

- **完成标准**：
  1. `add --apply` 返回退出码 `0`、`state: "verified"` 且每条记录逐字段 `verified: true`；
  2. 每位被扣款员工均有独立 PNG 卡片图，经视觉核验 5 要素与写入回执一致，无残缺、无他人卡片残留，且临时全图已清理。
- **中断恢复**：
  - 若写入已提交（含 `submitted_unverified`）或截图失败，**严禁重跑 `add --apply`**；读取 `receipt_file` 或执行 `list --date <YYYY-MM-DD>` 核对线上记录与看板位置，仅重跑第 4–5 步截图与裁切。

- 若出现共享占号冲突或 `submission_unknown`，先在原登记机的 receipts 目录按编号和计划摘要找回执，核对飞书记录与管理员操作日志。已创建的仅恢复回读或截图；单凭一次查询未命中不能释放占号。管理员确认从未创建并排除在途请求后，方可经授权处理遗留占号，再重新预检。
