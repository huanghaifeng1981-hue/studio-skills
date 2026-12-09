---
name: studio-erp-tech-erxiao
description: 通过浏览器（ego-browser）操作影楼 ERP「财务管理 → 日报表」精确筛选「选片后期」收款，再逐单读取订单详情页「流程确认」中的摄影与引导化妆师（按有效选片轮次自动匹配多次拍摄记录，引导师归入摄影部，摄影部与化妆部独立统计，缺任一部门签名不计业绩），按日与按月幂等汇总写入 Markdown 文档并支持飞书推送。
metadata:
  version: "26.12.3"
  status: active
  title: ERP 技术部二销日业绩月度汇总
---

# ERP 技术部二销日业绩月度汇总

## 1. 用途与交付

- **适用场景**：查询当天或任意指定历史日期（也支持整月/多日批量补查）的 ERP 日报表，提取技术部（摄影部 + 化妆部）的二销日业绩，并按月份沉淀在同一个 Markdown 文档中，自动生成本月两部门累计汇总与每日明细。
- **必要输入**：
  - 目标日期（默认今天；可指定单日如 `2026-12-06` 或多个日期列表）。
  - 外部配置（ERP 基址、分店 ID 与名称、目标报表文件 `report_file` 或输出目录 `output_dir`、引导师名单 `guide_names`、同部门多人分摊方式 `co_owner_mode`、飞书推送配置），见 [references/config.example.json](references/config.example.json)。
- **交付产物**：
  - 支持两种输出模式（以外部配置为准）：
    - **单文件汇总模式（推荐）**：配置 `report_file`（如知识库内的 `04摄影技术与品控/技术部二销日业绩统计.md`）后，所有月份汇总在同一篇 Markdown 文档中，并自动保留文档页首已有 YAML frontmatter（如 `version`、`implementation`、`feishu_url`）。
    - **按月分文件模式**：未配置 `report_file` 时，按月输出到 `<output_dir>/YYYY-MM.md`（默认根目录随 `STUDIO_DATA_DIR` 解析）。
  - 排序与版式：月份及月内每日明细均按**日期倒序**排列（最新日期置顶）；每月分别展示**本月摄影部累计汇总**（含摄影师与引导师）、**本月化妆部累计汇总**以及**每日技术部二销明细**。
  - 同一天重复查询时在文件互斥锁内幂等覆盖更新该日记录并重算月度累计，绝不重复堆砌或并发丢天。

## 2. 环境、配置与统计口径

- **支持平台**：`macOS` 搭配 `ego-browser` 已实机验证；Windows 尚未实测。
- **外部配置**：本机配置统一存放在仓库外 `~/Documents/ChatGPT/StudioData/config/studio-erp-tech-erxiao.json`（可通过 `--config` 或环境变量 `STUDIO_DATA_DIR` 指定；显式传入不存在的 `--config` 时立即报错中止），严禁将内网 ERP 地址或账号信息写入技能包。
- **技术部二销统计口径（确定性脚本执行）**：
  - **数据来源**：仅读取 ERP `财务管理 → 日报表`（`/General/Report/DayReportView.aspx?date=YYYY-MM-DD&shopid=<shop_id>`）的「收入表」，**严格筛选「类型」精确等于 `选片后期` 的行**（`套系` 及混合类型均不计入；`type` 缺失或为空直接报错）；二销金额取「**收款**」栏数值（支持正数与负金额退款冲减）。
  - **人员定位**：通过该行预约单号的 `openWin(<order_id>)` 拉取订单详情页 `/General/Order/OrderInfo.aspx?orderid=<order_id>`，严格解析「**流程确认**」中已确认的角色节点：
    - `摄影` 节点一律归入**摄影部**（`摄影助理` 等非摄影节点不识别）。
    - `引导化妆师` / `引导` / `引导师` / `化妆` / `化妆师` 节点中，角色为 `引导`/`引导师` 或姓名命中外部配置 `guide_names`（默认含引导师 `小七`）者归入**摄影部**；其余归入**化妆部**。
  - **多次拍摄套餐匹配规则**：
    - 先将同一自然日内或中间无新拍摄介入的重复「选片」点击合并为有效选片轮次。
    - 若目标收款日当天存在有效选片轮次，以上界为当日选片最晚时间、下界为上一次有效选片最晚时间，严格排除前序已完结轮次及当日选片后下午新开拍的下一轮。
    - 若目标收款日当天无选片事件，优先匹配最近一次有效选片之后的新拍摄；若无新拍摄（如次日/跨年补尾款），自动回退匹配最近一次有效选片轮次。
  - **跨部门独立统计 & 同部门整数分商余分摊**：
    - **跨部门**：摄影部与化妆部独立统计，同一笔有效二销收款在摄影部与化妆部各自按全额计入。
    - **同部门多人**：默认 `co_owner_mode: "split"` 按整数分商余法在同部门内均分（统一恢复符号，个人金额不反号、最多相差 `0.01` 元、合计严格等于原金额）；也可在外部配置改为 `"full"`（同部门各自全额计入）。
  - **缺任一部门签名整笔不计业绩**：若订单显示「该项目流程还未确认！」或本轮缺少摄影部/化妆部任一方签名确认，视作未完整签名确认，**整笔不计入两部门任何人的个人业绩**，仅保留原始选片后期总收款供对账，并在**当日明细备注**中记录单号、金额与缺签原因（飞书推送正文不带出缺签单号）。
  - **飞书结果推送（可选）**：当外部配置启用 `feishu_notify.enabled: true` 时，落盘后自动经 `lark-cli im +messages-send` 逐目标推送当日两部门业绩与本月累计汇总。单个接收方失败或超时不会中断其余目标，脚本会完整输出各目标的 `sent` / `failed` / `unknown_timeout` 状态与 `idempotency_key`，明确提示报表已落盘，后续可对未成功目标通过 `notify --user-id <id> --idempotency-key <key>` 定向续发。
