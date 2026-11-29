from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable


MODEL_EXTENSIONS = {
    ".bin",
    ".ckpt",
    ".gguf",
    ".onnx",
    ".pt",
    ".pt2",
    ".pth",
    ".pkl",
    ".safetensors",
    ".sft",
}
# 扫描工作流引用时用的扩展名集合：与内置 missingModelScan 的 MODEL_FILE_EXTENSIONS
# 完全一致（8 个）。比 MODEL_EXTENSIONS 窄是有意的——多出来的 .pt2 / .pkl 用于
# 本地文件索引与下载匹配，如果也拿来判「缺失」，结果就和「工作流总览」对不上了。
SCAN_MODEL_EXTENSIONS = {
    ".bin",
    ".ckpt",
    ".gguf",
    ".onnx",
    ".pt",
    ".pth",
    ".safetensors",
    ".sft",
}
STANDARD_LOADER_HINTS = (
    "instantid",
    "ipadapter",
    "ip_adapter",
    "samloader",
    "sam_loader",
    "ultralytics",
    "checkpoint",
    "lora",
    "vae",
    "controlnet",
    "clip",
    "textencoder",
    "text_encoder",
    "textencode",
    "unet",
    "diffusion",
    "upscale",
    "embedding",
)
EXPLICIT_MODEL_WIDGETS = (
    "ckpt_name",
    "checkpoint_name",
    "lora_name",
    "vae_name",
    "control_net_name",
    "controlnet_name",
    "clip_name",
    "clip_vision",
    "clip_vision_name",
    "text_encoder_name",
    "unet_name",
    "diffusion_model",
    "diffusion_model_name",
    "upscale_model",
    "upscale_model_name",
    "embedding_name",
)
WIDGET_CATEGORY_OVERRIDES = {
    "ckpt_name": "checkpoints",
    "checkpoint_name": "checkpoints",
    "lora_name": "loras",
    "vae_name": "vae",
    "control_net_name": "controlnet",
    "controlnet_name": "controlnet",
    "clip_vision": "clip_vision",
    "clip_vision_name": "clip_vision",
    "text_encoder_name": "text_encoders",
    "unet_name": "diffusion_models",
    "diffusion_model": "diffusion_models",
    "diffusion_model_name": "diffusion_models",
    "upscale_model": "upscale_models",
    "upscale_model_name": "upscale_models",
    "embedding_name": "embeddings",
}
MODEL_WIDGET_PATTERNS = (
    re.compile(r"^(?:lora|lycoris)_?\d+$"),
    re.compile(r"^(?:ckpt|checkpoint|vae|controlnet|control_net|clip|clip_vision|text_encoder|unet|diffusion_model|upscale_model)_?\d+$"),
    re.compile(r"^(?:model|model_name)_\d+$"),
)

CATEGORY_HINTS = (
    ("LLM", ("llama_cpp", "llama cpp", "llama-cpp", "llm", "mmproj")),
    # InstantID uses an IP-Adapter-format file, but its loader registers the
    # official ComfyUI category as "instantid". Keep this before ipadapter.
    ("instantid", ("instantid", "instant_id", "instant id")),
    ("ipadapter", ("ipadapter", "ip_adapter", "ip adapter")),
    ("ultralytics_segm", ("ultralytics_segm", "ultralytics segm", "segm_", "segm/")),
    ("ultralytics_bbox", ("ultralytics_bbox", "ultralytics bbox", "bbox_", "bbox/")),
    ("sams", ("samloader", "sam_loader", "sam loader", "sam_model", "sam model")),
    ("diffusion_models", ("fantasytalking", "fantasyportrait", "infinitetalk", "scail", "ltx", "ltxvideo")),
    ("detection", ("detection", "detector", "vitpose", "yolo")),
    ("frame_interpolation", ("rife", "frame_interpolation", "frame interpolation", "film")),
    ("audio_encoders", ("audio_encoder", "audio encoder", "wav2vec", "whisper")),
    ("background_removal", ("background_removal", "background removal", "rembg")),
    ("geometry_estimation", ("geometry_estimation", "geometry estimation", "depth_anything")),
    ("optical_flow", ("optical_flow", "optical flow")),
    ("upscale_models", ("upscale", "esrgan", "super_resolution", "superresolution")),
    ("controlnet", ("controlnet", "control_net", "control")),
    ("embeddings", ("embedding", "textual_inversion")),
    ("vae", ("vae",)),
    ("loras", ("lora", "lycoris")),
    ("clip_vision", ("clip_vision", "clip vision")),
    ("text_encoders", ("text_encoder", "text encoder", "clip", "t5")),
    ("diffusion_models", ("diffusion_model", "diffusion model", "unet", "wanvideo")),
    ("checkpoints", ("checkpoint", "ckpt", "model_name", "model name")),
)

