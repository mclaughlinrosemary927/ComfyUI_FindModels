# PROJECT_CONTEXT.md

本文件是新电脑 / 新会话接续 `ComfyUI_FindModels` 的状态与流程入口。GitHub 只能同步文件，不能还原旧聊天气泡；接续依靠仓库里的上下文文件，不依靠恢复对话 UI。

## 当前项目状态

- 项目名：`ComfyUI_FindModels`
- GitHub：`https://github.com/mclaughlinrosemary927/ComfyUI_FindModels`
- 主分支：`main`
- 版本号：`1.46.1`（`pyproject.toml`）
- 用途：扫描当前 ComfyUI 工作流，识别缺失模型与缺失节点，只显示尚未解决的依赖，并辅助加载、迁移、下载与安装。

## 模块职责

| 文件 | 职责 |
|---|---|
| `find_models.py` | ComfyUI HTTP 路由、工作流扫描、外部模型库（多目录）、下载任务、夸克登录态与模型库管理 |
| `model_finder.py` | 模型引用提取、分类、installed / adaptable / missing 判定 |
| `node_installer.py` | 缺失节点识别、GitHub 仓库检索与安装（带进度回调的流式 `git`/`pip`） |
| `workflow_files.py` | 磁盘工作流文件的枚举与解析（UI / API 两种格式，子图与组节点算本地类型），供「工作流识别安装」使用 |
| `quark_auth_crypto.py` | 登录态加解密（AES-256-GCM，DPAPI 包裹主密钥） |
| `quark_client_fetch.py` | 分享解析 → 转存 → 注入夸克 PC 客户端下载 → 校验（含独立 CLI） |
| `quark_library_index.py` | 任意数量分享库的持久文件索引（按配置顺序遍历） |
| `web/find_models.js` / `.css` | 前端面板、工作流快照、扫描、下载与安装交互、夸克设置区 |
| `tests/` | 回归测试（扫描、下载、加密隔离、库链接、索引） |
| `scripts/` | `setup-dev` / `pull` / `push` 三个一键脚本（`.bat` 包 `.ps1`） |
| `assets/` | LOGO：`logo.svg`（矢量，README 使用）、`logo.png` 512、`logo-256.png`、`logo-128.png`（注册表图标） |

## 已完成的主要能力

- 顶部 `查找模型` 按钮 + 右侧可拖拽面板，四个标签页：缺失模型 / 缺失节点安装 / 下载任务 / 设置。
- 对齐 ComfyUI 内置「工作流总览」的依赖识别；只显示未解决项。
- 本地替换、外部模型库（可配置任意多个目录，递归含嵌套子文件夹）精确迁移、Civitai / Hugging Face / 夸克三类下载源。
- 下载任务进度、速度、剩余时间、暂停 / 继续 / 取消 / 重试；面板关闭后继续。
- 缺失节点按官方映射或自定义仓库安装，安装前做依赖试运行与 `pip check`；安装为后台任务，按钮与「下载任务」页签实时显示进度条与百分比，完成后自动刷新状态。
- 夸克：加密登录态（按访问者隔离）、Cookie 抓取引导面板、模型库链接增删（数量不限，所有库处理逻辑完全一致）、持久索引、经官方客户端下载。

## 版本记录

