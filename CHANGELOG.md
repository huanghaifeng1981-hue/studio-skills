# 仓库里程碑记录

> 本文件仅记录仓库架构变更及各技能迁入、正式启用（`active`）等重要节点；各技能内部的日常细节迭代记录在 `skills/<skill-id>/CHANGELOG.md`。

## 2026-12-09 · 新增并正式启用 ERP 技术部二销日业绩月度汇总技能

- **`studio-erp-tech-erxiao@26.12.3`（`active`）**：新增技术部（摄影部含引导师 + 化妆部）二销日业绩月度汇总技能，通过 `ego-browser` 只读抓取 ERP 日报表精确「选片后期」收款并关联订单「流程确认」节点，按有效选片轮次匹配多次拍摄套餐，支持跨部门独立统计、整数分商余分摊、缺任一部门签名不计业绩、文件锁保护原子落盘及飞书逐目标推送；完成 12 月真实数据与飞书端到端验收并获批准正式启用。

## 2026-12-07 · 正式启用米乐摄影局部清理与摄影主题样片上架技能

- **`studio-local-cleanup@26.12.12`（`active`）**：完成局部无损清理、3090 ComfyUI 节点对齐、PhotoCraft 四层复核包及棚拍背景纸精修模块，经用户批准正式启用。
- **`studio-sample-publishing@26.12.10`（`active`）**：完成标准归档、排他预留编号、PhotoCraft 加标与欢景云上架核验流程，经用户批准正式启用。

## 2026-12-07 · 正式启用员工扣款登记与卡片出图技能

- **`studio-employee-penalty@26.12.6`（`active`）**：完成共享占号、创建回执和本地卡片身份核验修复，经真实样本验收与用户批准启用。

## 2026-12-07 · 正式启用客服退款登记技能

- **`studio-refund-registration@26.12.3`（`active`）**：完成真实退款测试记录登记与回读、修订版表头和查重权限的只读核验，经用户批准正式启用。

## 2026-12-07 · 新增客服退款登记技能（draft）

- **`studio-refund-registration@26.12.1`（`draft`）**：收录飞书多维表格「04退款提成冲回表」的实时表头读取、退款数据预检、查重和确认后登记流程。

## 2026-12-07 · 新增员工扣款登记与卡片出图技能（draft）

- **`studio-employee-penalty@26.12.4`（`draft`，初始草案自 `26.12.1` 起）**：新增飞书多维表格「02员工扣款表」登记与看板单人卡片出图技能，基于 `lark-cli base` 实现确认载荷绑定、全量分页防重、精确 ID 回读核验与状态更新，并结合 `ego-browser` 与零依赖纯 Python PNG 裁切器按人输出独立卡片 PNG。

## 2026-12-06 · 新增门店每日巡检技能并与飞书消息检查一并正式启用

- **`studio-daily-ops-audit@26.12.5`（`active`）**：基于 `studio-feishu-message-check` 新增影棚每日 4 项综合巡检与汇报技能（日进群 5 区卫生图、工作日报在岗核对与助理/运营豁免、ERP 排控选片表直连与 NAS 选片录音匹配、门市三项汇报），完成真实样本端到端验收与边界加固后正式启用。
- **`studio-feishu-message-check@26.12.4`（`active`）**：完成真实飞书群拉取、省流图片压缩及白盒安全审查验收，经用户批准由 `draft` 正式启用为 `active`。

## 2026-12-05 · 新增摄影主题样片上架技能（draft）

- **`studio-sample-publishing@26.12.1`**：收录样片归档至欢景云上架的操作流程。

## 2026-12-05 · 新增米乐摄影局部清理技能规格底座（draft）

- **`studio-local-cleanup@26.12.1`（`draft`）**：新建承接飞思转档全尺寸 JPG 的局部净片技能文档底座（内部代号 `mile-local-cleanup V0.2`），确立色彩/ICC/EXIF 安全壳、Crop & Stitch 蒙版外零变动、四态状态机、云端隐私锁、多工具热插拔与赛马对比架构，数据样本库统一外置至 `StudioData/`。

## 2026-12-04 · 新增飞书消息检查技能（draft）

