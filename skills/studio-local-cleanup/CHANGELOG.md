# studio-local-cleanup 变更记录

## 26.12.12 (2026-12-07) - active

- 经用户批准正式上线，状态由 `draft` 转为 `active`。

## 26.12.11 (2026-12-07) - draft

- 封装**棚拍纯色无缝背景纸整纸精修模块**（可选开启 `--backdrop-polish`，默认关闭不影响常规局部修图与外景照片）：
  - 新增 [backdrop_polish.py](src/mile_cleanup/core/backdrop_polish.py)：内置水平折痕阶跃识别（自动区分 3～14 灰阶纸折痕与强窗光边缘）、暗脊鞋印检测、3090 `Big-LaMa` 折痕/鞋印擦除、全程 `float32` 边缘保持匀光（带窗光边界保护与转 8-bit 前微颗粒抖动防色带）以及人物主体像素严格零改动锁定；
  - [pipeline.py](src/mile_cleanup/core/pipeline.py) 与 [cli.py](src/mile_cleanup/cli.py) 新增 `--backdrop-polish` 开关；[openai_vl.py](src/mile_cleanup/plugins/detectors/openai_vl.py) 同步补充背景纸鞋印与折痕排查提示词；
  - 新增 [test_backdrop_polish.py](tests/test_backdrop_polish.py) 验证主体零变动、折痕/鞋印消除与窗光边界保留。

## 26.12.10 (2026-12-07) - draft

- 对齐 `FLUX.1-Fill-dev`（FP8）官方 9 节点 ComfyUI API 工作流并扩展室内外全场景穿帮类别：
  - [comfyui_flux_fill.py](src/mile_cleanup/plugins/repairers/comfyui_flux_fill.py) 对齐 ComfyUI 内置 `UNETLoader` (`flux1-fill-dev-fp8.safetensors`) + `DifferentialDiffusion` + `DualCLIPLoader` + `VAELoader` + `FluxGuidance` + `InpaintModelConditioning` + `KSampler` + `VAEDecode`，内置 16 像素对齐缩放、蒙版外零改动强锁与环形原生噪点回填；
  - [schemas.py](src/mile_cleanup/schemas.py)、[routes.yaml](config/routes.yaml) 与 [openai_vl.py](src/mile_cleanup/plugins/detectors/openai_vl.py) 扩展全场景（室内棚拍/室外外景，儿童/成人/全家福）穿帮类别：新增 `passerby`（路人）、`vehicle`（电瓶车/车辆）、`outdoor_clutter`（室外垃圾桶/杂物），远离主体 50px 保护区可走 3090 `FLUX.1-Fill-dev` 自动消除，贴身或重叠穿帮严格进 PhotoCraft 四层复核包；
  - [engines.yaml](config/engines.yaml) 将 `hybrid_deepseek_3090_comfyui` 的 `generative_repairer` 切至 `comfyui_flux_fill_3090`。

## 26.12.9 (2026-12-07) - draft

- 完成 RTX 3090 ComfyUI 真机节点协议对齐与单卡混合实战配置：
  - [comfyui_seg.py](src/mile_cleanup/plugins/segmenters/comfyui_seg.py) 对齐 `ComfyUI-RMBG` 真实节点 `BiRefNetRMBG`（输出槽位 `2: MASK_IMAGE`），新增唯一上传文件名与 `/history` 执行失败提前报错检测；
  - [comfyui_inpaint.py](src/mile_cleanup/plugins/repairers/comfyui_inpaint.py) 对齐 `Acly/comfyui-inpaint-nodes` 真实节点 `INPAINT_LoadInpaintModel`（`big-lama.pt`）+ `INPAINT_InpaintWithModel`，上传 3 通道 RGB Mask 确保 `LoadImageMask(channel="red")` 兼容；
  - [engines.yaml](config/engines.yaml) 新增单卡 3090 推荐实战组合 `hybrid_deepseek_3090_comfyui`（3090 ComfyUI BiRefNet + DeepSeek VLM 穿帮检测/复核 + 本地 OpenCV 初筛 + 3090 ComfyUI Big-LaMa + PhotoCraft 复核包）。

## 26.12.8 (2026-12-06) - draft

- 将技能内所有 Photoshop 复核与标注交互全面替换为 **PhotoCraft（`photocraft-cli`）**：
  - 以 [photocraft_review_pack.py](src/mile_cleanup/plugins/handoff/photocraft_review_pack.py) 替换旧版 `.jsx` 交接插件：后台无头调用 `photocraft-cli run / convert` 直接拼出保留原图 Display P3 ICC 的四层 `<photo_id>_review.pcraft` 与 `<photo_id>_review.psd`（含自动纯白蒙版的 `AI_预修候选层`、空白 `AI_人工局部清理层` 与顶层 `AI_红框穿帮定位参考层`），修图师双击即开，彻底告别手动运行 `.jsx` 脚本；
  - [ingest_ps_labels.py](src/mile_cleanup/tools/ingest_ps_labels.py) 新增 `.pcraft` 原生三色标注层解析支持，并优先识别更直观的 `source_jpg/` 目录（向后兼容 `raw/`）。