- `1.46.1`：第二轮全量复查与历史归档清退，**不改任何代码**。① **删除 `.workbuddy/cleanup-archive-2026-11-27.tar.gz`（2.6 MB）**：11-27 清理时打的一次性归档，内含**明文夸克登录态**——`_cookie.txt` / `_cookie_fresh.txt` 里带 `ctoken` / `__pus` / `__puus` / `b-user-id` / `grey-id` / `__kp`，可直接用于登录账号；另有 42 个日志与临时探测文件（`_af404.json`、`_logs*.json`、`autofetch*.log`）、2 个 `preview_quark_auth*.html`，以及 `backup/findmodels-20261126-091913/`（249 KB 的 11-26 代码全量备份，已被仓库 48 个提交完整覆盖）。凭据明文与已被 git 覆盖的备份均无保留价值，遂删除；工作区由 2.8 MB 降到 720 KB。② **复查确认无需处理的项**：插件仓 `models/`（6 个空子目录、0 文件）——代码中无任何 `mkdir` 创建它（`find_models.py:1105` 只读 `root/"models"/alias`），但 `.gitignore` 已排除、仅占 4 KB 且 `PROJECT_HANDOFF.md` 登记为运行时目录，收益不成比例，保留；`custom_nodes/` 下无 `.disabled` / `.replaced-*` / `*.bak` / `*.old`；ComfyUI 主目录无 `*findmodels*` 杂项；`E:/Project/AIGC/ComfyUI/custom_nodes/ComfyUI_FindModels` 与插件目录是同一份（同一 `.git`），不是重复副本。③ **按用户 2026-11-27 的明确要求保留**：工作区 5 份 `.md` 决策档案与 `quark_autofetch.py`（其中 `TE启动器-节点安装改造方案.md` 是 `node_installer.py` 的设计依据）、`.workbuddy/memory/` 的长期记忆与日志。④ 本轮仓库侧无代码改动，本版只为记录上述复查结论与清理依据。验收：全量单测 **293 项通过**、`check_repo_refs.py` 关键文件无缺失、`node --check web/find_models.js` 通过、插件仓 `git status` 除 `.gitignore` 内的运行时文件外为空。
- `1.46.0`：页签提示文案按指定文本固定 + 仓库与工作区全面整理，**不改任何识别/下载/安装行为**。① **页签提示**：新增 `TAB_SUMMARY_HINTS` 映射（`models` →「当前页面仅显示尚未找的模型」、`downloads` →「当前页面仅显示下载任务」、`settings` →「当前页面仅显示ComfyUI_FindModels设置」、`nodes` →「当前页面仅显示尚未解决的依赖项」），`setActiveTab()` 切换时调用 `syncSummaryHint(panel, tab)`；`applyMatch()` 里原先写死的同一句话改为取映射，避免两处文案漂移。改写条件是「摘要栏当前是 `.fm-summary-ok`（即上一句就是提示语）」——扫描出错时摘要栏是红色错误消息，**不能被页签切换覆盖掉**。② **插件仓本体**：`.gitignore` 已覆盖全部垃圾类型（`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、`models/`、`external_model_folder.json`、`quark_auth/`、`local_scan_roots.json`、`quark_library_index.json`、`quark_libraries.json`、`quark_library_check.json`、`*.log`、`*.tmp`、`*.bak`、`*.orig`、`Thumbs.db`、`.DS_Store`）；仓内无 `.bak` / `.orig` / `.tmp` / `.log` / 重复资源，36 个跟踪文件全部有引用方，`__pycache__/`（7 个 `.pyc`）按运行期产物清理。③ **工作区 `scratch/` 整理**：187 个文件 / 38 MB → 20 个文件 / 444 KB，删除 146 项共 37.2 MB，逐项原因记在 `scratch/CLEANUP-2026-11-29.md`。删除的四类：一次性数据快照与日志（`object_info.json` 13.4 MB、`launcher_strings.txt` 12.2 MB、`gh_dlss5.json`、`fm8898_served.js`、`comfy8899.log` 等）、一次性界面截图与预览页（59 个 `.png` + 18 个 `.html`）、一次性预览渲染与早期验证脚本（`preview_*` / `render_*` / `verify_*` / `measure_mirror_stability.js`）、一次性探针与早期 e2e（`awcloud_*_probe` / `probe_*` / `audit_quark_links` / `e2e_scan` / `e2e_*_http` 等 36 个 `.py`）以及三个 e2e 产物目录（`e2e_entries/` / `e2e_entries_v135/` / `e2e_v135/`）。④ **保留判定标准 = 能否复用于未来回归验证**：`check_*`（引用复核、模型状态、识别实机、下拉回填、页签文案、节点阻塞、重复安装、粘贴回显、重复弹窗、安装进度、工作流安装）、`audit_model_gaps.py`、`e2e_scan_named.py` + `e2e_folder_entries.py`、`replay_music3_vae.py`、`make_quark_lnk.py`、`cleanup_dedupe_quark.py`，以及 `frontend-missingmodel/`（内置前端 1.59.15 的 TS 源码抽取，模型识别必须与它逐条对齐，属权威参照，**不得删除**）。⑤ **补齐被删快照的可再生能力**：`object_info.json` 是 `e2e_scan_named.py` / `audit_model_gaps.py` / `replay_music3_vae.py` 还原节点定义的输入，历史上由 `dump_object_info.py` 生成，但该脚本早已不在仓内、脚本报错只留了一句「先运行 dump_object_info.py」。本次重建 `scratch/dump_object_info.py`（拉 `/object_info` 写缓存，带 `ensure(base, force)`），并在 `e2e_scan_named.py` 增 `load_object_info(base)`：快照缺失时自动拉取，三个脚本改调该函数，14 MB 快照从此按需再生、不再长期驻留。⑥ **历史记录不改写**：1.35.1 / 1.36.0 条目里提到的 `shot_quark_libs.py`、`preview_quark_libs.js`、`e2e_install_core.py` 记录的当时验收事实保持原样，仅在本条说明这批一次性脚本已随本次整理移除。验收：`scratch/check_repo_refs.py` 复核 35 处仓内路径引用（6 处豁免理由逐条成立）、全量单测 **293 项通过**、`py_compile` 8 个模块 + `node --check web/find_models.js` 通过、`scratch/` 下 18 个保留 `.py` 全部 AST 可解析、`.gitignore` 覆盖复核无遗漏。
- `1.45.0`：仓库整理与冗余清理，**不改任何功能行为**。① `quark_client_fetch.py` 里 `_client_windows()` / `_post_to_windows()` 各写了两份且逐字相同（Pyflakes 报 `redefinition of unused`，前一份永远被覆盖），删掉前一份 40 行，保留实现完全相同的后一份；夸克客户端窗口枚举与消息投递的实际执行路径不变。② 清掉 4 处无用导入：`quark_client_fetch.py` 的 `import re` 与模块级 `import aiohttp`（唯一使用点是 `_cdp_eval_async()` 内的局部导入，删掉后顺带去掉「aiohttp 未安装即导入失败」的隐式前置条件）、`tests/test_download_helpers.py` 的 `_quark_candidates`（第 332 行用的是 mock 目标字符串，不依赖该名字）、`tests/test_workflow_files.py` 的 `import time`（该用例只用 `os.utime`）。③ 删除 `__pycache__/`（8 个 `.pyc`）：`.gitignore` 早已排除，运行期由 ComfyUI 热重载自动重建，不属于仓库内容。④ 明确保留、不视为垃圾的项：`models/`（`PROJECT_HANDOFF.md` 列为运行时目录）、`external_model_folder.json` / `local_scan_roots.json` / `quark_libraries.json` / `quark_library_index.json` / `quark_library_check.json` / `quark_auth/`（本机运行时状态与登录态，全部在 `.gitignore` 内）、`PROJECT_CONVERSATION_SUMMARY.md`（被 `AGENTS.md` 与 `PROJECT_CONTEXT.md` 正式引用，是需求演进档案）、`assets/` 四个 LOGO（README hero / registry Icon / 注册表图标，用途与尺寸各异）、`scripts/` 六件套（`.bat` 仅转发同名 `.ps1`，文档 6 处引用）。验收：Pyflakes 仅剩 `__init__.py` 的 `find_sources` / `scan_models` 再导出告警（ComfyUI 插件入口约定，保留）；全量单测 **293 项通过**；`scratch/check_repo_refs.py` 复核 34 处仓内路径引用全部存在（6 处告警逐条核实为第三方 `install.py`、ComfyUI 前端 `/scripts/app.js`、scratch 脚本、已在 11-27 清理中删除的历史文件等非仓内路径）；AST / `node --check` / CSS 括号配平 / CRLF 一致性 / `git diff --check` 全部通过；8899 测试实例实机加载、`/findmodels/scan` 与 6 个定点状态全部正常。
- `1.44.0`：按 ComfyUI 内置「工作流总览 → 问题」的判据重做缺失模型识别，修掉「大量模型未被识别」。① **控件下拉选项成为第一判据**：`Reference` 新增 `option_exact` / `option_alt` / `inactive` / `raw`，前端 `workflowSnapshot()` 用 `widget.options.values.includes(value)` 推出 `option_exact`（与 ComfyUI `missingModelScan` 的 `options.includes(value)` 同义），`match_reference()` 以它为最先判定——旧实现先 `normalize_path` 再比文件名，把 `\` 与 `/`、大小写差异一视同仁地判成「已就绪」，Windows 上 `get_filename_list` 返回反斜杠，于是 `krea2\…`、`Krea2-功能/…` 这类**真的加载不出来的写法被静默吞掉**。现在这类引用判 `adaptable` / `reason="path_spelling"`，直接给出下拉选项里的正确写法与「改用正确写法」按钮；没有选项证据（老调用方不带 `option_exact`）时 `strict_literal=False`，沿用旧的归一化比对，既有行为不漂移。② **分类兜底**：新增 `_reference_categories()`，别名分类优先、其余已注册分类兜底，`SeedVR2LoadVAEModel` 的 `seedvr2`、`controlnet_aux` 的 `custom_nodes` 等自建目录不再误报缺失（`reason="category_mismatch"`）；`load_installed()` 改为保留后端原始写法（不再 normalize），否则字面比对永远不成立。③ **旁路 / 静音节点不再静默丢弃**：旧 `extract_references` 遇到 `active: false` 直接 `return`，整个节点连同缺失一起消失；现在照收并打 `inactive` 标记，单独汇总成 `models_inactive`（含 `count` / `referencing_nodes`）与 `summary.inactive_unresolved`，界面用灰字提示「另有 N 项在已旁路 / 静音的节点上」。④ **采集口径对齐**：`collectGraphNodes()` 递归子图（节点 id 拼成 `容器:内部`），`connectedWidgetNames()` 把已连线控件的值剔除（连线时控件值不作数），`combo + 模型文件后缀` 即纳入识别——不再依赖固定的控件名白名单。⑤ 同文件去重不再吞掉写法错误：`resolved_models` 按 `(category, basename)` 屏蔽重复引用，但 `reason="path_spelling"` 不参与去重（别的节点写对了不代表这一处能加载），`_match_local_models` 对该类引用恒置 `needs_relink=True`。验收：`tests/test_model_finder_matching.py` 13 项（选项证据 5、同文件去重 2、自定义目录 3、旁路计数 2、已连线控件 1）；`scratch/audit_model_gaps.py` 对本机 30 个工作流做「磁盘真值 vs 插件结果」比对，FN 由 19 降到 0，FP 5 项全部降级为「待改指向」而非「缺失」；`scratch/check_model_states.py`（6 个定点状态）、`scratch/check_model_recognition.py`（8899 + CDP 实机喂画布、点重新扫描、读 DOM 断言并导出 `scratch/model_recognition.png`）。⑥ **旧下拉自愈**：文件若是页面加载之后才下载好的，控件那份 `options.values` 里没有它（画布标红、内置「工作流总览」一直报缺失），而后端 `get_filename_list` 已经有它。`match_reference()` 对「字面相等但控件选项里当时没有」的引用返回 `option_stale`，`analyze()` 汇总成 `stale_options`，前端按内置 `addToComboValues` 的语义把值补进控件选项（`reloadNodeDefs` 不会重写已创建控件的选项，所以不能只调 `refreshComboInNodes`），红框与「缺失」提示当场消失。⑦ **内嵌元数据取全**：`properties.models` / `graphData.models` 里只要有 `name` 就收（旧实现要求 `directory` 也是字符串，只有 `name`+`url` 的条目整条被丢），并新增 `_enrich_with_metadata()` 按文件名（同名多条时优先同目录）回填空缺的 url / hash / hash_type / size ——缺失卡片上的官方下载地址不再丢。⑧ **扩展名严格对齐**：新增 `SCAN_MODEL_EXTENSIONS`（8 个：safetensors/ckpt/pt/pth/bin/sft/onnx/gguf）专用于扫描判据，与内置 `MODEL_FILE_EXTENSIONS` 完全一致；`MODEL_EXTENSIONS` 保留 `.pt2`/`.pkl` 供本地索引与下载匹配，避免为对齐把索引能力砍掉。⑨ **下拉选项三种形态**：`options.values` 可能是数组 / 函数 / 对象，前端按内置 `resolveComboValues` 取（对象取键），只认数组会让对象形态的下拉丢掉全部选项证据、把已就绪判成缺失。⑩ 把内置实现的原始 TS 源码抽到 `scratch/frontend-missingmodel/`（`missingModelScan.ts`、`missingModelPipeline.ts`、`modelRequirements.ts`、`missingNodeScan.ts` 等，来自 `comfyui_frontend_package@1.59.15` 的 sourcemap），作为后续对齐的比对基线；`scratch/replay_music3_vae.py` 复现截图场景（新选项 / 旧选项 / 真缺失三档），`scratch/check_stale_combo_refresh.py` 实机验证旧选项自动补齐。
- `1.43.0`：外部模型库行补「复制到模型目录」「定位到当前模型」，缺失节点页改成两个编号板块。① 后端把原 `_move_external_model()` 的核心抽成 `_transfer_external_model(source, name, category, roots, action)`：`action="move"` 行为与旧版完全一致（`shutil.move` + 清外部索引 + `_clear_filename_cache`），`action="copy"` 走 `shutil.copy2` 且**源文件留在原处**、复制中途失败会把半截目标文件删掉（否则下次会被当成「已存在的模型」）；源文件校验（必须在已配置外部目录内、文件名精确同名、`_is_model_payload`）抽成 `_external_source_file()` 供三个动作共用。② 新增 `POST /findmodels/external-copy`（复制）与 `POST /findmodels/external-reveal`（定位：`explorer /select,"<绝对路径>"`，路径整体带引号否则含空格会被截断，explorer 退出码恒为 1 不能判成败，非 Windows 直接拒绝），`/findmodels/external-move` 保持不变。③ 前端外部模型库那一行改成 `.fm-external-path` + `.fm-external-actions` 的 flex 行：剪切（绿）/ 复制（蓝）/ 定位（中性灰）三个按钮整组右对齐，宽时跟在路径后、窄时整组换行且按钮之间再折行（`flex:0 1 auto; min-width:0; flex-wrap:wrap` + 按钮 `white-space:nowrap`，避免按钮越过卡片右边界）；分类未知时仍只给「定位到当前模型」+ 黄字提示，不给剪切/复制。剪切与复制成功后都会把引用节点控件指向新路径、移出缺失列表并重扫。④ 板块结构：页签与板块标题统一为「缺失节点安装」，页内两块按序号排列——`1 缺失节点安装`（原镜像工具条、安装选项、进度条、节点列表全部收进这块）与 `2 工作流识别安装`，两块共用 `.fm-block` 外壳与 `.fm-block-head` 标题行（`.fm-block-index` 序号 + 标题 + 说明 + 右侧动作），删掉旧版 `.fm-section-toolbar`（标题行只有一份，不再出现「工具条 → 标题」的颠倒层次）；`@container (max-width:460px)` 时标题行转两行，按钮/chip 落到标题下方；`data-section-count="nodes"`、`data-action="install-missing-nodes"`、`.fm-node-list` 的选择器路径全部保留，旧逻辑不受影响。验收：`tests/test_download_helpers.py` 新增 4 项（复制保留源文件、目标已存在时拒绝且源文件不动、`explorer /select` 命令拼接、外部目录外的路径拒绝定位），全量 274 项通过；`scratch/preview_external_actions.js` 抽真实 `externalCandidatesHtml` + 真 CSS 出 600px / 340px 两档截图；`scratch/check_node_blocks.py`（8899 实机：页签文案、两板块序号与标题、上下顺序、左右与宽度一致、安装按钮与计数在标题行内、工具条排在标题之后、旧 `.fm-section-toolbar` 已移除、窄栏标题行换行）。
- `1.42.0`：「缺失节点」页下方新增「工作流识别安装」——选一个已保存的工作流文件，识别它缺哪些插件并批量安装，只读文件、不读也不动当前画布。① 新增 `workflow_files.py`：枚举 `user/default/workflows` 与 `user/workflows` 两个根（`MAX_WORKFLOW_FILES=400`，跳过隐藏目录与 `__pycache__`，>32MB 不列），解析 UI 格式（`{"nodes":[…]}`）与 API 格式（`{"1":{"class_type":…}}`），`definitions.subgraphs` 与 `extra.groupNodes` 里的类型算工作流本地类型、从缺失判断里剔除。② 三个新接口：`GET /findnodes/workflows`（列表，按修改时间倒序）、`POST /findnodes/workflows/pick`（PowerShell WinForms `OpenFileDialog` 选外部文件）、`POST /findnodes/workflow/inspect`（body `{rel}` 或 `{path}`）；`rel` 必须落在根目录内，`path` 必须在 `_PICKED_WORKFLOW_PATHS` 白名单里（只允许读用户亲手点过的绝对路径，最多留 20 条）。识别复用 `missing_workflow_node_types` / `_missing_node_packages` / `_missing_node_candidates` / `_order_node_candidates` / `installed_plugins`，只自动勾选「有依据来源」的候选（`source != github_search` 且 `exists is not False`），搜索猜测留给用户点「备选」。③ 前端在 `.fm-node-list` 之后新增 `.fm-wf` 三栏（可用工作流列表 / 可用插件列表 / 缺失插件安装列表）+ 底栏（依赖开关、镜像下拉、状态、一键安装）；行状态覆盖 已安装 / 待安装 / 来源未知 / 备选来源 / 已在本机 / 检查中 / 安装中 N% / 安装完成 / 失败 / 已存在，指派与备选只改 `wfInstall.rows` 里的运行时覆盖，不伪造后端结论。④ 批量安装复用 `precheckInstall()` + `startPluginInstall({overwrite:false})` 判重闸门，已存在的标「已存在」不重复装，`bulkInstallInProgress` 让 `finishPluginInstall` 跳过逐项热加载、整批结束统一 `activateInstalledPlugins`。⑤ 三个滚动区加「还能往下滚」底部渐隐（`wfMarkScroll` 维护 `is-scrollable`/`is-at-end`，滚动事件 + `MutationObserver` 触发），`@container (max-width:520px)` 三栏转竖排。验收：`tests/test_workflow_files.py`（11 项）、`tests/test_workflow_inspect.py`（5 项）、`scratch/check_workflow_install.py`（8899 实机：1020px 三栏并排 / 420px 竖排 / 各栏子块不越界（`paneSpill`）/ 渐隐状态 / K2 工作流识别出 3 个包 / 指派「已在本机」/ 采用备选后按钮带数量 / 救援与依赖镜像双向同步 / 搜索过滤），截图走「导出 DOM 快照 + 真 CSS 再截」（headless 对 `position:fixed` 面板会交旧帧）。⑥ 顺带修「确认安装」弹窗关不掉：关闭路径不再只靠弹窗自己的按钮监听，`bindInstallConfirmWatch()` 在 document 捕获阶段统一接管 `Esc` 与「点卡片外任意位置」，按钮监听丢失或被浮层盖住都能收起；重复触发时先把上一路按「取消」结掉，避免安装按钮永远停在「正在检查已安装插件…」。验收 `scratch/probe_install_confirm.js`（抽真实 `confirmOverwriteInstall` + 真 CSS，13 条关闭路径用例全过，含「监听丢失」「浮层遮挡」两个复现场景）。

- `1.41.0`：安装前判重，重复节点不再由安装器制造。① 新增 `node_installer.install_conflicts()`：按「同一 GitHub 仓库（origin 大小写不敏感）」与「目录名归一后相同」两路比对 `custom_nodes`，返回 `blocking` / `conflicts`（含 `directory` / `path` / `repo` / `disabled` / `kind` / `replaces_dir`）；只读判定，不改目录。② `install_plugin(..., overwrite=False)`：`blocking` 且未确认覆盖时**在克隆前抛 `InstallError`**（`重复安装已阻止：… 确认覆盖请点「覆盖安装」`），连 `git pull` 都不做；确认覆盖后同仓库走原地 `git pull --ff-only`，同名换源则 `_backup_duplicate_dir()` 把旧目录改名成 `X.replaced-<时间戳>.disabled`（ComfyUI 不加载）再放新代码；救援模式的 `X.disabled` 同样先备份，不再因 `Path.replace` 目标已存在而失败；结果新增 `replaced_from` / `duplicate_left` / `conflicts`，`_install_success_text()` 追加「旧目录已备份为 …」「另有 N 个重复目录未处理」。③ 新增只读接口 `POST /findnodes/install/precheck`（解析候选 → `install_conflicts`，预检自身失败返回 `blocking:false` 不拦人），安装接口接受 `overwrite`。④ 前端 `startPluginInstall()` 先 `precheckInstall()`，`blocking` 时弹 `#fm-install-confirm`（复用重复节点弹窗样式：`确认安装` / 警示圆标 / `以下插件已安装，是否覆盖安装？` / `已安装的插件：<目录名>` / 注意事项 / `覆盖安装` + `取消安装`，默认焦点在取消，`Esc`、点遮罩、`×` 都算取消）；取消时不建任务、不写目录，工具条留 `note` 级提示「已取消安装：… 未创建重复目录」（摘要在下一次扫描会被重绘，所以结论必须落在工具条提示里），按钮与输入框地址原样保留；批量安装用 `installCancelledByUser` 区分「取消」与「启动失败」。验收：`tests/test_node_installer.py` 新增 `InstallConflictTests` 7 项（含 4 个场景的 `blocking`、未确认覆盖时 `mock _run` 零调用、同仓库原地更新、同名换源备份）、`scratch/check_duplicate_install.py`（8899 实机：弹窗文案/按钮/焦点、取消后无新任务与 `custom_nodes` 目录数不变、`Esc` 取消）；curl 直连 `POST /findnodes/install` 不带 `overwrite` 得到 `重复安装已阻止…` 且 `ComfyMath` 目录 mtime 未变。


