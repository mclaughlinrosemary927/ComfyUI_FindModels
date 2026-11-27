<div align="center">

<img src="assets/logo.svg" width="104" height="104" alt="ComfyUI FindModels 图标">

<h1>ComfyUI_FindModels</h1>

<p><b>在 ComfyUI 工作流里找出缺失的模型与节点 —— 本机已有的直接替换，没有的从 Civitai、Hugging Face、夸克网盘取回。</b><br>
不用手改配置文件，也不用在多个标签页之间反复核对文件名。</p>

<p>
  <img alt="version" src="https://img.shields.io/badge/version-1.26.9-1f8fd6?style=flat-square">
  <img alt="ComfyUI custom node" src="https://img.shields.io/badge/ComfyUI-custom--node-5ad2ff?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.10-3b82f6?style=flat-square">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-16a34a?style=flat-square">
</p>

<p><b>简体中文</b> | <a href="README.en.md">English</a> | <a href="README.ja.md">日本語</a> | <a href="README.ko.md">한국어</a></p>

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
