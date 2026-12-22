# studio-photo-selection 更新记录

## 26.12.1（2026-12-18）

- 打卡订单合格照片只有 22–24 张时按实际数量保留，选 22 张上片。

## 26.11.7（2026-11-24 · 清洗迁入 studio-skills 新仓）

- 迁入 `studio-skills` V2 仓库，清理包内冗余的 `README.md`、失效的上古项目指纹 `source-manifest.json`、4 份单次 `release-*.md` 及重复的 `model-policy.md`。
- 按新仓四段式模板精炼 `SKILL.md`，完整保留儿童打卡 25/22 张构成约束、全员眼神放大复查、近似组去重、反馈替换及 Ollama 可选接入规则；默认任务输出收敛至仓库外 `StudioData/outputs/`。

## 26.11.6 及以前（旧仓历史摘要）

- 完成 28 项选片安全与 Ollama 协议单元测试；通过 155 张真实客片选 10 张及眼神反馈替换验收，启用为 `active` 人工监督选片技能。
