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
let observedWorkflowSignature = "";
let nativeDockState = null;
const resolvedNodePackages = new Set();
const nodeActivities = new Map();
const downloadStatuses = new Map();
// 点过“下载到模型目录”的按钮：任务结束后（完成 / 失败 / 被取消 / 被移除）要把按钮恢复成可点，
// 否则取消任务后按钮会一直停在“后台下载中”，看起来像还在下载
const downloadButtons = new Map();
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

function normalizedModelValue(value) {
  return typeof value === "string" ? value.replaceAll("\\", "/").replace(/^\/+/, "") : "";
}

function collectModelValues(value, output = []) {
  if (typeof value === "string") {
    if (/\.(bin|ckpt|gguf|onnx|pt|pt2|pth|pkl|safetensors|sft)$/i.test(value)) {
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

function workflowSnapshot() {
  let serializedGraph = null;
  try {
    serializedGraph = app.graph?.serialize?.();
  } catch (error) {
    console.debug("[ComfyUI_FindModels] Unable to serialize graph", error);
  }
  const nodes = app.graph?._nodes?.map((node) => {
      let serialized = null;
      try {
        serialized = node.serialize?.();
      } catch (error) {
        console.debug("[ComfyUI_FindModels] Unable to serialize node", node.type, error);
      }
      const widgetsValues = serialized?.widgets_values || [];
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
        id: node.id,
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
        widgets_values: widgetsValues,
        widgets: (node.widgets || []).flatMap((widget) => {
          let rawValues = widget.options?.values;
          if (typeof rawValues === "function") {
            try {
              rawValues = rawValues();
            } catch (error) {
              console.debug("[ComfyUI_FindModels] Unable to inspect combo values", widget.name, error);
            }
          }
          const values = Array.isArray(rawValues) ? rawValues : [];
          const hasModelOptions = values.some((value) =>
            typeof value === "string" && /\.(bin|ckpt|gguf|onnx|pt|pth|safetensors|sft)$/i.test(value)
          );
          const isAsset = widget.type === "asset";
          const nestedModelValues = collectModelValues(widget.value);
          const isModelSelector = isAsset || hasModelOptions || isExplicitModelWidget(widget.name)
            || (isModelNodeType(node.type) && nestedModelValues.length > 0);
          const normalizedValue = normalizedModelValue(widget.value) || null;
          const normalizedNestedValues = nestedModelValues
            .map((value) => normalizedModelValue(value))
            .filter(Boolean);
          const selectionKey = modelSelectionKey(node.id, widget.name);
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
            : optionValueValid
            ? true
            : null;
          const modelMetadata = (node.properties?.models || []).find((model) =>
            typeof widget.value === "string" && model.name === widget.value
          );
          return [{
            name: widget.name,
            type: widget.type,
            value: widget.value,
            model_selector: isModelSelector,
            model_value_valid: modelValueValid,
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
    scanRequestId += 1;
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
  if (!response.ok) throw new Error(await response.text());
  return response.json();
}

async function get(path, { timeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  const response = await api.fetchApi(path, { headers: requestHeaders(), timeoutMs });
  if (!response.ok) throw new Error(await response.text());
  return response.json();
}

const SEARCHING_PHASE_TEXT = {
  building_index: "正在建立夸克模型库索引（首次约 40 秒）",
  lookup: "正在夸克模型库 1/2 查找完全同名文件",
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
  const pluginJobs = nodeJobs.map((job) => `
    <div class="fm-download-job fm-download-${escapeHtml(job.status)}">
      <span class="fm-job-kind fm-job-node">节点</span>
      <div class="fm-download-job-info"><strong>${escapeHtml(job.title)}</strong><span>${escapeHtml(job.message)}</span>
        <div class="fm-install-progress ${job.status === "downloading" ? "active" : ""}"><i style="width:${Math.max(0, Math.min(100, Number(job.progress) || 0))}%"></i></div>
      </div>
    </div>`).join("");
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
    || app.graph?._nodes?.find((item) => String(item.id) === String(model.node_id));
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
async function syncCombosWithScan(models) {
  const stale = staleComboEntries(models);
  if (!stale.length) return false;
  return refreshNodeCombos(`scan: ${stale.slice(0, 3).join(", ")}`);
}

// 后端已确认“文件就在该节点的模型目录里（含嵌套子目录）且可加载”的引用：把控件改指向真实相对路径。
// 同一引用一次扫描周期内只尝试一次；用户手动“重新扫描”时会再试（例如撤销过自动改指向）。
async function relinkConfirmedLocalModels(records) {
  let relinked = 0;
  const failures = [];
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
  return { relinked, failures };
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
  return `<div class="fm-local-elsewhere"><span>本机其他位置有同名文件，但该节点读不到，未自动处理：</span>${hints.map((item) => `
    <span title="${escapeHtml(item.path)}">${escapeHtml(item.relative)} · ${formatSize(item.size)}${item.valid ? "" : " · 文件校验未通过"}</span>`).join("")}</div>`;
}

function locateNode(nodeId) {
  const numericId = Number(nodeId);
  const node = app.graph?.getNodeById?.(Number.isNaN(numericId) ? nodeId : numericId)
    || app.graph?._nodes?.find((item) => String(item.id) === String(nodeId));
  if (!node) return false;
  app.canvas?.selectNode?.(node);
  app.canvas?.centerOnNode?.(node);
  node.setDirtyCanvas?.(true, true);
  return true;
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
  return `<div class="fm-external-candidates">${candidates.map((item) => `
    <div class="fm-source fm-external-source">
      <span>外部模型库 · ${escapeHtml(item.path)} · ${formatSize(item.size)}</span>
      ${model.category === "unknown" ? '<span class="fm-target-warning">未能从节点注册信息或外部目录识别官方模型分类，请检查该节点插件的模型目录注册。</span>' : `<button class="fm-external-move" data-external-move="${escapeHtml(item.path)}"
        data-name="${escapeHtml(model.name)}" data-category="${escapeHtml(model.category)}"
        data-node-id="${escapeHtml(model.node_id)}" data-widget="${escapeHtml(model.widget)}">
        剪切到模型目录
      </button>`}
    </div>`).join("")}</div>`;
}

function referenceText(model) {
  const count = model.referencing_nodes?.length || (model.node_id ? 1 : 0);
  return count ? `${count} 个引用节点` : "工作流模型元数据";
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
    const exactLocalMatch = model.match?.reason === "exact_filename" && confidence >= 0.99;
    return `
      <article class="fm-item fm-model-card fm-${escapeHtml(model.status || "missing")}">
        <div class="fm-item-title"><span class="fm-status-icon">${model.status === "missing" ? "!" : "↻"}</span><strong title="${escapeHtml(model.name)}">${escapeHtml(model.name)}</strong><button class="fm-copy-name" data-copy-model-name="${escapeHtml(model.name)}" title="复制模型名称">⧉</button></div>
        <div class="fm-meta"><span class="fm-badge">${escapeHtml(model.category || "unknown")}</span><span>${escapeHtml(model.official_missing ? "工作流总览判定缺失" : statusText(model.status))}</span><span>${referenceText(model)}</span><span data-model-size>大小：${formatSize(model.size)}</span></div>
        ${exactLocalMatch ? `<div class="fm-match">本地模型候选：${escapeHtml(model.match.name)} (99%)</div>` : ""}
        ${externalCandidatesHtml(model)}
        ${localElsewhereHtml(model)}
        <div class="fm-sources">${officialSourceHtml(model)}</div>
        <div class="fm-item-actions fm-model-actions">
          ${model.node_id ? `<button data-locate-node="${escapeHtml(model.node_id)}">定位引用节点</button>` : ""}
          ${exactLocalMatch && model.match?.auto_apply ? `<button class="fm-local-load" data-apply="${escapeHtml(model.node_id)}:${escapeHtml(model.widget)}">加载本地模型</button>` : ""}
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

function nodeCandidatesHtml(nodeType, candidates, githubSearchUrl = "", packageId = "") {
    const links = candidates.map((item) => `
      <div class="fm-source">
        <a href="${escapeHtml(item.repo_url)}" target="_blank" rel="noopener noreferrer">
          ${escapeHtml(item.title)} · ${escapeHtml(item.author)} · ${Math.round(item.confidence * 100)}%
        </a>
        <button data-node-install="${escapeHtml(item.id)}" data-node-type="${escapeHtml(nodeType)}"
          data-package-id="${escapeHtml(packageId)}">安装或更新插件</button>
      </div>`).join("");
    const searchTerm = packageId || nodeType;
    const searchUrl = githubSearchUrl || `https://github.com/search?q=${encodeURIComponent(`${searchTerm} ComfyUI`)}&type=repositories`;
    return `${links || "<span>官方映射暂未找到精确插件，可使用工作流提供的 GitHub 仓库或自定义链接。</span>"}
      <div class="fm-node-actions">
        <button data-node-refresh="${escapeHtml(nodeType)}" data-package-id="${escapeHtml(packageId)}">重新查找插件</button>
        <a href="${escapeHtml(searchUrl)}" target="_blank" rel="noopener noreferrer">GitHub 搜索</a>
      </div>`;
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
      <button data-tab="nodes"><span class="fm-tab-icon">节</span><strong class="fm-tab-label">缺失节点</strong><b data-tab-count="nodes">0</b></button>
      <button data-tab="downloads"><span class="fm-tab-icon">↓</span><strong class="fm-tab-label">下载任务</strong><b data-tab-count="downloads">0</b></button>
      <button data-tab="settings"><span class="fm-tab-icon">设</span><strong class="fm-tab-label">设置</strong></button>
    </nav>
    <div class="fm-summary" aria-live="polite">尚未扫描</div>
    <div class="fm-tab-panel" data-tab-panel="models">
      <div class="fm-section-toolbar"><div><strong>缺失模型 <em data-section-count="models">0</em></strong><span>仅显示尚未加载的模型，解决后立即移出</span></div><div><button class="fm-primary" data-action="adapt">⇧ 一键加载模型</button></div></div>
      <div class="fm-model-list"></div>
    </div>
    <div class="fm-tab-panel" data-tab-panel="nodes">
      <div class="fm-section-toolbar"><div><strong>缺失节点 <em data-section-count="nodes">0</em></strong><span>仅显示当前工作流尚未安装的节点包</span></div><div><button class="fm-primary" data-action="install-missing-nodes">↓ 安装缺失节点</button></div></div>
      <div class="fm-node-install-options">
        <label><input data-install-dependencies type="checkbox" checked> 自动安装插件依赖 requirements.txt</label>
        <div><input data-custom-github type="url" placeholder="输入自定义 GitHub 插件仓库链接"><button data-action="install-custom-github">链接安装插件</button></div>
      </div>
      <div class="fm-node-list"></div>
    </div>
    <div class="fm-tab-panel" data-tab-panel="downloads">
      <div class="fm-section-toolbar"><div><strong>下载任务 <em data-section-count="downloads">0</em></strong><span>模型下载与节点安装任务统一显示</span></div><div><button data-action="refresh-downloads">↻ 刷新任务</button></div></div>
      <div class="fm-downloads"></div>
    </div>
    <div class="fm-tab-panel" data-tab-panel="settings">
      <div class="fm-section-toolbar"><div><strong>设置</strong><span>配置外部模型库与夸克网盘下载能力</span></div></div>
      <div class="fm-settings-card"><strong>外部模型库</strong><span>指定本机外部模型目录，只精确匹配当前工作流缺失的模型文件名。</span>
        <div class="fm-external-config">
          <input data-external-folder type="text" placeholder="请选择外部模型库文件夹" readonly>
          <button data-action="select-external-folder">选择文件夹</button>
        </div>
      </div>
      <div class="fm-settings-card"><strong>本地扫描根目录</strong><span>「重新扫描」会验证这些目录下的模型：文件名完全一致、位于引用节点的模型目录内（允许嵌套子目录）且魔数校验通过，才会从缺失列表排除；无法确认时保持缺失状态。</span>
        <div class="fm-external-config">
          <input data-local-roots type="text" placeholder="如 E:\\Project\\AIGC\\ComfyUI\\models（多个用 | 分隔）">
          <button data-action="save-local-roots">保存</button>
        </div>
        <span class="fm-local-roots-status" data-local-roots-status hidden></span>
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

      <section class="fm-quark-libs">
        <div class="fm-quark-auth-head">
          <strong><b class="fm-quark-step-no">2</b>模型库链接</strong>
          <span class="fm-quark-auth-scope" data-quark-count>读取中…</span>
        </div>
        <div class="fm-quark-libraries" data-quark-libraries><span>正在读取分享库…</span></div>
        <div class="fm-quark-lib-add">
          <input data-quark-lib-url type="url" spellcheck="false" placeholder="https://pan.quark.cn/s/xxxxxxxx">
          <input data-quark-lib-name type="text" placeholder="备注名（可选）">
        </div>
        <div class="fm-quark-input-actions">
          <button class="fm-primary" data-action="add-quark-library">添加链接</button>
          <button data-action="check-quark-libraries">检测全部链接</button>
          <button data-action="reset-quark-libraries">恢复默认</button>
        </div>
        <p class="fm-quark-lib-feedback" data-quark-lib-feedback hidden></p>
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
  const renderQuarkLibraries = (result) => {
    const box = panel.querySelector("[data-quark-libraries]");
    if (!box) return;
    const libraries = Array.isArray(result?.libraries) ? result.libraries : [];
    const count = panel.querySelector("[data-quark-count]");
    if (count) count.textContent = libraries.length ? `${libraries.length} 个库` : "未配置";
    if (!libraries.length) {
      box.innerHTML = `<div class="fm-quark-lib-empty">还没有模型库链接：粘贴一个夸克分享链接添加，或点「恢复默认」。</div>`;
      return;
    }
    box.innerHTML = libraries.map((library, index) => `
      <div class="fm-quark-library">
        <div class="fm-quark-library-info">
          <div class="fm-quark-library-head">
            <span class="fm-quark-lib-index">${index + 1}</span>
            <strong>${escapeHtml(library.name)}</strong>
            ${library.custom ? '<span class="fm-quark-lib-tag">自定义</span>' : ""}
            <span class="${library.reachable === false ? "failed" : "ready"}">${library.reachable === false ? "连接失败" : library.reachable === true ? "连接正常" : "已配置"}</span>
          </div>
          <a href="${escapeHtml(library.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(library.url)}</a>
        </div>
        <div class="fm-quark-lib-ops">
          <button class="fm-quark-open" data-quark-browse="${escapeHtml(library.url)}" title="在新窗口打开${escapeHtml(library.name)}">打开 ↗</button>
          <button class="fm-quark-lib-remove" data-quark-lib-remove="${escapeHtml(library.share_id || "")}" title="从列表移除（不会删除网盘里的文件）">删除</button>
        </div>
      </div>`).join("");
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
  const loadQuarkAuth = async () => {
    try {
      const result = await get("/findmodels/quark-auth", { timeoutMs: 20000 });
      renderQuarkLibraries(result);
      renderQuarkAuth(result);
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
  loadQuarkAuth();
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
  panel.querySelector('[data-action="install-missing-nodes"]').onclick = async () => {
    const button = panel.querySelector('[data-action="install-missing-nodes"]');
    button.disabled = true;
    let installed = 0;
    const failures = [];
    const packages = lastResult?.missing_node_packages || [];
    for (const nodePackage of packages) {
      const nodeType = nodePackage.node_types?.[0] || "";
      const packageId = nodePackage.known ? nodePackage.id : "";
      const activityId = packageId || nodeType;
      nodeActivities.set(activityId, { title: nodePackage.title, status: "downloading", progress: 15, message: "正在查找可信插件来源…" });
      await refreshDownloadJobs();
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
        nodeActivities.set(activityId, { title: nodePackage.title, status: "downloading", progress: 55, message: "正在检查 requirements.txt、依赖冲突并安装…" });
        await refreshDownloadJobs();
        await post("/findnodes/install", {
          node_type: nodeType,
          package_id: packageId,
          plugin_id: candidate.id,
          install_dependencies: installDependenciesEnabled(panel),
        });
        resolvedNodePackages.add(activityId);
        nodeActivities.set(activityId, { title: nodePackage.title, status: "completed", progress: 100, message: "安装完成，重启 ComfyUI 后生效" });
        installed += 1;
      } catch (error) {
        nodeActivities.set(activityId, { title: nodePackage.title, status: "failed", progress: 100, message: `安装失败：${error.message}` });
        failures.push(`${nodePackage.title}: ${error.message}`);
      }
      await refreshDownloadJobs();
    }
    button.disabled = false;
    button.textContent = "安装缺失节点";
    panel.querySelector(".fm-summary").textContent =
      `已安装或更新 ${installed} 个精确匹配插件。${failures.length ? `失败 ${failures.length} 个：${failures.join("；")}` : "请重启 ComfyUI。"}`
    if (installed) {
      render(lastResult);
      scheduleScan(0, true);
    }
  };
  panel.querySelector('[data-action="select-external-folder"]').onclick = async () => {
    const button = panel.querySelector('[data-action="select-external-folder"]');
    const input = panel.querySelector("[data-external-folder]");
    button.disabled = true;
    button.textContent = "等待选择…";
    try {
      const result = await post("/findmodels/external-folder/select", {});
      if (!result.cancelled) {
        input.value = result.path;
        scheduleScan(0, true);
        scheduleEnrichedScan();
      }
    } catch (error) {
      panel.querySelector(".fm-summary").textContent = `选择外部模型库失败：${error.message}`;
    } finally {
      button.disabled = false;
      button.textContent = "选择文件夹";
    }
  };
  get("/findmodels/local-roots").then((result) => {
    const input = panel.querySelector("[data-local-roots]");
    if (input && Array.isArray(result.roots)) input.value = result.roots.join(" | ");
  }).catch(() => {});
  panel.querySelector('[data-action="save-local-roots"]').onclick = async () => {
    const input = panel.querySelector("[data-local-roots]");
    const status = panel.querySelector("[data-local-roots-status]");
    const roots = String(input.value || "").split("|").map((item) => item.trim()).filter(Boolean);
    try {
      const result = await post("/findmodels/local-roots", { roots });
      if (status) {
        status.hidden = false;
        status.textContent = result.roots.length
          ? `✓ 已保存 ${result.roots.length} 个扫描根目录，下次扫描即生效`
          : "已清空扫描根目录";
      }
      scheduleScan(0, true);
      scheduleEnrichedScan();
    } catch (error) {
      if (status) {
        status.hidden = false;
        status.textContent = `保存失败：${error.message}`;
      }
    }
  };
  panel.querySelector('[data-action="install-custom-github"]').onclick = async () => {
    const button = panel.querySelector('[data-action="install-custom-github"]');
    const input = panel.querySelector("[data-custom-github]");
    const nodePackage = lastResult?.missing_node_packages?.[0];
    const nodeType = nodePackage?.node_types?.[0] || "CustomNode";
    if (!input.value.trim()) {
      panel.querySelector(".fm-summary").textContent = "请输入完整的 GitHub 插件仓库链接。";
      return;
    }
    button.disabled = true;
    button.textContent = "正在安装…";
    const activityId = input.value.trim();
    nodeActivities.set(activityId, { title: activityId, status: "downloading", progress: 45, message: "正在克隆仓库并检查 requirements.txt…" });
    await refreshDownloadJobs();
    try {
      const result = await post("/findnodes/install", {
        node_type: nodeType,
        package_id: nodePackage?.known ? nodePackage.id : "custom-github",
        repo_url: input.value.trim(),
        install_dependencies: installDependenciesEnabled(panel),
      });
      input.value = "";
      nodeActivities.set(activityId, { title: result.title, status: "completed", progress: 100, message: "安装完成，重启 ComfyUI 后生效" });
      panel.querySelector(".fm-summary").textContent = `${result.title} 已安装，请重启 ComfyUI。`;
      await refreshDownloadJobs();
    } catch (error) {
      nodeActivities.set(activityId, { title: activityId, status: "failed", progress: 100, message: `安装失败：${error.message}` });
      panel.querySelector(".fm-summary").textContent = `GitHub 插件安装失败：${error.message}`;
    } finally {
      button.disabled = false;
      button.textContent = "链接安装插件";
    }
  };
  panel.querySelector('[data-action="check-quark-libraries"]').onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "正在检测…";
    setLibFeedback(null);
    try {
      const result = await post("/findmodels/quark-libraries/check", {}, { timeoutMs: 45000 });
      renderQuarkLibraries(result);
      const libraries = result.libraries || [];
      const failed = libraries.filter((library) => library.reachable === false);
      if (failed.length) {
        setLibFeedback("err", `有 ${failed.length} 个链接无法访问：${failed.map((library) => library.name).join("、")}`);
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
    }
  };
  panel.querySelector('[data-action="reset-quark-libraries"]').onclick = async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "恢复中…";
    await updateQuarkLibrary({ op: "reset" });
    button.disabled = false;
    button.textContent = "恢复默认";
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
    const copyButton = event.target.closest("[data-copy-model-name]");
    if (copyButton) {
      try {
        await copyText(copyButton.dataset.copyModelName);
        const original = copyButton.textContent;
        copyButton.textContent = "已复制";
        window.setTimeout(() => { copyButton.textContent = original; }, 1200);
        // 复制后自动触发下载：库1 优先 / 库2 兜底，进度见“下载任务”页签
        const modelName = copyButton.dataset.copyModelName;
        const model = (lastResult?.models || []).find((item) => item.name === modelName);
        const category = model?.category || "unknown";
        const summary = panel.querySelector(".fm-summary");
        summary.textContent = `已复制 ${modelName}，正在夸克模型库 1/2 查找完全同名文件…`;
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
      if (!locateNode(locateButton.dataset.locateNode)) {
        panel.querySelector(".fm-summary").textContent = "无法定位节点，节点可能已被删除。";
      }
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
      let opened = null;
      try {
        // 注意：不能把 noopener 写进第三个参数——按规范带 noopener 时 window.open 一定返回 null，
        // 会把每次成功打开都误判成“被拦截”，还多复制一次链接。改为打开后手动切断 opener。
        opened = window.open(url, "_blank");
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
        copyText(url)
          .then(() => {
            panel.querySelector(".fm-summary").textContent = `浏览器拦截了新窗口：${isQuark ? "夸克" : "来源"}链接已复制，粘贴到地址栏即可打开。`;
          })
          .catch(() => {
            panel.querySelector(".fm-summary").textContent = `无法自动打开，请手动访问：${url}`;
          });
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
      const target = nodeRefreshButton.closest(".fm-item").querySelector(".fm-node-candidates");
      try {
        const data = await post("/findnodes/candidates", {
          node_type: nodeRefreshButton.dataset.nodeRefresh,
          package_id: nodeRefreshButton.dataset.packageId,
        });
        target.innerHTML = nodeCandidatesHtml(
          data.node_type,
          data.candidates || [],
          data.github_search_url,
          data.package_id,
        );
      } catch (error) {
        nodeRefreshButton.disabled = false;
        nodeRefreshButton.textContent = "重新查找插件";
        panel.querySelector(".fm-summary").textContent = `查找缺失节点插件失败：${error.message}`;
      }
      return;
    }

    const moveButton = event.target.closest("[data-external-move]");
    if (moveButton) {
      moveButton.disabled = true;
      moveButton.textContent = "正在剪切…";
      try {
        const moved = await post("/findmodels/external-move", {
          source: moveButton.dataset.externalMove,
          name: moveButton.dataset.name,
          category: moveButton.dataset.category,
        });
        const model = (lastResult?.models || []).find((item) => item.name === moveButton.dataset.name);
        const references = model?.referencing_nodes?.length
          ? model.referencing_nodes
          : [{ node_id: moveButton.dataset.nodeId, widget: moveButton.dataset.widget }];
        for (const reference of references) {
          await applyMatch({
            ...reference,
            name: moveButton.dataset.name,
            match: { name: moved.relative_name },
          });
        }
        removeResolvedModel(moveButton.dataset.name);
        panel.querySelector(".fm-summary").textContent =
          `已剪切 ${moved.relative_name} 到 ${moved.category} 模型目录。`;
        scheduleScan(0, true);
        scheduleEnrichedScan();
      } catch (error) {
        moveButton.disabled = false;
        moveButton.textContent = "剪切失败，重试";
        panel.querySelector(".fm-summary").textContent = `剪切模型失败：${error.message}`;
      }
      return;
    }

    const installButton = event.target.closest("[data-node-install]");
    if (installButton) {
      const activityId = installButton.dataset.packageId || installButton.dataset.nodeType;
      installButton.disabled = true;
      installButton.textContent = "正在检查依赖并安装…";
      nodeActivities.set(activityId, { title: activityId, status: "downloading", progress: 50, message: "正在检查 requirements.txt、依赖冲突并安装…" });
      await refreshDownloadJobs();
      try {
        const result = await post("/findnodes/install", {
          node_type: installButton.dataset.nodeType,
          package_id: installButton.dataset.packageId,
          plugin_id: installButton.dataset.nodeInstall,
          install_dependencies: installDependenciesEnabled(panel),
        });
        resolvedNodePackages.add(activityId);
        nodeActivities.set(activityId, {
          title: result.title,
          status: "completed",
          progress: 100,
          message: "安装完成，重启 ComfyUI 后生效",
        });
        installButton.textContent = result.action === "updated" ? "更新完成，需重启" : "安装完成，需重启";
        panel.querySelector(".fm-summary").textContent =
          `${result.title} 已${result.action === "updated" ? "更新" : "安装"}；`
          + `${result.new_conflicts?.length ? `发现 ${result.new_conflicts.length} 个新增依赖冲突，请查看终端。` : "未发现新增依赖冲突。"}`
          + "请重启 ComfyUI。";
        await refreshDownloadJobs();
        render(lastResult);
        scheduleScan(0, true);
      } catch (error) {
        nodeActivities.set(activityId, { title: activityId, status: "failed", progress: 100, message: `安装失败：${error.message}` });
        await refreshDownloadJobs();
        installButton.disabled = false;
        installButton.textContent = "安装失败，重试";
        panel.querySelector(".fm-summary").textContent = `插件安装已停止：${error.message}`;
      }
      return;
    }

    const sourceButton = event.target.closest("[data-source]");
    if (sourceButton) {
      sourceButton.disabled = true;
      sourceButton.textContent = "正在获取下载项…";
      const model = lastResult?.models?.find((item) => item.name === sourceButton.dataset.source);
      const target = sourceButton.closest(".fm-item").querySelector(".fm-sources");
      try {
        const data = await post("/findmodels/sources", {
          name: sourceButton.dataset.source,
          category: model.category,
        });
        if (data.size) {
          model.size = data.size;
          const sizeLabel = sourceButton.closest(".fm-item").querySelector("[data-model-size]");
          if (sizeLabel) sizeLabel.textContent = `大小：${formatSize(data.size)}`;
        }
        const links = data.candidates.map((item) => sourceHtml(item, model)).join("");
        const searches = data.search_urls
          ? `<div class="fm-node-actions"><a href="${escapeHtml(data.search_urls.huggingface)}" target="_blank" rel="noopener noreferrer">Hugging Face 搜索</a><a href="${escapeHtml(data.search_urls.civitai)}" target="_blank" rel="noopener noreferrer">Civitai 搜索</a></div>`
          : "";
        const quarkWarning = data.quark_error
          ? `<span class="fm-candidate-warning" title="${escapeHtml(data.quark_error)}">夸克模型库本次查询失败：${escapeHtml(data.quark_error)}</span>`
          : "";
        // 夸克库有同名文件时它排在第一位：经夸克客户端下载最快，后面的 Hugging Face / Civitai 只是备用
        const quarkFirst = Number(data.quark_exact_count) > 0
          ? `<div class="fm-local-ready fm-quark-first"><strong>✓ 夸克模型库有 ${Number(data.quark_exact_count)} 个同名文件，已排在最前</strong><span>请点第一个“用夸克客户端下载”（速度最快）。下面的 Hugging Face / Civitai 是境外直链，速度慢，仅在夸克库没有时使用。</span></div>`
          : "";
        target.innerHTML = links
          ? `${quarkFirst}${data.exact_count ? "" : '<span class="fm-candidate-warning">未找到完全同名文件，以下为高置信相似候选，需人工核对。</span>'}${quarkWarning}${links}${searches}`
          : `${quarkWarning}<span>未找到完全同名或高置信候选。</span>${searches}`;
      } catch (error) {
        target.textContent = `获取下载项失败：${requestErrorText(error)}`;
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
  return panel;
}

function render(result) {
  const panel = ensurePanel();
  result.models = result.models || [];
  result.summary = { ...result.summary, unresolved: result.models.length };
  lastResult = result;
  const summary = result.summary;
  const missingNodePackages = (result.missing_node_packages || []).filter((nodePackage) => {
    const nodeType = nodePackage.node_types?.[0] || "";
    return !resolvedNodePackages.has(nodePackage.id) && !resolvedNodePackages.has(nodeType);
  });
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
  const externalInput = panel.querySelector("[data-external-folder]");
  if (externalInput && document.activeElement !== externalInput) {
    externalInput.value = result.external_folder || "";
  }
  panel.querySelector(".fm-summary").innerHTML =
    `<span class="fm-summary-ok">✓</span><span>当前页面仅显示尚未解决的依赖项</span>`;
  const nodeHtml = missingNodePackages.map((nodePackage) => {
    const nodeType = nodePackage.node_types?.[0] || "";
    const nodeIds = nodePackage.node_ids || [];
    return `
    <article class="fm-item fm-missing">
      <div class="fm-item-title"><span class="fm-status-icon">!</span><strong>${escapeHtml(nodePackage.title)}</strong><span class="fm-badge">${nodePackage.known ? "缺失节点包" : "未知包"}</span></div>
      <div class="fm-meta"><span>${nodePackage.count} 个节点</span>${nodePackage.version ? `<span>${escapeHtml(nodePackage.version)}</span>` : ""}</div>
      <div class="fm-node-types">${(nodePackage.node_types || []).map((item) => `<span>${escapeHtml(item)}</span>`).join("")}</div>
      ${nodeIds[0] ? `<div class="fm-item-actions"><button data-locate-node="${escapeHtml(nodeIds[0])}">定位节点</button></div>` : ""}
      <div class="fm-node-candidates">${nodeCandidatesHtml(nodeType, missingNodeCandidates[nodeType] || [], "", nodePackage.known ? nodePackage.id : "")}</div>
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
  const noticeHtml = localReady.length ? "" : relinkNoticeHtml();
  panel.querySelector(".fm-model-list").innerHTML = modelsHtml
    ? `${localReadyHtml}${noticeHtml}<div class="fm-table-head fm-model-head"><span>文件名</span><span>类型 / 引用 / 本地候选</span><span>操作</span></div>${modelsHtml}<div class="fm-table-foot">共 ${result.models.length} 项</div>`
    : `${localReadyHtml}${noticeHtml}<div class="fm-empty"><strong>未发现缺失模型</strong><span>当前工作流模型已就绪</span></div>`;
  if (!result.relinkHandled) {
    // 只对服务端刚返回的结果执行一次自动改指向；列表刷新时的重复渲染不再触发
    result.relinkHandled = true;
    relinkConfirmedLocalModels([...localReady, ...(result.local_relink || [])]).then((outcome) => {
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
  panel.querySelector(".fm-node-list").innerHTML = nodeHtml
    ? `<div class="fm-table-head fm-node-head"><span>包名（节点集）</span><span>引用 / 来源</span><span>操作</span></div>${nodeHtml}<div class="fm-table-foot">共 ${missingNodePackages.length} 项</div>`
    : '<div class="fm-empty"><strong>未发现缺失节点</strong><span>当前工作流节点均已注册</span></div>';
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
  const requestId = ++scanRequestId;
  updateToolbarButton(null, "扫描中");
  const scanStatus = panel.querySelector("[data-scan-status]");
  if (scanStatus) {
    scanStatus.textContent = quick
      ? "正在快速识别当前工作流…"
      : fresh ? "正在重新扫描当前工作流（识别本地已下载模型）…" : "正在补充外部模型库候选…";
  }
  if (!quiet && !lastResult) panel.querySelector(".fm-summary").textContent = "正在扫描…";
  try {
    const result = await post("/findmodels/scan", { ...snapshot, quick, fresh }, { timeoutMs });
    if (requestId !== scanRequestId || signature !== workflowSignature(workflowSnapshot())) return;
    render(result);
    if (quick) scheduleEnrichedScan();
    // 服务端已经认得、页面下拉还没跟上的模型：让节点定义重载一次，红框随之消失。
    void syncCombosWithScan(result.models);
  } catch (error) {
    if (requestId !== scanRequestId) return;
    updateToolbarButton(null, "扫描失败");
    if (scanStatus) scanStatus.textContent = `扫描失败：${requestErrorText(error)}`;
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
    if (panel.classList.contains("open")) {
      scan(true, { quick: true });
      return;
    }
    await openDockedPanel(panel);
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
    scheduleScan(0, true);
  },
  async afterConfigureGraph() {
    scanRequestId += 1;
    resolvedNodePackages.clear();
    scheduleScan(0, true);
  },
});
