<div align="center">

<img src="assets/logo.svg" width="104" height="104" alt="ComfyUI FindModels logo">

<h1>ComfyUI_FindModels</h1>

<p><b>Find the models and nodes a ComfyUI workflow is missing — swap in what you already have, download the rest from Civitai, Hugging Face, or a Quark share.</b><br>
No hand-edited config files, no hunting filenames across browser tabs.</p>

<p>
  <img alt="version" src="https://img.shields.io/badge/version-1.26.9-1f8fd6?style=flat-square">
  <img alt="ComfyUI custom node" src="https://img.shields.io/badge/ComfyUI-custom--node-5ad2ff?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.10-3b82f6?style=flat-square">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-16a34a?style=flat-square">
</p>

<p><a href="README.md">简体中文</a> | <b>English</b> | <a href="README.ja.md">日本語</a> | <a href="README.ko.md">한국어</a></p>

<p><a href="#features">Features</a> · <a href="#installation">Installation</a> · <a href="#usage">Usage</a> · <a href="#quark-netdisk">Quark Netdisk</a> · <a href="#matching-rules">Matching Rules</a> · <a href="#development">Development</a></p>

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
