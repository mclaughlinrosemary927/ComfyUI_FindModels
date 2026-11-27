<a id="zh"></a>

<div align="center">

<img src="assets/logo.svg" width="104" height="104" alt="ComfyUI FindModels 图标">

<h1>ComfyUI_FindModels</h1>

<p><b>在 ComfyUI 工作流里找出缺失的模型与节点 —— 本机已有的直接替换，没有的从 Civitai、Hugging Face、夸克网盘取回。</b><br>
不用手改配置文件，也不用在多个标签页之间反复核对文件名。</p>

<p>
  <img alt="version" src="https://img.shields.io/badge/version-1.26.10-1f8fd6?style=flat-square">
  <img alt="ComfyUI custom node" src="https://img.shields.io/badge/ComfyUI-custom--node-5ad2ff?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.10-3b82f6?style=flat-square">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-16a34a?style=flat-square">
</p>

<p><b>简体中文</b> | <a href="#en">English</a> | <a href="#ja">日本語</a> | <a href="#ko">한국어</a></p>

<p><a href="#功能">功能</a> · <a href="#安装">安装</a> · <a href="#使用">快速开始</a> · <a href="#夸克网盘">夸克网盘</a> · <a href="#匹配规则">匹配规则</a> · <a href="#开发">开发</a></p>

</div>

## 功能

### 扫描与匹配

- 工作流打开后，自动扫描画布上显式的模型选择器控件。
- 扫描运行时控件值、自定义节点内部的嵌套控件值，以及动态加载器使用的序列化控件值。
- 与 ComfyUI 的工作流总览保持一致：读取内嵌模型元数据，并把失效的官方模型选择器值视为缺失。
- 依据模型文件选项列表识别模型选择器，包括类型不是 `combo` 的自定义多 LoRA 控件。
- 忽略被绕过/禁用的节点，优先处理运行中的 combo 与 asset 控件，保留官方模型 URL，并合并所有引用同一模型的节点。
- 识别 checkpoint、LoRA、VAE、ControlNet、文本编码器、扩散模型、embedding 与放大模型。
- 使用 ComfyUI 已配置的模型路径，包括 `extra_model_paths.yaml` 中声明的路径。
- 区分「已安装 / 可适配 / 缺失」三种状态，只对高置信度的本地替换做一键应用。
- 中文名等自定义模型选择器值会与磁盘上实际登记的文件比对，不会因为下拉框里还留着旧值就误判为已安装。
- 忽略序列化工作流元数据、URL、自由文本字段，以及非加载器节点上的通用 `model` 字段，避免误报缺失。

### 来源与下载

- 只给出候选直链，不会自动下载未经核实的文件。
- 显示候选文件大小，下载完成后把文件加载回对应的工作流节点。
- 下载过程中实时显示已下载字节、总大小与百分比。
- 支持暂停、以 HTTP Range 续传、重试与取消；关闭面板或刷新页面后下载继续运行，并在重开后恢复进度。
- 绝不覆盖已存在的模型文件；未知模型分类会被拒绝，避免文件落到错误目录。
- 把选中的 Civitai、Hugging Face 或夸克分享候选下载到匹配的模型目录。
- 可在用户指定的外部模型库中按「完全同名」查找缺失文件，经确认后用系统原生的文件夹选择器挑选库目录，
  并移动到已登记的模型目录。

### 夸克网盘集成

- 直接在配置的夸克分享库中按缺失文件名检索，并建立本地持久索引，重复查询为毫秒级。
- 来自夸克分享的下载会先转存到自己的网盘，再交给官方夸克 PC 客户端执行，速度按客户端走，
  而不是受浏览器直链限制。
- 每位访问者可各存一份夸克登录 Cookie，落盘使用 AES-256-GCM 加密（不可用时降级 HMAC-SHA256-CTR），
  主密钥由 Windows DPAPI 保护。接口从不返回 Cookie 原文，任务列表也按访问者隔离。
- 提供带引导的 Cookie 面板：一键打开 `pan.quark.cn`，同时本页滚动到并高亮「要复制的片段」，
  提供 DevTools 搜索词的一键复制、粘贴内容解析，并在服务端校验后以红/绿状态给出结论。
- 模型库链接可在面板内添加、删除、恢复默认，无需手改配置文件。

### 缺失节点

- 检测 ComfyUI 运行节点注册表中缺失的节点类型，并与工作流的包元数据、ComfyUI-Manager 官方节点映射比对。
- 每张缺失节点卡片都可点击，提供重试与 GitHub 搜索操作。
- 排除仅由前端 LiteGraph 扩展注册的节点类型，避免误报。
- 可从已验证的映射或显式输入的 GitHub 仓库地址安装缺失插件。只安装用户选中的仓库，
  安装前会检查重复仓库、执行依赖试运行、拦截核心运行库变更，并运行 `pip check`。

### 面板

