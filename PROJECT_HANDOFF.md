# ComfyUI_FindModels 项目交接文档

> 更新时间：2026-06-18
> 当前分支：`main`
> 当前项目版本：`1.58.2`
> 上一发布基线：`v1.25.0`
> 当前状态：代码清理、识别改进和 UI 重构已完成，运行文件已同步到实际 ComfyUI 插件目录
> 发布约束：只有用户明确要求时才提交或上传 GitHub

## 1. 项目目标

`ComfyUI_FindModels` 是 ComfyUI 自定义插件，目标是参考 ComfyUI 内置“工作流总览”的依赖识别方式，完成以下工作：

- 快速、准确识别当前工作流真正缺失的模型和自定义节点。
- 只显示尚未解决的依赖；已安装、已加载、已迁移的项目立即消失。
- 从 ComfyUI 已注册模型目录或用户选择的外部模型库精确匹配模型。
- 下载和迁移模型时严格使用 ComfyUI 或对应插件注册的官方模型分类目录。
- 为模型提供文件大小、可信下载来源、进度、速度、耗时、暂停、继续和取消。
- 根据工作流包元数据和可信映射识别缺失节点，并安全安装插件及其依赖。

## 2. 关键路径与仓库状态

| 项目 | 位置或状态 |
|---|---|
| 本地仓库 | `<workspace>/ComfyUI_FindModels` |
| 实际插件目录 | `<ComfyUI>/custom_nodes/ComfyUI_FindModels` |
| GitHub | `https://github.com/mclaughlinrosemary927/ComfyUI_FindModels` |
| ComfyUI 模型根目录 | `<ComfyUI>/models` |
| 外部模型库 | 用户在设置页选择，配置文件仅保存在本机 |
| 最新测试 | `187 tests passed`（2026-11-27） |

工作区状态（2026-11-27）：无未提交/未跟踪文件；运行时文件（`quark_auth/`、`quark_libraries.json`、`quark_library_index.json`、`models/`、`__pycache__/`）均在 `.gitignore` 内。

## 3. 整体架构

```mermaid
flowchart LR
    A["ComfyUI 当前工作流"] --> B["web/find_models.js\n采集节点、widgets、aux_id"]
    B --> C["POST /findmodels/scan"]
    C --> D["model_finder.py\n提取、分类、匹配模型"]
    C --> E["node_installer.py\n识别缺失节点包"]
    C --> F["find_models.py\n外部库精确索引"]
    D --> G["缺失模型 / 可加载模型"]
    E --> H["缺失节点包"]
    F --> G
    G --> I["本地加载 / 外部迁移 / 精确下载"]
    H --> J["可信 GitHub 插件安装"]
    I --> K["立即刷新并移出缺失列表"]
    J --> K
```

### 模块边界

| 文件 | 主要职责 |
|---|---|
| `model_finder.py` | 从工作流提取模型引用、分类、读取已注册模型、判断 installed/adaptable/missing |
| `find_models.py` | HTTP 路由、外部模型库索引、模型迁移、来源查询、下载任务、节点安装入口、夸克登录态与模型库管理 |
| `node_installer.py` | 缺失节点包分组、可信仓库候选、插件安装、依赖冲突保护 |
| `quark_auth_crypto.py` | 登录态加解密（AES-256-GCM / HMAC-CTR，主密钥 DPAPI 包裹） |
| `quark_client_fetch.py` | 分享转存、CDP 注入夸克客户端下载、进度与文件校验（含独立 CLI） |
| `quark_library_index.py` | 分享库持久索引，库集合变化时自动失效重建 |
| `web/find_models.js` | 工作流快照、自动扫描、右侧面板、加载/定位/下载/安装交互、夸克设置区 |
| `web/find_models.css` | 原生右侧面板风格、四个独立标签页、响应式布局 |
| `tests/` | 模型识别、目录规则、下载安全、夸克加密与隔离、库链接、节点包和依赖保护回归测试 |

## 4. 不可改变的关键决策

### 4.1 模型识别

- 优先读取实时 widget、序列化 widget、嵌套自定义 widget 和工作流嵌入模型元数据。
- 支持动态加载器、多 LoRA、翻译控件、LLM、GGUF、ONNX 等自定义模型控件。
- 忽略 bypass/disabled 节点、自由文本、URL、Markdown、注释和非加载器中的泛化 `model` 字段。
- 同一模型合并显示一次，但保留全部引用节点。
- 不通过扩大模糊扫描范围修复漏报；每个真实案例必须增加回归测试。

### 4.2 installed、adaptable、missing

- 节点值与 ComfyUI 注册相对路径完全一致：`installed`，不显示。
- 文件名完全一致但节点保存了错误前缀或旧路径：`adaptable`，显示“加载本地模型”。
- 文件不存在：`missing`，显示外部候选或下载来源。
- 相似文件名不能自动替换，只能作为人工搜索参考。
- 加载成功后前端立即移除，并通过后续扫描确认，不能短时间再次出现。

### 4.3 官方模型目录

- 目标目录由 `folder_paths` 或具体插件注册的模型分类决定。
- 禁止使用工作流节点中的路径前缀推断目标目录。
- 下载和外部迁移都使用目标分类根目录和原始 `basename`，不得添加自定义前缀。
- `unknown` 分类禁止自动迁移或下载。
- 永不覆盖已有文件。

关键分类：

| 分类 | 目标目录 |
|---|---|
| `diffusion_models` | `models/diffusion_models`，兼容读取旧 `models/unet` |
| `loras` | `models/loras` |
| `text_encoders` | `models/text_encoders`，兼容读取 `models/clip` |
| `vae` | `models/vae` |
| `LLM` | 大小写敏感的 `models/LLM` |
| `instantid` | 对应插件注册的 `models/instantid` |
| `sams` | 对应插件注册的 `models/sams` |
| `ultralytics_bbox` | 对应插件注册的检测模型目录 |

### 4.4 外部模型库（多目录）

- 目录列表存放在 `external_model_folder.json`，格式 `{"version": 2, "paths": [...]}`；
  旧版 `{"path": "..."}` 读取时自动兼容，下次保存才写成新格式。
- `_load_external_folders()` / `_save_external_folders()` 是唯一读写入口，统一做去重、存在性校验
  （上限 32 个）；`_load_external_folder()` 只作为“取第一个目录”的兼容入口保留。
- 接口：`GET /findmodels/external-folders`、`POST /findmodels/external-folders`（整体覆盖写入）、
  `POST /findmodels/folder/select`（只弹系统选目录对话框并返回路径，由前端决定加到哪个列表；
  旧的 `POST /findmodels/external-folder/select` 仍保留，语义变成“选一个并追加”）。
- 扫描当前工作流时，对每个目录都先按所需文件名 + 官方分类子目录精确搜索，找不到再递归整个目录；
  因此多目录与嵌套子文件夹（任意层级）都在同一轮里覆盖。
- 精确结果立即返回；完整索引在后台刷新，缓存键是目录列表的元组（目录变了立即失效）。
- 支持多层目录和 `.safetensors`、`.gguf`、`.onnx`、`.pth`、`.pt`、`.bin` 等格式。
- 迁移（`_move_external_model`）允许源文件来自列表里任意一个目录；迁移前必须确认分类，
  迁移后清理 ComfyUI 文件名缓存并立即刷新 UI。

已验证案例：

- `diffusion_models/Wan/Wan2.1-InfiniteTalk_Single_Q6_K.gguf`
- `models/LLM` 下的主 GGUF 和 `mmproj` 文件
- 多 LoRA 节点中带中文或旧目录前缀的模型名

### 4.5 缺失节点与插件安装

- 缺失节点按工作流 `aux_id` 对应的插件包分组，不按单个节点类型重复显示。
- 模型引用不得混入缺失节点列表。
- 插件来源优先级：
  1. 工作流 `aux_id` 明确提供的 `owner/repository`。
  2. ComfyUI-Manager 官方节点映射。
  3. 用户明确输入的 HTTPS GitHub 仓库。
- 普通 GitHub 搜索结果不能自动安装。
- 工作流 `aux_id` 用 GitHub 公开 API 核实是否真实存在；返回 404 时只标注「GitHub 上不存在」，不作为安装来源，
  转而展示按节点名搜索到的相近仓库供用户核对。
- 缺失节点仓库统一提供 `owner/repo` 官方名 + 复制图标，并附带镜像复制：GitHub 官方（推荐）、极狐（GitCode 搜索）、
  gh-proxy、gh.qninq、ghfast、gh.llkk.cc。镜像地址只是字符串拼接，不在页面加载时发起请求。
- 节点名检索先去掉 `Settings`/`Loader`/`Image` 等通用词（`DLSS5Settings` → `DLSS5`），结果按 10 分钟缓存，
  避免打满 GitHub 未认证搜索额度（10 次/分钟）。
- 安装时优先使用当前启动器配置的 Python、Git 和代理。
- 安装依赖前执行 dry-run，阻止带版本约束地修改 `torch`、`xformers`、`triton`、`onnxruntime` 等核心依赖。
- 安装后执行 `pip check`；出现新增依赖冲突时安装失败，不启用临时插件目录。
- **目录名（1.36.0 / 改造方案 M1）**：落盘目录一律由 `resolve_target_dir()` 产出——`repo_dir_name()` 取 URL
  末段后**去掉 `.git`**（大小写不敏感）、把 `\ / : * ? " < > |` 换成 `-`、去掉首尾点号；`models` / `web` /
  `custom_nodes` / `comfyui` / `user` / `input` / `output` / `temp` / `notebooks` 等保留名直接拒绝；
  最后用 `realpath` 收敛并校验不越界。历史遗留的 `custom_nodes/X.git` 由 `fix_legacy_git_dir()` 就地改名成
  `X` 复用（目标已存在则不覆盖），`installed_plugins()` 也按去掉 `.git` 的名字显示。
  **不要再从 URL 末段直接拼目录名**——这正是老启动器装出 `X.git` 目录、ComfyUI 永远加载不了的根因。
- **阶段与失败归因（1.36.0 / M2）**：阶段固定为 `resolve → clone → deps → init`，
  `install_plugin(..., stage_hook=)` 把阶段同步写进安装任务（`job.stage` / `job.stage_label`）；
  命令失败统一转成 `InstallError(message, stage, log_tail)`，`log_tail` 保留最后 30 行原始输出。
  `install.py` 超时 300 秒且计入 deps 阶段；仓库里既没有 `__init__.py` 也没有任何 `.py` 时在 init 阶段失败，
  不会再出现“装成功但加载不了”。
- **结果文案（1.36.0 / M4）**：任务结束只输出两种句子，前端直接显示 `job.message`、不再自己拼：
  `<名> 安装完成 · 耗时 12.4s · 依赖 3 个`（可追加 `已执行 install.py`、`目录已从 X.git 改名`）/
  `<名> 安装失败 · 阶段：依赖安装 · 失败原因第一行`。依赖或 `install.py` 失败即整体失败，禁止渲染成成功。
- **地址回显与完成提醒（1.39.0，1.40.0 改成框内叠层）**：自定义仓库输入框提交成功后会 `input.value = ""`，所以地址不能只靠输入框
  显示。`[data-install-source]` 那一行由 `renderInstallSource(panel, liveValue)` 统一刷新：`liveValue` 有值显示
  输入框内容，为空则回落 `lastInstallUrl`（模块级变量，提交与 `startPluginInstall` 都会写）。绑定点只有
  `oninput` 和 `onpaste`（paste 用 `requestAnimationFrame` 再读一次 value），**不要**改成 `setInterval` 轮询。
  **1.40.0 起这层回显挂在 `.fm-install-field` 内部、绝对定位盖在输入框左侧**（`inset:1px` + `pointer-events:none`，
  聚焦/输入时由 `.fm-install-field:focus-within` 让位），所以它不再是独立一行：位置上必须留在输入框矩形内，
  不要再挪回 `.fm-install-row` 之后。提交成功后 `input.blur()`，否则回车提交时输入框仍有焦点、回显被
  `:focus-within` 挡掉看不见。窄栏靠 `.fm-node-install-options` 上的 `container-type:inline-size` +
  `@container (max-width:380px)` 收成单列并隐藏「安装地址」标签。
  `[data-install-done]`（`✓ 节点安装完成。` + 插件名 + `×`）只允许从 `finishPluginInstall` 里调用
  `showInstallDone()` 触发——那里已经是 `job.status === "completed"` 的分支，且 `rescued` 被排除；
  严禁放进 `refreshInstallJobs` 的通用分支，否则失败任务也会弹「安装完成」。同一 `jobId` 用 `dataset.jobId`
  去重；`startPluginInstall` 开头会 `hideInstallDone()` 收掉上一轮的提醒。停留 20 秒（`INSTALL_DONE_HOLD_MS`）。
  验收：`scratch/check_paste_echo_and_done.py`（粘贴回显 + 提交后 `sourceVisible/sourceInsideInput` + 失败不误报）。
