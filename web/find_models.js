import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const EXTENSION = "ComfyUI.FindModels";
let lastResult = null;
let toolbarObserver = null;
let downloadMonitor = null;
let workflowMonitor = null;
let activeTab = "models";
let scanRequestId = 0;
let scanTimer = null;
let enrichTimer = null;
// 同一次扫描可能被「工作流变化」「点设置页入口」「手动重新扫描」同时触发：
// 用这个标记保证设置页的本地扫描不会叠着发两份请求
let scanInFlight = false;
// 正在跑的那次扫描属于哪份画布：同一画布的重复触发直接复用，不再叠请求。
// 面板每开一次、按钮每点一次都会调 scan()，没有这个判据就是排队打后端。
let scanInFlightSignature = "";
// 设置页两个目录入口的共享状态：列表数量由渲染时回填，扫描结果由后端返回体回填
const folderCounts = { external: 0, local: 0 };
const folderCountsLoaded = new Set();
let localScanState = {
  status: "idle",
  roots: [],
  ready: [],
  relink: [],
  unresolved: 0,
  seconds: null,
  at: 0,
  error: "",
  // 结果来源：quick = 工作流变化触发的快速扫描（不重读本地文件索引，可能漏掉新放进去的文件）
  //           fresh = 显式重新扫描（fresh=true，本地索引已重置）
  source: "idle",
  // 产生这批结果时的工作流签名：签名变了说明结果是旧的，只标注不自动重扫
  signature: "",
};
let observedWorkflowSignature = "";
let nativeDockState = null;
const resolvedNodePackages = new Set();
const nodeActivities = new Map();
const downloadStatuses = new Map();
// 点过“下载到模型目录”的按钮：任务结束后（完成 / 失败 / 被取消 / 被移除）要把按钮恢复成可点，
// 否则取消任务后按钮会一直停在“后台下载中”，看起来像还在下载
const downloadButtons = new Map();
// 节点安装任务：jobId -> { activityKey, title, button, settled }
// 进度由后端任务上报，这里只负责把百分比回填到按钮、任务列表和缺失节点列表
const installTrackers = new Map();
// 缺失节点页那条绿色进度条跟哪一次安装走：最后一次点下安装的 activityKey。
// 批量安装时界面只展示“当前这一个”的进度，其余任务仍在“下载任务”页签里逐个可见。
let primaryInstallKey = null;
let primaryInstallJobId = null;
let bulkInstallInProgress = false;
// 「工作流识别安装」：已保存工作流的清单、当前识别结果、每一行的运行时状态
// （rows 按 package.key 存安装进展，重新识别时清空，避免旧状态黏在新结果上）
const wfInstall = {
  loaded: false,
  loading: false,
  error: "",
  items: [],
  roots: [],
  search: "",
  pluginSearch: "",
  selectedRel: "",
  selectedPath: "",
  inspection: null,
  inspecting: false,
  inspectError: "",
  selectedRow: "",
  selectedPlugin: "",
  rows: new Map(),
  running: false,
  status: "",
};
const confirmedModelSelections = new Map();
const attemptedRelinks = new Set();
const relinkNotices = [];

// ComfyUI 前端 fetchApi 默认 60 秒超时（超时报 “Fetch timeout”）。完整扫描、模型库首次建索引都可能超过，
// 这里显式放宽：普通请求 180 秒，手动重新扫描 300 秒，重建模型库索引不限时。
const REQUEST_TIMEOUT_MS = 180000;
const RESCAN_TIMEOUT_MS = 300000;

function requestErrorText(error) {
  return error?.name === "TimeoutError" ? "请求超时，请稍后重试" : (error?.message || String(error));
}

// 外部模型库的复制 / 定位是新增路由：老进程没重启时只会回 404 / 405，
// 原文是「Method Not Allowed」，得换成一句能照着做的话。
function externalActionErrorText(error) {
  if (error?.status === 404 || error?.status === 405) {
    return "复制 / 定位接口还没生效：重启 ComfyUI 后可用（剪切不受影响）";
  }
  return requestErrorText(error);
}

// 后端时间戳是秒级 epoch：统一转成“刚刚 / N 分钟前”，检测记录与扫描结果共用
function checkAgeText(at) {
  const seconds = Math.round((Date.now() - Number(at || 0) * 1000) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
}

function normalizedModelValue(value) {
  return typeof value === "string" ? value.replaceAll("\\", "/").replace(/^\/+/, "") : "";
}

function collectModelValues(value, output = []) {
  if (typeof value === "string") {
    if (/\.(bin|ckpt|gguf|onnx|pt|pth|safetensors|sft)$/i.test(value)) {
      output.push(value);
    }
    return output;
  }
  if (Array.isArray(value)) {
    value.forEach((item) => collectModelValues(item, output));
    return output;
  }
  if (value && typeof value === "object") {
    Object.values(value).forEach((item) => collectModelValues(item, output));
  }
  return output;
}

function modelSelectionKey(nodeId, widgetName) {
  return `${String(nodeId)}:${String(widgetName || "")}`;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;",
  })[char]);
}

async function copyText(value) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(String(value));
    return;
  }
  const input = document.createElement("textarea");
  input.value = String(value);
  input.style.position = "fixed";
  input.style.opacity = "0";
  document.body.appendChild(input);
  input.select();
  document.execCommand("copy");
  input.remove();
}

function markCopied(button) {
  if (!button) return;
  button.classList.add("is-copied");
  window.clearTimeout(button._copiedTimer);
  button._copiedTimer = window.setTimeout(() => button.classList.remove("is-copied"), 1300);
}

// 缺失节点仓库的镜像源。镜像都是「前缀 + GitHub 完整地址」，只有 GitHub 官方与极狐是直链。
// `clone` 表示该镜像能直接拼出 git clone 地址（极狐的仓库路径带随机短码，只能跳搜索页）。
const NODE_REPO_MIRRORS = [
  { key: "github", label: "GitHub 官方", note: "推荐", clone: "", build: (repo) => `https://github.com/${repo}` },
  { key: "gitcode", label: "极狐", note: "稳定", clone: null, build: (repo) => `https://gitcode.com/search?q=${encodeURIComponent(repo)}` },
  { key: "gh-proxy", label: "gh-proxy", clone: "https://gh-proxy.com/", build: (repo) => `https://gh-proxy.com/https://github.com/${repo}` },
  { key: "qninq", label: "gh.qninq", clone: "https://gh.qninq.cn/", build: (repo) => `https://gh.qninq.cn/https://github.com/${repo}` },
  { key: "ghfast", label: "ghfast", clone: "https://ghfast.top/", build: (repo) => `https://ghfast.top/https://github.com/${repo}` },
  { key: "llkk", label: "gh.llkk.cc", clone: "https://gh.llkk.cc/", build: (repo) => `https://gh.llkk.cc/https://github.com/${repo}` },
];

const NODE_MIRROR_STORAGE_KEY = "findmodels.nodeMirror";
let nodeMirrorKey = "github";
try {
  const savedMirror = localStorage.getItem(NODE_MIRROR_STORAGE_KEY);
  if (NODE_REPO_MIRRORS.some((mirror) => mirror.key === savedMirror)) nodeMirrorKey = savedMirror;
} catch (error) {
  // 隐私模式 / 存储被禁用时保持默认镜像，不影响功能
}

function currentMirror() {
  return NODE_REPO_MIRRORS.find((mirror) => mirror.key === nodeMirrorKey) || NODE_REPO_MIRRORS[0];
}

function setNodeMirror(key) {
  const mirror = NODE_REPO_MIRRORS.find((item) => item.key === key);
  if (!mirror || mirror.key === nodeMirrorKey) return mirror || null;
  nodeMirrorKey = mirror.key;
  try {
    localStorage.setItem(NODE_MIRROR_STORAGE_KEY, mirror.key);
  } catch (error) {
    // 存不下就只在本次会话生效
  }
  return mirror;
}

function mirrorUrl(mirror, repoId) {
  const repo = String(repoId || "").replace(/^\/+|\/+$/g, "");
  if (!repo) return "";
  return mirror.build(repo);
}

function formatSize(value) {
  const size = Number(value);
  if (!Number.isFinite(size) || size <= 0) return "大小未知";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(Math.floor(Math.log(size) / Math.log(1024)), units.length - 1);
  return `${(size / (1024 ** index)).toFixed(index > 1 ? 2 : 0)} ${units[index]}`;
}

function statusText(status) {
  return {
    adaptable: "路径不一致，可一键加载",
    missing: "缺失",
  }[status] || status;
}

// 实时速度：优先用客户端自报值（speed_source=client），拿不到时显示“测速中”而不是 0，
// 避免用户误以为卡住；估算值加“≈”前缀，与客户端实测值区分开。
function currentSpeedText(job) {
  const speed = Number(job.speed) || 0;
  if (speed > 0) {
    const prefix = job.speed_source === "client" ? "" : "≈";
    return `↓ ${prefix}${formatSize(speed)}/s`;
  }
  if (job.status === "downloading") return "↓ 测速中…";
  return "";
}

function downloadProgressText(job) {
  const downloaded = formatSize(job.downloaded);
  const total = Number(job.total);
  const details = [
    currentSpeedText(job),
    job.elapsed ? `已耗时 ${formatDuration(job.elapsed)}` : "",
    job.eta ? `预计剩余 ${formatDuration(job.eta)}` : "",
  ].filter(Boolean).join(" · ");
  if (!Number.isFinite(total) || total <= 0) return `已下载 ${downloaded}${details ? ` · ${details}` : ""}`;
  const percent = Math.min(100, Math.round((Number(job.downloaded || 0) / total) * 100));
  return `已下载 ${downloaded} / ${formatSize(total)} · ${percent}%${details ? ` · ${details}` : ""}`;
}

function formatDuration(value) {
  const seconds = Math.max(0, Math.round(Number(value) || 0));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  return hours ? `${hours}小时${minutes}分` : minutes ? `${minutes}分${rest}秒` : `${rest}秒`;
}

function downloadStatusText(job) {
  if (job.status === "failed") return `失败：${job.error || "未知错误"}`;
  if (job.status === "searching") {
    const phase = SEARCHING_PHASE_TEXT[job.phase] || "正在夸克模型库查找完全同名文件";
    return `${phase}${job.provider ? ` · ${job.provider}` : ""}`;
  }
  if (job.status === "paused") return `已暂停 · ${downloadProgressText(job)}`;
  if (job.status === "pausing") return `正在暂停 · ${downloadProgressText(job)}`;
  if (job.status === "cancelled") return "已取消";
  if (job.status === "completed") return `下载完成 · ${formatSize(job.total)}`;
  if (job.status === "queued") return `等待下载 · ${downloadProgressText(job)}`;
  return downloadProgressText(job);
}

function downloadControlsHtml(job) {
  // 查库阶段只提供取消；任务失败时在列表里直接给出后端返回的真实原因
  if (job.status === "searching") {
    return `<button data-download-control="cancel" data-job-id="${escapeHtml(job.id)}">取消</button>`;
  }
  const pause = ["queued", "downloading"].includes(job.status)
    ? `<button data-download-control="pause" data-job-id="${escapeHtml(job.id)}">暂停</button>` : "";
  const resume = ["paused", "failed"].includes(job.status)
    ? `<button data-download-control="resume" data-job-id="${escapeHtml(job.id)}">${job.status === "failed" ? "重试" : "继续"}</button>` : "";
  const cancel = !["completed", "cancelled"].includes(job.status)
    ? `<button data-download-control="cancel" data-job-id="${escapeHtml(job.id)}">取消</button>` : "";
  return pause + resume + cancel;
}

function isExplicitModelWidget(name) {
  const normalized = String(name || "").toLowerCase().replace(/[^a-z0-9_]+/g, "");
  const exact = new Set([
    "ckpt_name", "checkpoint_name", "lora_name", "vae_name", "control_net_name",
    "controlnet_name", "clip_name", "clip_vision", "clip_vision_name", "text_encoder_name",
    "unet_name", "diffusion_model", "diffusion_model_name", "upscale_model",
    "upscale_model_name", "embedding_name", "lora", "loras", "lycoris", "lycorises",
  ]);
  return exact.has(normalized)
    || /^(?:lora|lycoris)_?\d+$/.test(normalized)
    || /^(?:ckpt|checkpoint|vae|controlnet|control_net|clip|clip_vision|text_encoder|unet|diffusion_model|upscale_model)_?\d+$/.test(normalized)
    || /^(?:model|model_name)_\d+$/.test(normalized);
}

function isModelNodeType(type) {
  const normalized = String(type || "").toLowerCase().replace(/[^a-z0-9_]+/g, "");
  return [
    "loader", "model", "instantid", "instant_id", "ipadapter", "ip_adapter",
    "samloader", "sam_loader", "ultralytics", "detector",
    "checkpoint", "lora", "vae", "controlnet", "clip", "textencode",
    "text_encoder", "unet", "diffusion", "upscale", "embedding",
  ].some((hint) => normalized.includes(hint));
}

const MODEL_FILE_PATTERN = /\.(bin|ckpt|gguf|onnx|pt|pth|safetensors|sft)$/i;

function isModelFileValue(value) {
  return typeof value === "string" && !value.includes("://") && MODEL_FILE_PATTERN.test(value.trim());
}

function normalizedWidgetValue(value) {
  return typeof value === "string" ? value.replace(/\\/g, "/").trim().toLowerCase() : "";
}

// 子图内部节点不在 rootGraph._nodes 里，不递归就会整片漏掉（模型与节点都漏）
function collectGraphNodes(graph, prefix = "", seen = new Set()) {
  const collected = [];
  if (!graph || seen.has(graph)) return collected;
  seen.add(graph);
  for (const node of graph._nodes || []) {
    const id = prefix ? `${prefix}:${node.id}` : String(node.id);
    collected.push({ node, id });
    const inner = node?.subgraph && node.subgraph !== graph ? node.subgraph : null;
    if (inner) collected.push(...collectGraphNodes(inner, id, seen));
  }
  return collected;
}

// 输入槽已连线时控件值由上游决定，不能当成「缺失的模型」去报
function connectedWidgetNames(node) {
  const names = new Set();
  for (const input of node?.inputs || []) {
    if (!input || input.link == null) continue;
    const name = input.widget?.name || input.name;
    if (name) names.add(name);
  }
  return names;
}

function workflowSnapshot() {
  let serializedGraph = null;
  try {
    serializedGraph = app.graph?.serialize?.();
  } catch (error) {
    console.debug("[ComfyUI_FindModels] Unable to serialize graph", error);
  }
  const nodes = collectGraphNodes(app.graph).map(({ node, id: nodeKey }) => {
      let serialized = null;
      try {
        serialized = node.serialize?.();
      } catch (error) {
        console.debug("[ComfyUI_FindModels] Unable to serialize node", node.type, error);
      }
      const widgetsValues = serialized?.widgets_values || [];
      const connectedNames = connectedWidgetNames(node);
      const connectedValues = new Set(
        (node.widgets || [])
          .filter((widget) => connectedNames.has(widget.name) && typeof widget.value === "string")
          .map((widget) => widget.value)
      );
      // 已连线控件的值不参与模型判定，连名字都没有的 widgets_values 也要一起摘掉，
      // 否则后端只能靠「节点类型像加载器」猜，容易把被上游覆盖的旧值当缺失。
      const payloadWidgetsValues = Array.isArray(widgetsValues)
        ? widgetsValues.map((value) => (
          typeof value === "string" && connectedValues.has(value) ? null : value
        ))
        : widgetsValues;
      const selectedValues = new Set([
        ...collectModelValues(widgetsValues),
        ...(node.widgets || []).flatMap((widget) => collectModelValues(widget.value)),
      ].filter((value) => typeof value === "string"));
      const properties = serialized?.properties || node.properties || {};
      const packageId = [properties.aux_id, properties.cnr_id, properties.package_id]
        .find((value) => typeof value === "string" && value.trim());
      const packageVersion = [properties.ver, properties.version]
        .find((value) => typeof value === "string" && value.trim());
      return {
        id: nodeKey,
        type: node.type,
        package_id: packageId || null,
        package_version: packageVersion || null,
        active: ![2, 4].includes(node.mode),
        frontend_registered: Boolean(
          globalThis.LiteGraph?.registered_node_types?.[node.type]
          || node.constructor?.type === node.type
          || node.constructor?.nodeData?.name === node.type
        ),
        models: (node.properties?.models || []).filter((model) => selectedValues.has(model.name)),
        widgets_values: payloadWidgetsValues,
        widgets: (node.widgets || []).flatMap((widget) => {
          let rawValues = widget.options?.values;
          if (typeof rawValues === "function") {
            try {
              // 参考实现 resolveComboValues 就是把控件本身传进去取值
              rawValues = rawValues(widget);
            } catch (error) {
              console.debug("[ComfyUI_FindModels] Unable to inspect combo values", widget.name, error);
            }
          }
          // 与 resolveComboValues 一致：数组 / 函数 / 对象（取键）三种形态都算选项，
          // 只认数组会让对象形态的下拉框丢掉全部选项证据，进而把已就绪判成缺失。
          const values = Array.isArray(rawValues)
            ? rawValues
            : rawValues && typeof rawValues === "object" ? Object.keys(rawValues) : [];
          const hasModelOptions = values.some((value) =>
            typeof value === "string" && /\.(bin|ckpt|gguf|onnx|pt|pth|safetensors|sft)$/i.test(value)
          );
          const isAsset = widget.type === "asset";
          const nestedModelValues = collectModelValues(widget.value);
          // 参考实现（内置「工作流总览 → 问题」）只认 combo / asset 控件，
          // 不再依赖节点名或控件名猜：只要是下拉框且值像模型文件，就纳入识别范围。
          const isComboModel = widget.type === "combo" && isModelFileValue(widget.value);
          const isModelSelector = isAsset || hasModelOptions || isComboModel
            || isExplicitModelWidget(widget.name)
            || (isModelNodeType(node.type) && nestedModelValues.length > 0);
          const normalizedValue = normalizedModelValue(widget.value) || null;
          const normalizedNestedValues = nestedModelValues
            .map((value) => normalizedModelValue(value))
            .filter(Boolean);
          const selectionKey = modelSelectionKey(nodeKey, widget.name);
          const confirmedValue = confirmedModelSelections.get(selectionKey);
          if (
            confirmedValue
            && confirmedValue !== normalizedValue
            && !normalizedNestedValues.includes(confirmedValue)
          ) {
            confirmedModelSelections.delete(selectionKey);
          }
          const optionValueValid = hasModelOptions && (
            (normalizedValue !== null && values.some((value) =>
              typeof value === "string" && normalizedModelValue(value) === normalizedValue
            ))
            || normalizedNestedValues.some((nestedValue) => values.some((value) =>
              typeof value === "string" && normalizedModelValue(value) === nestedValue
            ))
          );
          const modelValueValid = (
            confirmedValue
            && (confirmedValue === normalizedValue || normalizedNestedValues.includes(confirmedValue))
          )
            ? true
            // 控件确实是模型下拉框（选项里有模型文件）但当前值不在选项里：
            // 这是节点“现在加载不了”的硬事实，必须回报 false，否则会把别的目录的同名文件当成已就绪。
            : hasModelOptions
            ? Boolean(optionValueValid)
            : null;
          // 控件自己的下拉选项是最权威的证据：ComfyUI 校验就是拿它做字面比对。
          const currentValue = typeof widget.value === "string" ? widget.value : "";
          const optionExact = values.length && currentValue
            ? values.includes(currentValue)
            : null;
          const optionAlt = optionExact === false && isModelFileValue(currentValue)
            ? (values.find((value) => normalizedWidgetValue(value) === normalizedWidgetValue(currentValue))
              || values.find((value) => normalizedWidgetValue(value).split("/").pop()
                === normalizedWidgetValue(currentValue).split("/").pop())
              || null)
            : null;
          const modelMetadata = (node.properties?.models || []).find((model) =>
            typeof widget.value === "string" && model.name === widget.value
          );
          return [{
            name: widget.name,
            type: widget.type,
            value: connectedNames.has(widget.name) ? null : widget.value,
            connected: connectedNames.has(widget.name),
            model_selector: isModelSelector && !connectedNames.has(widget.name),
            model_value_valid: modelValueValid,
            option_exact: optionExact,
            option_alt: optionAlt,
            asset_selector: isAsset,
            directory: modelMetadata?.directory
              || widget.options?.directory
              || widget.options?.folder
              || widget.options?.model_folder,
            source_url: modelMetadata?.url,
            source_hash: modelMetadata?.hash,
            source_hash_type: modelMetadata?.hash_type,
            source_size: modelMetadata?.size,
          }];
        }),
      };
    }) || [];
  return {
    models: serializedGraph?.models || [],
    nodes,
  };
}

function workflowSignature(snapshot) {
  return JSON.stringify({
    nodes: (snapshot.nodes || []).map((node) => [
      node.id,
      node.type,
      node.active,
      node.widgets_values,
    ]),
    models: (snapshot.models || []).map((model) => [
      model.name,
      model.directory,
      model.url,
      model.hash,
      model.size,
    ]),
  });
}

function removeResolvedModel(name) {
  if (!lastResult?.models) return;
  const normalized = normalizedModelValue(name);
  lastResult.models = lastResult.models.filter((model) => normalizedModelValue(model.name) !== normalized);
  lastResult.summary = { ...lastResult.summary, unresolved: lastResult.models.length };
  render(lastResult);
  observedWorkflowSignature = workflowSignature(workflowSnapshot());
}

function scheduleScan(delay = 0, quick = true) {
  window.clearTimeout(scanTimer);
  scanTimer = window.setTimeout(() => scan(true, { quick }), delay);
}

function scheduleEnrichedScan(delay = 180) {
  window.clearTimeout(enrichTimer);
  enrichTimer = window.setTimeout(() => scan(true, { quick: false }), delay);
}

function startWorkflowMonitor() {
  window.clearInterval(workflowMonitor);
  observedWorkflowSignature = workflowSignature(workflowSnapshot());
  workflowMonitor = window.setInterval(() => {
    const signature = workflowSignature(workflowSnapshot());
    if (signature === observedWorkflowSignature) return;
    observedWorkflowSignature = signature;
    resolvedNodePackages.clear();
    // 这里不再自增请求号：加一并不代表真的发出了新请求（同签名会被 scan() 的去重挡回），
    // 而在飞的那次回来一看请求号变了就静默退出 —— 界面会永远停在「正在识别」。
    // 作废交给签名比较：画布真变了，旧结果自然对不上。
    scheduleScan(0, true);
  }, 250);
}

// 每个浏览器一份稳定的客户端标识：多用户场景下后端据此隔离夸克登录态与下载任务。
// 该标识只是随机 UUID，不含账号信息；ComfyUI 自身带用户体系时后端优先用它的用户 ID。
const CLIENT_ID_KEY = "findmodels.clientId";
function clientIdentity() {
  let value = "";
  try {
    value = localStorage.getItem(CLIENT_ID_KEY) || "";
  } catch {
    value = "";
  }
  if (!value) {
    value = globalThis.crypto?.randomUUID?.()
      || `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    try {
      localStorage.setItem(CLIENT_ID_KEY, value);
    } catch {
      // 隐私模式 / 禁用存储：本次会话内仍然可用，只是刷新后会换新身份
    }
  }
  return value;
}

function requestHeaders(extra = {}) {
  return { ...extra, "X-FindModels-Client": clientIdentity() };
}

async function post(path, body, { timeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  const response = await api.fetchApi(path, {
    method: "POST",
    headers: requestHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(body),
    timeoutMs,
  });
  if (!response.ok) {
    // 带上状态码：404 / 405 是「后端进程里还没注册这条路由」，要单独给一句能看懂的提示
    const error = new Error(await response.text());
    error.status = response.status;
    throw error;
  }
  return response.json();
}

async function get(path, { timeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  const response = await api.fetchApi(path, { headers: requestHeaders(), timeoutMs });
  if (!response.ok) {
    // 与 post 保持一致地带状态码：404 说明「前端是新的、后端还是旧的」，要单独解释
    const error = new Error(await response.text());
    error.status = response.status;
    throw error;
  }
  return response.json();
}

const SEARCHING_PHASE_TEXT = {
  building_index: "正在建立夸克模型库索引（首次约 40 秒）",
  lookup: "正在全部夸克模型库中查找完全同名文件",
  verify: "已找到同名文件，正在核对分享目录",
};

function downloadJobsHtml(jobs, nodeJobs = [...nodeActivities.values()]) {
  if (!jobs.length && !nodeJobs.length) {
    return '<div class="fm-empty"><strong>暂无下载任务</strong><span>模型下载与节点安装进度会统一显示在这里</span></div>';
  }
  const modelJobs = jobs.map((job) => `
    <div class="fm-download-job fm-download-${escapeHtml(job.status)}">
      <span class="fm-job-kind">模型</span>
      <div class="fm-download-job-info"><strong>${escapeHtml(job.filename)}</strong><span>${escapeHtml(downloadStatusText(job))}</span></div>
      <div class="fm-download-controls">${downloadControlsHtml(job)}</div>
    </div>`).join("");
  const pluginJobs = nodeJobs.map((job) => {
    const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const label = job.status === "completed" ? "已完成" : job.status === "failed" ? "失败" : `${percent}%`;
    return `
    <div class="fm-download-job fm-download-${escapeHtml(job.status)}">
      <span class="fm-job-kind fm-job-node">节点</span>
      <div class="fm-download-job-info"><strong>${escapeHtml(job.title)}</strong>
        <span class="fm-job-line"><em>${escapeHtml(job.message || "")}</em><b class="fm-job-percent">${escapeHtml(label)}</b></span>
        <div class="fm-install-progress ${job.status === "downloading" ? "active" : ""}"><i style="width:${percent}%"></i></div>
      </div>
    </div>`;
  }).join("");
  return `<section class="fm-download-jobs">${modelJobs}${pluginJobs}</section>`;
}

// 把任务的实时进度/速度回填到候选卡片下方，让用户在“缺失模型”页签里
// 也能看到当前速度，而不用切到“下载任务”页签。
function syncInlineProgress(jobs) {
  // 面板只有 id，没有 .fm-panel 类：用 id 取，避免静默失效
  const panel = document.getElementById("find-models-panel");
  if (!panel) return;
  panel.querySelectorAll(".fm-source").forEach((row) => {
    const button = row.querySelector("[data-download]");
    const slot = row.querySelector(".fm-download-progress");
    if (!button || !slot) return;
    const filename = button.dataset.filename || "";
    const category = button.dataset.category || "";
    // 同名文件可能同时出现在不同分类目录（如 checkpoints / loras）：分类也要对上，
    // 否则一个任务的进度会同时显示在另一个分类的同名候选卡片上。
    const job = jobs.find((item) => item.filename === filename
      && (!category || !item.category || item.category === category)
      && !["completed", "cancelled"].includes(item.status));
    slot.textContent = job
      ? (job.status === "downloading" ? downloadProgressText(job) : downloadStatusText(job))
      : "";
  });
}

function settleDownloadButtons(jobs) {
  const byId = new Map(jobs.map((job) => [job.id, job]));
  const liveIds = new Set(byId.keys());
  for (const [jobId, entry] of downloadButtons) {
    const job = byId.get(jobId);
    if (job && ["queued", "searching", "downloading", "pausing"].includes(job.status)) continue;
    const label = entry.button.dataset.defaultLabel || "下载到模型目录";
    if (!job || job.status === "cancelled") {
      entry.button.disabled = false;
      entry.button.textContent = label;
      downloadButtons.delete(jobId);
    } else if (job.status === "completed") {
      entry.button.disabled = true;
      entry.button.textContent = "已下载";
      downloadButtons.delete(jobId);
    } else if (job.status === "failed") {
      entry.button.disabled = false;
      entry.button.textContent = "下载失败，重试";
      downloadButtons.delete(jobId);
    } else if (job.status === "paused") {
      entry.button.disabled = true;
      entry.button.textContent = "已暂停 · 在“下载任务”里继续";
    }
  }
  for (const id of downloadStatuses.keys()) {
    if (!liveIds.has(id)) downloadStatuses.delete(id);
  }
}

async function refreshDownloadJobs() {
  const panel = ensurePanel();
  try {
    const { jobs: allJobs = [] } = await get("/findmodels/download/jobs");
    settleDownloadButtons(allJobs);
    // 节点安装任务的真实进度（百分比 + 当前阶段）先同步进 nodeActivities，再统一渲染
    await refreshInstallJobs();
    // 已取消的任务不再显示（后端在下一次读取任务列表时也会把它移除）
    const jobs = allJobs.filter((job) => job.status !== "cancelled");
    panel.querySelector(".fm-downloads").innerHTML = downloadJobsHtml(jobs);
    syncInlineProgress(jobs);
    const active = jobs.filter((job) => !["completed", "cancelled"].includes(job.status)).length
      + [...nodeActivities.values()].filter((job) => job.status === "downloading").length;
    panel.querySelector('[data-tab-count="downloads"]').textContent = active;
    const sectionCount = panel.querySelector('[data-section-count="downloads"]');
    if (sectionCount) sectionCount.textContent = active;
    for (const job of jobs) {
      const previous = downloadStatuses.get(job.id);
      downloadStatuses.set(job.id, job.status);
      if (job.status === "completed" && previous && previous !== "completed") {
        const model = lastResult?.models?.find((item) => item.name === job.original);
        await applyMatchEverywhere(model || {
          node_id: job.node_id,
          widget: job.widget,
          name: job.original,
          match: { name: job.result?.relative_name },
        });
        removeResolvedModel(job.original);
        // 刚下载完的文件服务端已经收录，但页面下拉还是旧的：先同步，避免节点继续报“值不在列表”。
        await refreshNodeCombos(`download: ${job.original}`, { force: true });
        scheduleScan(0, true);
        scheduleEnrichedScan();
      }
      if (job.status === "failed" && previous && previous !== "failed") {
        // 查库 / 下载失败：把后端的真实原因显示在摘要栏，不只是一句“未启动”
        panel.querySelector(".fm-summary").textContent = `✗ ${job.filename} 下载失败：${job.error || "未知错误"}`;
      }
    }
    applyInstallLabels();
  } catch (error) {
    // 速度/任务获取失败：明确告知“数值不可用、正在重试”，而不是让进度条静止不动又不解释
    const now = Date.now();
    if (now - (refreshDownloadJobs.lastErrorAt || 0) > 5000) {
      refreshDownloadJobs.lastErrorAt = now;
      const summary = panel.querySelector(".fm-summary");
      if (summary) summary.textContent = `⚠ 下载进度与速度暂时获取不到：${requestErrorText(error)}（将自动重试）`;
    }
    console.warn("[ComfyUI_FindModels] Unable to refresh download jobs", error);
  }
}

function startDownloadMonitor() {
  window.clearInterval(downloadMonitor);
  refreshDownloadJobs();
  downloadMonitor = window.setInterval(refreshDownloadJobs, 750);
}

// ---------------------------------------------------------------------------
// 节点插件安装：后端跑后台任务，这里轮询真实进度并驱动界面更新
// ---------------------------------------------------------------------------

// 上一次 startPluginInstall 是否被用户主动取消：批量安装要靠它区分「取消」和「启动失败」
let installCancelledByUser = false;

async function startPluginInstall({
  nodeType, packageId, pluginId, repoUrl, title, activityKey, button, restoreLabel, overwrite = false,
}) {
  const panel = ensurePanel();
  const key = activityKey || packageId || repoUrl || nodeType;
  const label = title || key;
  // 上一轮的「已取消安装」/「镜像已切换」提示不要留到这次安装里
  nodeToolbarNote(panel, "");
  // 取消或失败时按钮要回到原样：在改文案之前先记住它
  const originalLabel = button ? button.textContent : "";
  // 不论是从缺失列表装还是粘地址装，都把这次要装的仓库地址显示出来
  if (repoUrl) {
    lastInstallUrl = String(repoUrl).trim();
    renderInstallSource(panel, "");
  }
  const rescue = rescueModeEnabled(panel);
  const payload = {
    node_type: nodeType,
    package_id: packageId || "",
    // 救援模式只拉代码：不装依赖、不跑 install.py，插件以 .disabled 落盘
    install_dependencies: rescue ? false : installDependenciesEnabled(panel),
    mirror: nodeMirrorKey,
    rescue,
  };
  if (pluginId) payload.plugin_id = pluginId;
  if (repoUrl) payload.repo_url = repoUrl;

  // 已经装过这个插件就先问一句：没点「覆盖安装」之前不建任务、不写任何目录。
  // 静默覆盖正是重复节点的来源——同一批节点会被注册两遍。
  installCancelledByUser = false;
  let confirmed = Boolean(overwrite);
  if (!confirmed) {
    if (button && button.isConnected) {
      button.disabled = true;
      button.textContent = "正在检查已安装插件…";
    }
    const check = await precheckInstall(payload);
    if (button && button.isConnected) {
      button.disabled = false;
      button.textContent = originalLabel;
    }
    if (check?.blocking) {
      // 批量安装（工作流识别安装）里不弹确认框：那一路已经逐项预检过，命中重复就跳过，
      // 中途弹模态会把整批卡住等人点。
      if (bulkInstallInProgress) {
        installCancelledByUser = true;
        return null;
      }
      const proceed = await confirmOverwriteInstall(check);
      if (!proceed) {
        installCancelledByUser = true;
        // 摘要栏会被下一次扫描整体重绘，所以结论同时落在工具条提示里（它只由显式调用改写）
        const message = `已取消安装：${check.title || label} 已存在（${installConflictSummary(check)}），未创建重复目录。`;
        nodeToolbarNote(panel, message, "note");
        panel.querySelector(".fm-summary").textContent = `✗ ${message}`;
        await loadInstalledPlugins({ force: true });
        return null;
      }
      confirmed = true;
    }
  }
  payload.overwrite = confirmed;

  // 这次安装接管缺失节点页的进度条：点了就开始显示，从 0% 起
  primaryInstallKey = key;
  primaryInstallJobId = "";
  if (button) {
    button.disabled = true;
    button.textContent = "正在启动安装…";
    button.dataset.defaultLabel = button.dataset.defaultLabel || "安装或更新插件";
  }
  nodeActivities.set(key, {
    title: label,
    status: "downloading",
    progress: 0,
    percent: 0,
    stage: "resolve",
    stageLabel: "解析仓库",
    message: "正在准备安装…",
  });
  renderNodeInstallProgress();
  // 新任务开始时收掉上一轮那条「节点安装完成。」，免得边装边亮着旧提醒
  hideInstallDone(panel);
  await refreshDownloadJobs();
  try {
    const response = await post("/findnodes/install", payload, { timeoutMs: 60000 });
    const job = response.job || {};
    if (!job.id) throw new Error(response.message || "后端没有返回安装任务，请重启 ComfyUI 后重试");
    installTrackers.set(job.id, {
      activityKey: key,
      title: job.title || label,
      nodeType: nodeType || "",
      pluginId: pluginId || "",
      button,
      restoreLabel: restoreLabel || "",
      settled: false,
    });
    nodeActivities.set(key, {
      title: job.title || label,
      status: "downloading",
      progress: Number(job.progress) || 0,
      percent: Number(job.progress) || 0,
      stage: job.stage || "resolve",
      stageLabel: job.stage_label || "",
      message: job.message || "正在安装…",
      jobId: job.id,
    });
    primaryInstallJobId = job.id;
    if (button && button.isConnected) button.textContent = `安装中 ${Number(job.progress) || 0}%`;
    renderNodeInstallProgress();
    await refreshDownloadJobs();
    return job;
  } catch (error) {
    nodeActivities.set(key, {
      title: label,
      status: "failed",
      progress: 0,
      percent: 0,
      stage: "resolve",
      stageLabel: "",
      message: `安装失败：${requestErrorText(error)}`,
      finishedAt: Date.now(),
    });
    if (button && button.isConnected) {
      button.disabled = false;
      button.textContent = restoreLabel || "安装失败，重试";
    }
    panel.querySelector(".fm-summary").textContent = `✗ 插件安装未启动：${requestErrorText(error)}`;
    renderNodeInstallProgress();
    await refreshDownloadJobs();
    return null;
  }
}

async function waitForInstallJob(jobId, timeoutMs = 1800000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    await new Promise((resolve) => window.setTimeout(resolve, 700));
    try {
      const data = await get("/findnodes/install/jobs", { timeoutMs: 20000 });
      const job = (data.jobs || []).find((item) => item.id === jobId);
      if (!job) return null;
      if (job.status === "completed" || job.status === "failed") return job;
    } catch (error) {
      // 轮询失败（例如后端正在重启）不作结论，继续等
    }
  }
  return null;
}

// 把后端任务状态同步到任务列表 / 按钮；完成时自动收尾
async function refreshInstallJobs() {
  const panel = document.getElementById("find-models-panel");
  if (!panel) return;
  pruneNodeActivities();
  if (!installTrackers.size) return;
  let data;
  try {
    data = await get("/findnodes/install/jobs", { timeoutMs: 20000 });
  } catch (error) {
    return;
  }
  for (const job of data.jobs || []) {
    const tracker = installTrackers.get(job.id);
    if (!tracker || tracker.settled) continue;
    const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
    if (job.status === "running" || job.status === "queued") {
      nodeActivities.set(tracker.activityKey, {
        title: job.title || tracker.title,
        status: "downloading",
        progress: percent,
        percent,
        stage: job.stage || "",
        stageLabel: job.stage_label || "",
        message: job.message || "正在安装…",
        jobId: job.id,
      });
      if (tracker.button && tracker.button.isConnected) tracker.button.textContent = `安装中 ${percent}%`;
      continue;
    }
    if (job.status !== "completed" && job.status !== "failed") continue;
    tracker.settled = true;
    tracker.finishedAt = Date.now();
    if (job.status === "completed") {
      await finishPluginInstall(job, tracker);
    } else {
      nodeActivities.set(tracker.activityKey, {
        title: job.title || tracker.title,
        status: "failed",
        progress: percent,
        percent,
        stage: job.stage || "",
        stageLabel: job.stage_label || "",
        message: job.message || "安装失败",
        jobId: job.id,
        finishedAt: Date.now(),
      });
      if (tracker.button && tracker.button.isConnected) {
        if (tracker.restoreLabel) {
          tracker.button.disabled = false;
          tracker.button.textContent = tracker.restoreLabel;
        } else {
          tracker.button.disabled = false;
          tracker.button.textContent = "安装失败，重试";
        }
      }
      panel.querySelector(".fm-summary").textContent =
        `✗ ${job.message || `${job.title || tracker.title} 安装失败：${job.error || "未知错误"}`}`
        + (job.log_tail ? "（完整日志：ComfyUI 控制台 / 任务详情）" : "");
    }
  }
  // 一轮轮询结束后统一刷新缺失节点页的进度条，避免每个任务都重绘一次
  renderNodeInstallProgress();
}

// 结束的安装记录保留半小时后清出列表，避免任务页签越积越长
function pruneNodeActivities() {
  const cutoff = Date.now() - 1800000;
  for (const [key, activity] of nodeActivities) {
    if (activity.finishedAt && activity.finishedAt < cutoff) nodeActivities.delete(key);
  }
  for (const [jobId, tracker] of installTrackers) {
    if (tracker.finishedAt && tracker.finishedAt < cutoff) installTrackers.delete(jobId);
  }
}

// 扫描重绘会替换掉按钮节点：这里按插件 id 把“安装中 62%”重新贴回新按钮上
function applyInstallLabels() {
  const panel = document.getElementById("find-models-panel");
  if (!panel) return;
  for (const tracker of installTrackers.values()) {
    if (tracker.settled) continue;
    let button = tracker.button && tracker.button.isConnected ? tracker.button : null;
    if (!button && tracker.pluginId) {
      button = panel.querySelector(`[data-node-install="${tracker.pluginId}"]`);
      if (button) tracker.button = button;
    }
    if (!button) continue;
    const activity = nodeActivities.get(tracker.activityKey);
    button.disabled = true;
    button.textContent = `安装中 ${Math.max(0, Math.min(100, Number(activity?.percent) || 0))}%`;
  }
  renderNodeInstallProgress();
}

// ---------------------------------------------------------------------------
// 缺失节点页的绿色安装进度条
// 数据源只有一处：nodeActivities（后端 job 的 progress/message/stage_label）。
// 所以这里不做任何“假装在动”的动画：没有任务就不显示，任务结束就停在终态。
// ---------------------------------------------------------------------------

const NODE_PROGRESS_DONE_HOLD_MS = 10000;

// 自定义仓库地址回显：提交后输入框会被清空，粘过的地址必须还留在窗口里
let lastInstallUrl = "";

// 「节点安装完成。」提醒：只有安装任务真正 ended 为 completed 才出现，20 秒后自动收起
const INSTALL_DONE_HOLD_MS = 20000;
let installDoneTimer = null;

function renderInstallSource(panel, liveValue) {
  const box = panel.querySelector("[data-install-source]");
  const value = panel.querySelector("[data-install-source-value]");
  if (!box || !value) return;
  // 正在输入时显示输入框里的内容，框被清空后回落到最近一次提交的地址
  const text = String(liveValue || "").trim() || lastInstallUrl;
  box.hidden = !text;
  value.textContent = text;
  value.title = text;
}

function hideInstallDone(panel) {
  const box = panel.querySelector("[data-install-done]");
  if (box) {
    box.hidden = true;
    delete box.dataset.jobId;
  }
  if (installDoneTimer) clearTimeout(installDoneTimer);
  installDoneTimer = null;
}

function showInstallDone(panel, { jobId = null, detail = "" } = {}) {
  const box = panel.querySelector("[data-install-done]");
  if (!box) return;
  // 同一个任务只提醒一次：轮询重复回调时不会反复闪
  if (jobId && box.dataset.jobId === String(jobId)) return;
  box.dataset.jobId = jobId === null || jobId === undefined ? "" : String(jobId);
  const detailBox = box.querySelector("[data-install-done-detail]");
  if (detailBox) detailBox.textContent = detail;
  box.hidden = false;
  // 先清掉上一轮的计时，免得旧定时器把新提醒提前收走
  if (installDoneTimer) clearTimeout(installDoneTimer);
  installDoneTimer = setTimeout(() => hideInstallDone(panel), INSTALL_DONE_HOLD_MS);
}

function updateInstallDoneDetail(panel, text) {
  const box = panel.querySelector("[data-install-done]");
  if (!box || box.hidden) return;
  const detail = box.querySelector("[data-install-done-detail]");
  if (detail) detail.textContent = text;
}

function nodeProgressTarget() {
  const panel = document.getElementById("find-models-panel");
  if (!panel) return null;
  // 进度显示被拆成两处：插件名在安装选项卡片内（说明与自定义输入之间），轨道在卡片下方。
  return {
    head: panel.querySelector("[data-node-progress-head]"),
    box: panel.querySelector("[data-node-progress]"),
  };
}

function renderNodeInstallProgress() {
  const targets = nodeProgressTarget();
  if (!targets) return;
  const { head, box } = targets;
  const hide = () => {
    if (head) head.hidden = true;
    if (box) box.hidden = true;
  };
  const activity = primaryInstallKey ? nodeActivities.get(primaryInstallKey) : null;
  if (!activity || !primaryInstallKey) {
    hide();
    return;
  }
  const finished = activity.status === "completed" || activity.status === "failed";
  // 完成态只停一会儿，之后收起，免得一直占着位置让人以为还在装
  if (finished && activity.finishedAt && Date.now() - activity.finishedAt > NODE_PROGRESS_DONE_HOLD_MS) {
    hide();
    return;
  }
  const percent = Math.max(0, Math.min(100, Number(activity.percent) || 0));
  const done = activity.status === "completed";
  const failed = activity.status === "failed";
  // 名称行与轨道是两个兄弟节点，状态类必须同时打上去，颜色才不会只变一半
  for (const node of [head, box]) {
    if (!node) continue;
    node.hidden = false;
    node.classList.toggle("is-active", !finished);
    node.classList.toggle("is-done", done);
    node.classList.toggle("is-failed", failed);
  }

  const title = head ? head.querySelector("[data-node-progress-title]") : null;
  if (title) title.textContent = activity.title || "插件安装";
  const rawMessage = String(activity.message || "").trim();
  const step = head ? head.querySelector("[data-node-progress-step]") : null;
  if (step) {
    // 进行中显示后端上报的当前步骤；克隆阶段的原话带「：61%」，右侧已有同一个数字，去掉重复
    const stepText = rawMessage.replace(/[：:\s]*\d{1,3}%\s*$/, "").trim();
    step.textContent = done
      ? "已完成"
      : failed
        ? (activity.stageLabel ? `阶段：${activity.stageLabel}` : "安装失败")
        : (stepText || "正在安装…");
    step.title = rawMessage;
  }
  // 百分比跟着轨道走：显示在绿色进度条右端，与填充长度同一个视觉基线
  const percentText = box ? box.querySelector("[data-node-progress-percent]") : null;
  if (percentText) percentText.textContent = done ? "100%" : `${percent}%`;
  const track = box ? box.querySelector("[data-node-progress-track]") : null;
  if (track) track.setAttribute("aria-valuenow", String(done ? 100 : percent));
  const fill = box ? box.querySelector("[data-node-progress-fill]") : null;
  if (fill) fill.style.width = `${done ? 100 : percent}%`;
  const note = box ? box.querySelector("[data-node-progress-note]") : null;
  if (note) {
    const text = done
      ? `✓ ${activity.message || "安装完成"}`
      : failed
        ? `✗ ${activity.message || "安装失败"}`
        : "";
    note.textContent = text;
    note.hidden = !text;
  }
}

async function finishPluginInstall(job, tracker) {
  const panel = ensurePanel();
  const action = job.result?.action === "updated" ? "更新" : "安装";
  const rescued = Boolean(job.result?.rescue);
  const title = job.title || tracker.title;
  const conflicts = job.result?.new_conflicts?.length || 0;
  // 结果文案以后端为准：`<名> 安装完成 · 耗时 Xs · 依赖 N 个`，界面不再自己拼句子
  const doneText = job.message || `${title} ${action}完成`;
  // 救援模式安装出来的是禁用目录，节点仍然缺失，不能当作已解决
  if (!rescued) resolvedNodePackages.add(tracker.activityKey);
  nodeActivities.set(tracker.activityKey, {
    title,
    status: "completed",
    progress: 100,
    percent: 100,
    stage: "done",
    stageLabel: "完成",
    message: rescued ? `${doneText}（插件已禁用，需手动改名启用）` : `${doneText} · 正在加载到当前会话`,
    jobId: job.id,
    finishedAt: Date.now(),
  });
  // 进度条先走到 100% 并变绿，再跟随后面的热加载结果更新说明文字
  renderNodeInstallProgress();
  if (tracker.button && tracker.button.isConnected) {
    if (tracker.restoreLabel) {
      tracker.button.disabled = false;
      tracker.button.textContent = tracker.restoreLabel;
    } else {
      tracker.button.disabled = true;
      tracker.button.textContent = `${action}已完成`;
    }
  }
  panel.querySelector(".fm-summary").textContent =
    `✓ ${doneText}`
    + (rescued ? "（救援模式：插件以 .disabled 落盘，未安装依赖，需手动改名启用）" : "")
    + (conflicts ? `，发现 ${conflicts} 个新增依赖冲突，请查看终端` : "")
    + "；页面状态已刷新。";
  // 「节点安装完成。」提醒：只有任务真的 ended 为 completed 且不是救援模式才触发，
  // 失败（status=failed）与救援模式（禁用落盘）都不会走到这里
  if (!rescued) showInstallDone(panel, { jobId: job.id, detail: title });
  // 与模型下载完成一致：立即重绘并重新扫描，不需要用户手动刷新
  if (lastResult) render(lastResult);
  await refreshDownloadJobs();
  // 装完重新读一次目录：新插件若与已有目录撞名/同源，重复提示会立刻跟上
  void loadInstalledPlugins({ force: true });
  scheduleScan(0, true);
  scheduleEnrichedScan();
  if (rescued) {
    // 禁用状态的插件（.disabled）不会被加载，热加载也没有意义
    return;
  }
  if (conflicts) {
    // 冲突说明插件没被启用，热加载同样会失败，先把原因留在界面上
    updateInstallDoneDetail(panel, `${title} · 发现 ${conflicts} 个依赖冲突，插件未启用`);
    return;
  }
  if (bulkInstallInProgress) return;
  // 不重启 ComfyUI：重启会掐断 WebSocket、把画布上的节点刷成红色，未保存的工作流也会丢。
  // 改成让后端把插件 import 进当前进程，前端补注册节点定义，并把红色占位节点就地重建。
  const outcome = await activateInstalledPlugins(
    [{ path: job.result?.path, nodeTypes: nodeTypesForTracker(tracker), title }],
    { panel },
  );
  if (!outcome.text) return;
  const activity = nodeActivities.get(tracker.activityKey);
  if (activity) {
    activity.message = `${doneText} · ${outcome.text}`;
    nodeActivities.set(tracker.activityKey, activity);
    renderNodeInstallProgress();
  }
  const summary = panel.querySelector(".fm-summary");
  if (summary) summary.textContent = `✓ ${doneText} · ${outcome.text}`;
  await refreshDownloadJobs();
  if (lastResult) render(lastResult);
  scheduleScan(0, true);
}

// ---------------------------------------------------------------------------
// 安装后热加载：不重启 ComfyUI，让新节点在当前页面直接可用
// ---------------------------------------------------------------------------

// 一个安装任务关心的节点类型：优先用缺失清单里的整包类型，退回任务自带的那个
function nodeTypesForTracker(tracker) {
  const key = String(tracker?.activityKey || "");
  const types = [];
  const packages = lastResult?.missing_node_packages || [];
  const match = packages.find(
    (item) => String(item.id || "") === key || (item.node_types || []).includes(key),
  );
  for (const type of match?.node_types || []) if (type) types.push(String(type));
  if (tracker?.nodeType && !types.includes(String(tracker.nodeType))) types.push(String(tracker.nodeType));
  return types;
}

// 只取这次新增的节点定义：/object_info 全量有两三兆，逐个按类型拿更省
async function fetchNodeDefinitions(types) {
  const definitions = {};
  const unique = [...new Set((types || []).filter(Boolean))];
  await Promise.all(unique.map(async (type) => {
    try {
      const response = await fetch(`/object_info/${encodeURIComponent(type)}`, { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      if (data?.[type]) definitions[type] = data[type];
    } catch (error) {
      console.debug("[ComfyUI_FindModels] 读取节点定义失败", type, error);
    }
  }));
  return definitions;
}

// 增量注册等价于启动时前端拿到 /object_info 所做的注册，只是不再整页重载
async function registerNodeDefinitions(definitions) {
  const types = Object.keys(definitions);
  const comfyApp = window.app;
  if (!types.length || !comfyApp) return 0;
  if (typeof comfyApp.registerNodesFromDefs !== "function") return 0;
  try {
    await comfyApp.registerNodesFromDefs(definitions);
    return types.length;
  } catch (error) {
    console.debug("[ComfyUI_FindModels] 注册节点定义失败", error);
    return 0;
  }
}

function collectGraphs(graph) {
  const graphs = [];
  const seen = new Set();
  const walk = (current) => {
    if (!current || seen.has(current)) return;
    seen.add(current);
    graphs.push(current);
    const subgraphs = current.subgraphs;
    if (subgraphs && typeof subgraphs.values === "function") {
      for (const sub of subgraphs.values()) walk(sub);
    } else if (Array.isArray(subgraphs)) {
      for (const sub of subgraphs) walk(sub);
    }
  };
  walk(graph);
  return graphs;
}

function graphLinkList(graph) {
  const links = graph?.links;
  if (!links) return [];
  if (typeof links.values === "function") return [...links.values()];
  return Object.values(links);
}

/**
 * 把红色占位节点就地换成真实节点。
 *
 * 缺类型时前端会用 `last_serialization` 建一个 has_errors=true 的占位 LGraphNode，
 * 连线、widget 值都还在它身上。定义补注册后按同一份序列化数据重建节点，再把 link id
 * 挂回新节点的槽位（节点 id 不变，所以图里的连线不需要改指向）。
 * 失败就原样返回 false，绝不半途修改图结构。
 */
function repairMissingNode(graph, node, definitions) {
  const type = String(node?.type || "");
  if (!type || !definitions[type]) return false;
  if (!node.has_errors) return false;
  // 真实节点带 nodeData；占位节点没有，用它区分，避免误改正常节点
  if (node.constructor?.nodeData) return false;
  const create = window.LiteGraph?.createNode;
  if (typeof create !== "function") return false;
  const nodes = Array.isArray(graph?._nodes) ? graph._nodes : null;
  const index = nodes ? nodes.indexOf(node) : -1;
  if (index < 0) return false;

  const serialized = node.last_serialization || null;
  let fresh = null;
  try {
    fresh = create(type);
  } catch (error) {
    console.debug("[ComfyUI_FindModels] 创建节点失败", type, error);
    return false;
  }
  if (!fresh) return false;
  if (serialized) {
    try {
      fresh.configure(serialized);
    } catch (error) {
      // configure 抛错说明这份序列化与当前定义不兼容，宁可不改，也不留半个节点
      console.debug("[ComfyUI_FindModels] 恢复节点数据失败", type, error);
      return false;
    }
  }

  const values = serialized?.widgets_values;
  if (Array.isArray(values)) {
    (fresh.widgets || []).forEach((widget, widgetIndex) => {
      if (widgetIndex < values.length) {
        try { widget.value = values[widgetIndex]; } catch (error) { /* 控件只读就跳过 */ }
      }
    });
  }

  const attached = graphLinkList(graph)
    .filter((link) => String(link.origin_id) === String(node.id) || String(link.target_id) === String(node.id))
    .map((link) => ({
      id: link.id,
      output: String(link.origin_id) === String(node.id) ? Number(link.origin_slot) : -1,
      input: String(link.target_id) === String(node.id) ? Number(link.target_slot) : -1,
    }));

  // 新定义比旧占位节点少槽位（插件改过接口）时宁可不动，也不能把连线挂空掉
  const slotMissing = attached.some((link) => (link.output >= 0 && !fresh.outputs?.[link.output])
    || (link.input >= 0 && !fresh.inputs?.[link.input]));
  if (slotMissing) return false;

  fresh.id = node.id;
  fresh.pos = [node.pos[0], node.pos[1]];
  if (node.size) fresh.size = [node.size[0], node.size[1]];
  if (node.title) fresh.title = node.title;
  if (node.color) fresh.color = node.color;
  if (node.bgcolor) fresh.bgcolor = node.bgcolor;
  fresh.mode = node.mode;
  fresh.flags = { ...(node.flags || {}) };
  fresh.has_errors = false;

  for (const link of attached) {
    if (link.output >= 0 && fresh.outputs?.[link.output]) {
      const slot = fresh.outputs[link.output];
      slot.links = Array.isArray(slot.links) ? slot.links : [];
      if (!slot.links.includes(link.id)) slot.links.push(link.id);
    }
    if (link.input >= 0 && fresh.inputs?.[link.input]) {
      fresh.inputs[link.input].link = link.id;
    }
  }

  // 直接换对象引用：走 graph.remove 会连带删掉该节点的所有连线
  nodes[index] = fresh;
  if (graph._nodes_by_id) graph._nodes_by_id[fresh.id] = fresh;
  node.graph = null;
  fresh.graph = graph;
  try { graph.updateExecutionOrder?.(); } catch (error) { /* 老版本没有这个方法 */ }
  try { graph.setDirtyCanvas?.(true, true); } catch (error) { /* 无画布时忽略 */ }
  return true;
}

// 返回成功重建的节点数；单个节点失败只记日志，不影响其它节点
function repairMissingNodeInstances(definitions) {
  const comfyApp = window.app;
  const root = comfyApp?.graph;
  if (!root || !Object.keys(definitions).length) return 0;
  let repaired = 0;
  for (const graph of collectGraphs(root)) {
    for (const node of [...(graph._nodes || [])]) {
      const type = String(node?.type || "");
      if (!definitions[type] || !node.has_errors) continue;
      try {
        if (repairMissingNode(graph, node, definitions)) repaired += 1;
      } catch (error) {
        console.debug("[ComfyUI_FindModels] 重建占位节点失败", type, error);
      }
    }
  }
  return repaired;
}

/**
 * 让刚装好的插件在当前会话生效。
 *
 * `entries` 每项是 `{ path, nodeTypes, title }`。流程：后端 import 插件 → 前端增量注册定义
 * → 画布上的红色占位节点就地重建。失败不重启，只把原因写回界面。
 */
async function activateInstalledPlugins(entries, { panel } = {}) {
  const panelRef = panel || ensurePanel();
  const summary = panelRef?.querySelector(".fm-summary");
  const usable = (entries || []).filter((entry) => entry?.path);
  const outcome = { activated: 0, already: 0, registered: 0, repaired: 0, failed: [], text: "" };
  if (!usable.length) return outcome;

  const types = [];
  for (const entry of usable) {
    try {
      if (summary) summary.textContent = `✓ ${entry.title || "插件"} 已安装，正在加载到当前会话…`;
      const response = await post(
        "/findnodes/activate",
        { path: entry.path, node_types: entry.nodeTypes || [] },
        { timeoutMs: 240000 },
      );
      const status = String(response?.status || "");
      for (const type of [...(response?.new_node_types || []), ...(entry.nodeTypes || [])]) {
        if (type) types.push(String(type));
      }
      if (status === "activated") outcome.activated += 1;
      else if (status === "already") outcome.already += 1;
      else outcome.failed.push(`${entry.title || "插件"}：${response?.reason || status || "无法加载"}`);
    } catch (error) {
      outcome.failed.push(`${entry.title || "插件"}：${requestErrorText(error)}`);
    }
  }

  const definitions = await fetchNodeDefinitions(types);
  const supported = typeof window.app?.registerNodesFromDefs === "function";
  outcome.registered = await registerNodeDefinitions(definitions);
  outcome.repaired = repairMissingNodeInstances(definitions);

  const parts = [];
  if (outcome.registered) parts.push(`新节点已在当前页面可用（${outcome.registered} 个定义）`);
  if (outcome.repaired) parts.push(`画布上 ${outcome.repaired} 个红色节点已恢复`);
  if (!outcome.registered && (outcome.activated || outcome.already)) {
    parts.push(
      supported
        ? "节点定义注册失败，重启 ComfyUI 后才会出现在节点列表里"
        : "当前前端不支持热注册节点，重启 ComfyUI 后才会出现在节点列表里",
    );
  }
  if (outcome.failed.length) {
    parts.push(`${outcome.failed.join("；")}（重启 ComfyUI 后可用）`);
  }
  outcome.text = parts.join("；");
  return outcome;
}

function findTargetWidget(node, model) {
  const widgets = node?.widgets || [];
  return widgets.find((item) => item.name === model.widget)
    || widgets.find((item) => item.value === model.name)
    || widgets.find((item) => typeof item.value === "string" && item.value.replaceAll("\\", "/") === model.name)
    || widgets.find((item) => modelValueContains(item.value, model.name));
}

function modelValueContains(value, target) {
  if (typeof value === "string") {
    return modelValueMatches(value, target);
  }
  if (Array.isArray(value)) {
    return value.some((item) => modelValueContains(item, target));
  }
  if (value && typeof value === "object") {
    return Object.values(value).some((item) => modelValueContains(item, target));
  }
  return false;
}

function modelValueMatches(value, target) {
  const normalizedValue = normalizedModelValue(value);
  const normalizedTarget = normalizedModelValue(target);
  if (!normalizedValue || !normalizedTarget) return false;
  return normalizedValue === normalizedTarget
    || normalizedValue.split("/").pop()?.toLowerCase() === normalizedTarget.split("/").pop()?.toLowerCase();
}

function replaceModelValue(value, target, replacement) {
  if (typeof value === "string") {
    return modelValueMatches(value, target)
      ? { value: replacement, changed: true }
      : { value, changed: false };
  }
  if (Array.isArray(value)) {
    let changed = false;
    const next = value.map((item) => {
      const result = replaceModelValue(item, target, replacement);
      changed = changed || result.changed;
      return result.value;
    });
    return { value: changed ? next : value, changed };
  }
  if (value && typeof value === "object") {
    let changed = false;
    const next = {};
    for (const [key, item] of Object.entries(value)) {
      const result = replaceModelValue(item, target, replacement);
      changed = changed || result.changed;
      next[key] = result.value;
    }
    return { value: changed ? next : value, changed };
  }
  return { value, changed: false };
}

async function applyMatch(model) {
  const numericId = Number(model.node_id);
  const node = app.graph?.getNodeById?.(Number.isNaN(numericId) ? model.node_id : numericId)
    || app.graph?._nodes?.find((item) => String(item.id) === String(model.node_id))
    // 子图内部节点的 id 是「容器id:内部id」，rootGraph 里找不到，得递归一层
    || collectGraphNodes(app.graph).find((entry) => entry.id === String(model.node_id))?.node;
  const widget = findTargetWidget(node, model);
  if (!node || !widget || !model.match?.name) return false;

  const previous = widget.value;
  try {
    node.graph?.beforeChange?.(node);
    if (Array.isArray(widget.options?.values) && !widget.options.values.includes(model.match.name)) {
      widget.options.values.push(model.match.name);
    }
    const nested = replaceModelValue(widget.value, model.name, model.match.name);
    widget.value = nested.changed ? nested.value : model.match.name;
    if (typeof widget.callback === "function") {
      await Promise.resolve(widget.callback(widget.value, app.canvas, node, [0, 0], {}));
    }
    node.onWidgetChanged?.(widget.name, widget.value, previous, widget);
    node.graph?.afterChange?.(node);
    node.setDirtyCanvas?.(true, true);
    app.graph?.setDirtyCanvas?.(true, true);
    app.canvas?.setDirty?.(true, true);
    const applied = normalizedModelValue(widget.value) === normalizedModelValue(model.match.name)
      || modelValueContains(widget.value, model.match.name);
    if (applied) {
      confirmedModelSelections.set(
        modelSelectionKey(node.id, widget.name),
        normalizedModelValue(widget.value) || normalizedModelValue(model.match.name),
      );
    }
    return applied;
  } catch (error) {
    widget.value = previous;
    node.graph?.afterChange?.(node);
    console.error("[ComfyUI_FindModels] Failed to load model", model, error);
    return false;
  }
}

async function applyMatchEverywhere(model) {
  const references = model.referencing_nodes?.length
    ? model.referencing_nodes
    : [{ node_id: model.node_id, widget: model.widget, node_type: model.node_type }];
  let applied = 0;
  for (const reference of references) {
    if (await applyMatch({ ...model, ...reference })) applied += 1;
  }
  return applied === references.length;
}

// ── 节点下拉同步 ──────────────────────────────────────────────────────────
// ComfyUI 只在页面加载时抓一次 object_info。模型是在页面打开之后才放进目录
// （或刚下载完）时，服务端已经认得它，前端下拉仍是旧列表，节点就会挂红框
// “值不在列表”。这里只在确实落后于服务端时让前端重载节点定义。
const comboRefresh = { running: false, lastAt: 0 };

function comboOptionValues(node, widgetName) {
  const widget = node?.widgets?.find((item) => item.name === widgetName);
  const raw = widget?.options?.values;
  try {
    const values = typeof raw === "function" ? raw() : raw;
    return Array.isArray(values) ? values : null;
  } catch {
    return null;
  }
}

function staleComboEntries(models) {
  const graph = app?.graph;
  if (!graph || !Array.isArray(models)) return [];
  const nodes = graph._nodes || [];
  const stale = [];
  for (const model of models) {
    if (model?.status !== "installed" || !model.name) continue;
    const node = graph.getNodeById?.(model.node_id)
      || nodes.find((item) => String(item.id) === String(model.node_id));
    const values = node ? comboOptionValues(node, model.widget) : null;
    if (!values || values.includes(model.name)) continue;
    stale.push(`${model.widget}=${model.name}`);
  }
  return stale;
}

async function refreshNodeCombos(reason, { force = false } = {}) {
  if (typeof app?.refreshComboInNodes !== "function") return false;
  if (comboRefresh.running) return false;
  if (!force && Date.now() - comboRefresh.lastAt < 8000) return false;
  comboRefresh.running = true;
  comboRefresh.lastAt = Date.now();
  try {
    await app.refreshComboInNodes();
    return true;
  } catch (error) {
    console.warn(`[ComfyUI_FindModels] 刷新节点下拉失败（${reason}）`, error);
    return false;
  } finally {
    comboRefresh.running = false;
  }
}

// 扫描用的是服务端最新的文件列表；若前端下拉缺了服务端已装的文件，就重载一次节点定义。
// 后端返回的 stale_options 是「文件确实在、写法逐字一致、只是前端选项是旧的」那一类：
// 这类不能靠 reloadNodeDefs（它不重写已创建控件的 options.values），要按前端自己的
// addToComboValues 语义把值补进控件选项，红框与内置「工作流总览」的缺失提示才会立刻消失。
const attemptedStaleCombos = new Set();

function adoptStaleComboValues(staleOptions) {
  const adopted = [];
  for (const item of Array.isArray(staleOptions) ? staleOptions : []) {
    if (!item || !item.widget || !item.name) continue;
    const key = `${item.node_id}:${item.widget}:${item.name}`;
    if (attemptedStaleCombos.has(key)) continue;
    const node = (app.graph?._nodes || []).find((candidate) => String(candidate.id) === String(item.node_id))
      || collectGraphNodes(app.graph, "", new Set())
        .find((entry) => String(entry.id) === String(item.node_id))?.node;
    const widget = (node?.widgets || []).find((candidate) => candidate.name === item.widget);
    const values = widget?.options?.values;
    if (!widget || !Array.isArray(values)) continue;
    attemptedStaleCombos.add(key);
    if (values.includes(item.name)) continue;
    values.push(item.name);
    adopted.push(item.name);
  }
  return adopted;
}

async function syncCombosWithScan(models, staleOptions = []) {
  const adopted = adoptStaleComboValues(staleOptions);
  if (adopted.length) {
    console.info(`[ComfyUI_FindModels] 已把 ${adopted.length} 个后端确认存在的模型补进控件下拉选项`);
    // 补进下拉后节点不再缺失，ComfyUI 加载时那条提示必须一起撤掉
    dismissStaleMissingToasts(adopted);
  }
  const stale = staleComboEntries(models);
  if (!stale.length) return false;
  return refreshNodeCombos(`scan: ${[...new Set(stale)].slice(0, 3).join(", ")}`);
}

// 后端已确认“文件就在该节点的模型目录里（含嵌套子目录）且可加载”的引用：把控件改指向真实相对路径。
// 同一引用一次扫描周期内只尝试一次；用户手动“重新扫描”时会再试（例如撤销过自动改指向）。
async function relinkConfirmedLocalModels(records) {
  let relinked = 0;
  const failures = [];
  const names = [];
  for (const record of records || []) {
    for (const reference of record.references || []) {
      if (!reference.needs_relink) continue;
      const key = `${reference.node_id}:${reference.widget}:${reference.relative_name}`;
      if (attemptedRelinks.has(key)) continue;
      attemptedRelinks.add(key);
      const applied = await applyMatch({
        node_id: reference.node_id,
        widget: reference.widget,
        name: record.name,
        match: { name: reference.relative_name },
      });
      if (applied) {
        relinked += 1;
        if (record.name) names.push(record.name);
        relinkNotices.push({
          node_id: reference.node_id,
          widget: reference.widget,
          name: record.name,
          relative_name: reference.relative_name,
        });
      } else {
        failures.push(`${reference.relative_name}（节点 ${reference.node_id}）`);
      }
    }
  }
  return { relinked, failures, names };
}

// 已自动改指向的本地匹配：改指向会改变工作流内容并触发重扫，重扫结果里已没有“待改指向”项，
// 所以单独记录并在之后的渲染里持续提示，直到控件不再指向该文件（用户撤销 / 切换工作流）。
function relinkNoticeHtml() {
  for (let index = relinkNotices.length - 1; index >= 0; index -= 1) {
    const item = relinkNotices[index];
    const node = app.graph?.getNodeById?.(Number(item.node_id))
      || app.graph?._nodes?.find((candidate) => String(candidate.id) === String(item.node_id));
    const widget = findTargetWidget(node, { widget: item.widget, name: item.name });
    const current = widget?.value;
    const stillApplied = modelValueContains(current, item.relative_name)
      || normalizedModelValue(current) === normalizedModelValue(item.relative_name);
    if (!stillApplied) relinkNotices.splice(index, 1);
  }
  if (!relinkNotices.length) return "";
  const seen = new Set();
  const items = relinkNotices.filter((item) => {
    const key = `${item.node_id}:${item.widget}:${item.relative_name}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  return `<div class="fm-local-ready fm-relink-notice"><strong>✓ 已匹配 ${items.length} 项本地模型（位于嵌套子目录）</strong><span>${items.map((item) => {
    const shortName = String(item.name || "").split(/[\\/]/).pop();
    return `${escapeHtml(shortName)} → ${escapeHtml(item.relative_name)}（节点 ${escapeHtml(String(item.node_id))}）`;
  }).join("、")}</span><span>节点控件已自动改指向本地文件，请检查节点后保存工作流。</span></div>`;
}

function localElsewhereHtml(model) {
  const hints = model.local_elsewhere || [];
  if (!hints.length) return "";
  const category = model.category && model.category !== "unknown"
    ? `models/${escapeHtml(model.category)}`
    : "该节点自己的模型目录";
  const lead = model.official_missing
    ? `本机有同名文件，但当前取值不在节点下拉列表里（节点读取 ${category}，放错目录就加载不到）：`
    : "本机其他位置有同名文件，但该节点读不到，未自动处理：";
  return `<div class="fm-local-elsewhere"><span>${lead}</span>${hints.map((item) => `
    <span title="${escapeHtml(item.path)}">${escapeHtml(item.relative)} · ${formatSize(item.size)}${item.valid ? "" : " · 文件校验未通过"}</span>`).join("")}</div>`;
}

// ── 定位引用节点 ───────────────────────────────────────────────────────────────
// 一次点击要同时满足三件事：
//   找得到 —— 同一个模型可能被多个节点引用，也可能落在子图内部；
//   看得见 —— 缩放过小/过大时先调到能看清的档位再居中（centerOnNode 用当前 scale，顺序不能反）；
//   认得出 —— 选中 + 短暂描边脉冲。只挂 canvas.onDrawForeground，绝不改节点的 color / bgcolor /
//             flags —— 那些字段会被序列化进工作流，闪一下就把颜色写进用户的 .json 是不行的。
const LOCATE_FLASH_MS = 1400;
let locateFlashStop = null;

// 引用节点编号去重：referencing_nodes 可能为空，退回单个 node_id
function referenceNodeIds(model) {
  const references = Array.isArray(model?.referencing_nodes) ? model.referencing_nodes : [];
  const single = model?.node_id;
  const fallback = single === null || single === undefined || single === "" ? [] : [{ node_id: single }];
  const ids = [];
  for (const item of (references.length ? references : fallback)) {
    const raw = item?.node_id;
    if (raw === null || raw === undefined || raw === "") continue;
    const id = String(raw);
    if (!ids.includes(id)) ids.push(id);
  }
  return ids;
}

// app.graph.getNodeById 只看「当前图层」，子图内部的节点它找不到，所以要顺着实例节点的 subgraph 递归。
// 命中子图内部时返回最外层的实例节点：直接把画布切进子图属于破坏性操作，不在定位功能里做。
function findCanvasNode(nodeId) {
  const wanted = String(nodeId);
  const numeric = Number(wanted);
  const direct = app.graph?.getNodeById?.(Number.isNaN(numeric) ? wanted : numeric);
  if (direct) return { node: direct, ancestors: [] };
  const visited = new Set();
  const search = (graph, ancestors) => {
    if (!graph || visited.has(graph)) return null;
    visited.add(graph);
    const nodes = Array.isArray(graph._nodes) ? graph._nodes
      : Array.isArray(graph.nodes) ? graph.nodes : [];
    for (const node of nodes) {
      if (node && String(node.id) === wanted) return { node, ancestors };
    }
    for (const node of nodes) {
      const inner = node?.subgraph;
      if (!inner || inner === graph) continue;
      const hit = search(inner, ancestors.concat([node]));
      if (hit) return hit;
    }
    return null;
  };
  return search(app.graph, []);
}

// 节点外框（工作流坐标）：getBounding 带标题栏，取不到就退回 pos / size
function nodeRect(node) {
  const pos = Array.isArray(node?.pos) ? node.pos : [0, 0];
  const size = Array.isArray(node?.size) ? node.size : [0, 0];
  let box = null;
  try {
    box = typeof node?.getBounding === "function" ? node.getBounding([]) : null;
  } catch {
    box = null;
  }
  const values = box && box.length >= 4 ? box : null;
  return {
    x: values ? Number(values[0]) || 0 : Number(pos[0]) || 0,
    y: values ? Number(values[1]) || 0 : Number(pos[1]) || 0,
    width: values ? Number(values[2]) || 0 : Number(size[0]) || 0,
    height: values ? Number(values[3]) || 0 : Number(size[1]) || 0,
  };
}

function stopLocateFlash() {
  if (typeof locateFlashStop === "function") {
    try {
      locateFlashStop();
    } catch {
      // 画布已重建，旧回调自然失效
    }
  }
  locateFlashStop = null;
}

// 描边脉冲：链上原有 onDrawForeground 先执行，收尾只在「还是我们自己」时才还原，
// 避免把期间别的扩展挂上的回调一起摘掉。
function flashLocatedNode(node) {
  const canvas = app?.canvas;
  if (!canvas || !node) return;
  stopLocateFlash();
  const previous = typeof canvas.onDrawForeground === "function" ? canvas.onDrawForeground : null;
  const started = Date.now();
  const handler = function (ctx) {
    if (previous) {
      try {
        previous.apply(this, arguments);
      } catch (error) {
        console.warn("[ComfyUI_FindModels] 原有前景绘制回调报错", error);
      }
    }
    if (Date.now() - started > LOCATE_FLASH_MS) return;
    try {
      const box = nodeRect(node);
      const scale = Number(canvas.ds?.scale) || 1;
      const pad = 8 / scale;
      const pulse = 0.3 + 0.7 * Math.abs(Math.sin((Date.now() - started) / 240));
      ctx.save();
      ctx.lineWidth = 3 / scale;
      ctx.strokeStyle = `rgba(124, 92, 255, ${0.35 + 0.55 * pulse})`;
      ctx.shadowColor = "rgba(124, 92, 255, 0.85)";
      ctx.shadowBlur = 14 / scale;
      if (typeof ctx.roundRect === "function") {
        ctx.beginPath();
        ctx.roundRect(box.x - pad, box.y - pad, box.width + pad * 2, box.height + pad * 2, 8 / scale);
        ctx.stroke();
      } else {
        ctx.strokeRect(box.x - pad, box.y - pad, box.width + pad * 2, box.height + pad * 2);
      }
      ctx.restore();
    } catch (error) {
      console.warn("[ComfyUI_FindModels] 定位描边绘制失败", error);
    }
  };
  const restore = () => {
    window.clearTimeout(timer);
    if (canvas.onDrawForeground === handler) canvas.onDrawForeground = previous;
    try {
      canvas.setDirty?.(true);
    } catch {
      // 忽略
    }
  };
  canvas.onDrawForeground = handler;
  const timer = window.setTimeout(restore, LOCATE_FLASH_MS + 80);
  let frames = 0;
  const tick = () => {
    frames += 1;
    if (Date.now() - started > LOCATE_FLASH_MS || frames > 80) {
      restore();
      return;
    }
    try {
      canvas.setDirty?.(true);
    } catch {
      // 忽略
    }
    window.setTimeout(tick, 45);
  };
  window.setTimeout(tick, 30);
  locateFlashStop = restore;
}

// 视口 + 选中：先定缩放再居中，最后选中并重绘
function focusCanvasNode(node) {
  const canvas = app.canvas;
  const ds = canvas.ds;
  if (ds) {
    const scale = Number(ds.scale) || 1;
    // 缩得太小点过去只有一个像素、太大又看不到全貌：只在越界时纠正，不覆盖用户习惯的档位
    if (scale < 0.5 || scale > 1.6) ds.scale = 0.85;
  }
  if (typeof canvas.centerOnNode === "function") {
    canvas.centerOnNode(node);
  } else if (ds && Array.isArray(node.pos)) {
    const width = Number(canvas.canvas?.width) || 0;
    const height = Number(canvas.canvas?.height) || 0;
    const dpr = Number(canvas.dpr) || 1;
    const size = Array.isArray(node.size) ? node.size : [0, 0];
    ds.offset[0] = -node.pos[0] - size[0] * 0.5 + width * 0.5 / (ds.scale * dpr);
    ds.offset[1] = -node.pos[1] - size[1] * 0.5 + height * 0.5 / (ds.scale * dpr);
  }
  if (typeof canvas.selectNode === "function") canvas.selectNode(node, false);
  node.setDirtyCanvas?.(true, true);
  canvas.setDirty?.(true, true);
}

function nodeStateHints(node) {
  const hints = [];
  if (node?.flags?.collapsed) hints.push("该节点已折叠，点标题栏可展开");
  const mode = Number(node?.mode);
  if (mode === 2) hints.push("该节点处于静音状态");
  else if (mode === 4) hints.push("该节点处于旁路状态");
  return hints;
}

// 定位游标按「编号列表」记在模块里，不放在按钮 dataset 上：扫描结果一落地，卡片整块重建、
// 按钮元素被换掉，dataset 会跟着丢（用户会看到「第二次点没反应」）。
const locateCursor = new Map();
const LOCATE_CURSOR_LIMIT = 32;

function locateCursorKey(list) {
  return list.join(",");
}

// 下一次点下去会落在第几个（0 起）：标签与实际跳转都用它，重绘前后口径一致
function nextLocateIndex(list) {
  if (!Array.isArray(list) || list.length <= 1) return 0;
  const last = locateCursor.get(locateCursorKey(list));
  return Number.isInteger(last) && last >= 0 && last < list.length ? (last + 1) % list.length : 0;
}

function rememberLocateIndex(list, index) {
  const key = locateCursorKey(list);
  locateCursor.delete(key);
  locateCursor.set(key, index);
  while (locateCursor.size > LOCATE_CURSOR_LIMIT) {
    const oldest = locateCursor.keys().next().value;
    if (oldest === undefined) break;
    locateCursor.delete(oldest);
  }
}

function locateButtonFromIds(ids) {
  const list = (Array.isArray(ids) ? ids : []).map((item) => String(item ?? "").trim()).filter(Boolean);
  if (!list.length) return "";
  const suffix = list.length > 1 ? ` ${nextLocateIndex(list) + 1}/${list.length}` : "";
  const hint = list.length > 1
    ? "点击定位到引用该模型的节点；有多个引用节点时再点一次依次切换"
    : "点击把画布定位到引用该模型的节点并选中它";
  return `<button data-locate-node="${escapeHtml(list[0])}" data-locate-nodes="${escapeHtml(list.join(","))}" title="${escapeHtml(hint)}">定位引用节点${suffix}</button>`;
}

function locateReferenceButtonHtml(model) {
  return locateButtonFromIds(referenceNodeIds(model));
}

// 返回 { ok, message }：message 由调用方写进 .fm-summary，说明定到了哪个节点 / 为什么没定到
function locateReferenceNode(ids, button) {
  const list = (Array.isArray(ids) ? ids : []).map((item) => String(item ?? "").trim()).filter(Boolean);
  if (!list.length) return { ok: false, message: "这条记录没有可定位的引用节点。" };
  if (!app?.canvas) return { ok: false, message: "画布尚未就绪，请稍后再点一次。" };
  const total = list.length;
  // 首次点击落在第一个，之后每点一次换下一个；游标存在模块里，卡片重绘也不会被重置
  const start = nextLocateIndex(list);
  let firstFailed = "";
  for (let step = 0; step < total; step += 1) {
    const index = (start + step) % total;
    const found = findCanvasNode(list[index]);
    if (!found) {
      if (!firstFailed) firstFailed = list[index];
      continue;
    }
    const nested = found.ancestors.length > 0;
    const target = nested ? found.ancestors[0] : found.node;
    focusCanvasNode(target);
    flashLocatedNode(target);
    rememberLocateIndex(list, index);
    if (button && total > 1) {
      // 标签说明「下一次会跳到第几个」：与 nextLocateIndex 一致，重绘后也不会写回 1/N
      button.textContent = `定位引用节点 ${nextLocateIndex(list) + 1}/${total}`;
    }
    const title = String(target.title || target.type || "").trim();
    const parts = nested
      ? [`节点 ${list[index]} 在子图 ${target.id} 内，已定位到子图入口（双击进入后可见）`]
      : [`已定位节点 ${list[index]}${title ? `（${title}）` : ""}`];
    if (total > 1) parts.push(`第 ${index + 1}/${total} 个引用节点`);
    // 兜底跳过了一个不存在的编号（节点被删 / 工作流改过）要说出来，不能静默换一个
    if (firstFailed) parts.push(`引用节点 ${firstFailed} 已不存在`);
    const hints = nodeStateHints(found.node);
    return { ok: true, index, message: `${parts.join("，")}${hints.length ? `；${hints.join("；")}` : ""}。` };
  }
  return { ok: false, message: `未找到引用节点 ${firstFailed || list[0]}：可能已被删除或当前画布已切换，请重新识别。` };
}

// 搜索来源（夸克 / Hugging Face / Civitai）一次查询的结果按「工作流签名 + 模型名」缓存：
// 扫描重绘会把卡片整个重建，不缓存的话自动搜出来的候选会在下一次渲染里凭空消失。
const sourceCache = new Map();
let activeSignature = "";
// 屏幕上这份结论属于哪个签名：换工作流时据此判断「还挂着的是上一份画布的结果」。
// 与 activeSignature 分开是有意的 —— 后者在第一次结果落地前是空的，别拿它当「已有结论」。
let renderedSignature = "";
let sourceCacheLimitSignatures = 3;

function sourceCacheKey(signature, name) {
  return `${signature}::${String(name || "").toLowerCase()}`;
}

function cachedSources(model) {
  return sourceCache.get(sourceCacheKey(activeSignature, model?.name)) || null;
}

function rememberSources(model, data) {
  const key = sourceCacheKey(activeSignature, model?.name);
  const previous = sourceCache.get(key) || {};
  const entry = {
    candidates: Array.isArray(data?.candidates) ? data.candidates : previous.candidates || [],
    search_urls: data?.search_urls || previous.search_urls || null,
    quark_exact_count: Number(data?.quark_exact_count ?? previous.quark_exact_count ?? 0) || 0,
    exact_count: Number(data?.exact_count ?? previous.exact_count ?? 0) || 0,
    quark_error: data?.quark_error ?? previous.quark_error ?? "",
    size: data?.size ?? previous.size ?? null,
    pending: false,
    at: Date.now(),
  };
  sourceCache.set(key, entry);
  // 只留最近几个工作流的缓存：换工作流后旧签名用不上，留着只是占内存
  const signatures = [...new Set([...sourceCache.keys()].map((item) => item.split("::")[0]))];
  for (const stale of signatures.slice(0, Math.max(0, signatures.length - sourceCacheLimitSignatures))) {
    for (const key of [...sourceCache.keys()]) {
      if (key.startsWith(`${stale}::`)) sourceCache.delete(key);
    }
  }
  return entry;
}

// 候选渲染只此一处：手动点「查找下载来源」与工作流打开后的自动搜索必须给出完全一样的结论，
// 各写一套迟早会分叉（一处带夸克优先提示、另一处不带）。
function sourcesHtmlFrom(entry, model) {
  if (!entry) return "";
  // 查询还在飞（冷启动建夸克索引要几十秒）：重绘后仍要显示「正在搜」，
  // 否则卡片一重建，占位和结果都会消失，看起来就是「搜了没反应」。
  if (entry.pending) {
    return '<span class="fm-source-pending">正在自动搜索下载来源（夸克模型库优先）…</span>';
  }
  const candidates = Array.isArray(entry.candidates) ? entry.candidates : [];
  const links = candidates.map((item) => sourceHtml(item, model)).join("");
  const searches = entry.search_urls
    ? `<div class="fm-node-actions"><a href="${escapeHtml(entry.search_urls.huggingface)}" target="_blank" rel="noopener noreferrer">Hugging Face 搜索</a><a href="${escapeHtml(entry.search_urls.civitai)}" target="_blank" rel="noopener noreferrer">Civitai 搜索</a></div>`
    : "";
  const quarkWarning = entry.quark_error
    ? `<span class="fm-candidate-warning" title="${escapeHtml(entry.quark_error)}">夸克模型库本次查询失败：${escapeHtml(entry.quark_error)}</span>`
    : "";
  // 夸克库有同名文件时它排在第一位：经夸克客户端下载最快，后面的 Hugging Face / Civitai 只是备用
  const quarkFirst = Number(entry.quark_exact_count) > 0
    ? `<div class="fm-local-ready fm-quark-first"><strong>✓ 夸克模型库有 ${Number(entry.quark_exact_count)} 个同名文件，已排在最前</strong><span>请点第一个“用夸克客户端下载”（速度最快）。下面的 Hugging Face / Civitai 是境外直链，速度慢，仅在夸克库没有时使用。</span></div>`
    : "";
  return links
    ? `${quarkFirst}${entry.exact_count ? "" : '<span class="fm-candidate-warning">未找到完全同名文件，以下为高置信相似候选，需人工核对。</span>'}${quarkWarning}${links}${searches}`
    : `${quarkWarning}<span>未找到完全同名或高置信候选。</span>${searches}`;
}

// 查一次下载来源并渲染进卡片。auto=true 表示由「工作流打开后自动同步」发起：
// 卡片先占位说明正在搜，结果回来直接替换，不需要用户再点一次。
async function requestModelSources(model, card, { auto = false } = {}) {
  if (!model) return { ok: false, count: 0 };
  // 扫描重绘会把卡片整个换掉：写入前必须重新认一次「当前活着的卡片」，
  // 否则结果落进已经脱离文档的旧节点，界面看起来就是「搜了但没显示」。
  const liveCard = () => (card?.isConnected ? card : modelCardElement(model.name));
  const paint = (html) => {
    const target = liveCard()?.querySelector(".fm-sources");
    if (target) target.innerHTML = html;
    return target;
  };
  paint(`<span class="fm-source-pending">${auto
    ? "正在自动搜索下载来源（夸克模型库优先）…"
    : "正在获取下载项…"}</span>`);
  // 先把「正在搜」写进缓存：查询期间若发生重绘，卡片仍能显示占位而不是空白
  const key = sourceCacheKey(activeSignature, model.name);
  sourceCache.set(key, { ...(sourceCache.get(key) || {}), pending: true, at: Date.now() });
  try {
    const data = await post("/findmodels/sources", { name: model.name, category: model.category });
    if (data.size) {
      model.size = data.size;
      const sizeLabel = liveCard()?.querySelector("[data-model-size]");
      if (sizeLabel) sizeLabel.textContent = `大小：${formatSize(data.size)}`;
    }
    const entry = rememberSources(model, data);
    paint(`${officialSourceHtml(model)}${sourcesHtmlFrom(entry, model)}`);
    return { ok: true, count: entry.candidates.length, quark: entry.quark_exact_count };
  } catch (error) {
    const target = paint("");
    if (target) target.textContent = `获取下载项失败：${requestErrorText(error)}`;
    // 失败也要摘掉 pending，否则重绘后永远停在「正在搜」
    sourceCache.delete(sourceCacheKey(activeSignature, model.name));
    return { ok: false, count: 0, error };
  }
}

// 打开新工作流后自动补搜索：节点已判定缺失的模型不必再点「查找下载来源」。
// 同一「工作流签名 + 模型名」只查一次；并发 2、单次最多 6 个，避免一次打开就打满网络。
const AUTO_SEARCH_CONCURRENCY = 2;
const AUTO_SEARCH_LIMIT = 6;
const autoSearchState = { signature: "", searched: new Set(), queue: [], running: 0 };

function resetAutoSearch(signature) {
  autoSearchState.signature = signature;
  autoSearchState.searched = new Set();
  autoSearchState.queue = [];
}

function modelCardElement(name) {
  if (!name) return null;
  return [...document.querySelectorAll("#find-models-panel .fm-model-card")]
    .find((card) => card.dataset.modelName === name) || null;
}

function autoSearchCard(model) {
  const key = String(model?.name || "").toLowerCase();
  if (!key || !activeSignature) return;
  if (autoSearchState.signature !== activeSignature) resetAutoSearch(activeSignature);
  if (autoSearchState.searched.has(key)) return;
  autoSearchState.searched.add(key);
  autoSearchState.queue.push({ model });
  drainAutoSearch();
}

function drainAutoSearch() {
  while (autoSearchState.running < AUTO_SEARCH_CONCURRENCY && autoSearchState.queue.length) {
    const job = autoSearchState.queue.shift();
    // 排队期间换了工作流：这份任务属于上一份画布，直接丢弃
    if (autoSearchState.signature !== activeSignature) continue;
    if (sourceCache.has(sourceCacheKey(activeSignature, job.model.name))) continue;
    autoSearchState.running += 1;
    void requestModelSources(job.model, modelCardElement(job.model.name), { auto: true })
      .finally(() => {
        autoSearchState.running = Math.max(0, autoSearchState.running - 1);
        drainAutoSearch();
      });
  }
}

// 节点已判定缺失的模型优先自动搜；同一份结果只补一次，用户手动点按钮仍可再查。
function autoSearchMissingModels(models) {
  const ordered = [...(models || [])].sort(
    (left, right) => Number(Boolean(right.official_missing)) - Number(Boolean(left.official_missing)),
  );
  ordered.slice(0, AUTO_SEARCH_LIMIT).forEach(autoSearchCard);
}

// 换工作流后先把上一份结论作废：重新识别期间不能继续用「已就绪」冒充当前结果。
// 客户端就能判「这个节点现在加载不了哪个文件」：ComfyUI 校验下拉框用的就是 options.values
// 字面比对，model_value_valid === false 即该项不在选项里。拿这份证据先把缺失模型列出来，
// 面板一出现就有内容，不必等后端扫完本地目录与外部模型库（实测那一步 2~5 秒）。
function provisionalMissingModels(snapshot) {
  const byName = new Map();
  for (const node of snapshot?.nodes || []) {
    // 旁路 / 静音节点不影响本次运行，与后端 inactive 的口径保持一致
    if (node.active === false) continue;
    for (const widget of node.widgets || []) {
      if (!widget.model_selector || widget.model_value_valid !== false) continue;
      const name = normalizedModelValue(widget.value) || "";
      if (!name) continue;
      const key = name.toLowerCase();
      // category 决定下载时落到哪个模型目录；顺手带上，来源搜索才能与扫描同时起步
      const entry = byName.get(key) || { name, category: widget.directory || "", node_type: node.type || "", node_ids: [] };
      if (!entry.category && widget.directory) entry.category = widget.directory;
      if (node.id !== null && node.id !== undefined) {
        const id = String(node.id);
        if (!entry.node_ids.includes(id)) entry.node_ids.push(id);
      }
      byName.set(key, entry);
    }
  }
  return [...byName.values()];
}

function provisionalListHtml(list) {
  const rows = list.map((item) => {
    const ids = item.node_ids.length
      ? ` · 节点 ${item.node_ids.join("、")}`
      : "";
    return `
      <article class="fm-item fm-model-card fm-missing fm-provisional-card" data-model-name="${escapeHtml(item.name)}">
        <div class="fm-item-title"><span class="fm-status-icon">!</span><strong title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</strong></div>
        <div class="fm-meta"><span class="fm-badge">待确认</span>${item.category ? `<span class="fm-badge">${escapeHtml(item.category)}</span>` : ""}<span>${item.node_ids.length || 1} 个引用节点${escapeHtml(ids)}</span><span>正在核对本地与外部模型库…</span></div>
        <div class="fm-sources"><span class="fm-source-pending">正在同步查询本地模型库与外部模型库…</span></div>
        ${locateButtonFromIds(item.node_ids) ? `<div class="fm-item-actions fm-model-actions">${locateButtonFromIds(item.node_ids)}</div>` : ""}
      </article>`;
  }).join("");
  return `
    <div class="fm-provisional-hint">
      <strong>已定位 ${list.length} 个缺失模型，正在核对本地与外部模型库…</strong>
      <span>列表直接来自节点自身的控件校验结果；下载来源与大小会自动补上，无需再次点击。</span>
    </div>
    ${rows}`;
}

function markScanPending(panel, snapshot = null, known = null) {
  const cards = panel.querySelector(".fm-model-list");
  if (!cards) return;
  // known 由调用方（提示观察器）算好：那次已经拿节点控件与提示文本对过一遍，
  // 这里再算一次只会把刚拿到的证据丢掉。
  const provisional = known || (snapshot ? provisionalMissingModels(snapshot) : []);
  cards.innerHTML = provisional.length
    ? provisionalListHtml(provisional)
    : `<div class="fm-empty fm-empty-pending"><strong>正在识别当前工作流的缺失模型…</strong><span>识别完成后会自动搜索下载来源并显示关联节点，无需手动刷新。</span></div>`;
  panel.querySelectorAll(
    '[data-tab-count="models"], [data-section-count="models"], [data-tab-count="nodes"], [data-section-count="nodes"]',
  ).forEach((badge) => {
    // 缺失模型先按客户端证据给出条数；缺失节点必须等后端判定，保持「…」
    const isModels = badge.dataset.tabCount === "models" || badge.dataset.sectionCount === "models";
    badge.textContent = isModels && provisional.length ? String(provisional.length) : "…";
  });
}

// ── 「提示一出现就开始」─────────────────────────────────────────────────────
// ComfyUI 原生「缺少所需的模型文件」提示出现的瞬间，就说明节点此刻确实加载不了这个文件 ——
// 这是最早、最权威的触发信号，比轮询画布变化更早。这里把它当触发器：
//   ① 0 延迟把本机就能判定的缺失模型摆到面板（不联网、不等后端）；
//   ② 立刻发一次扫描，本地模型目录与外部模型库在同一个响应里一起回来；
//   ③ 同时并行查这些模型的下载来源，不等扫描结束。
// 目标：提示出现的那一刻面板已经在动，而不是停在「正在快速识别当前工作流」。
const INSTANT_SYNC_WINDOW_MS = 1200;
let instantSyncAt = 0;
let instantSyncSignature = "";
let toastObserver = null;
let backendWarmed = false;

// 首次扫描要现读 27 个模型目录、现建外部库索引（实测 2~5 秒）。页面一就绪就让后端在后台
// 把这些索引建好，之后提示出现时的那次扫描才是「立刻有答案」。只发一次，失败不重试。
function warmBackendCaches() {
  if (backendWarmed) return;
  backendWarmed = true;
  void post("/findmodels/warm", {}).catch((error) => {
    console.debug("[ComfyUI_FindModels] 预热索引失败（不影响使用）", error);
  });
}

// 提示文本里点名了哪些文件：拿节点控件值逐个去对，比从文本里抠正则可靠
//（模型名里有空格、括号、中文，正则很容易只抠到半截）。
function modelsNamedInText(snapshot, text) {
  const haystack = String(text || "").toLowerCase();
  if (!haystack) return [];
  const found = [];
  for (const node of snapshot?.nodes || []) {
    if (node.active === false) continue;
    for (const widget of node.widgets || []) {
      const value = normalizedModelValue(widget.value) || "";
      const base = value.split(/[\\/]/).pop().toLowerCase();
      if (!base || !haystack.includes(base)) continue;
      found.push({
        name: value,
        category: widget.directory || "",
        node_type: node.type || "",
        node_ids: node.id === null || node.id === undefined ? [] : [String(node.id)],
      });
    }
  }
  return found;
}

function mergeProvisional(list, extra) {
  const byName = new Map();
  for (const item of [...(list || []), ...(extra || [])]) {
    const key = String(item?.name || "").toLowerCase();
    if (!key) continue;
    const current = byName.get(key);
    if (!current) {
      byName.set(key, { ...item, node_ids: [...(item.node_ids || [])] });
      continue;
    }
    if (!current.category && item.category) current.category = item.category;
    for (const id of item.node_ids || []) {
      if (!current.node_ids.includes(id)) current.node_ids.push(id);
    }
  }
  return [...byName.values()];
}

function instantSyncMissing(reason, toastText = "") {
  const panel = ensurePanel();
  const snapshot = workflowSnapshot();
  const signature = workflowSignature(snapshot);
  // 画布换了：立刻认这份签名。来源缓存与自动搜索都按签名记账，
  // 等扫描结果回来才认，就又会有一段记录属于上一份画布。
  if (signature !== activeSignature) {
    activeSignature = signature;
    resetAutoSearch(signature);
  }
  const provisional = mergeProvisional(
    provisionalMissingModels(snapshot),
    reason === "toast" ? modelsNamedInText(snapshot, toastText) : [],
  );
  // 提示已经说缺了：即便后端还没回话，也不能让面板继续挂着上一份「未发现缺失模型」。
  // 但如果屏幕上这份结论本来就属于当前画布、且已经覆盖了提示里点名的文件，
  // 就不要把它退回「待确认」—— 那是倒退（第二条提示出现时最容易看到）。
  const rendered = signature === renderedSignature && lastResult
    ? new Set((lastResult.models || []).map((model) => String(model.name || "").toLowerCase()))
    : null;
  const alreadyCovered = rendered && provisional.every((model) => rendered.has(model.name.toLowerCase()));
  if ((provisional.length && !alreadyCovered) || signature !== renderedSignature) {
    markScanPending(panel, snapshot, provisional);
  }
  // 本地 + 外部在同一个请求里问清。同一份画布已有扫描在跑就直接复用，
  // 绝不因为又来一个提示就再叠一份请求。
  const inFlight = scanInFlight && scanInFlightSignature === signature;
  const now = performance.now();
  const recentlyFired = instantSyncSignature === signature
    && now - instantSyncAt < INSTANT_SYNC_WINDOW_MS;
  if (!inFlight && !recentlyFired) {
    window.clearTimeout(scanTimer);
    window.clearTimeout(enrichTimer);
    instantSyncSignature = signature;
    instantSyncAt = now;
    void scan(true, { quick: true });
  }
  // 提示里点名的模型先并行查来源：这一步与扫描同时进行，不是等扫描结束再来
  provisional.forEach((model) => autoSearchCard(model));
}

// 只认「缺少所需的模型文件」这一类原生提示，其它通知一概不碰。
// 观察整棵 body 的 childList：ComfyUI 的提示是挂到 body 下的 portal，不在固定容器里。
function startMissingToastWatch() {
  if (typeof MutationObserver !== "function" || toastObserver) return;
  const seen = new WeakSet();
  const handle = (node) => {
    if (!(node instanceof HTMLElement)) return false;
    const text = String(node.textContent || "");
    if (!MISSING_TOAST_PATTERN.test(text) || text.length > 400) return false;
    if (seen.has(node)) return false;
    seen.add(node);
    instantSyncMissing("toast", text);
    return true;
  };
  toastObserver = new MutationObserver((records) => {
    const added = [];
    for (const record of records) {
      for (const node of record.addedNodes || []) {
        if (node instanceof HTMLElement) added.push(node);
      }
    }
    if (!added.length) return;
    if (added.some(handle)) return;
    // 提示是先挂容器、下一拍才把文字填进去的（React 分批提交）：等一帧再认一次，
    // 否则会漏掉真提示，退化成只能等 250 毫秒的画布轮询。
    requestAnimationFrame(() => {
      if (added.some(handle)) return;
      setTimeout(() => added.forEach(handle), 60);
    });
  });
  toastObserver.observe(document.body, { childList: true, subtree: true });
}

// 插件把节点改指向本地文件后，ComfyUI 在加载那一刻弹的「缺少所需的模型文件」不会自己撤回，
// 界面就成了「节点说缺失、面板说已就绪」。这里只关掉文本里确实点到这些模型的提示，其它通知不碰。
const MISSING_TOAST_PATTERN = /缺少所需的模型文件|required model file|missing model file/i;
function dismissStaleMissingToasts(names) {
  const shorts = [...new Set((names || [])
    .map((name) => String(name || "").split(/[\\/]/).pop().trim().toLowerCase())
    .filter(Boolean))];
  if (!shorts.length) return 0;
  let closed = 0;
  for (const toast of document.querySelectorAll("div[role='status'], div.pointer-events-auto")) {
    const text = String(toast.textContent || "").toLowerCase();
    if (!MISSING_TOAST_PATTERN.test(text)) continue;
    if (!shorts.some((name) => text.includes(name))) continue;
    const close = [...toast.querySelectorAll("button")].find((button) =>
      /^(关闭|close)$/i.test(String(button.getAttribute("aria-label") || button.textContent || "").trim()));
    if (!close) continue;
    close.click();
    closed += 1;
  }
  return closed;
}

function sourceHtml(item, model) {
  const quark = item.quark ? escapeHtml(JSON.stringify(item.quark)) : "";
  const browseUrl = item.browse_url || item.url || "";
  // 点击模型名直接跳到夸克网盘对应位置；夸克库候选还额外给一个显式入口按钮
  const nameHtml = browseUrl
    ? `<a class="fm-source-name" href="${escapeHtml(browseUrl)}" target="_blank" rel="noopener noreferrer"
        data-quark-browse="${escapeHtml(browseUrl)}" title="在新窗口打开夸克网盘对应位置">${escapeHtml(item.name)}</a>`
    : `<span class="fm-source-name">${escapeHtml(item.name)}</span>`;
  const downloadButton = item.downloadable !== false
    ? `<button data-download="${escapeHtml(item.url || "")}" data-quark-download="${quark}" data-default-label="${item.quark ? "用夸克客户端下载" : "下载到模型目录"}"
      data-filename="${escapeHtml(item.name)}"
      data-size="${escapeHtml(item.size || "")}"
      data-category="${escapeHtml(model.category)}" data-node-id="${escapeHtml(model.node_id)}"
      data-widget="${escapeHtml(model.widget)}" data-original="${escapeHtml(model.name)}">${item.quark ? "用夸克客户端下载" : "下载到模型目录"}</button>`
    : '<span class="fm-candidate-warning">相似候选，请打开核对</span>';
  const openButton = browseUrl && item.quark
    ? `<button class="fm-quark-open-link" data-quark-browse="${escapeHtml(browseUrl)}" title="在新窗口打开夸克网盘对应位置">打开网盘 ↗</button>`
    : "";
  // 夸克来源经夸克 PC 客户端下载（高速）；其余是境外直链（要经过代理，速度慢），如实标出来
  const speedNote = item.quark
    ? '<span class="fm-source-speed fm-source-speed-fast">夸克 PC 客户端下载 · 高速</span>'
    : (item.downloadable !== false ? '<span class="fm-source-speed">直链下载 · 较慢，仅供夸克库没有时备用</span>' : "");
  return `<div class="fm-source${item.quark ? " fm-source-quark" : ""}">
    <span class="fm-source-title">${escapeHtml(item.provider)} · ${nameHtml} · ${formatSize(item.size)} · ${Math.round(item.confidence * 100)}%</span>
    <span class="fm-source-actions">${openButton}${downloadButton}</span>
    ${speedNote}
    <div class="fm-download-progress" aria-live="polite"></div>
  </div>`;
}

function officialSourceHtml(model) {
  if (!model.source_url) return "";
  return sourceHtml({
    provider: "工作流内嵌来源",
    name: model.name,
    url: model.source_url,
    size: model.size,
    confidence: 1,
  }, model);
}

function externalCandidatesHtml(model) {
  const candidates = model.external_candidates || [];
  if (!candidates.length) return "";
  const knownCategory = model.category !== "unknown";
  const transferAttrs = (item) => `data-name="${escapeHtml(model.name)}" data-category="${escapeHtml(model.category)}"
        data-node-id="${escapeHtml(model.node_id)}" data-widget="${escapeHtml(model.widget)}"
        data-source-path="${escapeHtml(item.path)}"`;
  return `<div class="fm-external-candidates">${candidates.map((item) => `
    <div class="fm-source fm-external-source">
      <span class="fm-external-path">外部模型库 · ${escapeHtml(item.path)} · ${formatSize(item.size)}</span>
      ${knownCategory ? `<span class="fm-external-actions">
        <button class="fm-external-move" data-external-move="${escapeHtml(item.path)}" ${transferAttrs(item)}
          title="把文件移进模型目录，外部目录里不再保留">剪切到模型目录</button>
        <button class="fm-external-copy" data-external-copy="${escapeHtml(item.path)}" ${transferAttrs(item)}
          title="复制一份到模型目录，外部目录里的原文件保留">复制到模型目录</button>
        <button class="fm-external-reveal" data-external-reveal="${escapeHtml(item.path)}"
          title="在资源管理器中选中这个文件">定位到当前模型</button>
      </span>` : `<span class="fm-target-warning">未能从节点注册信息或外部目录识别官方模型分类，请检查该节点插件的模型目录注册。</span>
      <span class="fm-external-actions">
        <button class="fm-external-reveal" data-external-reveal="${escapeHtml(item.path)}"
          title="在资源管理器中选中这个文件">定位到当前模型</button>
      </span>`}
    </div>`).join("")}</div>`;
}

function referenceText(model) {
  const references = Array.isArray(model.referencing_nodes) ? model.referencing_nodes : [];
  const fallback = model.node_id ? [{ node_id: model.node_id, node_type: model.node_type }] : [];
  const entries = references.length ? references : fallback;
  const ids = [...new Set(entries.map((reference) => String(reference?.node_id ?? "")).filter(Boolean))];
  const count = entries.length || (model.node_id ? 1 : 0);
  if (!count) return "工作流模型元数据";
  const shown = ids.slice(0, 4).join("、");
  const more = ids.length > 4 ? ` +${ids.length - 4}` : "";
  return `${count} 个引用节点${shown ? ` · 节点 ${shown}${more}` : ""}`;
}

function describeQuarkIndex(state) {
  if (state.building) return "正在建立夸克模型库索引…";
  if (!state.available) {
    return `夸克模型库索引尚未建立${state.error ? `（上次失败：${state.error}）` : ""}；首次自动下载时会自动建立（约 40 秒）`;
  }
  const age = Number(state.age_seconds) || 0;
  const ageText = age < 3600 ? `${Math.max(1, Math.round(age / 60))} 分钟前` : `${Math.round(age / 3600)} 小时前`;
  const incomplete = state.complete === false ? "，有目录未能读完（下次查询会补建）" : "";
  return `夸克模型库索引：${state.files} 个模型文件 / ${state.directories} 个目录，建于 ${ageText}，查询毫秒级${incomplete}`;
}

function modelCardHtml(model) {
  try {
    const confidence = Number(model.match?.confidence);
    const suggestion = model.match?.name ? model.match : null;
    const reason = String(model.match?.reason || "");
    const percent = Number.isFinite(confidence) ? `${Math.round(confidence * 100)}%` : "";
    const reasonText = !suggestion ? "" : reason === "path_spelling"
      // 文件在磁盘上、节点也能读，只是这个写法不在下拉选项里（\\ 与 / 之差），
      // ComfyUI 的组合框按字面比对，所以给出一键改成选项里那个写法。
      ? `写法不在下拉选项里：文件确实在磁盘上，改成 ${suggestion.name} 即可`
      : reason === "category_mismatch"
      ? `文件在 ${suggestion.category} 目录里，可一键指向`
      : `本地模型候选：${suggestion.name}${percent ? ` (${percent})` : ""}`;
    const applyText = reason === "path_spelling"
      ? "改用正确写法"
      : reason === "category_mismatch" ? "指向该目录文件" : "加载本地模型";
    return `
      <article class="fm-item fm-model-card fm-${escapeHtml(model.status || "missing")}" data-model-name="${escapeHtml(model.name)}">
        <div class="fm-item-title"><span class="fm-status-icon">${model.status === "missing" ? "!" : "↻"}</span><strong title="${escapeHtml(model.name)}">${escapeHtml(model.name)}</strong><button class="fm-copy-name" data-copy-model-name="${escapeHtml(model.name)}" title="复制模型名称">⧉</button></div>
        <div class="fm-meta"><span class="fm-badge">${escapeHtml(model.category || "unknown")}</span><span>${escapeHtml(model.official_missing ? "工作流总览判定缺失" : statusText(model.status))}</span><span>${referenceText(model)}</span><span data-model-size>大小：${formatSize(model.size)}</span></div>
        ${reasonText ? `<div class="fm-match">${escapeHtml(reasonText)}</div>` : ""}
        ${externalCandidatesHtml(model)}
        ${localElsewhereHtml(model)}
        <div class="fm-sources">${officialSourceHtml(model)}${sourcesHtmlFrom(cachedSources(model), model)}</div>
        <div class="fm-item-actions fm-model-actions">
          ${locateReferenceButtonHtml(model)}
          ${suggestion && model.match?.auto_apply && !model.official_missing ? `<button class="fm-local-load" data-apply="${escapeHtml(model.node_id)}:${escapeHtml(model.widget)}">${escapeHtml(applyText)}</button>` : ""}
          <button data-source="${escapeHtml(model.name)}">查找下载来源</button>
        </div>
      </article>`;
  } catch (error) {
    console.error("[ComfyUI_FindModels] Failed to render missing model card", model, error);
    return `
      <article class="fm-item fm-model-card fm-missing">
        <div class="fm-item-title"><span class="fm-status-icon">!</span><strong>${escapeHtml(model?.name || "未知缺失模型")}</strong></div>
        <div class="fm-meta"><span class="fm-badge">${escapeHtml(model?.category || "unknown")}</span><span>模型详情渲染异常，但模型仍然缺失</span></div>
      </article>`;
  }
}

function repoRowHtml(repoId, meta = {}) {
  const repo = String(repoId || "").replace(/^\/+|\/+$/g, "");
  if (!repo) return "";
  // 镜像只有页签顶部一处配置；这里只显示继承来的来源，不单独提供节点级选择
  const mirror = currentMirror();
  const target = mirrorUrl(mirror, repo);
  return `<div class="fm-node-repo">
      <span class="fm-node-repo-label" data-node-repo-mirror title="镜像在页签顶部统一设置，此处跟随">${escapeHtml(mirror.label)}</span>
      <code class="fm-node-repo-name" title="${escapeHtml(repo)}">${escapeHtml(repo)}</code>
      <button class="fm-copy-name fm-copy-repo" data-copy-repo="${escapeHtml(target)}"
        title="复制${escapeHtml(mirror.label)}链接：${escapeHtml(target)}"></button>
    </div>`;
}

function repoMetaHtml(meta = {}) {
  return Number(meta.stars) > 0 ? `<span class="fm-repo-stars">★ ${meta.stars}</span>` : "";
}

function nodeCandidatesHtml(nodeType, candidates, githubSearchUrl = "", packageId = "") {
  const list = Array.isArray(candidates) ? candidates : [];
  const declared = String(packageId || "").trim();
  const alive = list.filter((item) => item.exists !== false);
  const dead = list.filter((item) => item.exists === false);
  const shown = alive.slice(0, 3);
  const hidden = alive.length - shown.length;
  const rows = [...shown, ...dead].map((item) => {
    const repoId = String(item.id || "");
    if (item.exists === false) {
      // 工作流 aux_id 里写的仓库在 GitHub 上确实不存在（拼错、改名或已删除），只做标注不给安装入口
      return `<div class="fm-node-repo-card is-dead">
          <div class="fm-node-repo">
            <span class="fm-node-repo-label">工作流标注</span>
            <code class="fm-node-repo-name">${escapeHtml(repoId)}</code>
            <span class="fm-repo-dead">GitHub 上不存在（404）</span>
            <button class="fm-copy-name fm-copy-repo" data-copy-repo="${escapeHtml(repoId)}"
              title="复制工作流里标注的仓库名：${escapeHtml(repoId)}"></button>
          </div>
        </div>`;
    }
    const installable = ["workflow_package_id", "workflow_package_github", "official_node_mapping",
      "comfy_manager_node_mapping", "comfy_manager_github"].includes(item.reason);
    return `<div class="fm-node-repo-card" data-node-repo-card="${escapeHtml(repoId)}">
        ${repoRowHtml(repoId, item)}
        <div class="fm-node-actions">
          ${installable
            ? `<button data-node-install="${escapeHtml(repoId)}" data-node-type="${escapeHtml(nodeType)}" data-package-id="${escapeHtml(declared)}">安装或更新插件</button>`
            : `<span class="fm-repo-unverified">仅供参考，不自动安装</span>`}
          <a data-node-repo-open href="${escapeHtml(mirrorUrl(currentMirror(), repoId))}" target="_blank" rel="noopener noreferrer">打开仓库</a>
        </div>
        ${repoMetaHtml(item) || item.description ? `<div class="fm-repo-desc">${repoMetaHtml(item)}${item.description ? ` <span>${escapeHtml(item.description)}</span>` : ""}</div>` : ""}
      </div>`;
  }).join("");
  const searchTerm = declared || nodeType;
  const searchUrl = githubSearchUrl
    || `https://github.com/search?q=${encodeURIComponent(`${searchTerm} ComfyUI`)}&type=repositories`;
  const declaredAlive = list.some((item) =>
    String(item.id || "").toLowerCase() === declared.toLowerCase() && item.exists !== false
  );
  const declaredMissing = declared && declared.includes("/") && !declaredAlive;
  const notice = declaredMissing
    ? `<div class="fm-node-hint">工作流标注的 <code>${escapeHtml(declared)}</code> 在 GitHub 上没有对应仓库，下面是按节点名搜索到的相近仓库，请核对后再用。</div>`
    : (!list.length
      ? '<div class="fm-node-hint">暂时没找到对应仓库，可点“GitHub 搜索”按节点名手动确认，或直接粘贴仓库链接安装。</div>'
      : "");
  return `${notice}${rows}
    ${hidden > 0 ? `<div class="fm-repo-desc">另有 ${hidden} 个相近仓库未列出，点下方“GitHub 搜索”可看全部。</div>` : ""}
    <div class="fm-node-actions">
      <button data-node-refresh="${escapeHtml(nodeType)}" data-package-id="${escapeHtml(declared)}">重新查找插件</button>
      <a href="${escapeHtml(searchUrl)}" target="_blank" rel="noopener noreferrer">GitHub 搜索</a>
      ${searchUrl ? `<button class="fm-copy-name fm-copy-repo" data-copy-repo="${escapeHtml(searchUrl)}" title="复制 GitHub 搜索链接：${escapeHtml(searchUrl)}"></button>` : ""}
    </div>`;
}

// 切换镜像只改现有 DOM 里的链接、来源标签与高亮，不整段重绘——否则刚点下的“已复制”反馈会被冲掉
function applyMirrorToDom(panel) {
  const mirror = currentMirror();
  panel.querySelectorAll("[data-node-repo-card]").forEach((card) => {
    const repo = card.dataset.nodeRepoCard || "";
    const url = mirrorUrl(mirror, repo);
    const label = card.querySelector("[data-node-repo-mirror]");
    if (label) label.textContent = mirror.label;
    const copy = card.querySelector("[data-copy-repo]");
    if (copy && url) {
      copy.dataset.copyRepo = url;
      copy.title = `复制${mirror.label}链接：${url}`;
    }
    const open = card.querySelector("[data-node-repo-open]");
    if (open && url) {
      open.href = url;
      open.title = `在${mirror.label}打开仓库`;
    }
  });
}

// ---------------------------------------------------------------------------
// 缺失节点工具栏：镜像 / 救援模式 / 屏蔽已安装插件 / 刷新插件列表
// ---------------------------------------------------------------------------

const installedPlugins = {
  loaded: false,
  count: 0,
  disabled: 0,
  names: new Set(),
  repos: new Set(),
  duplicates: [],
  // 完整清单：右侧「可用插件列表」要按目录名逐个展示，不能只有名字集合
  items: [],
  error: "",
};

function hideInstalledEnabled(panel) {
  return panel.querySelector("[data-node-hide-installed]")?.checked === true;
}

function rescueModeEnabled(panel) {
  return panel.querySelector("[data-node-rescue]")?.checked === true;
}

function isInstalledPackage(nodePackage) {
  const packageId = String(nodePackage?.id || "").toLowerCase();
  if (packageId && installedPlugins.repos.has(packageId)) return true;
  if (packageId) {
    const repoName = packageId.includes("/") ? packageId.split("/").pop() : packageId;
    if (repoName && installedPlugins.names.has(repoName.toLowerCase())) return true;
  }
  return (nodePackage?.node_types || []).some((name) => installedPlugins.names.has(String(name).toLowerCase()));
}

function applyInstalledPlugins(state) {
  installedPlugins.names.clear();
  installedPlugins.repos.clear();
  for (const plugin of state.plugins || []) {
    if (plugin.name) installedPlugins.names.add(String(plugin.name).toLowerCase());
    if (plugin.repo) installedPlugins.repos.add(String(plugin.repo).toLowerCase());
  }
  installedPlugins.count = Number(state.count) || (state.plugins || []).length;
  installedPlugins.disabled = Number(state.disabled_count) || 0;
  // 右侧「可用插件列表」按目录名逐条展示，顺序沿用后端（已按名字排好）
  installedPlugins.items = (state.plugins || [])
    .filter((plugin) => plugin && (plugin.name || plugin.directory))
    .map((plugin) => ({
      name: String(plugin.name || plugin.directory || ""),
      directory: String(plugin.directory || plugin.name || ""),
      repo: String(plugin.repo || ""),
      disabled: Boolean(plugin.disabled),
    }));
  // 重复节点由后端按「同名目录 / 同一仓库」聚合，前端只负责展示
  installedPlugins.duplicates = Array.isArray(state.duplicates) ? state.duplicates : [];
  installedPlugins.loaded = true;
  installedPlugins.error = "";
}

async function loadInstalledPlugins({ force = false } = {}) {
  if (installedPlugins.loaded && !force) return installedPlugins;
  try {
    const state = await get("/findnodes/plugins", { timeoutMs: 20000 });
    applyInstalledPlugins(state);
    maybeShowDuplicateDialog();
  } catch (error) {
    installedPlugins.loaded = false;
    installedPlugins.error = requestErrorText(error);
    console.debug("[ComfyUI_FindModels] 读取已安装插件清单失败", error);
  }
  return installedPlugins;
}

// ---------------------------------------------------------------------------
// custom_nodes 重复节点提示
// 同一插件落成多个目录时，同一批节点会被注册两遍：轻则功能互相覆盖，重则加载直接报错。
// 首次检测到就弹窗（样式对齐节点安装确认框），关掉后在节点页留一条常驻横幅，随时能重开。
// ---------------------------------------------------------------------------

// 已关闭过的重复特征：同一批目录不重复弹，目录有变化（装完又多了重复）会再弹一次。
// 记在 sessionStorage 里，刷新页面不会又把同一个弹窗怼上来；重开浏览器仍会提醒一次。
const DUPLICATE_DISMISS_KEY = "findmodels.duplicateDismissed";
let duplicateDismissedSignature = (() => {
  try {
    return window.sessionStorage.getItem(DUPLICATE_DISMISS_KEY) || "";
  } catch (error) {
    return "";
  }
})();

function duplicateSignature(groups) {
  return (groups || [])
    .map((group) => (group.directories || []).join("|"))
    .sort()
    .join("||");
}

function duplicateGroupsText(groups) {
  return (groups || [])
    .map((group) => `[${group.kind || "重复"}] ${(group.directories || []).join("  /  ")}（${group.reason || ""}）`)
    .join("\n");
}

function ensureDuplicateDialog() {
  let dialog = document.getElementById("fm-duplicate-dialog");
  if (dialog) return dialog;
  dialog = document.createElement("div");
  dialog.id = "fm-duplicate-dialog";
  dialog.className = "fm-duplicate-mask";
  dialog.hidden = true;
  dialog.innerHTML = `
    <div class="fm-duplicate-card" role="dialog" aria-modal="true" aria-labelledby="fm-duplicate-title">
      <div class="fm-duplicate-head">
        <strong id="fm-duplicate-title">发现重复节点</strong>
        <button type="button" data-duplicate-close title="关闭" aria-label="关闭">×</button>
      </div>
      <div class="fm-duplicate-body">
        <span class="fm-duplicate-mark" aria-hidden="true">!</span>
        <div class="fm-duplicate-copy">
          <p data-duplicate-lead></p>
          <ul class="fm-duplicate-list" data-duplicate-list></ul>
          <p class="fm-duplicate-tip">重复目录会让同一节点被注册多次，出现节点冲突、功能覆盖或版本错乱。请只保留一份，把其余目录改名或移出 custom_nodes 后重启 ComfyUI。</p>
        </div>
      </div>
      <div class="fm-duplicate-actions">
        <button type="button" class="fm-duplicate-ghost" data-duplicate-copy>复制清单</button>
        <button type="button" class="fm-duplicate-primary" data-duplicate-ok>知道了</button>
      </div>
    </div>`;
  document.body.appendChild(dialog);
  dialog.querySelector("[data-duplicate-ok]").onclick = () => closeDuplicateDialog();
  dialog.querySelector("[data-duplicate-close]").onclick = () => closeDuplicateDialog();
  // 点遮罩空白处也关掉；点卡片内部不关
  dialog.onclick = (event) => {
    if (event.target === dialog) closeDuplicateDialog();
  };
  dialog.querySelector("[data-duplicate-copy]").onclick = async (event) => {
    const button = event.currentTarget;
    try {
      await navigator.clipboard.writeText(duplicateGroupsText(installedPlugins.duplicates));
      button.textContent = "已复制";
    } catch (error) {
      button.textContent = "复制失败";
    }
    window.setTimeout(() => {
      button.textContent = "复制清单";
    }, 1600);
  };
  // Esc 关闭：弹窗打开时按一次即可，不用去点右上角的 ×
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !dialog.hidden) closeDuplicateDialog();
  });
  return dialog;
}

function showDuplicateDialog(groups = installedPlugins.duplicates) {
  if (!groups || !groups.length) return;
  const dialog = ensureDuplicateDialog();
  const lead = dialog.querySelector("[data-duplicate-lead]");
  if (lead) lead.textContent = `以下 ${groups.length} 组插件目录重复，同一节点会被注册两遍：`;
  const list = dialog.querySelector("[data-duplicate-list]");
  if (list) {
    list.innerHTML = groups
      .map((group) => `
        <li>
          <div class="fm-duplicate-dirs">${(group.directories || [])
            .map((name) => `<code>${escapeHtml(name)}</code>`)
            .join("")}</div>
          <span class="fm-duplicate-reason">${escapeHtml(group.kind || "重复")}：${escapeHtml(group.reason || "")}</span>
        </li>`)
      .join("");
  }
  dialog.dataset.signature = duplicateSignature(groups);
  dialog.hidden = false;
  dialog.querySelector("[data-duplicate-ok]")?.focus();
}

function closeDuplicateDialog({ remember = true } = {}) {
  const dialog = document.getElementById("fm-duplicate-dialog");
  if (!dialog) return;
  // 记住「这批目录已经看过」：同一批不再弹，目录变了会重新弹
  if (remember && dialog.dataset.signature) {
    duplicateDismissedSignature = dialog.dataset.signature;
    try {
      window.sessionStorage.setItem(DUPLICATE_DISMISS_KEY, duplicateDismissedSignature);
    } catch (error) {
      /* 隐私模式下写不进去也无所谓，下次刷新再提示一次 */
    }
  }
  dialog.hidden = true;
}

// ---------------------------------------------------------------------------
// 确认安装：同一插件已存在时先问一句，绝不再静默覆盖
// 后端 install_plugin 在 custom_nodes 里发现有同仓库 / 同目录名的插件时会直接拒绝安装
// （没有 overwrite 就一个目录都不动），这里负责把「哪几个插件已安装」摆给用户看：
// 点「覆盖安装」才带 overwrite 继续，点「取消安装」连任务都不会创建。
// ---------------------------------------------------------------------------

let installConfirmResolve = null;
let installConfirmWatchBound = false;

/**
 * 「确认安装」的关闭兜底：监听挂在 document 的捕获阶段，只绑一次。
 * 绑在弹窗自己的按钮上不够——按钮监听一旦丢过、或者上面盖了别的浮层，
 * 点击就再也到不了它们，表现为「弹窗关不掉、点了没反应」。捕获阶段先于任何目标元素执行，
 * 只要页面还活着，点页面任何位置 / 按 Esc 都能把这块遮罩收掉（等同于点「取消安装」）。
 */
function bindInstallConfirmWatch() {
  if (installConfirmWatchBound) return;
  installConfirmWatchBound = true;
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const dialog = document.getElementById("fm-install-confirm");
    if (!dialog || dialog.hidden) return;
    event.preventDefault();
    event.stopPropagation();
    settleInstallConfirm(false);
  }, true);
  document.addEventListener("pointerdown", (event) => {
    const dialog = document.getElementById("fm-install-confirm");
    if (!dialog || dialog.hidden) return;
    const target = event.target;
    if (target instanceof Element && target.closest(".fm-duplicate-card")) return;
    settleInstallConfirm(false);
  }, true);
}

function ensureInstallConfirmDialog() {
  let dialog = document.getElementById("fm-install-confirm");
  if (dialog) return dialog;
  bindInstallConfirmWatch();
  dialog = document.createElement("div");
  dialog.id = "fm-install-confirm";
  // 复用重复节点弹窗的样式：同一套遮罩 / 卡片 / 警示圆标 / 按钮，视觉上是一个体系
  dialog.className = "fm-duplicate-mask";
  dialog.hidden = true;
  dialog.innerHTML = `
    <div class="fm-duplicate-card" role="dialog" aria-modal="true" aria-labelledby="fm-install-confirm-title">
      <div class="fm-duplicate-head">
        <strong id="fm-install-confirm-title">确认安装</strong>
        <button type="button" data-install-confirm-close title="关闭" aria-label="关闭">×</button>
      </div>
      <div class="fm-duplicate-body">
        <span class="fm-duplicate-mark" aria-hidden="true">!</span>
        <div class="fm-duplicate-copy">
          <p>以下插件已安装，是否覆盖安装？</p>
          <p class="fm-install-confirm-plugins" data-install-confirm-plugins></p>
          <p class="fm-duplicate-tip" data-install-confirm-tip></p>
        </div>
      </div>
      <div class="fm-duplicate-actions">
        <button type="button" class="fm-duplicate-ghost" data-install-confirm-ok>覆盖安装</button>
        <button type="button" class="fm-duplicate-primary" data-install-confirm-cancel>取消安装</button>
      </div>
    </div>`;
  document.body.appendChild(dialog);
  dialog.querySelector("[data-install-confirm-ok]").onclick = () => settleInstallConfirm(true);
  // 取消是默认动作：右上角 ×、点遮罩、Esc 全走这里
  dialog.querySelector("[data-install-confirm-cancel]").onclick = () => settleInstallConfirm(false);
  dialog.querySelector("[data-install-confirm-close]").onclick = () => settleInstallConfirm(false);
  dialog.onclick = (event) => {
    if (event.target === dialog) settleInstallConfirm(false);
  };
  return dialog;
}

function settleInstallConfirm(confirmed) {
  const dialog = document.getElementById("fm-install-confirm");
  if (dialog) dialog.hidden = true;
  const resolve = installConfirmResolve;
  installConfirmResolve = null;
  if (resolve) resolve(confirmed);
}

// 已安装插件的展示文案：目录名逐个列出，被禁用的单独标一下
function installConflictNames(conflicts) {
  return (conflicts || [])
    .map((item) => `<code>${escapeHtml(item.directory || item.name || "")}</code>`
      + (item.disabled ? '<span class="fm-install-confirm-flag">已禁用</span>' : ""))
    .join('<span class="fm-install-confirm-sep">、</span>');
}

function installConflictSummary(check) {
  const names = (check?.conflicts || []).map((item) => item.directory || item.name).filter(Boolean);
  if (!names.length) return "custom_nodes 中";
  const head = names.slice(0, 3).join("、");
  return names.length > 3 ? `${head} 等 ${names.length} 个目录` : head;
}

function confirmOverwriteInstall(check) {
  bindInstallConfirmWatch();
  const dialog = ensureInstallConfirmDialog();
  // 上一次的提问还挂着没人回答（重复触发）：按「取消」结掉，否则上一路安装会一直停在
  // 「正在检查已安装插件…」的禁用态里等一个永远不会来的答案
  if (installConfirmResolve) settleInstallConfirm(false);
  const plugins = dialog.querySelector("[data-install-confirm-plugins]");
  if (plugins) plugins.innerHTML = `已安装的插件：${installConflictNames(check?.conflicts)}`;
  const tip = dialog.querySelector("[data-install-confirm-tip]");
  if (tip) {
    const conflicts = check?.conflicts || [];
    const tips = ["注意：覆盖安装会更新现有插件到最新版本，不会在 custom_nodes 里新建第二个目录。"];
    if (conflicts.some((item) => item.replaces_dir)) {
      tips.push("同名目录属于另一个仓库：覆盖后旧目录会改名为 .replaced-….disabled 备份，不再被加载。");
    }
    if (conflicts.length > 1) {
      tips.push(`检测到 ${conflicts.length} 个目录都是这个插件，覆盖安装只处理其中一个，其余请在「重复节点」提示里清理。`);
    }
    tip.textContent = tips.join("");
  }
  dialog.hidden = false;
  // 默认焦点给「取消安装」：误按回车不能把重复目录造出来
  dialog.querySelector("[data-install-confirm-cancel]")?.focus();
  return new Promise((resolve) => {
    installConfirmResolve = resolve;
  });
}

// 安装前预检：只读目录清单，不克隆。预检自己失败时不拦人——
// 正式安装接口里还有同一套判重，会给出明确错误。
async function precheckInstall(payload) {
  try {
    return await post("/findnodes/install/precheck", payload, { timeoutMs: 60000 });
  } catch (error) {
    console.debug("[ComfyUI_FindModels] 安装预检未完成，交给安装接口判重", error);
    return null;
  }
}

function renderDuplicateBanner(panel, groups) {
  const banner = panel?.querySelector("[data-duplicate-banner]");
  if (!banner) return;
  const count = (groups || []).length;
  banner.hidden = count === 0;
  if (!count) return;
  const text = banner.querySelector("[data-duplicate-banner-text]");
  if (text) {
    text.textContent = `custom_nodes 中发现 ${count} 组重复节点，可能导致节点冲突`;
    text.title = duplicateGroupsText(groups);
  }
}

/** 取到插件清单后调用：同步横幅，并在这一批目录还没被确认过时弹出提示。 */
function maybeShowDuplicateDialog() {
  const groups = installedPlugins.duplicates || [];
  renderDuplicateBanner(document.getElementById("find-models-panel"), groups);
  if (!groups.length) {
    closeDuplicateDialog({ remember: false });
    return;
  }
  if (duplicateSignature(groups) === duplicateDismissedSignature) return;
  showDuplicateDialog(groups);
}

function nodeToolbarNote(panel, text, kind = "") {
  const note = panel.querySelector("[data-node-toolbar-note]");
  if (!note) return;
  if (!text) {
    note.hidden = true;
    note.textContent = "";
    note.className = "fm-node-toolbar-note";
    return;
  }
  note.hidden = false;
  note.className = `fm-node-toolbar-note${kind ? ` ${kind}` : ""}`;
  note.textContent = text;
}

/**
 * 顶部镜像徽标：位置紧跟在镜像下拉右侧，宽度固定、单行省略。
 * 文字就是「镜像已切换：<来源>」——切换结果只在这里显示一处，不再另起一行摘要，
 * 所以切换时工具条高度与下方列表位置都不动。
 */
function updateMirrorBadge(panel, { flash = false } = {}) {
  const badge = panel.querySelector("[data-node-mirror-state]");
  if (!badge) return;
  const mirror = currentMirror();
  const linkOnly = mirror.clone === null;
  badge.textContent = `镜像已切换：${mirror.label}`;
  badge.classList.toggle("is-link-only", linkOnly);
  badge.title = linkOnly
    ? `镜像已切换：${mirror.label}（该源只能跳转搜索页，复制/打开用它，克隆插件仍走 GitHub 官方）`
    : `镜像已切换：${mirror.label}；复制、打开仓库与克隆插件都使用该地址`;
  if (flash) {
    badge.classList.remove("is-flash");
    void badge.offsetWidth; // 强制重排，连续切换也能重播高亮动画
    badge.classList.add("is-flash");
  }
}

// 工具栏状态：镜像下拉 + 徽标、救援模式红字提示、已安装插件的屏蔽说明
function syncNodeToolbar(panel, extra = {}) {
  const select = panel.querySelector("[data-node-mirror]");
  if (select) select.value = nodeMirrorKey;
  updateMirrorBadge(panel);
  const rescue = rescueModeEnabled(panel);
  const hideInstalled = hideInstalledEnabled(panel);
  let text = extra.text || "";
  let kind = extra.kind || "";
  if (!text) {
    if (rescue) {
      text = "救援模式：只克隆代码，不安装依赖、不执行 install.py；新插件以 .disabled 后缀落盘，需手动改名启用。";
      kind = "warn";
    } else if (hideInstalled) {
      if (installedPlugins.loaded) {
        text = `已屏蔽 ${installedPlugins.count} 个已安装插件${installedPlugins.disabled ? `（其中 ${installedPlugins.disabled} 个为 .disabled）` : ""}；它们仍需重启 ComfyUI 才会加载。`;
        kind = "ok";
      } else {
        text = installedPlugins.error
          ? `读取已安装插件清单失败：${installedPlugins.error}；勾选暂不生效，可点「刷新插件列表」重试。`
          : "正在读取已安装插件清单…";
        kind = "warn";
      }
    }
    // 默认不占用提示行：镜像信息已在下拉右侧的徽标里，切换时不会推动下方列表
  }
  nodeToolbarNote(panel, text, kind);
}

let pluginRefreshTimer = null;

/** 「刷新插件列表」：丢掉候选缓存，重读 custom_nodes，再按需重新查找插件。 */
async function refreshPluginList() {
  const panel = ensurePanel();
  const button = panel.querySelector('[data-action="refresh-plugins"]');
  if (!button || button.classList.contains("is-busy")) return;
  button.classList.add("is-busy");
  button.disabled = true;
  button.textContent = "刷新中…";
  nodeToolbarNote(panel, "正在重新读取 custom_nodes 并丢弃插件候选缓存…");
  nodeCandidatesCache.clear();
  nodeCandidatesInFlight.clear();
  try {
    await loadInstalledPlugins({ force: true });
    if (lastResult) render(lastResult);
    button.classList.add("is-done");
    button.textContent = "已刷新";
    nodeToolbarNote(
      panel,
      `已重新读取插件目录：已安装 ${installedPlugins.count} 个${installedPlugins.disabled ? `，其中 ${installedPlugins.disabled} 个为 .disabled` : ""}；GitHub 候选缓存已清空（需要时点卡片里的「重新查找插件」立即重查）。`,
      "ok",
    );
    const summary = panel.querySelector(".fm-summary");
    if (summary) summary.textContent = `✓ 插件列表已刷新 · 已安装 ${installedPlugins.count} 个插件`;
  } catch (error) {
    button.textContent = "刷新失败，重试";
    nodeToolbarNote(panel, `刷新插件列表失败：${requestErrorText(error)}`, "warn");
  } finally {
    button.disabled = false;
    button.classList.remove("is-busy");
    window.clearTimeout(pluginRefreshTimer);
    pluginRefreshTimer = window.setTimeout(() => {
      button.classList.remove("is-done");
      button.textContent = "刷新插件列表";
      if (!button.classList.contains("is-busy")) syncNodeToolbar(panel);
    }, 1800);
  }
}


const nodeCandidatesCache = new Map();
const nodeCandidatesInFlight = new Map();

async function loadNodeCandidates(nodeType, packageId = "") {
  const key = `${nodeType}|${packageId || ""}`;
  if (nodeCandidatesCache.has(key)) return nodeCandidatesCache.get(key);
  if (nodeCandidatesInFlight.has(key)) return nodeCandidatesInFlight.get(key);
  const task = post("/findnodes/candidates", { node_type: nodeType, package_id: packageId })
    .then((data) => {
      const payload = {
        candidates: data.candidates || [],
        githubSearchUrl: data.github_search_url || "",
        packageId: data.package_id || packageId || "",
      };
      nodeCandidatesCache.set(key, payload);
      return payload;
    })
    .finally(() => nodeCandidatesInFlight.delete(key));
  nodeCandidatesInFlight.set(key, task);
  return task;
}

function findNodeCandidatesContainer(nodeType) {
  const containers = document.querySelectorAll("[data-node-candidates]");
  for (const container of containers) {
    if (container.dataset.nodeCandidates === nodeType) return container;
  }
  return null;
}

/** 扫描没带回候选（快速扫描）时，打开面板就自动按节点名补一次 GitHub 查找。 */
async function autoFillNodeCandidates(packages, knownCandidates) {
  const pending = (packages || []).filter((nodePackage) => {
    const nodeType = nodePackage.node_types?.[0] || "";
    if (!nodeType) return false;
    if ((knownCandidates?.[nodeType] || []).length) return false;
    return !nodeCandidatesCache.has(`${nodeType}|${nodePackage.known ? nodePackage.id : ""}`);
  }).slice(0, 6);
  for (const nodePackage of pending) {
    const nodeType = nodePackage.node_types?.[0] || "";
    const packageId = nodePackage.known ? nodePackage.id : "";
    try {
      const payload = await loadNodeCandidates(nodeType, packageId);
      const container = findNodeCandidatesContainer(nodeType);
      if (!container || !payload.candidates.length) continue;
      container.innerHTML = nodeCandidatesHtml(nodeType, payload.candidates, payload.githubSearchUrl, packageId);
    } catch (error) {
      console.debug("[ComfyUI_FindModels] 自动查找缺失节点仓库失败", nodeType, error);
    }
  }
}

// 摘要行那句常驻提示按当前页签换文案；「缺失节点安装」沿用原文案，不做改动。
const TAB_SUMMARY_HINTS = {
  models: "当前页面仅显示尚未找的模型",
  nodes: "当前页面仅显示尚未解决的依赖项",
  downloads: "当前页面仅显示下载任务",
  settings: "当前页面仅显示ComfyUI_FindModels设置",
};

// 只在摘要行还是「✓ + 提示语」时才换文案，避免把下载失败、进度异常这类真实消息冲掉
function syncSummaryHint(panel, tab) {
  const summary = panel.querySelector(".fm-summary");
  const hint = TAB_SUMMARY_HINTS[tab];
  if (!summary || !hint || !summary.querySelector(".fm-summary-ok")) return;
  summary.innerHTML = `<span class="fm-summary-ok">✓</span><span>${hint}</span>`;
}

const MARKET_PAGE_SIZE = 300;
const MARKET_NODE_LIMIT = 8;

const mkState = {
  items: [],
  total: 0,
  all: 0,
  hasMore: false,
  keyword: "",
  nodeSearch: true,
  hideInstalled: false,
  dataMode: false,
  sort: "title",
  order: "asc",
  loading: false,
  loaded: false,
  error: "",
  selected: new Set(),
  stamp: "",
  gitOk: true,
  message: "",
  bound: false,
  installs: new Map(),
  installTimer: 0,
  searchTimer: 0,
};

function mkShell(panel) {
  return panel.querySelector("[data-mk-shell]");
}

function mkSetStatus(panel, text, tone = "") {
  const node = panel.querySelector("[data-mk-status]");
  if (!node) return;
  node.textContent = text;
  node.classList.toggle("is-error", tone === "error");
  node.classList.toggle("is-busy", tone === "busy");
  node.classList.toggle("is-warn", tone === "warn");
}

function mkSetChip(panel, text, tone = "") {
  const chip = panel.querySelector("[data-mk-chip]");
  if (!chip) return;
  chip.textContent = text;
  chip.classList.toggle("is-busy", tone === "busy");
  chip.classList.toggle("is-warn", tone === "warn");
}

function mkRowTitle(item) {
  const parts = [item.title, item.repo ? `仓库：${item.repo}` : "", item.installable ? "" : "不是 GitHub 仓库，只能复制地址手动处理"];
  if (item.node_count) parts.push(`节点：${item.nodes.join("、")}${item.node_count > item.nodes.length ? " …" : ""}`);
  if (item.installed) parts.push("已安装");
  return parts.filter(Boolean).join("\n");
}

function mkRowHtml(item) {
  const installed = item.installed ? " is-installed" : "";
  const selected = mkState.selected.has(item.title) ? " is-selected" : "";
  const repo = item.repo ? `<em class="fm-mk-repo">${escapeHtml(item.repo)}</em>` : "";
  return `<div class="fm-mk-row${installed}${selected}" role="row" data-mk-row="${escapeHtml(item.title)}"
     aria-selected="${mkState.selected.has(item.title) ? "true" : "false"}"
     title="${escapeHtml(mkRowTitle(item))}">
     <span class="fm-mk-name"><span class="fm-mk-name-text">${escapeHtml(item.title)}</span>${item.installed ? '<em class="fm-mk-badge">已安装</em>' : ""}</span>
     <span class="fm-mk-author">${escapeHtml(item.author || "—")}</span>
     <span class="fm-mk-desc">${escapeHtml(item.description || "—")}${repo}</span>
   </div>`;
}

function mkSyncChrome(panel) {
  const shell = mkShell(panel);
  if (!shell) return;
  shell.classList.toggle("is-data-mode", mkState.dataMode);
  const caret = panel.querySelector("[data-mk-caret]");
  if (caret) caret.textContent = mkState.order === "desc" ? "▼" : "▲";
  panel.querySelectorAll("[data-mk-sort]").forEach((button) =>
    button.classList.toggle("is-active", button.dataset.mkSort === mkState.sort)
  );
  const install = panel.querySelector("[data-mk-install]");
  if (install) {
    const count = mkState.selected.size;
    install.disabled = count === 0 || mkState.installs.size > 0;
    install.textContent = count ? `安装选中插件（${count}）` : "安装选中插件";
  }
  const git = panel.querySelector("[data-mk-git]");
  const gitText = panel.querySelector("[data-mk-git-text]");
  if (git && gitText) {
    git.classList.toggle("is-bad", !mkState.gitOk);
    gitText.textContent = mkState.gitOk ? "Git加载成功（自带Git）" : "未找到 git，安装不可用";
  }
  if (!mkState.error && !mkState.installs.size) {
    const shown = mkState.items.length;
    const matched = mkState.total;
    const total = mkState.all || matched;
    // 有筛选条件时说「匹配」，否则说「已加载」：两种口径混着写，用户分不清是自己搜空了还是没读到索引
    const filtered = Boolean(mkState.keyword) || mkState.hideInstalled;
    const label = filtered
      ? `匹配 ${matched} / 共 ${total} 个插件`
      : `已加载 ${shown} / ${total} 个插件`;
    mkSetStatus(
      panel,
      mkState.message || (mkState.loaded
        ? `插件扫描完成 · ${label}${mkState.hasMore ? "，向下滚动继续加载" : ""}`
        : "插件扫描完成")
    );
  }
  if (mkState.loaded) {
    mkSetChip(panel, `${mkState.total || mkState.all} 个插件${mkState.stamp ? ` · 索引 ${mkState.stamp}` : ""}`);
  }
}

function mkRenderRows(panel, { reset = false } = {}) {
  const rows = panel.querySelector("[data-mk-rows]");
  if (!rows) return;
  if (reset) rows.scrollTop = 0;
  const html = mkState.items.map(mkRowHtml).join("");
  if (reset) rows.innerHTML = html;
  else rows.insertAdjacentHTML("beforeend", html);
  if (!mkState.items.length) {
    rows.innerHTML = `<div class="fm-mk-empty">${escapeHtml(mkState.message || "没有匹配的插件：换个关键词，或去掉「屏蔽已安装插件」")}</div>`;
  }
}

async function mkLoad(panel, { reset = true } = {}) {
  if (mkState.loading) return;
  mkState.loading = true;
  // 排序箭头、表头高亮都是同步翻的，不能拿它们当「数据到位」的信号；
  // 外壳上挂 is-loading，渲染完才摘掉，外部脚本与用户看到的是同一时刻的数据。
  mkShell(panel)?.classList.add("is-loading");
  const offset = reset ? 0 : mkState.items.length;
  if (reset) mkSetStatus(panel, "正在读取官方索引…", "busy");
  const params = new URLSearchParams({
    q: mkState.keyword,
    node_search: mkState.nodeSearch ? "1" : "0",
    hide_installed: mkState.hideInstalled ? "1" : "0",
    sort: mkState.sort,
    order: mkState.order,
    offset: String(offset),
    limit: String(MARKET_PAGE_SIZE),
  });
  try {
    const data = await get(`/findmodels/plugin-market?${params.toString()}`, { timeoutMs: 30000 });
    const items = Array.isArray(data.items) ? data.items : [];
    mkState.items = reset ? items : mkState.items.concat(items);
    mkState.total = Number(data.total) || 0;
    mkState.all = Number(data.all) || 0;
    mkState.hasMore = Boolean(data.has_more);
    mkState.stamp = String(data.stamp || "");
    mkState.gitOk = data.git_ok !== false;
    mkState.message = String(data.message || "");
    mkState.loaded = true;
    mkState.error = "";
    if (reset) mkState.selected.clear();
    mkRenderRows(panel, { reset });
    mkSyncChrome(panel);
  } catch (error) {
    // 前端随页面加载就生效、后端要重启才生效：只说「读取失败」会让人以为是索引问题
    mkState.error = error?.status === 404
      ? "后端还没有插件市场接口：重启 ComfyUI 让新后端生效"
      : requestErrorText(error);
    mkSetStatus(panel, mkState.error, "error");
    mkSetChip(panel, "索引读取失败", "warn");
  } finally {
    mkState.loading = false;
    mkShell(panel)?.classList.remove("is-loading");
  }
}

function mkToggleRow(panel, title) {
  if (!title) return;
  if (mkState.selected.has(title)) mkState.selected.delete(title);
  else mkState.selected.add(title);
  const row = panel.querySelector(`[data-mk-row="${CSS.escape(title)}"]`);
  if (row) {
    const active = mkState.selected.has(title);
    row.classList.toggle("is-selected", active);
    row.setAttribute("aria-selected", active ? "true" : "false");
  }
  mkSyncChrome(panel);
}

async function mkPollInstalls(panel) {
  if (!mkState.installs.size) return;
  try {
    const data = await get("/findnodes/install/jobs", { timeoutMs: 15000 });
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    // 后端 _run_install_job 的终态只有 completed / failed（INSTALL_FINISHED_STATUSES）；
    // 这里写成 done / error 时，装成功的任务永远算「还在跑」——状态栏卡在 100%、
    // installs 清不掉，install.disabled = count === 0 || installs.size > 0 恒为 true，
    // 选中行再多按钮也是死的，点下去浏览器连 click 都不派发。
    const seen = new Set(jobs.map((job) => String(job.id)));
    // 结束超过 30 分钟的任务会被 _purge_install_jobs 回收、ComfyUI 重启也会丢任务表；
    // 本地还留着这些 id 就永远等不到终态，必须按「服务端查不到 = 已结束」收尾。
    for (const id of Array.from(mkState.installs.keys())) {
      if (!seen.has(String(id))) mkState.installs.delete(id);
    }
    const mine = jobs.filter((job) => mkState.installs.has(job.id));
    const finished = mine.filter((job) => job.status === "completed" || job.status === "failed");
    const running = mine.filter((job) => job.status !== "completed" && job.status !== "failed");
    if (running.length) {
      const current = running[0];
      const percent = Math.round(Number(current.progress) || 0);
      mkSetStatus(panel, `正在安装 ${mkState.installs.get(current.id)} · ${percent}%`, "busy");
    }
    const failed = finished.filter((job) => job.status === "failed");
    // 结论要在 mkLoad 之后再写：mkLoad 收尾会用「插件扫描完成」覆盖状态栏
    const outcome = finished.length
      ? {
          text: String(finished[finished.length - 1].message || (failed.length ? "安装结束：有任务失败" : "安装完成")),
          tone: failed.length ? "error" : "",
        }
      : null;
    finished.forEach((job) => mkState.installs.delete(job.id));
    if (!mkState.installs.size) {
      window.clearTimeout(mkState.installTimer);
      mkState.installTimer = 0;
      mkSetStatus(panel, "安装任务已结束，正在刷新清单…", "busy");
      mkState.selected.clear();
      await mkLoad(panel, { reset: true });
      if (outcome) mkSetStatus(panel, outcome.text, outcome.tone);
      return;
    }
    mkState.installTimer = window.setTimeout(() => void mkPollInstalls(panel), 1500);
  } catch (error) {
    mkState.installTimer = window.setTimeout(() => void mkPollInstalls(panel), 2500);
  }
}

async function mkInstall(panel, targets) {
  const deps = panel.querySelector("[data-mk-deps]")?.checked !== false;
  const mirror = currentMirror().key;
  const started = [];
  const skipped = [];
  for (const item of targets) {
    if (!item.installable) {
      skipped.push(item.title);
      continue;
    }
    try {
      const response = await post(
        "/findnodes/install",
        { package_id: item.title, repo_url: item.reference, install_dependencies: deps, mirror },
        { timeoutMs: 60000 }
      );
      const job = response.job || {};
      if (job.id) {
        mkState.installs.set(job.id, item.title);
        started.push(item.title);
      }
    } catch (error) {
      skipped.push(`${item.title}（${requestErrorText(error)}）`);
    }
  }
  if (skipped.length) {
    mkSetStatus(panel, `已提交 ${started.length} 个；跳过 ${skipped.length} 个：${skipped.slice(0, 3).join("、")}`, "error");
  } else {
    mkSetStatus(panel, `已提交安装 ${started.length} 个插件…`, "busy");
  }
  mkSyncChrome(panel);
  if (mkState.installs.size && !mkState.installTimer) {
    mkState.installTimer = window.setTimeout(() => void mkPollInstalls(panel), 1200);
  }
}

function mkBind(panel) {
  if (mkState.bound) return;
  const shell = mkShell(panel);
  if (!shell) return;
  mkState.bound = true;

  let searchTimer = 0;
  panel.querySelector("[data-mk-search]")?.addEventListener("input", (event) => {
    const value = event.target.value;
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => {
      mkState.keyword = value.trim();
      void mkLoad(panel, { reset: true });
    }, 300);
  });

  panel.querySelector("[data-mk-mirror]")?.addEventListener("change", (event) => {
    setNodeMirror(event.target.value);
  });

  panel.querySelector("[data-mk-data-mode]")?.addEventListener("change", (event) => {
    mkState.dataMode = event.target.checked;
    mkSyncChrome(panel);
  });

  panel.querySelector("[data-mk-hide-installed]")?.addEventListener("change", (event) => {
    mkState.hideInstalled = event.target.checked;
    void mkLoad(panel, { reset: true });
  });

  panel.querySelector("[data-mk-node-search]")?.addEventListener("change", (event) => {
    mkState.nodeSearch = event.target.checked;
    void mkLoad(panel, { reset: true });
  });

  panel.querySelector("[data-mk-refresh]")?.addEventListener("click", () => {
    void mkLoad(panel, { reset: true });
  });

  panel.querySelectorAll("[data-mk-sort]").forEach((button) =>
    button.addEventListener("click", () => {
      const target = button.dataset.mkSort;
      if (mkState.sort === target) mkState.order = mkState.order === "asc" ? "desc" : "asc";
      else {
        mkState.sort = target;
        mkState.order = "asc";
      }
      mkSyncChrome(panel);
      void mkLoad(panel, { reset: true });
    })
  );

  panel.querySelector("[data-mk-rows]")?.addEventListener("click", (event) => {
    const row = event.target.closest("[data-mk-row]");
    if (!row) return;
    mkToggleRow(panel, row.dataset.mkRow);
  });

  panel.querySelector("[data-mk-rows]")?.addEventListener("scroll", (event) => {
    const box = event.currentTarget;
    if (!mkState.hasMore || mkState.loading) return;
    if (box.scrollTop + box.clientHeight < box.scrollHeight - 140) return;
    void mkLoad(panel, { reset: false });
  });

  const urlInput = panel.querySelector("[data-mk-url]");
  const linkButton = panel.querySelector("[data-mk-install-url]");
  const syncLink = () => {
    const value = String(urlInput?.value || "").trim();
    const valid = /^https:\/\/github\.com\/[^/\s]+\/[^/\s]+/i.test(value);
    if (linkButton) linkButton.disabled = !valid;
  };
  urlInput?.addEventListener("input", syncLink);
  linkButton?.addEventListener("click", () => {
    const value = String(urlInput?.value || "").trim().replace(/\.git$/i, "").replace(/\/+$/, "");
    if (!value) return;
    const title = value.split("/").slice(-2).join("/");
    void mkInstall(panel, [{ title, reference: value, installable: true }]);
    if (urlInput) urlInput.value = "";
    syncLink();
  });

  panel.querySelector("[data-mk-install]")?.addEventListener("click", () => {
    const targets = mkState.items.filter((item) => mkState.selected.has(item.title));
    if (!targets.length) return;
    void mkInstall(panel, targets);
  });
}

function setActiveTab(panel, tab) {
  activeTab = tab;
  panel.querySelectorAll("[data-tab]").forEach((button) =>
    button.classList.toggle("active", button.dataset.tab === tab)
  );
  panel.querySelectorAll("[data-tab-panel]").forEach((content) =>
    content.classList.toggle("active", content.dataset.tabPanel === tab)
  );
  panel.scrollTop = 0;
  syncSummaryHint(panel, tab);
  // 工作流清单只在真的打开「缺失节点」页签时才读盘：启动面板不做多余请求
  if (tab === "nodes") {
    wfSyncControls(panel);
    wfRenderAll(panel);
    if (!wfInstall.loaded && !wfInstall.loading && !wfInstall.error) void wfLoadWorkflows();
    // 插件节点更新清单同理：进页签才读 custom_nodes，读完缓存整轮会话
    puRender(panel);
    if (!puState.loaded && !puState.loading) void puLoad(panel, { force: true });
    // 官方插件市场：绑定一次，首次进入页签才读索引（6078 条，别在启动面板时就拉）
    mkBind(panel);
    if (!mkState.loaded && !mkState.loading) void mkLoad(panel, { reset: true });
  }
}

function installDependenciesEnabled(panel) {
  return panel.querySelector("[data-install-dependencies]")?.checked !== false;
}

async function waitForPropertiesPanel() {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const properties = document.querySelector("[data-testid='properties-panel']");
    if (properties) return properties;
    await new Promise((resolve) => window.setTimeout(resolve, 25));
  }
  return null;
}

async function openDockedPanel(panel) {
  if (nativeDockState && panel.classList.contains("native-docked")) return true;
  let properties = document.querySelector("[data-testid='properties-panel']");
  const wasOpen = Boolean(properties);
  let openedByUs = false;
  if (!properties) {
    const toggle = findPropertyPanelButton();
    if (toggle) {
      toggle.click();
      openedByUs = true;
      properties = await waitForPropertiesPanel();
    }
  }
  if (!properties?.parentElement) {
    panel.classList.remove("native-docked");
    panel.classList.add("open");
    return false;
  }
  const host = properties.parentElement;
  nativeDockState = {
    properties,
    host,
    openedByUs,
    wasOpen,
    previousDisplay: properties.style.display,
  };
  properties.style.display = "none";
  properties.setAttribute("aria-hidden", "true");
  host.appendChild(panel);
  panel.classList.add("native-docked", "open");
  return true;
}

function closeDockedPanel(panel) {
  panel.classList.remove("open", "native-docked");
  document.body.appendChild(panel);
  const state = nativeDockState;
  nativeDockState = null;
  if (!state) return;
  state.properties.style.display = state.previousDisplay;
  state.properties.removeAttribute("aria-hidden");
  if (state.openedByUs && !state.wasOpen) {
    window.requestAnimationFrame(() => findPropertyPanelButton()?.click());
  }
}

function enablePanelResize(panel) {
  const handle = panel.querySelector(".fm-resize-handle");
  if (!handle || handle.dataset.ready) return;
  handle.dataset.ready = "true";
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    const startX = event.clientX;
    const startWidth = panel.getBoundingClientRect().width;
    const move = (current) => {
      if (panel.classList.contains("native-docked")) return;
      const width = Math.max(420, Math.min(window.innerWidth - 24, startWidth + startX - current.clientX));
      panel.style.width = `${width}px`;
      localStorage.setItem("findmodels.panelWidth", String(width));
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
  });
}

function ensurePanel() {
  let panel = document.getElementById("find-models-panel");
  if (panel) return panel;
  panel = document.createElement("section");
  panel.id = "find-models-panel";
  panel.innerHTML = `
    <div class="fm-header">
      <div class="fm-resize-handle" title="拖动调整宽度"></div>
      <div class="fm-header-copy"><strong>查找缺失模型和节点</strong><span>当前工作流缺失依赖管理</span></div>
      <div class="fm-window-actions"><button data-action="scan" title="扫描当前工作流">↻</button><button data-action="close" title="关闭">×</button></div>
    </div>
    <div class="fm-scan-state"><span class="fm-scan-dot"></span><span data-scan-status>等待扫描当前工作流</span><button data-action="scan" title="重新扫描当前工作流：识别本地已下载（含嵌套子目录）的模型">重新扫描</button></div>
    <nav class="fm-tabs">
      <button data-tab="models"><span class="fm-tab-icon">缺</span><strong class="fm-tab-label">缺失模型</strong><b data-tab-count="models">0</b></button>
      <button data-tab="nodes"><span class="fm-tab-icon">节</span><strong class="fm-tab-label">缺失节点安装</strong><b data-tab-count="nodes">0</b></button>
      <button data-tab="downloads"><span class="fm-tab-icon">↓</span><strong class="fm-tab-label">下载任务</strong><b data-tab-count="downloads">0</b></button>
      <button data-tab="settings"><span class="fm-tab-icon">设</span><strong class="fm-tab-label">设置</strong></button>
    </nav>
    <div class="fm-summary" aria-live="polite">尚未扫描</div>
    <div class="fm-tab-panel" data-tab-panel="models">
      <div class="fm-section-toolbar"><div><strong>缺失模型 <em data-section-count="models">0</em></strong><span>仅显示尚未加载的模型，解决后立即移出</span></div><div><button class="fm-primary" data-action="adapt">⇧ 一键加载模型</button></div></div>
      <div class="fm-model-list"></div>
    </div>
    <div class="fm-tab-panel" data-tab-panel="nodes">
      <section class="fm-block" data-node-block>
        <header class="fm-block-head">
          <span class="fm-block-index" aria-hidden="true">1</span>
          <div class="fm-block-copy">
            <strong>缺失节点安装 <em data-section-count="nodes">0</em></strong>
            <span>仅显示当前工作流尚未安装的节点包，装完自动加载到当前页面</span>
          </div>
          <button class="fm-primary" data-action="install-missing-nodes">↓ 安装缺失节点</button>
        </header>
        <div class="fm-node-toolbar" data-node-toolbar>
          <label class="fm-node-toolbar-field">镜像
            <select data-node-mirror title="镜像只影响复制 / 打开仓库 / 克隆插件时使用的地址">
              ${NODE_REPO_MIRRORS.map((mirror) => `<option value="${escapeHtml(mirror.key)}" title="${escapeHtml(mirror.note || mirror.label)}">${escapeHtml(mirror.label)}</option>`).join("")}
            </select>
          </label>
          <span class="fm-node-mirror-state" data-node-mirror-state></span>
          <span class="fm-node-checks">
            <label class="fm-node-checkbox is-rescue"><input type="checkbox" data-node-rescue><span>救援模式</span></label>
            <label class="fm-node-checkbox"><input type="checkbox" data-node-hide-installed><span>屏蔽已安装插件</span></label>
          </span>
          <button class="fm-node-refresh" data-action="refresh-plugins">刷新插件列表</button>
        </div>
        <div class="fm-node-toolbar-note" data-node-toolbar-note hidden></div>
        <div class="fm-duplicate-banner" data-duplicate-banner hidden>
          <span class="fm-duplicate-banner-mark" aria-hidden="true">⚠</span>
          <strong data-duplicate-banner-text></strong>
          <button type="button" data-duplicate-banner-open>查看重复节点</button>
        </div>
        <div class="fm-node-install-options">
          <label><input data-install-dependencies type="checkbox" checked> 自动安装插件依赖 requirements.txt</label>
          <span class="fm-install-note">安装完成后自动加载到当前页面，不重启 ComfyUI</span>
          <div class="fm-node-progress-head" data-node-progress-head hidden>
            <strong data-node-progress-title></strong>
            <span data-node-progress-step></span>
          </div>
          <div class="fm-install-row">
            <div class="fm-install-field">
              <input data-custom-github type="url" placeholder="输入自定义 GitHub 插件仓库链接">
              <span class="fm-install-source" data-install-source hidden>
                <span class="fm-install-source-label">安装地址</span>
                <code data-install-source-value></code>
              </span>
            </div>
            <button data-action="install-custom-github">链接安装插件</button>
          </div>
        </div>
        <div class="fm-node-progress" data-node-progress hidden>
          <div class="fm-node-progress-bar">
            <div class="fm-node-progress-track" data-node-progress-track role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-label="插件安装进度">
              <i data-node-progress-fill></i>
            </div>
            <em class="fm-node-progress-percent" data-node-progress-percent>0%</em>
          </div>
          <div class="fm-node-progress-note" data-node-progress-note hidden></div>
        </div>
        <div class="fm-install-done" data-install-done hidden role="status" aria-live="polite">
          <span class="fm-install-done-mark" aria-hidden="true">✓</span>
          <div class="fm-install-done-copy">
            <strong>节点安装完成。</strong>
            <span data-install-done-detail></span>
          </div>
          <button type="button" data-install-done-close title="关闭这条提醒" aria-label="关闭提醒">×</button>
        </div>
        <div class="fm-node-list"></div>
      </section>
      <section class="fm-block fm-pu" data-pu data-block-collapse>
        <header class="fm-block-head">
          <span class="fm-block-index" aria-hidden="true">2</span>
          <div class="fm-block-copy">
            <strong>插件节点更新</strong>
            <span>扫描 custom_nodes 里的 Git 插件，检查远端更新、切换版本或卸载；「卸载」会把整个插件目录从磁盘上删掉（含 .git / 配置 / 缓存），不可恢复，只能重装</span>
          </div>
          <span class="fm-block-aside">
            <span class="fm-pu-chip" data-pu-chip>尚未扫描</span>
            <span class="fm-block-chevron" aria-hidden="true"></span>
          </span>
        </header>
        <div class="fm-pu-toolbar">
          <div class="fm-pu-search">
            <span class="fm-pu-search-label">搜索插件</span>
            <input type="search" data-pu-search placeholder="输入插件名 / 节点名" autocomplete="off"
                   title="按插件名、目录名、仓库名或节点名过滤">
          </div>
          <label class="fm-pu-engine" title="检查与更新时连接的源：官方直连，或走镜像加速">
            <span>搜索引擎</span>
            <select data-pu-mirror>
                ${NODE_REPO_MIRRORS.map((mirror) => `<option value="${escapeHtml(mirror.key)}" title="${escapeHtml(mirror.note || mirror.label)}">${escapeHtml(mirror.label)}</option>`).join("")}
            </select>
          </label>
          <label class="fm-pu-switch"><input type="checkbox" data-pu-data-mode><span>数据模式</span></label>
          <label class="fm-pu-switch" title="只留下「检查过、确认落后上游」的插件"><input type="checkbox" data-pu-only-updates><span>仅显示有更新</span></label>
          <div class="fm-pu-tools">
            <button type="button" data-pu-refresh>刷新插件列表</button>
            <button type="button" data-pu-plan>计划更新</button>
            <button type="button" data-pu-batch>批量选择更新</button>
            <button type="button" data-pu-check-current>检查当前插件</button>
            <button type="button" data-pu-check-all>检查全部更新</button>
          </div>
        </div>
        <div class="fm-pu-table" data-pu-table>
          <div class="fm-pu-table-head" data-pu-head>
            <span class="fm-pu-cell-check" data-pu-check-head><input type="checkbox" data-pu-check-all-rows title="全选可更新的插件" aria-label="全选可更新的插件"></span>
            <span class="fm-pu-head-name">插件名</span>
            <span class="fm-pu-head-url">网址</span>
            <span class="fm-pu-head-ver">版本ID</span>
            <span class="fm-pu-head-date">更新日期</span>
            <span class="fm-pu-head-state">状态</span>
          </div>
          <div class="fm-pu-rows" data-pu-rows></div>
        </div>
        <div class="fm-pu-ops">
          <strong class="fm-pu-ops-title">插件操作</strong>
          <div class="fm-pu-ops-row">
            <label class="fm-pu-switch"><input type="checkbox" data-pu-deps checked><span>自动安装依赖requirements.txt</span></label>
            <label class="fm-pu-switch" title="本地改动与上游撞车时，先 git stash 暂存改动再快进，插件能到最新；改动可在该插件目录用 git stash pop 取回"><input type="checkbox" data-pu-preserve checked><span>自动 stash 保留本地改动</span></label>
            <label class="fm-pu-field"><span>选择插件</span><select data-pu-select></select></label>
            <div class="fm-pu-buttons">
              <button type="button" class="fm-pu-danger" data-pu-uninstall>卸载</button>
              <button type="button" data-pu-switch>切换版本</button>
              <button type="button" class="fm-primary" data-pu-update>更新</button>
            </div>
          </div>
        </div>
        <div class="fm-pu-progress" data-pu-progress hidden>
          <div class="fm-pu-progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-label="插件更新进度">
            <i data-pu-progress-fill></i>
          </div>
          <em class="fm-pu-progress-percent" data-pu-progress-percent>0%</em>
        </div>
        <div class="fm-pu-statusbar">
          <span class="fm-pu-status" data-pu-status>插件扫描完成</span>
          <span class="fm-pu-git" data-pu-git></span>
        </div>
      </section>
      <section class="fm-block fm-mk" data-mk aria-label="官方插件市场" data-block-collapse>
        <header class="fm-block-head">
          <span class="fm-block-index" aria-hidden="true">3</span>
          <div class="fm-block-copy">
            <strong>官方插件市场</strong>
            <span>ComfyUI-Manager 官方索引里的全部插件：按插件名 / 作者 / 简介检索，勾选后直接装进 custom_nodes</span>
          </div>
          <span class="fm-block-aside">
            <span class="fm-mk-chip" data-mk-chip>尚未读取索引</span>
            <span class="fm-block-chevron" aria-hidden="true"></span>
          </span>
        </header>
        <div class="fm-mk-shell" data-mk-shell>
          <div class="fm-mk-toolbar">
            <span class="fm-mk-label">搜索插件:</span>
            <input class="fm-mk-search" type="search" data-mk-search placeholder="输入插件名 / 节点名" autocomplete="off"
                   title="插件名、作者、简介、仓库名，勾选「增加节点名称搜索」后连节点类名一起搜">
            <span class="fm-mk-label">镜像:</span>
            <select class="fm-mk-mirror" data-mk-mirror>
                ${NODE_REPO_MIRRORS.map((mirror) => `<option value="${escapeHtml(mirror.key)}" title="${escapeHtml(mirror.note || mirror.label)}">${escapeHtml(mirror.label)}</option>`).join("")}
            </select>
            <label class="fm-mk-pill" title="在简介后面补上 owner/repo，方便核对装的是哪一个仓库">
              <input type="checkbox" data-mk-data-mode>
              <em class="fm-mk-pill-box" aria-hidden="true"></em>
              <svg class="fm-mk-pill-icon" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round">
                <path d="M8 1.8 13.1 3.7v4.1c0 2.9-2 5.5-5.1 6.4-3.1-.9-5.1-3.5-5.1-6.4V3.7L8 1.8Z"></path>
                <path d="m5.8 7.9 1.6 1.6 3-3.2"></path>
              </svg>
              <span>数据模式</span>
            </label>
            <label class="fm-mk-toggle" title="已经装到 custom_nodes 的插件不再列出来">
              <input type="checkbox" data-mk-hide-installed><span>屏蔽已安装插件</span>
            </label>
            <button type="button" class="fm-mk-refresh" data-mk-refresh>刷新插件列表</button>
          </div>
          <div class="fm-mk-table">
            <div class="fm-mk-head" role="row">
              <button type="button" class="fm-mk-sort is-active" data-mk-sort="title">插件名<em data-mk-caret>▲</em></button>
              <button type="button" class="fm-mk-sort" data-mk-sort="author">作者</button>
              <span class="fm-mk-head-desc">简介</span>
            </div>
            <div class="fm-mk-rows" data-mk-rows role="rowgroup"></div>
          </div>
          <div class="fm-mk-actions">
            <label class="fm-mk-toggle"><input type="checkbox" data-mk-deps checked><span>自动安装插件依赖requirements.txt</span></label>
            <label class="fm-mk-toggle"><input type="checkbox" data-mk-node-search checked><span>增加节点名称搜索</span></label>
            <input class="fm-mk-url" type="text" data-mk-url placeholder="输入自定义GitHub链接安装插件" spellcheck="false" autocomplete="off">
            <button type="button" class="fm-mk-link" data-mk-install-url disabled>链接安装插件</button>
            <button type="button" class="fm-mk-primary" data-mk-install disabled>安装选中插件</button>
          </div>
          <div class="fm-mk-statusbar">
            <span class="fm-mk-status" data-mk-status>插件扫描完成</span>
            <span class="fm-mk-git" data-mk-git><i aria-hidden="true"></i><span data-mk-git-text>Git 检测中…</span></span>
          </div>
        </div>
      </section>
      <section class="fm-wf fm-block" data-wf data-block-collapse>
        <header class="fm-wf-head fm-block-head">
          <span class="fm-block-index" aria-hidden="true">4</span>
          <div class="fm-wf-head-copy fm-block-copy">
            <strong>工作流识别安装</strong>
            <span>选一个已保存的工作流文件，识别它缺失的插件并批量安装；不读也不动当前画布</span>
          </div>
          <span class="fm-block-aside">
            <span class="fm-wf-chip" data-wf-chip>未选择工作流</span>
            <span class="fm-block-chevron" aria-hidden="true"></span>
          </span>
        </header>
        <div class="fm-wf-grid">
          <div class="fm-wf-pane">
            <div class="fm-wf-pane-head"><strong>可用工作流列表</strong><em data-wf-workflow-count>0</em></div>
            <input class="fm-wf-search" type="search" data-wf-workflow-search placeholder="搜索：" autocomplete="off">
            <div class="fm-wf-scroll" data-wf-workflow-list></div>
            <button type="button" class="fm-wf-open" data-wf-open>打开其他工作流</button>
          </div>
          <div class="fm-wf-pane">
            <div class="fm-wf-pane-head"><strong>可用插件列表</strong><em data-wf-plugin-count>0</em></div>
            <input class="fm-wf-search" type="search" data-wf-plugin-search placeholder="搜索：" autocomplete="off">
            <div class="fm-wf-scroll" data-wf-plugin-list></div>
            <p class="fm-wf-hint" data-wf-plugin-hint>本机 custom_nodes 里的插件。先点右侧缺失项，再点插件，即可标记「由该插件提供」。</p>
          </div>
          <div class="fm-wf-pane fm-wf-pane-missing">
            <div class="fm-wf-pane-head">
              <strong>缺失插件安装列表</strong>
              <button type="button" class="fm-wf-refresh" data-wf-refresh>刷新插件列表</button>
            </div>
            <label class="fm-wf-rescue"><input type="checkbox" data-wf-rescue><span>救援模式</span></label>
            <div class="fm-wf-table">
              <div class="fm-wf-table-head"><span>勾选安装</span><span>插件名</span><span>状态</span></div>
              <div class="fm-wf-rows" data-wf-missing></div>
            </div>
          </div>
        </div>
        <footer class="fm-wf-foot">
          <label class="fm-wf-check"><input type="checkbox" data-wf-deps checked><span>自动安装插件依赖 requirements.txt</span></label>
          <label class="fm-wf-mirror"><span>依赖镜像源</span>
            <select data-wf-mirror title="只影响这个模块里批量安装时克隆插件的地址">
              ${NODE_REPO_MIRRORS.map((mirror) => `<option value="${escapeHtml(mirror.key)}" title="${escapeHtml(mirror.note || mirror.label)}">${escapeHtml(mirror.label)}</option>`).join("")}
            </select>
          </label>
          <span class="fm-wf-status" data-wf-status></span>
          <button type="button" class="fm-primary" data-wf-install disabled>一键安装缺失插件</button>
        </footer>
      </section>
    </div>
    <div class="fm-tab-panel" data-tab-panel="downloads">
      <div class="fm-section-toolbar"><div><strong>下载任务 <em data-section-count="downloads">0</em></strong><span>模型下载与节点安装任务统一显示</span></div><div><button data-action="refresh-downloads">↻ 刷新任务</button></div></div>
      <div class="fm-downloads"></div>
    </div>
    <div class="fm-tab-panel" data-tab-panel="settings">
      <div class="fm-section-toolbar"><div><strong>设置</strong><span>配置外部模型库与夸克网盘下载能力</span></div></div>
      <div class="fm-settings-card fm-folder-block">
        <div class="fm-folder-switch" role="tablist" aria-label="模型目录来源">
          <button type="button" class="fm-folder-entry is-active" role="tab" aria-selected="true" aria-controls="fm-folder-panel-external" data-folder-entry="external">
            <span class="fm-folder-entry-no">1</span>
            <span class="fm-folder-entry-body"><strong>外部模型库</strong><em data-folder-entry-note="external">读取中…</em></span>
          </button>
          <button type="button" class="fm-folder-entry" role="tab" aria-selected="false" aria-controls="fm-folder-panel-local" data-folder-entry="local">
            <span class="fm-folder-entry-no">2</span>
            <span class="fm-folder-entry-body"><strong>本地扫描目录</strong><em data-folder-entry-note="local">读取中…</em></span>
          </button>
        </div>
        <section class="fm-folder-panel is-active" id="fm-folder-panel-external" data-folder-panel="external" role="tabpanel">
          <p class="fm-folder-desc">可添加多个本机目录；扫描时逐个递归遍历（含嵌套子文件夹），只精确匹配当前工作流缺失的模型文件名。</p>
          <div class="fm-folder-list" data-external-folders></div>
          <div class="fm-folder-actions">
            <button data-action="add-external-folder">+ 添加文件夹</button>
            <span class="fm-folder-status" data-external-folder-status hidden></span>
          </div>
        </section>
        <section class="fm-folder-panel" id="fm-folder-panel-local" data-folder-panel="local" role="tabpanel">
          <p class="fm-folder-desc">「重新扫描」会验证这些目录下的模型：文件名完全一致、位于引用节点的模型目录内（允许嵌套子目录）且魔数校验通过，才会从缺失列表排除；无法确认时保持缺失状态。可添加多个目录。</p>
          <div class="fm-folder-list" data-local-roots></div>
          <div class="fm-folder-actions">
            <button data-action="add-local-root">+ 添加文件夹</button>
            <button data-action="run-local-scan">↻ 重新扫描</button>
            <span class="fm-folder-status" data-local-roots-status hidden></span>
          </div>
          <div class="fm-local-scan" data-local-scan aria-live="polite" aria-busy="false" hidden></div>
        </section>
      </div>
    </div>`;
  document.body.appendChild(panel);
  const savedWidth = Number(localStorage.getItem("findmodels.panelWidth"));
  if (Number.isFinite(savedWidth) && savedWidth >= 420) panel.style.width = `${savedWidth}px`;
  enablePanelResize(panel);
  panel.querySelector('[data-tab-panel="settings"]')?.insertAdjacentHTML("beforeend", `
    <div class="fm-settings-card fm-quark-block">
      <div class="fm-quark-block-head">
        <strong>夸克网盘</strong>
        <span class="fm-quark-block-sub">登录 Cookie · 模型库链接</span>
      </div>
      <span>复制缺失模型名后，自动到下面的模型库按「完全同名」查找，并经官方夸克 PC 客户端下载。索引建成后查询毫秒级，首次建索引约 40 秒；公开分享的大文件需要有效登录 Cookie。</span>

      <section class="fm-quark-auth" data-quark-auth>
        <div class="fm-quark-auth-head">
          <strong><b class="fm-quark-step-no">1</b>登录 Cookie</strong>
          <span class="fm-quark-auth-scope" data-quark-auth-scope>本机默认身份</span>
        </div>
        <div class="fm-quark-auth-card err" data-quark-auth-card>
          <div class="fm-quark-auth-card-head">
            <span class="fm-quark-auth-dot"></span>
            <strong data-quark-auth-title>未配置</strong>
            <span class="fm-quark-auth-badge" data-quark-auth-badge>未填写</span>
          </div>
          <p class="fm-quark-auth-detail" data-quark-auth-detail>尚未填写 Cookie：解析分享、转存和下载大文件都需要有效登录态。</p>
          <p class="fm-quark-auth-meta" data-quark-auth-meta hidden></p>
          <div class="fm-quark-auth-actions">
            <button data-action="verify-quark-cookie">重新校验</button>
            <button data-action="clear-quark-cookie">清除这份 Cookie</button>
          </div>
        </div>
        <button class="fm-quark-get" data-action="open-quark-login">↗ 打开夸克网盘，并定位要复制的 Cookie</button>
        <p class="fm-quark-auth-note">点上面按钮会打开 pan.quark.cn，同时本页自动滚到「要复制的片段」并高亮。Cookie 会加密保存在本机（<span data-quark-auth-alg>AES-256-GCM</span>，密钥由系统保护），每位访问者各存一份，接口与日志都不返回原文。</p>

        <section class="fm-quark-guide" data-quark-guide hidden>
          <div class="fm-quark-guide-head">
            <strong>Cookie 抓取向导</strong>
            <button class="fm-quark-linkbtn" data-action="close-quark-guide">收起</button>
          </div>
          <ol class="fm-quark-guide-steps">
            <li><b>方法 A · 一次复制整串（推荐）</b><p>在夸克网盘页面按 <code>F12</code> → <code>Network</code>，过滤框输入 <code>drive-pc.quark.cn</code>，点任意一条请求 → <code>Headers</code> → <code>Request Headers</code>，复制 <code>Cookie:</code> 后面的整串。</p></li>
            <li><b>方法 B · 只抄关键两条</b><p><code>F12</code> → <code>Application</code> → <code>Cookies</code> → <code>https://pan.quark.cn</code>，过滤框粘贴下面复制的搜索词，找到 <code>__pus</code> 复制它的 Value；再对 <code>__puus</code> 做一次。</p></li>
            <li><b>粘到下面输入框</b><p>整串、表格多行、<code>name: value</code> 都能识别；点「一键整理」会规整成标准 Cookie 串。</p></li>
          </ol>
          <div class="fm-quark-target" data-quark-target>
            <div class="fm-quark-target-head">
              <span>要复制的片段</span>
              <button class="fm-quark-linkbtn" data-action="copy-quark-search">复制搜索词 __pus</button>
            </div>
            <p class="fm-quark-target-sample"><mark>__pus</mark>=…; <mark>__puus</mark>=…; __kp=…; __uid=…</p>
            <div class="fm-quark-target-chips">
              <code class="is-key">__pus</code><code class="is-key">__puus</code><code>__kp</code><code>__kps</code><code>__ktd</code><code>__uid</code>
            </div>
            <p class="fm-quark-target-note">高亮的 <code>__pus</code> / <code>__puus</code> 是登录态关键字段；只抄这两条通常也能通过校验，但缺少设备字段更容易掉线，整串复制最稳。</p>
          </div>
        </section>

        <div class="fm-quark-input">
          <textarea data-quark-cookie rows="3" spellcheck="false" autocomplete="off" placeholder="在这里粘贴 Cookie：整串、DevTools 表格多行、或 name: value 都行"></textarea>
          <div class="fm-quark-parse" data-quark-parse>等待粘贴…</div>
          <div class="fm-quark-input-actions">
            <button data-action="normalize-quark-cookie">一键整理</button>
            <button data-action="copy-quark-cookie">复制整理结果</button>
            <button class="fm-primary" data-action="save-quark-cookie">保存并校验</button>
          </div>
        </div>
        <p class="fm-quark-auth-feedback" data-quark-auth-feedback hidden></p>
      </section>

      <section class="fm-quark-libs" data-quark-libs>
        <button type="button" class="fm-quark-auth-head fm-quark-libs-head" data-quark-libs-toggle
                aria-expanded="true" aria-controls="fm-quark-libs-body" title="收起模型库链接列表">
          <strong><b class="fm-quark-step-no">2</b>模型库链接</strong>
          <span class="fm-quark-libs-meta">
            <span class="fm-quark-auth-scope" data-quark-count>读取中…</span>
            <span class="fm-quark-libs-chevron" aria-hidden="true"></span>
          </span>
        </button>
        <div class="fm-quark-libs-body" data-quark-libs-body id="fm-quark-libs-body">
          <div class="fm-quark-libraries" data-quark-libraries><span>正在读取分享库…</span></div>
          <p class="fm-quark-lib-check" data-quark-lib-check hidden></p>
          <div class="fm-quark-lib-add">
            <input data-quark-lib-url type="url" spellcheck="false" autocomplete="off" placeholder="https://pan.quark.cn/s/xxxxxxxx">
            <input data-quark-lib-name type="text" autocomplete="off" placeholder="备注名（可选）">
          </div>
          <div class="fm-quark-input-actions">
            <button class="fm-primary" data-action="add-quark-library">添加链接</button>
            <button data-action="check-quark-libraries">检测全部链接</button>
            <button data-action="reset-quark-libraries" title="清空本机保存的模型库列表（不会删除网盘里的文件）">清空列表</button>
          </div>
          <p class="fm-quark-lib-feedback" data-quark-lib-feedback hidden></p>
        </div>
      </section>
      <div class="fm-quark-index">
        <span data-quark-index-status>模型库索引状态读取中…</span>
        <button data-action="refresh-quark-index">重建索引</button>
      </div>
      <div class="fm-quark-index">
        <span data-quark-client-status>夸克未运行时下载会自动启动它；已在运行但不可下载时，需先从托盘退出夸克</span>
        <button data-action="restart-quark-client" title="以可下载的方式启动夸克客户端；夸克正在运行时先请求它退出（不会强制结束）">以可下载方式启动夸克</button>
      </div>
    </div>`);
  panel.querySelector('[data-action="restart-quark-client"]')?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const status = panel.querySelector("[data-quark-client-status]");
    button.disabled = true;
    button.textContent = "处理中…";
    if (status) status.textContent = "正在检查夸克客户端状态（约 1 分钟）…";
    try {
      const result = await post("/findmodels/quark-client/restart", {}, { timeoutMs: null });
      if (status) status.textContent = `✓ ${result.reason || "夸克客户端已就绪"}（版本 ${result.version || "未知"}），可以开始下载`;
    } catch (error) {
      if (status) status.textContent = `✗ ${requestErrorText(error)}`;
    } finally {
      button.disabled = false;
      button.textContent = "以可下载方式启动夸克";
    }
  });
  panel.querySelector('[data-action="refresh-quark-index"]')?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const status = panel.querySelector("[data-quark-index-status]");
    button.disabled = true;
    if (status) status.textContent = "正在重建夸克模型库索引（约 40 秒）…";
    try {
      const result = await post("/findmodels/quark-index/refresh", {}, { timeoutMs: null });
      if (status) status.textContent = describeQuarkIndex(result);
    } catch (error) {
      if (status) status.textContent = `重建索引失败：${requestErrorText(error)}`;
    } finally {
      button.disabled = false;
    }
  });
  get("/findmodels/quark-index").then((result) => {
    const status = panel.querySelector("[data-quark-index-status]");
    if (status) status.textContent = describeQuarkIndex(result);
  }).catch(() => {});
  let quarkAuthState = null;
  const setAuthFeedback = (kind, text) => {
    const box = panel.querySelector("[data-quark-auth-feedback]");
    if (!box) return;
    if (!kind) {
      box.hidden = true;
      box.textContent = "";
      box.className = "fm-quark-auth-feedback";
      return;
    }
    box.hidden = false;
    box.className = `fm-quark-auth-feedback ${kind}`;
    box.textContent = text;
  };
  const formatAuthTime = (value) => {
    const stamp = Number(value) || 0;
    if (!stamp) return "尚未校验";
    const age = Math.max(0, Date.now() / 1000 - stamp);
    if (age < 60) return "刚刚";
    if (age < 3600) return `${Math.max(1, Math.round(age / 60))} 分钟前`;
    if (age < 86400) return `${Math.round(age / 3600)} 小时前`;
    return new Date(stamp * 1000).toLocaleDateString("zh-CN");
  };
  /**
   * 登录态只有两种颜色：校验通过 = 绿，其余（未填写 / 失效 / 校验不可达 / 无法解密）一律红。
   * 红色卡片里用文案区分具体原因，避免用户对着“红”却不知道下一步做什么。
   */
  const renderQuarkAuth = (state) => {
    if (!state) return;
    quarkAuthState = state;
    const card = panel.querySelector("[data-quark-auth-card]");
    if (!card) return;
    const configured = Boolean(state.configured);
    const readable = state.readable !== false;
    const valid = state.valid;
    let kind = "err";
    let title = "未配置";
    let badge = "未填写";
    let detail = "尚未填写 Cookie：解析分享、转存和下载大文件都需要有效登录态。点上方按钮打开夸克网盘登录后获取。";
    if (configured && !readable) {
      title = "已保存，但无法解密";
      badge = "校验失败";
      detail = `本机密钥缺失或文件被改动，这份 Cookie 已不可用：${state.reason || "解密失败"}。请重新填写并保存。`;
    } else if (configured && valid === true) {
      kind = "ok";
      title = "校验通过";
      badge = "有效";
      const member = state.member_type && state.member_type !== "NORMAL" ? state.member_type : "普通会员";
      detail = `已登录${state.nickname ? `：${state.nickname}` : ""} · ${member}。分享解析与客户端下载均可用。`;
    } else if (configured && valid === false) {
      title = "Cookie 已失效";
      badge = "校验失败";
      detail = `夸克服务器明确拒绝了这份 Cookie：${state.reason || "登录态过期"}。请重新获取后保存。`;
    } else if (configured) {
      title = "尚未通过校验";
      badge = "校验未通过";
      detail = `已保存，但还没拿到有效结果：${state.reason || "校验接口不可达或尚未校验"}。点“重新校验”重试；持续失败请重新获取 Cookie。`;
    }
    card.className = `fm-quark-auth-card ${kind}`;
    panel.querySelector("[data-quark-auth-title]").textContent = title;
    panel.querySelector("[data-quark-auth-badge]").textContent = badge;
    panel.querySelector("[data-quark-auth-detail]").textContent = detail;
    panel.querySelector("[data-quark-auth-scope]").textContent =
      state.isolated ? "当前访问者专用（已隔离）" : "本机默认身份";
    if (state.encryption) {
      panel.querySelector("[data-quark-auth-alg]").textContent = String(state.encryption).split(" · ")[0];
    }
    const meta = [];
    if (state.fingerprint) meta.push(`指纹 ${state.fingerprint}`);
    if (state.updated_at) meta.push(`更新于 ${formatAuthTime(state.updated_at)}`);
    meta.push(`最近校验：${formatAuthTime(state.checked_at)}`);
    const metaBox = panel.querySelector("[data-quark-auth-meta]");
    metaBox.hidden = false;
    metaBox.textContent = meta.join(" · ");
    const verifyButton = panel.querySelector('[data-action="verify-quark-cookie"]');
    const clearButton = panel.querySelector('[data-action="clear-quark-cookie"]');
    if (verifyButton) verifyButton.disabled = !configured || !readable;
    if (clearButton) clearButton.disabled = !configured;
  };
  const authFailureText = (result) => {
    if (result.valid === false) return `校验未通过：${result.reason || "夸克服务器拒绝了这份 Cookie"}`;
    return `校验未通过：无法连接夸克校验接口（${result.reason || "网络异常"}）。可稍后点“重新校验”，或重新获取 Cookie。`;
  };
  const QUARK_KEY_FIELDS = ["__pus", "__puus"];
  /**
   * 把用户从各处粘来的内容解析成 [[name, value], ...]：
   *  - 标准 Cookie 串：a=1; b=2
   *  - DevTools 表格里多选复制出来的 TSV：name \t value \t domain ...
   *  - 每行一条：name=value / name: value
   *  - 带 "Cookie:" 前缀的请求头
   */
  const parseCookiePairs = (text) => {
    const raw = String(text || "").replace(/^\s*cookie\s*[:：]/i, "").trim();
    if (!raw) return [];
    const pairs = [];
    const push = (name, value) => {
      const key = String(name || "").trim().replace(/^[-*•\d.\s]+/, "");
      const val = String(value ?? "").trim().replace(/^["']|["']$/g, "");
      if (!key || !/^[A-Za-z0-9_.\-]+$/.test(key) || !val) return;
      pairs.push([key, val]);
    };
    const lines = raw.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    if (lines.some((line) => line.includes("\t"))) {
      for (const line of lines) {
        const cells = line.split("\t");
        if (cells.length >= 2) {
          push(cells[0], cells[1]);
        } else if (cells[0].includes("=")) {
          const at = cells[0].indexOf("=");
          push(cells[0].slice(0, at), cells[0].slice(at + 1));
        }
      }
    } else if (lines.length > 1 && !lines.some((line) => line.includes(";"))) {
      for (const line of lines) {
        const marks = [line.indexOf("="), line.indexOf(":")].filter((index) => index > 0);
        const at = marks.length ? Math.min(...marks) : -1;
        if (at > 0) push(line.slice(0, at), line.slice(at + 1));
      }
    }
    if (!pairs.length) {
      for (const chunk of raw.replace(/\r?\n/g, ";").split(";")) {
        const at = chunk.indexOf("=");
        if (at > 0) push(chunk.slice(0, at), chunk.slice(at + 1));
      }
    }
    const merged = new Map();
    for (const [name, value] of pairs) merged.set(name, value);  // 同名以后出现的为准
    return [...merged.entries()];
  };
  const cookieInput = () => panel.querySelector("[data-quark-cookie]");
  const normalizedCookieText = (pairs) => pairs.map(([name, value]) => `${name}=${value}`).join("; ");
  const emptyQuarkCookie = () => !String(cookieInput()?.value || "").trim();
  /**
   * 输入框实时解读：让用户马上知道粘进来的内容能不能用、缺什么，
   * 而不是点了保存才被一句“格式不对”打回来。
   */
  const renderCookieParse = () => {
    const box = panel.querySelector("[data-quark-parse]");
    if (!box) return [];
    const pairs = parseCookiePairs(cookieInput()?.value);
    const names = new Set(pairs.map(([name]) => name));
    const missing = QUARK_KEY_FIELDS.filter((name) => !names.has(name));
    const saveButton = panel.querySelector('[data-action="save-quark-cookie"]');
    const copyButton = panel.querySelector('[data-action="copy-quark-cookie"]');
    const normalizeButton = panel.querySelector('[data-action="normalize-quark-cookie"]');
    if (saveButton) saveButton.disabled = !pairs.length;
    if (copyButton) copyButton.disabled = !pairs.length;
    if (normalizeButton) normalizeButton.disabled = !pairs.length;
    if (!pairs.length) {
      box.className = "fm-quark-parse";
      box.innerHTML = emptyQuarkCookie()
        ? "等待粘贴…"
        : "没识别到 name=value：请确认复制的是 Cookie，而不是密码或分享链接。";
      return pairs;
    }
    const chips = pairs.slice(0, 12)
      .map(([name]) => `<code class="${QUARK_KEY_FIELDS.includes(name) ? "is-key" : ""}">${escapeHtml(name)}</code>`)
      .join("");
    const more = pairs.length > 12 ? `<code>+${pairs.length - 12}</code>` : "";
    const missingHtml = missing.map((name) => `<mark>${escapeHtml(name)}</mark>`).join(" ");
    box.className = `fm-quark-parse ${missing.length ? "warn" : "ok"}`;
    box.innerHTML = `<div class="fm-quark-parse-line">识别到 <b>${pairs.length}</b> 项${missing.length ? `，缺少关键字段 ${missingHtml}` : "，关键字段齐全"}</div><div class="fm-quark-parse-chips">${chips}${more}</div>`;
    return pairs;
  };
  const flashQuarkTarget = () => {
    const target = panel.querySelector("[data-quark-target]");
    if (!target) return;
    target.classList.remove("is-active");
    void target.offsetWidth;  // 强制重排：连续点击也能重放高亮动画
    target.classList.add("is-active");
    setTimeout(() => target.classList.remove("is-active"), 2600);
  };
  const scrollToQuarkTarget = () => {
    const target = panel.querySelector("[data-quark-target]");
    if (!target) return;
    try {
      target.scrollIntoView({ behavior: "smooth", block: "center" });
    } catch {
      target.scrollIntoView();
    }
    flashQuarkTarget();
  };
  const setQuarkGuide = (open, { scroll = false } = {}) => {
    const guide = panel.querySelector("[data-quark-guide]");
    if (!guide) return;
    guide.hidden = !open;
    if (!open) return;
    // 展开后元素高度变了，等一帧再滚，否则滚到的是旧位置
    requestAnimationFrame(() => {
      if (scroll) scrollToQuarkTarget();
    });
  };
  const setLibFeedback = (kind, text) => {
    const box = panel.querySelector("[data-quark-lib-feedback]");
    if (!box) return;
    if (!kind) {
      box.hidden = true;
      box.textContent = "";
      box.className = "fm-quark-lib-feedback";
      return;
    }
    box.hidden = false;
    box.className = `fm-quark-lib-feedback ${kind}`;
    box.textContent = text;
  };
  // 单一判定，禁止各处再写自己的 filter：
  // 「需要提取码」既可能是还没填，也可能是填了但被夸克拒绝；两者都由后端
  // needs_passcode 标记，本地 verified 只负责再细分。行状态、告警条、检测反馈
  // 三处必须共用这一套判定，否则会出现「行上绿字、下面红色」的自相矛盾界面。
  const libNeedsPwdOf = (library) =>
    library?.needs_passcode === true || /提取码|passcode|pwd/i.test(String(library?.reason || ""));
  const libFailedOf = (library) => library?.reachable === false && !libNeedsPwdOf(library);
  // 自动检测结论：每个运行期启动后由后端检测一次（带码的库会顺带联网校验提取码），
  // 这里只负责把结论讲清楚
  const renderLibraryCheckLine = (result, libraries) => {
    const line = panel.querySelector("[data-quark-lib-check]");
    if (!line) return;
    const check = result?.link_check || {};
    if (!libraries.length) {
      line.hidden = true;
      line.textContent = "";
      return;
    }
    const failed = libraries.filter(libFailedOf);
    // 需要提取码：没填码的等用户操作，填了但没通过的要明确说“码不对”
    const waitingPwd = libraries.filter(libNeedsPwdOf);
    const pwdMissing = waitingPwd.filter((library) => pwdStateOf(library.share_id).kind === "none");
    const pwdRejected = libraries.filter((library) => pwdStateOf(library.share_id).kind === "invalid");
    const pwdVerified = libraries.filter((library) => pwdStateOf(library.share_id).verified === true);
    const pwdUnverified = libraries.filter((library) => {
      const state = pwdStateOf(library.share_id);
      return state.kind === "set" && state.verified !== true;
    });
    const pending = libraries.filter((library) => typeof library.reachable !== "boolean");
    const when = checkAgeText(check.at);
    // 不管是启动时自动检测还是手动点「检测全部链接」，结论行统一说“最近一次检测”，
    // 顶部每行状态（链接正常 / 链接失败）就是这批结论的直接反映。
    const sourceText = "最近一次检测";
    let kind = "ok";
    let text = "";
    if (check.running) {
      kind = "idle";
      text = "正在自动检测模型库链接…";
    } else if (!Number(check.at) || !(check.results || []).length) {
      // 有库但还没有对应这批链接的检测结论（例如上次检测时列表是空的）
      kind = "idle";
      text = "还没有这批链接的检测记录：点「检测全部链接」立即核对，之后每次启动都会自动检测并校验提取码。";
    } else if (failed.length) {
      kind = "err";
      text = `${sourceText}：${libraries.length} 个链接中 ${failed.length} 个不可访问（${failed.map((item) => item.name).join("、")}）${when ? ` · ${when}` : ""}`;
    } else if (pwdRejected.length) {
      kind = "err";
      text = `${sourceText}：${pwdRejected.length} 个提取码未通过夸克校验（${pwdRejected.map((item) => item.name).join("、")}），请重新输入${when ? ` · ${when}` : ""}`;
    } else if (pwdMissing.length) {
      kind = "warn";
      text = `${sourceText}：${libraries.length} 个链接中 ${pwdMissing.length} 个需要提取码（${pwdMissing.map((item) => item.name).join("、")}），填一次即可${when ? ` · ${when}` : ""}`;
    } else if (pending.length) {
      kind = "warn";
      text = `${sourceText}：${libraries.length - pending.length} 个链接可访问，${pending.length} 个尚未检测${when ? ` · ${when}` : ""}`;
    } else if (pwdUnverified.length) {
      // 有码但这次没校验成功（网络/代理异常）：不能谎称已验证
      kind = "warn";
      text = `${sourceText}：${pwdUnverified.length} 个提取码这次没能确认校验结果（${pwdUnverified.map((item) => item.name).join("、")}），下次检测会重试${when ? ` · ${when}` : ""}`;
    } else if (pwdVerified.length) {
      text = `${sourceText}：${libraries.length} 个链接全部可访问，其中 ${pwdVerified.length} 个用的提取码已联网校验通过${when ? ` · ${when}` : ""}`;
    } else {
      text = `${sourceText}：${libraries.length} 个链接全部可访问${when ? ` · ${when}` : ""}`;
    }
    if (check.error) {
      kind = "err";
      text = `检测出错：${check.error}`;
    }
    line.hidden = false;
    line.className = `fm-quark-lib-check ${kind}`;
    line.textContent = text;
  };
  // 提取码：既用于浏览器跳转地址的 ?pwd=，也用于 share_token 的联网校验（保存时一次、
  // 每次启动检测时一次）。码存在本机 json，不写日志；界面只用 verified 一个字段判断状态。
  const quarkPwd = { map: {}, editing: "", last: null };
  const pwdStateOf = (shareId) => {
    const item = shareId ? quarkPwd.map[shareId] : null;
    if (!item || !item.code) return { kind: "none", code: "", verified: null, verifiedAt: 0 };
    const verified = typeof item.verified === "boolean" ? item.verified : null;
    return {
      kind: verified === false ? "invalid" : "set",
      code: item.code,
      verified,
      verifiedAt: Number(item.verified_at) || 0,
    };
  };
  const browseUrlOf = (url, shareId) => {
    const state = pwdStateOf(shareId);
    if (!state.code) return url;
    // 码拼在交给浏览器的地址上，由夸克网页自己校验；后端另有一份用于 token 校验。
    return `${url}${url.includes("?") ? "&" : "?"}pwd=${encodeURIComponent(state.code)}`;
  };
  const loadQuarkPasscodes = async () => {
    try {
      const result = await get("/findmodels/quark-passcodes", { timeoutMs: 15000 });
      quarkPwd.map = (result && result.passcodes) || {};
    } catch (error) {
      // 读不到就当没配过码：宁可让用户重填，也不凭猜测往地址里拼 pwd
      quarkPwd.map = {};
    }
    return quarkPwd.map;
  };
  // 分享链接被替换后 share_id 会变，旧码对新链接没有意义：这里给出「需要重新输入」的理由。
  // 顺序要紧：码被拒时后端同样会标 needs_passcode，必须先认 verified=False，否则
  // 界面会把「码错了」说成「还没填」。
  const pwdHintOf = (library) => {
    const state = pwdStateOf(library?.share_id);
    if (state.kind === "invalid") return "invalid";
    if (libNeedsPwdOf(library)) return "need";
    return state.kind === "set" ? "verified" : "";
  };
  // ── 「模型库链接」折叠 ───────────────────────────────────────────────
  // 收起只隐藏内容本体：标题、数量胶囊、箭头仍然可见，本身就是“简洁入口”。
  // 选择存 localStorage，下次打开面板沿用；默认展开——用户刚加的链接必须看得见。
  const QUARK_LIBS_COLLAPSED_KEY = "fm-quark-libs-collapsed";
  const quarkLibsCollapsed = () => {
    try {
      return window.localStorage.getItem(QUARK_LIBS_COLLAPSED_KEY) === "1";
    } catch (error) {
      return false; // 隐私模式 / 禁用存储时 localStorage 会抛错，按展开处理
    }
  };
  const setQuarkLibsCollapsed = (collapsed) => {
    const section = panel.querySelector("[data-quark-libs]");
    const toggle = panel.querySelector("[data-quark-libs-toggle]");
    if (!section || !toggle) return;
    section.classList.toggle("is-collapsed", !!collapsed);
    toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    toggle.title = collapsed ? "展开模型库链接列表" : "收起模型库链接列表";
    try {
      window.localStorage.setItem(QUARK_LIBS_COLLAPSED_KEY, collapsed ? "1" : "0");
    } catch (error) {
      // 存不下就只在本次会话生效，不影响功能
    }
  };
  // ── 列表拖拽排序 ──────────────────────────────────────────────────────
  // 只做纵向排序：按住行本体（按钮 / 链接 / 输入框除外）上下拖，松手后按新顺序落盘并重新编号。
  // 拖动时三件事必须同时成立，否则用户分不清“拖起来了没有”：
  //   ① 原位置留一个虚线占位框 —— 来源和落点都看得见；
  //   ② 指针下方跟一块浮层 —— 跟手、抬升、加深阴影；
  //   ③ 占位框随指针跨过行中线而移动 —— 目标位置实时可见，顶部/底部自然也到得了。
  const LIB_DRAG_IGNORE = "button, a, input, textarea, select, label, [data-quark-pwd-editor]";
  const LIB_DRAG_THRESHOLD = 4;
  // busy 期间拒绝新的拖拽：上一次顺序还在落盘时再拖，目标下标会算在旧列表上
  const quarkOrder = { busy: false, drag: null };
  // 先按目标顺序重画（编号立刻跟着变）再落盘；失败就用快照回滚，不留“看起来成功”的假象
  const moveQuarkLibrary = async (shareId, to, snapshot) => {
    // 上一次顺序还没落盘时不要再动：目标下标是按旧列表算的，序号会和真实顺序打架。
    // 排序只有一个入口（拖动），落盘守卫也只在这里，不另写一份。
    if (quarkOrder.busy) return null;
    const base = Array.isArray(snapshot?.libraries) ? snapshot.libraries : [];
    const from = base.findIndex((item) => item.share_id === shareId);
    if (from < 0 || from === to) return null;
    const reordered = base.slice();
    reordered.splice(to, 0, reordered.splice(from, 1)[0]);
    quarkOrder.busy = true;
    renderQuarkLibraries({ ...snapshot, libraries: reordered });
    try {
      const result = await post("/findmodels/quark-libraries", { op: "move", share_id: shareId, to });
      renderQuarkLibraries(result);
      if (result?.ok === false) {
        setLibFeedback("err", result.message || "顺序没能保存，已按服务端返回的顺序显示。");
        return null;
      }
      const indexStatus = panel.querySelector("[data-quark-index-status]");
      if (indexStatus) {
        indexStatus.textContent = "模型库顺序已更新：索引会在下次查询时按新顺序重建（约 40 秒）。";
      }
      setLibFeedback("ok", result?.message || "顺序已更新。");
      return result;
    } catch (error) {
      renderQuarkLibraries(snapshot);
      setLibFeedback("err", `保存顺序失败，已恢复原顺序：${requestErrorText(error)}`);
      return null;
    } finally {
      quarkOrder.busy = false;
    }
  };
  const bindQuarkLibraryDrag = (box) => {
    const rows = [...box.querySelectorAll("[data-quark-lib-row]")];
    // 只有一条时没有可交换的目标：不把整行变成抓手，免得多出一个点了没用的交互
    if (rows.length < 2) return;
    const placeholderIndex = (drag) => {
      // 必须排除被隐藏的原行：它还在 DOM 里（display:none），会把它后面的下标整体顶高一格，
      // 向下拖时会算成“多挪一位”（实测 1→5 落到第 6 位）。
      const items = [...box.children].filter(
        (el) => el === drag.placeholder
          || (el.matches("[data-quark-lib-row]") && el !== drag.row)
      );
      return items.indexOf(drag.placeholder);
    };
    // 指针越过某行的中线 = 要插到它前面；没有任何行在指针下方 = 放到最后
    const movePlaceholder = (drag, y) => {
      const placeholder = drag.placeholder;
      let before = null;
      for (const row of box.querySelectorAll("[data-quark-lib-row]")) {
        if (row === drag.row) continue;
        const rect = row.getBoundingClientRect();
        if (y < rect.top + rect.height / 2) {
          before = row;
          break;
        }
      }
      if (before) {
        if (placeholder.nextElementSibling !== before) box.insertBefore(placeholder, before);
      } else if (placeholder.nextElementSibling) {
        box.appendChild(placeholder);
      }
    };
    const startVisual = (drag, event) => {
      drag.moved = true;
      const rect = drag.rect;
      const placeholder = document.createElement("div");
      placeholder.className = "fm-quark-drag-placeholder";
      placeholder.style.height = `${Math.round(rect.height)}px`;
      drag.row.parentNode.insertBefore(placeholder, drag.row);
      // 浮层必须是「隐藏之前」的克隆：先加 .is-drag-origin 再克隆，克隆出来的浮层
      // 会带着 display:none，等于拖了个看不见的东西（实测高度 0）。
      const ghost = drag.row.cloneNode(true);
      ghost.classList.add("fm-quark-drag-ghost");
      ghost.removeAttribute("data-quark-lib-row");
      ghost.removeAttribute("title");
      drag.row.classList.add("is-drag-origin");
      ghost.style.position = "fixed";
      ghost.style.left = `${Math.round(rect.left)}px`;
      ghost.style.top = `${Math.round(rect.top)}px`;
      ghost.style.width = `${Math.round(rect.width)}px`;
      ghost.style.height = `${Math.round(rect.height)}px`;
      ghost.style.margin = "0";
      ghost.style.zIndex = "1002";
      ghost.style.pointerEvents = "none";
      ghost.style.boxSizing = "border-box";
      ghost.style.font = "13px/1.45 Inter, ui-sans-serif, system-ui, sans-serif";
      document.body.appendChild(ghost);
      document.body.classList.add("fm-quark-dragging");
      drag.ghost = ghost;
      drag.placeholder = placeholder;
      drag.offsetY = event.clientY - rect.top;
    };
    const cleanup = (drag) => {
      window.removeEventListener("pointermove", drag.onMove);
      window.removeEventListener("pointerup", drag.onUp);
      window.removeEventListener("pointercancel", drag.onCancel);
      window.removeEventListener("keydown", drag.onKey);
      window.removeEventListener("blur", drag.onBlur);
      drag.ghost?.remove();
      drag.placeholder?.remove();
      drag.row.classList.remove("is-drag-origin");
      document.body.classList.remove("fm-quark-dragging");
      quarkOrder.drag = null;
    };
    const onMove = (event) => {
      const drag = quarkOrder.drag;
      if (!drag || event.pointerId !== drag.pointerId) return;
      // 4px 阈值：点一下、或者想选中链接文字时不该被当成拖拽
      if (!drag.moved) {
        if (Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < LIB_DRAG_THRESHOLD) return;
        startVisual(drag, event);
      }
      if (event.cancelable) event.preventDefault();
      drag.lastX = event.clientX;
      drag.lastY = event.clientY;
      // 浮层跟着指针，但上下各留 6px 余量，不让它飘到列表外看不见
      const boxRect = box.getBoundingClientRect();
      const top = Math.max(
        boxRect.top - 6,
        Math.min(event.clientY - drag.offsetY, boxRect.bottom - drag.rect.height + 6)
      );
      drag.ghost.style.top = `${Math.round(top)}px`;
      movePlaceholder(drag, event.clientY);
    };
    const finish = (drag, commit) => {
      const shareId = drag.shareId;
      const from = drag.from;
      const snapshot = quarkPwd.last;
      const to = drag.placeholder ? placeholderIndex(drag) : from;
      // 无效放置：指针已经离开列表（拖到面板外、或其他区域），按取消处理，绝不瞎猜一个位置
      const boxRect = box.getBoundingClientRect();
      const inside = drag.lastY >= boxRect.top && drag.lastY <= boxRect.bottom
        && drag.lastX >= boxRect.left && drag.lastX <= boxRect.right;
      const moved = drag.moved;
      cleanup(drag);
      if (!moved) return; // 只是点了一下，什么都不做
      if (!commit || !inside) {
        setLibFeedback("warn", "已取消：请把条目拖到列表范围内再松手，顺序没有变化。");
        return;
      }
      if (to === from) return; // 拖回原位：顺序没变，不发请求也不提示
      void moveQuarkLibrary(shareId, to, snapshot);
    };
    const onUp = (event) => {
      const drag = quarkOrder.drag;
      if (!drag || event.pointerId !== drag.pointerId) return;
      finish(drag, true);
    };
    const onCancel = (event) => {
      const drag = quarkOrder.drag;
      if (!drag || event.pointerId !== drag.pointerId) return;
      cleanup(drag); // 系统抢走指针（切窗口 / 触控取消）：静默还原，不发请求
    };
    const onKey = (event) => {
      const drag = quarkOrder.drag;
      if (!drag || event.key !== "Escape") return;
      event.preventDefault();
      cleanup(drag);
      setLibFeedback(null);
    };
    // 在窗口外松手时 pointerup 可能回不来：切窗口/失焦一律按取消处理，
    // 否则 quarkOrder.drag 一直占着，列表看起来就“卡住不动”了。
    const onBlur = () => {
      const drag = quarkOrder.drag;
      if (!drag) return;
      cleanup(drag);
    };
    rows.forEach((row) => {
      row.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return; // 只响应鼠标左键
        if (event.target.closest(LIB_DRAG_IGNORE)) return; // 按钮 / 链接 / 输入框保持原行为
        if (quarkOrder.drag) {
          // 上一次拖拽没收到 pointerup（窗口外松手）：先清掉再开始新的，避免永久卡住
          cleanup(quarkOrder.drag);
        }
        if (quarkOrder.busy) {
          setLibFeedback("warn", "正在保存上一条的顺序，请稍候再拖。");
          return;
        }
        const rect = row.getBoundingClientRect();
        const drag = {
          row,
          pointerId: event.pointerId,
          startX: event.clientX,
          startY: event.clientY,
          lastX: event.clientX,
          lastY: event.clientY,
          rect,
          offsetY: event.clientY - rect.top,
          from: Number(row.dataset.quarkLibIndex || 0),
          shareId: row.dataset.quarkLibRow || "",
          moved: false,
          ghost: null,
          placeholder: null,
        };
        drag.onMove = onMove;
        drag.onUp = onUp;
        drag.onCancel = onCancel;
        drag.onKey = onKey;
        drag.onBlur = onBlur;
        quarkOrder.drag = drag;
        // 监听挂 window：拖动中行会被隐藏、占位框会来回挪，挂在行上会丢事件
        window.addEventListener("pointermove", onMove, { passive: false });
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onCancel);
        window.addEventListener("keydown", onKey);
        window.addEventListener("blur", onBlur);
      });
    });
  };
  const renderQuarkLibraries = (result) => {
    const box = panel.querySelector("[data-quark-libraries]");
    if (!box) return;
    const libraries = Array.isArray(result?.libraries) ? result.libraries : [];
    const count = panel.querySelector("[data-quark-count]");
    if (count) count.textContent = libraries.length ? `${libraries.length} 个库` : "未配置";
    renderLibraryCheckLine(result, libraries);
    if (!libraries.length) {
      box.innerHTML = `<div class="fm-quark-lib-empty">还没有模型库链接（默认不内置任何库）：粘贴一个夸克分享链接添加，只保存在本机。</div>`;
      return;
    }
    quarkPwd.last = result;
    box.innerHTML = libraries.map((library, index) => {
      // 状态文案与「最近一次检测」结论行保持同一套说法：说“链接”，不说“连接”
      // 「需要提取码」比「链接失败」更贴近原因：用户看到它就知道该填码，而不是以为分享挂了
      const pwd = pwdStateOf(library.share_id);
      const hint = pwdHintOf(library);
      const needPwd = hint === "need";
      const pwdBad = hint === "invalid";
      const pwdOk = hint === "verified";
      const failed = library.reachable === false && !needPwd && !pwdBad;
      // 需要提取码时状态要能一路走到底：需要提取码 → 待校验 → 已验证（绿）→ 失效（琥珀）→ 重填。
      // 码被拒后仍显示「需要提取码」，用户会以为自己白填了 —— 这里必须区分开。
      const statusText = pwdBad
        ? "提取码失效"
        : needPwd
          ? "需要提取码"
          : failed
            ? "链接失败"
            : pwdOk
              ? "提取码已验证"
              : library.reachable === true
                ? "链接正常"
                : "已配置";
      const statusClass = pwdBad || needPwd
        ? "pwd"
        : failed
          ? "failed"
          : library.reachable === true
            ? "ready"
            : "pending";
      const statusTitle = pwdBad
        ? "夸克拒绝了这组提取码（启动检测或保存时校验未通过）：点「提取码失效」重新输入"
        : needPwd
          ? pwd.kind === "set"
            ? "提取码已保存，但这次没能联网校验；下次启动或检测会重试"
            : "这个分享需要提取码：点「＋提取码」填一次，之后点「打开」会自动带上"
          : pwdOk
            ? "启动检测时已联网校验：夸克接受了这组提取码，链接可正常访问"
            : failed
              ? (library.reason || "分享链接不可访问")
              : "";
      const pwdLabel = pwd.kind === "set" ? "提取码 ✓" : pwd.kind === "invalid" ? "提取码失效" : "＋提取码";
      const pwdTitle = pwd.kind === "set"
        ? "已保存提取码：保存时与每次启动都会联网校验；点击可更换或删除"
        : pwd.kind === "invalid"
          ? "这组提取码没通过夸克校验：点击重新输入"
          : "为这个分享链接保存提取码（存本机；保存时联网校验一次）";
      const pwdClass = pwd.kind === "set" ? " is-set" : pwd.kind === "invalid" ? " is-invalid" : "";
      // 只有确实需要提取码的分享才出现这个按钮：普通分享多一个入口纯属噪音。
      // 已经存过码的照旧显示，否则用户没有地方更换或删除它。
      const showPwd = needPwd || pwdBad || pwd.kind !== "none";
      const editor = quarkPwd.editing === library.share_id
        ? `
        <div class="fm-quark-pwd-editor" data-quark-pwd-editor="${escapeHtml(library.share_id || "")}">
          <label class="fm-quark-pwd-field">
            <span>提取码</span>
            <input type="text" maxlength="8" autocomplete="off" spellcheck="false" inputmode="latin"
                   placeholder="4 位字母数字" value="${escapeHtml(pwd.code || "")}" data-quark-pwd-input>
          </label>
          <button class="fm-quark-pwd-save" data-quark-pwd-save>保存并校验</button>
          ${pwd.kind === "none" ? "" : '<button data-quark-pwd-invalid title="打开分享页发现码不对时点这里，界面会提示重新输入">标记失效</button>'}
          ${pwd.kind === "none" ? "" : '<button class="fm-quark-pwd-clear" data-quark-pwd-clear title="删除这个链接的提取码">删除</button>'}
          <button data-quark-pwd-cancel>取消</button>
          <span class="fm-quark-pwd-note">保存时联网校验一次，之后每次启动也会校验；码只存在本机，不写日志。</span>
        </div>`
        : "";
      // 序号是位置的函数，不是记录自己的属性：每次重绘都按当前下标重新给，
      // 所以拖动 / 删除之后编号自然连成 1..N，不需要另存一份序号。
      // 排序只有拖动一个入口（不再有 ↑↓ 按钮）：只有一条时不给抓手，否则点了没有任何反应。
      const draggable = libraries.length > 1;
      const handle = draggable ? '<span class="fm-quark-lib-handle" aria-hidden="true"></span>' : "";
      return `
      <div class="fm-quark-library"${draggable
        ? ` data-quark-lib-row="${escapeHtml(library.share_id || "")}" data-quark-lib-index="${index}"`
          + ` title="按住行首抓手（或这一行）上下拖动可调整顺序；按钮和链接不受影响"`
        : ""}>
        <div class="fm-quark-library-info">
          <div class="fm-quark-library-head">
            ${handle}
            <span class="fm-quark-lib-index">${index + 1}</span>
            <strong>${escapeHtml(library.name)}</strong>
            <span class="${statusClass}" data-quark-lib-status title="${escapeHtml(statusTitle)}">${statusText}</span>
            <div class="fm-quark-lib-ops">
              ${showPwd ? `<button class="fm-quark-pwd${pwdClass}" data-quark-pwd="${escapeHtml(library.share_id || "")}" title="${escapeHtml(pwdTitle)}">${pwdLabel}</button>` : ""}
              <button class="fm-quark-open" data-quark-browse="${escapeHtml(library.url)}" data-quark-share="${escapeHtml(library.share_id || "")}" title="在新窗口打开${escapeHtml(library.name)}（已保存提取码时会自动带上）">打开 ↗</button>
              <button class="fm-quark-lib-remove" data-quark-lib-remove="${escapeHtml(library.share_id || "")}" title="从列表移除（不会删除网盘里的文件）">删除</button>
            </div>
          </div>
          <a href="${escapeHtml(library.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(library.url)}</a>
        </div>
        ${editor}
      </div>`;
    }).join("");
    // 删除要二次确认：第一次点变“确认删除”，3 秒内再点才真正删除，避免误触
    box.querySelectorAll("[data-quark-lib-remove]").forEach((button) => {
      button.onclick = async () => {
        if (button.dataset.confirm !== "1") {
          box.querySelectorAll("[data-quark-lib-remove]").forEach((other) => {
            if (other !== button) {
              other.dataset.confirm = "";
              other.textContent = "删除";
            }
          });
          button.dataset.confirm = "1";
          button.textContent = "确认删除";
          setTimeout(() => {
            if (button.dataset.confirm === "1") {
              button.dataset.confirm = "";
              button.textContent = "删除";
            }
          }, 3000);
          return;
        }
        button.disabled = true;
        await updateQuarkLibrary({ op: "remove", share_id: button.dataset.quarkLibRemove || "" });
      };
    });
    const submitPasscode = async (payload) => {
      try {
        // 保存会在后端联网校验一次，超时按单条校验给足（不要用默认 60s 等到超时）
        const result = await post("/findmodels/quark-passcodes", payload, { timeoutMs: 35000 });
        if (result && result.passcodes) quarkPwd.map = result.passcodes;
        quarkPwd.editing = "";
        // 校验会改变该行的 reachable / needs_passcode：重取库列表，避免行状态与结论行
        // 停在上一轮（否则「码已经对了」还会显示需要提取码）
        let fresh = null;
        try {
          fresh = await get("/findmodels/quark-libraries", { timeoutMs: 15000 });
        } catch (error) {
          fresh = null;
        }
        renderQuarkLibraries(fresh || quarkPwd.last);
        setLibFeedback(result?.ok === false ? "err" : "ok", result?.message || "已完成");
      } catch (error) {
        setLibFeedback("err", `保存提取码失败：${requestErrorText(error)}`);
      }
    };
    // 提取码按钮只切换「展开/收起」，真正的写入都在下面编辑器的三个动作里
    box.querySelectorAll("[data-quark-pwd]").forEach((button) => {
      button.onclick = () => {
        const shareId = button.dataset.quarkPwd || "";
        quarkPwd.editing = quarkPwd.editing === shareId ? "" : shareId;
        renderQuarkLibraries(quarkPwd.last);
        const input = box.querySelector("[data-quark-pwd-editor] [data-quark-pwd-input]");
        if (input) {
          input.focus();
          input.select();
        }
      };
    });
    const pwdEditor = box.querySelector("[data-quark-pwd-editor]");
    if (pwdEditor) {
      const shareId = pwdEditor.dataset.quarkPwdEditor || "";
      const input = pwdEditor.querySelector("[data-quark-pwd-input]");
      const save = pwdEditor.querySelector("[data-quark-pwd-save]");
      const commit = () => {
        const code = (input?.value || "").trim();
        if (!code) {
          setLibFeedback("err", "请输入提取码，或者点「删除」清掉这条记录。");
          input?.focus();
          return;
        }
        void submitPasscode({ op: "set", share_id: shareId, code });
      };
      if (save) save.onclick = commit;
      if (input) {
        // 回车即保存：填码是高频动作，不该强迫用户去点按钮
        input.onkeydown = (event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            commit();
          } else if (event.key === "Escape") {
            event.preventDefault();
            quarkPwd.editing = "";
            renderQuarkLibraries(quarkPwd.last);
          }
        };
      }
      const clear = pwdEditor.querySelector("[data-quark-pwd-clear]");
      if (clear) clear.onclick = () => void submitPasscode({ op: "remove", share_id: shareId });
      const invalid = pwdEditor.querySelector("[data-quark-pwd-invalid]");
      if (invalid) invalid.onclick = () => void submitPasscode({ op: "mark_invalid", share_id: shareId });
      const cancel = pwdEditor.querySelector("[data-quark-pwd-cancel]");
      if (cancel) {
        cancel.onclick = () => {
          quarkPwd.editing = "";
          renderQuarkLibraries(quarkPwd.last);
        };
      }
    }
    // 每次重绘都要重新绑定：行是 innerHTML 重建的，旧的监听跟着旧节点一起没了
    bindQuarkLibraryDrag(box);
  };
  const updateQuarkLibrary = async (payload) => {
    setLibFeedback(null);
    try {
      const result = await post("/findmodels/quark-libraries", payload);
      renderQuarkLibraries(result);
      setLibFeedback(result.ok === false ? "err" : "ok", result.message || (result.ok === false ? "操作失败" : "已完成"));
      if (result.ok) {
        const indexStatus = panel.querySelector("[data-quark-index-status]");
        if (indexStatus) indexStatus.textContent = "模型库已变动：索引已失效，下次查询会按新列表重建（约 40 秒）。";
      }
      return result;
    } catch (error) {
      setLibFeedback("err", `操作失败：${requestErrorText(error)}`);
      return null;
    }
  };
  const verifyQuarkCookie = async ({ silent = false } = {}) => {
    const button = panel.querySelector('[data-action="verify-quark-cookie"]');
    const label = button ? button.textContent : "";
    if (button) {
      button.disabled = true;
      button.textContent = "校验中…";
    }
    if (!silent) setAuthFeedback(null);
    try {
      const result = await post("/findmodels/quark-auth/verify", {}, { timeoutMs: 25000 });
      renderQuarkAuth(result);
      if (result.verified === false) setAuthFeedback("err", result.reason || "尚未保存 Cookie，无法校验");
      else if (result.valid === true) setAuthFeedback("ok", "校验通过：这份 Cookie 当前可用。");
      else setAuthFeedback("err", authFailureText(result));
      return result;
    } catch (error) {
      setAuthFeedback("err", `校验请求失败：${requestErrorText(error)}`);
      return null;
    } finally {
      if (button) {
        button.textContent = label;
        // 恢复按钮时按最新状态决定可用性，而不是无条件放开
        button.disabled = !quarkAuthState?.configured || quarkAuthState?.readable === false;
      }
    }
  };
  // 检测结论超过 10 分钟就算过期：打开面板时静默补检一次（不阻塞、不弹错），
  // 让每行状态始终接近“现在能不能访问”，而不是几小时前的旧结论。
  const LIB_CHECK_STALE_SECONDS = 600;
  const libraryCheckStale = (check) => {
    const at = Number(check?.at || 0);
    if (!at) return true;
    return Date.now() / 1000 - at > LIB_CHECK_STALE_SECONDS;
  };
  const recheckLibrariesSilently = async () => {
    try {
      const result = await post("/findmodels/quark-libraries/check", {}, { timeoutMs: 60000 });
      // 检测会顺带联网校验提取码并回写 verified：不重读就会一直显示旧结论
      await loadQuarkPasscodes();
      renderQuarkLibraries(result);
      if (result.configured) renderQuarkAuth(result);
    } catch (error) {
      // 静默失败：手动「检测全部链接」按钮才是给用户看的错误出口
    }
  };
  const loadQuarkAuth = async () => {
    try {
      // 浏览器会把历史输入自动填进「添加链接 / 备注名」两个框（Chrome 对
      // autocomplete="off" 并不总遵守，实测把自己的下载目录路径填进了备注名框）。
      // 每次初始化先把这两个框清空：用户看到的值必须要么是自己刚敲的，要么为空。
      for (const selector of ["[data-quark-lib-url]", "[data-quark-lib-name]"]) {
        const field = panel.querySelector(selector);
        if (field && field.value) field.value = "";
      }
      // 提取码先取：renderQuarkLibraries 要在首次绘制时就带上「已设码 / 需要提取码」状态
      await loadQuarkPasscodes();
      const result = await get("/findmodels/quark-auth", { timeoutMs: 20000 });
      renderQuarkLibraries(result);
      renderQuarkAuth(result);
      const libraries = Array.isArray(result.libraries) ? result.libraries : [];
      const check = result.link_check || {};
      if (libraries.length && !check.running && libraryCheckStale(check)) {
        void recheckLibrariesSilently();
      }
      // 已配置但从没校验过（例如旧版明文 Cookie 刚迁移过来）才自动联网校验一次
      if (result.configured && result.readable !== false && !Number(result.checked_at)) {
        verifyQuarkCookie({ silent: true });
      }
      return result;
    } catch (error) {
      renderQuarkAuth({ configured: false, readable: true, valid: null });
      setAuthFeedback("err", `读取登录态失败：${requestErrorText(error)}`);
      return null;
    }
  };
  // 折叠开关：整个标题行可点，键盘 Enter / Space 也可用（原生 button 行为）
  const quarkLibsToggle = panel.querySelector("[data-quark-libs-toggle]");
  if (quarkLibsToggle) {
    quarkLibsToggle.onclick = () => {
      const section = panel.querySelector("[data-quark-libs]");
      setQuarkLibsCollapsed(!section?.classList.contains("is-collapsed"));
    };
    setQuarkLibsCollapsed(quarkLibsCollapsed());
  }
  // ── 板块折叠（第 2 / 3 / 4 项） ─────────────────────────────────────────
  // 判据只有一个：section 上的 `.is-collapsed`；写入口只有 `setBlockCollapsed()`。
  // 折叠靠 CSS 隐藏标题行的同级兄弟（`> :not(.fm-block-head)`），DOM 不搬动，所以
  // 展开态与改造前逐像素一致，第 1 项不在 `[data-block-collapse]` 里、完全不受影响。
  // 默认收起：初次加载就把这三块合上——面板一进来先看到「缺什么」这一条结论，
  // 需要细节再展开；展开后的版式、交互与改造前完全一致。
  // 不做持久化：每次打开面板都回到「收起」，不记上一次的展开状态。
  const setBlockCollapsed = (block, collapsed) => {
    if (!block) return false;
    block.classList.toggle("is-collapsed", !!collapsed);
    const head = block.querySelector(":scope > .fm-block-head");
    if (head) {
      head.setAttribute("aria-expanded", collapsed ? "false" : "true");
      head.title = collapsed ? "点击展开这个板块" : "点击收起这个板块";
    }
    return !!collapsed;
  };
  panel.querySelectorAll("[data-block-collapse]").forEach((block) => {
    const head = block.querySelector(":scope > .fm-block-head");
    if (!head) return;
    // 标题行本身不是原生 button（块 2 的标题行里有胶囊、块 1 里还有主按钮），
    // 所以自己挂 role / tabindex，键盘 Enter / Space 与鼠标点击等价。
    head.setAttribute("role", "button");
    head.tabIndex = 0;
    const toggle = () => setBlockCollapsed(block, !block.classList.contains("is-collapsed"));
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      toggle();
    });
    setBlockCollapsed(block, true);
  });
  loadQuarkAuth();
  syncNodeToolbar(panel);
  // 已安装插件清单只读文件系统，进面板先拉一次；拿到后如果开关已经勾着就重绘列表
  void loadInstalledPlugins().then(() => {
    syncNodeToolbar(panel);
    if (hideInstalledEnabled(panel) && lastResult) render(lastResult);
    // 右侧「可用插件列表」的数据就是这份清单，拿到就重绘
    wfRenderPluginList(panel);
  });
  panel.querySelectorAll("[data-tab]").forEach((button) => {
    button.onclick = () => setActiveTab(panel, button.dataset.tab);
  });
  setActiveTab(panel, activeTab);
  panel.querySelector('[data-action="close"]').onclick = () => {
    closeDockedPanel(panel);
  };
  panel.querySelectorAll('[data-action="scan"]').forEach((button) => {
    button.onclick = () => rescanWorkflow();
  });
  panel.querySelector('[data-action="refresh-downloads"]').onclick = () => refreshDownloadJobs();
  // 徽标也能当入口：点它直接展开镜像下拉，不用先去够那个小箭头
  panel.querySelector("[data-node-mirror-state]").onclick = () => {
    const select = panel.querySelector("[data-node-mirror]");
    if (!select) return;
    select.focus();
    if (typeof select.showPicker === "function") {
      try { select.showPicker(); } catch (error) { /* 部分浏览器要求用户手势，失败就只聚焦 */ }
    }
  };
  panel.querySelector("[data-node-mirror]").onchange = (event) => {
    setNodeMirror(event.target.value);
    applyMirrorToDom(panel);
    // 只更新徽标本身（它就是「镜像已切换：X」），不写摘要、不写提示行，避免任何换行位移
    updateMirrorBadge(panel, { flash: true });
    // 下方「工作流识别安装」的镜像下拉与这里共用一份状态
    const wfMirror = panel.querySelector("[data-wf-mirror]");
    if (wfMirror) wfMirror.value = nodeMirrorKey;
  };
  panel.querySelector("[data-node-rescue]").onchange = () => {
    syncNodeToolbar(panel);
    const wfRescue = panel.querySelector("[data-wf-rescue]");
    if (wfRescue) wfRescue.checked = rescueModeEnabled(panel);
  };
  const installDeps = panel.querySelector("[data-install-dependencies]");
  if (installDeps) {
    installDeps.onchange = () => {
      const wfDeps = panel.querySelector("[data-wf-deps]");
      if (wfDeps) wfDeps.checked = installDeps.checked;
    };
  }
  panel.querySelector("[data-node-hide-installed]").onchange = async () => {
    const checkbox = panel.querySelector("[data-node-hide-installed]");
    if (checkbox.checked && !installedPlugins.loaded) {
      checkbox.disabled = true;
      await loadInstalledPlugins();
      checkbox.disabled = false;
    }
    if (lastResult) render(lastResult);
    syncNodeToolbar(panel);
  };
  panel.querySelector('[data-action="refresh-plugins"]').onclick = () => refreshPluginList();
  panel.querySelector('[data-action="install-missing-nodes"]').onclick = async () => {
    const button = panel.querySelector('[data-action="install-missing-nodes"]');
    button.disabled = true;
    bulkInstallInProgress = true;
    const rescueMode = rescueModeEnabled(panel);
    if (rescueMode) {
      panel.querySelector(".fm-summary").textContent =
        "救援模式已开启：本次只克隆代码，不装依赖、不执行 install.py，插件以 .disabled 落盘。";
    }
    let installed = 0;
    const failures = [];
    const activations = [];
    const packages = lastResult?.missing_node_packages || [];
    try {
      for (const nodePackage of packages) {
        const nodeType = nodePackage.node_types?.[0] || "";
        const packageId = nodePackage.known ? nodePackage.id : "";
        const activityId = packageId || nodeType;
        button.textContent = `正在查找 ${nodePackage.title}…`;
        try {
          const found = await post("/findnodes/candidates", { node_type: nodeType, package_id: packageId });
          const candidate = (found.candidates || []).find((item) => [
            "workflow_package_id",
            "workflow_package_github",
            "official_node_mapping",
            "comfy_manager_node_mapping",
            "comfy_manager_github",
          ].includes(item.reason));
          if (!candidate) throw new Error("没有找到由工作流 aux_id 或 ComfyUI-Manager 官方映射确认的 GitHub 仓库");
          button.textContent = `正在安装 ${nodePackage.title}…`;
          const job = await startPluginInstall({
            nodeType,
            packageId,
            pluginId: candidate.id,
            title: nodePackage.title,
            activityKey: activityId,
            button: null,
          });
          if (!job) throw new Error(
            installCancelledByUser
              ? "已取消安装：插件已存在，没有创建重复目录"
              : "安装任务未能启动"
          );
          const finished = await waitForInstallJob(job.id);
          if (!finished) throw new Error("等待安装结果超时，请到“下载任务”查看进度");
          if (finished.status !== "completed") throw new Error(finished.error || "安装失败");
          // 救援模式只是把代码放到位（.disabled 不会加载），节点仍然缺失，不能从列表移除
          if (!rescueMode) {
            resolvedNodePackages.add(activityId);
            activations.push({
              path: finished.result?.path || finished.path || "",
              nodeTypes: nodePackage.node_types || (nodeType ? [nodeType] : []),
              title: nodePackage.title,
            });
          }
          installed += 1;
        } catch (error) {
          failures.push(`${nodePackage.title}: ${requestErrorText(error)}`);
        }
        await refreshDownloadJobs();
      }
    } finally {
      bulkInstallInProgress = false;
      button.disabled = false;
      button.textContent = "安装缺失节点";
    }
    panel.querySelector(".fm-summary").textContent =
      `已安装或更新 ${installed} 个精确匹配插件。${failures.length ? `失败 ${failures.length} 个：${failures.join("；")}` : "页面状态已刷新。"}`;
    if (installed) {
      render(lastResult);
      scheduleScan(0, true);
      scheduleEnrichedScan();
      // 批量装完统一热加载一次：不重启 ComfyUI，节点当场可用
      const outcome = await activateInstalledPlugins(activations, { panel });
      if (outcome.text) {
        panel.querySelector(".fm-summary").textContent =
          `已安装或更新 ${installed} 个精确匹配插件；${outcome.text}`
          + (failures.length ? `。失败 ${failures.length} 个：${failures.join("；")}` : "");
        if (lastResult) render(lastResult);
        scheduleScan(0, true);
      }
    }
  };
  // 外部模型库 / 本地扫描根目录：都支持任意多个目录，逐个通过系统选目录对话框添加。
  // 两个列表结构一致，只有接口、去重键和提示文案不同，因此用同一套逻辑处理。
  const folderLists = [
    {
      list: "[data-external-folders]",
      remove: "data-external-folder-remove",
      status: "[data-external-folder-status]",
      addAction: "add-external-folder",
      endpoint: "/findmodels/external-folders",
      key: "folders",
      title: "选择外部模型库文件夹",
      savedText: "已保存外部模型库目录",
    },
    {
      list: "[data-local-roots]",
      remove: "data-local-root-remove",
      status: "[data-local-roots-status]",
      addAction: "add-local-root",
      endpoint: "/findmodels/local-roots",
      key: "roots",
      title: "选择本地扫描根目录",
      savedText: "已保存本地扫描根目录",
    },
  ];
  const folderPaths = (config) => {
    try {
      const raw = JSON.parse(panel.querySelector(config.list)?.dataset.paths || "[]");
      return Array.isArray(raw) ? raw.filter((item) => typeof item === "string" && item) : [];
    } catch (error) {
      return [];
    }
  };
  const folderStatus = (config, text, ok = true) => {
    const status = panel.querySelector(config.status);
    if (!status) return;
    status.hidden = !text;
    status.textContent = text || "";
    status.classList.toggle("err", !ok);
  };
  const persistFolders = async (config, paths, okText) => {
    try {
      const result = await post(config.endpoint, { [config.key]: paths });
      const saved = Array.isArray(result[config.key]) ? result[config.key] : paths;
      renderFolderList(panel, config.list, saved, config.remove);
      folderStatus(
        config,
        `${okText || config.savedText}：共 ${saved.length} 个目录${saved.length > 1 ? "，扫描时逐个递归遍历" : ""}`,
      );
      if (config.key === "roots") {
        // 扫描根目录一改就直接跑一次本地扫描：用户加完目录能立刻看到命中结果，
        // 不必再切到别的页签手动点「重新扫描」
        void runLocalScan(panel, { force: true });
        return saved;
      }
      scheduleScan(0, true);
      scheduleEnrichedScan();
      return saved;
    } catch (error) {
      folderStatus(config, `保存失败：${requestErrorText(error)}`, false);
      return null;
    }
  };
  folderLists.forEach((config) => {
    const addButton = panel.querySelector(`[data-action="${config.addAction}"]`);
    if (addButton) {
      addButton.onclick = async () => {
        const label = addButton.textContent;
        addButton.disabled = true;
        addButton.textContent = "等待选择…";
        try {
          const result = await post("/findmodels/folder/select", { title: config.title }, { timeoutMs: 300000 });
          if (result.cancelled || !result.path) return;
          const paths = folderPaths(config);
          if (paths.some((item) => item.toLowerCase() === String(result.path).toLowerCase())) {
            folderStatus(config, "这个目录已经在列表里了");
            return;
          }
          await persistFolders(config, [...paths, result.path]);
        } catch (error) {
          folderStatus(config, `选择文件夹失败：${requestErrorText(error)}`, false);
        } finally {
          addButton.disabled = false;
          addButton.textContent = label;
        }
      };
    }
    const box = panel.querySelector(config.list);
    if (box) {
      box.onclick = async (event) => {
        const button = event.target.closest(`[${config.remove}]`);
        if (!button) return;
        const index = Number(button.getAttribute(config.remove));
        if (!Number.isInteger(index) || index < 0) return;
        button.disabled = true;
        await persistFolders(config, folderPaths(config).filter((_, position) => position !== index), "已移除目录");
      };
    }
  });
  get("/findmodels/external-folders")
    .then((result) => renderFolderList(panel, folderLists[0].list, result.folders || [], folderLists[0].remove))
    .catch(() => {});
  get("/findmodels/local-roots")
    .then((result) => renderFolderList(panel, folderLists[1].list, result.roots || [], folderLists[1].remove))
    .catch(() => {});
  // 并排的两个入口都只负责切换视图：左侧切到「外部模型库」，右侧切到「本地扫描目录」。
  // 扫描必须由用户显式触发（面板内的「重新扫描」按钮 / 目录变更 / 失败重试），
  // 切换视图本身绝不发起扫描 —— 否则每次切换都要等一次完整扫描，界面被长时间阻塞。
  panel.querySelectorAll("[data-folder-entry]").forEach((entry) => {
    const activate = () => {
      const name = selectFolderSection(panel, entry.dataset.folderEntry);
      if (name === "local") showLocalSection(panel);
    };
    entry.onclick = activate;
    // 组内左右方向键切换（tablist 的常规键盘行为），焦点跟着选中项走
    entry.onkeydown = (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const entries = [...panel.querySelectorAll("[data-folder-entry]")];
      const offset = event.key === "ArrowRight" ? 1 : -1;
      const next = entries[(entries.indexOf(entry) + offset + entries.length) % entries.length];
      if (!next) return;
      next.focus();
      const name = selectFolderSection(panel, next.dataset.folderEntry);
      if (name === "local") showLocalSection(panel);
    };
  });
  const localScanButton = panel.querySelector('[data-action="run-local-scan"]');
  if (localScanButton) localScanButton.onclick = () => void runLocalScan(panel, { force: true });
  selectFolderSection(panel, "external");
  renderLocalScan(panel);
  const customGithubInput = panel.querySelector("[data-custom-github]");
  if (customGithubInput) {
    // 输入 / 粘贴 / 拖入文本都会走 input；paste 再补一次 rAF，保证粘贴后立刻回显
    customGithubInput.oninput = () => renderInstallSource(panel, customGithubInput.value);
    customGithubInput.onpaste = () => {
      requestAnimationFrame(() => renderInstallSource(panel, customGithubInput.value));
    };
    // 面板重新打开时，把上一次提交的地址补显示出来
    renderInstallSource(panel, customGithubInput.value);
  }
  const installDoneClose = panel.querySelector("[data-install-done-close]");
  if (installDoneClose) installDoneClose.onclick = () => hideInstallDone(panel);
  // 关掉弹窗后还剩这条常驻横幅，点一下就重新打开，不用重新进面板
  const duplicateBannerOpen = panel.querySelector("[data-duplicate-banner-open]");
  if (duplicateBannerOpen) duplicateBannerOpen.onclick = () => showDuplicateDialog(installedPlugins.duplicates);
  panel.querySelector('[data-action="install-custom-github"]').onclick = async () => {
    const button = panel.querySelector('[data-action="install-custom-github"]');
    const input = panel.querySelector("[data-custom-github]");
    const nodePackage = lastResult?.missing_node_packages?.[0];
    const nodeType = nodePackage?.node_types?.[0] || "CustomNode";
    const repoUrl = input.value.trim();
    if (!repoUrl) {
      panel.querySelector(".fm-summary").textContent = "请输入完整的 GitHub 插件仓库链接。";
      return;
    }
    const job = await startPluginInstall({
      nodeType,
      packageId: nodePackage?.known ? nodePackage.id : "custom-github",
      repoUrl,
      title: repoUrl,
      activityKey: repoUrl,
      button,
      restoreLabel: "链接安装插件",
    });
    if (job) {
      input.value = "";
      lastInstallUrl = repoUrl;
      // 输入框清空后地址回显在框内左侧；先松开焦点，免得 :focus-within 把回显挡掉（回车提交时就是这种情况）
      if (document.activeElement === input) input.blur();
      renderInstallSource(panel, "");
    } else {
      button.disabled = false;
      button.textContent = "链接安装插件";
    }
  };
  const refreshLibraryCheck = async () => {
    try {
      const result = await post("/findmodels/quark-libraries/check", {}, { timeoutMs: 45000 });
      // 本轮检测已把提取码的校验结论写回本机：先同步 verified 再渲染
      await loadQuarkPasscodes();
      renderQuarkLibraries(result);
      if (result.configured) {
        renderQuarkAuth(result);
        if (result.valid === false) setAuthFeedback("err", authFailureText(result));
      }
      return result;
    } catch (error) {
      setLibFeedback("err", `检测模型库链接失败：${requestErrorText(error)}`);
      return null;
    }
  };
  panel.querySelector('[data-action="check-quark-libraries"]').onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "正在检测…";
    setLibFeedback(null);
    try {
      const result = await refreshLibraryCheck();
      if (!result) return;
      const libraries = result.libraries || [];
      // 与行状态、告警条共用 libFailedOf：需要提取码 ≠ 链接失效
      const failed = libraries.filter(libFailedOf);
      const waiting = libraries.filter(libNeedsPwdOf);
      const missing = waiting.filter((library) => pwdStateOf(library.share_id).kind === "none");
      const rejected = libraries.filter((library) => pwdStateOf(library.share_id).kind === "invalid");
      if (failed.length) {
        setLibFeedback("err", `有 ${failed.length} 个链接无法访问：${failed.map((library) => library.name).join("、")}`);
      } else if (rejected.length) {
        setLibFeedback("warn", `${rejected.length} 个提取码未通过夸克校验（${rejected.map((library) => library.name).join("、")}）：点该行的「提取码失效」重新输入。`);
      } else if (missing.length) {
        setLibFeedback("warn", `${missing.length} 个链接需要提取码（${missing.map((library) => library.name).join("、")}）：填一次会立即联网校验，通过后即可打开。`);
      } else if (waiting.length) {
        setLibFeedback("ok", `${libraries.length} 个模型库链接全部可访问。`);
      } else if (libraries.length) {
        setLibFeedback("ok", `${libraries.length} 个模型库链接全部可访问。`);
      } else {
        setLibFeedback("err", "还没有配置模型库链接。");
      }
      if (result.configured) {
        renderQuarkAuth(result);
        if (result.valid === false) setAuthFeedback("err", authFailureText(result));
      }
    } catch (error) {
      setLibFeedback("err", `检测模型库链接失败：${requestErrorText(error)}`);
    } finally {
      button.disabled = false;
      button.textContent = "检测全部链接";
    }
  };
  panel.querySelector('[data-action="add-quark-library"]').onclick = async (event) => {
    const button = event.currentTarget;
    const urlInput = panel.querySelector("[data-quark-lib-url]");
    const nameInput = panel.querySelector("[data-quark-lib-name]");
    const url = String(urlInput?.value || "").trim();
    if (!url) {
      setLibFeedback("err", "请先粘贴夸克分享链接，例如 https://pan.quark.cn/s/fb913d649b18");
      urlInput?.focus();
      return;
    }
    if (!/pan\.quark\.cn\/s\/[A-Za-z0-9]+/.test(url) && !/^[A-Za-z0-9]{4,64}$/.test(url)) {
      setLibFeedback("err", "链接格式不对：需要 https://pan.quark.cn/s/xxxxxxxx 形式的夸克分享链接。");
      urlInput?.focus();
      return;
    }
    button.disabled = true;
    button.textContent = "添加中…";
    const result = await updateQuarkLibrary({ op: "add", url, name: String(nameInput?.value || "").trim() });
    button.disabled = false;
    button.textContent = "添加链接";
    if (result?.ok) {
      if (urlInput) urlInput.value = "";
      if (nameInput) nameInput.value = "";
      // 新链接刚加进来还没有检测结论：立刻核对一次，状态不会长期停在“已配置”
      setLibFeedback("ok", `${result.message} 正在核对新链接是否可访问…`);
      void refreshLibraryCheck();
    }
  };
  panel.querySelector('[data-action="reset-quark-libraries"]').onclick = async (event) => {
    const button = event.currentTarget;
    // 清空是不可撤销的本机操作：第一次点变“确认清空”，3 秒内再点才真正执行
    if (button.dataset.confirm !== "1") {
      button.dataset.confirm = "1";
      button.textContent = "确认清空";
      setTimeout(() => {
        if (button.dataset.confirm === "1") {
          button.dataset.confirm = "";
          button.textContent = "清空列表";
        }
      }, 3000);
      return;
    }
    button.dataset.confirm = "";
    button.disabled = true;
    button.textContent = "清空中…";
    await updateQuarkLibrary({ op: "reset" });
    button.disabled = false;
    button.textContent = "清空列表";
  };
  panel.querySelector('[data-action="close-quark-guide"]').onclick = () => setQuarkGuide(false);
  panel.querySelector('[data-action="open-quark-login"]').onclick = () => {
    const url = quarkAuthState?.quark_login_url || "https://pan.quark.cn/";
    let opened = null;
    try {
      // 不传 noopener：带该 feature 时 window.open 必然返回 null，无法判断是否被拦截
      opened = window.open(url, "_blank");
      if (opened) opened.opener = null;
    } catch {
      opened = null;
    }
    // 不管窗口有没有开成功，都把向导摊开、把「要复制的片段」滚到视野中间并高亮
    setQuarkGuide(true, { scroll: true });
    if (opened) {
      setAuthFeedback("warn", "已打开夸克网盘：登录后按上方向导复制 Cookie，本页已高亮「要复制的片段」。");
      return;
    }
    copyText(url)
      .then(() => setAuthFeedback("warn", `浏览器拦截了新窗口：链接已复制，粘贴到地址栏打开 ${url}；本页已高亮要复制的片段。`))
      .catch(() => setAuthFeedback("err", `无法自动打开，请手动访问 ${url}；本页已高亮要复制的片段。`));
  };
  panel.querySelector('[data-action="copy-quark-search"]').onclick = async () => {
    try {
      await copyText("__pus");
      setAuthFeedback("ok", "已复制搜索词 __pus：粘到 DevTools 的过滤框（Application → Cookies 或 Network 面板），就能立刻定位到这一行。");
    } catch (error) {
      setAuthFeedback("err", `复制失败：${requestErrorText(error)}`);
    }
  };
  panel.querySelector('[data-action="normalize-quark-cookie"]').onclick = () => {
    const input = cookieInput();
    const pairs = renderCookieParse();
    if (!input || !pairs.length) {
      setAuthFeedback("err", "还没识别到 Cookie：请把整串或表格多行粘贴到输入框。");
      return;
    }
    input.value = normalizedCookieText(pairs);
    renderCookieParse();
    setAuthFeedback("ok", `已整理为 ${pairs.length} 项标准格式，可直接点「保存并校验」。`);
  };
  panel.querySelector('[data-action="copy-quark-cookie"]').onclick = async () => {
    const pairs = renderCookieParse();
    if (!pairs.length) {
      setAuthFeedback("err", "还没识别到 Cookie，无法复制整理结果。");
      return;
    }
    try {
      await copyText(normalizedCookieText(pairs));
      setAuthFeedback("ok", `已复制整理后的 ${pairs.length} 项 Cookie（可用于备份或换一台机器粘贴）。`);
    } catch (error) {
      setAuthFeedback("err", `复制失败：${requestErrorText(error)}`);
    }
  };
  cookieInput()?.addEventListener("input", renderCookieParse);
  renderCookieParse();
  panel.querySelector('[data-action="verify-quark-cookie"]').onclick = () => verifyQuarkCookie();
  panel.querySelector('[data-action="save-quark-cookie"]').onclick = async (event) => {
    const input = cookieInput();
    const button = event.currentTarget;
    const pairs = renderCookieParse();
    if (!pairs.length) {
      setAuthFeedback("err", "输入框里没有可用的 Cookie：请先点「打开夸克网盘」，按向导复制后粘贴；要删除已保存的请用「清除这份 Cookie」。");
      input?.focus();
      return;
    }
    const raw = normalizedCookieText(pairs);
    const label = button.textContent;
    button.disabled = true;
    button.textContent = "保存并校验…";
    setAuthFeedback(null);
    try {
      const result = await post("/findmodels/quark-auth", { cookie: raw }, { timeoutMs: 30000 });
      renderQuarkAuth(result);
      if (result.saved && result.valid === true) {
        input.value = "";  // 校验通过后不在页面里保留明文
        renderCookieParse();
        setQuarkGuide(false);
        setAuthFeedback("ok", `已加密保存并通过校验${result.nickname ? `（${result.nickname}）` : ""}。`);
      } else if (result.saved && result.valid == null) {
        setAuthFeedback(
          "err",
          `已加密保存，但校验未通过：${result.reason || "校验接口不可达"}。点“重新校验”重试；仍失败请重新获取 Cookie。`,
        );
      } else if (result.saved === false) {
        setAuthFeedback("err", `未保存：${result.rejection_reason || result.reason || "Cookie 校验未通过"}。请重新获取一份新的 Cookie。`);
      }
    } catch (error) {
      setAuthFeedback("err", `保存夸克登录态失败：${requestErrorText(error)}`);
    } finally {
      button.textContent = label;
      button.disabled = !renderCookieParse().length;
    }
  };
  panel.querySelector('[data-action="clear-quark-cookie"]').onclick = async () => {
    const input = cookieInput();
    try {
      const result = await post("/findmodels/quark-auth", { cookie: "" });
      if (input) input.value = "";
      renderCookieParse();
      renderQuarkAuth(result);
      setAuthFeedback("ok", "已清除当前访问者这份 Cookie（其他人的不受影响）。");
    } catch (error) {
      setAuthFeedback("err", `清除登录态失败：${requestErrorText(error)}`);
    }
  };
  panel.querySelector('[data-action="adapt"]').onclick = async () => {
    const button = panel.querySelector('[data-action="adapt"]');
    button.disabled = true;
    let count = 0;
    let failed = 0;
    for (const model of lastResult?.models || []) {
      if (!model.match?.auto_apply) continue;
      if (await applyMatchEverywhere(model)) count += 1;
      else failed += 1;
    }
    panel.querySelector(".fm-summary").textContent =
      `已加载 ${count} 个模型${failed ? `，${failed} 个加载失败` : ""}。请检查节点后保存工作流。`;
    button.disabled = false;
    if (count) {
      for (const model of [...(lastResult?.models || [])]) {
        if (model.match?.auto_apply) removeResolvedModel(model.name);
      }
      scheduleScan(0, true);
    }
  };
  panel.addEventListener("click", async (event) => {
    const copyRepoButton = event.target.closest("[data-copy-repo]");
    if (copyRepoButton) {
      try {
        await copyText(copyRepoButton.dataset.copyRepo);
        markCopied(copyRepoButton);
        panel.querySelector(".fm-summary").textContent = `已复制链接：${copyRepoButton.dataset.copyRepo}`;
      } catch (error) {
        panel.querySelector(".fm-summary").textContent = `复制链接失败：${error.message}`;
      }
      return;
    }

    const copyButton = event.target.closest("[data-copy-model-name]");
    if (copyButton) {
      try {
        await copyText(copyButton.dataset.copyModelName);
        const original = copyButton.textContent;
        copyButton.textContent = "已复制";
        window.setTimeout(() => { copyButton.textContent = original; }, 1200);
        // 复制后自动触发下载：按配置顺序遍历全部模型库，进度见“下载任务”页签
        const modelName = copyButton.dataset.copyModelName;
        const model = (lastResult?.models || []).find((item) => item.name === modelName);
        const category = model?.category || "unknown";
        const summary = panel.querySelector(".fm-summary");
        summary.textContent = `已复制 ${modelName}，正在全部夸克模型库中查找完全同名文件…`;
        try {
          // 后端立即返回并创建任务（查库在任务内完成），进度与结果见“下载任务”页签
          const result = await post("/findmodels/auto-fetch", { name: modelName, category });
          await refreshDownloadJobs();
          if (result.status === "started") {
            summary.textContent = `✓ ${result.message}；进度与结果见“下载任务”页签。`;
          } else if (result.status === "exists") {
            // 文件已落盘：重扫一次，让本地匹配把模型从缺失列表里移除（否则界面会一直显示缺失）
            summary.textContent = `ℹ ${result.message}`;
            scheduleScan(0, true);
            scheduleEnrichedScan();
          } else if (result.status === "duplicate") {
            summary.textContent = `ℹ ${result.message}；进度见“下载任务”页签。`;
          } else {
            summary.textContent = `ℹ ${result.message || "已完成"}`;
          }
        } catch (fetchError) {
          summary.textContent = `自动下载未启动：${requestErrorText(fetchError)}`;
        }
      } catch (error) {
        panel.querySelector(".fm-summary").textContent = `复制模型名称失败：${error.message}`;
      }
      return;
    }

    const locateButton = event.target.closest("[data-locate-node]");
    if (locateButton) {
      const packed = String(locateButton.dataset.locateNodes || "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
      const ids = packed.length ? packed : [String(locateButton.dataset.locateNode || "")];
      const outcome = locateReferenceNode(ids, locateButton);
      const summary = panel.querySelector(".fm-summary");
      if (summary && outcome.message) summary.textContent = outcome.message;
      return;
    }

    const browseButton = event.target.closest("[data-quark-browse]");
    if (browseButton) {
      // 统一由脚本打开：这样才能判断是否被浏览器拦截，拦截时降级为复制链接
      event.preventDefault();
      const url = browseButton.dataset.quarkBrowse || "";
      if (!url) {
        panel.querySelector(".fm-summary").textContent = "该来源没有可打开的网盘链接。";
        return;
      }
      // 模型库行会带 share_id：本机存了提取码就拼 ?pwd=，由夸克网页自己校验。
      // 浏览器地址与后端 token 校验用的是同一份码，只是入口不同。
      const shareId = browseButton.dataset.quarkShare || "";
      const openUrl = shareId ? browseUrlOf(url, shareId) : url;
      const pwdState = shareId ? pwdStateOf(shareId) : { kind: "none", verified: null };
      let opened = null;
      try {
        // 注意：不能把 noopener 写进第三个参数——按规范带 noopener 时 window.open 一定返回 null，
        // 会把每次成功打开都误判成“被拦截”，还多复制一次链接。改为打开后手动切断 opener。
        opened = window.open(openUrl, "_blank");
        if (opened) {
          try {
            opened.opener = null;
          } catch {
            // 跨域时写不了 opener，忽略即可（链接本身已带 rel 语义保护）
          }
        }
      } catch {
        opened = null;
      }
      const isQuark = /(^|\.)quark\.cn\//i.test(url);
      if (!opened) {
        copyText(openUrl)
          .then(() => {
            panel.querySelector(".fm-summary").textContent = `浏览器拦截了新窗口：${isQuark ? "夸克" : "来源"}链接已复制，粘贴到地址栏即可打开。`;
          })
          .catch(() => {
            panel.querySelector(".fm-summary").textContent = `无法自动打开，请手动访问：${openUrl}`;
          });
      } else if (pwdState.kind === "set" && pwdState.verified === true) {
        panel.querySelector(".fm-summary").textContent =
          "已在夸克新窗口打开，并带上启动时校验通过的提取码；如果页面仍提示错误，点该行的「提取码」换一个。";
      } else if (pwdState.kind === "set") {
        panel.querySelector(".fm-summary").textContent =
          "已带着本机保存的提取码在夸克新窗口打开（这组码还未联网校验）；如果页面提示错误，点该行的「提取码」换一个。";
      } else if (pwdState.kind === "invalid") {
        panel.querySelector(".fm-summary").textContent =
          "已用「提取码失效」的旧码打开：如果进不去，点该行的「提取码失效」重新输入。";
      } else {
        panel.querySelector(".fm-summary").textContent = isQuark
          ? "已在夸克网盘新窗口打开对应位置；大文件仍需点“用夸克客户端下载”。"
          : "已在新窗口打开模型来源页面。";
      }
      return;
    }

    const controlButton = event.target.closest("[data-download-control]");
    if (controlButton) {
      controlButton.disabled = true;
      try {
        await post(`/findmodels/download/${controlButton.dataset.downloadControl}`, {
          job_id: controlButton.dataset.jobId,
        });
        await refreshDownloadJobs();
      } catch (error) {
        panel.querySelector(".fm-summary").textContent = `下载任务操作失败：${error.message}`;
        controlButton.disabled = false;
      }
      return;
    }

    const nodeRefreshButton = event.target.closest("[data-node-refresh]");
    if (nodeRefreshButton) {
      nodeRefreshButton.disabled = true;
      nodeRefreshButton.textContent = "正在查找…";
      const nodeType = nodeRefreshButton.dataset.nodeRefresh;
      const packageId = nodeRefreshButton.dataset.packageId || "";
      const target = nodeRefreshButton.closest(".fm-item").querySelector(".fm-node-candidates");
      try {
        // 手动重查：先清掉缓存，确保拿到的是这次的结果
        nodeCandidatesCache.delete(`${nodeType}|${packageId}`);
        const payload = await loadNodeCandidates(nodeType, packageId);
        target.innerHTML = nodeCandidatesHtml(
          nodeType,
          payload.candidates,
          payload.githubSearchUrl,
          payload.packageId || packageId,
        );
      } catch (error) {
        nodeRefreshButton.disabled = false;
        nodeRefreshButton.textContent = "重新查找插件";
        panel.querySelector(".fm-summary").textContent = `查找缺失节点插件失败：${error.message}`;
      }
      return;
    }

    // 外部模型库的三个动作共用一套校验：剪切 / 复制走同一个后端函数，只是搬运方式不同
    const transferButton = event.target.closest("[data-external-move], [data-external-copy]");
    if (transferButton) {
      const isCopy = transferButton.hasAttribute("data-external-copy");
      const originalText = transferButton.textContent.trim();
      const verb = isCopy ? "复制" : "剪切";
      const source = isCopy ? transferButton.dataset.externalCopy : transferButton.dataset.externalMove;
      transferButton.disabled = true;
      transferButton.textContent = isCopy ? "正在复制…" : "正在剪切…";
      try {
        const result = await post(isCopy ? "/findmodels/external-copy" : "/findmodels/external-move", {
          source,
          name: transferButton.dataset.name,
          category: transferButton.dataset.category,
        });
        const model = (lastResult?.models || []).find((item) => item.name === transferButton.dataset.name);
        const references = model?.referencing_nodes?.length
          ? model.referencing_nodes
          : [{ node_id: transferButton.dataset.nodeId, widget: transferButton.dataset.widget }];
        for (const reference of references) {
          await applyMatch({
            ...reference,
            name: transferButton.dataset.name,
            match: { name: result.relative_name },
          });
        }
        removeResolvedModel(transferButton.dataset.name);
        panel.querySelector(".fm-summary").textContent = isCopy
          ? `已复制 ${result.relative_name} 到 ${result.category} 模型目录（外部目录里的原文件保留）。`
          : `已剪切 ${result.relative_name} 到 ${result.category} 模型目录。`;
        scheduleScan(0, true);
        scheduleEnrichedScan();
      } catch (error) {
        transferButton.disabled = false;
        transferButton.textContent = originalText;
        panel.querySelector(".fm-summary").textContent = `${verb}模型失败：${externalActionErrorText(error)}`;
      }
      return;
    }

    const revealButton = event.target.closest("[data-external-reveal]");
    if (revealButton) {
      // 只打开资源管理器并选中文件：不改文件、不动目录
      revealButton.disabled = true;
      try {
        const revealed = await post("/findmodels/external-reveal", {
          source: revealButton.dataset.externalReveal,
        });
        panel.querySelector(".fm-summary").textContent =
          `已在资源管理器中定位：${revealed.path || revealButton.dataset.externalReveal}`;
      } catch (error) {
        panel.querySelector(".fm-summary").textContent = `定位文件失败：${externalActionErrorText(error)}`;
      } finally {
        revealButton.disabled = false;
      }
      return;
    }

    const installButton = event.target.closest("[data-node-install]");
    if (installButton) {
      const activityId = installButton.dataset.packageId || installButton.dataset.nodeType;
      const title = installButton.closest(".fm-item")?.querySelector(".fm-item-title strong")?.textContent
        || installButton.dataset.nodeInstall;
      await startPluginInstall({
        nodeType: installButton.dataset.nodeType,
        packageId: installButton.dataset.packageId,
        pluginId: installButton.dataset.nodeInstall,
        title,
        activityKey: activityId,
        button: installButton,
      });
      return;
    }

    const sourceButton = event.target.closest("[data-source]");
    if (sourceButton) {
      sourceButton.disabled = true;
      sourceButton.textContent = "正在获取下载项…";
      const model = lastResult?.models?.find((item) => item.name === sourceButton.dataset.source);
      try {
        if (model) await requestModelSources(model, sourceButton.closest(".fm-item"));
      } finally {
        sourceButton.disabled = false;
        sourceButton.textContent = "查找下载来源";
      }
      return;
    }

    const downloadButton = event.target.closest("[data-download]");
    if (!downloadButton) return;
    downloadButton.disabled = true;
    downloadButton.textContent = "正在下载…";
    try {
      const job = await post("/findmodels/download/start", {
        url: downloadButton.dataset.download,
        quark: downloadButton.dataset.quarkDownload ? JSON.parse(downloadButton.dataset.quarkDownload) : null,
        filename: downloadButton.dataset.filename,
        size: downloadButton.dataset.size || null,
        category: downloadButton.dataset.category,
        node_id: downloadButton.dataset.nodeId,
        widget: downloadButton.dataset.widget,
        original: downloadButton.dataset.original,
      });
      downloadStatuses.set(job.id, job.status);
      downloadButtons.set(job.id, { button: downloadButton });
      downloadButton.textContent = "后台下载中";
      await refreshDownloadJobs();
    } catch (error) {
      downloadButton.disabled = false;
      downloadButton.textContent = "下载失败，重试";
      panel.querySelector(".fm-summary").textContent = `下载失败：${error.message}`;
    }
  });
  // 首次创建面板就先落一次镜像徽标，避免还没扫描时顶部切换入口没有状态
  syncNodeToolbar(panel);
  // 缺失节点列表下方的「工作流识别安装」：事件只在这里接一次
  wireWorkflowInstall(panel);
  // 「插件节点更新」：与「工作流识别安装」并列的独立板块，事件同样只接一次
  wirePluginUpdates(panel);
  return panel;
}

/**
 * 目录列表渲染（外部模型库 / 本地扫描根目录共用）。
 * 路径同时写进 dataset，增删时直接读回来，不额外维护一份全局状态。
 */
function renderFolderList(panel, selector, paths, removeAttr) {
  const box = panel.querySelector(selector);
  if (!box) return;
  const list = Array.isArray(paths) ? paths.filter((item) => typeof item === "string" && item) : [];
  box.dataset.paths = JSON.stringify(list);
  box.innerHTML = list.length
    ? list.map((path, index) => `
      <div class="fm-folder-row">
        <span class="fm-folder-index">${index + 1}</span>
        <code title="${escapeHtml(path)}">${escapeHtml(path)}</code>
        <button class="fm-folder-remove" ${removeAttr}="${index}" title="从列表移除（不会删除磁盘上的文件）">移除</button>
      </div>`).join("")
    : `<span class="fm-folder-empty">还没有添加目录：点下面按钮选择本机文件夹，可添加多个。</span>`;
  const key = selector === "[data-local-roots]" ? "local" : "external";
  folderCounts[key] = list.length;
  folderCountsLoaded.add(key);
  renderFolderEntryNotes(panel);
}

/**
 * 两个并排入口的副标题：外部库显示目录数，本地扫描显示扫描状态（空闲 / 扫描中 / 失败 / 已完成）。
 */
function renderFolderEntryNotes(panel) {
  const externalNote = panel.querySelector('[data-folder-entry-note="external"]');
  if (externalNote && folderCountsLoaded.has("external")) {
    externalNote.textContent = folderCounts.external ? `${folderCounts.external} 个目录` : "未添加目录";
  }
  const localNote = panel.querySelector('[data-folder-entry-note="local"]');
  if (!localNote) return;
  const state = localScanState;
  if (state.status === "running") {
    localNote.textContent = "正在扫描…";
  } else if (state.status === "error") {
    localNote.textContent = "扫描失败，点击重试";
  } else if (state.status === "done") {
    const confirmed = state.ready.length + state.relink.length;
    localNote.textContent = localScanIsStale()
      ? `${folderCounts.local} 个根目录 · 上次结果，工作流已变化`
      : `${folderCounts.local} 个根目录 · 确认 ${confirmed} 项`;
  } else if (folderCountsLoaded.has("local")) {
    localNote.textContent = folderCounts.local ? `${folderCounts.local} 个根目录 · 点击开始扫描` : "未添加目录 · 点击扫描";
  }
  const entry = panel.querySelector('[data-folder-entry="local"]');
  if (entry) entry.classList.toggle("is-running", state.status === "running");
}

/**
 * 切换设置页里两个目录入口的选中态：同一时刻只展开一个面板。
 * 选中态同时落到 class / aria-selected / tabIndex 三处，键盘与读屏工具拿到的状态一致。
 */
function selectFolderSection(panel, name) {
  const key = name === "local" ? "local" : "external";
  panel.querySelectorAll("[data-folder-entry]").forEach((entry) => {
    const active = entry.dataset.folderEntry === key;
    entry.classList.toggle("is-active", active);
    entry.setAttribute("aria-selected", String(active));
    entry.tabIndex = active ? 0 : -1;
  });
  panel.querySelectorAll("[data-folder-panel]").forEach((section) => {
    section.classList.toggle("is-active", section.dataset.folderPanel === key);
  });
  return key;
}

function localScanModelName(item) {
  return String(item?.name || "").split(/[\\/]/).pop() || "";
}

/**
 * 切换「本地扫描目录」入口：只渲染已有结果，绝不发起扫描。
 * 结果由工作流扫描（打开面板 / 工作流变化）自动回填，用户想强制重读磁盘时才点「重新扫描」。
 */
function showLocalSection(panel) {
  if (!panel) return;
  renderLocalScan(panel);
}

function localScanIsStale() {
  // observedWorkflowSignature 由 250ms 的工作流监视器维护，这里读取不产生额外开销
  return Boolean(
    localScanState.status === "done"
    && localScanState.signature
    && observedWorkflowSignature
    && localScanState.signature !== observedWorkflowSignature,
  );
}

function localScanAgeText() {
  const seconds = Math.round((Date.now() - Number(localScanState.at || 0)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
}

/**
 * 本地扫描结果面板：空闲时隐藏，扫描中显示进度，失败给原因 + 重试，成功给四项计数与命中文件名。
 */
function renderLocalScan(panel) {
  if (!panel) return;
  const state = localScanState;
  const box = panel.querySelector("[data-local-scan]");
  renderFolderEntryNotes(panel);
  if (!box) return;
  const roots = state.roots.length;
  const seconds = Number.isFinite(state.seconds) ? `（${state.seconds.toFixed(1)} 秒）` : "";
  if (state.status === "idle") {
    if (!folderCounts.local) {
      box.hidden = true;
      box.className = "fm-local-scan";
      box.setAttribute("aria-busy", "false");
      box.innerHTML = "";
      return;
    }
    // 有目录但还没核查过：给一个明确的入口，不自动扫描
    box.hidden = false;
    box.className = "fm-local-scan";
    box.setAttribute("aria-busy", "false");
    box.innerHTML = `
      <div class="fm-local-scan-head"><span class="fm-local-scan-dot idle"></span><strong>还没有核查这些目录</strong><span>${folderCounts.local} 个根目录</span></div>
      <p class="fm-local-scan-note">点下方「重新扫描」才会遍历磁盘；平时切换入口不会触发扫描，也不会阻塞当前操作。</p>`;
    return;
  }
  box.hidden = false;
  box.className = `fm-local-scan ${state.status}`;
  box.setAttribute("aria-busy", String(state.status === "running"));
  if (state.status === "running") {
    box.innerHTML = `
      <div class="fm-local-scan-head"><span class="fm-local-scan-dot"></span><strong>正在扫描本地目录…</strong><span>${roots ? `遍历 ${roots} 个根目录` : "读取已配置根目录"}</span></div>
      <p class="fm-local-scan-note">逐个递归检查引用节点的模型目录，文件名完全一致且魔数校验通过才会从缺失列表排除。扫描期间可以继续操作，结果回来会自动更新。</p>`;
    return;
  }
  if (state.status === "error") {
    box.innerHTML = `
      <div class="fm-local-scan-head"><span class="fm-local-scan-dot"></span><strong>扫描失败</strong><button class="fm-local-scan-retry" data-action="retry-local-scan">重试</button></div>
      <p class="fm-local-scan-note err">${escapeHtml(state.error || "未知错误")}</p>`;
    const retry = box.querySelector('[data-action="retry-local-scan"]');
    if (retry) retry.onclick = () => void runLocalScan(panel, { force: true });
    return;
  }
  const names = [...state.ready, ...state.relink].map(localScanModelName).filter(Boolean);
  const shown = names.slice(0, 6);
  const stale = localScanIsStale();
  box.innerHTML = `
    <div class="fm-local-scan-head"><span class="fm-local-scan-dot${stale ? " stale" : ""}"></span><strong>扫描完成${seconds}</strong><span>${roots} 个根目录 · ${escapeHtml(localScanAgeText())}</span></div>
    <div class="fm-local-scan-metrics">
      <span><b>${state.ready.length}</b>已确认就绪</span>
      <span><b>${state.relink.length}</b>待改指向</span>
      <span><b>${state.unresolved}</b>仍缺失</span>
      <span><b>${roots}</b>根目录</span>
    </div>
    ${state.fallback
      ? `<p class="fm-local-scan-note warn">当前运行的 ComfyUI 还没有加载本地扫描接口（本次改用完整扫描代替，耗时更长）：重启 ComfyUI 后即可只扫描本地目录。</p>`
      : ""}
    ${stale
      ? `<p class="fm-local-scan-note warn">工作流已变化，以上数字来自上次扫描：点「重新扫描」按当前工作流重新核查。</p>`
      : ""}
    ${names.length
      ? `<p class="fm-local-scan-note">${escapeHtml(shown.join("、"))}${names.length > shown.length ? ` 等 ${names.length} 项` : ""}</p>`
      : `<p class="fm-local-scan-note">这些目录下没有命中当前工作流缺失的文件。</p>`}
    ${roots ? "" : `<p class="fm-local-scan-note warn">还没有配置扫描根目录：点「+ 添加文件夹」选择本机目录后再扫描。</p>`}`;
}

/**
 * 扫描结果回填到设置页：任何一次完整扫描都会带回 local_roots / local_ready / local_relink，
 * 这里把它们转成入口副标题与结果面板的数字，避免用户为了看数字再点一次扫描。
 */
function updateLocalScanState(result, panel) {
  if (!Array.isArray(result?.local_ready) || !Array.isArray(result?.local_roots)) return;
  localScanState = {
    status: "done",
    roots: result.local_roots,
    ready: result.local_ready,
    relink: Array.isArray(result.local_relink) ? result.local_relink : [],
    unresolved: Number.isFinite(result.unresolved) ? result.unresolved : (result.models || []).length,
    seconds: Number(result.timings?.total) || null,
    at: Date.now(),
    error: "",
    // 默认按“快速扫描”记账；scan() 会在拿到结果后按 fresh 标记改写，避免快速扫描被误当成可复用结果
    source: "quick",
    // 本次是不是退回完整扫描得到的（旧进程缺少本地扫描接口）
    fallback: Boolean(result.fallback_full_scan),
    // 记下产生这批结果时的工作流签名，用于判断切到本地面板时结果是否还对新工作流有效
    signature: observedWorkflowSignature || "",
  };
  renderLocalScan(panel);
}

function failLocalScan(panel, message) {
  localScanState = { ...localScanState, status: "error", error: message || "未知错误" };
  renderLocalScan(panel);
}

/**
 * 执行一次本地目录核查。
 *
 * 只在用户显式要求时调用：点「重新扫描」、扫描失败后点「重试」、增删扫描根目录。
 * 切换设置页入口不调用它 —— 那会让每次切换都等一次扫描。
 * 走的是 /findmodels/local-scan：只做工作流解析 + 本地匹配，不查外部库、不联网，
 * 因此比完整扫描快得多（实测 1~2 秒，完整扫描 4~6 秒）。
 */
async function runLocalScan(panel, { force = false } = {}) {
  if (!panel) return;
  if (localScanState.status === "running") {
    // 已经在跑：不叠加请求，保持当前进度
    renderLocalScan(panel);
    return;
  }
  if (!force && localScanState.status === "done" && !localScanIsStale()) {
    renderLocalScan(panel);
    return;
  }
  localScanState = { ...localScanState, status: "running", error: "", source: "pending" };
  renderLocalScan(panel);
  try {
    const request = { ...workflowSnapshot(), fresh: true };
    let result;
    try {
      result = await post("/findmodels/local-scan", request, { timeoutMs: RESCAN_TIMEOUT_MS });
    } catch (error) {
      // 405/404 = 当前进程还没注册本地扫描接口（改了插件但没重启 ComfyUI）。
      // 直接报“扫描失败”对用户没意义，退回完整扫描：慢一些，但功能完整。
      if (!/^40[45]\b/.test(String(error?.message || ""))) throw error;
      const full = await post("/findmodels/scan", { ...request, quick: true }, { timeoutMs: RESCAN_TIMEOUT_MS });
      result = { ...full, fallback_full_scan: true };
    }
    updateLocalScanState(result, panel);
    localScanState = { ...localScanState, source: "fresh", signature: observedWorkflowSignature || "" };
    renderLocalScan(panel);
    if (Array.isArray(result.local_ready) && result.local_ready.length) {
      // 本地确认就绪的模型要从缺失列表移出：让一次快速扫描（不联网）刷新列表，
      // 而不是再跑一遍完整扫描，避免又等一轮外部源查询。
      scheduleScan(0, true);
    }
  } catch (error) {
    failLocalScan(panel, requestErrorText(error));
  }
}

function render(result) {
  const panel = ensurePanel();
  result.models = result.models || [];
  result.summary = { ...result.summary, unresolved: result.models.length };
  lastResult = result;
  const summary = result.summary;
  const pendingNodePackages = (result.missing_node_packages || []).filter((nodePackage) => {
    const nodeType = nodePackage.node_types?.[0] || "";
    return !resolvedNodePackages.has(nodePackage.id) && !resolvedNodePackages.has(nodeType);
  });
  // 勾了「屏蔽已安装插件」：已经克隆到 custom_nodes 的包不再占列表（它们只差一次重启）
  const hiddenInstalledPackages = hideInstalledEnabled(panel)
    ? pendingNodePackages.filter(isInstalledPackage)
    : [];
  const missingNodePackages = hiddenInstalledPackages.length
    ? pendingNodePackages.filter((nodePackage) => !isInstalledPackage(nodePackage))
    : pendingNodePackages;
  const missingNodeCandidates = result.missing_node_candidates || {};
  updateToolbarButton(summary.unresolved + missingNodePackages.length);
  panel.querySelector('[data-tab-count="models"]').textContent = summary.unresolved;
  panel.querySelector('[data-tab-count="nodes"]').textContent = missingNodePackages.length;
  panel.querySelector('[data-section-count="models"]').textContent = summary.unresolved;
  panel.querySelector('[data-section-count="nodes"]').textContent = missingNodePackages.length;
  const scanStatus = panel.querySelector("[data-scan-status]");
  if (scanStatus) {
    const seconds = Number(result.timings?.total);
    const timing = Number.isFinite(seconds) && seconds > 0 ? `（${seconds.toFixed(1)} 秒）` : "";
    scanStatus.textContent = result.quick
      ? `已快速识别${timing}，正在补充外部模型库候选…`
      : `当前工作流扫描完成${timing} · 缺失 ${result.models.length} 项`;
  }
  // 扫描结果带回当前生效的外部目录列表：设置页的多目录列表与服务端保持同步
  if (Array.isArray(result.external_folders)) {
    renderFolderList(panel, "[data-external-folders]", result.external_folders, "data-external-folder-remove");
  }
  // 本地扫描根目录也以服务端为准；随后把本次扫描的命中数量回填到设置页的两个入口
  if (Array.isArray(result.local_roots)) {
    renderFolderList(panel, "[data-local-roots]", result.local_roots, "data-local-root-remove");
  }
  updateLocalScanState(result, panel);
  panel.querySelector(".fm-summary").innerHTML =
    `<span class="fm-summary-ok">✓</span><span>${TAB_SUMMARY_HINTS[activeTab] || TAB_SUMMARY_HINTS.models}</span>`;
  const nodeHtml = missingNodePackages.map((nodePackage) => {
    const nodeType = nodePackage.node_types?.[0] || "";
    const nodeIds = nodePackage.node_ids || [];
    return `
    <article class="fm-item fm-missing">
      <div class="fm-item-title"><span class="fm-status-icon">!</span><strong>${escapeHtml(nodePackage.title)}</strong><span class="fm-badge">${nodePackage.known ? "缺失节点包" : "未知包"}</span></div>
      <div class="fm-meta"><span>${nodePackage.count} 个节点</span>${nodePackage.version ? `<span>${escapeHtml(nodePackage.version)}</span>` : ""}</div>
      <div class="fm-node-types">${(nodePackage.node_types || []).map((item) => `<span>${escapeHtml(item)}</span>`).join("")}</div>
      ${nodeIds[0] ? `<div class="fm-item-actions"><button data-locate-node="${escapeHtml(nodeIds[0])}">定位节点</button></div>` : ""}
      <div class="fm-node-candidates" data-node-candidates="${escapeHtml(nodeType)}">${nodeCandidatesHtml(nodeType, missingNodeCandidates[nodeType] || [], "", nodePackage.known ? nodePackage.id : "")}</div>
    </article>`;
  }).join("");
  const localReady = result.local_ready || [];
  const localReadyHtml = localReady.length
    ? `<div class="fm-local-ready"><strong>✓ 已确认本地就绪 ${localReady.length} 项（已从缺失列表排除）</strong><span>${localReady.map((item) => {
        const shortName = String(item.name || "").split(/[\\/]/).pop();
        const targets = [...new Set((item.references || []).filter((reference) => reference.needs_relink).map((reference) => reference.relative_name))];
        return `${escapeHtml(shortName)}${targets.length ? ` → ${escapeHtml(targets.join("、"))}` : ""}（${formatSize(item.size)}）`;
      }).join("、")}</span><span data-relink-status hidden></span></div>`
    : "";
  const modelsHtml = (result.models || []).map(modelCardHtml).join("");
  // 旁路（mode 4）/ 静音（mode 2）节点上的缺失：不参与这次运行，也不该混进缺失列表催人下载，
  // 但完全不说会让人以为「没识别到」。这里单列一行，附上前几个文件名。
  const inactiveModels = Array.isArray(result.models_inactive) ? result.models_inactive : [];
  const inactiveHtml = inactiveModels.length
    ? `<div class="fm-inactive-models"><strong>另有 ${inactiveModels.length} 项在已旁路 / 静音的节点上</strong><span>${
        inactiveModels.slice(0, 6).map((item) => escapeHtml(String(item.name || "").split(/[\\/]/).pop())).join("、")
      }${inactiveModels.length > 6 ? " 等" : ""}。这些节点本次不参与运行，取消旁路后才需要这些模型。</span></div>`
    : "";
  const noticeHtml = localReady.length ? "" : relinkNoticeHtml();
  panel.querySelector(".fm-model-list").innerHTML = modelsHtml
    ? `${localReadyHtml}${noticeHtml}${inactiveHtml}<div class="fm-table-head fm-model-head"><span>文件名</span><span>类型 / 引用 / 本地候选</span><span>操作</span></div>${modelsHtml}<div class="fm-table-foot">共 ${result.models.length} 项</div>`
    : `${localReadyHtml}${noticeHtml}${inactiveHtml}<div class="fm-empty"><strong>未发现缺失模型</strong><span>当前工作流模型已就绪</span></div>`;
  if (!result.relinkHandled) {
    // 只对服务端刚返回的结果执行一次自动改指向；列表刷新时的重复渲染不再触发
    result.relinkHandled = true;
    relinkConfirmedLocalModels([...localReady, ...(result.local_relink || [])]).then((outcome) => {
      // 改指向成功后节点已经能加载，加载那一刻弹的「缺少所需的模型文件」就成了错的旧状态。
      // 原生提示是加载后一两秒才挂上去的，补两次重试，否则会漏在同一帧前后。
      if (outcome.names?.length) {
        dismissStaleMissingToasts(outcome.names);
        window.setTimeout(() => dismissStaleMissingToasts(outcome.names), 1200);
        window.setTimeout(() => dismissStaleMissingToasts(outcome.names), 2600);
      }
      const status = panel.querySelector("[data-relink-status]");
      if (!status) return;
      if (outcome.relinked) {
        status.hidden = false;
        status.textContent = `已自动把 ${outcome.relinked} 个节点控件改指向本地文件，请检查节点后保存工作流。`
          + (outcome.failures.length ? ` 未能自动改指向：${outcome.failures.join("、")}，请在节点中手动选择。` : "");
      } else if (outcome.failures.length) {
        status.hidden = false;
        status.textContent = `以下引用未能自动改指向，请在节点中手动选择：${outcome.failures.join("、")}`;
      }
    });
  }
  const hiddenInstalledHtml = hiddenInstalledPackages.length
    ? `<div class="fm-node-hidden"><strong>已屏蔽 ${hiddenInstalledPackages.length} 个已安装插件</strong><span>${hiddenInstalledPackages.map((nodePackage) => escapeHtml(nodePackage.title)).join("、")} 已在 custom_nodes 中，重启 ComfyUI 后才会加载。</span></div>`
    : "";
  panel.querySelector(".fm-node-list").innerHTML = nodeHtml
    ? `${hiddenInstalledHtml}<div class="fm-table-head fm-node-head"><span>包名（节点集）</span><span>引用 / 来源</span><span>操作</span></div>${nodeHtml}<div class="fm-table-foot">共 ${missingNodePackages.length} 项</div>`
    : `${hiddenInstalledHtml}<div class="fm-empty"><strong>未发现缺失节点</strong><span>当前工作流节点均已注册</span></div>`;
  // 快速扫描不联网；等富化扫描带回候选后再按需补查，避免同一次打开重复打 GitHub 额度
  if (!result.quick) void autoFillNodeCandidates(missingNodePackages, missingNodeCandidates);
  // 模型来源搜索不再等用户点「查找下载来源」：识别出缺失就开始查，卡片自己长出夸克候选
  autoSearchMissingModels(result.models);
  syncNodeToolbar(panel);
  applyInstallLabels();
  panel.querySelectorAll("[data-apply]").forEach((button) => {
    button.onclick = async () => {
      const model = result.models.find((item) => `${item.node_id}:${item.widget}` === button.dataset.apply);
      if (model && await applyMatchEverywhere(model)) {
        removeResolvedModel(model.name);
        scheduleScan(0, true);
      }
    };
  });
}

async function scan(quiet = false, { quick = false, fresh = false, timeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  const panel = ensurePanel();
  const snapshot = workflowSnapshot();
  const signature = workflowSignature(snapshot);
  // 同一份画布已经有一次扫描在跑：直接复用那次的结果。面板每开一次、按钮每点一次
  // 都会走到这里，没有这道去重就是一次点击叠一个请求（后端每次要扫本地 + 外部库）。
  // 显式「重新扫描」（fresh）必须放行，它本来就是要重算。
  if (!fresh && scanInFlight && scanInFlightSignature === signature) return;
  const requestId = ++scanRequestId;
  // 换了工作流（或首次识别）：上一份结论立刻作废。否则重新识别的 1~2 秒里界面仍写着
  // 「未发现缺失模型」，与节点上的红框 / 缺失提示正相反 —— 这正是「面板不跟着节点走」的观感来源。
  // 顺手把客户端已经能判定的缺失模型先列出来，面板一出现就有内容。
  if (signature !== renderedSignature) markScanPending(panel, snapshot);
  updateToolbarButton(null, "扫描中");
  const scanStatus = panel.querySelector("[data-scan-status]");
  if (scanStatus) {
    scanStatus.textContent = quick
      ? "正在快速识别当前工作流…"
      : fresh ? "正在重新扫描当前工作流（识别本地已下载模型）…" : "正在补充外部模型库候选…";
  }
  if (!quiet && !lastResult) panel.querySelector(".fm-summary").textContent = "正在扫描…";
  scanInFlight = true;
  scanInFlightSignature = signature;
  try {
    const result = await post("/findmodels/scan", { ...snapshot, quick, fresh }, { timeoutMs });
    const currentSignature = workflowSignature(workflowSnapshot());
    if (signature !== currentSignature) {
      // 画布在扫描期间又变了（改指向、节点补齐都会触发）：这份结果作废，必须立刻按新画布补一次。
      // 以前这里直接 return，界面就永远停在「正在快速识别当前工作流…」。
      // 多排的那次会被 scan() 自己的「同签名只跑一份」挡掉，不会多打请求。
      scheduleScan(40, true);
      return;
    }
    // 同签名下有更新的一次在跑：让它收尾，这次不重复渲染
    if (requestId !== scanRequestId) return;
    // 先认这份签名再渲染：卡片取来源缓存、自动搜索的「查过没查过」都按签名区分，
    // 顺序反了会把刚排上队的任务当成上一份画布的残留丢掉。
    if (signature !== activeSignature) {
      activeSignature = signature;
      resetAutoSearch(signature);
    }
    render(result);
    renderedSignature = signature;
    // 标记这批结果是不是“显式重新扫描”来的，并记下对应的工作流签名
    localScanState = { ...localScanState, source: fresh ? "fresh" : "quick", signature };
    if (quick) scheduleEnrichedScan();
    // 服务端已经认得、页面下拉还没跟上的模型：让节点定义重载一次，红框随之消失。
    void syncCombosWithScan(result.models, result.stale_options);
  } catch (error) {
    if (requestId !== scanRequestId) return;
    updateToolbarButton(null, "扫描失败");
    if (scanStatus) scanStatus.textContent = `扫描失败：${requestErrorText(error)}`;
    // 刚才是「识别中」占位：失败要说出失败，不能一直转着让人以为还在算
    const pendingList = panel.querySelector(".fm-model-list .fm-empty-pending");
    if (pendingList) {
      panel.querySelector(".fm-model-list").innerHTML =
        `<div class="fm-empty"><strong>识别当前工作流失败</strong><span>${escapeHtml(requestErrorText(error))}，点「重新扫描」重试。</span></div>`;
      const count = lastResult?.models?.length ?? 0;
      panel.querySelectorAll('[data-tab-count="models"], [data-section-count="models"]').forEach((badge) => {
        badge.textContent = count;
      });
    }
    failLocalScan(panel, `${requestErrorText(error)}`);
  } finally {
    scanInFlight = false;
    scanInFlightSignature = "";
  }
}

function rescanWorkflow() {
  // “重新扫描”= 扫描当前工作流：完整扫描（含外部模型库候选），并强制重读本地文件，
  // 刚下载或刚放进去的模型、嵌套在子目录里的模型都会参与识别。
  window.clearTimeout(enrichTimer);
  attemptedRelinks.clear();
  scan(false, { quick: false, fresh: true, timeoutMs: RESCAN_TIMEOUT_MS });
}

function updateToolbarButton(missing = null, state = null) {
  const button = document.getElementById("find-models-launcher");
  if (!button) return;
  button.textContent = "查找模型";
  button.title = state ? `查找模型：${state}` : `查找模型：未找到 ${missing ?? 0}`;
  button.dataset.missing = String(missing ?? 0);
  button.classList.toggle("has-missing", Number(missing) > 0);
}

function findRunButton() {
  const selectors = [
    "[data-testid='queue-button']",
    "[data-testid='run-button']",
    "button[aria-label*='Queue']",
    "button[aria-label*='Run']",
    "button[title*='Queue']",
    "button[title*='Run']",
  ];
  return selectors.map((selector) => document.querySelector(selector)).find(Boolean);
}

function findPropertyPanelButton() {
  const selectors = [
    "button[aria-label='开关属性面板']",
    "button[title='开关属性面板']",
    "button[aria-label*='属性面板']",
    "button[title*='属性面板']",
    "button[aria-label*='Toggle property panel']",
    "button[title*='Toggle property panel']",
  ];
  const direct = selectors.map((selector) => document.querySelector(selector)).find(Boolean);
  if (direct) return direct;
  return [...document.querySelectorAll("button")].find((button) =>
    ["开关属性面板", "Toggle property panel"].includes(button.textContent?.trim()),
  );
}

function findActiveTasksButton() {
  return [...document.querySelectorAll("button")].find((button) =>
    /(?:\d+\s*个活动任务|\d+\s*active tasks?)/i.test(button.textContent?.trim() || ""),
  );
}

function findTopToolbar() {
  const propertyButton = findPropertyPanelButton();
  if (propertyButton?.parentElement) return propertyButton.parentElement;
  const activeTasksButton = findActiveTasksButton();
  if (activeTasksButton?.parentElement) return activeTasksButton.parentElement;
  const runButton = findRunButton();
  if (runButton?.parentElement) return runButton.parentElement;
  return document.querySelector(
    "[data-testid='topbar'], header, .comfyui-body-top, .comfy-menu, #comfy-menu",
  );
}

function mountToolbarButton() {
  let existing = document.getElementById("find-models-launcher");
  const propertyButton = findPropertyPanelButton();
  const activeTasksButton = findActiveTasksButton();
  const runButton = findRunButton();
  const toolbar = findTopToolbar();

  if (!existing) {
    existing = document.createElement("button");
    existing.id = "find-models-launcher";
    existing.type = "button";
    existing.textContent = "查找模型";
    existing.title = "扫描当前工作流中的缺失模型";
    document.body.appendChild(existing);
  }
  existing.onclick = async () => {
    const panel = ensurePanel();
    const wasOpen = panel.classList.contains("open");
    if (!wasOpen) await openDockedPanel(panel);
    // 打开面板这一步本身不该再等：这份画布的结论已经在屏幕上时直接返回；
    // 正在扫描时先把客户端能判定的缺失模型列出来（面板是同一个 DOM，重绘即可），
    // 只有「没有结论、也没在扫」才真的发一次请求 —— scan() 内部还会再去一次重。
    const snapshot = workflowSnapshot();
    const signature = workflowSignature(snapshot);
    if (!wasOpen && renderedSignature !== signature) markScanPending(panel, snapshot);
    if (renderedSignature === signature && lastResult) return;
    scan(true, { quick: true });
  };

  if (toolbar) {
    existing.classList.remove("toolbar-fallback");
    if (existing.parentElement !== toolbar) {
      if (propertyButton) propertyButton.insertAdjacentElement("beforebegin", existing);
      else if (activeTasksButton) activeTasksButton.insertAdjacentElement("afterend", existing);
      else if (runButton) runButton.insertAdjacentElement("afterend", existing);
      else toolbar.appendChild(existing);
    } else if (propertyButton && existing.nextElementSibling !== propertyButton) {
      propertyButton.insertAdjacentElement("beforebegin", existing);
    } else if (!propertyButton && activeTasksButton && activeTasksButton.nextElementSibling !== existing) {
      activeTasksButton.insertAdjacentElement("afterend", existing);
    }
    return true;
  }

  existing.classList.add("toolbar-fallback");
  if (existing.parentElement !== document.body) document.body.appendChild(existing);
  return false;
}

function watchTopToolbar() {
  mountToolbarButton();
  toolbarObserver?.disconnect();
  toolbarObserver = new MutationObserver(() => mountToolbarButton());
  toolbarObserver.observe(document.body, { childList: true, subtree: true });
}

// ---------------------------------------------------------------------------
// 工作流识别安装：读已保存的工作流文件 → 识别缺失插件 → 批量安装
//
// 与「缺失节点」的区别：那一段只看当前画布；这一段看磁盘上的 .json 文件，
// 因此可以在不打开工作流、不打断手头画布的情况下把插件准备齐。
// 三栏各自只读一处数据：工作流目录 / custom_nodes / 识别结果。
// ---------------------------------------------------------------------------

const WF_SOURCE_LABELS = {
  workflow_package_github: "工作流自带仓库",
  workflow_package_id: "工作流包名",
  comfy_manager_github: "ComfyUI-Manager 映射",
  comfy_manager_node_mapping: "ComfyUI-Manager 映射",
};

function wfErrorText(error) {
  const text = requestErrorText(error);
  // 后端没重启时新接口还是 404：说清楚原因，别让人以为是文件坏了
  if (/\b404\b|Not Found/i.test(text)) return "识别接口还没生效：重启 ComfyUI 后即可使用";
  return text;
}

function wfPanel() {
  return document.getElementById("find-models-panel");
}

function wfSetStatus(text) {
  wfInstall.status = String(text || "");
  const box = wfPanel()?.querySelector("[data-wf-status]");
  if (box) box.textContent = wfInstall.status;
}

function wfSetRow(key, patch) {
  if (!key) return;
  const current = wfInstall.rows.get(key) || {};
  wfInstall.rows.set(key, { ...current, ...patch });
}

function wfStatusOf(nodePackage) {
  const runtime = wfInstall.rows.get(nodePackage.key) || {};
  if (runtime.phase === "precheck") return { tone: "busy", label: "检查中" };
  if (runtime.phase === "installing") {
    return { tone: "busy", label: `安装中 ${Math.round(Number(runtime.percent) || 0)}%` };
  }
  if (runtime.phase === "done") return { tone: "ok", label: "安装完成" };
  if (runtime.phase === "failed") {
    return { tone: "err", label: "失败", title: runtime.message || "安装失败" };
  }
  if (runtime.phase === "skipped") {
    return { tone: "warn", label: "已存在", title: runtime.message || "custom_nodes 里已经有这个插件" };
  }
  if (runtime.assignedTo) {
    return { tone: "info", label: "已在本机", title: `已标记为 ${runtime.assignedTo} 提供` };
  }
  if (nodePackage.status === "installed") {
    const where = (nodePackage.installed_as || []).join("、");
    return { tone: "ok", label: "已安装", title: where ? `custom_nodes 里已有：${where}` : "custom_nodes 里已有" };
  }
  if (nodePackage.status === "pending") {
    return { tone: "todo", label: "待安装", title: nodePackage.repo_url || "" };
  }
  return { tone: "warn", label: "来源未知", title: "没有找到可靠的仓库来源" };
}

function wfPackageName(nodePackage) {
  if (nodePackage.repo) return nodePackage.repo;
  const packageId = String(nodePackage.id || "");
  if (packageId && packageId !== "__unknown__") return packageId;
  const types = nodePackage.node_types || [];
  if (!types.length) return "未知插件";
  const head = types.slice(0, 2).join(" · ");
  return types.length > 2 ? `${head} +${types.length - 2}` : head;
}

function wfPackageSub(nodePackage) {
  const types = nodePackage.node_types || [];
  const parts = [`${types.length} 个节点`];
  if (Number(nodePackage.count) > 1) parts.push(`引用 ${nodePackage.count} 次`);
  if (nodePackage.status === "installed" && (nodePackage.installed_as || []).length) {
    parts.push(`目录：${nodePackage.installed_as.join("、")}`);
  } else if (nodePackage.source && WF_SOURCE_LABELS[nodePackage.source]) {
    parts.push(WF_SOURCE_LABELS[nodePackage.source]);
  }
  return parts.join(" · ");
}

function wfRows() {
  const packages = wfInstall.inspection?.packages || [];
  return packages.map((nodePackage) => {
    const runtime = wfInstall.rows.get(nodePackage.key) || {};
    // 来源未知的项可以「采用备选」：GitHub 搜索出来的候选仓库要用户自己点头才用
    const candidate = runtime.candidate || null;
    const repo = candidate ? String(candidate.id || "") : String(nodePackage.repo || "");
    const repoUrl = candidate ? String(candidate.repo_url || "") : String(nodePackage.repo_url || "");
    const baseStatus = wfStatusOf(nodePackage);
    const status = (!runtime.phase && !runtime.assignedTo && candidate)
      ? { tone: "todo", label: "备选来源", title: repoUrl }
      : baseStatus;
    const checked = typeof runtime.checked === "boolean"
      ? runtime.checked
      : Boolean(candidate) || (nodePackage.status === "pending" && !runtime.assignedTo);
    // 来源未知但有 GitHub 候选时也允许勾选：勾选动作本身就是「采用这条候选」，
    // 和行内「备选」按钮走同一条路。以前这里要求 repoUrl 非空，结果来源未知的行
    // 复选框被 disabled，点在复选框上也只会选中整行，用户看到的就是「勾不上、装不了」。
    const fallback = !repoUrl && (nodePackage.candidates || []).length
      ? nodePackage.candidates[0]
      : null;
    const effectiveUrl = repoUrl || String(fallback?.repo_url || "");
    // 只有「还没装、有来源、没被人工指派」的行可以勾选；安装中/已完成/已存在都锁住
    const phaseLocked = ["precheck", "installing", "done", "skipped"].includes(runtime.phase);
    const enabled = Boolean(effectiveUrl)
      && nodePackage.status !== "installed"
      && !runtime.assignedTo
      && !phaseLocked;
    return {
      key: nodePackage.key,
      name: wfPackageName(nodePackage),
      sub: wfPackageSub(nodePackage),
      tone: status.tone,
      label: status.label,
      statusTitle: status.title || "",
      checked,
      enabled,
      selected: wfInstall.selectedRow === nodePackage.key,
      repo,
      repoUrl,
      effectiveUrl,
      fallback,
      adopted: Boolean(candidate),
      id: String(nodePackage.id || ""),
      known: Boolean(nodePackage.known),
      nodeTypes: (nodePackage.node_types || []).map(String),
      candidates: candidate ? [] : (nodePackage.candidates || []),
      fullTitle: [wfPackageName(nodePackage), (nodePackage.node_types || []).join("、")]
        .filter(Boolean).join("："),
    };
  });
}

function wfTimeText(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value <= 0) return "";
  const date = new Date(value * 1000);
  const pad = (number) => String(number).padStart(2, "0");
  return `${date.getMonth() + 1}月${date.getDate()}日 ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function wfRenderChip(panel) {
  const chip = panel.querySelector("[data-wf-chip]");
  if (!chip) return;
  chip.classList.remove("is-ok", "is-busy", "is-warn");
  if (wfInstall.inspecting) {
    chip.textContent = "识别中…";
    chip.classList.add("is-busy");
    return;
  }
  if (wfInstall.inspectError) {
    chip.textContent = "识别失败";
    chip.classList.add("is-warn");
    return;
  }
  const inspection = wfInstall.inspection;
  if (!inspection) {
    chip.textContent = "未选择工作流";
    return;
  }
  const count = (inspection.packages || []).length;
  const name = inspection.file?.name || "工作流";
  chip.textContent = count ? `${name} · 缺 ${count} 个插件` : `${name} · 没有缺失`;
  chip.title = `${name}：${inspection.node_count || 0} 个节点`;
  if (!count) chip.classList.add("is-ok");
}

function wfRenderWorkflowList(panel) {
  const list = panel.querySelector("[data-wf-workflow-list]");
  if (!list) return;
  const count = panel.querySelector("[data-wf-workflow-count]");
  if (count) count.textContent = String(wfInstall.items.length);
  if (wfInstall.loading && !wfInstall.items.length) {
    list.innerHTML = '<p class="fm-wf-empty">正在读取工作流目录…</p>';
    return;
  }
  if (wfInstall.error) {
    list.innerHTML = `<p class="fm-wf-empty err">${escapeHtml(wfInstall.error)}</p>`;
    return;
  }
  const keyword = wfInstall.search.trim().toLowerCase();
  const items = wfInstall.items.filter((item) => !keyword
    || item.name.toLowerCase().includes(keyword)
    || item.rel.toLowerCase().includes(keyword));
  const outside = wfInstall.selectedPath && !wfInstall.selectedRel
    ? `<button type="button" class="fm-wf-item is-active is-outside" data-wf-workflow=""
         title="${escapeHtml(wfInstall.selectedPath)}"><span>${escapeHtml(wfInstall.selectedPath.split(/[\\\\/]/).pop() || "")}</span><em>外部</em></button>`
    : "";
  if (!items.length) {
    list.innerHTML = outside
      + `<p class="fm-wf-empty">${wfInstall.items.length ? "没有匹配的工作流" : "工作流目录里还没有 .json 文件"}</p>`;
    return;
  }
  list.innerHTML = outside + items.map((item) => {
    const active = !wfInstall.selectedPath && item.rel === wfInstall.selectedRel ? " is-active" : "";
    return `<button type="button" class="fm-wf-item${active}" data-wf-workflow="${escapeHtml(item.rel)}"
      title="${escapeHtml(item.rel)}${item.modified ? ` · ${wfTimeText(item.modified)}` : ""}">
      <span>${escapeHtml(item.name)}</span></button>`;
  }).join("");
}

function wfRenderPluginList(panel) {
  const list = panel.querySelector("[data-wf-plugin-list]");
  if (!list) return;
  const count = panel.querySelector("[data-wf-plugin-count]");
  if (count) count.textContent = String(installedPlugins.count || installedPlugins.items.length);
  if (!installedPlugins.loaded) {
    list.innerHTML = `<p class="fm-wf-empty">${installedPlugins.error ? escapeHtml(installedPlugins.error) : "正在读取插件目录…"}</p>`;
    return;
  }
  const keyword = wfInstall.pluginSearch.trim().toLowerCase();
  const items = installedPlugins.items.filter((plugin) => !keyword
    || plugin.name.toLowerCase().includes(keyword)
    || plugin.repo.toLowerCase().includes(keyword));
  if (!items.length) {
    list.innerHTML = '<p class="fm-wf-empty">没有匹配的插件</p>';
    return;
  }
  list.innerHTML = items.map((plugin) => {
    const active = plugin.name === wfInstall.selectedPlugin ? " is-active" : "";
    const title = [plugin.name, plugin.repo, plugin.disabled ? "已禁用（.disabled）" : ""]
      .filter(Boolean).join(" · ");
    return `<button type="button" class="fm-wf-item${active}" data-wf-plugin="${escapeHtml(plugin.name)}"
      title="${escapeHtml(title)}"><span>${escapeHtml(plugin.name)}</span>${plugin.disabled ? "<em>.disabled</em>" : ""}</button>`;
  }).join("");
}

function wfRenderMissing(panel) {
  const box = panel.querySelector("[data-wf-missing]");
  if (!box) return;
  if (wfInstall.inspecting) {
    box.innerHTML = '<p class="fm-wf-empty">正在识别…（首次识别要查节点来源，稍等几秒）</p>';
    return;
  }
  if (wfInstall.inspectError) {
    box.innerHTML = `<p class="fm-wf-empty err">${escapeHtml(wfInstall.inspectError)}</p>`;
    return;
  }
  if (!wfInstall.inspection) {
    box.innerHTML = '<p class="fm-wf-empty">先在左边选一个工作流，或点「打开其他工作流」</p>';
    return;
  }
  const rows = wfRows();
  if (!rows.length) {
    box.innerHTML = '<p class="fm-wf-empty ok">这个工作流没有缺失插件</p>';
    return;
  }
  box.innerHTML = rows.map((row) => {
    // 没有可靠来源时，把 GitHub 搜索到的第一个候选摆在行内，点一下才采用
    const alternative = (!row.repoUrl && (row.candidates || []).length)
      ? `<button type="button" class="fm-wf-alt" data-wf-alt="${escapeHtml(row.key)}"
           title="GitHub 搜索的候选仓库，采用前请自行确认：${escapeHtml((row.candidates || []).map((item) => item.id).join("、"))}"
         >备选：${escapeHtml(String(row.candidates[0].id || "").split("/").pop() || "")}</button>`
      : "";
    // 已采用候选的行要把来源摆在明面上：勾选就是采用，用户得能看见自己采用了哪个仓库
    const source = row.adopted && row.repoUrl
      ? `<span class="fm-wf-alt is-source" title="当前来源：${escapeHtml(row.repoUrl)}">来源：${escapeHtml(String(row.repoUrl).split("/").filter(Boolean).pop() || "")}</span>`
      : "";
    return `
    <div class="fm-wf-row${row.selected ? " is-selected" : ""}${row.checked ? " is-checked" : ""}"
         data-wf-row="${escapeHtml(row.key)}" title="${escapeHtml(row.fullTitle)}">
      <input type="checkbox" data-wf-check="${escapeHtml(row.key)}"
             ${row.checked ? "checked" : ""} ${row.enabled ? "" : "disabled"}
             aria-label="勾选安装 ${escapeHtml(row.name)}">
      <div class="fm-wf-row-main">
        <strong>${escapeHtml(row.name)}</strong>
        <em>${escapeHtml(row.sub)}</em>
        ${source || alternative}
      </div>
      <span class="fm-wf-badge ${row.tone}" title="${escapeHtml(row.statusTitle)}">${escapeHtml(row.label)}</span>
    </div>`;
  }).join("");
}

function wfMarkScroll(panel) {
  if (!panel) return;
  panel.querySelectorAll(".fm-wf-scroll, .fm-wf-rows").forEach((box) => {
    const scrollable = box.scrollHeight > box.clientHeight + 2;
    box.classList.toggle("is-scrollable", scrollable);
    box.classList.toggle(
      "is-at-end",
      !scrollable || box.scrollTop + box.clientHeight >= box.scrollHeight - 2,
    );
  });
}

function wfRenderFooter(panel) {
  const button = panel.querySelector("[data-wf-install]");
  const status = panel.querySelector("[data-wf-status]");
  if (status) status.textContent = wfInstall.status;
  if (!button) return;
  const pending = wfRows().filter((row) => row.checked && row.enabled).length;
  button.disabled = wfInstall.running || pending === 0;
  button.textContent = wfInstall.running
    ? "安装中…"
    : (pending ? `一键安装缺失插件（${pending}）` : "一键安装缺失插件");
}

function wfSyncControls(panel) {
  const rescue = panel.querySelector("[data-wf-rescue]");
  if (rescue) rescue.checked = rescueModeEnabled(panel);
  const deps = panel.querySelector("[data-wf-deps]");
  if (deps) deps.checked = installDependenciesEnabled(panel);
  const mirror = panel.querySelector("[data-wf-mirror]");
  if (mirror) mirror.value = nodeMirrorKey;
  const toolbarMirror = panel.querySelector("[data-node-mirror]");
  if (toolbarMirror) toolbarMirror.value = nodeMirrorKey;
  // 「插件节点更新」的镜像下拉与上面共用同一份状态：在哪一处改，另一处跟着动
  const updateMirror = panel.querySelector("[data-pu-mirror]");
  if (updateMirror) updateMirror.value = nodeMirrorKey;
}

function wfRenderAll(panel) {
  wfRenderChip(panel);
  wfRenderWorkflowList(panel);
  wfRenderPluginList(panel);
  wfRenderMissing(panel);
  wfRenderFooter(panel);
  wfMarkScroll(panel);
}

async function wfLoadWorkflows({ force = false } = {}) {
  const panel = wfPanel();
  if (!panel || wfInstall.loading) return;
  if (wfInstall.loaded && !force) return;
  wfInstall.loading = true;
  wfInstall.error = "";
  wfRenderWorkflowList(panel);
  try {
    const data = await get("/findnodes/workflows", { timeoutMs: 30000 });
    wfInstall.items = Array.isArray(data.items) ? data.items : [];
    wfInstall.roots = Array.isArray(data.roots) ? data.roots : [];
    wfInstall.loaded = true;
  } catch (error) {
    wfInstall.error = wfErrorText(error);
  } finally {
    wfInstall.loading = false;
    wfRenderAll(panel);
  }
}

async function wfInspect(panel, target) {
  if (!panel || wfInstall.inspecting) return;
  wfInstall.inspecting = true;
  wfInstall.inspectError = "";
  wfInstall.inspection = null;
  wfInstall.rows.clear();
  wfSetStatus("正在识别缺失插件…");
  wfRenderAll(panel);
  try {
    const data = await post("/findnodes/workflow/inspect", target, { timeoutMs: 180000 });
    if (!data || data.ok === false) throw new Error(data?.message || "识别失败");
    wfInstall.inspection = data;
    const file = data.file || {};
    if (file.rel) {
      wfInstall.selectedRel = file.rel;
      wfInstall.selectedPath = "";
    } else if (file.path) {
      wfInstall.selectedPath = file.path;
      wfInstall.selectedRel = "";
    }
    const packages = data.packages || [];
    // 不默认选中任何一行：选中态是「要给谁指派来源」的开关，自动选中会让第一次点击变成取消
    wfInstall.selectedRow = "";
    const missing = packages.filter((item) => item.status !== "installed").length;
    wfSetStatus(packages.length
      ? `识别完成：${data.node_count || 0} 个节点里有 ${missing} 个插件缺失${packages.length - missing ? `，${packages.length - missing} 个已安装` : ""}`
      : `识别完成：${data.node_count || 0} 个节点都用本机已有的插件`);
  } catch (error) {
    wfInstall.inspectError = wfErrorText(error);
    wfSetStatus(`识别失败：${wfInstall.inspectError}`);
  } finally {
    wfInstall.inspecting = false;
    wfRenderAll(panel);
    wfHintForSelection(panel);
  }
}

function wfHintForSelection(panel) {
  const hint = panel?.querySelector("[data-wf-plugin-hint]");
  if (!hint) return;
  const selected = wfRows().find((row) => row.selected);
  if (!selected) {
    hint.textContent = "本机 custom_nodes 里的插件。先点右侧缺失项，再点插件，即可标记「由该插件提供」。";
    return;
  }
  hint.textContent = `已选中「${selected.name}」：点下面任一个插件，即可把它标记为「该插件已在本机提供」。`;
}

async function wfSelectWorkflow(panel, rel) {
  if (!panel) return;
  if (wfInstall.running) {
    wfSetStatus("正在安装，等这一轮结束再切换工作流");
    return;
  }
  if (!rel) return;
  wfInstall.selectedRel = rel;
  wfInstall.selectedPath = "";
  wfInstall.selectedRow = "";
  wfRenderWorkflowList(panel);
  await wfInspect(panel, { rel });
}

async function wfPickWorkflow(panel) {
  if (!panel || wfInstall.inspecting) return;
  wfSetStatus("正在打开文件选择框…");
  try {
    const data = await post("/findnodes/workflows/pick", {}, { timeoutMs: 300000 });
    if (!data?.ok) throw new Error(data?.message || "没有选中文件");
    if (data.canceled) {
      wfSetStatus("已取消选择工作流");
      return;
    }
    wfInstall.selectedPath = data.path || "";
    wfInstall.selectedRel = data.rel || "";
    wfInstall.selectedRow = "";
    wfRenderWorkflowList(panel);
    await wfInspect(panel, data.rel ? { rel: data.rel } : { path: data.path });
  } catch (error) {
    wfSetStatus(`打开工作流失败：${wfErrorText(error)}`);
  }
}

async function wfRefreshAll(panel) {
  if (!panel || wfInstall.running) return;
  wfSetStatus("正在刷新工作流与插件目录…");
  await loadInstalledPlugins({ force: true });
  await wfLoadWorkflows({ force: true });
  wfRenderAll(panel);
  if (wfInstall.selectedRel) await wfInspect(panel, { rel: wfInstall.selectedRel });
  else if (wfInstall.selectedPath) await wfInspect(panel, { path: wfInstall.selectedPath });
}

function wfAssignPlugin(panel, name) {
  const plugin = installedPlugins.items.find((item) => item.name === name);
  wfInstall.selectedPlugin = name;
  const hint = panel.querySelector("[data-wf-plugin-hint]");
  const row = wfRows().find((item) => item.selected);
  const detail = [name, plugin?.repo, plugin?.disabled ? "已禁用" : ""].filter(Boolean).join(" · ");
  if (!row) {
    if (hint) hint.textContent = `${detail}；先在右侧点中一个缺失项，再点插件就能标记来源。`;
    wfRenderPluginList(panel);
    return;
  }
  const runtime = wfInstall.rows.get(row.key) || {};
  if (runtime.phase === "installing" || runtime.phase === "precheck") {
    if (hint) hint.textContent = "这一项正在安装，等它结束再指派来源。";
    wfRenderPluginList(panel);
    return;
  }
  wfSetRow(row.key, { assignedTo: name, checked: false, candidate: null });
  wfSetStatus(`已标记「${row.name}」由 ${name} 提供；若节点仍然缺失，重启 ComfyUI 后再试`);
  wfRenderPluginList(panel);
  wfRenderMissing(panel);
  wfRenderFooter(panel);
  wfHintForSelection(panel);
}

async function wfWaitJob(jobId, key, timeoutMs = 1800000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    await new Promise((resolve) => window.setTimeout(resolve, 700));
    let data;
    try {
      data = await get("/findnodes/install/jobs", { timeoutMs: 20000 });
    } catch (error) {
      continue; // 后端重启期间轮询失败不作结论
    }
    const job = (data.jobs || []).find((item) => item.id === jobId);
    if (!job) return null;
    const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
    if (job.status === "running" || job.status === "queued") {
      wfSetRow(key, { phase: "installing", percent, message: job.message || "" });
      const panel = wfPanel();
      if (panel) {
        wfRenderMissing(panel);
        wfRenderFooter(panel);
      }
      wfSetStatus(`${job.title || "插件"}：${job.stage_label || job.message || "安装中"} ${percent}%`);
      continue;
    }
    if (job.status === "completed" || job.status === "failed") return job;
  }
  return null;
}

async function wfInstallChecked(panel) {
  if (!panel || wfInstall.running) return;
  // 来源未知但已勾选的行：批量安装时统一采用候选仓库，不再要求用户回头逐行点「备选」
  const targets = wfRows()
    .filter((row) => row.checked && row.enabled)
    .map((row) => {
      if (row.repoUrl || !row.fallback) return row;
      wfSetRow(row.key, { candidate: row.fallback, checked: true, assignedTo: null });
      return {
        ...row,
        repoUrl: String(row.fallback.repo_url || ""),
        repo: String(row.fallback.id || ""),
        adopted: true,
      };
    })
    .filter((row) => Boolean(row.repoUrl));
  if (!targets.length) {
    wfSetStatus("没有勾选可安装的插件");
    wfRenderFooter(panel);
    return;
  }
  wfInstall.running = true;
  // 让 finishPluginInstall 跳过逐个热加载：整批装完统一激活一次，避免反复重扫
  bulkInstallInProgress = true;
  const activations = [];
  const failures = [];
  let done = 0;
  wfSetStatus(`准备安装 ${targets.length} 个插件…`);
  wfRenderAll(panel);
  try {
    for (let index = 0; index < targets.length; index += 1) {
      const row = targets[index];
      wfSetRow(row.key, { phase: "precheck", percent: 0 });
      wfSetStatus(`正在检查 ${row.name}（${index + 1}/${targets.length}）`);
      wfRenderAll(panel);
      let check = null;
      try {
        check = await precheckInstall({
          node_type: row.nodeTypes[0] || "",
          package_id: row.known ? row.id : "",
          repo_url: row.repoUrl,
        });
      } catch (error) {
        // 预检本身失败不拦人：安装接口里还有同一套判重
      }
      if (check?.blocking) {
        wfSetRow(row.key, { phase: "skipped", message: `已存在：${installConflictSummary(check)}` });
        wfRenderAll(panel);
        continue;
      }
      let job = null;
      try {
        job = await startPluginInstall({
          nodeType: row.nodeTypes[0] || "",
          packageId: row.known ? row.id : "",
          pluginId: row.repo,
          repoUrl: row.repoUrl,
          title: row.name,
          activityKey: `wf:${row.key}`,
          button: null,
          overwrite: false,
        });
      } catch (error) {
        job = null;
      }
      if (!job) {
        const message = installCancelledByUser ? "已存在，未创建重复目录" : "安装任务未能启动";
        wfSetRow(row.key, { phase: "failed", message });
        failures.push(`${row.name}：${message}`);
        wfRenderAll(panel);
        continue;
      }
      const finished = await wfWaitJob(job.id, row.key);
      if (!finished) {
        wfSetRow(row.key, { phase: "failed", message: "等待安装结果超时" });
        failures.push(`${row.name}：等待超时，请到「下载任务」查看`);
      } else if (finished.status === "completed") {
        wfSetRow(row.key, { phase: "done", percent: 100 });
        done += 1;
        activations.push({
          path: finished.result?.path || "",
          nodeTypes: row.nodeTypes,
          title: row.name,
        });
      } else {
        const message = finished.message || finished.error || "安装失败";
        wfSetRow(row.key, { phase: "failed", message });
        failures.push(`${row.name}：${message}`);
      }
      wfRenderAll(panel);
    }
  } finally {
    bulkInstallInProgress = false;
    wfInstall.running = false;
  }
  wfSetStatus(`本轮结束：安装 ${done} 个${failures.length ? `，失败 ${failures.length} 个（${failures[0]}）` : ""}`);
  await loadInstalledPlugins({ force: true });
  wfRenderAll(panel);
  if (activations.length) {
    const outcome = await activateInstalledPlugins(activations, { panel });
    if (outcome?.text) wfSetStatus(`本轮结束：安装 ${done} 个 · ${outcome.text}`);
  }
  // 重新识别：装好的项会变成「已安装」或直接消失，勾选状态跟着归零
  if (wfInstall.selectedRel) await wfInspect(panel, { rel: wfInstall.selectedRel });
  else if (wfInstall.selectedPath) await wfInspect(panel, { path: wfInstall.selectedPath });
  scheduleScan(0, true);
}

// ---------------------------------------------------------------------------
// 插件节点更新：custom_nodes 里的 Git 插件扫描 / 检查 / 更新 / 切换版本 / 卸载（真删）
//
// 所有网络操作（git fetch、merge、checkout）都拆成「起任务 + 轮询」：
// 一百多个插件逐个 fetch 要几分钟，一次性请求必然撞上前端 60 秒超时。
// ---------------------------------------------------------------------------

const PU_STATUS_TONE = {
  unknown: "todo",
  latest: "ok",
  update: "warn",
  ahead: "info",
  dirty: "warn",
  blocked: "warn",
  error: "err",
  disabled: "muted",
  self: "muted",
  busy: "busy",
};

const puState = {
  loaded: false,
  loading: false,
  error: "",
  root: "",
  plugins: [],
  keyword: "",
  onlyUpdates: false,
  dataMode: false,
  selected: "",
  plan: [],
  // 批量选择：selectMode 打开勾选列，checked 存被勾中的目录名
  selectMode: false,
  checked: [],
  running: false,
  jobId: "",
  jobKind: "",
  jobTargets: [],
  progress: 0,
  status: "插件扫描完成",
  gitNote: "",
  gitTone: "",
};
let puTimer = 0;
let puUninstallTimer = 0;
let puSearchTimer = 0;

async function puLoad(panel, { force = false } = {}) {
  if (puState.loading) return;
  if (puState.loaded && !force) return;
  puState.loading = true;
  puSetStatus(panel, "正在读取插件目录…");
  try {
    const data = await get("/findmodels/plugin-updates", { timeoutMs: 30000 });
    puState.plugins = Array.isArray(data.plugins) ? data.plugins : [];
    puState.root = String(data.root || "");
    puState.loaded = true;
    puState.error = "";
    puSetStatus(panel, `插件扫描完成 · ${data.count || puState.plugins.length} 个目录，其中 ${data.git_count || 0} 个 Git 仓库`);
  } catch (error) {
    // 前端随页面加载就生效、后端要重启才生效：只说「读取失败」会让人以为是目录问题
    puState.error = error?.status === 404
      ? "后端还没有插件更新接口：重启 ComfyUI 让 1.47.0 的后端生效"
      : requestErrorText(error);
    puState.loaded = false;
    puSetStatus(panel, puState.error);
  } finally {
    puState.loading = false;
  }
  puRender(panel);
}

function puVisiblePlugins() {
  const keyword = puState.keyword.trim().toLowerCase();
  return puState.plugins.filter((plugin) => {
    // 「仅显示有更新」只认 has_update / status==="update" 这一个判据：
    // 带上 ahead（本地领先）会把「远端没有新提交」的插件也塞进来，与状态胶囊自相矛盾
    if (puState.onlyUpdates && !puIsUpdatable(plugin)) return false;
    if (!keyword) return true;
    // 与「官方插件市场」同一套口径：插件名 / 目录名 / 仓库名 / 节点名都能搜。
    // 节点名来自后端下发的 plugin.nodes（NODE_CLASS_MAPPINGS 反查所属目录）。
    return String(plugin.name || "").toLowerCase().includes(keyword)
      || String(plugin.repo || "").toLowerCase().includes(keyword)
      || String(plugin.directory || "").toLowerCase().includes(keyword)
      || (Array.isArray(plugin.nodes)
        && plugin.nodes.some((node) => String(node).toLowerCase().includes(keyword)));
  });
}

// 「可更新」的唯一判据：检查过远端、且落后于上游。行状态、筛选、批量选择、批量更新全用它
function puIsUpdatable(plugin) {
  if (!plugin || plugin.self || plugin.disabled) return false;
  if (plugin.has_update === true) return true;
  if (plugin.has_update === false) return false;
  return plugin.status === "update";
}

function puUpdatablePlugins() {
  return puState.plugins.filter((plugin) => puIsUpdatable(plugin));
}

function puCheckedPlugins() {
  const set = new Set(puState.checked);
  return puState.plugins.filter((plugin) => set.has(plugin.directory) && puIsUpdatable(plugin));
}

function puSetChecked(directory, checked) {
  const next = new Set(puState.checked);
  if (checked) next.add(directory);
  else next.delete(directory);
  puState.checked = [...next];
}

function puPruneChecked() {
  const allowed = new Set(puUpdatablePlugins().map((plugin) => plugin.directory));
  puState.checked = puState.checked.filter((directory) => allowed.has(directory));
}

function puSetStatus(panel, text) {
  puState.status = String(text || "");
  const slot = panel.querySelector("[data-pu-status]");
  if (slot) slot.textContent = puState.status;
}

function puSetGitNote(panel, note, tone = "") {
  puState.gitNote = String(note || "");
  puState.gitTone = tone;
  const slot = panel.querySelector("[data-pu-git]");
  if (!slot) return;
  slot.textContent = puState.gitNote;
  slot.className = `fm-pu-git${tone ? ` is-${tone}` : ""}`;
}

function puChip(panel, text, tone = "") {
  const chip = panel.querySelector("[data-pu-chip]");
  if (!chip) return;
  chip.textContent = text;
  chip.className = `fm-pu-chip${tone ? ` is-${tone}` : ""}`;
}

function puRender(panel) {
  if (!panel) return;
  const box = panel.querySelector("[data-pu-rows]");
  if (!box) return;
  puPruneChecked();
  const table = panel.querySelector("[data-pu-table]");
  if (table) table.classList.toggle("is-select", puState.selectMode);
  const rows = puVisiblePlugins();
  // 计数与筛选、批量选择共用 puIsUpdatable，避免「表头说 3 个可更新、筛出来 5 行」
  const updates = puUpdatablePlugins().length;
  const unchecked = puState.plugins.filter(
    (plugin) => !plugin.checked && plugin.git && !plugin.self && !plugin.disabled,
  ).length;
  puChip(
    panel,
    puState.running
      ? "任务进行中"
      : puState.error
        ? "读取失败"
        : `${puState.plugins.length} 个插件${updates ? ` · ${updates} 个可更新` : unchecked ? ` · ${unchecked} 个待检查` : ""}`,
    puState.running ? "busy" : puState.error ? "warn" : "",
  );
  puRenderCheckHead(panel);

  if (!puState.plugins.length) {
    // 首次打开页签时清单还没回来，不能直接说「没有插件」——那会让用户以为扫到了空目录
    const waiting = puState.loading || (!puState.loaded && !puState.error);
    box.innerHTML = `<p class="fm-pu-empty">${waiting ? "正在读取…" : (puState.error || "custom_nodes 里没有可列出的插件目录")}</p>`;
  } else if (!rows.length) {
    // 「仅显示有更新」刚勾上时表必然是空的：要说清是「还没检查」还是「确实没有」
    const hint = puState.onlyUpdates
      ? (unchecked
        ? `还没有检查过更新：先点「检查全部更新」（${unchecked} 个插件待检查）`
        : "所有插件都是最新的，没有可更新项")
      : "没有匹配的插件";
    box.innerHTML = `<p class="fm-pu-empty">${hint}</p>`;
  } else {
    box.innerHTML = rows.map((plugin) => {
      const tone = PU_STATUS_TONE[plugin.status] || "todo";
      const selected = plugin.directory === puState.selected ? " is-selected" : "";
      const planned = puState.plan.includes(plugin.directory) ? " is-planned" : "";
      const checked = puState.checked.includes(plugin.directory);
      // 正在更新的这一行还没拿到结果：状态先显示「更新中…」，不要停在旧文案上
      const busy = puState.running
        && puState.jobTargets.includes(plugin.directory)
        && !plugin.checked
        ? " is-busy"
        : "";
      const updatable = puIsUpdatable(plugin);
      const url = String(plugin.url || "");
      const nodeCount = Number(plugin.node_count) || (plugin.nodes || []).length;
      const nodeNote = nodeCount
        ? `节点 ${nodeCount} 个：${(plugin.nodes || []).slice(0, MARKET_NODE_LIMIT).join("、")}`
          + `${nodeCount > MARKET_NODE_LIMIT ? " 等" : ""}`
        : "";
      const detail = puState.dataMode
        ? `<em>${escapeHtml(plugin.directory || "")}${plugin.branch ? ` · ${escapeHtml(plugin.branch)}` : ""}${plugin.requirements ? " · requirements" : ""}${nodeCount ? ` · ${nodeCount} 节点` : ""}${plugin.self ? " · 自身" : ""}</em>`
        : "";
      // 1.49.5：被挡住的行只报「未知」。本地改动 / 同名未跟踪文件让「这次能不能装上」
      // 无法判定，界面不再回放具体文件名与计数——明细留在任务结果与日志里，
      // 既不给用户过期结论，也不会把状态列挤成省略号。
      const unknownState = plugin.status === "blocked";
      const dirtyNote = !unknownState && (plugin.dirty_files || []).length
        ? `本地改动：${plugin.dirty_files.slice(0, 4).join("、")}`
        : "";
      const statusText = busy ? "更新中…" : (unknownState ? "未知" : (plugin.status_text || "未知"));
      // 状态列按参照样式只留一个短词：落后多少、几个本地改动全部进 tooltip
      const lagNote = Number(plugin.behind) > 0 ? `落后 ${plugin.behind} 个提交` : "";
      const stateTone = busy ? "busy" : tone;
      const stateExtra = !busy && plugin.status === "update" ? " is-update" : "";
      const mark = puState.selectMode
        ? `<span class="fm-pu-cell-check">
             <input type="checkbox" data-pu-check="${escapeHtml(plugin.directory || "")}"
                    ${checked ? "checked" : ""} ${updatable ? "" : "disabled"}
                    aria-label="选择 ${escapeHtml(plugin.name || plugin.directory || "")}">
           </span>`
        : "";
      return `
      <div class="fm-pu-row${selected}${planned}${busy}${checked ? " is-checked" : ""}${updatable ? " is-update" : " is-locked"}"
           role="button" tabindex="0" data-pu-row="${escapeHtml(plugin.directory || "")}"
           aria-disabled="${updatable ? "false" : "true"}"
           title="${escapeHtml([plugin.name, nodeNote, url, statusText, lagNote, unknownState ? "" : plugin.message, dirtyNote].filter(Boolean).join(" · "))}">
        ${mark}
        <span class="fm-pu-name"><strong>${escapeHtml(plugin.name || plugin.directory || "")}</strong>${detail}</span>
        <span class="fm-pu-url" title="${escapeHtml(url)}">${url ? escapeHtml(url) : "—"}</span>
        <span class="fm-pu-ver">${escapeHtml(plugin.version || "未知")}</span>
        <span class="fm-pu-date">${escapeHtml(plugin.date || "未知")}</span>
        <span class="fm-pu-state is-${stateTone}${stateExtra}" title="${escapeHtml(lagNote || statusText)}">${escapeHtml(statusText)}</span>
      </div>`;
    }).join("");
  }
  puRenderSelect(panel);
  puRenderProgress(panel);
  puSyncButtons(panel);
}

// 表头勾选框只统计「当前可见且可更新」的行：被关键词筛掉的行不该被全选带走
function puRenderCheckHead(panel) {
  const input = panel.querySelector("[data-pu-check-all-rows]");
  if (!input) return;
  const visible = puVisiblePlugins().filter((plugin) => puIsUpdatable(plugin));
  const checkedVisible = visible.filter((plugin) => puState.checked.includes(plugin.directory)).length;
  input.checked = visible.length > 0 && checkedVisible === visible.length;
  input.indeterminate = checkedVisible > 0 && checkedVisible < visible.length;
  input.disabled = !visible.length || puState.running;
  input.title = visible.length
    ? `全选可更新的插件（${checkedVisible}/${visible.length}）`
    : "当前列表没有可更新的插件";
}

function puRenderSelect(panel) {
  const select = panel.querySelector("[data-pu-select]");
  if (!select) return;
  const options = [`<option value="">选择插件（${puState.plugins.length}）</option>`]
    .concat(puState.plugins.map((plugin) => `<option value="${escapeHtml(plugin.directory || "")}">${escapeHtml(plugin.name || plugin.directory || "")}${plugin.disabled ? "（已停用）" : ""}</option>`));
  select.innerHTML = options.join("");
  select.value = puState.selected || "";
}

function puRenderProgress(panel) {
  const wrap = panel.querySelector("[data-pu-progress]");
  if (!wrap) return;
  wrap.hidden = !puState.running;
  const fill = panel.querySelector("[data-pu-progress-fill]");
  const percent = panel.querySelector("[data-pu-progress-percent]");
  const track = panel.querySelector(".fm-pu-progress-track");
  const value = Math.max(0, Math.min(100, Math.round(Number(puState.progress) || 0)));
  if (fill) fill.style.width = `${value}%`;
  if (percent) percent.textContent = `${value}%`;
  if (track) track.setAttribute("aria-valuenow", String(value));
}

function puSelectedPlugin() {
  return puState.plugins.find((plugin) => plugin.directory === puState.selected) || null;
}

// 底部「更新」的目标：勾选态下用勾选列，否则用下拉框 / 点行选中的那一个。
// 勾选态优先是有意的——这时点行是切换勾选而不是改 selected，残留的 selected
// 会指向一个用户以为没选中的插件，拿它当目标就会更新错对象。
function puUpdateTargets() {
  if (puState.selectMode) {
    const checked = puCheckedPlugins();
    if (checked.length) return checked.map((plugin) => plugin.directory);
  }
  const plugin = puSelectedPlugin();
  return plugin && !plugin.self && !plugin.disabled ? [plugin.directory] : [];
}

function puSyncButtons(panel) {
  const plugin = puSelectedPlugin();
  const blocked = !plugin || puState.running;
  // 「已停用」不是「不可操作」：卸载就是删掉 .disabled 目录，切换版本只碰 git，
  // 两者都不需要插件被加载。把 disabled 也算进禁用条件，按钮会变成真 disabled，
  // 而浏览器对 disabled 按钮不派发 click —— 表现正是「点卸载完全没反应」。
  // 唯一必须挡住的是「自己」：把正在运行的自身目录改名会当场打断模块。
  const selfBlocked = !plugin || plugin.self || puState.running;
  const set = (selector, disabled) => {
    const button = panel.querySelector(selector);
    if (button) button.disabled = disabled;
  };
  const label = (selector, text) => {
    const button = panel.querySelector(selector);
    if (button && button.textContent !== text) button.textContent = text;
  };
  // 「更新」既作用于单行也作用于勾选列。只按 selfBlocked 判定的话，勾了一批
  // 却没选行时按钮是 disabled，而浏览器对 disabled 按钮根本不派发 click，
  // 表现就是「点了没反应」，后面的 onclick 也不会执行。
  const updateTargets = puUpdateTargets();
  set("[data-pu-update]", puState.running || !updateTargets.length);
  set("[data-pu-switch]", selfBlocked);
  set("[data-pu-uninstall]", selfBlocked);
  set("[data-pu-check-current]", blocked);
  set("[data-pu-check-all]", puState.running);
  set("[data-pu-refresh]", puState.running);
  set("[data-pu-plan]", puState.running);
  // 「批量选择更新」：有可更新项才可点；勾选态下改名为「更新已选（N）」，再点即执行
  const updatable = puUpdatablePlugins().length;
  const checkedCount = puCheckedPlugins().length;
  set("[data-pu-batch]", puState.running || (!updatable && !checkedCount));
  label("[data-pu-batch]", checkedCount ? `更新已选（${checkedCount}）` : "批量选择更新");
  // 运行中把按钮文字切成进行时，与参考页「检查中…」一致
  label("[data-pu-check-all]", puState.running && puState.jobKind === "check" ? "检查中…" : "检查全部更新");
  // 勾选态下把数量写进按钮，和工具条上的「更新已选（N）」保持同一口径
  const checkedForLabel = puCheckedPlugins().length;
  const updateLabel = puState.running && puState.jobKind === "update"
    ? "更新中…"
    : (puState.selectMode && checkedForLabel ? `更新已选（${checkedForLabel}）` : "更新");
  label("[data-pu-update]", updateLabel);
  const deps = panel.querySelector("[data-pu-deps]");
  if (deps) deps.checked = installDependenciesEnabled(panel);
  const mirror = panel.querySelector("[data-pu-mirror]");
  if (mirror) mirror.value = nodeMirrorKey;
}

function puSelectPlugin(panel, directory) {
  // 点行 = 选中这一行，再点一次不取消。
  // 原来的切换语义会把人带进坑里：点第二下把选中清空，紧跟着「切换版本 / 更新」一起变灰，
  // 看上去就是「点了没反应」（1.49.1 修的就是这类按钮恒灰）。取消选中走「选择插件」下拉的空选项。
  const next = String(directory || "");
  if (!next || next === puState.selected) return;
  puState.selected = next;
  puRender(panel);
}

function puApplyJob(panel, job) {
  if (!job) return;
  puState.progress = Number(job.progress) || 0;
  if (job.message) puSetStatus(panel, job.message);
  const results = job.results || {};
  for (const [directory, result] of Object.entries(results)) {
    const plugin = puState.plugins.find((item) => item.directory === directory);
    if (!plugin) continue;
    if (result.version) plugin.version = result.version;
    if (result.date) plugin.date = result.date;
    if (result.status) plugin.status = result.status;
    if (result.status_text) plugin.status_text = result.status_text;
    // 结果回来即视为「检查过」：筛选与「可更新」计数必须立刻跟着变
    plugin.checked = true;
    if (typeof result.behind === "number") {
      plugin.behind = result.behind;
      // behind 才是唯一判据：blocked 是「确实落后，但被本地改动挡住装不上」，
      // 若因此判它已最新，红标会消失、也勾不上，用户会以为不用更新了。
      plugin.has_update = result.behind > 0;
    } else if (result.status === "update") {
      plugin.has_update = true;
    } else if (["latest", "ahead", "disabled", "self"].includes(result.status)) {
      plugin.has_update = false;
    }
    // error 且没有 behind 时保持原判据：检查/拉取失败说明「不知道」，
    // 不能当成「没有更新」
    if (Array.isArray(result.dirty_files)) plugin.dirty_files = result.dirty_files;
    plugin.message = result.message || plugin.message || "";
  }
  puRender(panel);
}

async function puPoll(panel, jobId) {
  window.clearTimeout(puTimer);
  try {
    const data = await get(`/findmodels/plugin-updates/job?id=${encodeURIComponent(jobId)}`, { timeoutMs: 20000 });
    if (data.status === "missing") {
      puState.running = false;
      puSetStatus(panel, "任务已过期，请重新操作");
      puRender(panel);
      return;
    }
    puApplyJob(panel, data.job);
    if (["queued", "running"].includes(data.status)) {
      puTimer = window.setTimeout(() => void puPoll(panel, jobId), 500);
      return;
    }
    puState.running = false;
    puState.jobId = "";
    puState.jobKind = "";
    puState.jobTargets = [];
    if (data.job?.kind === "update") {
      // 更新成功的行已不再「可更新」，从计划与勾选里去掉；
      // 但 blocked / 失败的行仍然落后上游，一并清掉会逼用户重新勾一遍，
      // 那又是「点了没反应」的变种。只保留还能更新的那些。
      puState.plan = [];
      puState.checked = puState.checked.filter((directory) => {
        const plugin = puState.plugins.find((item) => item.directory === directory);
        return Boolean(plugin) && puIsUpdatable(plugin);
      });
      puState.selectMode = puState.selectMode && puState.checked.length > 0;
    }
    const note = String(data.job?.note || "");
    const failed = data.status === "failed"
      || Object.values(data.job?.results || {}).some((item) => ["error", "blocked"].includes(item.status));
    puSetGitNote(panel, note || (data.status === "failed" ? "任务失败" : ""), failed ? "warn" : "ok");
    puRender(panel);
    // 卸载会删目录，目录清单必须重新读一遍；其余任务把结果留在行里即可。
    // 但 puLoad 会把状态栏刷成「插件扫描完成 · N 个目录」——那句话恰好把刚拿到的
    // 卸载结论冲掉，用户点完卸载只看到一句和卸载无关的扫描摘要，于是又变成
    // 「点了没反应」。读盘结束后把结论补回状态栏。
    if (data.job?.kind === "uninstall") {
      const conclusion = String(data.job?.message || "");
      puState.loaded = false;
      await puLoad(panel, { force: true });
      if (conclusion) puSetStatus(panel, conclusion);
    }
  } catch (error) {
    puState.running = false;
    puSetStatus(panel, `获取任务进度失败：${requestErrorText(error)}`);
    puRender(panel);
  }
}

async function puStart(panel, kind, names, extra = {}) {
  const list = (names || []).filter(Boolean);
  if (!list.length) {
    puSetStatus(panel, "先选一个插件，或先勾一批插件");
    return;
  }
  if (puState.running) return;
  const deps = panel.querySelector("[data-pu-deps]");
  const preserve = panel.querySelector("[data-pu-preserve]");
  puState.running = true;
  puState.progress = 0;
  puState.jobKind = kind;
  // 目标列表用于「更新中…」标记：结果没回来之前，这一行不能停在旧状态上
  puState.jobTargets = [...list];
  puSetGitNote(panel, "");
  puSetStatus(
    panel,
    kind === "check"
      ? "正在检查远端…"
      : kind === "update"
        ? "正在拉取更新…"
        : kind === "switch"
          ? "正在切换版本…"
          : "正在删除目录…",
  );
  puRender(panel);
  try {
    const response = await post("/findmodels/plugin-updates/start", {
      kind,
      names: list,
      mirror: nodeMirrorKey,
      install_dependencies: deps ? deps.checked : true,
      preserve_local: preserve ? preserve.checked : true,
      ref: extra.ref || "",
    }, { timeoutMs: 30000 });
    puState.jobId = String(response.job?.id || "");
    if (!puState.jobId) throw new Error("任务未创建");
    void puPoll(panel, puState.jobId);
  } catch (error) {
    puState.running = false;
    puSetStatus(panel, `任务启动失败：${requestErrorText(error)}`);
    puRender(panel);
  }
}

function puPlanUpdate(panel) {
  const ready = puUpdatablePlugins();
  const unknown = puState.plugins.filter((plugin) => !plugin.checked && plugin.git && !plugin.self && !plugin.disabled);
  puState.plan = ready.map((plugin) => plugin.directory);
  // 计划更新 = 把「可更新」全部标成一批；同时打开勾选列，让用户能再剔除个别项
  if (ready.length) {
    puState.selectMode = true;
    puState.checked = ready.map((plugin) => plugin.directory);
    puSetStatus(panel, `计划更新：已挑出 ${ready.length} 个可更新插件${unknown.length ? `，另有 ${unknown.length} 个还没检查（点「检查全部更新」补）` : ""}`);
  } else if (unknown.length) {
    puSetStatus(panel, `计划更新：暂无已知可更新项，${unknown.length} 个插件还没检查，先点「检查全部更新」`);
  } else {
    puSetStatus(panel, "计划更新：没有需要更新的插件");
  }
  puRender(panel);
}

// 「批量选择更新」：第一次点是「摆出勾选列并预选全部可更新项」，再点才是「更新已选」
function puBatchUpdate(panel) {
  if (puState.running) return;
  const checked = puCheckedPlugins();
  if (checked.length) {
    puSetStatus(panel, `批量更新 ${checked.length} 个插件…`);
    void puStart(panel, "update", checked.map((plugin) => plugin.directory));
    return;
  }
  const updatable = puUpdatablePlugins();
  if (!updatable.length) {
    const unknown = puState.plugins.filter((plugin) => !plugin.checked && plugin.git && !plugin.self && !plugin.disabled).length;
    puSetStatus(
      panel,
      unknown
        ? `还没有检查出可更新项：先点「检查全部更新」（${unknown} 个插件待检查）`
        : "当前没有可更新的插件",
    );
    return;
  }
  puState.selectMode = true;
  puState.checked = updatable.map((plugin) => plugin.directory);
  puSetStatus(panel, `已勾选 ${puState.checked.length} 个可更新插件：再点一次「更新已选（${puState.checked.length}）」开始，或先取消不要的项`);
  puRender(panel);
}

function puEnsureVersionModal(panel) {
  let modal = panel.querySelector("[data-pu-version-modal]");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.className = "fm-pu-modal";
  modal.setAttribute("data-pu-version-modal", "");
  modal.hidden = true;
  modal.innerHTML = `
    <div class="fm-pu-modal-card is-versions" role="dialog" aria-modal="true" aria-labelledby="fm-pu-ver-title">
      <header>
        <strong id="fm-pu-ver-title">选择 <em data-pu-version-name></em> 的版本</strong>
        <button type="button" class="fm-pu-modal-x" data-pu-version-close aria-label="关闭">×</button>
      </header>
      <div class="fm-pu-ver-meta">
        <span class="fm-pu-ver-plugin">插件：<b data-pu-version-plugin>—</b></span>
        <span class="fm-pu-ver-chip">当前版本：<b data-pu-version-current>—</b></span>
      </div>
      <div class="fm-pu-ver-table">
        <div class="fm-pu-ver-head"><span>版本ID</span><span>更新日期</span><span>更新内容</span></div>
        <div class="fm-pu-ver-rows" data-pu-ver-rows role="listbox" aria-label="可切换的版本" tabindex="0"></div>
      </div>
      <footer>
        <span class="fm-pu-modal-state" data-pu-version-state></span>
        <button type="button" data-pu-version-cancel>取消</button>
        <button type="button" class="fm-primary" data-pu-version-ok disabled>切换</button>
      </footer>
    </div>`;
  panel.appendChild(modal);
  // 键盘：↑↓ 在版本之间移动、Enter 直接切、Esc 关窗。图2 那种长列表不给人键盘操作很难用，
  // 而 div[role=option] 本身不会触发浏览器的默认行为，全部得自己接线。
  modal.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      modal.hidden = true;
      return;
    }
    const rows = [...modal.querySelectorAll("[data-pu-ver]")];
    if (!rows.length) return;
    const current = rows.findIndex((row) => row === document.activeElement);
    if (event.key === "Enter") {
      if (current >= 0 || modal.dataset.puSelected) {
        event.preventDefault();
        puVerCommit(panel, modal);
      }
      return;
    }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    let next = current;
    if (event.key === "Home") next = 0;
    else if (event.key === "End") next = rows.length - 1;
    else if (event.key === "ArrowDown") next = current < 0 ? 0 : Math.min(current + 1, rows.length - 1);
    else next = current <= 0 ? 0 : current - 1;
    rows[next].focus();
    puVerSelect(modal, rows[next].dataset.puVer || "", "");
  });
  return modal;
}

function puVerSetState(modal, text) {
  const slot = modal.querySelector("[data-pu-version-state]");
  if (slot) slot.textContent = text;
}

// 选中态、当前版本、按钮可用性全在这一个函数里收敛：
// 散在三个地方各自 setAttribute 的话，键盘移动和鼠标点击迟早会跑出两种状态。
function puVerSync(modal) {
  const head = String(modal.dataset.puHead || "");
  const selected = String(modal.dataset.puSelected || "");
  const target = String(modal.dataset.puSelectedRef || "");
  let selectedRow = null;
  modal.querySelectorAll("[data-pu-ver]").forEach((row) => {
    const id = String(row.dataset.puVer || "");
    const hit = Boolean(id) && id === selected;
    row.classList.toggle("is-selected", hit);
    row.classList.toggle("is-current", Boolean(head) && id === head);
    row.setAttribute("aria-selected", hit ? "true" : "false");
    if (hit) selectedRow = row;
  });
  const ok = modal.querySelector("[data-pu-version-ok]");
  const isCurrent = Boolean(selected) && selected === head;
  if (ok) ok.disabled = !selected || isCurrent;
  if (!selected) {
    puVerSetState(modal, String(modal.dataset.puBaseNote || ""));
    return;
  }
  if (isCurrent) {
    puVerSetState(modal, "这已经是当前版本");
    return;
  }
  const message = selectedRow ? String(selectedRow.querySelector(".fm-pu-ver-msg")?.textContent || "") : "";
  puVerSetState(modal, `将切到 ${target || selected}${message ? `：${message}` : ""}`);
}

function puVerSelect(modal, id, ref) {
  modal.dataset.puSelected = id || "";
  modal.dataset.puSelectedRef = ref || "";
  puVerSync(modal);
}

function puVerCommit(panel, modal) {
  const directory = String(modal.dataset.puDirectory || "");
  const id = String(modal.dataset.puSelected || "");
  const ref = String(modal.dataset.puSelectedRef || "") || id;
  if (!directory || !ref) return;
  if (id && id === String(modal.dataset.puHead || "")) {
    puVerSetState(modal, "这已经是当前版本");
    return;
  }
  modal.hidden = true;
  // 分支 / 标签要按名字 checkout（留在分支上），只点行则按提交哈希切（分离 HEAD）
  void puStart(panel, "switch", [directory], { ref });
}

function puVerRowHtml(row, head) {
  const id = String(row.id || "");
  const refs = Array.isArray(row.refs) ? row.refs.slice(0, 3) : [];
  const badges = refs
    .map(
      (ref) =>
        `<button type="button" class="fm-pu-ver-ref" data-pu-ver-ref="${escapeHtml(ref)}" data-pu-ver-ref-id="${escapeHtml(id)}" title="切到 ${escapeHtml(ref)}">${escapeHtml(ref)}</button>`,
    )
    .join("");
  const isHead = id && id === head;
  return `<div class="fm-pu-ver-row" role="option" aria-selected="false" tabindex="-1" data-pu-ver="${escapeHtml(id)}">
      <span class="fm-pu-ver-id"><b>${escapeHtml(id)}</b>${badges}${isHead ? '<i class="fm-pu-ver-now">当前</i>' : ""}</span>
      <span class="fm-pu-ver-date">${escapeHtml(row.date || "")}</span>
      <span class="fm-pu-ver-msg" title="${escapeHtml(row.subject || "")}">${escapeHtml(row.subject || "(无提交说明)")}</span>
    </div>`;
}

async function puLoadVersions(panel, modal) {
  const nameSlot = modal.querySelector("[data-pu-version-name]");
  const pluginSlot = modal.querySelector("[data-pu-version-plugin]");
  const currentSlot = modal.querySelector("[data-pu-version-current]");
  const rowsBox = modal.querySelector("[data-pu-ver-rows]");
  const ok = modal.querySelector("[data-pu-version-ok]");
  const directory = String(modal.dataset.puDirectory || "");
  puVerSelect(modal, "", "");
  modal.dataset.puHead = "";
  modal.dataset.puBaseNote = "";
  if (ok) ok.disabled = true;
  if (nameSlot) nameSlot.textContent = String(modal.dataset.puName || directory);
  if (pluginSlot) pluginSlot.textContent = String(modal.dataset.puName || directory);
  if (currentSlot) currentSlot.textContent = "读取中…";
  if (rowsBox) {
    rowsBox.innerHTML = '<div class="fm-pu-ver-empty">正在读取提交历史…</div>';
  }
  puVerSetState(modal, "正在读取版本…");
  try {
    const data = await get(`/findmodels/plugin-updates/refs?name=${encodeURIComponent(directory)}`, { timeoutMs: 90000 });
    const head = String(data.version || "");
    modal.dataset.puHead = head;
    if (currentSlot) currentSlot.textContent = `${head || "未知"}${data.branch ? ` · ${data.branch}` : ""}`;
    const versions = Array.isArray(data.versions) ? data.versions : [];
    const total = Number(data.total || versions.length);
    if (!versions.length) {
      if (rowsBox) rowsBox.innerHTML = '<div class="fm-pu-ver-empty">这个仓库没有可切换的提交</div>';
      modal.dataset.puBaseNote = "没有可切换的版本";
      puVerSync(modal);
      return;
    }
    if (rowsBox) {
      rowsBox.innerHTML = versions.map((row) => puVerRowHtml(row, head)).join("");
      rowsBox.scrollTop = 0;
    }
    // 标签 / 分支如果都没挂在最近 200 个提交上，至少别让它们彻底消失
    const note = data.truncated ? `刷新完成，共 ${total} 个版本，仅显示最近 ${versions.length} 个` : `刷新完成，共 ${total} 个版本`;
    modal.dataset.puBaseNote = note;
    puVerSync(modal);
  } catch (error) {
    modal.dataset.puBaseNote = "";
    if (currentSlot) currentSlot.textContent = "未知";
    if (rowsBox) {
      rowsBox.innerHTML = `<div class="fm-pu-ver-empty">读取版本失败：${escapeHtml(requestErrorText(error))}
        <button type="button" data-pu-version-retry>重试</button></div>`;
    }
    puVerSetState(modal, "读取版本失败，可重试");
  }
}

async function puOpenVersions(panel) {
  const plugin = puSelectedPlugin();
  if (!plugin) {
    puSetStatus(panel, "切换版本要针对单个插件：先在下方「选择插件」下拉框里选一个");
    return;
  }
  if (plugin.self || plugin.disabled) return;
  const modal = puEnsureVersionModal(panel);
  modal.dataset.puDirectory = plugin.directory || "";
  modal.dataset.puName = plugin.name || plugin.directory || "";
  modal.hidden = false;
  await puLoadVersions(panel, modal);
  const rowsBox = modal.querySelector("[data-pu-ver-rows]");
  if (rowsBox) rowsBox.focus();
}

function wirePluginUpdates(panel) {
  const section = panel.querySelector("[data-pu]");
  if (!section) return;

  const rowsBox = section.querySelector("[data-pu-rows]");
  rowsBox.onclick = (event) => {
    // 勾选框自己处理：input 的 click 会冒泡到行上，不拦就会同时触发「选中行」
    const box = event.target.closest("[data-pu-check]");
    if (box) {
      event.stopPropagation();
      puSetChecked(box.dataset.puCheck || "", box.checked);
      puRender(panel);
      return;
    }
    const row = event.target.closest("[data-pu-row]");
    if (!row) return;
    const directory = row.dataset.puRow || "";
    // 勾选态下点行 = 切换这一行的勾选，不再同时改变「选择插件」
    if (puState.selectMode) {
      const plugin = puState.plugins.find((item) => item.directory === directory);
      if (puIsUpdatable(plugin)) {
        puSetChecked(directory, !puState.checked.includes(directory));
        puRender(panel);
        return;
      }
    }
    puSelectPlugin(panel, directory);
  };
  // 行是 div[role=button]，键盘也要能选（Enter / 空格）
  rowsBox.onkeydown = (event) => {
    if (!["Enter", " "].includes(event.key)) return;
    const row = event.target.closest("[data-pu-row]");
    if (!row) return;
    event.preventDefault();
    const directory = row.dataset.puRow || "";
    if (puState.selectMode) {
      const plugin = puState.plugins.find((item) => item.directory === directory);
      if (puIsUpdatable(plugin)) {
        puSetChecked(directory, !puState.checked.includes(directory));
        puRender(panel);
        return;
      }
    }
    puSelectPlugin(panel, directory);
  };
  // 名字别叫 checkAll：同一函数后面还有「检查全部更新」按钮的 checkAll，const 重名会让整个模块语法错
  const checkAllRows = section.querySelector("[data-pu-check-all-rows]");
  if (checkAllRows) {
    checkAllRows.onchange = () => {
      const visible = puVisiblePlugins().filter((plugin) => puIsUpdatable(plugin));
      puState.checked = checkAllRows.checked ? visible.map((plugin) => plugin.directory) : [];
      puSetStatus(
        panel,
        puState.checked.length
          ? `已勾选 ${puState.checked.length} 个插件：点「更新已选（${puState.checked.length}）」开始更新`
          : "已取消全部勾选",
      );
      puRender(panel);
    };
  }
  const search = section.querySelector("[data-pu-search]");
  if (search) {
    // 输入即过滤（与「官方插件市场」一致）：搜到的行不用再点一次按钮。
    // 原先靠「搜索插件」按钮回报的数量，改由输入后 400ms 的状态栏提示承担，
    // 这样去掉按钮也不丢反馈。
    search.oninput = () => {
      puState.keyword = search.value;
      puRender(panel);
      window.clearTimeout(puSearchTimer);
      puSearchTimer = window.setTimeout(() => {
        if (puState.running) return;
        puSetStatus(panel, `筛选「${search.value || "全部"}」：${puVisiblePlugins().length} 个插件`);
      }, 400);
    };
    search.onkeydown = (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        puState.keyword = search.value;
        puRender(panel);
        puSetStatus(panel, `筛选「${search.value || "全部"}」：${puVisiblePlugins().length} 个插件`);
      }
    };
  }
  const onlyUpdates = section.querySelector("[data-pu-only-updates]");
  if (onlyUpdates) {
    onlyUpdates.onchange = () => {
      puState.onlyUpdates = onlyUpdates.checked;
      puRender(panel);
    };
  }
  const dataMode = section.querySelector("[data-pu-data-mode]");
  if (dataMode) {
    dataMode.onchange = () => {
      puState.dataMode = dataMode.checked;
      puRender(panel);
    };
  }
  const select = section.querySelector("[data-pu-select]");
  if (select) {
    select.onchange = () => {
      puState.selected = select.value;
      puRender(panel);
    };
  }
  const mirror = section.querySelector("[data-pu-mirror]");
  if (mirror) {
    mirror.onchange = () => {
      setNodeMirror(mirror.value);
      applyMirrorToDom(panel);
      updateMirrorBadge(panel, { flash: true });
      wfSyncControls(panel);
      puSyncButtons(panel);
    };
  }
  const deps = section.querySelector("[data-pu-deps]");
  if (deps) {
    deps.onchange = () => {
      const toolbar = panel.querySelector("[data-install-dependencies]");
      if (toolbar) toolbar.checked = deps.checked;
      const wfDeps = panel.querySelector("[data-wf-deps]");
      if (wfDeps) wfDeps.checked = deps.checked;
    };
  }

  const plan = section.querySelector("[data-pu-plan]");
  if (plan) plan.onclick = () => puPlanUpdate(panel);
  const batch = section.querySelector("[data-pu-batch]");
  if (batch) batch.onclick = () => puBatchUpdate(panel);
  const refresh = section.querySelector("[data-pu-refresh]");
  if (refresh) {
    refresh.onclick = () => {
      puState.plan = [];
      puState.selected = "";
      puSetGitNote(panel, "");
      puState.loaded = false;
      puSetStatus(panel, "正在刷新插件列表…");
      void puLoad(panel, { force: true });
    };
  }
  const checkAll = section.querySelector("[data-pu-check-all]");
  if (checkAll) {
    checkAll.onclick = () => {
      const names = puState.plugins
        .filter((plugin) => plugin.git && !plugin.self && !plugin.disabled)
        .map((plugin) => plugin.directory);
      if (!names.length) {
        puSetStatus(panel, "没有可检查的 Git 插件");
        return;
      }
      void puStart(panel, "check", names);
    };
  }
  const checkCurrent = section.querySelector("[data-pu-check-current]");
  if (checkCurrent) {
    checkCurrent.onclick = () => {
      const plugin = puSelectedPlugin();
      if (!plugin) {
        puSetStatus(panel, "先点一行插件，或在下方「选择插件」下拉框里选一个");
        return;
      }
      void puStart(panel, "check", [plugin.directory]);
    };
  }
  const update = section.querySelector("[data-pu-update]");
  if (update) {
    update.onclick = () => {
      const targets = puUpdateTargets();
      if (!targets.length) {
        puSetStatus(panel, puState.selectMode
          ? "先勾选要更新的插件，或在下方「选择插件」下拉框里选一个"
          : "先点一行插件，或在下方「选择插件」下拉框里选一个");
        return;
      }
      void puStart(panel, "update", targets);
    };
  }
  const switchButton = section.querySelector("[data-pu-switch]");
  if (switchButton) switchButton.onclick = () => void puOpenVersions(panel);

  // 卸载 = 从磁盘真删目录（1.50.2 起「彻底删除」并入本按钮）。不可恢复，
  // 所以要求点两次：第一次只把按钮切成「确认删除？」，5 秒后自动收回
  const uninstall = section.querySelector("[data-pu-uninstall]");
  if (uninstall) {
    uninstall.onclick = () => {
      const plugin = puSelectedPlugin();
      if (!plugin) {
        puSetStatus(panel, "卸载要针对单个插件：先在下方「选择插件」下拉框里选一个");
        return;
      }
      if (uninstall.dataset.armed !== "1") {
        uninstall.dataset.armed = "1";
        uninstall.textContent = "确认删除？";
        uninstall.classList.add("is-armed");
        puSetStatus(panel, `再次点击「确认删除？」将从磁盘移除 ${plugin.directory} 整个目录（含 .git / 配置 / 缓存，不可恢复，只能重装）`);
        window.clearTimeout(puUninstallTimer);
        puUninstallTimer = window.setTimeout(() => {
          uninstall.dataset.armed = "";
          uninstall.textContent = "卸载";
          uninstall.classList.remove("is-armed");
        }, 5000);
        return;
      }
      uninstall.dataset.armed = "";
      uninstall.textContent = "卸载";
      uninstall.classList.remove("is-armed");
      void puStart(panel, "uninstall", [plugin.directory]);
    };
  }

  // 版本弹窗：点遮罩 / 取消 / ✕ 都关上；行是选择，双击直接切；分支徽章按名字切
  panel.addEventListener("click", (event) => {
    const modal = event.target.closest("[data-pu-version-modal]");
    if (!modal) return;
    if (
      event.target.closest("[data-pu-version-close]") ||
      event.target.closest("[data-pu-version-cancel]") ||
      event.target === modal
    ) {
      modal.hidden = true;
      return;
    }
    if (event.target.closest("[data-pu-version-retry]")) {
      void puLoadVersions(panel, modal);
      return;
    }
    // 徽章比行更具体，必须先判：否则点 main 会被行抢走，切成「按哈希」而不是「按分支」
    const badge = event.target.closest("[data-pu-ver-ref]");
    if (badge) {
      puVerSelect(modal, String(badge.dataset.puVerRefId || ""), String(badge.dataset.puVerRef || ""));
      return;
    }
    const row = event.target.closest("[data-pu-ver]");
    if (row) {
      puVerSelect(modal, String(row.dataset.puVer || ""), "");
      return;
    }
    if (event.target.closest("[data-pu-version-ok]")) {
      puVerCommit(panel, modal);
    }
  });
  // 双击一行 = 不点「切换」直接切过去，省掉一次确认（单击已经选中，不会误触）
  panel.addEventListener("dblclick", (event) => {
    const modal = event.target.closest("[data-pu-version-modal]");
    if (!modal) return;
    const row = event.target.closest("[data-pu-ver]");
    if (!row) return;
    puVerSelect(modal, String(row.dataset.puVer || ""), "");
    puVerCommit(panel, modal);
  });
}


function wireWorkflowInstall(panel) {
  const section = panel.querySelector("[data-wf]");
  if (!section) return;
  // 列表内容一变就重算「还能不能往下滚」，底部渐隐跟着出现/收起
  let scrollMarkQueued = false;
  const queueScrollMark = () => {
    if (scrollMarkQueued) return;
    scrollMarkQueued = true;
    requestAnimationFrame(() => {
      scrollMarkQueued = false;
      wfMarkScroll(panel);
    });
  };
  section.addEventListener("scroll", queueScrollMark, true);
  if (typeof MutationObserver === "function") {
    new MutationObserver(queueScrollMark).observe(section, { childList: true, subtree: true });
  }
  const workflowSearch = section.querySelector("[data-wf-workflow-search]");
  if (workflowSearch) {
    workflowSearch.oninput = () => {
      wfInstall.search = workflowSearch.value;
      wfRenderWorkflowList(panel);
    };
  }
  const pluginSearch = section.querySelector("[data-wf-plugin-search]");
  if (pluginSearch) {
    pluginSearch.oninput = () => {
      wfInstall.pluginSearch = pluginSearch.value;
      wfRenderPluginList(panel);
    };
  }
  const workflowList = section.querySelector("[data-wf-workflow-list]");
  if (workflowList) {
    workflowList.onclick = (event) => {
      const item = event.target.closest("[data-wf-workflow]");
      if (item) void wfSelectWorkflow(panel, item.dataset.wfWorkflow || "");
    };
  }
  const pluginList = section.querySelector("[data-wf-plugin-list]");
  if (pluginList) {
    pluginList.onclick = (event) => {
      const item = event.target.closest("[data-wf-plugin]");
      if (item) wfAssignPlugin(panel, item.dataset.wfPlugin || "");
    };
  }
  const openButton = section.querySelector("[data-wf-open]");
  if (openButton) openButton.onclick = () => void wfPickWorkflow(panel);
  const refreshButton = section.querySelector("[data-wf-refresh]");
  if (refreshButton) refreshButton.onclick = () => void wfRefreshAll(panel);
  const installButton = section.querySelector("[data-wf-install]");
  if (installButton) installButton.onclick = () => void wfInstallChecked(panel);
  const missingBox = section.querySelector("[data-wf-missing]");
  if (missingBox) {
    missingBox.onclick = (event) => {
      const alternative = event.target.closest("[data-wf-alt]");
      if (alternative) {
        event.stopPropagation();
        const key = alternative.dataset.wfAlt || "";
        const row = wfRows().find((item) => item.key === key);
        const candidate = row?.candidates?.[0];
        if (!candidate) return;
        // 采用了备选来源就不再算「已在本机提供」
        wfSetRow(key, { candidate, checked: true, assignedTo: null });
        wfSetStatus(`已采用备选来源 ${candidate.id}；安装前请确认它确实提供这些节点`);
        wfRenderMissing(panel);
        wfRenderFooter(panel);
        return;
      }
      const check = event.target.closest("[data-wf-check]");
      if (check) {
        const key = check.dataset.wfCheck || "";
        const row = wfRows().find((item) => item.key === key);
        // 来源未知的行：勾选即采用候选仓库。复选框不再是「点了没反应」的死区，
        // 采用后 repoUrl 就位，后面的预检、安装、进度都走同一条既有链路。
        if (check.checked && row && !row.repoUrl && row.fallback) {
          wfSetRow(key, { candidate: row.fallback, checked: true, assignedTo: null });
          wfSetStatus(`已采用候选来源 ${row.fallback.id}；安装前请确认它确实提供这些节点`);
          wfRenderMissing(panel);
          wfRenderFooter(panel);
          return;
        }
        wfSetRow(key, { checked: check.checked });
        const rowNode = event.target.closest("[data-wf-row]");
        if (rowNode) rowNode.classList.toggle("is-checked", check.checked);
        wfRenderFooter(panel);
        return;
      }
      const row = event.target.closest("[data-wf-row]");
      if (!row) return;
      const key = row.dataset.wfRow || "";
      const target = wfRows().find((item) => item.key === key);
      if (target && !target.enabled) {
        // 勾不上时要说明为什么，否则用户只能反复点一个没有反馈的方框
        const reason = target.status === "installed"
          ? "该插件已安装，不需要再装"
          : (target.adopted || target.repoUrl)
            ? "这一项正在安装或已完成，请在下方进度条里看结果"
            : "没有可用的仓库来源：先在「可用插件列表」里点一个本机插件把它标记为已提供，或用下方自定义链接安装";
        wfSetStatus(reason);
      }
      wfInstall.selectedRow = wfInstall.selectedRow === key ? "" : key;
      wfRenderMissing(panel);
      wfHintForSelection(panel);
    };
  }
  // 救援模式 / 依赖开关与上方工具条共用同一份状态：在这里改，上面跟着变，反之亦然
  const rescue = section.querySelector("[data-wf-rescue]");
  if (rescue) {
    rescue.onchange = () => {
      const toolbar = panel.querySelector("[data-node-rescue]");
      if (toolbar) toolbar.checked = rescue.checked;
      syncNodeToolbar(panel);
    };
  }
  const deps = section.querySelector("[data-wf-deps]");
  if (deps) {
    deps.onchange = () => {
      const toolbar = panel.querySelector("[data-install-dependencies]");
      if (toolbar) toolbar.checked = deps.checked;
    };
  }
  const mirror = section.querySelector("[data-wf-mirror]");
  if (mirror) {
    mirror.onchange = () => {
      setNodeMirror(mirror.value);
      const toolbar = panel.querySelector("[data-node-mirror]");
      if (toolbar) toolbar.value = nodeMirrorKey;
      applyMirrorToDom(panel);
      updateMirrorBadge(panel, { flash: true });
      wfSyncControls(panel);
    };
  }
  wfSyncControls(panel);
  wfRenderAll(panel);
}

app.registerExtension({
  name: EXTENSION,
  setup() {
    const style = document.createElement("link");
    style.rel = "stylesheet";
    style.href = new URL("./find_models.css", import.meta.url).href;
    document.head.appendChild(style);
    ensurePanel();
    ensurePanel().classList.remove("open");
    watchTopToolbar();
    startDownloadMonitor();
    startWorkflowMonitor();
    // 先把后端索引焐热，再挂上原生缺失提示的观察器：提示一出现就能立刻有答案
    warmBackendCaches();
    startMissingToastWatch();
    scheduleScan(0, true);
  },
  async afterConfigureGraph() {
    resolvedNodePackages.clear();
    // 打开/切换工作流是「现在就要结论」的时刻：不等 250 毫秒轮询，立刻识别并同步查本地 + 外部
    instantSyncMissing("graph");
  },
});