- 在 ComfyUI 顶部运行栏新增 `查找模型` 按钮，并提供旧版运行栏的兼容位置。
- 缺失模型、缺失节点、下载任务、设置分为独立标签页，并可在画布中定位引用节点。
- 启动时默认收起，展开后挂载在 ComfyUI 原生可拖拽的右侧面板内。

## 安装

把仓库克隆到 `ComfyUI/custom_nodes`：

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
```

重启 ComfyUI 后，顶部运行栏（活动任务控件之后、属性面板开关之前）会出现一个常驻按钮。
如果浏览器此前已打开 ComfyUI，按一次 `Ctrl+F5` 让前端扩展重新加载。

无需额外安装 Python 包：`aiohttp` 由 ComfyUI 自带。安装 `cryptography` 后会使用首选的
AES-256-GCM 方案保存夸克 Cookie；未安装时自动降级为 HMAC-SHA256-CTR，并在面板中标注实际方案。

## 仓库同步脚本

多机开发时，`scripts/` 下提供三个脚本：

```powershell
.\scripts\setup-dev.bat   # 检查 Git / Python / 可选 Node，并跑测试与语法检查
.\scripts\pull.bat        # 存在未提交改动时拒绝拉取，避免覆盖
.\scripts\push.bat        # 跑测试、暂存、提交、推送
```

自定义提交信息可用 `powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "说明"`。

运行时状态文件（`models/`、`external_model_folder.json`、`quark_auth/`、`quark_auth.json`、
`quark_libraries.json`、`quark_library_index.json`、`__pycache__/`）都在忽略列表中，不会上传。
在另一台机器上继续本项目时，先读 `AGENTS.md`，再读 `PROJECT_CONTEXT.md`：这两个文件保留了项目规则与当前状态。

## 使用

1. 打开或把工作流拖进 ComfyUI。
2. 插件会自动扫描，也可以点顶部栏的 `查找模型`。
3. 查看本地替换建议。
4. 点 `一键加载模型` 把高置信度的本地匹配写入节点，或单独应用某条建议。
5. 对缺失模型点 `查找下载来源`，从 Civitai、Hugging Face 或夸克候选中选择，文件会存到匹配的模型目录。
6. 对缺失节点，先确认映射到的仓库再安装，也可以填入自定义 GitHub 仓库地址，安装后重启 ComfyUI。

下载结果只是候选。下载前请确认模型页面、许可、底模与文件名是否一致。部分 Civitai 文件需要登录，
其直链可能跳转到登录页。插件只展示文件名与工作流中缺失文件完全一致的来源；命中的夸克文件以
下载按钮形式呈现，而不是回退成搜索链接。

## 夸克网盘

设置标签页中的「夸克网盘」卡片分两步：

1. **登录 Cookie**：点入口按钮，在打开的页面登录，按向导复制 Cookie，粘贴后保存并校验。
   只有服务端确认登录有效时状态卡才会变绿。Cookie 在落盘前即加密，按访问者隔离，接口不返回原文。
2. **模型库链接**：查看、添加、删除或恢复默认的夸克分享链接，并可随时重新检测可达性。
   列表变动会使索引失效，下次查询时重建（约 40 秒）。

下载有两种方式：Civitai / Hugging Face 走 HTTP 直链；夸克分享会先转存到自己的网盘，
再把任务注入夸克 PC 客户端；客户端未运行时会以所需的调试端口自动启动。若客户端已在运行但没有该端口，
需要从托盘图标退出后重启，面板会明确提示，不会强行结束进程。

## 匹配规则

- 配置路径下存在同名文件：已安装。
- 同名文件位于另一个已配置子目录：可适配（需要把节点值改成对应的相对路径）。
- 去掉常见精度/版本后缀后同名：已安装。
- 文件名相似：按置信度显示为「可适配」或「缺失」。
- 自动应用仅限置信度不低于 `0.86` 的本地匹配。

## 隐私

只有在显式请求下载来源时，工作流中的模型文件名才会发送给 Civitai、Hugging Face 与配置的公开夸克分享；
日常扫描全程在本地完成。查找插件候选时会把缺失节点名称发送给 ComfyUI-Manager 的官方节点映射。
可选的夸克 Cookie 仅以加密形式保存在本机、且位于版本控制忽略的路径下，不写日志，也不由接口返回。

## 开发

在仓库根目录运行测试：

```bash
python -m unittest discover -s tests -v
```

在 Windows 便携版上使用内嵌解释器：

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

前端语法检查：

```bash
node --check web/find_models.js
```

提交前需执行的完整检查清单见 `AGENTS.md`。

## 许可证

MIT

---

<a id="en"></a>

<div align="center">
<p><a href="#zh">简体中文</a> | <b>English</b> | <a href="#ja">日本語</a> | <a href="#ko">한국어</a></p>
</div>

## Features

### Scanning and matching

- Scans explicit model-selector widgets on the live workflow after a workflow opens.
- Scans live widget values, nested custom-widget values, and serialized widget values
  used by dynamic custom loaders.
- Mirrors ComfyUI's workflow overview by scanning embedded model metadata and treating
  invalid official model-selector values as missing.
- Detects model selectors by their model-file option lists, including custom multi-LoRA
  widgets whose type is not `combo`.
- Ignores bypassed/disabled nodes, prioritizes live combo and asset widgets, preserves
  official model URLs, and groups all referencing nodes.
- Recognizes checkpoints, LoRAs, VAEs, ControlNet, text encoders, diffusion models,
  embeddings, and upscale models.
- Uses ComfyUI's configured model paths, including paths from `extra_model_paths.yaml`.
- Distinguishes installed, adaptable, and missing model references, and applies only
  high-confidence local replacements with one click.
- Verifies Chinese-named and other custom model-selector values against files registered
  on disk instead of assuming a stale dropdown value is installed.
- Ignores serialized workflow metadata, URLs, free-text fields, and generic `model`
  fields on non-loader custom nodes to prevent false missing-model reports.

### Sources and downloads

- Finds candidate direct-download URLs without automatically downloading unverified files.
- Shows candidate file sizes and loads successfully downloaded files into their workflow nodes.
- Shows live downloaded bytes, total size, and percentage while a download is running.
- Supports pausing, resuming with HTTP range requests, retrying, and cancelling downloads,
  and keeps downloads running when the panel closes or the page reloads.
- Never overwrites an existing model file, and rejects unknown model categories rather than
  placing files in an incorrect folder.
- Downloads selected Civitai, Hugging Face, or public Quark-share candidates into the
  matching configured ComfyUI model folder.
- Can search a user-configured external model library for exact missing filenames and,
  after explicit confirmation, move them into the matching registered model folder, using
  the native Windows folder selector to pick the library.

### Quark Netdisk integration

- Searches the configured Quark share libraries directly for missing model filenames, and
  builds a persistent local index so repeat queries are answered in milliseconds.
- Download links backed by the Quark share are transferred into your own drive and then
  handed to the official Quark PC client, which runs at client speeds instead of the much
  slower browser path.
- Stores an optional Quark login Cookie per visitor, encrypted at rest with AES-256-GCM
  (HMAC-SHA256-CTR fallback) under a master key protected by Windows DPAPI. The API never
  returns the cookie text, and each visitor only sees their own job list.
- Provides a guided Cookie panel: one click opens `pan.quark.cn`, scrolls to and highlights
  the exact snippet to copy, offers a one-click copy of the DevTools search term, parses
  pasted cookies, and reports red/green validity after the server verifies them.
- Lets you add, delete, and reset the list of Quark model libraries from the panel instead
  of editing configuration files.

### Missing nodes

- Detects node types missing from ComfyUI's live node registry and matches them against
  workflow package metadata plus ComfyUI-Manager's official node map.
- Makes every missing-node card clickable and provides retry plus GitHub search actions.
- Excludes node types already registered by frontend-only LiteGraph extensions.
- Can install missing-node plugins from verified mappings or an explicitly entered GitHub
  repository URL. Only user-selected repositories are installed; duplicate repositories,
  a dependency dry run, core runtime dependency changes, and `pip check` are all enforced
  before installation.

### Panel

- Adds a `查找模型` ("Find models") button to the ComfyUI top run bar, with a legacy run-bar fallback.
- Separates missing models, missing nodes, downloads, and settings into dedicated
  overview-style tabs, and can locate referencing nodes on the canvas.
- Stays closed during startup and mounts inside ComfyUI's native resizable right-side panel.

## Installation

Clone this repository into `ComfyUI/custom_nodes`:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
```

