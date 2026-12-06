# 米乐摄影局部清理自动化工程规格书（mile-local-cleanup V0.2）

- **技能 ID**：`studio-local-cleanup`（内部工程代号：`mile-local-cleanup V0.2`，Python 包名：`mile_cleanup`）
- **业务定位**：承接飞思（Capture One，`studio-capture-one-raw-convert`）RAW 转档导出的全尺寸 JPG，处于**转档之后、人像磨皮与风格调色之前**的确定性局部净片工序。
- **职责边界**：仅负责「背景孤立小污点自动无损净片」与「高危穿帮识别并打包交接 Photoshop 人工复核」；**明确不做磨皮、不做液化、不做调色、不做扩图、不做整图或大面积生成式填充**。
- **核心设计哲学**：数据底座先行、色彩安全壳兜底、多工具插件化、动态路由派单、多引擎赛马对比。

---

## 1. 技术栈与运行环境

| 层级 | 选型与版本要求 | 说明 |
|---|---|---|
| 语言运行时 | Python `3.11+` | 启用完整现代类型注解与 `StrEnum` |
| 数据契约与配置校验 | `pydantic >= 2.7`、`PyYAML >= 6.0` | 所有配置、检测框、路由决策、评测账本均经 Pydantic V2 强校验 |
| 全尺寸色彩安全读写 | `Pillow >= 10.3`（可选 `pyvips` 扩展） | 唯一允许读写全尺寸源图与成片 JPG 的组件，保留完整 ICC / EXIF |
| 局部图像算子与形态学 | `opencv-python-headless >= 4.9`、`numpy >= 1.26` | 仅用于内存数组级形态学膨胀、欧氏距离变换（EDT）、DoG/中值残差、拉普拉斯方差、局部泊松/Telea 修复 |
| 异步/同步 HTTP 通信 | `httpx >= 0.27` | 调用 3090 本地推理端点（vLLM/SGLang、BiRefNet、LaMa、ComfyUI）及经授权的 OpenAI 兼容云端视觉端点 |
| 自动化测试 | `pytest >= 8.2` | 覆盖色彩字节一致性、几何转正、零变动校验、动态路由与端到端闭环 |

> **环境隔离约定**：遵循总仓「代码与数据分家」原则，Python 虚拟环境统一建立在仓库外 `~/Documents/ChatGPT/StudioData/models/studio-local-cleanup/.venv/`，严禁将 `.venv`、二进制样片或真实内网配置写入 Git 仓库。

---

## 2. 目录架构（代码仓 vs 外部 StudioData 数据底座）

