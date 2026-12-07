---
name: studio-local-cleanup
description: 承接飞思（Capture One）RAW 转档后的全尺寸 JPG，在磨皮调色前执行色彩无损的背景孤立污点与非接触背景穿帮局部自动清理、贴身穿帮直出 PhotoCraft 多图层复核包（.pcraft/.psd）、三色样本入库与多引擎赛马对比评测。
metadata:
  version: "26.12.12"
  status: active
  title: 米乐摄影局部清理
---

# 米乐摄影局部清理（mile-local-cleanup V0.2）

## 1. 用途与交付

- **适用场景**：位于门店出片流水线的「[studio-capture-one-raw-convert](../studio-capture-one-raw-convert/SKILL.md) 飞思转档全尺寸 JPG 之后 → 人像磨皮液化与风格调色之前」。专门解决传感器灰尘、纯色背景纸孤立小脏点的无损自动化净片，以及儿童拍摄中常见的成人扶护手、灯架、大力夹、地贴胶带、服装污渍、道具破损等穿帮问题的自动筛查与 Photoshop 辅助复核交接。
- **明确不做的事**：**绝不做磨皮、液化、调色、扩图或任何整图/大面积生成式填充**。
- **必要输入**：
  - 待清理的飞思转档全尺寸 JPG 目录或单张路径；
  - 配置文件（默认读取包内脱敏模板 [config/engines.yaml](config/engines.yaml) 与 [config/routes.yaml](config/routes.yaml)，生产环境叠加外部 `$STUDIO_DATA_DIR/config/studio-local-cleanup/engines.local.yaml`）。
- **交付产物**（默认输出至仓库外 `~/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup/`）：
  - `clean` 图：原文件字节级直通复制（MD5 100% 不变）；
  - `repaired` 图：仅局部 ROI 修复并回填原生背景颗粒的全尺寸 JPG（锁定 `quality=96, subsampling=0`，完整保留原图 `icc_profile` 与 `exif` 且 `Orientation=1`，编辑蒙版外像素 100% 零变动）；
  - `review` 复核包：针对贴身成人手或复杂纹理区域，通过 `photocraft-cli` 无头直出双击即开的四层 **PhotoCraft 复核文档**（`<photo_id>_review.pcraft` 与 `<photo_id>_review.psd`，含底图原片、带纯白蒙版的 `AI_预修候选层`、空白 `AI_人工局部清理层` 及顶层 `AI_红框穿帮定位参考层`，同时附 `red_box_preview.jpg`、`hazard_alpha_selection.png` 与 `review_manifest.json`）；
  - 批次状态账本 `manifest.jsonl`（逐张记录 `clean / repaired / review / error` 四态、耗时与审计轨迹）或赛马对比看板 `benchmark_report.html`。

## 2. 环境、配置与边界

- **支持平台**：面向 macOS 与 Windows 双平台纯 Python 架构（已在 macOS 实测验证，Windows 待验证，状态为 `active`）。
- **外部数据目录（严格遵循代码与数据分家）**：
  - 运行虚拟环境：`~/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/`（Python `3.11+`）
  - 本机端点与 NAS 地址配置：`~/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml`（登记真实 3090 端点及门店 NAS 参考库 SMB 地址；API Key 仅通过环境变量读取，不落盘）
  - **正式局部修复参考样本库（NAS 唯一主库）**：`/Volumes/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库`（含 `raw/`、`ps_annotated/`、`ground_truth.jsonl`、`few_shot_bank/`；运行时强制校验该挂载目录可读，未挂载时先按 `engines.local.yaml` 中的 `dataset_smb_url` 挂载，严禁静默回退本地空目录）
  - 批次与评测输出：`~/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup/`