Restart ComfyUI. A persistent button appears in the top run bar after the active-task
control and before the property-panel toggle. If the browser already had ComfyUI open,
press `Ctrl+F5` once so the frontend extension is loaded fresh.

No additional Python packages are required: `aiohttp` is provided by ComfyUI. Installing
`cryptography` enables the preferred AES-256-GCM storage for the Quark Cookie; without it
the plugin falls back to HMAC-SHA256-CTR and says so in the panel.

## Repository sync scripts

For multi-machine development this repository ships three helpers in `scripts/`:

```powershell
.\scripts\setup-dev.bat   # check Git / Python / optional Node, run tests and syntax checks
.\scripts\pull.bat        # refuse to pull when local changes are uncommitted
.\scripts\push.bat        # run tests, stage, commit, push
```

A custom commit message can be passed through
`powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "message"`.

Runtime state such as `models/`, `external_model_folder.json`, `quark_auth/`,
`quark_auth.json`, `quark_libraries.json`, `quark_library_index.json`, and `__pycache__/`
is intentionally ignored. When continuing the project on another machine, read `AGENTS.md`
first, then `PROJECT_CONTEXT.md`: those files preserve the project rules and current state.

## Usage

1. Open or drag a workflow into ComfyUI.
2. The extension scans automatically. You can also click the top-bar button.
3. Review local replacement suggestions.
4. Click **一键加载模型** to load safe high-confidence local matches into their nodes, or
   apply an individual suggestion.
