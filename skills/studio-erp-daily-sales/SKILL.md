---
name: studio-erp-daily-sales
description: 通过浏览器（ego-browser）操作影楼 ERP「财务管理 → 日报表」，仅读取收入表「业绩归属」与「收款」两栏（排除负数收款，多人业绩平均分），按单日或指定日期统计各人当日总业绩并幂等写入按月汇总的 Markdown 报表文档。
metadata:
  version: "26.12.9"
  status: active
  title: ERP 门市日业绩月度汇总
---

# ERP 门市日业绩月度汇总

## 1. 用途与交付

- **适用场景**：查询当天或任意指定历史日期（也支持整月/多日批量补查）的 ERP 日报表，仅统计「收入表」内每个人的当日总业绩，并按月份沉淀在同一个 Markdown 文档中，自动生成本月累计总汇总与每日明细。
- **必要输入**：
  - 目标日期（默认今天；可指定单日如 `2026-12-02` 或多个日期列表）。
  - 外部配置（ERP 基址、分店 ID 与名称、目标报表文件 `report_file` 或输出目录 `output_dir`、合单分摊规则），见 [references/config.example.json](references/config.example.json)。
- **交付产物**：
  - 支持两种输出模式（以外部配置为准）：
    - **单文件汇总模式（推荐）**：配置 `report_file`（如知识库内的 `门市日业绩统计.md`）后，所有月份汇总在同一篇 Markdown 文档中，并自动保留文档页首已有 YAML frontmatter（如 `version`、`implementation`、`feishu_url`）。
    - **按月分文件模式**：未配置 `report_file` 时，按月输出到 `<output_dir>/YYYY-MM.md`（例如 `2026-12.md`）。
  - 排序与版式：月份及月内每日明细均按**日期倒序**排列（最新日期置顶）；每月包含**本月门市累计汇总**与**每日门市业绩明细**（顶部写清日期，下方列出各人当日总业绩与当日合计）。
  - 同一天重复查询时幂等覆盖更新该日记录并重算月度累计，绝不重复堆砌。

## 2. 环境、配置与边界

- **支持平台**：`macOS` 搭配 `ego-browser` 已实机验证；Windows 尚未实测。
- **外部配置**：本机配置统一存放在仓库外 `~/Documents/ChatGPT/StudioData/config/studio-erp-daily-sales.json`（可通过 `--config` 或环境变量 `STUDIO_DATA_DIR` 指定），严禁将内网 ERP 地址或密码写入技能包。
- **业绩统计口径（确定性脚本执行）**：
  - 数据来源：**仅读取** ERP `财务管理 → 日报表`（`/General/Report/DayReport.aspx`）中的「收入表」，不读取也不混合今日下单、礼服、后期、支出或底部其他统计表。
  - 表头强校验：自动跳过首行 `收入表` 标题横幅与表尾 `合计/小计` 汇总行，强制要求表头同时存在「**业绩归属**」与「**收款**」两列（当日 0 笔空表除外）；缺失任一列即报错中止，绝不静默回退到「门市」列或固定列下标。
  - 归属字段：取「**业绩归属**」栏；若一行有 2 人、3 人或多人（以逗号/顿号/斜杠分隔），默认 `co_owner_mode: "split"` 将该笔收款**平均分**给每个人（使用 `Decimal` 精确计算，分不尽的 `0.01` 元尾差补在第一位，确保分摊之和等于该笔收款）。
  - 金额字段：按完整格式解析「**收款**」栏。正数计入业绩，零金额可显示为 0，负数收款整笔跳过，无论括号内写「退款」还是原收款渠道。退款由门店单独核算。异常非金额文本立即报错。
  - **飞书结果推送（可选）**：当外部配置启用 `feishu_notify.enabled: true`（并配置了 `user_ids` / `chat_ids`，兼容单值 `user_id` / `chat_id`）时，更新完报表后自动经 `lark-cli im +messages-send` 将当日业绩与本月累计汇总推送至指定多位成员私聊或飞书群（每位接收方独立按内容哈希生成 `idempotency-key` 防止重复刷屏）。
- **操作授权与只读边界**：对 ERP 仅做只读查询，**严禁**点击「批量审核」「发送短信日报表」等任何有副作用的按钮；遇到登录页或会话过期时，调用 `task.handOff()` 交由用户手动登录。飞书推送仅在外部配置显式开启 `feishu_notify.enabled: true` 或用户明确要求发送时执行，严禁在批量补录历史数据时逐日刷屏（脚本批量录入时默认仅推送最新一天，也可传 `--no-notify` 静默补录）。