CATEGORY_ALIASES = {
    "LLM": ("LLM",),
    "instantid": ("instantid",),
    "ipadapter": ("ipadapter",),
    "sams": ("sams",),
    "ultralytics_bbox": ("ultralytics_bbox",),
    "ultralytics_segm": ("ultralytics_segm",),
    "checkpoints": ("checkpoints",),
    "loras": ("loras",),
    "vae": ("vae",),
    "controlnet": ("controlnet",),
    "clip_vision": ("clip_vision",),
    "text_encoders": ("text_encoders", "clip"),
    "diffusion_models": ("diffusion_models",),
    "upscale_models": ("upscale_models",),
    "embeddings": ("embeddings",),
    "detection": ("detection",),
    "frame_interpolation": ("frame_interpolation",),
    "audio_encoders": ("audio_encoders",),
    "background_removal": ("background_removal",),
    "geometry_estimation": ("geometry_estimation",),
    "optical_flow": ("optical_flow",),
    "unknown": (
        "LLM",
        "instantid",
        "ipadapter",
        "sams",
        "ultralytics_bbox",
        "ultralytics_segm",
        "checkpoints",
        "loras",
        "vae",
        "controlnet",
        "clip_vision",
        "text_encoders",
        "clip",
        "diffusion_models",
        "unet",
        "upscale_models",
        "embeddings",
    ),
}

OFFICIAL_CATEGORY_ALIASES = {
    category: (category,)
    for category in CATEGORY_ALIASES
    if category != "unknown"
}
OFFICIAL_CATEGORY_ALIASES["unknown"] = CATEGORY_ALIASES["unknown"]


@dataclass(frozen=True)
class Reference:
    name: str
    category: str
    node_id: str | None = None
    widget: str | None = None
    node_type: str | None = None
    strict: bool = True
    official_missing: bool = False
    official_valid: bool = False
    source_url: str | None = None
    source_hash: str | None = None
    source_hash_type: str | None = None
    source_size: int | None = None
    # 控件自身下拉选项（前端 node.widgets[].options.values）给出的最权威证据：
    # True = 这个写法就在选项里，节点一定能加载；False = 不在选项里；None = 选项拿不到（异步/asset 控件）。
    option_exact: bool | None = None
    # 不在选项里但能对应上的那个写法（通常只是路径分隔符或大小写不同），用于一键改指向。
    option_alt: str | None = None
    # 位于旁路（mode 4）/静音（mode 2）节点上的引用：不影响运行，单独统计，不混进缺失列表。
    inactive: bool = False
    # 原始写法（未做分隔符归一化）。ComfyUI 的组合框按字面比对选项，
    # 所以「文件在、写法不在选项里」必须靠它才能识别出来。
    raw: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "node_id": self.node_id,
            "widget": self.widget,
            "node_type": self.node_type,
            "strict": self.strict,
            "official_missing": self.official_missing,
            "official_valid": self.official_valid,
            "option_exact": self.option_exact,
            "option_alt": self.option_alt,
            "inactive": self.inactive,
            "source_url": self.source_url,
            "source_hash": self.source_hash,
            "source_hash_type": self.source_hash_type,
            "source_size": self.source_size,
        }


def normalize_path(value: str) -> str:
    return value.replace("\\", "/").strip().lstrip("/")


def basename(value: str) -> str:
    return PurePosixPath(normalize_path(value)).name