5. For missing models, click **查找下载来源** and pick a Civitai, Hugging Face, or Quark
   candidate. Files are saved into the matching configured model folder.
6. For missing nodes, review the mapped repository before installing, or enter a custom
   GitHub repository URL, then restart ComfyUI.

Download results are search candidates. Verify the model page, license, base model, and
filename before downloading. Some Civitai files require authentication, so their direct URL
may redirect to a sign-in page. Only sources whose filename exactly matches the missing
workflow filename are shown, and matching Quark files are shown as download buttons instead
of fallback search links.

## Quark Netdisk

The **夸克网盘** card in the settings tab has two steps:

1. **Login Cookie** — click the entry button, log in on the opened page, follow the guide to
   copy the Cookie, paste it, then save and verify. The card turns green only when the
   server confirms the login is valid. Cookies are encrypted before they touch the disk,
   scoped per visitor, and never returned by the API.
2. **Model libraries** — list, add, delete, or reset the Quark share links that are searched
   for missing filenames, and re-check reachability at any time. Editing the list invalidates
   the index, which is rebuilt on the next query (about 40 seconds).

Downloads can run in two modes. Plain HTTP is used for Civitai/Hugging Face files. For Quark
shares, the plugin transfers the file into your own drive and injects the task into the Quark
PC client; if the client is not running, the plugin starts it with the required debugging
port. A client that is already running without that port must be quit from its tray icon and
restarted, which the panel explains instead of force-killing processes.

## Matching Rules

- Exact configured path: installed.
- Exact filename in a different configured subdirectory: adaptable, because the node value
  must be updated to the configured relative path.
- Same normalized filename after removing common precision/version suffixes: installed.
- Similar filename: shown as adaptable or missing, depending on confidence.
- Automatic application is limited to local matches with confidence of at least `0.86`.

## Privacy

Workflow model filenames are sent to Civitai, Hugging Face, and the configured public Quark
shares only when you explicitly request download sources. Regular scans stay local. Missing
node names are sent to ComfyUI-Manager's official node map when looking for verified plugin
candidates. The optional Quark Cookie is stored encrypted on the local machine, in a path
excluded from version control; it is never logged and never returned by the API.

## Development

Run the tests from the repository root:

```bash
python -m unittest discover -s tests -v
```

On the portable Windows build, point at the embedded interpreter:

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

Frontend syntax check:

```bash
node --check web/find_models.js
```

See `AGENTS.md` for the full check list used before every commit.

## License

MIT

---

<a id="ja"></a>

<div align="center">
<p><a href="#zh">简体中文</a> | <a href="#en">English</a> | <b>日本語</b> | <a href="#ko">한국어</a></p>
</div>

## 機能

### 走査とマッチング

- ワークフローを開いた後、キャンバス上の明示的なモデル選択ウィジェットを自動走査します。
- 実行時のウィジェット値、カスタムノード内部のネストされたウィジェット値、動的ローダーが使う
  シリアライズ済みウィジェット値も走査します。
- ComfyUI の「ワークフロー概要」と同じ考え方で、埋め込まれたモデルメタデータを読み、
  公式モデル選択値が無効な場合は「未導入」として扱います。
- モデルファイルの選択肢一覧からモデル選択ウィジェットを判定します。種類が `combo` ではない
  カスタム複数 LoRA ウィジェットも対象です。
- バイパス／無効化されたノードは無視し、実行中の combo と asset ウィジェットを優先し、
  公式モデル URL を保持し、同じモデルを参照するノードをまとめて扱います。
- checkpoint、LoRA、VAE、ControlNet、テキストエンコーダ、拡散モデル、embedding、
  アップスケールモデルを認識します。
- `extra_model_paths.yaml` を含む、ComfyUI に設定されたモデルパスを使用します。
- 「導入済み／適合可能／未導入」を区別し、信頼度の高いローカル置換のみをワンクリックで適用します。
- 中国語名などのカスタムモデル選択値は、ディスク上に登録された実ファイルと照合します。
  古いドロップダウン値が残っているだけで「導入済み」と誤判定しません。
- シリアライズされたワークフローメタデータ、URL、自由記述欄、非ローダーノードの汎用 `model`
  フィールドを無視し、誤検出を防ぎます。

### ソースとダウンロード

- 候補の直リンクのみを提示し、検証していないファイルを自動ダウンロードしません。
- 候補のファイルサイズを表示し、ダウンロード完了後に該当ノードへ読み込みます。
- ダウンロード中は受信バイト数、合計サイズ、進捗率をリアルタイム表示します。
- 一時停止、HTTP Range による再開、再試行、キャンセルに対応します。パネルを閉じたりページを
  再読み込みしてもダウンロードは継続し、再度開いたときに進捗を復元します。