- **安装前判重（1.41.0）**：重复节点不能再由安装器制造。装之前先问、没确认就不动磁盘。
  - 后端 `node_installer.install_conflicts()`（只读）：按「`_github_repo_from_remote()` 与目标仓库同名（大小写不敏感）」
    与「`duplicate_name_key()` 与目标目录名相同」两路扫 `installed_plugins()`，返回
    `blocking / conflicts[{directory,path,repo,disabled,kind,replaces_dir}] / dir_name`。
  - `install_plugin(..., overwrite=False)` 在 `_existing_repo` 之前就判重：`blocking` 且没 `overwrite` 时
    直接抛 `InstallError`（`重复安装已阻止：… 确认覆盖请点「覆盖安装」`），**连 `git pull` 都不做**；
    这是接口级闸门，绕过界面的调用也拦得住。
  - 确认覆盖后：同仓库 → 原地 `git pull --ff-only`（绝不出现第二份目录）；同名但换了源 →
    `_backup_duplicate_dir()` 把旧目录改名成 `X.replaced-<时间戳>.disabled`（ComfyUI 只跳过 `.disabled`
    结尾的目录，所以备份不会被加载）再放入新克隆；救援模式的 `X.disabled` 同样先备份，
    否则 `temp_path.replace(final_target)` 会因目标已存在而失败。结果新增 `replaced_from / duplicate_left`，
    `_install_success_text()` 会追加「旧目录已备份为 …」「另有 N 个重复目录未处理」。
  - 路由：新增只读 `POST /findnodes/install/precheck`（解析候选后调 `install_conflicts`；预检自己失败时返回
    `blocking:false`，不能让预检坏掉就装不了插件）；`POST /findnodes/install` 接受 `overwrite` 并透传给 `install_plugin`。
  - 前端：`startPluginInstall()` 先 `precheckInstall()`，`blocking` 时弹 `#fm-install-confirm`——
    复用重复节点弹窗的样式类（`.fm-duplicate-mask/card/mark/actions`），文案「确认安装 / 以下插件已安装，是否覆盖安装？ /
    已安装的插件：<目录名> / 注意事项」，按钮 `覆盖安装`（ghost）+ `取消安装`（primary，**默认焦点**）。
    `Esc`、点遮罩、右上角 `×` 全部走 `settleInstallConfirm(false)`；取消时不建任务、不写目录，
    工具条留 `nodeToolbarNote(..., "note")` 提示「已取消安装：… 未创建重复目录」——
    **摘要栏 `.fm-summary` 会被扫描后的 `render()` 整体重绘，结论不能只写在那里**；按钮与输入框地址原样保留。
    批量安装靠 `installCancelledByUser` 把「取消」和「启动失败」区分开。`startPluginInstall` 开头会清空工具条提示。
  - 验收：`tests/test_node_installer.py::InstallConflictTests`（7 项，含未确认覆盖时 `mock _run` 零调用、
    同仓库原地更新、同名换源备份目录存在且旧内容保留）、`scratch/check_duplicate_install.py`（8899 实机：
    弹窗文案/按钮/焦点、取消后无新任务、`custom_nodes` 目录数不变、`Esc` 取消）。
- **死代码清理（1.58.2）**：扫描脚本在 `scratch/scan_dead_code.py`（AST + 词边界计数）、`scratch/scan_css_dead.py`、`scratch/scan_dup_logic.py`。
  判据只有一条：**全仓（含测试、含文档）只剩定义处那一处引用**才算死；带 `@routes.*` 装饰器的处理器不算（注册即引用）。
  **删之前先看有没有测试在测它**——`_direct_web_fallback` / `_quark_library_scope_text` 都有专属测试，函数与测试必须一起删，否则测试变成为死代码背书。
  动态拼接的类名（`fm-${status}`、`fm-download-${job.status}`）永远不算死，`fm-adaptable` 就是靠这条留下来的。
  `__init__.py` 的 `from .find_models import ...` **不能直接删掉**：路由注册与自检线程全靠导入副作用，改 `importlib.import_module` 保留副作用并消除「导入未使用」告警。
  验收：`pyflakes` 0 告警 + 扫描脚本零引用 0 项 + 全量 524 项单测 OK。
- **板块折叠默认收起（1.58.1）**：第 2/3/4 块的初始态是**收起**（`setBlockCollapsed(block, true)`），第 1 块不参与（不带 `data-block-collapse`，标题行没有 `role`/`tabindex`）。
  判据仍只有 section 上的 `.is-collapsed`、写入口仍只有 `setBlockCollapsed()`；**不要加 `localStorage`**（每次打开都回到收起，与默认一致）。
  收起只 `display:none` 标题行的同级兄弟，块内控件与监听不重建，展开后状态原样。
- **定位引用节点（1.58.0）**：`referenceNodeIds()` → `locateButtonFromIds()`（`data-locate-nodes` 带全部编号，标签 `1/N`）→ `locateReferenceNode()`。
  `focusCanvasNode()` 必须**先改 `ds.scale` 再 `centerOnNode()`**（后者按当前 scale 算偏移），越界才动、落到 0.85；无该方法时按同一公式手算 `ds.offset`。
  高亮 = `selectNode(node, false)` + `onDrawForeground` 描边脉冲（链式调用原回调，收尾判 `=== handler` 才还原），**禁止写 `node.color` / `bgcolor` / `flags`**：这些会进工作流 JSON。
  子图节点只定位到最外层实例（`findCanvasNode` 顺 `node.subgraph` 递归），切换画布图层属于破坏性操作，不做。
  验收：`tests/test_plugin_market_ui.py::LocateReferenceNodeUiTests`（7 项）。
- **原生缺失提示一出现就同步加载（1.57.0）**：`startMissingToastWatch()` 盯 body 上的「缺少所需的模型文件」提示，一出现即 `instantSyncMissing()`；`afterConfigureGraph` 同一条路径，不等 250 ms 轮询。先出本机可判定的缺失卡片（带分类与节点号），再发**一次** `quick` 扫描把本地匹配与外部候选一起取回；同一画布在飞就复用，1.2 s 窗口去重。后端：`LISTING_SKIP_CATEGORIES` 跳过 `custom_nodes`（4.4 万文件），外部库分类映射一轮只建一次，`/findmodels/warm` 预热索引（扫描 3.0 s → 0.03 s）。**作废结果必须补扫**：`scanRequestId` 只在真正发请求时自增，监控器不要再加一，否则在飞结果被静默丢弃、界面永久停在「正在识别」。
- **请求体守卫（1.56.1）**：处理器读 body 一律走 `_json_body(request)`；空体 / 非法 JSON / 非对象回 400，不再抛 500 堆栈。`folder/select`、`quark-auth`、`quark-libraries`、`quark-passcodes`、`workflow/inspect` 这 5 处保留各自原有的宽松语义，不要统一改。
- **打开新工作流即自动同步缺失模型与下载来源（1.56.0）**：换工作流先作废旧结论 → 识别 → 自动搜来源 → 卡片显示关联节点，全程不用点「重新扫描」「查找下载来源」。
  ① **两条签名别混**：`renderedSignature` = 屏幕上这份结论属于哪个工作流；`activeSignature` = 当前画布签名（首份结果落地前是空串）。
  换工作流的「识别中」只认前者（`if (renderedSignature && signature !== renderedSignature) markScanPending(panel)`），
  自动搜索的缓存与去重只认后者。`scan()` 里顺序固定：先 `activeSignature = signature` + `resetAutoSearch` → 再 `render()` → 再 `renderedSignature = signature`，顺序反了会把刚排队的任务当上一份画布的残留丢掉。
  ② **手动 / 自动共用一条渲染链**：`requestModelSources(model, card, {auto})` + `sourcesHtmlFrom(entry, model)`。
  改候选排版时只改 `sourcesHtmlFrom`，不要在点击处理器里另拼一份（`test_manual_and_auto_share_one_renderer` 已锁）。
  ③ **结果必须进缓存**：`sourceCache` 键 = `签名::模型名`。查询一开始就写 `pending: true`，成功后 `rememberSources` 覆盖，
  失败要 `delete`（否则重绘后永远停在「正在搜」）。冷启动建夸克索引实测 98 秒，中间会经历多次扫描重绘。
  写 DOM 一律经 `liveCard()`（`card?.isConnected ? card : modelCardElement(name)`）——重绘后旧卡片已脱离文档，直接写等于没写。
  ④ **去重与上限**：同一签名同一模型只自动查一次（`autoSearchState.searched`），并发 2、单次最多 6 个；手动按钮不受限制。
  ⑤ **与原生提示对齐**：改指向 / 补下拉之后 ComfyUI 那条「缺少所需的模型文件」不会自己撤，`dismissStaleMissingToasts(names)`
  按文件名匹配、只点它自己的「关闭」按钮，并在 1.2s / 2.6s 各补一次（原生提示晚挂）。别改成直接删节点。
  ⑥ **窄栏易错点**：`.fm-source` 是两列网格，停靠窄侧栏时按钮会把文件名压成一列竖排字——`@container (max-width:380px)` 里改成单列；
  **`.fm-model-list` 必须自己 `container-type: inline-size`**，它不在 `.fm-block` 里，不声明则 `@container` 永不匹配（实测踩过一次，看起来像 CSS 没生效）。
  ⑦ **验收**：`tests/test_plugin_market_ui.py::WorkflowOpenAutoSearchUiTests`（10 项）+ 全量 496 项单测；
  `scratch/probe_165_auto_search.py` 实机 8 项；`scratch/diag_open_workflow.py` 可注入任意工作流 JSON（不落盘）看节点状态、面板计数、原生提示。
- **「缺失节点安装」页第 2 / 3 / 4 块可折叠（1.55.0）**：点标题行收起 / 展开，默认展开、状态不持久化，第 1 块不参与。
  ① **范围**：只有 `<section class="fm-block fm-pu|fm-mk|fm-wf" ... data-block-collapse>` 这三块可折叠；第 1 块（`data-node-block`）
  标题行右侧是「↓ 安装缺失节点」主按钮，整行可点会把安装误触，所以**刻意不加**。
  ② **判据与写入口唯一**：`block.classList.contains("is-collapsed")` 是唯一判据，`setBlockCollapsed(block, collapsed)` 是唯一写入口，
  它同时同步 `aria-expanded` 与标题提示；不要在别处碰 `classList`（源码护栏 `test_single_judgement_and_single_writer` 已锁）。
  ③ **折叠靠 CSS 不搬 DOM**：`.fm-block[data-block-collapse].is-collapsed > :not(.fm-block-head) { display: none }`。
  这样展开态与改造前逐像素一致，块内已绑定的监听、搜索词、过滤结果、勾选状态全部不受影响（探针 F 段实测）。
  别改成「把内容包进 body div」——`.fm-wf` / `.fm-mk` 的间距与 padding 都是按「标题行 + 若干同级块」定的，包一层就会错位。
  ④ **标题行不是 button**：块 2 标题行里有状态胶囊、块 1 里还有主按钮，所以用 `role="button"` + `tabIndex = 0` + 自己处理
  `Enter` / `Space`（原生 button 行为不可用）；`cursor: pointer` 与 `user-select: none` 一起加，否则拖选说明文字会触发折叠。
  ⑤ **视觉**：状态胶囊与箭头收进 `.fm-block-aside`（`justify-self: end`），箭头复用模型库区同款 `rotate(45deg)` / 收起 `-45deg`（∨ → ›）。
  `.fm-mk.fm-block` 的 padding 是 0，收起时必须补 `.fm-mk[...].is-collapsed > .fm-block-head { padding-bottom: 12px }`，否则标题贴下边框。
  ⑥ **窄栏**：`@container (max-width: 460px)` 里 `.fm-block-aside` 整组换行并 `justify-content: space-between`，箭头钉到右端；
  375 / 320px 实测无横向溢出。
  ⑦ **验收**：`NodesTabBlockCollapseUiTests` 7 项 + 全量 486 项单测；`scratch/probe_164_block_collapse.py` 实机 37 项
  （真实鼠标点击标题、收起后兄弟全 `display:none`、板块高度 579 → 81、箭头矩阵 b/c 符号翻转、再点恢复、块 3 收起不影响块 4 与块 1、
  点块 1 标题高度不变、键盘 Enter/Space、块内搜索过滤与行数不丢、375/320 无溢出、刷新后仍展开）；
  `scratch/preview_block_collapse.py` 用真实 DOM + 真实 CSS 离线渲染展开 / 收起两态。
  ⑧ **渲染坑**：`Page.captureScreenshot` 传 `clip` 且超出视口高度时，视口外的部分不会被绘制（实测下半张全黑）；
  必须先把 `Emulation.setDeviceMetricsOverride` 的 height 撑到文档高度再整屏抓帧。