- `1.40.0`：安装地址与进度百分比换位，并补上 `custom_nodes` 重复节点提示。① 地址回显从「独立一行的输入框下方」改为**贴在自定义输入框内部左侧**（`.fm-install-field` 相对定位 + `.fm-install-source` 绝对叠层，`inset:1px`、`pointer-events:none`、`background:#10141a`，聚焦或输入时由 `:focus-within` 让位），`renderInstallSource()` 逻辑不变，提交后 `input.blur()` 保证回车提交也能立刻看见；窄栏（`@container (max-width:380px)`，卡片新增 `container-type:inline-size`）隐藏「安装地址」标签并把输入行改成一列，把宽度还给地址。② 进度百分比从名称行末尾移到**轨道右端**：`.fm-node-progress-bar` 横向 flex（轨道 `flex:1`、`.fm-node-progress-percent` 定宽 30px 右对齐），`renderNodeInstallProgress()` 改从 `box` 里取 `[data-node-progress-percent]`，`is-done/is-failed` 配色同步迁到 `.fm-node-progress`。③ 重复节点：`node_installer.duplicate_name_key()`（剥 `.disabled`/`.git`/`-main`/`-master`/`- 副本`/`-copy`/`-old`/`-bak`/`(n)`，**不剥普通数字后缀**）+ `duplicate_plugin_groups()`（并查集按同名键与 origin 仓库合并），`installed_plugins()` 新增 `duplicates`/`duplicate_count`；前端 `maybeShowDuplicateDialog()` 在拉到清单后弹窗（样式对齐参考截图：警示圆圈 + 逐组目录名 + 原因 + `复制清单` / `知道了`，`Esc` 与点遮罩可关），关闭后节点页留 `[data-duplicate-banner]` 常驻横幅可重开，同一批目录只弹一次（`duplicateDismissedSignature`），装完插件强制重读目录。验收：`scratch/check_duplicate_dialog.py`（CDP `Fetch.fulfillRequest` 注入 2 组重复，实证弹窗/横幅/关闭/重开/Esc）、`scratch/check_node_progress.py`（`pctGap=8 / pctCenterDelta=0 / pctRightOverflow=0 / insetLeft=1`）、`scratch/check_paste_echo_and_done.py`（提交后 `sourceVisible=true` 且 `sourceInsideInput=true`）、`scratch/preview_duplicate_dialog.js` 静态两档。