- 既存のモデルファイルを上書きしません。未知のモデル分類は拒否し、誤ったフォルダへの保存を防ぎます。
- 選択した Civitai・Hugging Face・Quark 共有の候補を、対応するモデルフォルダへ保存します。
- ユーザー指定の外部モデルライブラリを「完全同名」で検索し、確認後に OS 標準のフォルダ選択で
  ライブラリを指定して、登録済みのモデルフォルダへ移動できます。

### Quark ネットディスク連携

- 設定済みの Quark 共有ライブラリを欠落ファイル名で直接検索し、ローカルに永続インデックスを
  構築するため、2 回目以降の検索はミリ秒で返ります。
- Quark 共有由来のダウンロードは、まず自分のドライブへ転送し、公式 Quark PC クライアントへ
  タスクを渡します。ブラウザ直リンクではなくクライアントの速度で動作します。
- 訪問者ごとに任意の Quark ログイン Cookie を保存できます。保存時は AES-256-GCM
  （利用できない場合は HMAC-SHA256-CTR に降格）で暗号化し、マスターキーは Windows DPAPI で保護します。
  API は Cookie の原文を返さず、タスク一覧も訪問者ごとに分離されます。
- ガイド付きの Cookie パネル：ワンクリックで `pan.quark.cn` を開き、コピーすべき箇所までスクロールして
  強調表示し、DevTools の検索語をワンクリックでコピーできます。貼り付けた内容を解析し、
  サーバー検証後に赤／緑で有効性を示します。
- モデルライブラリのリンクは設定ファイルを直接編集せず、パネルから追加・削除・初期化できます。

### 欠落ノード

- ComfyUI のノードレジストリに存在しないノード種別を検出し、ワークフローのパッケージ情報と
  ComfyUI-Manager の公式ノードマップで照合します。
- 欠落ノードの各カードはクリック可能で、再試行と GitHub 検索を提供します。
- フロントエンドのみの LiteGraph 拡張が登録したノード種別は除外し、誤検出を防ぎます。
- 検証済みマッピング、または明示的に入力した GitHub リポジトリからプラグインをインストールできます。
  インストールするのはユーザーが選んだリポジトリのみで、重複リポジトリの確認、依存関係のドライラン、
  コア実行時依存の変更ブロック、`pip check` を実施します。

### パネル

- ComfyUI 上部の実行バーに `查找模型`（モデルを探す）ボタンを追加し、旧実行バー向けの
  フォールバック位置も用意します。
- 欠落モデル、欠落ノード、ダウンロード、設定を独立したタブに分け、キャンバス上で参照ノードを特定できます。
- 起動時は閉じた状態で、開くと ComfyUI 標準のサイズ変更可能な右側パネル内に表示されます。

## インストール