- **`studio-feishu-message-check@26.12.3`（`draft`）**：新增基于本机 `lark-cli im` 的只读飞书消息巡检技能，支持按日期拉取群聊与私聊消息（含话题楼中楼回复）、精确核对应交/漏交名单、幂等下载并压缩截图交由对话模型识字审阅，以及跨会话关键词搜索。

## 2026-12-03 · 录音整理助手正式启用（全仓 8 个技能全部 active）

- **`studio-audio-notes@26.12.2`（`active`）**：完成客户沟通、会议/培训转写摘要及门市周会原声自动归档实测验收，经用户批准由 `draft` 正式启用为 `active`。

## 2026-12-02 · 新增并正式启用 ERP 门市日业绩月度汇总技能

- **`studio-erp-daily-sales@26.12.5`（`active`）**：新增通过 `ego-browser` 查询小精灵 ERP「财务管理 → 日报表」，仅读取收入表「业绩归属 + 收款」两栏（多人业绩平均分），幂等生成由「本月门市累计汇总」与「每日门市业绩明细」组成的按月 Markdown 报表；完成真实日期端到端抓取验收与白盒防错/防丢安全加固后正式启用。

## 2026-11-27 · 飞思 AI 转档技能完成十一轮审计与实机验收正式启用

- **`studio-capture-one-raw-convert@26.11.28`（`active`）**：完成十一轮高强度白盒安全/崩溃一致性审计（51 项包内自动化回归测试 + 7 项仓库级测试）与 macOS Capture One Pro 16.9 真实客片端到端试跑验收（含 NAS 正式参考库联动、`Studio_Default_Retouch` 自动人像润饰+锐化、AI 面部蒙版分层调参、`--overwrite-own` 无损重导与 `handoff.jsonl` 账本对平），经用户确认正式启用。

## 2026-11-24 · 完成全部 7 个核心 `studio-*` 技能清洗入库

- **外部大体积资产归位**：将 4.1 GB 本地模型、词表、局域网 Ollama 配置及米乐转档参考样片库统一移至仓库外 `StudioData/`，实现代码仓零数据负担。
- **逐一清洗并迁入剩余 5 个技能**：
  - `studio-photo-selection@26.11.7`（`active`）：清理失效的上古项目指纹锁与重复说明，保留 28 项测试与眼神复核/儿童构成规则。
  - `studio-jianying-bts-editor@26.11.9`（原 `jianying-bts-editor`，`active`）：补齐 `studio-` 前缀，彻底铲除失效的上古跨目录 Python 僵尸脚本，保留 7 个 `.mjs` 界面状态机与 6 份测试。
  - `studio-checkin-video@26.11.28`（`active`）：更新下游技能 `studio-*` 新引用名，工作目录收敛至 `StudioData/outputs/`，补齐 `day_queue.py` 单元测试与故障速查卡。
  - `studio-audio-notes@26.11.16`（`draft`）：清理 `customer-audio-notes` 旧路径残留，对齐 `StudioData/` 模型与词表位置，新增纠错日志测试。
  - `studio-capture-one-raw-convert@26.11.14`（`draft`）：关联 `StudioData/` 参考样片库配置，新增 `preview-metrics.py` 亮度分位单元测试。

## 2026-11-24 · 迁入照片文件夹查找技能

- 审核清洗并迁入第 2 个技能 `studio-photo-folder-match@26.11.3`（原 `photo-folder-match`，`active`）：补齐 `studio-` 前缀，剥离私人 NAS 地址至外部 `StudioData/config/`，修复脚本 UTF-8 跨平台读写与正斜杠相对路径，并补齐自动化单元测试。

## 2026-11-24 · 迁入飞书知识库同步技能

- 审核清洗并迁入第 1 个技能 `studio-feishu-wiki-sync@26.11.5`（`active`）：串联包内 `lark-cli` 参考手册、移除旧文件命名假设、补齐本地相对链接与 `feishu_url` 双向转换及回读验收规则。

## 2026-11-24 · 初始化干净新仓架构

- 建立 `studio-skills` 极简代码仓与仓库外 `StudioData/` 本机数据目录，实现代码与大模型、样片、运行产物彻底分家。
- 确立单文件助手入口 `AGENTS.md`、四段式技能模板及支持单技能精准部署的 `scripts/install.py`。