- `1.39.0`：自定义仓库输入框的地址不再“用完就消失”，并补一条安装完成提醒。① 根因是提交成功后 `input.value = ""` 把地址清空，界面里再也看不到刚粘的 Git 地址；新增「安装地址」行（`.fm-install-source` + `data-install-source-value`，等宽字体、`overflow-wrap:anywhere` 换行），`oninput` 与 `onpaste`（rAF 后再读一次值）即时刷新，提交后由 `lastInstallUrl` 回落显示，`startPluginInstall` 也会把本次仓库地址写进去（缺失列表里装的包同样显示）。② 新增 `[data-install-done]` 提醒块（绿色边框、`✓ 节点安装完成。` + 插件名 + `×` 关闭，20 秒自动收起）：**只在 `finishPluginInstall` 里、且 `job.status === completed` 且非救援模式时**调用 `showInstallDone()`；失败、中断、救援、依赖冲突都不会走这条路径，`startPluginInstall` 开始新任务时先 `hideInstallDone()`。③ 同一 `jobId` 只提醒一次（`dataset.jobId` 去重），避免轮询重复回调反复闪。验收：`scratch/check_paste_echo_and_done.py` 对 8898 实测——初始提醒隐藏且文案精确为「节点安装完成。」、粘贴后地址行立刻显示完整 URL、提交后输入框已空但地址行仍在、用一个不存在的仓库让安装失败且全程未弹出完成提醒；静态预览 `scratch/preview_node_progress.js` 新增「装完之后」一档。（该脚本的 `finishedAt` 必须在浏览器里取，写在生成脚本里会因加载延迟超过 10 秒停留期而被收起。）