- **核心工程红线**（完整细则必读包内 [AGENTS.md](AGENTS.md) 与 [SPEC.md](SPEC.md)）：
  1. **色彩与画质绝对保真**：严禁 `cv2.imread / cv2.imwrite` 读写全尺寸成片；转正后强制重置 `Orientation=1`；修复导出锁定 `quality=96, subsampling=0`；`clean` 原文件直通复制。
  2. **Crop & Stitch 与零变动铁律**：修复插件仅接触局部 ROI 裁块；写盘前强制校验编辑蒙版外像素 `np.array_equal` 100% 一致。
  3. **四态严格闭环**：超时、HTTP 报错、模型失败、JSON 解析异常一律记为 `error`，严禁降级伪装为 `clean`。
  4. **隐私与云端锁**：默认 `allow_cloud_upload: false` 且 `allow_cloud_fallback: false`；未经用户明确授权解锁前严禁外发任何客片数据至云端 API，3090 本地失败时严禁静默回退云端。

## 3. 执行步骤

### 3.1 日常批次局部清理与单张重跑（`prod` / `rerun` 模式）

1. **核对配置与隐私锁**：确认 `engines.local.yaml` 中激活的本地 3090 Profile 可达；若用户要求临时使用云端视觉模型（如百炼 `qwen3-vl-plus`），须先经用户明确授权客片外发后才允许显式开启云端开关。
2. **执行生产批次流水线（`prod`）**：
   ```sh
   "$HOME/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/bin/python" -m mile_cleanup.cli prod \
     --input-dir "<飞思转档JPG目录>" \
     --output-dir "$HOME/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup/runs/<批次号>" \
     --engines-override "$HOME/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml" \
     --profile default_local
   ```
3. **分流核验与按 `photo_id` 历史归档重跑（`rerun`）**：
   - 检查输出的 `batch_summary.json` 与 `manifest.jsonl` 四态计数：`clean` 与 `repaired`（位于 `delivered/`）直接进入下游磨皮调色工序；`review` 清单连同 `review_packs/<photo_id>/` 交修图师在 Photoshop 中按透明三色导引层快速处理。
   - 若需针对特定 `photo_id` 或全部 `error` 项重跑（自动将旧版成片、复核包与 `record.json` 归档至 `history/<photo_id>/vNNN_<timestamp>/`）：
     ```sh
     "$HOME/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/bin/python" -m mile_cleanup.cli rerun \
       --batch-dir "$HOME/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup/runs/<批次号>" \
       --photo-id "<PHOTO_ID>" \
       --engines-override "$HOME/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml"
     ```

### 3.2 修图师 PS 三色标注样本入库（`ingest-dataset` 模式）

当修图师在 NAS 共享参考库新增三色标注图（`.png` 或 `.psd`：`#00FF00` 可自动修污点、`#FF0000` 高危人工穿帮、`#0000FF` 防误杀负样本）时：

```sh
"$HOME/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/bin/python" -m mile_cleanup.cli ingest-dataset \
  --engines-override "$HOME/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml"
```

自动提取连通域坐标更新 `ground_truth.jsonl`，并裁切 `256x256` 正反例切片归入 `few_shot_bank/`。

### 3.3 多引擎赛马对比评测（`benchmark` 模式）

在切换新视觉模型、调整 `routes.yaml` 阈值或上线新修复工作流前，必须在 NAS 标准样本库上运行赛马对比（读取 [config/benchmark_profiles.yaml](config/benchmark_profiles.yaml)）：

```sh
"$HOME/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/bin/python" -m mile_cleanup.cli benchmark \
  --engines-override "$HOME/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml" \
  --benchmark-config "skills/studio-local-cleanup/config/benchmark_profiles.yaml" \
  --output-dir "$HOME/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup/benchmarks/<评测号>"
```

## 4. 验收与异常恢复

- **完成标准**：
  - 批次账本总张数守恒：`total == clean + repaired + review + error`；
  - `clean` 图像与源图哈希 100% 相同；`repaired` 图像 `icc_profile` 字节 100% 保留、`Orientation == 1`、编辑蒙版外 `np.array_equal == True`；
  - 赛马模式下蓝框负样本误杀率严格 `< 1.0%`。
- **中断恢复**：`manifest.jsonl` 记录每张图片的输入哈希与终态；中断重跑时默认跳过已完成且输出校验完整的 `clean / repaired / review` 项，仅重跑未完成项与 `error` 项，绝不覆盖原始转档输入文件。
