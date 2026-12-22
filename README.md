# studio-skills

干净、轻量的自建 AI 技能仓库（V2）。采用**代码与数据彻底分家**架构：本仓库只保存纯技能逻辑与测试，所有模型、配置和运行数据统一放在仓库外的 `StudioData/`。

## 技能目录

| Skill (英文 ID) | 中文名称 | 版本 | 状态 | 用途说明 |
|---|---|---|---|---|
| [studio-feishu-wiki-sync](skills/studio-feishu-wiki-sync/SKILL.md) | 飞书知识库同步 | 26.11.5 | active | 按口令双向同步本地 Markdown 与飞书知识库（含链接互转与回读核验） |
| [studio-photo-folder-match](skills/studio-photo-folder-match/SKILL.md) | 照片文件夹查找 | 26.11.3 | active | 根据选片表/摄影表匹配客人底片目录，支持精确姓名断点安全复制 |
| [studio-photo-selection](skills/studio-photo-selection/SKILL.md) | 照片优选 | 26.11.7 | active | 按张数与构图挑选好照片，支持全员眼神放大复核、近似去重与儿童打卡构成 |
| [studio-jianying-bts-editor](skills/studio-jianying-bts-editor/SKILL.md) | 剪映花絮模板自动制作 | 26.11.11 | active | 按已有剪映母版或收藏模板批量替换照片、导出 1080p 30fps 短视频并清理副本 |
| [studio-checkin-video](skills/studio-checkin-video/SKILL.md) | 选片短视频打卡流程 | 26.11.29 | active | 从 ERP 选片表到底片提取、选片、剪映制片、原 NAS 回存、年度总表与副本清理全流程 |
| [studio-audio-notes](skills/studio-audio-notes/SKILL.md) | 录音整理助手 | 26.12.2 | active | 原始音视频命名与归档，客户选片沟通、会议及培训录音转写与摘要 |
| [studio-capture-one-raw-convert](skills/studio-capture-one-raw-convert/SKILL.md) | 飞思 AI 转档 | 26.11.28 | active | 经 AppleScript 对客人 RAW 逐张调色温色调、人物与环境分区曝光、套默认润饰并导出原尺寸 100 质量 JPG |
| [studio-erp-daily-sales](skills/studio-erp-daily-sales/SKILL.md) | ERP 门市日业绩月度汇总 | 26.12.9 | active | 通过浏览器查 ERP 日报表收入表，累计正数收款（多人平均分），按月汇总输出 Markdown 并支持飞书推送 |
| [studio-erp-tech-erxiao](skills/studio-erp-tech-erxiao/SKILL.md) | ERP 技术部二销日业绩月度汇总 | 26.12.3 | active | 通过浏览器查 ERP 日报表「选片后期」收款并关联订单流程确认，按摄影部（含引导师）与化妆部独立统计月度汇总并支持飞书推送 |
| [studio-feishu-message-check](skills/studio-feishu-message-check/SKILL.md) | 飞书消息检查 | 26.12.4 | active | 只读检查飞书群聊与私聊消息（日报提交核对、付款/打卡/卫生截图下载压缩与关键词搜索） |
| [studio-daily-ops-audit](skills/studio-daily-ops-audit/SKILL.md) | 门店每日巡检与汇报 | 26.12.6 | active | 基于飞书消息检查、ERP 选片表与 NAS 目录校验执行门店 4 项每日巡检（卫生 5 区/日报/选片录音/门市三项），支持飞书定向私聊推送 |
| [studio-local-cleanup](skills/studio-local-cleanup/SKILL.md) | 米乐摄影局部清理 | 26.12.12 | active | 承接飞思转档全尺寸 JPG，执行色彩无损的背景污点/非接触穿帮局部清理、PhotoCraft 多图层复核包直出与赛马评测 |
| [studio-sample-publishing](skills/studio-sample-publishing/SKILL.md) | 摄影主题样片上架 | 26.12.11 | active | 标准归档、四位主题编号、缩图加 Logo、欢景云上传归类和封面核验 |
| [studio-employee-penalty](skills/studio-employee-penalty/SKILL.md) | 员工扣款登记与卡片出图 | 26.12.6 | active | 写入飞书多维表格「02员工扣款表」（四位顺序编号、防重、改状态），并用浏览器按人裁切看板独立卡片截图 |
| [studio-refund-registration](skills/studio-refund-registration/SKILL.md) | 客服退款登记 | 26.12.3 | active | 读取飞书「04退款提成冲回表」实时表头，校验金额、查重、确认后登记，并支持只读核对超时结果 |