- `1.38.0`：「缺失节点」页的安装进度显示按截图重新排布。① 插件名行拆成独立元素 `.fm-node-progress-head`（`data-node-progress-head`），从进度卡片里移进**安装选项卡片内**，位置在「安装完成后自动加载到当前页面」说明与自定义仓库输入行之间（实测上下各 8px、与输入行同宽）；② 进度轨道 `.fm-node-progress` 留在卡片**外侧**、节点列表上方，去掉卡片边框与内边距，只保留 6px 圆角轨道 + 完成/失败说明行，`margin:-4px 0 10px` 让它在卡片下方 8px 处、与卡片等宽（实测 100%）；③ 两者不再互为祖先，`is-active/is-done/is-failed` 同时挂到两个元素上，名称行百分比另有 `.fm-node-progress-head.is-done/is-failed em` 配色；④ `.fm-node-install-options > div` 的两列栅格收窄为 `> .fm-install-row`，避免名称行被栅格化成两列（`div` 选择器会同时命中默认在里面的 `<div>`）。安装链路、按钮文案、状态文案一律未改。验收：`scratch/check_node_progress.py` 新增位置断言（`headBelowNote=8 / headAboveRow=8 / headWidthRatio=100 / barBelowCard=8 / barAboveList=10 / barWidthRatio=100`）并对 8898 实机通过；`scratch/preview_node_progress.js` 改为切出「安装选项卡片 + 卡片下方轨道」整段真实 DOM 渲染四态。