```text
skills/studio-local-cleanup/                  # 【代码仓内 · 纯代码与脱敏模板】
├── AGENTS.md                                 # 6 条不可违背的项目常驻开发红线
├── SPEC.md                                   # 本工程规格书
├── SKILL.md                                  # 标准 YAML frontmatter 技能调度入口
├── CHANGELOG.md                              # 技能版本演进记录
├── pyproject.toml                            # Python 3.11+ 标准包配置（src 布局）
├── config/
│   ├── engines.yaml                          # 多引擎端点与隐私安全锁默认模板（脱敏占位主机名）
│   └── routes.yaml                           # 主体保护距、白名单、纹理阈值与分级路由策略模板
├── src/
│   └── mile_cleanup/
│       ├── __init__.py
│       ├── cli.py                            # 统一命令行入口（run / ingest-labels / benchmark）
│       ├── schemas.py                        # Pydantic V2 全链路数据契约
│       ├── core/
│       │   ├── io_color.py                   # 色彩安全壳、转正重置 Orientation=1、Crop & Stitch、环形噪点回填、零变动断言
│       │   ├── mask_builder.py               # 主体分割合并、50px 膨胀保护区、欧氏距离场、软羽化编辑蒙版与环形采样带
│       │   ├── router.py                     # 四态状态机与白名单分级动态路由器
│       │   ├── pipeline.py                   # 单图与批次流水线编排器
│       │   └── evaluator.py                  # 赛马评测指标引擎与单文件静态 HTML 可视化看板生成器
│       ├── plugins/
│       │   ├── base.py                       # 抽象基类（Segmenter / Detector / Verifier / Repairer / Handoff）与云端隐私门禁
│       │   ├── segmenters/                   # 3090 BiRefNet、3090 ComfyUI 分割适配器
│       │   ├── detectors/                    # OpenAI 兼容 VLM 整图扫描器、本地 OpenCV DoG/中值残差初筛器 + VLM 裁块二分类器
│       │   ├── repairers/                    # 本地 OpenCV SeamlessClone/Telea 修复器、3090 LaMa API、3090 ComfyUI LaMa 修复器
│       │   └── handoff/                      # Photoshop 辅助复核包生成器（导引蒙版层 PNG + 元数据 JSON + 预览图）
│       └── tools/
│           └── ingest_ps_labels.py           # PS 三色透明标注层解析、坐标入库与 256x256 正反例图自动裁切工具
└── tests/
    ├── test_io_color.py                      # 色彩安全壳、Display P3 ICC、Orientation=6 转正与零变动单元测试
    ├── test_router.py                        # 动态路由白名单、保护区边界、拉普拉斯阈值与四态异常单元测试
    └── test_pipeline_e2e.py                  # 端到端全链路与赛马评测回归测试

~/Documents/ChatGPT/StudioData/               # 【仓库外本机环境与私有配置 · 不进 Git】
├── config/studio-local-cleanup/
│   ├── engines.local.yaml                    # 本机真实 3090 局域网端点与 NAS 共享参考库 SMB 地址覆盖
│   └── routes.local.yaml                     # 可选门店自定义路由阈值覆盖
├── models/studio-local-cleanup/
│   └── .venv/                                # Python 3.11+ 独立运行环境
└── outputs/studio-local-cleanup/
    ├── runs/<batch_id>/                      # 生产批次输出（delivered/、review_packs/、manifest.jsonl）
    └── benchmarks/<benchmark_id>/            # 赛马评测产物（metrics.json、benchmark_report.html）

/Volumes/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库/  # 【门店 NAS 唯一正式共享样本库】
├── raw/                                      # 飞思转档全尺寸源 JPG
├── ps_annotated/                             # 修图师 PS 三色标注导出层 PNG（或带标注图层导出图）
├── ground_truth.jsonl                        # 结构化真值坐标账本
└── few_shot_bank/                            # 256x256 自动裁切正反例图库（green_spot / red_hazard / blue_hard_neg）
```

---

## 3. 核心协同架构与五步流水线

```mermaid
flowchart TD
    A["输入：飞思转档全尺寸 JPG"] --> B["色彩安全壳 io_color.py<br/>读取原始 ICC/EXIF → EXIF 物理转正 → 强制重置 Orientation=1"]
    B --> C["步骤 1：主体禁修区构建<br/>3090 BiRefNet / ComfyUI 分割人物+主道具 → 向外膨胀 50px 硬禁修区"]
    B --> D1["步骤 2A：语义大穿帮扫描<br/>OpenAI 兼容 VLM（1280px, temp=0, 注入 few-shot）<br/>检出成人手/灯架/夹子/胶带/服装污渍/道具破损"]
    B --> D2["步骤 2B：背景小污点双级感知<br/>本地 OpenCV DoG/中值残差毫秒初筛 → 面积 > 400px² 裁块交 VLM 二分类确认"]
    C --> E["步骤 3：分级动态路由 router.py"]
    D1 --> E
    D2 --> E
    E -- "任一环节超时/报错/JSON 非法" --> S_ERR["终态 error<br/>阻断降级，记录错误明细"]
    E -- "零有效瑕疵" --> S_CLEAN["终态 clean<br/>shutil.copy2 原文件字节直通"]
    E -- "命中强制 review 类 / 距保护区 <= 50px / >150px / 拉普拉斯 > 35.0" --> S_REV["终态 review<br/>生成 PS 辅助复核包"]
    E -- "background_spot 且距保护区 > 50px 且拉普拉斯 <= 35.0" --> F{"最大边尺寸分级"}
    F -- "<= 20px" --> R1["本地 OpenCV 修复插件<br/>ROI 局部 seamlessClone / Telea"]
    F -- "20px - 150px" --> R2["3090 LaMa / ComfyUI LaMa 插件<br/>ROI 局部修复 + 环形背景原生高频噪点回填"]
    R1 --> G["Crop & Stitch 回贴与安全门禁<br/>np.array_equal 校验编辑蒙版外 100% 零变动"]
    R2 --> G
    G -- "校验通过" --> S_REP["终态 repaired<br/>Pillow 导出 quality=96, subsampling=0 + 原 ICC/EXIF(Orientation=1)"]
    G -- "校验失败" --> S_ERR
```