- **模型库列表拖拽排序 + 「模型库链接」折叠（1.54.0）**：模型库条目支持按住左键上下拖动改顺序，松手后落盘并重新编号；同一版把整个「模型库链接」区做成可收起 / 展开。① **拖拽起手**：`pointerdown` 只认左键，且 `event.target.closest("button, a, input, textarea, select, label, [data-quark-pwd-editor]")` 命中就放行原本行为——按钮、链接、提取码输入框都不该变成抓手。② **观感三件套**：原行加 `.is-drag-origin` 隐藏，同位插入等高 `.fm-quark-drag-placeholder` 虚线框，另克隆一份 `.fm-quark-drag-ghost`（`position: fixed` + 强调色描边 + 投影）跟手；`body.fm-quark-dragging` 统一抓取光标并禁选中。③ **落点**：指针越过某行中线就插到它前面，没有行在指针下方就 append——顶部 / 底部边界因此天然可达；在列表外松手视为无效放置，只提示不改顺序。④ **落盘**：先乐观重排（编号立刻变），再 `op=move` 带 `share_id` + `to`；`_move_quark_library()` 纯函数负责钳制与「没移动」的三种原因（`missing` / `target` / `same`），前端失败时用拖动前快照回滚。⑤ **并发与卡死**：`quarkOrder.drag` 保证一次只一个拖拽，`quarkOrder.busy` 在落盘期间拒绝新拖拽并如实提示；窗口外松手导致 `pointerup` 丢失时，靠 `blur` 与「新 pointerdown 先清旧拖拽」兜底，不会让列表永久卡住。⑥ **折叠**：标题行整行是 `<button type="button">` 带 `aria-expanded` / `aria-controls`，点标题或右侧箭头都切换；收起只把 `.fm-quark-libs-body` 设 `display:none`，标题、`data-quark-count` 胶囊、箭头仍是可见入口；状态存 `localStorage`（读写都包 `try`，隐私模式按展开），窄面板下标题 `min-width:0` + 省略号，箭头不被挤出。⑦ **两个实测坑**：`cloneNode` 必须在加 `.is-drag-origin` **之前**（否则浮层继承 `display:none`，实测高度 0）；`placeholderIndex` 必须排除被隐藏的原行（它仍在 DOM 里，会让向下拖多挪一位）。⑧ **行内排版统一**：排序只剩拖动一个入口，`↑` / `↓` 方框按钮已删——它把行撑高、窄屏挤行；行首改放 `.fm-quark-lib-handle`（4px 网格点阵背景画，不依赖 `⠿` 字形，缺字形会显示成方框），只有一条时不渲染。状态文案是 `.fm-quark-library-head` 的固定一格、紧跟 `strong`，**不再**和 `.fm-quark-lib-ops` 同居一个容器：以前两者同在 `.fm-quark-lib-state`，`flex-wrap` 会把整组甩到第二行最左，状态文字离名字很远（「提取码已验证」压到序号下方就是这个原因）。按钮顺序固定 `提取码 → 打开 ↗ → 删除`，`.fm-quark-lib-ops` 用 `margin-left: auto` 顶到行尾，所有带提取码的行同款排版。⑨ **序号即位置**：行号只由 `index + 1` 输出、不落字段；自动名里的数字也跟位置走——`_renumber_quark_names()` 在 `op=add/remove/move` 三处按下标重写 `夸克模型库 N`，修掉「第 8 项叫夸克模型库 9、第 9 项叫夸克模型库 8」的错位，用户自定义备注名一字不动。`moveQuarkLibrary()` 入口仍有 `busy` 守卫，落盘期间拒绝新拖拽。⑩ **验收**：`QuarkLibraryOrderTests` 9 项 + `QuarkLibraryDragOrderTests` 11 项 + `QuarkLibraryDragHandleUiTests` 7 项 + `QuarkLibraryCollapseUiTests` 6 项，全量 479 项单测；`scratch/probe_160_drag_order.py` 实机 31 项（拖动中观感、边界、无效放置、右键与按钮不误触发、连续三次拖拽、R1 还原初始顺序）、`scratch/probe_161_libs_collapse.py` 实机折叠（点标题 / 点箭头 / 重载后记忆 / 1440 与 375、320 宽无溢出）。
- **板块 3 还原为带序号的「官方插件市场」（1.53.1）**：1.52.0 把这块的 `.fm-block-head`（序号 3 + 标题 + 说明 + 计数）换成了五 tab 条，页面板块序号于是跳成 1、2、4，第 3 项失去自己的标题；tab 条里四个入口有三个不落地（`ComfyUI更新` / `TE插件市场` 无数据源，另两个只是跳到同名板块）。本版恢复 `<header class="fm-block-head">`：序号 3 + 「官方插件市场」+ 原说明 + `data-mk-chip` 计数，字号 / 字重 / 颜色全部复用 1 / 2 / 4 的共享类；`.fm-mk` 把 `.fm-block` 的 padding 归零了，所以标题行自带 `12px 14px 0 12px`，序号仍落在 12px 处与另两块左缘对齐。同时删掉 `.fm-mk-tabs` / `.fm-mk-tab*` 样式、tab 点击跳转处理器、只被它使用的 `.fm-block.is-flash`、640px 断点里的 tab 覆盖；chip 从右上角淡字改回与板块 2 同款胶囊（`#1b212a` / `#39414f` / 999px）。板块 1 / 2 / 4 与市场面板的近黑配色、表格版式一律不动。验收：`MarketBlockUiTests` 改写 3 项 + 全量 445 单测；`scratch/probe_159_market_header.py` 实机 22 项全 PASS（序号左缘 13/13/13、标题左缘 43/43、14px/700、三块标题与说明颜色一致、chip 同款）；`scratch/preview_block3_header.py` 离线渲染三块标题行供比对（8898 在 `--disable-gpu` 下只合成 ComfyUI 画布，DOM 浮层截不到，故改用离线渲染）。
- **提取码改为启动联网校验（1.53.0）**：用户明确要求「每次程序启动都联网校验提取码」，覆盖 1.51.0 的「码不出本机」边界。① **请求侧**：`_probe_library_links(libraries, passcodes, timeout)` 对已存码的库带 `passcode` 请求 `share_token`，回 `passcode_used` / `passcode_ok` 两个字段；`reachable` 仍是「能不能进」，`needs_passcode` 仍是「是不是卡在码上」，三者不许互相替代。② **落盘**：`quark_passcodes.json` 升 `version:2`，只写 `verified`(True/False/None) + `verified_at`；旧 `invalid=True` 读取时迁移成 `verified=False`，新写入不再出现该字段——两套状态必然导致判据分裂，这是 1.52.1 的老教训。③ **时机**：启动后台检测（`_start_library_check_thread` → `_run_library_check`，检测完 `_apply_passcode_verdicts` 回写）、手动「检测全部链接」（同函数）、保存/更换码（`_verify_passcode_now`，`PASSCODE_VERIFY_TIMEOUT` 25s，别拿整批的 120s 让保存按钮干等）。④ **不误判**：只有 `passcode_ok` 明确 True/False 才改 `verified`；网络异常是 None，保留上次结论，否则一次超时就把用户的码标成失效。⑤ **其他入口**：`quark_library_index._share_token`、`_quark_download_url`、`_quark_candidates_walk`、`quark_client_fetch.find_share_hit` 统一从 `_library_passcode()` 取码；索引 stoken 缓存键改为 `(share_id, passcode)`，换码后立即重新取 token，不会拿旧 stoken 反复失败。⑥ **界面**：行状态「需要提取码 / 提取码已验证 / 提取码失效」，结论行新增「N 个提取码未通过夸克校验」「N 个提取码这次没能联网校验」，全文案不再出现「未联网校验」；`pwdHintOf` 必须先判 `invalid` 再看 `needs_passcode`，否则「码被拒」会被说成「还没填」。⑦ **验收**：`QuarkPasscodeTests` 10 项（含旧字段迁移、None 不覆盖、请求体带码、日志不含码）+ `QuarkLibraryVerdictUiTests` 8 项 + 443 单测 + `scratch/probe_158_passcode_verify.py` 实机。
- **「需要提取码」不算失效（1.52.1）**：检测链路固定发空 `passcode`（提取码不出本机），所以带码的分享必然 `reachable=False`；行状态早就用 `needPwd` 排除了它，但告警条与「检测全部链接」反馈各写了一份 `library.reachable === false` 的 filter，造成「绿字『提取码已存』+ 红色『1 个链接不可访问』」自相矛盾。现在后端在结论与 payload 里显式上报 `needs_passcode`（`_library_needs_passcode()` 单一判据，启动日志分开统计），前端抽 `libNeedsPwdOf()` / `libFailedOf()` 供三处共用，源码护栏禁止裸 filter 再出现。已存码时结论写作「全部可访问，其中 M 个使用本机保存的提取码（未联网校验）」——验真必须把码发出去，所以只说保存、不说验证过。同版给 `[data-quark-lib-url]` / `[data-quark-lib-name]` 补 `autocomplete="off"` 并在初始化时清空：Chrome 会把历史输入（实测是用户的下载目录）填进备注名框，看起来像配置残留。验收：`QuarkLibraryVerdictUiTests` 6 项 + 2 项后端用例、433 单测、`probe_157_lib_verdict.py` 实机 11 项。
- **市场板块配色与 tab 条（1.52.0）**：按参考截图重做。① **取色**：对 PNG 逐像素取众数（避开 ClearType 子像素），得 `#0b0d12` / `#10141c` / `#1d2330` / `#1c222e` / `#1a1f29` / `#252b38` / `#e7eaf0` / `#8a93a6` / `#7c5cff` / `#4cc3f7`，写成 `.fm-mk` 上的变量；旧的中性灰 `#202020/#2b2b2b/#3a3a3a` 全部废弃——它们比参考亮一整档，这才是「颜色一直不对」的根因。② **结构**：删掉板块自己的标题头，顶部换五 tab 条，选中项 3px `#7c5cff` 下划线；表格让出 26px 左槽、表头 `#1c222e`、行去斑马纹改 1px 分隔，排序箭头贴列右缘。③ **状态**：hover `#151a24`、选中 `#1d2330` + 2px 紫条、禁用 `#5a6376` 字 + `#141922` 底 + `opacity:1`。④ **未接入**：`ComfyUI更新` / `TE插件市场` 无数据源，点击只如实说明缺口，不造数据；另三个 tab 滚到对应板块并闪紫框。⑤ **验收**：`probe_156_market_palette.py` 40 项配色、`probe_market_board.py` 26 项行为、425 单测。
- **夸克分享提取码（1.51.0）**：模型库行按需出现「提取码」按钮。① **边界（硬约束）**：提取码只拼进交给浏览器的 `?pwd=` 地址，由夸克网页自己校验；不进任何夸克接口请求体（`share_token` 的 `passcode` 恒空串）、不参与链接检测、不外发；落盘 `quark_passcodes.json`（与 `quark_libraries.json` 同级、`.gitignore` 已排除）。② **接口**：`GET/POST /findmodels/quark-passcodes`，op = `set` / `remove` / `mark_invalid` / `clear`；只做 1-8 位字母数字格式校验，不联网验真伪。③ **显示条件**：仅当检测报「需要提取码」才出现「＋提取码」；普通分享不显示；已存码的仍显示，否则无法更换或删除。④ **状态机**：需要提取码（琥珀）→ 提取码已存（绿）→ 提取码失效（琥珀 + 重新输入）→ 重填回绿；链接被替换后 `share_id` 变化，`_prune_passcodes()` 剔除旧码并回报 `pruned`。⑤ **验收**：`QuarkPasscodeTests` 5 项 + `scratch/probe_155_quark_passcode.py` 实机 12 项（按需显示 1/8 行、落盘、打开带 `?pwd=`、失效/删除、请求体只命中保存那一次）+ 421 单测。
- **覆盖更新失败回退（1.50.3）**：`install_plugin` 对同一仓库 `git pull --ff-only` 前记下 HEAD，pull 成功后 deps / `install.py` / `pip check` / init 任一环节失败，统一在异常出口把 Git 退回旧提交。铁律：只许 `git reset --keep <old>`，不许 `--hard`；回退被拒要如实写「自动回退失败」，不能让用户以为盘已经恢复。新克隆失败仍由 `finally` 清临时目录，不走这条路径。同一版还把市场板块选中行底色定稿为用户指定的 `#15181c`（hover `#1e2228`），左条 `#b0b0b0` 与白字保持不变。验收：`tests/test_node_installer.py::UpdateRollbackTests`（3 项）+ `scratch/probe_153_selected_row.py`（8898 实机 7 项）。
- **卸载即真删（1.50.2）**：「彻底删除」按钮已移除，其功能完整并入「卸载」。① **后端**：`start_job` 的 `uninstall` 分支改调 `_purge_one()`（先统计文件数与占用，再 `shutil.rmtree` 清只读位，释放空间写进结论）；kind 白名单去掉 `purge`；`_disable_one()` 整个删除 —— 它 1.49.9 起就是「卸载只改名停用」的实现，留着必然被误用。结束语改删除口径：`卸载完成：N 个插件已从磁盘删除，共 X 个文件，释放 Y`；`_purge_one()` 对不存在的目录幂等成功。② **前端**：只剩一个红色「卸载」，两段确认（第一次切成「确认删除？」，5 秒收回），`puStart(panel, "uninstall")`；副标题、`puPoll` 的 kind 判断、状态栏「正在删除目录…」全部只留 uninstall 一种。③ **红色文字的 specificity 陷阱（实测复现）**：`.fm-pu-buttons button`（0-1-1）比裸 `.fm-pu-danger`（0-1-0）更特异，同为 `!important` 时是它赢 —— computed color 一直是 `#cfd8e6` 白灰，红字从未生效。规则改为 `.fm-pu-buttons button.fm-pu-danger`（0-2-1）。④ **验收**：`scratch/probe_152_uninstall_purge.py` 14 项全 PASS（真删含只读 .git object、两段确认不动盘、清单重读后行消失、结论带释放空间、重复卸载被 `resolve_plugin_dir` 前置清晰拒绝）+ 413 单测。⑤ 8898 前端静态即时生效，`plugin_updater.py` 需重启 ComfyUI。
- **安装无响应与配色统一（1.50.1）**：市场板块选行后点「安装选中插件」无响应——`mkPollInstalls` 终态判定词（done/error）与后端（completed/failed）不一致，装成功的任务永远算运行中，按钮被 `installs.size>0` 恒禁用。修正判定 + 「服务端查不到 id = 已结束」兜底 + 结论文案在刷新后回写；选中行配色从蓝底改灰阶（`#3a3a3a` 底 + `#b0b0b0` 左条），蓝色只留给可点控件；`_run()` 零输出失败时补退出码与 git 可用性提示。验收：`probe_151_install_flow.py` 13 项 + `probe_market_board.py` 26 项 + 413 单测。
- **官方插件市场（1.50.0）**：
  - 诉求：把「官方插件市场」模块放进面板第 3 块位置（插件节点更新与工作流识别安装之间），按 ComfyUI-Manager 的版式复刻。
  - 数据源：`user/__manager/cache/<hash>_custom-node-list.json` + `<hash>_extension-node-map.json`。**哈希前缀每次刷新都变，只能按 mtime 挑最新**，写死文件名下次就空表。
  - 铁律：user 目录**不能**从 `custom_nodes` 的父目录推。本机 `custom_nodes` 是 ReparsePoint（D 盘指向 E 盘），父目录是数据盘，Manager 的缓存其实在安装目录下的 `user/`。走 `folder_paths.get_user_directory()`，回退 `user_directory` / `base_path`。
  - 铁律：`installable` 不能只判「包含 github.com」——`gist.github.com/xxx` 也包含，点了会拼出不存在的仓库。要求 host 是 `github.com` 且路径至少两段，`gist.*` 直接排除。
  - 铁律：分页而不是一次下发。6078 条 = 3MB JSON + 上万个 DOM 节点；按 300 条分页，过滤 / 排序在服务端对完整集合做，滚动到底再 append。
  - 铁律：判断「数据到位」只认外壳上的 `is-loading` class。排序箭头、表头高亮都是同步翻的，拿它们当信号会读到上一轮的顺序（探针因此先快后慢地翻过两次车）。
  - 铁律：表头要 `padding: 0 20px 0 10px`。数据行在滚动容器里要给滚动条让 10px，表头不让就会整体错 10px（实测 `[353,612,908]` vs `[353,609,902]`）。
  - 逻辑落在 `plugin_market.py`（纯文件 + 纯数据，不 import `folder_paths`），`find_models.py` 只做「拿 user 目录 + 拿已安装清单 + 转 HTTP」，这样单测能脱离运行中的 ComfyUI 跑。
  - 验收：`tests/test_plugin_market.py`（15 项）、`tests/test_plugin_market_ui.py`（11 项）、`scratch/probe_market_board.py`（8899 实机 26 项，含列对齐、滚动加载、节点名命中、排序与选中）。