def is_model_name(value: str) -> bool:
    if "://" in value or value.startswith(("http:", "https:")):
        return False
    clean = normalize_path(value).split("?", 1)[0].split("#", 1)[0]
    return PurePosixPath(clean).suffix.lower() in SCAN_MODEL_EXTENSIONS


def classify(hint: str, registered_categories: Iterable[str] = ()) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", hint.lower())
    for category, terms in CATEGORY_HINTS:
        if any(term.replace(" ", "_") in normalized for term in terms):
            return category
    for category in registered_categories:
        category_hint = re.sub(r"[^a-z0-9]+", "_", str(category).lower()).strip("_")
        if len(category_hint) >= 4 and (
            category_hint in normalized
            or category_hint.replace("_", "") in normalized.replace("_", "")
        ):
            return str(category)
    return "unknown"


def normalized_stem(value: str) -> str:
    stem = PurePosixPath(normalize_path(value)).stem.lower()
    tokens = re.split(r"[^a-z0-9]+", stem)
    ignored = re.compile(r"^(fp8|fp16|fp32|bf16|pruned|ema|final|v\d+)$")
    return "".join(token for token in tokens if token and not ignored.match(token))


def is_explicit_model_widget(value: Any) -> bool:
    widget_hint = re.sub(r"[^a-z0-9_]+", "", str(value or "").lower())
    return widget_hint in EXPLICIT_MODEL_WIDGETS or any(pattern.fullmatch(widget_hint) for pattern in MODEL_WIDGET_PATTERNS)


def context_category(widget: Any, node_type: Any) -> str | None:
    widget_hint = re.sub(r"[^a-z0-9_]+", "", str(widget or "").lower())
    node_hint = re.sub(r"[^a-z0-9_]+", "", str(node_type or "").lower())
    if widget_hint in WIDGET_CATEGORY_OVERRIDES:
        return WIDGET_CATEGORY_OVERRIDES[widget_hint]
    if re.fullmatch(r"(?:lora|lycoris)_?\d+", widget_hint):
        return "loras"
    if "lora" in node_hint or "lycoris" in node_hint:
        return "loras"
    if "unet" in node_hint or "diffusion" in node_hint:
        return "diffusion_models"
    if "checkpoint" in node_hint or "ckpt" in node_hint:
        return "checkpoints"
    if "vae" in node_hint:
        return "vae"
    if "controlnet" in node_hint or "control_net" in node_hint:
        return "controlnet"
    if "clip_vision" in node_hint:
        return "clip_vision"
    if "textencoder" in node_hint or "text_encoder" in node_hint:
        return "text_encoders"
    return None


def is_loader_node_type(node_type: Any) -> bool:
    raw = str(node_type or "").lower()
    node_hint = re.sub(r"[^a-z0-9_]+", "", raw)
    return (
        "loader" in node_hint
        or "加载器" in raw
        or "加载" in raw
        or any(term in node_hint for term in STANDARD_LOADER_HINTS)
    )


def _enrich_with_metadata(references: list["Reference"], metadata: list[dict[str, Any]]) -> list["Reference"]:
    """用工作流内嵌的模型元数据补全 url / hash / size；只补空位，不覆盖已由控件带来的值。"""
    enriched: list[Reference] = []
    for reference in references:
        matches = [entry for entry in metadata if entry["name"] == reference.name]
        if not matches:
            enriched.append(reference)
            continue
        # 同一个文件名可能登记在多个目录下，优先取与本引用分类一致的那条
        preferred = next(
            (entry for entry in matches if entry["directory"] and entry["directory"] == reference.category),
            matches[0],
        )
        changes: dict[str, Any] = {}
        if reference.source_url is None and preferred["url"]:
            changes["source_url"] = preferred["url"]
        if reference.source_hash is None and preferred["hash"]:
            changes["source_hash"] = preferred["hash"]
            changes["source_hash_type"] = preferred["hash_type"]
        if reference.source_size is None and preferred["size"]:
            changes["source_size"] = int(preferred["size"])
        enriched.append(replace(reference, **changes) if changes else reference)
    return enriched