### 3.1 主体禁修区（Hard Protected Zone）

- 调用配置的 `segmenter` 插件（支持 3090 `BiRefNet` 服务或 3090 `ComfyUI` 分割工作流）提取画面中的**人物主体与核心主道具**二值掩码 `subject_mask`。
- 在 `mask_builder.py` 中对 `subject_mask` 使用精确欧氏距离变换（EDT）向外膨胀 `subject_protect_expand_px = 50` 像素，生成硬性禁修区 `protected_zone_mask`。
- **绝对禁令**：任何自动修复算子的编辑蒙版（含羽化过渡边缘）与 `protected_zone_mask` 的交集必须严格为 `0`。

### 3.2 双轨感知体系（Dual-Track Perception）

1. **语义大穿帮轨道（Global VLM Scanner）**：
   - 覆盖类别：`adult_hand`（成人扶护手/助理入镜）、`light_stand`（灯架/柔光箱脚）、`clip`（背景夹/大力夹）、`tape`（地贴/胶带标记）、`clothing_stain`（服装污渍/穿帮线头）、`prop_damage`（道具破损/掉漆）、`shadow_intrusion`（穿帮杂物投射阴影）。
   - 统一通过 OpenAI 兼容视觉适配器调用，无缝支持**3090 本地 `Qwen3-VL-8B-Instruct`**（默认生产通道）与**阿里云百炼 `qwen3-vl-plus`**（须显式解锁 `allow_cloud_upload: true`）。
   - 输入图像在内存中长边等比缩放至 `1280px`（不落盘污染原图），锁定 `temperature=0.0`，支持从样本库 `few_shot_bank/` 动态注入正反例参考图，返回归一化 `[0, 1000]` 坐标并在本地精确映射回转正后全尺寸像素坐标。
2. **背景小污点轨道（Local CV + VLM Patch Verifier）**：
   - **一级毫秒初筛**：在排除主体后的背景区域运行本地 OpenCV 差分高斯（DoG）与局部中值滤波残差检测，提取孤立暗斑/脏点连通域。
   - **二级语义复核**：对于连通域面积 `area_px > 400` 的疑似候选点，裁切局部上下文块交给 VLM 复核器做二分类确认（区分真实 `background_spot` 脏点与背景道具正常纹理/设计圆点等负样本），有效压制蓝框误杀率。

### 3.3 分级动态路由与高频噪点回填（Dynamic Router & Grain Restore）

- **自动修准入白名单（全部条件须同时满足，缺一不可）**：
  1. 类别严格属于 `auto_repair_whitelist`（默认仅 `["background_spot"]`）；
  2. 未触碰人物、主道具或主体自然投影（`touches_subject_or_shadow == false`），且瑕疵及羽化编辑蒙版完全落在向外膨胀 50px 的主体硬性禁修区（`protected_zone_mask`）之外（即距原始主体边界 `> 50px`，支持通过 `min_margin_outside_protected_zone_px` 叠加额外余量）；
  3. 瑕疵外围纯净背景环带的灰度拉普拉斯方差（`local_bg_laplacian_var`）`<= 35.0`（保证处于纯色背景纸、柔焦墙面等低频平滑区域）；
  4. 瑕疵外接矩形最大边 `max(width, height) <= 150px`，且属于孤立污点。