`ComfyUI/custom_nodes` へクローンします：

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
```

ComfyUI を再起動すると、上部実行バー（実行中タスクの制御の後、プロパティパネル切替の前）に
常設ボタンが表示されます。ブラウザで既に ComfyUI を開いていた場合は、`Ctrl+F5` を 1 回押して
フロントエンド拡張を読み直してください。

追加の Python パッケージは不要です（`aiohttp` は ComfyUI に同梱）。`cryptography` を導入すると
Quark Cookie の保存に AES-256-GCM を使用し、未導入の場合は HMAC-SHA256-CTR に降格して
パネルに実際の方式を表示します。

## リポジトリ同期スクリプト

複数マシンでの開発向けに `scripts/` へ 3 つのスクリプトがあります：

```powershell
.\scripts\setup-dev.bat   # Git / Python / 任意の Node を確認し、テストと構文チェックを実行
.\scripts\pull.bat        # 未コミットの変更がある場合は取り込みを拒否
.\scripts\push.bat        # テスト → ステージ → コミット → プッシュ
```

コミットメッセージは `powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "説明"` で指定できます。

`models/`、`external_model_folder.json`、`quark_auth/`、`quark_auth.json`、`quark_libraries.json`、
`quark_library_index.json`、`__pycache__/` などの実行時状態は意図的に無視されます。
別マシンで続きを開発するときは、まず `AGENTS.md`、次に `PROJECT_CONTEXT.md` を読んでください。

## 使い方

1. ワークフローを ComfyUI で開く、またはドラッグして読み込みます。
2. 自動で走査されます。上部バーのボタンから手動実行もできます。
3. ローカル置換の提案を確認します。
4. `一键加载模型` を押すと、信頼度の高いローカル一致をノードへ書き込みます。個別適用も可能です。
5. 欠落モデルでは `查找下载来源` を押し、Civitai・Hugging Face・Quark の候補を選びます。
   ファイルは対応するモデルフォルダへ保存されます。
6. 欠落ノードでは、マッピング先リポジトリを確認してからインストールするか、任意の GitHub
   リポジトリ URL を入力し、インストール後に ComfyUI を再起動します。

ダウンロード結果はあくまで候補です。ダウンロード前にモデルページ、ライセンス、ベースモデル、
ファイル名を確認してください。Civitai の一部ファイルはログインが必要で、直リンクがサインイン
ページへ転送されることがあります。ファイル名がワークフローの欠落ファイル名と完全一致するソース
のみを表示し、一致した Quark ファイルは検索リンクではなくダウンロードボタンとして表示します。

## Quark ネットディスク

設定タブの「夸克网盘」カードは 2 段階です：

1. **ログイン Cookie** — 入口ボタンを押し、開いたページでログインし、ガイドに従って Cookie を
   コピーして貼り付け、保存して検証します。サーバーがログインの有効性を確認したときだけカードが
   緑になります。Cookie は保存前に暗号化され、訪問者ごとに分離され、API から原文が返ることはありません。
2. **モデルライブラリ** — 欠落ファイル名の検索対象となる Quark 共有リンクを一覧表示し、追加・削除・
   初期化でき、いつでも到達性を再確認できます。リストを変更するとインデックスが無効になり、
   次回の検索時に再構築されます（約 40 秒）。

ダウンロードは 2 方式です。Civitai／Hugging Face は HTTP 直リンク、Quark 共有は自分のドライブへ
転送したうえで Quark PC クライアントへタスクを注入します。クライアントが起動していない場合は
必要なデバッグポート付きで自動起動します。既に起動中でポートがない場合は、トレイアイコンから
終了して再起動する必要があり、パネルはプロセスを強制終了せずにその旨を案内します。

## マッチング規則

- 設定パスに同名ファイルがある：導入済み。
- 別の設定済みサブディレクトリに同名ファイルがある：適合可能（ノード値を相対パスへ変更する必要あり）。
- 一般的な精度・バージョン接尾辞を除いて同名：導入済み。
- 似たファイル名：信頼度に応じて「適合可能」または「未導入」として表示。
- 自動適用は信頼度 `0.86` 以上のローカル一致に限定されます。

## プライバシー

ワークフローのモデルファイル名が Civitai、Hugging Face、設定済みの公開 Quark 共有へ送られるのは、
ダウンロード元を明示的に要求したときだけです。通常の走査はすべてローカルで完結します。
プラグイン候補を探すときは、欠落ノード名が ComfyUI-Manager の公式ノードマップへ送られます。
任意の Quark Cookie は本機に暗号化して保存され、バージョン管理の対象外パスに置かれ、
ログにも API 応答にも出力されません。

## 開発

リポジトリのルートでテストを実行します：

```bash
python -m unittest discover -s tests -v
```

Windows ポータブル版では同梱のインタープリタを使用します：

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

フロントエンドの構文チェック：

```bash
node --check web/find_models.js
```

コミット前に実行する完全なチェックリストは `AGENTS.md` を参照してください。

## ライセンス

MIT

---

<a id="ko"></a>

<div align="center">
<p><a href="#zh">简体中文</a> | <a href="#en">English</a> | <a href="#ja">日本語</a> | <b>한국어</b></p>
</div>

## 기능

### 스캔과 매칭

- 워크플로를 연 뒤 캔버스의 명시적 모델 선택 위젯을 자동으로 스캔합니다.
- 실행 중인 위젯 값, 커스텀 노드 내부의 중첩 위젯 값, 동적 로더가 사용하는 직렬화된 위젯 값도 스캔합니다.
- ComfyUI의 "워크플로 개요"와 같은 방식으로 내장 모델 메타데이터를 읽고, 잘못된 공식 모델 선택 값은
  "누락"으로 처리합니다.
- 모델 파일 선택 목록을 기준으로 모델 선택 위젯을 판별하며, 타입이 `combo`가 아닌 커스텀 다중 LoRA
  위젯도 포함합니다.
- 바이패스/비활성 노드는 무시하고, 실행 중인 combo 및 asset 위젯을 우선하며, 공식 모델 URL을 보존하고,
  같은 모델을 참조하는 노드를 하나로 묶습니다.
- checkpoint, LoRA, VAE, ControlNet, 텍스트 인코더, 확산 모델, embedding, 업스케일 모델을 인식합니다.
- `extra_model_paths.yaml`을 포함해 ComfyUI에 설정된 모델 경로를 사용합니다.
- "설치됨 / 적용 가능 / 누락"을 구분하고, 신뢰도가 높은 로컬 대체만 한 번의 클릭으로 적용합니다.
- 중국어 이름 등 커스텀 모델 선택 값은 디스크에 등록된 실제 파일과 대조합니다. 오래된 드롭다운 값이
  남아 있다는 이유만으로 "설치됨"으로 오판하지 않습니다.
- 직렬화된 워크플로 메타데이터, URL, 자유 입력 필드, 로더가 아닌 노드의 일반 `model` 필드는 무시해
  잘못된 누락 보고를 막습니다.

### 소스와 다운로드

- 후보 직접 링크만 제시하며, 검증되지 않은 파일을 자동으로 내려받지 않습니다.
- 후보 파일 크기를 표시하고, 다운로드가 끝나면 해당 노드에 파일을 다시 불러옵니다.
- 다운로드 중 수신 바이트, 전체 크기, 진행률을 실시간으로 표시합니다.
- 일시정지, HTTP Range 이어받기, 재시도, 취소를 지원합니다. 패널을 닫거나 페이지를 새로고침해도
  다운로드는 계속되며, 다시 열면 진행 상황이 복원됩니다.
- 기존 모델 파일을 덮어쓰지 않으며, 알 수 없는 모델 분류는 거부해 파일이 잘못된 폴더에 저장되는 것을 막습니다.
- 선택한 Civitai·Hugging Face·Quark 공유 후보를 해당 모델 폴더로 내려받습니다.
- 사용자가 지정한 외부 모델 라이브러리에서 "파일명 완전 일치"로 검색하고, 확인 후 운영체제 기본 폴더
  선택기로 라이브러리를 지정해 등록된 모델 폴더로 이동할 수 있습니다.

### Quark 넷디스크 연동

- 설정된 Quark 공유 라이브러리에서 누락된 파일명을 직접 검색하고, 로컬에 영구 인덱스를 만들어
  두 번째 검색부터는 밀리초 단위로 응답합니다.
- Quark 공유에서 온 다운로드는 먼저 내 드라이브로 전송한 뒤 공식 Quark PC 클라이언트에 작업을 넘깁니다.
  브라우저 직접 링크가 아니라 클라이언트 속도로 동작합니다.
- 방문자마다 선택적으로 Quark 로그인 Cookie를 저장할 수 있습니다. 저장 시 AES-256-GCM
  (사용할 수 없으면 HMAC-SHA256-CTR로 대체)으로 암호화하고, 마스터 키는 Windows DPAPI로 보호합니다.
  API는 Cookie 원문을 반환하지 않으며 작업 목록도 방문자별로 분리됩니다.
- 안내형 Cookie 패널: 클릭 한 번으로 `pan.quark.cn`을 열고, 복사해야 할 부분까지 스크롤해 강조 표시하며,
  DevTools 검색어를 한 번에 복사할 수 있습니다. 붙여넣은 내용을 분석하고 서버 검증 후 빨강/초록으로
  유효성을 표시합니다.
- 모델 라이브러리 링크는 설정 파일을 직접 편집하지 않고 패널에서 추가·삭제·초기화할 수 있습니다.

### 누락 노드

- ComfyUI 노드 레지스트리에 없는 노드 타입을 감지해 워크플로 패키지 정보와 ComfyUI-Manager 공식
  노드 맵으로 대조합니다.
- 누락 노드 카드는 모두 클릭할 수 있으며 재시도와 GitHub 검색을 제공합니다.
- 프런트엔드 전용 LiteGraph 확장이 등록한 노드 타입은 제외해 잘못된 보고를 막습니다.
- 검증된 매핑 또는 직접 입력한 GitHub 저장소에서 플러그인을 설치할 수 있습니다. 사용자가 선택한
  저장소만 설치하며, 중복 저장소 확인, 의존성 드라이런, 핵심 런타임 의존성 변경 차단, `pip check`를
  모두 수행합니다.

### 패널

- ComfyUI 상단 실행 바에 `查找模型`(모델 찾기) 버튼을 추가하고, 구형 실행 바용 대체 위치도 제공합니다.
- 누락 모델, 누락 노드, 다운로드, 설정을 독립 탭으로 나누고 캔버스에서 참조 노드를 찾을 수 있습니다.
- 시작 시에는 닫혀 있고, 열면 ComfyUI 기본 크기 조절 가능한 오른쪽 패널 안에 표시됩니다.

## 설치

`ComfyUI/custom_nodes`에 클론합니다:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/mclaughlinrosemary927/ComfyUI_FindModels.git
```