def extract_references(payload: Any, registered_categories: Iterable[str] = ()) -> list[Reference]:
    registered_categories = tuple(registered_categories)
    found: dict[tuple[str, str, str | None, str | None], Reference] = {}
    # 工作流内嵌的模型元数据（properties.models / graphData.models）只用来补全
    # url / hash / size / directory，本身不产生「缺失」条目 —— 与内置
    # missingModelScan 的 enrichWithEmbeddedMetadata 一致。
    metadata: list[dict[str, Any]] = []

    def add(
        value: str,
        hint: str,
        node_id: Any = None,
        widget: Any = None,
        node_type: Any = None,
        model_selector: bool = False,
        model_value_valid: bool | None = None,
        source_url: Any = None,
        source_hash: Any = None,
        source_hash_type: Any = None,
        source_size: Any = None,
        category_override: Any = None,
        option_exact: bool | None = None,
        option_alt: Any = None,
        inactive: bool = False,
    ) -> None:
        if not is_model_name(value):
            return
        if node_id is not None:
            explicit_widget = is_explicit_model_widget(widget)
            # Custom loaders frequently translate the widget label (for example
            # "模型"), so the file extension plus the loader node type is the
            # reliable signal. Non-loader custom nodes remain excluded.
            loader_node = is_loader_node_type(node_type)
            if not explicit_widget and not loader_node and not model_selector:
                return
        ref = Reference(
            name=normalize_path(value),
            category=(
                str(category_override)
                if isinstance(category_override, str) and category_override
                else context_category(widget, node_type) or classify(f"{hint} {value}", registered_categories)
            ),
            node_id=None if node_id is None else str(node_id),
            widget=None if widget is None else str(widget),
            node_type=None if node_type is None else str(node_type),
            strict=model_selector
            or is_explicit_model_widget(widget)
            or is_loader_node_type(node_type),
            official_missing=model_selector and model_value_valid is False,
            official_valid=model_selector and model_value_valid is True,
            source_url=source_url if isinstance(source_url, str) else None,
            source_hash=source_hash if isinstance(source_hash, str) else None,
            source_hash_type=source_hash_type if isinstance(source_hash_type, str) else None,
            source_size=int(source_size) if isinstance(source_size, (int, float)) and source_size > 0 else None,
            option_exact=option_exact if isinstance(option_exact, bool) else None,
            option_alt=option_alt if isinstance(option_alt, str) and option_alt.strip() else None,
            inactive=bool(inactive),
            raw=value,
        )
        found[(ref.name.lower(), ref.category, ref.node_id, ref.widget)] = ref

    def walk(
        value: Any,
        hint: str = "",
        node_id: Any = None,
        node_type: Any = None,
        inactive: bool = False,
    ) -> None:
        if isinstance(value, str):
            add(value, hint, node_id=node_id, node_type=node_type, inactive=inactive)
            return
        if isinstance(value, list):
            for item in value:
                walk(item, hint, node_id, node_type, inactive)
            return
        if not isinstance(value, dict):
            return

        current_id = value.get("id", node_id)
        current_type = value.get("type") or value.get("class_type") or node_type
        # 旁路 / 静音的节点照样收集，但打上 inactive 标记：它们的模型不影响本次运行，
        # 单独计数提示（既不会漏得无声无息，也不至于冒充「缺失」去催人下载）。
        node_inactive = bool(inactive or value.get("active") is False or value.get("inactive") is True)
        if isinstance(value.get("name"), str) and is_model_name(value["name"]):
            # 内嵌元数据：name 必有，directory / url / hash / size 都可能缺。
            # 旧实现要求 directory 也是字符串，只有 name+url 的条目整条被丢掉 ——
            # 既丢了「工作流声明了这个模型」这一条，也丢了卡片上的官方下载地址。
            meta_directory = value.get("directory") if isinstance(value.get("directory"), str) else None
            metadata.append({
                "name": normalize_path(value["name"]),
                "directory": meta_directory,
                "url": value.get("url") if isinstance(value.get("url"), str) else None,
                "hash": value.get("hash") if isinstance(value.get("hash"), str) else None,
                "hash_type": value.get("hash_type") if isinstance(value.get("hash_type"), str) else None,
                "size": value.get("size") if isinstance(value.get("size"), (int, float)) else None,
            })
            add(
                value["name"],
                f"{hint} {meta_directory or ''}",
                current_id,
                None,
                current_type,
                True,
                None,
                value.get("url"),
                value.get("hash"),
                value.get("hash_type"),
                value.get("size"),
                meta_directory,
                inactive=node_inactive,
            )
        if isinstance(value.get("widgets"), list):
            for widget in value["widgets"]:
                if isinstance(widget, dict):
                    widget_name = widget.get("name")
                    widget_value = widget.get("value")
                    widget_hint = f"{hint} {current_type or ''} {widget_name or ''}"

                    def add_widget_value(item: Any) -> None:
                        if isinstance(item, str):
                            add(
                                item,
                                widget_hint,
                                current_id,
                                widget_name,
                                current_type,
                                bool(widget.get("model_selector")),
                                widget.get("model_value_valid"),
                                widget.get("source_url"),
                                widget.get("source_hash"),
                                widget.get("source_hash_type"),
                                widget.get("source_size"),
                                widget.get("directory"),
                                widget.get("option_exact"),
                                widget.get("option_alt"),
                                node_inactive,
                            )
                        elif isinstance(item, list):
                            for nested in item:
                                add_widget_value(nested)
                        elif isinstance(item, dict):
                            for nested in item.values():
                                add_widget_value(nested)

                    add_widget_value(widget_value)

        for key, item in value.items():
            if key == "widgets":
                continue
            if current_id is None and key not in {"nodes", "models"}:
                continue
            walk(item, f"{hint} {current_type or ''} {key}", current_id, current_type, node_inactive)

    walk(payload)
    references = _enrich_with_metadata(list(found.values()), metadata) if metadata else list(found.values())
    located_names = {ref.name.lower() for ref in references if ref.node_id is not None}
    live_widget_refs = {
        (ref.name.lower(), ref.node_id)
        for ref in references
        if ref.node_id is not None and ref.widget is not None
    }
    filtered = [
        ref
        for ref in references
        if (
            (ref.node_id is not None or ref.name.lower() not in located_names)
            and not (
                ref.node_id is not None
                and ref.widget is None
                and (ref.name.lower(), ref.node_id) in live_widget_refs
            )
        )
    ]
    deduplicated: dict[tuple[str, str | None, str | None], Reference] = {}
    for ref in filtered:
        key = (ref.name.lower(), ref.node_id, ref.widget)
        current = deduplicated.get(key)
        if current is None or (ref.official_missing and not current.official_missing) or current.category == "unknown":
            deduplicated[key] = ref
    return list(deduplicated.values())