## 26.12.7 (2026-12-06) - draft

- 新增受控局部创成式消除与 PS 预修候选层双档升级：
  - 新增 [comfyui_flux_fill.py](src/mile_cleanup/plugins/repairers/comfyui_flux_fill.py)（3090 ComfyUI FLUX-Fill/PowerPaint 局部消除）与 [cloud_inpaint_api.py](src/mile_cleanup/plugins/repairers/cloud_inpaint_api.py)（受隐私锁管控的云端 ROI 消除），均内置环形原生噪点回填；
  - 升级 [router.py](src/mile_cleanup/core/router.py) 与 [routes.yaml](config/routes.yaml)：完全脱离 50px 主体禁修区且不碰阴影的背景穿帮（`light_stand`/`clip`/`tape`/`adult_hand`，`<=600px`）可自动走 `REPAIR_GENERATIVE` 局部消除 + 蒙版融合交付；触碰主体或进 50px 保护区的贴身成人手仍严格锁定 `REVIEW`；
  - 升级 [pipeline.py](src/mile_cleanup/core/pipeline.py) 与 [ps_review_pack.py](src/mile_cleanup/plugins/handoff/ps_review_pack.py)：`REVIEW` 复核包自动附带全尺寸透明预修候选层 `ai_prepaint_layer.png`，`open_in_photoshop.jsx` 一键打开后自动置入 `AI_预修候选层` 供修图师秒审或加蒙版微调。

## 26.12.6 (2026-12-05) - draft

- 新增免 3090 过渡实测支持（`deepseek_mac_eval` Profile）：
  - 新增 [vlm_box_seg.py](src/mile_cleanup/plugins/segmenters/vlm_box_seg.py) 主体框保护分割器与 [opencv_poisson.py](src/mile_cleanup/plugins/repairers/opencv_poisson.py) 多尺度金字塔局部修复模式 `opencv_multiscale_local`；
  - 在 [openai_vl.py](src/mile_cleanup/plugins/detectors/openai_vl.py) 支持环境变量与 macOS 系统钥匙串（Keychain）双路读取 API Key，并在 [engines.yaml](config/engines.yaml) 注册 `deepseek-flash` 引擎族与 `deepseek_mac_eval` 组合。

## 26.12.5 (2026-12-05) - draft

- 完成**里程碑 3（Photoshop 辅助复核包与多工具赛马评测看板）**实现与浏览器视觉核验：
  - 升级 [ps_review_pack.py](src/mile_cleanup/plugins/handoff/ps_review_pack.py)：输出全尺寸原图拷贝、保留 ICC 的红框标注预览图 `red_box_preview.jpg`、透明导引层 `ps_guide_overlay.png`、穿帮灰度选区 `hazard_alpha_selection.png` 及兼容 ExtendScript ES3 的一键打开脚本 `open_in_photoshop.jsx`（自动置入锁定参考层、载入穿帮选区通道并新建空白精修层）；
  - 新增 [benchmark_profiles.yaml](config/benchmark_profiles.yaml)、[evaluator.py](src/mile_cleanup/core/evaluator.py) 与 `cli.py benchmark` 命令：分层统计红框 `IoU>=0.4` 精度召回、绿框 `@10px` 命中率、蓝框 `<1%` 误杀红线徽章、蒙版外零变动率、ICC 保留率、分项耗时与百张估算成本，输出内嵌 Base64 100% 原始像素放大对比与 `8×` 像素差值热力图的单文件静态 HTML 看板；
  - 新增 [generate_demo_benchmark.py](src/mile_cleanup/tools/generate_demo_benchmark.py) 与 [test_benchmark_and_handoff.py](tests/test_benchmark_and_handoff.py)，产出 `benchmark_demo.html` 并经真实浏览器渲染与交互验证，全仓 32 项 `pytest` 与 7 项仓库级测试全部通过。

## 26.12.4 (2026-12-05) - draft