- **只读与安全边界**：对 ERP 仅做只读查询，**严禁**点击「批量审核」「发送短信」「确认选片」等任何有副作用的按钮；遇登录页立即 `await task.handOff()` 交由用户手动登录。批量补录历史数据时默认仅推送最新一天，静默补录请加 `--no-notify`。

## 3. 执行步骤

1. **读取外部配置**：
   ```sh
   python3 scripts/update_tech_erxiao_report.py config
   ```
   若 `erp_base_url` 为空，提示用户在外部配置文件中补齐后继续。

2. **通过 `ego-browser` 抓取目标日期的「选片后期」记录及各单「流程确认」**：
   - 先遵循 `ego-browser` 技能规范（未读过指南时先执行 `ego-browser skill`）。
   - 打开 `<erp_base_url>/General/Report/DayReport.aspx`：
     - 若出现登录页（包含 `input[name="txtUserName"]` / `btnLogin`），立即调用 `await task.handOff()` 请用户手动登录，登录后再接管继续。
   - 逐日调用同源 `page.fetch("/General/Report/DayReportView.aspx?date=YYYY-MM-DD&shopid=<shop_id>", { timeout: 45000 })` 拉取日报表 HTML：
     - **防 `trim()` 污染提示**：老 ERP 页面重写了 `String.prototype.trim`，在 `page.evaluate()` 中清洗单元格文本时请使用 `.replace(/[\s\u00a0\u3000]+/g, " ").replace(/^ +| +$/g, "")`，不要依赖页面内的 `.trim()`。
     - **区分无记录与抓取失败**：仅当 HTTP 状态正常、页面已成功返回目标日期的 `header_text` 且确认收入表无 `选片后期` 行时，才传 `"orders": []`；若请求超时、返回登录页或订单详情页抓取失败，**必须中止报错**，严禁将抓取失败当成空记录或未确认流程落盘。
     - 定位首行包含 `收入表` 的 `<table>`，通过表头定位「预约单号」「收款」「类型」列，精确筛选「类型」等于 `选片后期` 的行，并从预约单号 `<a>` 的 `onclick="openWin(<order_id>)"` 提取 `order_id`（不采集客户姓名等无关隐私字段）。
     - 对每条选片后期记录，调用同源 `page.fetch("/General/Order/OrderInfo.aspx?orderid=<order_id>", { timeout: 30000 })` 提取「流程确认」板块文本作为 `flow_text`（同一 `order_id` 在同一轮抓取中可内存缓存去重）。
   - 将单日对象或多日数组写入系统临时目录（如 `path.join(os.tmpdir(), "erp-tech-erxiao.json")`），JSON 契约如下：
     ```json
     {
       "date": "2026-12-06",
       "header_text": "日报表 2026年12月06日 示例分店",
       "shop_name": "示例分店",
       "orders": [
         {
           "order_no": "T1001",
           "order_id": "90001",
           "amount": "300.0[微信/支付宝]",
           "type": "选片后期",
           "flow_text": "摄影：2026/11/16 20:54:44[摄影A]-->引导化妆师：2026/11/16 23:20:51[化妆A]-->选片：2026/12/6 13:44:29[选片A]"
         }
       ]
     }
     ```
   - 抓取结束后，调用 `await task.finish({ keep: [] })` 关闭任务空间。

3. **运行确定性汇总脚本更新 Markdown 汇总报表**：
   ```sh
   python3 scripts/update_tech_erxiao_report.py record --input-json "<临时JSON绝对路径>"
   ```
   - 批量补录不发飞书时加 `--no-notify`；预览飞书推送内容加 `--dry-run` 或单独运行：
     ```sh
     python3 scripts/update_tech_erxiao_report.py notify --date 2026-12-07 --dry-run
     python3 scripts/update_tech_erxiao_report.py notify --date 2026-12-07
     ```
   - 若部分接收方推送失败或超时，可按 stderr 报告的 `idempotency_key` 定向续发单个目标：
     ```sh
     python3 scripts/update_tech_erxiao_report.py notify --date 2026-12-07 --user-id "<失败目标open_id>" --idempotency-key "<原idempotency_key>"
     ```
   - 查看已归档报表：
     ```sh
     python3 scripts/update_tech_erxiao_report.py show --date 2026-12-06
     python3 scripts/update_tech_erxiao_report.py show --month 2026-12
     python3 scripts/update_tech_erxiao_report.py show
     ```

## 4. 验收与异常恢复

- **完成标准**：
  1. 页面标题日期与目标查询日期 100% 匹配（脚本强校验，不匹配或缺失即拒绝写入）。
  2. 每笔精确类型为 `选片后期` 的收款均按有效选片轮次匹配摄影部与化妆部；缺任一部门签名整笔不计入个人业绩且在当日明细备注可追溯。
  3. 目标报表在互斥文件锁内经同目录临时文件原子替换落盘；若既有非空报表底部 JSON 缺失、损坏或与正文历史记录冲突，脚本立即报错中止，绝不静默清空历史记录。
- **中断恢复**：
  - 批量补查多日时若遇网络超时或会话过期，保留已落盘日期；重新登录后仅补抓剩余日期即可，按日期幂等覆盖，不会重复累计。