## 目录结构（代码仓 vs 数据目录）

```text
~/Documents/ChatGPT/
├── studio-skills/          # 【本仓库 · 传 GitHub】纯代码与文档，体积 < 1 MB
│   ├── AGENTS.md           # 智能助手唯一规范入口
│   ├── README.md           # 技能清单与操作指南
│   ├── CHANGELOG.md        # 仓库级里程碑记录
│   ├── scripts/install.py  # 技能安装与备份脚本
│   ├── templates/          # 新技能模板与外部配置示例
│   ├── tests/              # 仓库级自动测试
│   └── skills/             # 各独立技能包（各自含 SKILL.md、scripts/、tests/、CHANGELOG.md）
│
└── StudioData/             # 【本机数据 · 不进 Git / 不进 iCloud】大文件与私有配置
    ├── config/             # 各技能本机配置（账号、群名、路径、环境变量名）
    ├── models/             # 本地大模型与专用推理环境
    ├── references/         # 门店词表、转档参考样片库等静态参考
    └── outputs/            # 运行产物、日志与试跑临时文件
```

## 安装与更新

新建和维护自建技能时统一使用本仓库的 `skills/`，每个技能一个 `studio-*` 目录。新建技能后，在仓库根目录运行一次以下命令，同时为 Codex 和 Zcode 建立软链接。已有的同名目录会先备份。

```sh
python3 scripts/install.py --both --apply
```

`--both` 使用 Codex 的技能目录（默认为 `~/.codex/skills`）和 `~/.zcode/skills`。省略 `--apply` 可预览，加 `--skill studio-技能名` 可只接入指定技能。

默认预览变更，加 `--apply` 才实际安装，原有同名技能会自动备份到目标同级的 `skill-backups/`，并保留已有符号链接：

```sh
# 预览全部技能安装计划
python3 scripts/install.py

# 实际安装全部技能（默认安装到 ~/.codex/skills）
python3 scripts/install.py --apply

# 只安装某一个刚审核完的技能（统一只装到 ~/.codex/skills，Antigravity 通过 skills.json 共用，不重复装到 ~/.gemini/config/skills）
python3 scripts/install.py --skill studio-feishu-wiki-sync --apply
```

多机同步与现场排障流程：

- **日常获取更新（其他电脑或同事只读使用）**：拉取后立即安装，确保本机运行副本与仓库版本一致：

  ```sh
  git pull --ff-only && python3 scripts/install.py --apply
  ```

- **现场排障修改（任意机器均可迭代，严禁直接改 `~/.codex/skills` 安装副本）**：
  1. `git pull --ff-only` 先对齐远端最新代码；
  2. 在本仓库 `skills/` 内修改、递增 `version` 并跑通测试；
  3. `python3 scripts/install.py --apply` 安装到本机实测跑通业务；
  4. 确认彻底修复后执行 `git commit` 与 `git push` 回传 GitHub。

## 从旧仓迁入技能的四步标准动作

每次挑 1 个技能，对助手说“把旧仓的 `<技能名>` 审核整理后迁入 `studio-skills`”，按以下四步闭环：

1. **规范命名与剥离数据**：所有自建技能英文 ID 统一以 `studio-` 开头（旧仓未带前缀的技能迁入时统一补齐，并同步更新关联调用名）；把包内残留的本机路径、配置移到 `../StudioData/config/`，代码里统一通过参数或环境变量读取。
2. **精简文档结构**：对照 `templates/skill/SKILL.md` 理顺说明，标清支持平台与真实已验证边界，版本从新起点或延续原版标清，建立包内 `CHANGELOG.md`。
3. **跑通验证**：补齐或运行该技能测试及仓库 `python3 -m unittest discover -s tests -p 'test_*.py'`。
4. **登记入库**：更新本页「技能目录」表格与仓库 `CHANGELOG.md`，检查 `git status` 无任何敏感文件后提交。