- 完成**里程碑 2（三色样本库入库工具、多引擎插件与生产批处理管线）**实现与验证：
  - 新增 [ingest_ps_labels.py](src/mile_cleanup/tools/ingest_ps_labels.py)：支持 `.png` 与 `.psd` 三色透明/合并标注层解析，输出 `ground_truth.jsonl` 与 `256x256` `few_shot_bank/`；
  - 新增全套热插拔插件适配器（统一超时控制、有限重试边界与异常隔离）：[birefnet_api.py](src/mile_cleanup/plugins/segmenters/birefnet_api.py)、[comfyui_seg.py](src/mile_cleanup/plugins/segmenters/comfyui_seg.py)、[opencv_spot.py](src/mile_cleanup/plugins/detectors/opencv_spot.py)（细尺度 DoG + 1/8 下采样粗尺度背景基底）、[openai_vl.py](src/mile_cleanup/plugins/detectors/openai_vl.py)（兼容 3090 本地 Qwen3-VL 与百炼，内置云端隐私锁、`few_shot_bank` 拼接与 `400px²+` 居中反射裁块二分类复核）、[opencv_poisson.py](src/mile_cleanup/plugins/repairers/opencv_poisson.py)、[lama_api.py](src/mile_cleanup/plugins/repairers/lama_api.py)（含环形颗粒回填）、[comfyui_inpaint.py](src/mile_cleanup/plugins/repairers/comfyui_inpaint.py) 及 [ps_review_pack.py](src/mile_cleanup/plugins/handoff/ps_review_pack.py)；
  - 新增生产管线 [pipeline.py](src/mile_cleanup/core/pipeline.py) 与 CLI [cli.py](src/mile_cleanup/cli.py)（`ingest-dataset` / `prod` / `rerun`，支持按 `photo_id` 单张重跑并将旧产物归档至 `history/<photo_id>/vNNN_<ts>/`，输出 `batch_summary.json`）；
  - 新增本地 Mock HTTP 端到端测试 [test_pipeline_e2e.py](tests/test_pipeline_e2e.py)，全仓 30 项 `pytest` 与 7 项仓库级卫生测试全部通过。

## 26.12.3 (2026-12-05) - draft

- 将局部修复正式参考样本库（`dataset/`）切换至门店 NAS 智能体盘共享目录（`/Volumes/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库`，真实 SMB 地址登记于外部私有配置 `StudioData/config/studio-local-cleanup/engines.local.yaml`）：
  - 在 NAS 目标目录初始化 `raw/`、`ps_annotated/`、`few_shot_bank/{green_spot,red_hazard,blue_hard_neg}/` 与标注说明文档；
  - 在 [schemas.py](src/mile_cleanup/schemas.py) 新增 `StorageConfig.resolve_dataset_dir()` 挂载可读性硬校验，未挂载时附带 SMB 地址阻断报错，严禁静默回退空目录。

## 26.12.2 (2026-12-05) - draft

- 完成**里程碑 1（项目骨架、色彩安全壳、蒙版与动态路由）**实现与验证：
  - 新增 `pyproject.toml`、[config/engines.yaml](config/engines.yaml) 与 [config/routes.yaml](config/routes.yaml) 完整模板；
  - 新增 [schemas.py](src/mile_cleanup/schemas.py)（Pydantic V2 契约与外部覆盖配置合并加载）与 [base.py](src/mile_cleanup/plugins/base.py)（五类插件抽象基类、`RoiPatch` 隔离载体、云端隐私锁与禁回退硬门禁）；
  - 新增 [io_color.py](src/mile_cleanup/core/io_color.py)（保 Display P3 ICC / EXIF、先物理转正再重置 `Orientation=1`、4:4:4 `quality=96` 导出、`clean` 原文件直通、局部环形原生颗粒回填与蒙版外 `np.array_equal` 零变动硬断言）、[mask_builder.py](src/mile_cleanup/core/mask_builder.py)（50px 精确欧氏膨胀保护区与纯净背景环带拉普拉斯方差）及 [router.py](src/mile_cleanup/core/router.py)（四态状态机与分级动态路由）；
  - 通过 23 项 `pytest` 单元测试与 7 项仓库级卫生门禁测试。

## 26.12.1 (2026-12-05) - draft

- 初始化「米乐摄影局部清理（`mile-local-cleanup V0.2`）」技能包文档底座：
  - 新增技能包级常驻工程红线 [AGENTS.md](AGENTS.md)（锁定色彩/ICC/EXIF 保真、Crop & Stitch 蒙版外零变动、四态状态机、云端隐私锁、多工具插件解耦与验证先行六大铁律）；
  - 新增完整工程规格书 [SPEC.md](SPEC.md)（定义双轨感知、50px 主体禁修区、拉普拉斯方差 `<= 35.0` 白名单动态路由、环形高频噪点回填、PS 三色标注样本建库及多引擎赛马评测看板架构）；
  - 新增标准技能调度入口 [SKILL.md](SKILL.md)，对齐 `studio-skills` 代码与 `StudioData/` 数据彻底分家规范。