- `1.37.0`：「缺失节点」页补上绿色安装进度条。面板模板里在安装选项下方新增 `.fm-node-progress`（`data-node-progress`，默认 `hidden`）：一行「插件名 / 当前步骤 / 百分比」+ 6px 圆角轨道 + 绿色渐变填充（`linear-gradient(90deg,#22c55e,#86efac)`），与「下载任务」页签里的进度条同配方（复用 `fm-progress-shine` 流光动画）。数据只来自后端任务上报的 `progress/message/stage_label`：`startPluginInstall` 置 `primaryInstallKey` 并从 0% 起显示，`refreshInstallJobs` 每轮轮询后调 `renderNodeInstallProgress()` 刷新，`finishPluginInstall` 推到 100% 转 `is-done` 并显示后端那句「<名> 安装完成 · 耗时 … · 依赖 … 个」；失败走 `is-failed`（整条转红、显示「阶段：克隆仓库」+ 原因），完成/失败态停留 `NODE_PROGRESS_DONE_HOLD_MS=10000` 后自动收起。克隆阶段的原话「正在克隆仓库：61%」在步骤行去掉重复百分比（右侧已显示数字）。原有按钮文案与逻辑未改，进度条只是新增展示层。验收：`scratch/preview_node_progress.js`（抽真实 `renderNodeInstallProgress` + 真实 CSS 渲染进行中/完成/失败/340px 四态）、`scratch/check_node_progress.py`（CDP 实测 8898：元素存在、无任务时隐藏、`display:grid`、轨道 6px、61% 填充实测 61%、渐变生效、原「安装缺失节点 / 链接安装插件」按钮仍在）。
- `1.36.0`：模型库行排版微调 + 节点安装按改造方案 A 落地 M1/M2/M4。① 每行的「打开 ↗ / 删除」从行尾右对齐移到「链接正常 / 链接失败」状态文案之后（状态文案与操作区一起包进 `.fm-quark-lib-state`，折行时整组换行、极窄时按钮在组内折行不越界；按钮仍等宽 62×28），状态文案由「连接正常 / 连接失败」统一为「链接正常 / 链接失败」，新增 `data-quark-lib-status` 便于断言；`scratch/preview_quark_libs.js` 抽出真实 `renderQuarkLibraries` 生成 490px/340px 静态预览，`shot_quark_libs.py` 改为断言 `opsInsideHead / opsRightAfterStatus / opsSameRowAsStatus / urlBelowHead / 按钮 28px`。② 安装内核 M1：`repo_dir_name()` + `resolve_target_dir()` 统一产出目录名（去 `.git`、清洗非法字符、拒绝保留名、realpath 越界检查），`fix_legacy_git_dir()` 把历史 `X.git` 目录就地改名复用，`installed_plugins()` 按去后缀的名字显示。③ M2：阶段固定 `resolve→clone→deps→init` 并由 `stage_hook` 写进任务，失败统一抛 `InstallError(message, stage, log_tail)`，`install.py` 超时 300 秒，init 阶段校验 `__init__.py`/`.py`。④ M4：任务文案固定为「<名> 安装完成 · 耗时 Xs · 依赖 N 个」/「<名> 安装失败 · 阶段：… · 原因」，前端直接显示不再自己拼句子；`/findnodes/install/jobs` 增带 `stage/stage_label/log_tail/dir_name`。验收：`scratch/e2e_install_core.py`（临时目录里真机克隆 `…ComfyUI_essentials.git`，断言无 `.git` 后缀目录、阶段顺序、进度单调、无残留临时目录）。