- **彻底删除（1.49.9）**：
  - 现象：插件显示「已停用」，点「卸载」毫无文件变化，用户判断成「卸载不掉 / 只停用了」。
  - 根因：`start_job` 的 `uninstall` 分支只调 `_disable_one()` —— 它做的是 `os.rename(dir, dir + ".disabled")`，**不删任何文件**；目录已是 `.disabled` 时还幂等早退，回报「此前已停用，文件原样保留」。所以「卸载」在本插件里的真实语义一直是「停用」。
  - 改成：新增 `_purge_one()`（统计文件数 + `shutil.rmtree` + 回报释放空间）与 `kind = "purge"`；界面在「卸载」右侧加「彻底删除」，两段确认、5 秒收回、明写不可恢复。
  - 铁律：`_purge_one()` 必须拒绝 `SELF_PACKAGE`（删自己当场打断模块导入）与符号链接 / 联接点（`rmtree` 会顺着链接删到 `custom_nodes` 之外）。
  - 铁律：`uninstall` 只改名、`purge` 才删文件，两个 kind 不许合并——合并后要么丢「可恢复」，要么又变成「点十次文件还在」。
  - 验收：`tests/test_plugin_updater.py::PurgeTests`（6 项）、`PurgeUiTests`（5 项）、`scratch/probe_purge_plugin.py`（8899 实机 12 项）。
- **搜索行复刻 + 按节点名搜插件（1.49.8）**：
  - 诉求：把「官方插件市场」红框里的搜索区（标签 + 宽输入 + 搜索引擎 + 勾选项 + 刷新）复刻到「插件节点更新」，且不丢原有功能。
  - 版式：第一行 `搜索插件` + 宽输入（占位符「输入插件名 / 节点名」）+ `搜索引擎` + 数据模式 / 仅显示有更新（胶囊）+ `刷新插件列表`；第二行保留计划更新 / 批量 / 检查当前 / 检查全部。
  - 铁律：镜像源只能有一个控件。它从操作区上移到搜索行后仍叫 `data-pu-mirror`、仍写 `nodeMirrorKey`；两处下拉会让「检查走哪个源」出现两种显示。
  - 铁律：去掉「搜索插件」按钮就必须把它的反馈接住——输入即筛 + 400ms 防抖回报「筛选「…」：N 个插件」，否则筛选成功也像是没反应。
  - 节点名来源：`_plugin_node_index()` 读运行中的 `NODE_CLASS_MAPPINGS`，`__module__` → `__file__` → `custom_nodes` 下一级目录；**不要**在 `plugin_updater.py` 里 import ComfyUI 节点树（会破坏单测）。
  - 铁律：`node_count` 是真实总数，`nodes` 是截断后的前 `NODE_NAME_LIMIT` 条；别用 `len(nodes)` 当计数。
  - 未搬项：「屏蔽已安装插件」在本面板会把 149 行全部清空（本面板列的全是已安装项），改由「仅显示有更新」承担筛选。
  - 验收：`tests/test_plugin_updater.py::NodeIndexTests`（3 项）、`SearchRowUiTests`（4 项）、`scratch/probe_pu_search_row.py`（8899 实机 17 项）。
- **已停用插件点卸载无效（1.49.7）**：
  - 症状：插件状态是「已停用」时，点「卸载」完全没有反应；即使有反应也只会得到一句「卸载完成：目录已改名为 .disabled」，而磁盘什么都没变。
  - 根因一（拦截）：`puSyncButtons()` 的 `selfBlocked` 里带了 `plugin.disabled`，停用插件的卸载按钮是真 `disabled`，浏览器对 `disabled` 按钮不派发 click。禁用条件现在只留「自身 / 任务运行中」——`disabled` 不等于不可操作，卸载本身就是把目录改名成 `.disabled`。
  - 根因二（假成功）：`_disable_one()` 对 `X.disabled` 早退，而 `start_job` 的卸载结束语写死「目录已改名为 .disabled」。现在返回 `already` 标记，结束语按 `already` / 改名数汇总。
  - 根因三（结论被冲掉）：卸载后 `puPoll` 会强制重读目录，`puLoad` 把状态栏刷成「插件扫描完成 · N 个目录」，刚拿到的卸载结论随即消失。读盘结束必须把 `job.message` 补回去。
  - 铁律：卸载必须幂等——已停用的目录不能再套一层后缀，只能回报「此前已停用」并给出恢复方式。
  - 铁律：`puSyncButtons()` 里的禁用条件只允许「自身」「任务运行中」；任何 `disabled` 的按钮都会静默吞掉点击。
  - 铁律：任务结论写在状态栏，任何后续刷新只要会改状态栏，就必须在刷新后回填结论。
  - 验收：`tests/test_plugin_updater.py::DisableTests`（幂等 + `already`）、`UninstallUiTests`（5 项源码护栏）、`scratch/probe_uninstall_disabled.py`（8899 实机 22 项）。
- **切换版本改成提交历史表（1.49.6）**：
  - 数据：`plugin_refs()` 多回 `versions`（`id`/`date`/`subject`/`refs`）+ `total` + `truncated`，范围是 `HEAD` ∪ 上游，`VERSION_LOG_LIMIT=200`。
  - 铁律：`%D` 装饰串只经 `_ref_decorations()` 解析，`origin/HEAD -> ...` 与裸 `HEAD` 必须丢掉，否则列表里会冒出不可切换的假条目。
  - 铁律：选中态、`is-current`、按钮 `disabled`、底部预览全部由 `puVerSync()` 一处决定；分散赋值会让键盘移动与鼠标点击跑出两种状态。
  - 铁律：行内徽章点击必须比行点击先判（`data-pu-ver-ref` 在 `data-pu-ver` 之前），否则点 `main` 会退化成「按哈希切」。
  - 验收：`tests/test_plugin_updater.py::VersionListTests`（3 项，含真实 git 夹具）、`VersionModalUiTests`（5 项源码护栏）、`scratch/probe_version_picker_layout.py`（8899 实机，含真的把 HEAD 切走再切回）。
- **状态显示被遮挡 / 报过期结论（1.49.5）**：
  - 规则：本地改动、同名未跟踪文件、两者都有，行状态与底部备注一律只报「未知」，不显示文件名、计数与原因。
  - 为什么：这些原因会被「自动 stash 保留本地改动」搬走，界面上的结论很快过期；40+ 字的长句还会撑破状态栏、把左侧任务结论挤掉。
  - 铁律：状态词只有一个来源 `UNKNOWN_TEXT`；前端 `unknownState` 必须同时挡掉 `plugin.message` 与 `dirty_files`，不许「后端说未知、tooltip 还在列文件」。
  - 铁律：`.fm-pu-git` 不许 `flex: 0 0 auto`，`.fm-pu-statusbar` 必须允许换行；`.fm-pu-state` 必须 `justify-self: stretch`；行 `.is-locked` 不许用 `opacity` 整行降透明度（会把状态一起压暗）。
  - 验收：`tests/test_plugin_updater.py::UnknownStatusDisplayTests`（5 项源码护栏）、`scratch/probe_unknown_status_layout.py`（8899 实机 18 项，含窄栏与长备注）。
- **真本地改动导致永远更新不了（1.49.4）**：
  - 症状：6 个插件一直「更新受阻」，底部能说清原因（4 本地 / 1 未跟踪 / 1 两者都有），但从来没有一次更新成功。
  - 根因：这些是真本地补丁（Whisper 的 wav 保存、zhenzhen 的子进程管理重写），与上游同文件必然撞车，
    `merge --ff-only` 只能拒绝；旧实现把「让用户自己 stash」当成解法，等于永久卡死。
  - 铁律：**本地改动不许静默丢弃，也不许因此永远卡住**。必须是「stash 保住 → 快进 → 尝试重放」，
    pop 冲突时改动留在 stash、冲突文件回退上游版本（保证插件可加载），并在结果里给出 stash 名。
  - 铁律：stash **只收冲突文件**（`-- <paths>`），不能对整个目录 `-u`，否则 Goohaitools 的 203 个素材图片
    会被一起收进去。
  - 落地：`_preserve_and_update()`、`preserve_local` 选项（默认 True）、前端 `data-pu-preserve` 复选框。
  - 验收：`tests/test_plugin_updater.py::PreserveLocalTests`（4 项）、`scratch/check_plugin_updater.py` 5a 组、
    真实 6 个插件全部快进成功（HEAD 前进、无 unmerged、入口可编译）。
