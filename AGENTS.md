# studio-skills · 智能助手指令入口

本文件是智能助手在本仓库开发、审核与维护技能时的唯一系统指令入口。技能清单与日常操作命令见 [README.md](README.md)。

## 1. 代码与数据彻底分家（核心铁律）

- **本仓库只放纯代码与规则**：仅包含 `SKILL.md`、确定性脚本、配置示例（无真实值）和轻量自动测试，整仓体积保持在 MB 级。
- **数据统一放仓库外**：本机配置、密钥、本地大模型、门店词表、参考样片及运行产物统一存放在 `~/Documents/ChatGPT/StudioData/`（Windows 为 `%USERPROFILE%\Documents\ChatGPT\StudioData\`，跨机器可通过参数 `--config` 或环境变量 `STUDIO_DATA_DIR` 指定），严禁在本仓库内新建 `local/`、`outputs/`、`work/` 等数据目录。

## 2. 技能包结构与版本规范

- **命名与路径**：本仓库开发的所有技能 ID 统一以 `studio-` 为前缀（例如 `studio-photo-selection`），便于在助手技能列表中一眼区分自建技能与第三方技能。路径位于 `skills/studio-<name>/`，仅使用小写英文、数字和短横线，目录名须与 `SKILL.md` 的 `name` 字段完全一致。从 [技能模板](templates/skill/SKILL.md) 起步。
- **版本号与状态**：在 `SKILL.md` 的 `metadata` 中维护：
  - `version`：`两位年.月.当月序号`（如 `26.11.1`，换月从 1 起，各技能独立计数）。
  - `status`：新迁入或试运行标 `draft`；经真实样本验收且用户明确批准后标 `active`。
- **更新联动**：技能内容发生实质变化时，递增其 `version`，在 `skills/<skill-id>/CHANGELOG.md` 记录变更，并同步更新根目录 [README.md](README.md) 表格；根目录 [CHANGELOG.md](CHANGELOG.md) 仅记录技能迁入、启用等仓库级里程碑。
- **独立分发**：安装后的技能包须自包含运行所需的规则与包内相对路径脚本，不依赖回头读取本仓库根目录文档。

## 3. 模型、脚本与隐私边界

- **确定性优先**：金额对账、数量统计、哈希校验、文件搬运等可精确计算的操作一律交给确定性脚本；需要视觉审阅、语义提炼等判断时才调用模型。
- **模型解耦**：按所需能力（文本、视觉、结构化输出）声明要求，不硬编码锁死单一厂商或本地端口。优先使用用户指定或外部配置文件（见 [模型配置示例](templates/model-config.example.json)），密钥只从环境变量或系统钥匙串读取。
- **数据安全**：本地素材切换到云端模型前须确认已获外发授权；报错时保留断点如实报告，绝不静默回退到未授权服务或盲目重复有副作用的操作（如重复发微信、重复导出覆盖）。

## 4. 跨平台与协作纪律

- **双平台目标**：通用逻辑兼顾 macOS 与 Windows；依赖专用软件或系统接口（如 AppleScript、Capture One、剪映界面控制）时，在 `SKILL.md` 明确标注当前已验证平台与未覆盖边界，未实测不宣称兼容。
- **多机可修、只改仓内**：维护者可在任意电脑排障迭代，固定遵循「`git pull --ff-only` → 在本仓库内修改并递增 `version`、跑通测试 → `python3 scripts/install.py --apply` 安装到本机实测 → 确认无误后 `git commit` 与 `git push`」，严禁直接修改 `~/.codex/skills` 等安装目录副本；纯使用者的电脑仅执行 `git pull --ff-only && python3 scripts/install.py --apply` 只读更新。
- **授权克制**：明确任务范围内连续执行；涉及对外发送、覆盖业务原件、删除或范围不明时，先向用户确认。

## 5. 跨项目协同（工具共用，数据各回各家）

- **工具集中造**：无论是门店业务还是个人生活所需的通用技能，统一在本仓库开发并只安装至 `~/.codex/skills`（Codex 与 Antigravity 通过 `~/.gemini/config/skills.json` 全局共用，严禁重复安装到 `~/.gemini/config/skills`），运行模型与大文件统一放 `~/Documents/ChatGPT/StudioData/`。
- **数据分开存**：公司制度与业务资料在 iCloud 云盘的 `米乐运营管理` 维护；个人学习、生活与私密思考在 iCloud 云盘的 `我的知识库` 维护（两套 iCloud 知识库均不混放 `.git` 代码仓，私人库内容未经明确指令严禁同步至门店飞书）。需要核对业务或个人归档口径时，分别查阅对应工作区的 `AGENTS.md`。