- `1.35.1`：模型库链接区按截图重排 + 检测更贴近“当前状态”。① 每行改成 `flex` 两段式：左侧序号/名称/状态/链接，右侧「打开 ↗」「删除」两个等宽按钮（62×28）垂直居中并排；面板宽度足够时始终同一行，拖窄到放不下（信息区最小 210px）时按钮自动折到下一行并靠右，宽度判断不依赖容器查询（早前 `@container` 版本因容器宽度被内容撑开而不触发，已删除）。② 链接与名称超长改省略号，避免把按钮挤走。③ 结论行文案统一为「最近一次检测：N 个链接全部可访问 · X 分钟前」，不再区分“启动时自动检测/最近一次检测”。④ 打开面板时若结论超过 10 分钟（`LIB_CHECK_STALE_SECONDS=600`）自动静默补检一次，每行「连接正常/连接失败」始终接近当前真实状态；失败仍由手动「检测全部链接」给出原因。验收脚本 `scratch/shot_quark_libs.py`（宽版 490px 浮层 + 停靠窄版两种截图，并断言 `opsRightOfInfo/opsOnSameLine`、按钮等宽 62×28、结论行文案）。
- `1.35.0`：修设置页两处可用性问题并调整默认行为。① 修「扫描失败 405」：根因是 `POST /findmodels/local-scan` 是热重载后新增的路由，旧进程的 aiohttp 路由表里没有它（任意未注册 POST 都返回 `405 Allow: GET,HEAD`），前端现在识别 404/405 并自动退回 `POST /findmodels/scan`（`quick:true`）拿同一批 `local_ready / local_relink / local_roots`，面板标注「重启后即可只扫本地目录」；② 两个目录入口改回上下两行（`.fm-folder-switch` 单列），副标题与标题同行显示，容器查询只收窄内边距、不再隐藏副标题；③ 路径文字统一到面板正文尺寸：`--fm-folder-font-size` 12px → 13px，模型库链接 `a` 11px → 13px；④ 模型库默认清空（`QUARK_MODEL_LIBRARIES = ()`，`quark_client_fetch.load_libraries()` 同步改为空），`op=reset` 语义改为「清空列表」，前端按钮二次确认后清空；配置只落盘本机 `quark_libraries.json`（`.gitignore` 已排除），不提交不上传；⑤ 新增启动自动检测：`_start_library_check_thread()` 在插件加载后 8 秒后台跑一次 `_run_library_check("startup")`，逐个请求分享 token 判断可达性，结论落盘 `quark_library_check.json`（已 gitignore）并随 `_quark_library_payload()` / `_auth_payload()` 下发（每个库补 `reachable/reason/checked_at`，另带 `link_check` 元信息），面板用 `renderLibraryCheckLine()` 显示「启动时自动检测：N 个链接全部可访问 · 3 分钟前」，失败的库给原因 tooltip；新增链接后自动核对一次。
- `1.34.0`：修复「每次切到本地扫描目录都触发长时间扫描」。根因有三：切换入口无条件调用 `runLocalScan` 跑 `quick:false, fresh:true` 的完整扫描；结果复用窗口只有 30 秒且 `source` 必须是 fresh，工作流一变就被作废；完整扫描里的全盘同名索引每次重建。改法：入口只切换视图并渲染已有结果（`showLocalSection`），扫描只由「重新扫描」「重试」「增删根目录」显式触发；新增轻量接口 `POST /findmodels/local-scan`——只做 analyze + 本地匹配，不查外部库、不联网（实测 1~2 秒，完整扫描 4~6 秒）；`_match_local_models` 复用一次请求共享的 `filename_list` 记忆，缺失模型多时同一分类只列一次；全盘同名索引 TTL 5 秒 → 300 秒并跳过 `python_embeded` 等无关目录（16 万文件 → 4.8 万，2.8 秒 → 0.6 秒），快速扫描不再构建该索引；结果面板标注「工作流已变化，数字来自上次扫描」，不再自动重扫。
- `1.33.0`：设置页「外部模型库」与「本地扫描目录」改为并排两个入口（`selectFolderSection`）：同一时刻只展开一个面板，选中态同时落在 class / `aria-selected` / `tabIndex`；右侧入口点开即执行一次本地扫描（`runLocalScan`），30 秒内的结果直接复用，扫描在途不重复发请求；新增结果面板 `renderLocalScan`——扫描中给进度、完成后给「已确认就绪 / 待改指向 / 仍缺失 / 根目录」四项计数与命中文件名、失败给真实原因 + 重试；扫描根目录一改立即重扫。目录行排版与卡片说明文字统一（`--fm-folder-font-size/--fm-folder-line-height`，12px / 1.6 / `--fm-muted`），不再单独缩小。
- `1.32.0`：模型库链接统一为「任意数量、同一套逻辑」——删除 `_quark_library_payload` / `/quark-libraries/check` 里的 `custom` 标记与前端「自定义」徽标，新增库只按配置顺序参与同一份索引与下载管道；来源排序改为按「是否夸克来源」判定（`_provider_rank`），不再硬编码库名；查库文案按当前库数量生成。外部模型库支持多个目录：`external_model_folder.json` 升级为 `{"version":2,"paths":[...]}`（自动兼容旧 `{"path":...}`），新增 `GET/POST /findmodels/external-folders` 与通用选目录接口 `POST /findmodels/folder/select`，索引/扫描/迁移全部按目录列表逐个递归遍历；设置页两张卡片改为可增删的多目录列表（外部模型库、本地扫描根目录），移除旧的单行输入框与 `|` 分隔写法。
- `1.31.0`：安装后处理改为「热加载」，删除自动重启机制——新增 `POST /findnodes/activate`（`resolve_activation_target` 只放行 `custom_nodes` 一级子目录，拒绝 `.disabled`/嵌套/越界/缺 `__init__.py`）→ `await nodes.load_custom_node()` 在当前进程注册节点类 + 补挂 `/extensions/<name>` 静态路由；前端用 `/object_info/<type>` 增量 `registerNodesFromDefs`，再按 `last_serialization` 就地重建画布上报错的占位节点（id/位置/widget 值/连线全部保留，槽位不足或 configure 抛错则放弃改动）。镜像徽标改为 `镜像已切换：<来源>` 并去掉单独一行摘要，定宽 156px，切换零位移。
- `1.30.0`：镜像配置收敛到顶层——删除节点级镜像渲染（`repoMirrorHtml` / `data-mirror-key` / `data-copy-repo-url` 与对应 CSS），卡片只保留 `[data-node-repo-mirror]` 来源标签显示继承来的镜像名；`applyMirrorToDom` 遍历所有 `[data-node-repo-card]` 统一改写复制地址与打开链接，切换一次全部节点同步跟随。极狐/镜像列表仍只在顶部下拉维护，后端 `mirror` 参数不变。
- `1.29.0`：镜像切换入口整体上移到「缺失节点」页签最顶部（列表与安装选项都在其下），下拉右侧新增固定宽度状态徽标（`克隆已生效` / `仅跳转搜索`），切换只更新徽标与一行摘要并播放光晕动画，不再写提示行——工具条高度与下方列表位置在切换时保持不变；两个开关包成一组整体换行，窄面板不拆行。
- `1.28.0`：缺失节点页签新增顶部工具栏（对应 ComfyUI-Manager 插件列表样式）：镜像下拉统一控制复制 / 打开仓库 / 克隆插件（点 chip 也会设为默认并记住），救援模式只克隆代码（不装依赖、不跑 `install.py`，以 `.disabled` 落盘），屏蔽已安装插件（新增 `GET /findnodes/plugins` 读 `custom_nodes`，含 `.disabled`），刷新插件列表（清候选缓存并重读目录）。克隆走镜像后自动 `git remote set-url origin` 指回官方，避免后续「是否已安装」判断失效。
- `1.27.1`：插件安装改为后台任务（`POST /findnodes/install` 立即返回 job，`GET /findnodes/install/jobs` 轮询），进度条 + 百分比实时显示：克隆用 git `Receiving objects` 真实百分比，依赖阶段按 `pip --dry-run` 的 `Would install` 包数折算，安装脚本与 `pip check` 各占一档；完成后显示「已完成」、自动重绘缺失列表并按需重启 ComfyUI 加载新节点。顺带把 `_existing_repo` 从逐个 `git remote get-url`（145 个目录 12.5 秒）改为直读 `.git/config`（0.16 秒）。
- `1.27.0`：缺失节点自动在 GitHub 定位仓库（节点名去通用词后检索、结果缓存 10 分钟、aux_id 用 GitHub API 核实是否 404），每个仓库显示 `owner/repo` 与一键复制图标，并提供 GitHub 官方 / 极狐 / gh-proxy / gh.qninq / ghfast / gh.llkk.cc 镜像复制。
- `1.26.10`：扫描后自动同步前端节点下拉（`app.refreshComboInNodes`），修复「模型已在目录里、页面仍报值不在列表」的红框；下载完成后同样触发同步。
- `1.26.9`：仓库清理（删除重复接续文档与剪贴板脚本、无引用辅助函数、日志/缓存/备份产物），`quark_client_fetch.load_cookie()` 改为读取加密存储；README 合并为单文件四语言（简体中文 → English → 日本語 → 한국어，页内锚点 `#zh`/`#en`/`#ja`/`#ko` 切换）。
- `1.26.8`：加密登录态（按访问者隔离）、Cookie 抓取引导面板、模型库链接增删、持久分享索引、经官方夸克客户端下载。

