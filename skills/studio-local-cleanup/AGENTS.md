# studio-local-cleanup（mile-local-cleanup V0.2）· 项目常驻开发红线

> **仓库协同说明**：本文件是 `studio-local-cleanup`（内部工程代号 `mile-local-cleanup V0.2`，Python 包名 `mile_cleanup`）的技能包级最高工程宪法，与仓库根目录 [AGENTS.md](../../AGENTS.md) 共同生效。本技能包位于「飞思（Capture One）RAW 转档全尺寸 JPG 之后、磨皮调色之前」，**严禁执行任何磨皮、液化、调色、扩图或整图生成式重绘**；仅允许在局部 ROI 编辑蒙版内执行受控的「消除型创成式填充（Generative Object Removal）」，且依然严格强制蒙版外 100% 零变动。

## 不可违背的六大工程红线

### 1. 色彩与画质绝对保真

- **禁用 OpenCV 读写成片**：严禁使用 `cv2.imread` / `cv2.imwrite` 读取全尺寸源图或写出最终全尺寸交付 JPG（OpenCV 仅允许在内存中处理局部 `np.ndarray` ROI 裁切块与数学形态学运算）。
- **元数据完整继承**：必须使用 `Pillow`（或 `pyvips`）加载与保存全尺寸图像，完整保留原图的 `icc_profile` 原始字节流与 `exif` 元数据。
- **单次物理转正与防二次旋转**：读取原图执行 EXIF 方向物理转正（`ImageOps.exif_transpose`）后，**必须显式将 EXIF `Orientation`（Tag `0x0112` / `274`）重置为 `1`**，严禁留下原始非 `1` 方向标签导致下游软件（Photoshop / 选片系统）发生二次旋转。
- **最高色度采样锁定**：导出已修复全尺寸 JPG（`repaired`）时，编码参数必须硬性锁定 `quality=96`、`subsampling=0`（即 `4:4:4` 无色度抽样损耗）。
- **无瑕疵原件直通**：判定为无瑕疵（`clean`）的图像，**必须原文件字节级直接复制透传**（`shutil.copy2`），严禁解码后再重新编码写盘，确保源文件与交付文件哈希（MD5 / SHA-256）100% 一致。

### 2. Crop & Stitch 与蒙版外零变动铁律

- **局部裁块隔离**：任何修复插件（本地 OpenCV 泊松/Telea、3090 LaMa API、3090 ComfyUI 工作流等）**只能接收局部 ROI 裁切块（`RoiPatch`）的值拷贝**，严禁把全尺寸整图传给外部工具或交由外部模型直接落盘保存。
- **蒙版外像素 100% 零变动校验**：局部修复块（含边缘羽化融合过渡带）的允许修改范围必须严格收束在声明的二值有效编辑蒙版（`effective_edit_mask > 0`）之内；回贴到原解码全图后、正式写盘前，**必须执行全图级强制断言 `np.array_equal(orig_rgb[~editable_mask], result_rgb[~editable_mask])`**。一旦编辑蒙版外出现哪怕 1 个像素、1 个灰阶的差异，必须立即抛出安全阻断异常并记为 `error`，严禁写出污染画面的成片。

### 3. 严格四态状态机

每张输入图片的处理终态必须且只能落入以下四种确定状态之一：

- `clean`：未检出需处理瑕疵（或候选点经复核确认为防误杀负样本），原文件字节级复制直通。
- `repaired`：全部需处理瑕疵均符合自动修复安全白名单条件，已完成局部 ROI 修复、高频原生噪点回填并通过蒙版外零变动校验。
- `review`：检出贴身成人手、触碰主体保护区、超尺寸、高纹理背景或任何不符合自动修白名单的问题，安全转交 PhotoCraft 人工辅助复核并由 `photocraft-cli` 无头直出多图层 `.pcraft`/`.psd` 复核包。
- `error`：分割、检测、复核、修复或写盘任一环节发生异常。**网络超时、HTTP 报错、模型推理失败、JSON 解析失败、Schema 校验失败或零变动断言失败一律记为 `error`，严禁静默吞掉异常或降级伪装为 `clean`！**

### 4. 隐私与云端锁

- **默认离线锁死**：`config/engines.yaml` 默认强制配置 `allow_cloud_upload: false` 且 `allow_cloud_fallback: false`。
- **未授权硬拦截**：当 `allow_cloud_upload: false` 时，任何标记为云端（`is_cloud: true`，如阿里云百炼 `qwen3-vl-plus`）的插件适配器在发起任何网络序列化或外发请求前，必须直接抛出 `CloudPrivacyLockError` 安全拦截异常，严禁发出任何字节。
- **禁止静默云端回退**：当 3090 本地模型（如本地 `Qwen3-VL-8B-Instruct`、`BiRefNet`、`LaMa`、`ComfyUI`）出现连接超时或推理报错时，只要 `allow_cloud_fallback: false`，严禁自动回退至云端模型，必须保留断点并按状态机规则记为 `error`。
- **代码与数据分家（总仓红线衔接）**：本技能目录内严禁存放客片、样本库大图、虚拟环境、API 密钥、真实内网 IP 或私有 NAS 主机名；正式局部修复参考样本库（`dataset/`）统一存放在门店 NAS 智能体盘共享主库（本机挂载路径与 SMB 地址登记在仓库外 `~/Documents/ChatGPT/StudioData/config/studio-local-cleanup/engines.local.yaml`，未挂载时须报错阻断，严禁静默回退空目录），运行虚拟环境与批次输出统一存放在 `~/Documents/ChatGPT/StudioData/`，API 密钥仅从环境变量读取。

### 5. 多工具插件解耦

- **统一抽象契约**：所有主体分割（Segmenter）、瑕疵初筛与语义检测（Detector）、局部复核（Verifier）、局部修复（Repairer）及人工交接打包（Handoff）组件，必须严格继承 `src/mile_cleanup/plugins/base.py` 中定义的抽象基类。
- **配置驱动热插拔**：工具实例的加载、端点绑定与路由派单必须完全由 `config/engines.yaml` 与 `config/routes.yaml` 驱动，**严禁在 `router.py` 或 `pipeline.py` 业务逻辑中硬编码任何具体单一模型或工具类名**，确保单跑生产与赛马评测场（`benchmark`）可无缝切换任意引擎组合。

### 6. 验证先行

- **里程碑强门禁**：每个开发里程碑完成后，必须完整跑通包内 `pytest` 测试套件与总仓 `unittest` 仓库卫生检查。
- **拒绝虚假测试**：严禁编写空测试、`pass` 占位、跳过核心断言（`pytest.mark.skip` 逃避验证）或仅测 Happy Path；所有色彩保真、防二次旋转、蒙版外零变动、云端隐私锁与路由边界拦截均须由真实构造的数据做字节级与像素级硬断言。