- **按尺寸双档派单**：
  - **`max_side <= 20px`**：派单给 `small_spot_repairer`（默认本地 OpenCV 泊松融合 `cv2.seamlessClone` 或 `cv2.inpaint(..., INPAINT_TELEA)`），零网络开销毫秒级消除传感器灰尘与背景纸微小黑点。
  - **`20px < max_side <= 150px`**：派单给 `medium_spot_repairer`（默认 3090 `LaMa` HTTP API 或 3090 `ComfyUI` LaMa 工作流），并在修复块上叠加**局部环形背景高频噪点回填（Ring High-Frequency Grain Injection）**——提取修复蒙版外围原生背景环带的高频传感器颗粒残差，按软掩码注入 LaMa 修复区，彻底消除神经网络修复常见的“塑料平滑糊块感”。
- **强制人工复核兜底（`review`）**：
  - 凡是不满足上述任一准入条件的情况——包括**任何成人手（`adult_hand`）、灯架、夹子、胶带、服装污渍、道具破损、触碰主体或投影、最大边 `> 150px`、背景拉普拉斯方差 `> 35.0`**——一律路由至 `review`，调用 `handoff` 插件输出 Photoshop 辅助复核包（包含全尺寸原图引用、分层彩色导引蒙版 PNG、瑕疵清单 `review_manifest.json`）。

---

## 4. 配置文件规范（`config/engines.yaml` 与 `config/routes.yaml`）

### 4.1 `config/engines.yaml` 架构职责

- **全局隐私安全锁**：
  - `privacy.allow_cloud_upload: false`（默认严禁向云端发送任何图像切片或整图缩略图）
  - `privacy.allow_cloud_fallback: false`（默认严禁在本地 3090 引擎异常时自动降级调用云端引擎）
- **插件注册表**：
  - `segmenters`：`birefnet_3090`（3090 本地 BiRefNet 分割端点）、`comfyui_seg_3090`（3090 ComfyUI 分割工作流端点）
  - `detectors`：`vlm_qwen3_local_3090`（3090 本地 `Qwen3-VL-8B-Instruct` OpenAI 兼容端点，`max_edge=1280, temperature=0.0`）、`vlm_bailian_qwen3_plus`（阿里云百炼 `qwen3-vl-plus`，标记 `is_cloud: true`，仅读环境变量 `DASHSCOPE_API_KEY`）、`cv_spot_screener`（本地 DoG + 中值残差初筛器，`vlm_verify_min_area_px: 400`）
  - `repairers`：`opencv_local`（本地泊松/Telea 修复）、`lama_3090`（3090 本地 LaMa API）、`comfyui_lama_3090`（3090 本地 ComfyUI LaMa 工作流）
  - `handoff`：`ps_review_pack`（Photoshop 辅助复核包生成器）
- **激活组合 Profile**：支持定义 `default_local`、`comfyui_local`、`hybrid_cloud_eval` 等命名 Profile，方便日常生产与赛马评测一键切换。

### 4.2 `config/routes.yaml` 架构职责

- `protection.subject_expand_px: 50`（主体分割掩码向外欧氏膨胀 50px 硬禁修像素）
- `protection.min_margin_outside_protected_zone_px: 0.0`（硬禁修区外附加净余量像素，默认 0 即完全落在 50px 保护区外）
- `auto_repair.whitelist_categories: ["background_spot"]`
- `auto_repair.max_bg_laplacian_var: 35.0`
- `auto_repair.small_spot_max_side_px: 20`
- `auto_repair.medium_spot_max_side_px: 150`
- `auto_repair.small_repairer_slot: "small_repairer"`
- `auto_repair.medium_repairer_slot: "medium_repairer"`
- `auto_repair.enable_medium_grain_restore: true`
- `review_policy.force_review_categories: ["adult_hand", "light_stand", "clip", "tape", "clothing_stain", "prop_damage", "shadow_intrusion"]`
- `review_policy.preclean_spots_before_review: false`