## 用户偏好与硬要求

- 直接解决问题，不只给方案；失败必须说明真实原因，不伪造成功。
- 模型识别必须精准，不用模糊匹配冒充已解决；已解决的项立即移出缺失列表。
- 模型只按 ComfyUI 官方注册目录存放，不按节点文本里的路径前缀乱建目录。
- 外部模型库优先递归精确查找；找不到官方分类时只提示、不自动剪切。
- 不删除用户本地模型、Cookie、账号登录态、运行时配置和下载中的文件。
- 只有用户明确要求时才 commit / push；默认走 `codex/...` 分支 + PR，除非用户要求直接推送 `main`。

## 新会话接续步骤

1. 读 `AGENTS.md`（规则与检查清单）。
2. 读本文件（状态与流程）。
3. 需要架构细节读 `PROJECT_HANDOFF.md`，需要完整需求演进读 `PROJECT_CONVERSATION_SUMMARY.md`。
4. 读当前源码与测试；跑 `git status --short --branch --untracked-files=all`。
5. 修 bug 时先读对应测试，再读实现。

## 新电脑首次拉取

```powershell
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
cd ComfyUI_FindModels
.\scripts\setup-dev.bat
```

日常：

```powershell
.\scripts\pull.bat                       # 拉取（有未提交改动会拒绝）
.\scripts\push.bat                       # 跑测试 → 暂存 → 提交 → 推送
powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "提交信息"
```

## 验证命令

```powershell
python -m unittest discover -s tests
node --check web\find_models.js
python -B -c "import ast, pathlib; [ast.parse(p.read_text(encoding='utf-8'), filename=str(p)) for p in pathlib.Path('.').glob('*.py')]; print('python syntax ok')"
git diff --check
git status --short --branch --untracked-files=all
```

Windows 便携版用内嵌解释器：

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

## 下一步方向

- 继续对齐「工作流总览」的识别结果，为用户截图里出现过的真实工作流补回归测试。
- 强化模型分类解析，避免 LoRA / diffusion_models / text_encoders 互相误判。
- 强化外部模型库索引与首屏速度。
- 优化夸克失败后的备用源排序与错误提示。