ComfyUI를 재시작하면 상단 실행 바(실행 중 작업 제어 뒤, 속성 패널 토글 앞)에 상시 버튼이 나타납니다.
브라우저에 이미 ComfyUI가 열려 있었다면 `Ctrl+F5`를 한 번 눌러 프런트엔드 확장을 다시 불러오세요.

추가 Python 패키지는 필요하지 않습니다(`aiohttp`는 ComfyUI에 포함). `cryptography`를 설치하면
Quark Cookie 저장에 AES-256-GCM을 사용하고, 없으면 HMAC-SHA256-CTR로 대체하며 패널에 실제 방식을
표시합니다.

## 저장소 동기화 스크립트

여러 PC에서 개발할 때를 위해 `scripts/`에 세 가지 스크립트가 있습니다:

```powershell
.\scripts\setup-dev.bat   # Git / Python / 선택적 Node 확인 후 테스트와 구문 검사 실행
.\scripts\pull.bat        # 커밋되지 않은 변경이 있으면 가져오기를 거부
.\scripts\push.bat        # 테스트 → 스테이지 → 커밋 → 푸시
```

커밋 메시지는 `powershell -ExecutionPolicy Bypass -File .\scripts\push.ps1 "설명"`으로 지정할 수 있습니다.

`models/`, `external_model_folder.json`, `quark_auth/`, `quark_auth.json`, `quark_libraries.json`,
`quark_library_index.json`, `__pycache__/` 같은 실행 상태는 의도적으로 무시됩니다.
다른 PC에서 이어서 개발할 때는 먼저 `AGENTS.md`, 다음으로 `PROJECT_CONTEXT.md`를 읽으세요.