## 3. 执行步骤

1. **读取外部配置**：
   ```sh
   python3 scripts/update_monthly_report.py config
   ```
   若 `erp_base_url` 为空，提示用户在外部配置文件中补齐后继续。

2. **通过 `ego-browser` 抓取目标日期的 ERP 收入表**：
   - 先遵循 `ego-browser` 技能规范（未读过指南时先执行 `ego-browser skill`）。
   - 打开 `<erp_base_url>/General/Report/DayReport.aspx`：
     - 若被重定向到登录页（包含 `input[name="txtUserName"]` / `btnLogin`），立即调用 `await task.handOff()` 请用户手动登录，登录后再接管继续。
   - 使用同源 `page.fetch("/General/Report/DayReportView.aspx?date=YYYY-MM-DD&shopid=<shop_id>", { timeout: 45000 })` 逐日拉取页面 HTML（批量多日时在外层 Node.js 逐日循环并写断点，避免单次 `page.evaluate()` 超时），再在 `page.evaluate()` 中用 `DOMParser` 解析：
     - **防旧缓存校验**：提取首张表的标题文本作为 `header_text`（含中文日期如 `2026年12月02日`），必须与目标日期一致。
     - **仅提取收入表**：定位首行包含 `收入表` 的 `<table>`，将其每一行 `<tr>` 的单元格文本提取为二维数组 `rows`（若页面当日无 `收入表` 或提示无数据，`rows` 传 `[]`）。
     - 通过 `node:fs/promises` 与 `node:os` 将单日对象或多日数组写入系统临时目录（如 `path.join(os.tmpdir(), "erp-day.json")`），JSON 契约如下：
       ```json
       {
         "date": "2026-12-02",
         "header_text": "日报表 2026年12月02日 旗舰店",
         "shop_name": "旗舰店",
         "rows": [
           ["收入表"],
           ["", "预约单号", "客户", "门市", "拍照类型", "业绩归属", "总未缴", "收款", "总款", "类型", "审核", "打单人", "说明"],
           ["", "38973", "张三", "乐乐", "百日", "米米,乐乐", "179", "1501.0[充值]", "1680.0", "套系", "", "", ""]
         ]
       }
       ```
   - 所有日期抓完后，按 `ego-browser` 规范在独立收尾脚本中调用 `await task.finish({ keep: [] })` 关闭任务空间。

3. **运行确定性汇总脚本更新 Markdown 汇总报表**：
   ```sh
   python3 scripts/update_monthly_report.py record --input-json "<临时JSON绝对路径>"
   ```
   - 如需临时覆盖输出位置，可附加 `--report-file "<目标单文件.md>"`（单文件多月汇总）或 `--output-dir "<目标目录>"`（按月分文件）。
  - 旧口径已归档的日期需用原始收入表重新执行 `record --no-notify`，脚本会更新指定日并重算所在月累计。
   - 若外部配置已开启 `feishu_notify.enabled: true`，`record` 落盘后会自动把当日与本月累计结果发送到飞书；批量补查不想发消息时附加 `--no-notify`，单独重发或预览可运行：
     ```sh
     python3 scripts/update_monthly_report.py notify --date 2026-12-06 --dry-run
     python3 scripts/update_monthly_report.py notify --date 2026-12-06
     ```
   - 仅查看已归档报表时可直接运行：
     ```sh
     python3 scripts/update_monthly_report.py show --date 2026-12-02
     python3 scripts/update_monthly_report.py show --month 2026-12
     python3 scripts/update_monthly_report.py show
     ```

## 4. 验收与异常恢复

- **完成标准**：
  1. 页面标题日期与目标查询日期 100% 匹配（脚本自动强校验，不匹配即拒绝写入）。
  2. 默认按「业绩归属」人数分摊正数收款，所有人业绩之和严格等于收入表当日正数收款之和。负数收款不进入已统计笔数。
  3. 目标汇总报表（单文件 `report_file` 或按月 `YYYY-MM.md`）经同目录临时文件原子替换落盘；若既有非空报表的底部 JSON 缺失或损坏，脚本立即报错中止，绝不静默清空历史记录。
- **中断恢复**：
  - 批量补查多日时若单日请求超时或会话过期，保留已落盘日期；重新登录后仅补抓剩余日期即可（脚本先全量校验再原子写入，按日期幂等覆盖，不会重复累计）。