- **底部汇总数字对不上 / 两类原因只露出一类（1.49.3）**：
  - 症状：6 行「更新受阻」，底部写「5 个有本地改动、2 个有同名未跟踪文件」，5 + 2 = 7 ≠ 6。
  - 根因一：`mixed`（同一插件既有本地改动又有上游新增同名文件）被「有本地改动」与
    「有同名未跟踪文件」两个桶各计一次，求和必然大于受阻数。
  - 根因二：`detail` 按 git 原始顺序 `conflicts[:6]` 截断，tracked 块排在 untracked 块之前，
    未跟踪文件永远进不了提示；用户清理完本地改动后再次更新仍被挡住，且提示不再提它们。
  - 铁律：汇总文案的计数必须互斥，**任何一行只落进一个桶**，求和 == 受阻数；
    冲突明细必须两类都露脸，不许按原始顺序一刀切。
  - 落地：`_blocked_note()`（四桶互斥）、`_conflict_detail()`（分组 + 每类上限 4 + 总数）。
  - 验收：`tests/test_plugin_updater.py::UntrackedFixGuardTests` 三项计数用例、
    `ConflictDetailTests` 五项分组用例；`scratch/probe_blocked_real_merge.py` 对 6 个真实受阻
    插件跑真 merge 并核对求和。
- **插件永远更新不了 / 受阻原因归错（1.49.2）**：
  - 症状：批量更新后 7 个插件停在「更新受阻」，底部写「7 个插件有本地改动挡住了更新」，但
    `audio-separation-nodes-comfyui` 用 `git status` 看**没有任何跟踪文件改动**，用户无从下手。
  - 根因一（假阳性）：`git merge --ff-only` 判未跟踪文件时只看路径是否存在。覆盖安装 / 手工解压
    留下的同名副本会让快进永远失败；本机该插件 15 个未跟踪文件与上游**逐字节相同**
    （`git hash-object` == `git rev-parse origin/master:<path>`），本可无损更新。
  - 根因二（归因错）：`_dirty_files()` 用 `--untracked-files=no`，与 merge 的判据不一致，
    于是把「未跟踪同名副本」报成「本地改动」。
  - 铁律：只有「未跟踪 **且** 与上游目标版本 blob 完全相同」的副本允许挪开；必须是
    `os.replace` 挪进 `<repo>/.git/fm-salvage-<ts>/`，**不能直接删**——合并成功才
    `_drop_backup()`，失败必须 `_restore_salvage()` 放回（删了而合并又失败就真的丢文件，
    实测已经丢过一次 11 个）。
  - 铁律：`blocked` 必须带 `blocked_reason`（`local` / `untracked` / `mixed`），底部汇总按原因
    分开计数；两种原因混成一句会把没改过任何东西的用户送去清理空气。
  - 铁律：`_dirty_files()` 不要解析 `status --porcelain` 的固定偏移——`_run` 会 `.strip()`
    掉首行状态位的前导空格，`__init__.py` 会被读成 `_init__.py`；用 `git diff --name-only`
    + `git diff --cached --name-only` 取路径。
  - 护栏：`tests/test_plugin_updater.py`（解析 3 项 + 文件名校验 2 项 + salvage/restore 3 项 +
    源码 4 项）、`scratch/probe_update_e2e.py` 六条链路、`scratch/probe_audio_salvage.py`
    在真实插件上验证无损快进。
- **底部「更新」按钮无响应（1.49.1）**：
  - 症状：勾选列里勾了 45 个，底部「更新」是灰的，点了没反应。两处独立死因：
    `puSyncButtons()` 里 `set("[data-pu-update]", selfBlocked)` 的 `selfBlocked` 来自
    `puSelectedPlugin()`（只认「选择插件」下拉 / 点行选中的单个），而勾选列存的是
    `puState.checked`；即使手工去掉 disabled，`update.onclick` 第一行也是
    `const plugin = puSelectedPlugin(); if (!plugin) return;`。
  - 铁律：**可用性、文案、点击处理必须共用 `puUpdateTargets()`**。它优先 `selectMode` 下的
    `puCheckedPlugins()`，否则退回 `puSelectedPlugin()`。不要再给 `[data-pu-update]` 单独写
    `!plugin` 判据，否则「勾了却点不动」立刻复发。
  - `blocked` 的语义是「确实落后，但装不上」：后端必须回传 `behind`，前端用
    `has_update = result.behind > 0`（不能拼 `&& status === "update"`），否则红标会消失、
    行也勾不上；状态词统一「更新受阻」（`STATUS_LABELS["blocked"]`）。
  - 更新任务收尾只清「已不再可更新」的 `checked`，`blocked` / 失败行保留勾选以便直接重试；
    `selectMode` 只在 `checked` 清空后关闭。
  - 护栏：`tests/test_plugin_updater.py::UpdateButtonTests`（4 项源码级断言）与
    `scratch/check_plugin_update_panel.py` 的六条实机断言（可点 / 带数量 /
    `elementFromPoint` 命中自身 / pointer-events / onclick）。
- **检查更新改为并发（1.49.0）**：
  - 瓶颈不是 git 本身，是「138 次 fetch 排队等网络」。`_run_job` 原来 for 循环逐个跑，单次 0.4~3s，本地 CPU 全程空闲。现在 check 走 `_run_check_batch()`（`ThreadPoolExecutor`，`CHECK_CONCURRENCY = 8`）；**更新 / 切换 / 停用仍然串行**——它们要写盘、装依赖、合并，并发会抢同一个仓库的 `index.lock`。
  - 并发下只有 `_JOBS_LOCK` 保护的三处共享状态：`job['results']`、`job['done']/progress/message`、`job['log']`。写这些必须 `with _JOBS_LOCK:`（不能调 `_set()`/`_log()`，它们自己会再抢同一把非重入锁）；`get_job` 的 `_snapshot()` 用的是同一把锁，所以前端轮询不会读到半行结果。
  - `_upstream_counts()` 用一次 `git rev-list --left-right --count HEAD...@{u}` 取代原来的「`rev-parse @{u}` + `rev-list`」。**不要再拆回两条命令**：Windows 上每次进程创建 30~60ms，138 个插件就是十几秒。候选顺序必须保持「`@{u}` → `origin/<branch>` → `origin/HEAD`」，与 `_upstream_ref()` 一致；`_update_one()` 仍用后者，两条路径结论必须能对齐。
  - 检查期 `env` 带 `GIT_OPTIONAL_LOCKS=0`：`git status` 不再抢锁写 index 缓存，输出不变、少一次写盘。
  - **不做检查结果缓存**（1.49.0 试过 `(目录, 本地 HEAD)` + 120s TTL，已回滚）：远端前进提交而本地 HEAD 不变时，缓存会继续报「最新」，`scratch/check_plugin_updater.py` 的「远端前进一个提交 → 必须报可更新」当场失败。检查的语义是「远端此刻」，不要用 TTL 换速度；要快就提高 `CHECK_CONCURRENCY`。
  - 护栏：`tests/test_plugin_updater.py::CheckBatchTests`（6 项：并发度峰值 ≥2 且 8×0.2s 必须远低于 1.6s、单行异常不污染其他行、缓存命中只跑一次 `_check_one`、失败跑两次、`_upstream_counts` 不许再调 `_upstream_ref`、`_run_job` 里 check 必须走批处理）。
- **可更新行整行标红（1.48.2）**：
  - 行 class：`updatable ? " is-update" : " is-locked"`，`updatable` = `puIsUpdatable()`（`has_update === true`）。
    **只标真的落后于上游的行**；未检查 / 已最新 / 自身 / 非 Git 行不带该类，样式完全不变。
  - CSS 两段拆开写：背景与左红条放在 `.is-selected` **之前**（选中态仍用自己的蓝底蓝条），
    文字颜色放在 `.is-checked` **之后**并带 `!important`——`边界顺序反了就会出现「选中行变红底」
    或「名称没变红」两种半成品。五列同色：`.fm-pu-name strong` / `.fm-pu-name em` / `.fm-pu-url` /
    `.fm-pu-ver` / `.fm-pu-date` / `.fm-pu-state` 全部 `#ff6b81`。
  - 单插件检查的汇总文案修掉了「屏幕 3 行红字 + 状态栏写全部已是最新」的矛盾：
    `len(results) == 1` 时报「<插件名>：有更新 / <状态词>」，只有多插件批量检查才用「共 N 个可更新」。
  - 回归：`check_plugin_update_panel.py` 断言「`is-update` 行与『有更新』状态行一一对应」+
    「标红行五字段 `color` 只有一个取值」；状态词判断兼容 `有更新`，否则 1.48.1 之后批量用例永远 SKIP。
- **状态列改为纯文字 + 完整网址（1.48.1）**：
  - `_check_one()` 的 `status_text` 只剩一个短词：`有更新` / `最新` / `本地领先` / `检查失败` / `无远端`。
    **落后数、领先数、本地改动数都不要拼回状态词**——它们分别走 `behind` / `ahead` / `dirty_files`，
    由前端 tooltip 与「数据模式」呈现。拼回去会让固定宽度的状态列长短参差，也让筛选文案没法统一。
  - 前端状态格按参照截图：纯文字、无背景/边框/圆角；`is-update` 用 `#ff8fa3` 标「有更新」，
    其余沿用 `is-ok` / `is-warn` / `is-err` / `is-info` / `is-muted` 的纯文字配色。
  - 网址列不再剥 `https://` 前缀，完整地址显示、超宽用 CSS 省略号，完整值放 `title`。表头「状态」左对齐。
  - 空态有两种合法文案：还有插件没检查过 → 「还没有检查过更新：先点…（N 个插件待检查）」；
    全查完且都最新 → 「所有插件都是最新的」。`scratch/check_plugin_update_panel.py` 两者都认。
  - 全量基线（2026-11-30，138 个 Git 插件，8899）：5 分 18 秒，**47 可更新 / 88 最新 / 3 检查失败**。
    失败项 `ComfyUI-ReActor`、`ComfyUI-YCNodes-MiniMax-H3`（schannel TLS 握手）、
    `SelfLiftH3Sampler`（origin 要交互式用户名，`terminal prompts disabled`）。
    失败一律按行隔离成「检查失败」、`has_update` 保持 `None`，**不会被算进可更新、也不可勾选**。
- **「无法更新」修复与批量更新（1.48.0）**：
  - 根因：`_update_one()` 用 `_is_dirty()` 做**一刀切预跳过**。插件运行时改写自己仓库里的 `config.json`
    （LG_HotReload / Apt_Preset / mixlab …）会让目录长期为脏，这些插件因此永远更新不了，
    界面表现是「点更新没反应」。本机 139 个 Git 插件里 16 个落在这个坑里。
  - 修法：删掉预跳过，把判断交给 `git merge --ff-only`——它只在「本地改动的文件也被上游改动」时拒绝。
    不冲突时照常快进并在结果里写「本地改动 N 个文件已保留」；真冲突返回 `blocked` + `conflict_files`。
  - **硬约束：不要再给 `_update_one` 加「脏了就 return」**。`tests/test_plugin_updater.py::test_update_never_pre_skips_dirty_tree`
    会扫源码拦下来。要保护用户改动，靠 git 自己的拒绝，不靠猜。
  - `has_update` 是筛选 / 勾选 / 批量更新 / chip 计数的**唯一判据**（`puIsUpdatable()`），
    未检查时为 `None`（不是 `False`），否则「仅显示有更新」一勾上整张表就空，看起来像坏了。
  - `批量选择更新` 是两段式：先摆勾选列并预选全部可更新项（按钮 →「更新已选（N）」），再点才执行；
    表头全选只作用于「当前可见且可更新」的行。
  - 表格行改为 `div[role=button]`（button 里不能嵌 checkbox），表头列用 `.fm-pu-head-*` 类名定位，
    **不要再用 `nth-child`**：勾选列一出现序号就整体后移。
  - 验收：单测 315 项；`scratch/check_plugin_updater.py` 33 项；`scratch/probe_update_e2e.py` 三路径；
    `scratch/check_plugin_update_panel.py` 8899 实机（含真跑一次批量更新）。