---

## 5. 米乐瑕疵样本库建库规范（PS 三色透明标注解析）

修图师在 Photoshop 中对原图新建透明图层绘制纯色标注（导出纯透明标注层 PNG 或成对标注图）：

| 标注颜色（sRGB 十六进制） | 通道判定容差建议 | 样本语义定义 | 自动入库动作 |
|---|---|---|---|
| **纯绿 `#00FF00`** | `G >= 240, R <= 15, B <= 15` | **可自动修背景孤立污点**（传感器灰尘、纯色背景纸黑点/小脏印） | 提取连通域外接框与中心点写入 `ground_truth.jsonl`，并在原图裁切 `256x256` 正例块存入 `few_shot_bank/green_spot/` |
| **纯红 `#FF0000`** | `R >= 240, G <= 15, B <= 15` | **高危人工复核穿帮**（成人手、灯架、夹子、胶带、碰主体、服装/道具问题） | 提取连通域外接框写入 `ground_truth.jsonl`（预期动作 `review`），裁切 `256x256`（超框等比带上下文）正例块存入 `few_shot_bank/red_hazard/` |
| **纯蓝 `#0000FF`** | `B >= 240, R <= 15, G <= 15` | **防误杀困难负样本**（纽扣、发饰、背景正常波点设计、眼神光、道具钉扣等绝不可修元素） | 提取保护框写入 `ground_truth.jsonl`（预期动作 `ignore`），裁切 `256x256` 负例块存入 `few_shot_bank/blue_hard_neg/` |

---

## 6. 赛马评测场（`benchmark` 模式）指标与红线门禁

在同一批 `ground_truth.jsonl` 标准样本库上，按多组引擎组合 Profile 执行评测并汇总输出单文件自包含静态看板 `benchmark_report.html`（内联 CSS/SVG/缩略图对比，无外部 CDN 依赖）：

1. **红框高危穿帮检出能力**：以预测框与红框真值的 `IoU >= 0.4` 统计 `Precision`、`Recall` 与 `F1`（重点考核漏检率，高危穿帮不得漏放为 `clean`）。
2. **绿框小污点命中率**：以预测污点区域或中心点落入绿框中心点外扩 `10px` 邻域计算命中率（`Hit Rate @ 10px`）。
3. **蓝框误杀率（一票否决红线）**：任何蓝框负样本被路由为 `repaired`（甚至被编辑蒙版擦碰）的比例，**必须严格 `< 1.0%`**，超过即在看板标红判定该引擎组合不准上线。
4. **工程安全硬指标（必须 100%）**：
   - **蒙版外零变动率**：`100.0%`
   - **ICC Profile 字节保留率 & Orientation 防二次旋转合格率**：`100.0%`
5. **效率与成本核算**：分项统计分割、初筛、VLM 扫描/复核、局部修复的 P50 / P95 耗时（ms），并根据 Token 用量或本地 GPU 机时单价估算每百张客片处理成本。

---

## 7. 里程碑演进路线图

- **里程碑 1（当前阶段）**：项目骨架、配置模板、Pydantic V2 契约、插件抽象基类、色彩安全壳 `io_color.py`（ICC/EXIF、Orientation=1、Crop & Stitch、环形噪点回填、零变动断言）、主体保护与距离场 `mask_builder.py`、四态分级路由器 `router.py` 及完备单元测试。
- **里程碑 2**：PS 三色透明标注解析建库工具 `ingest_ps_labels.py` + 本地 OpenCV 初筛器与本地 OpenCV 泊松/Telea 修复插件 + PS 辅助复核包插件。
- **里程碑 3**：3090 本地与云端多引擎插件适配（OpenAI 兼容 VLM 适配器含 few-shot 注入、BiRefNet、LaMa API、ComfyUI 工作流适配器）+ 端到端 `pipeline.py` 与 CLI。
- **里程碑 4**：多引擎赛马评测场 `evaluator.py`、单文件静态 HTML 对比看板生成与真实客片样本集验收上线。