## 사용법

1. 워크플로를 ComfyUI에서 열거나 끌어다 놓습니다.
2. 자동으로 스캔되며, 상단 바 버튼으로 수동 실행할 수도 있습니다.
3. 로컬 대체 제안을 확인합니다.
4. `一键加载模型`을 누르면 신뢰도 높은 로컬 일치 항목을 노드에 기록하고, 개별 적용도 가능합니다.
5. 누락 모델에서는 `查找下载来源`을 눌러 Civitai·Hugging Face·Quark 후보를 선택합니다.
   파일은 해당 모델 폴더에 저장됩니다.
6. 누락 노드는 매핑된 저장소를 확인한 뒤 설치하거나, 직접 GitHub 저장소 URL을 입력하고 설치 후
   ComfyUI를 재시작합니다.

다운로드 결과는 후보일 뿐입니다. 내려받기 전에 모델 페이지, 라이선스, 베이스 모델, 파일명을 확인하세요.
일부 Civitai 파일은 로그인이 필요해 직접 링크가 로그인 페이지로 이동할 수 있습니다. 파일명이 워크플로의
누락 파일명과 정확히 일치하는 소스만 표시하며, 일치한 Quark 파일은 검색 링크 대신 다운로드 버튼으로
표시합니다.

## Quark 넷디스크

설정 탭의 "夸克网盘" 카드는 두 단계입니다:

1. **로그인 Cookie** — 진입 버튼을 눌러 열린 페이지에서 로그인하고, 안내에 따라 Cookie를 복사해
   붙여넣은 뒤 저장하고 검증합니다. 서버가 로그인 유효성을 확인했을 때만 카드가 초록색이 됩니다.
   Cookie는 저장 전에 암호화되고 방문자별로 분리되며, API로 원문이 반환되지 않습니다.
2. **모델 라이브러리** — 누락 파일명 검색 대상인 Quark 공유 링크를 조회·추가·삭제·초기화하고
   언제든 도달성을 다시 확인할 수 있습니다. 목록을 변경하면 인덱스가 무효화되고 다음 조회에서
   다시 만들어집니다(약 40초).

다운로드는 두 방식입니다. Civitai/Hugging Face는 HTTP 직접 링크를 쓰고, Quark 공유는 내 드라이브로
전송한 뒤 Quark PC 클라이언트에 작업을 주입합니다. 클라이언트가 실행 중이 아니면 필요한 디버그 포트와
함께 자동 실행합니다. 이미 실행 중인데 포트가 없으면 트레이 아이콘에서 종료 후 재시작해야 하며,
패널은 프로세스를 강제 종료하지 않고 그 사실을 안내합니다.

## 매칭 규칙

- 설정된 경로에 같은 이름 파일이 있음: 설치됨.
- 다른 설정된 하위 폴더에 같은 이름 파일이 있음: 적용 가능(노드 값을 해당 상대 경로로 바꿔야 함).
- 일반적인 정밀도/버전 접미사를 제거한 뒤 같은 이름: 설치됨.
- 비슷한 파일명: 신뢰도에 따라 "적용 가능" 또는 "누락"으로 표시.
- 자동 적용은 신뢰도 `0.86` 이상의 로컬 일치로 제한됩니다.

## 개인정보

워크플로의 모델 파일명이 Civitai, Hugging Face, 설정된 공개 Quark 공유로 전송되는 것은 다운로드 소스를
명시적으로 요청했을 때뿐입니다. 일반 스캔은 전부 로컬에서 수행됩니다. 플러그인 후보를 찾을 때는 누락
노드 이름이 ComfyUI-Manager 공식 노드 맵으로 전송됩니다. 선택적 Quark Cookie는 이 PC에 암호화되어
저장되고 버전 관리 대상이 아닌 경로에 놓이며, 로그와 API 응답에 출력되지 않습니다.

## 개발

저장소 루트에서 테스트를 실행합니다:

```bash
python -m unittest discover -s tests -v
```

Windows 포터블 빌드에서는 내장 인터프리터를 사용합니다:

```powershell
python_embeded\python.exe -B -c "import sys, unittest; sys.path.insert(0, '.'); unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))"
```

프런트엔드 구문 검사:

```bash
node --check web/find_models.js
```

커밋 전 전체 점검 목록은 `AGENTS.md`를 참고하세요.

## 라이선스

MIT