- **缺失插件勾选修复与「插件节点更新」板块（1.47.0）**：
  - 红框缺陷：`wfRows()` 里 `enabled = Boolean(repoUrl) && …`，而「来源未知」的行本来就没有 `repo_url`，
    复选框因此被 `disabled`；disabled 的 `input` 不派发 click，点击落到行元素只触发「选中行」，
    表现出来就是「勾不上 → 底部按钮永远灰 → 点安装没反应」。**判据不能只看 `repo_url`**：
    有 GitHub 备选就说明这一项装得动，勾选动作本身就该等于「采用备选」。
  - 修法：`wfRows()` 增 `fallback` / `effectiveUrl` / `adopted`，`enabled` 改用 `effectiveUrl`；
    勾选时若尚无来源就 `wfSetRow(key, { candidate: fallback, checked: true })`，行内渲染「来源：<仓库名>」；
    `wfInstallChecked` 对「已勾选未采用」的行统一补采用，避免 enabled 与 repoUrl 再次分叉；
    无候选的行仍锁住，但点行会在状态栏说明原因（不再是无反馈的死区）。
  - 新板块：序号 2「插件节点更新」，前端为 `puState` / `puRender` / `puRenderSelect` / `puStart` / `puPoll` /
    `wirePluginUpdates`，样式为 `find_models.css` 的 `fm-pu*`；列宽集中在 `--fm-pu-cols`，窄栏只改这一处变量。
  - 后端 `plugin_updater.py`：`list_plugins` 纯文件读取（149 个目录 0.45 秒）；`start_job` 起线程跑
    `check / update / switch / uninstall`，`get_job` 供前端 500ms 轮询；`plugin_refs` 列标签与远端分支。
  - 硬约束：**只快进、不 reset**（插件目录可能有用户改动）；卸载只改名成 `.disabled`、绝不删除；
    `resolve_plugin_dir` 拒绝 `../`、子路径与不存在的目录；`SELF_PACKAGE` 不参与更新与卸载；
    任何 `git fetch` 级别的批量操作必须走 job 轮询，不能同步返回（前端 60 秒超时）。
  - 验收：`tests/test_plugin_updater.py` 16 项；`scratch/check_plugin_updater.py`（临时 bare 远端 27 项断言：
    检查 / 可更新识别 / 快进 / 脏跳过 / 切版本 / 停用 / 越界 / 自身）；`scratch/check_plugin_update_panel.py`
    （8899 实机：板块序号 1-2-3、五列表头、工具条与操作区按钮、选行同步、数据模式、过滤、刷新，
    以及图 1 那个工作流勾选后底部按钮变「一键安装缺失插件（1）」、行内来源落到 `rgthree-comfy`、预检接口解析通过）。
- **历史归档清退与二次复查（1.46.1）**：
  - 删除 `.workbuddy/cleanup-archive-2026-11-27.tar.gz`（2.6 MB）。**这是本机唯一一处明文夸克登录态**：
    `_cookie.txt` / `_cookie_fresh.txt` 内含 `ctoken` / `__pus` / `__puus` / `b-user-id` / `grey-id` / `__kp`，
    拿到即可直接登录。归档里还有 42 个日志与临时探测文件、2 个 `preview_quark_auth*.html`、以及
    `backup/findmodels-20261126-091913/`（249 KB 的 11-26 代码全量备份，已被仓库 48 个提交完整覆盖）。
  - **以后不要再把 Cookie 落到工作区文件里再打包存档**。夸克登录态的唯一落盘位置是插件的 `quark_auth/<key>.json`
    （AES-256-GCM 或 HMAC-CTR 加密，`.key` 由 DPAPI 包裹），明文 cookie 只应在内存里传给 `--save-cookie` 后立即丢弃。
  - 复查并确认无需处理的项：插件仓 `models/`（6 个空子目录、0 文件，代码里没有任何 `mkdir` 创建它，
    只有 `find_models.py:1105` 读 `root/"models"/alias`；`.gitignore` 已排除且 `PROJECT_HANDOFF.md` 登记为运行时目录，
    保留）；`custom_nodes/` 下无 `.disabled` / `.replaced-*` / `*.bak` / `*.old`；ComfyUI 主目录无 `*findmodels*` 杂项；
    `E:/Project/AIGC/ComfyUI/custom_nodes/ComfyUI_FindModels` 是同一份目录（同一 `.git`），不是重复副本。
  - 按用户要求保留、不视为垃圾：工作区 5 份分析/报告 `.md` 与 `quark_autofetch.py`（`TE启动器-节点安装改造方案.md`
    是 `node_installer.py` 的设计依据）、`.workbuddy/memory/` 的记忆与日志。
  - 本版仓库侧无代码改动，只为留档复查结论；逐项原因见 `scratch/CLEANUP-2026-11-29.md` 的「第二轮复查」段。
- **页签提示文案与工作区整理（1.46.0）**：
  - 四页签摘要栏的提示语由 `TAB_SUMMARY_HINTS` 统一提供（`web/find_models.js`），`setActiveTab()` 调
    `syncSummaryHint(panel, tab)`，`applyMatch()` 不再写死同一句话。**只在摘要栏处于 `.fm-summary-ok` 时改写**：
    扫描失败时那里是红色错误消息，切页签不能把它盖掉（`scratch/check_tab_summary_hints.py` 覆盖此用例）。
  - 整理范围是「能否复用于回归验证」。`scratch/` 由 187 文件 / 38 MB 降到 20 文件 / 444 KB，逐项删除原因见
    `scratch/CLEANUP-2026-11-29.md`；插件仓本体无 `.bak` / `.orig` / `.tmp` / `.log`，只有 `__pycache__/` 属运行期产物。
  - **保留项不要删**：`scratch/check_*.py`（11 个回归脚本）、`audit_model_gaps.py`、`e2e_scan_named.py`、
    `e2e_folder_entries.py`、`replay_music3_vae.py`、`make_quark_lnk.py`、`cleanup_dedupe_quark.py`、
    `dump_object_info.py`，以及 `scratch/frontend-missingmodel/`（内置前端 1.59.15 的 TS 抽取，识别逻辑的对齐基线）。
  - `object_info.json`（约 14 MB）是可再生缓存，不再长期保留：缺失时 `scratch/dump_object_info.py` 从运行实例拉取，
    `e2e_scan_named.load_object_info(base)` / `replay_music3_vae.py` / `audit_model_gaps.py` 都会自动补。
  - 历史版本记录里提到的 `shot_quark_libs.py`、`preview_quark_libs.js`、`e2e_install_core.py` 等一次性脚本
    已随本次整理移除，条目内容保持当时的验收事实不改写。
- **仓库整理与冗余清理（1.45.0）**：
  - `quark_client_fetch.py` 的 `_client_windows()` / `_post_to_windows()` 曾各存两份且逐字相同（前一份永远被后一份覆盖），
    已删除前一份 40 行；两份实现无差异，窗口枚举失败时的 `log()` 文案与返回值均未变。
  - 无用导入已清：`quark_client_fetch.py` 的 `import re`、模块级 `import aiohttp`（`_cdp_eval_async()` 内仍局部导入，
    删掉模块级导入后 aiohttp 缺失不再连带模块整体导入失败）；测试里的 `_quark_candidates`（第 332 行用 mock 字符串）、
    `import time`。
  - `__pycache__/` 属运行期产物（`.gitignore` 已排除，ComfyUI 热重载会即时重建），清理后不作为交付内容。
  - 判定为「不是垃圾」的保留项与理由见 `PROJECT_CONTEXT.md` 1.45.0 条目；复核脚本 `scratch/check_repo_refs.py`。
