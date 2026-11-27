# PROJECT_CONTEXT.md

本文件是新电脑 / 新会话接续 `ComfyUI_FindModels` 的状态与流程入口。GitHub 只能同步文件，不能还原旧聊天气泡；接续依靠仓库里的上下文文件，不依靠恢复对话 UI。

## 当前项目状态

- 项目名：`ComfyUI_FindModels`
- GitHub：`https://github.com/mclaughlinrosemary927/ComfyUI_FindModels`
- 主分支：`main`
- 版本号：`1.26.10`（`pyproject.toml`）
- 用途：扫描当前 ComfyUI 工作流，识别缺失模型与缺失节点，只显示尚未解决的依赖，并辅助加载、迁移、下载与安装。

## 模块职责

| 文件 | 职责 |
|---|---|
| `find_models.py` | ComfyUI HTTP 路由、工作流扫描、外部模型库、下载任务、夸克登录态与模型库管理 |
| `model_finder.py` | 模型引用提取、分类、installed / adaptable / missing 判定 |
| `node_installer.py` | 缺失节点识别与 GitHub 安装 |
| `quark_auth_crypto.py` | 登录态加解密（AES-256-GCM，DPAPI 包裹主密钥） |
| `quark_client_fetch.py` | 分享解析 → 转存 → 注入夸克 PC 客户端下载 → 校验（含独立 CLI） |
| `quark_library_index.py` | 两个（可增删）分享库的持久文件索引 |
| `web/find_models.js` / `.css` | 前端面板、工作流快照、扫描、下载与安装交互、夸克设置区 |
| `tests/` | 回归测试（扫描、下载、加密隔离、库链接、索引） |
| `scripts/` | `setup-dev` / `pull` / `push` 三个一键脚本（`.bat` 包 `.ps1`） |
| `assets/` | LOGO：`logo.svg`（矢量，README 使用）、`logo.png` 512、`logo-256.png`、`logo-128.png`（注册表图标） |

## 已完成的主要能力

- 顶部 `查找模型` 按钮 + 右侧可拖拽面板，四个标签页：缺失模型 / 缺失节点 / 下载任务 / 设置。
- 对齐 ComfyUI 内置「工作流总览」的依赖识别；只显示未解决项。
- 本地替换、外部模型库精确迁移、Civitai / Hugging Face / 夸克三类下载源。
- 下载任务进度、速度、剩余时间、暂停 / 继续 / 取消 / 重试；面板关闭后继续。
- 缺失节点按官方映射或自定义仓库安装，安装前做依赖试运行与 `pip check`。
- 夸克：加密登录态（按访问者隔离）、Cookie 抓取引导面板、模型库链接增删、持久索引、经官方客户端下载。

## 版本记录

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