def load_installed(
    get_filename_list: Callable[[str], Iterable[str]], extra_categories: Iterable[str] = ()
) -> dict[str, list[str]]:
    installed: dict[str, list[str]] = {}
    categories = {alias for aliases in CATEGORY_ALIASES.values() for alias in aliases}
    categories.update(category for category in extra_categories if category and category != "unknown")
    for category in categories:
        try:
            # 保留后端返回的原始写法（Windows 上是反斜杠），它才是下拉选项里的字面值
            installed[category] = sorted({str(name) for name in get_filename_list(category)})
        except Exception:
            installed[category] = []
    return installed


def _reference_categories(reference: Reference, installed: dict[str, list[str]]) -> list[str]:
    """该引用优先搜索的分类；其余分类作为兜底（自定义节点常自建目录，比如 seedvr2）。"""
    preferred = CATEGORY_ALIASES.get(
        reference.category,
        CATEGORY_ALIASES["unknown"] if reference.category == "unknown" else (reference.category,),
    )
    ordered = [category for category in dict.fromkeys(preferred) if installed.get(category)]
    return ordered + [category for category in installed if category not in ordered and installed.get(category)]


def match_reference(reference: Reference, installed: dict[str, list[str]]) -> dict[str, Any]:
    """判定一条引用的真实状态。

    判据优先级（与 ComfyUI 自己的组合框语义对齐）：

    1. 控件下拉选项里就有这个写法 → 节点一定能加载，直接「已就绪」。
    2. 分类目录里存在同一相对路径、但写法不同（`\\` 与 `/`、大小写）→「待改指向」：
       文件在、节点能读，只是这个写法不在下拉选项里，给出正确写法让人一键改。
    3. 其它任意分类目录里存在同一相对路径 →「待改指向」（分类猜错 / 自定义目录）。
    4. 只有同名文件、子目录不同 →「待改指向」。
    5. 哪里都找不到 →「缺失」。

    旧实现把 2 直接当「已就绪」，导致「磁盘上有、但写法不在选项里」的引用被静默吞掉；
    旧实现也只在固定的别名分类里找，导致自定义节点自建目录里的文件被误报缺失。
    """
    if reference.option_exact is True:
        return {"status": "installed", "match": None}

    wanted_path = normalize_path(reference.name).lower()
    wanted_base = basename(reference.name).lower()
    official = set(OFFICIAL_CATEGORY_ALIASES.get(reference.category, (reference.category,)))
    literal = reference.raw if isinstance(reference.raw, str) else reference.name
    # 只有「控件确实拿到了选项、而当前写法明确不在里面」才要求字面一致；
    # 没有选项证据时沿用归一化比对，避免老调用方（不带 option_exact）行为漂移。
    strict_literal = reference.option_exact is False
    categories = _reference_categories(reference, installed)
    alias_count = len(
        [category for category in dict.fromkeys(
            CATEGORY_ALIASES.get(
                reference.category,
                CATEGORY_ALIASES["unknown"] if reference.category == "unknown" else (reference.category,),
            )
        ) if installed.get(category)]
    )

    def find(match_path: bool) -> tuple[str, str, bool] | None:
        for index, category in enumerate(categories):
            for candidate in installed.get(category, []):
                if match_path:
                    if normalize_path(candidate).lower() != wanted_path:
                        continue
                elif basename(candidate).lower() != wanted_base:
                    continue
                return candidate, category, index < alias_count
        return None

    same_path = find(True)
    if same_path is not None:
        name, category, in_alias = same_path
        if category in official and (not strict_literal or name == literal):
            # 该分类的选项里就是这个写法，ComfyUI 一定会认。
            # 若控件下拉里当时没有它（option_exact=False）而后端文件列表里有，
            # 说明前端那份选项是旧的（文件是页面加载之后才下载好的），标记出来让前端刷新下拉。
            stale = strict_literal and name == literal
            return {"status": "installed", "match": None, "option_stale": stale or None}
        if reference.official_valid and not strict_literal:
            # 前端已确认这个值就在控件选项里（宽松比对），只是文件落在别名/历史目录里
            return {"status": "installed", "match": None}
        return {
            "status": "adaptable",
            "match": {
                "name": reference.option_alt or name,
                "category": category,
                "confidence": 0.99 if category in official else 0.95,
                "reason": "path_spelling" if category in official else "category_mismatch",
                "auto_apply": reference.node_id is not None,
            },
        }

    same_base = find(False)
    if same_base is not None:
        name, category, in_alias = same_base
        if reference.official_valid and not strict_literal:
            return {"status": "installed", "match": None}
        return {
            "status": "adaptable",
            "match": {
                "name": reference.option_alt or name,
                "category": category,
                "confidence": 0.99,
                "reason": "exact_filename",
                "auto_apply": reference.node_id is not None,
            },
        }

    if reference.option_exact is False or reference.strict:
        return {"status": "missing", "match": None}
    return {"status": "external", "match": None}