- **缺失模型识别改按 ComfyUI 组合框语义（1.44.0）**：
  - 判据顺序只看 `model_finder.match_reference()`，**第一条永远是控件选项**：前端把 `widget.options.values.includes(value)`
    算成 `option_exact` 随载荷上送，`True` 即 `installed`（ComfyUI 的 `missingModelScan` 就是这么判的）。
    **不要**再退回「`normalize_path` 后比文件名」当主判据：Windows 上 `get_filename_list` 返回反斜杠，把 `\` 和 `/`
    抹平会把 `krea2\…`（目录名小写）这类真的加载不出来的写法判成已就绪，用户看到的是「识别不到／识别错了」。
  - `option_exact=False` 时 `strict_literal=True`，同相对路径但要 `name == literal` 才算 installed，否则
    `adaptable` + `reason="path_spelling"`，建议值取 `option_alt`（下拉选项里的正确写法）。
    没有选项证据时 `strict_literal=False`，沿用旧的归一化比对——老单测与老调用方行为不漂移，这是刻意的。
  - `_reference_categories()` 别名分类优先、其余已注册分类兜底；`load_installed()` 必须保留后端原始写法。
    自建目录（`seedvr2`、`custom_nodes/…`）命中时判 `adaptable` + `reason="category_mismatch"`，不给「缺失」。
  - 旁路（mode 4）/ 静音（mode 2）节点照收，`Reference.inactive=True`，汇总进 `models_inactive` 与
    `summary.inactive_unresolved`；前端 `.fm-inactive-models` 灰字提示。**不要**改回「遇到 `active:false` 就 return」，
    那会让整组 lora 一声不响地消失。
  - 同文件去重：`resolved_models` 按 `(category, basename)` 屏蔽重复，但 `path_spelling` 不参与——
    别的节点写对了不代表这一处能加载；`_match_local_models()` 对该类引用恒置 `needs_relink=True`，界面才给「改用正确写法」。
  - 前端采集口径：`collectGraphNodes()` 递归子图（id 拼 `容器:内部`），`connectedWidgetNames()` 剔除已连线控件的值，
    `combo + MODEL_FILE_EXTENSIONS` 即纳入。本前端**没有全局 `app`**，CDP 里要 `await import('/scripts/app.js')`。
  - 验收：`tests/test_model_finder_matching.py`（19 项）、`scratch/audit_model_gaps.py <base>`（30 个工作流真值比对，
    改造前 FN 19 / FP 5 → 改造后 FN 0 / FP 5 且全是「待改指向」）、`scratch/check_model_states.py <base>`（6 态）、
    `scratch/check_model_recognition.py <base>`（8899 + CDP 实机，导出 `scratch/model_recognition.png`）。
  - **旧下拉**（文件是页面加载之后才下好的）：后端在 `match_reference()` 里对「字面相等、但控件选项里没有」返回
    `option_stale`，`analyze()` 汇总成 `stale_options`；前端 `adoptStaleComboValues()` 按 ComfyUI 自己的
    `addToComboValues` 语义把值 push 进 `widget.options.values`。**不要**改用 `app.refreshComboInNodes()`：
    它只调 `reloadNodeDefs()`，不会重写已创建控件的 `options.values`（实测改了不生效，红框不会消失）；
    也不能因此判「缺失」——文件就在后端文件列表里。验收 `scratch/check_stale_combo_refresh.py`（人为摘选项 → 扫描 → 选项回填）。
  - **内嵌元数据**：`properties.models` / `graphData.models` 只要 `name` 是字符串就收（不再要求 `directory`），
    再由 `_enrich_with_metadata()` 按文件名回填 url / hash / hash_type / size（同名多条优先同目录）。
  - **扩展名**：扫描判据用 `SCAN_MODEL_EXTENSIONS`（8 个，与内置 `MODEL_FILE_EXTENSIONS` 一致）；
    `MODEL_EXTENSIONS`（含 `.pt2`/`.pkl`）只给本地索引与下载匹配用，两者不要合并。
  - 内置实现的原始 TS 源码（sourcemap 抽取，`comfyui_frontend_package@1.59.15`）放在
    `scratch/frontend-missingmodel/`：`missingModelScan.ts` / `missingModelPipeline.ts` / `modelRequirements.ts` /
    `missingNodeScan.ts` 等，作为后续对齐的比对基线。
- **两个板块 + 外部模型库三个动作（1.43.0）**：
  - 板块：`缺失节点安装` 页现在是 `.fm-block` × 2，标题行统一用 `.fm-block-head`（`.fm-block-index` 序号 +
    `.fm-block-copy` 标题与说明 + 右侧动作 / `.fm-wf-chip`）。第 1 块含镜像工具条、安装选项、进度条与 `.fm-node-list`，
    第 2 块就是 `.fm-wf`。**旧版 `.fm-section-toolbar` 已从该页签删掉**——标题行只留一份，不再出现「工具条在上、标题在下」；
    `[data-section-count="nodes"]`、`[data-action="install-missing-nodes"]` 现在都在第 1 块标题行里，查询路径没变。
    两块外壳共用 `.fm-block`（padding 12px、同底色同边框），间距只由 `.fm-block + .fm-block` 给，**不要**再给 `.fm-wf` 单独写 margin。
  - 外部模型库行：`.fm-external-path`（`flex:1 1 200px`）+ `.fm-external-actions`（`flex:0 1 auto; min-width:0; flex-wrap:wrap`，
    按钮 `white-space:nowrap`）。**不要**把 actions 改回 `flex:0 0 auto`：340px 窄栏时三个按钮会顶出卡片右边界。
    分类未知时只给「定位到当前模型」加黄字提示，剪切/复制不出现（后端也没有可写目标）。
  - 后端：`_transfer_external_model(..., action)` 是唯一实现，`_move_external_model()` 只是 `action="move"` 的包装
    （既有单测仍调它）；`copy` 用 `shutil.copy2` 且**源文件保留**，复制失败要删掉半截目标文件，否则下次会被当成「已存在的模型」。
    定位走 `explorer /select,"<绝对路径>"`：传字符串命令行走 CreateProcess，路径整体带引号；explorer 退出码恒为 1，
    不能拿它判成败；非 Windows 直接拒绝。
  - 验收：`tests/test_download_helpers.py` 新增 4 项（复制保留源、目标已存在时拒绝且源文件不动、`/select` 命令拼接、
    外部目录外路径拒绝定位）；`scratch/preview_external_actions.js`（抽真实 `externalCandidatesHtml` + 真 CSS，600px / 340px 两档）；
    `scratch/check_node_blocks.py`（8899 实机：页签文案、两板块序号与标题、上下顺序、宽度一致、按钮与计数在标题行内、
    工具条排在标题之后、旧 `.fm-section-toolbar` 已移除、窄栏标题行换行）。
- **工作流识别安装（1.42.0）**：「缺失节点」页最下方那块三栏模块，处理「画布没打开、但手上有别人发来的工作流」。
  - 位置：`.fm-node-list` **之后**、同一个 `nodes` 页签里，不新开页签（用户明确要求「在缺失节点下方」）。
  - `workflow_files.py` 只认两个根：`folder_paths.get_user_directory()/default/workflows` 与 `.../workflows`；
    `MAX_WORKFLOW_FILES=400`、`MAX_WORKFLOW_BYTES=32MB`，跳过隐藏目录与 `__pycache__`。
    `parse_workflow()` 同时吃 UI（`{"nodes":[…]}`）与 API（`{"1":{"class_type":…}}`）两种格式；
    `definitions.subgraphs` 与 `extra.groupNodes` 里的 `type` 是工作流自带的本地类型，**必须先剔除再判缺失**，
    否则每张带子图的工作流都会凭空多出几个「缺失插件」。原始节点全都没有类型字段时抛 `WorkflowError`，不能静默返回空。
  - 读文件的两个入口都要设闸：`rel` 只能在根目录内（`_resolve_workflow_path` 用 realpath 比对）；
    `path` 必须命中 `_PICKED_WORKFLOW_PATHS`——那是「系统文件对话框里用户亲手点过的绝对路径」白名单（最多留 20 条），
    否则任意 HTTP 调用都能拿这个接口读本机任意 JSON。
  - 识别链路复用现成的：`missing_workflow_node_types` → `_missing_node_packages` → `_missing_node_candidates`
    → `_order_node_candidates` → `installed_plugins`。**自动勾选只给有依据来源的项**
    （`source != "github_search"` 且 `exists is not False`）；搜索猜出来的保持「来源未知」，
    行内给虚线按钮「备选：<仓库短名>」，点一下才转「备选来源」并勾上（`wfSetRow(key, {candidate, checked:true})`）。
  - 状态一律是前端 `wfInstall.rows`（Map，key 为 package.key）里的运行时覆盖，`wfStatusOf()` 统一算，
    **不要**在后端或渲染里伪造「已安装/安装完成」。批量安装照样过 `precheckInstall()` +
    `startPluginInstall({overwrite:false})`，已存在的标「已存在」不重复装；`bulkInstallInProgress` 让
    `finishPluginInstall` 跳过逐项热加载，整批结束统一 `activateInstalledPlugins`。
  - 与工具条共用状态：救援模式、自动装依赖、镜像下拉都是 `syncNodeToolbar` / `setNodeMirror` / `applyMirrorToDom`
    那套，模块里的控件只是代理，**不要**另建一份模块级开关。
  - 三个滚动区（工作流列表 / 插件列表 / 缺失行容器）在还能下滚时底部渐隐：`wfMarkScroll()` 维护
    `is-scrollable` / `is-at-end`，由滚动事件（capture）+ `MutationObserver` 触发；列表不够长时不能加 `is-scrollable`，
    否则最后一行会被渐隐盖住。
  - `@container (max-width:520px)` 三栏转竖排；≤340px 再收表格列与标题行。窄栏断言见 `judge_narrow`。
  - 验收：`tests/test_workflow_files.py`（11 项）、`tests/test_workflow_inspect.py`（5 项）、
    `scratch/check_workflow_install.py`（8899 实机，含 `paneSpill` 各栏不越界、渐隐状态、指派/备选/同步/搜索）。
    截图必须走「导出 DOM 快照 + 真 CSS 再截」——headless 的 `Page.captureScreenshot` 对 `position:fixed` 面板交旧帧
    （`FM_WF_SNAPSHOT` / `FM_WF_SNAPSHOT_NARROW`）。
  - 这三个接口是 Python 侧新增的，**8898 没重启前前端会提示「识别接口还没生效」**。
  - 批量安装（`bulkInstallInProgress`）里 `startPluginInstall` 不再弹「确认安装」：那一路已经逐项预检，
    命中重复就标「已存在」跳过。中途弹模态会把整批卡住等人点。
  - 「确认安装」弹窗的关闭路径在 1.42.0 加固：`bindInstallConfirmWatch()` 只绑一次，挂在 document
    捕获阶段的 `keydown(Esc)` 与 `pointerdown`——点卡片外任意位置都等于「取消安装」。
    **不要**把关闭逻辑只留在弹窗按钮上：按钮监听一旦丢了、或者上面盖了别的浮层，点击就再也到不了它们，
    表现就是「弹窗关不掉、点了没反应」。重复触发时先 `settleInstallConfirm(false)` 结掉上一路，
    否则上一个安装按钮会永远停在「正在检查已安装插件…」。验收 `scratch/probe_install_confirm.js`
    （抽真实代码 + 真 CSS，13 条用例，含监听丢失与浮层遮挡两个复现场景）。
- **重复节点提示（1.40.0）**：判据在后端 `node_installer.duplicate_plugin_groups()`——并查集把「`duplicate_name_key()`
  归一后同名」与「`git` origin 指向同一仓库」的目录合并成组，`installed_plugins()` 顺带返回 `duplicates` /
  `duplicate_count`。归一化只剥明确副本痕迹（`.disabled`、`.git`、`-main`、`-master`、`- 副本`、`-copy`、
  `-old`、`-bak`、`(n)`），**不要**剥普通数字后缀，否则 `ComfyUI-Flux-2` 与 `ComfyUI-Flux-3` 会被误判重复。
  前端只在 `loadInstalledPlugins()` 拿到清单后调 `maybeShowDuplicateDialog()`：先弹 `#fm-duplicate-dialog`
  （挂 `body`、`z-index:1300`，样式参考安装确认框），关掉后 `[data-duplicate-banner]` 常驻在节点页顶部可重开；
  `duplicateDismissedSignature` 记住已确认的那批目录，同一批不重复弹，目录变了才再弹。
  验收：`scratch/check_duplicate_dialog.py`（CDP 拦截 `/findnodes/plugins` 注入 2 组重复，实测弹窗/横幅/关闭/重开/Esc，
  不写 `custom_nodes`）、`scratch/preview_duplicate_dialog.js`（静态两档）。
- **进度条（1.37.0 / 1.38.0 改版）**：「缺失节点」页的进度显示拆成两处兄弟节点，都只做展示、不改安装链路：
  - 名称行 `[data-node-progress-head]`（`.fm-node-progress-head`）放在安装选项卡片内，**夹在
    `.fm-install-note` 说明与 `.fm-install-row` 自定义仓库输入行之间**；
  - 轨道 `[data-node-progress]`（`.fm-node-progress`）放在卡片**外侧**、节点列表上方，与卡片等宽，
    不再带卡片边框/padding（只留 `margin:-4px 0 10px`，实测距卡片底边 8px）。
  因为两者不再互为祖先，`is-active / is-done / is-failed` 必须**同时**加到两个元素上，否则只有一半会变色；
  改样式时不要再用 `.fm-node-progress .fm-node-progress-head` 这种后代选择器。
  `.fm-node-install-options > div` 那条两列栅格已收窄为 `> .fm-install-row`，名称行是普通块级 flex 行，
  否则会被栅格挤成两列。三个入口不变：`startPluginInstall` 置 `primaryInstallKey` 并从 0% 显示；
  `refreshInstallJobs` 每轮轮询后统一调一次 `renderNodeInstallProgress()`；`finishPluginInstall` 推到 100%
  转 `is-done`。数据只读 `nodeActivities` 里的 `percent / message / stageLabel`，**不要**加 `setInterval`
  假动画——没有后端进度就停在原地。失败态显示「阶段：X」+ 原话；完成/失败停留 10 秒后自动隐藏。
  批量安装时进度显示跟着「当前正在装的那个包」走，其余任务看「下载任务」页签。
  验收：`scratch/preview_node_progress.js`（切出「安装选项卡片 + 卡片下方轨道」整段真实 DOM，四态静态预览）
  + `scratch/check_node_progress.py`（CDP 实测：`headBelowNote/headAboveRow` ≥0、`barBelowCard` 0~16、
  `barWidthRatio`≈100）。
- 安装是后台任务，不要在路由里同步等结果（前端 `fetchApi` 60 秒超时，`git clone` + `pip install` 常超过）：
  - `POST /findnodes/install` 立即返回 `{status, job}`，同一 `plugin_id`/`repo_url` 已在跑时直接复用该任务；
  - `GET /findnodes/install/jobs` 返回当前访问者的任务，界面每 750ms 轮询；
  - 进度分段：准备 2-5%、克隆/更新 5-58%、依赖预检 58-62%、装依赖 62-86%、`install.py` 87-92%、
    `pip check` 95%、启用目录 98%、完成 100%；
  - 百分比有真实依据：克隆读 git `--progress` 的 `Receiving objects` / `Resolving deltas`，
    依赖阶段用 `pip install --dry-run` 输出里的 `Would install ...` 包数作分母，`Collecting xxx` 计数作分子；
  - `progress_reporter` 保证百分比单调不回退（解包阶段 git 会把百分比从头数第二遍）。
- `_existing_repo` 直读 `.git/config` 里的 `origin` 地址，不再逐个跑 `git remote get-url`
  （145 个目录实测 12.5 秒 → 0.16 秒）；只有 `.git` 是文件或读不出配置时才退回 git 命令。
- 页签最上方工具条（1.28.0 起；1.29.0 上移到顶部作为镜像切换入口；1.30.0 取消节点级镜像）：
  - **镜像下拉（唯一配置点）**：`findmodels.nodeMirror` 记在 localStorage；决定所有卡片的复制图标、
    `打开仓库` 与克隆命令用哪个地址。极狐（gitcode）路径带随机短码，只能跳搜索页，克隆退回官方。
    **节点级镜像已移除**：卡片内不再渲染 `repoMirrorHtml`（`data-mirror-key` / `data-copy-repo-url` 全部删掉），
    `repoRowHtml` 的 `[data-node-repo-mirror]` 只显示继承来的镜像名；`applyMirrorToDom` 遍历
    `[data-node-repo-card]` 统一改写来源标签、复制地址与打开链接，所以切换一次全部节点同步跟随。
    下拉右侧 `.fm-node-mirror-state` 徽标即切换结果（1.31.0 起 `镜像已切换：<来源>`，取代原来的
    `克隆已生效` / `仅跳转搜索` 文案，极狐仍用黄色边框区分不可克隆）。徽标 `width:156px` 定宽 +
    单行省略，实测六种镜像（GitHub 官方 / 极狐 / gh-proxy / gh.qninq / ghfast / gh.llkk.cc）
    `toolbarHeight=84.8 / listTop=298.3 / badgeWidth=156` 全等且无截断；切换只换徽标文字 +
    `fm-mirror-flash` 光晕，已不再写 `.fm-summary`（原来那一行「镜像已切换：…」就是列表跳动的来源）。
    两个开关包在 `.fm-node-checks` 里整体换行，窄面板不会一分为二。
  - **救援模式**：`install_plugin(..., rescue=True)` → 强制跳过依赖与 `install.py`，新克隆目录落盘为
    `<name>.disabled`，返回 `rescue/disabled/restart_required=false`；前端不把它算作已解决、不触发重启。
  - **屏蔽已安装插件**：`GET /findnodes/plugins`（`installed_plugins()`）读 `custom_nodes`，按 `.git/config`
    的 origin 得到 `owner/repo`，含 `.disabled`；前端据此把已落盘的包从缺失列表里隐藏并提示需重启。
  - **刷新插件列表**：重读目录 + 清空 `nodeCandidatesCache` / `nodeCandidatesInFlight`，按钮变「已刷新」1.8 秒。
  - 走镜像克隆成功后必须 `git remote set-url origin <官方地址>`，否则下一次「是否已安装」判断和更新都匹配不到。
- **安装后热加载（1.31.0，取代自动重启）**：自动重启机制已整体删除（`data-install-autorestart`、
  `autoRestartAfterInstall`、`restartComfyForPlugin`、`/api/manager/reboot` 轮询全部移除），
  改为 `POST /findnodes/activate`：`resolve_activation_target()` 把路径钉在 `custom_nodes` 一级子目录
  （拒 `.disabled` / 嵌套 / 越界 / 缺 `__init__.py`），再 `await nodes.load_custom_node(path)`，
  并用 `importlib.invalidate_caches()` 让刚 pip 装的依赖可导入。`/object_info` 每次请求都遍历
  `NODE_CLASS_MAPPINGS`，所以注册后立即可读；插件带 `WEB_DIRECTORY` 时补挂 `/extensions/<name>` 静态路由。
  前端拿 `/object_info/<type>`（`cache: no-store`）→ `app.registerNodesFromDefs` 增量注册 →
  `repairMissingNode` 把 `has_errors` 的占位节点按 `last_serialization` 重建：id/位置/标题/widget 值保留，
  link id 挂回新槽位（节点 id 不变，图里的连线不用改指向），不走 `graph.remove` 以免连带删连线；
  槽位对不上或 `configure` 抛错时一律放弃改动，绝不半途改图。

### 4.6 下载安全

- 只有远程文件名与缺失模型文件名完全一致时才允许直接下载。
- 只接受允许列表中的 HTTPS 主机，拒绝未知主机、HTML 错误页和 Git LFS 指针。
- 下载目标必须是已注册的官方模型分类目录。
- 支持暂停、Range 续传、重试、取消、速度、已耗时和剩余时间。
- 面板关闭后任务继续；重新打开后从后端任务状态恢复。
- 默认两个夸克分享库（设置页可增删，落盘 `quark_libraries.json`；改动后索引自动重建）：
  - `https://pan.quark.cn/s/fb913d649b18`
  - `https://pan.quark.cn/s/4680ac866516`
- 只接受 `https://pan.quark.cn/s/<id>` 形式的链接，其他域名/非分享页拒绝；同名库按顺序去重。
- 夸克公开分享受权限、token 和限速影响；可选登录 Cookie 仅保存在本地忽略文件中，绝不能提交。
- 夸克失败时回退到文件名完全一致且可验证的 Hugging Face/Civitai 来源。

## 5. 已完成功能

### 模型

- checkpoints、LoRA、VAE、ControlNet、text encoders、diffusion models、embeddings、upscale、检测模型、LLM 等分类识别。
- WanVideo、FantasyTalking、InfiniteTalk、多 LoRA 和 Llama-cpp/mmproj 案例。
- 本地精确文件名匹配和路径修正。
- 外部模型库多层精确搜索、大小显示和官方目录迁移。
- 迁移、下载或加载后立即移出缺失列表。
- 模型名复制、引用节点定位和下载来源查询。
- 本地模型候选仅接受不区分大小写的完全同名文件，固定显示为 `99%`；相似名不再提供自动加载。
- 未知分类会结合节点 `INPUT_TYPES`、动态 `folder_paths` 注册、本地候选分类和外部目录提示解析官方目录。

### 节点

- 读取 `aux_id`/`ver`，按插件包分组。
- 扫描后自动按节点名在 GitHub 定位仓库，卡片显示 `owner/repo`、星数与描述，复制图标一键复制官方地址，镜像可逐项复制。
- 定位节点、重新查找候选、GitHub 搜索、自定义链接安装。
- `requirements.txt` 安装开关和依赖冲突保护。
- 节点安装任务显示分阶段绿色进度条。
- 已验证 `AudioDurationToFrames` 可归入 `syq890610-crypto/Comfyui-Mk-tools`。

### UI 与生命周期

- 顶部运行栏“查找模型”按钮。
- 默认不弹出，点击后挂载到 ComfyUI 原生右侧 SplitterPanel。
- 缺失模型、缺失节点、下载任务、设置四个独立页面。
- 关闭后可再次打开，下载任务不停止。
- 工作流切换触发快速本地扫描，随后异步补充外部候选信息。
- 夸克设置页动态显示全部已配置分享库状态（数量随配置变化）并支持连接检测；搜索会分页递归至深层目录。
- 设置页把这两个列表做成上下两行的入口（`[data-folder-entry]`）：第一行「外部模型库」、第二行
  「本地扫描目录」，两行等宽左对齐（`.fm-folder-switch` 单列网格）。两个入口都只切换面板
  （`selectFolderSection` + `showLocalSection`），**切换视图绝不发起扫描**；面板同一时刻只展开一个。
- 扫描结果面板 `[data-local-scan]` 由 `renderLocalScan()` 统一渲染：idle（有目录但没核查过）/
  running / done / error 四态，done 给「已确认就绪、待改指向、仍缺失、根目录」四项计数 + 命中文件名。
- `runLocalScan()` 走轻量接口 `POST /findmodels/local-scan`：只做 analyze + 本地匹配，不查外部库、
  不联网（实测 1~2 秒；完整扫描 4~6 秒）。只在「重新扫描」「重试」「增删扫描根目录」时调用；
  已确认就绪的模型会触发一次快速扫描刷新主列表，不再跑完整扫描。
- 结果有效性：`localScanState.signature` 记录产生结果时的工作流签名，与 `observedWorkflowSignature`
  不一致时面板标注「工作流已变化，以上数字来自上次扫描」，只提示不自动重扫。
- 目录行排版与卡片说明文字共用 `--fm-folder-font-size` / `--fm-folder-line-height`（13px / 1.6，
  与面板正文同字号），路径用 `--fm-muted`；模型库链接同样 13px，不再单独缩小。
- 旧进程兼容：`POST /findmodels/local-scan` 是热重载后新增的路由，未重启的进程里不存在，
  任何未注册的 POST 都会得到 `405 Allow: GET,HEAD`。`runLocalScan()` 捕获 404/405 后退回
  `POST /findmodels/scan`（`quick:true`），并在结果面板用黄字说明「重启后即可只扫本地目录」。

### 模型库默认值与启动自动检测（v1.35.0）

- 默认列表为空：`QUARK_MODEL_LIBRARIES = ()`，`_quark_libraries()` 在配置缺失或损坏时返回 `[]`
  （不再回退到内置链接）；`quark_client_fetch.load_libraries()` 在未注入 `LIBRARIES_OVERRIDE` 时同样返回空。
- 只存本机：`quark_libraries.json` / `quark_library_check.json` 均已加入 `.gitignore`，不进仓库、不上传。
- `POST /findmodels/quark-libraries` 的 `op=reset`（兼容旧前端）/ `op=clear` 现在表示「清空列表」，
  前端按钮文字为「清空列表」，需要二次确认（3 秒内再点）。
- 启动检测：`_start_library_check_thread()` 在模块加载时起一个守护线程（`sys` 标记防热重载重复启动），
  延迟 8 秒后 `asyncio.run(_run_library_check("startup"))`；`_probe_library_links()` 逐个 POST
  `/share/sharepage/token`，`_library_probe_reason()` 把失败翻译成「需要提取码 / 链接已失效 / 网络异常」。
- 结论展示：`_quark_library_payload()` 把 `link_check` 与每个库的 `reachable/reason/checked_at` 一起下发，
  `renderLibraryCheckLine()` 渲染「启动时自动检测：N 个链接全部可访问 · 3 分钟前」，失败库给原因 tooltip；
  添加链接成功后自动触发一次 `refreshLibraryCheck()`。

## 6. 本轮未提交优化

本轮优化已经完成并同步到实际插件目录，但尚未提交 Git：

- 删除 3 个无调用 Python 助手函数。
- 删除 4 个前端未使用的旧 HTTP 兼容接口。
- `install_market_plugin` 重命名为准确的 `install_plugin`。
- 删除无效 `panelUserOpened` 状态和 `render` 的无效参数。
- 删除错误的第三个夸克兼容链接，仅保留用户指定的两个分享库。
- 将多轮叠加的 CSS 重写为单一规则集，删除重复选择器和相互覆盖样式。
- 更新测试名称和夸克链接精确断言。
- 净减少约 121 行代码。

实际插件目录已同步以下运行时文件，并完成 SHA-256 一致性检查：

```text
find_models.py
node_installer.py
web/find_models.js
web/find_models.css
```

## 7. 重要文件修改记录

### `model_finder.py`

- 建立显式模型 widget、动态 widget 和嵌套值提取规则。
- 增加官方分类别名和插件动态分类。
- 支持 LLM/mmproj、InfiniteTalk、检测模型、多 LoRA。
- 严格区分精确路径、精确文件名和相似候选。

### `find_models.py`

- 实现扫描、外部目录选择、迁移、来源查询、下载任务和节点安装路由。
- 外部库按当前缺失文件名进行快速精确索引。
- 目标目录统一从 ComfyUI 注册分类解析。
- 下载支持校验、续传、进度和失败回退。
- 本轮删除旧同步下载、单任务进度和旧外部目录读写接口。

### `node_installer.py`

- 按 `aux_id` 分组缺失节点包。
- 可信 GitHub 仓库候选及 URL 验证。
- 安装环境解析、依赖 dry-run、核心依赖保护和 `pip check`。
- 本轮统一安装函数命名为 `install_plugin`。

### `web/find_models.js`

- 采集实时工作流和前端注册节点。
- 快速扫描、防过期请求覆盖、工作流切换监听。
- 原生右侧面板挂载和关闭恢复。
- 模型加载、外部迁移、来源查询、下载控制、节点安装。
- 本轮删除无效面板状态及无效渲染参数。

### `web/find_models.css`

- 重新整理为单一 344 行规则集。
- 保留原生右侧停靠、完整模型名、四标签页、下载状态和响应式布局。
- 删除历史 UI 版本遗留的重复选择器和覆盖链。

### 测试

- `tests/test_model_finder.py`：识别、分类、路径适配、多 LoRA、LLM。
- `tests/test_download_helpers.py`：官方目录、外部库、下载校验、夸克、任务状态。
- `tests/test_node_installer.py`：包分组、可信仓库、依赖保护。

## 8. 当前待办事项

### P0：真实 ComfyUI UI 回归

- 重启 ComfyUI 并执行 `Ctrl+F5`，确认新 CSS 和 Python 路由生效。
- 验证右侧原生面板打开、关闭、再次打开和 SplitterPanel 拖动。
- 验证四个标签页仅显示各自内容，长模型名完整换行。
- 验证本地路径适配、外部迁移、下载完成后缺失项立即消失且不反复出现。
- 验证下载暂停、继续、速度、耗时和剩余时间。

### P1：真实工作流案例持续对齐

- 对用户后续提供的每个漏报或误报工作流，先提取真实 widget/metadata，再添加回归测试。
- 继续与内置“工作流总览”的缺失模型、缺失节点结果逐案例对比。
- 不引入泛化字符串扫描来掩盖单个加载器的识别问题。

### P1：插件更新失败回滚（1.50.3 已完成）

- 新插件在临时目录安装失败时仍由 `finally` 清理。
- 已存在插件同一仓库原地 `git pull --ff-only` 前记下 HEAD；之后 deps / `install.py` / `pip check` / init 任一环节失败，都会把 HEAD 退回去。
- 非破坏性铁律：只许 `git reset --keep <old>`，不许 `git reset --hard`；`--keep` 失败时如实报「自动回退失败」，不能谎称磁盘已恢复。
- 回归：`tests/test_node_installer.py::UpdateRollbackTests`（真实 bare 仓库 3 项）。

### P2：提交与发布

- 用户确认真实 ComfyUI 回归通过后，检查 diff、更新版本号、提交并上传 GitHub。
- 本地路径、外部目录配置、Cookie、缓存和下载临时文件不得提交。

## 9. 验证命令与当前结果

```powershell
cd <workspace>/ComfyUI_FindModels
python -m unittest discover -s tests
python -m py_compile find_models.py model_finder.py node_installer.py __init__.py
node --check web\find_models.js
git diff --check
git status --short
```

当前结果：

```text
Ran 254 tests
OK
Python compile: passed
JavaScript syntax: passed
CSS brace validation: passed
git diff --check: passed
```

## 10. 下一会话建议执行顺序

1. 阅读本文件。
2. 执行 `git status --short`，保留当前未提交修改。
3. 执行第 9 节完整测试。
4. 核对实际插件目录中的运行时文件与仓库一致。
5. 优先完成第 8 节 P0 真实 ComfyUI 回归。
6. 遇到漏报/误报时添加最小回归测试后再修改识别规则。
7. 修改后重新同步实际插件目录并校验文件哈希。
8. 只有用户明确要求时才提交或上传 GitHub。

## 11. 验收标准

- 与“工作流总览”的缺失依赖结果一致，或差异有明确技术理由。
- 真正缺失的模型和节点全部显示，无注释、模型或前端辅助节点误报。
- 本地已存在但节点路径错误的模型可一键加载。
- 加载、迁移或下载后立即消失，后续扫描不重新出现。
- 下载和迁移严格进入官方注册目录，不添加多余文件名前缀。
- 下载文件名完全一致、来源可信、进度可恢复。
- 插件安装不破坏 ComfyUI 核心 Python 环境。