def analyze(
    payload: Any,
    get_filename_list: Callable[[str], Iterable[str]],
    registered_categories: Iterable[str] = (),
) -> dict[str, Any]:
    registered_categories = tuple(registered_categories)
    references = extract_references(payload, registered_categories)
    installed = load_installed(
        get_filename_list,
        (*registered_categories, *(reference.category for reference in references)),
    )
    results = []
    for reference in references:
        results.append({**reference.as_dict(), **match_reference(reference, installed)})
    resolved_widgets = {
        (item["node_id"], item["widget"])
        for item in results
        if item["status"] == "installed" and item["node_id"] is not None and item["widget"] is not None
    }
    resolved_models = {
        (item["category"], basename(item["name"]).lower())
        for item in results
        if item["status"] == "installed"
    }
    exact_resolved: dict[str, set[tuple[str | None, str | None]]] = {}
    for item in results:
        if item["status"] == "installed" and item["node_id"] is not None and item["widget"] is not None:
            key = item["name"].lower()
            exact_resolved.setdefault(key, set()).add((item["node_id"], item["widget"]))
    unresolved_by_name: dict[str, dict[str, Any]] = {}
    active_results = [item for item in results if not item.get("inactive")]
    inactive_results = [item for item in results if item.get("inactive")]
    for item in active_results:
        if item["status"] not in {"adaptable", "missing"}:
            continue
        # 同一个文件被别的节点用「正确写法」引用，不代表这一处也能加载：
        # 写法（大小写 / 目录名 / 分隔符）不在控件选项里时，ComfyUI 的组合框校验过不了，
        # 必须单独提示「改成哪种写法」，所以 path_spelling 不参与同文件去重。
        spelling_only = (item.get("match") or {}).get("reason") == "path_spelling"
        if (
            (item["node_id"], item["widget"]) in resolved_widgets
            or (not spelling_only and (item["category"], basename(item["name"]).lower()) in resolved_models)
        or (item["name"].lower(), item["node_id"], item["widget"]) in {
                (name, nid, wid)
                for name, entries in exact_resolved.items()
                for nid, wid in entries
            }
        ):
            continue
        key = item["name"].lower()
        reference = {"node_id": item["node_id"], "widget": item["widget"], "node_type": item["node_type"]}
        current = unresolved_by_name.get(key)
        if (
            current is None
            or (item["official_missing"] and not current["official_missing"])
            or (
                item["status"] == "missing"
                and current["status"] == "adaptable"
                and item["official_missing"] == current["official_missing"]
            )
        ):
            item["referencing_nodes"] = [reference] if item["node_id"] is not None else []
            unresolved_by_name[key] = item
        elif item["node_id"] is not None:
            refs = current.setdefault("referencing_nodes", [])
            if reference not in refs:
                refs.append(reference)
    unresolved = list(unresolved_by_name.values())
    # 旁路 / 静音节点上的缺失单独汇总：不影响这一次运行，但要让用户知道「不是没识别到」
    inactive_by_name: dict[str, dict[str, Any]] = {}
    for item in inactive_results:
        if item["status"] not in {"adaptable", "missing"}:
            continue
        if item["name"].lower() in {model["name"].lower() for model in unresolved}:
            continue
        current = inactive_by_name.get(item["name"].lower())
        if current is None:
            inactive_by_name[item["name"].lower()] = {
                "name": item["name"],
                "category": item["category"],
                "status": item["status"],
                "match": item.get("match"),
                "node_type": item["node_type"],
                "referencing_nodes": (
                    [{"node_id": item["node_id"], "widget": item["widget"], "node_type": item["node_type"]}]
                    if item["node_id"] is not None
                    else []
                ),
                "count": 1,
            }
        else:
            current["count"] += 1
            reference = {"node_id": item["node_id"], "widget": item["widget"], "node_type": item["node_type"]}
            if item["node_id"] is not None and reference not in current["referencing_nodes"]:
                current["referencing_nodes"].append(reference)
    inactive_models = list(inactive_by_name.values())
    return {
        "summary": {
            "references": len(results),
            "installed": sum(item["status"] == "installed" for item in results),
            "adaptable": sum(item["status"] == "adaptable" for item in results),
            "missing": sum(item["status"] == "missing" for item in results),
            "external": sum(item["status"] == "external" for item in results),
            "unresolved": len(unresolved),
            "inactive_unresolved": len(inactive_models),
        },
        "models": unresolved,
        "models_inactive": inactive_models,
        # 文件确实在、后端文件列表里有、只是前端那份下拉选项是旧的（文件在页面加载后才下好）。
        # 前端拿到这份清单后重载一次节点定义，红框与「缺失」提示会一起消失。
        "stale_options": [
            {"node_id": item["node_id"], "widget": item["widget"], "name": item["name"]}
            for item in results
            if item.get("option_stale") and item["node_id"] is not None and item["widget"] is not None
        ],
    }
