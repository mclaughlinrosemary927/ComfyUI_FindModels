import sys
import asyncio
import json
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class Routes:
    def post(self, path):
        return lambda function: function

    def get(self, path):
        return lambda function: function


server = types.ModuleType("server")
server.PromptServer = types.SimpleNamespace(instance=types.SimpleNamespace(routes=Routes()))
folder_paths = types.ModuleType("folder_paths")
folder_paths.get_filename_list = lambda category: []
folder_paths.get_folder_paths = lambda category: [str(Path.cwd() / "models" / category)]
folder_paths.filename_list_cache = {}
folder_paths.models_dir = str(Path.cwd() / "models")
folder_paths.folder_names_and_paths = {
    category: ([str(Path.cwd() / "models" / category)], set())
    for category in ("checkpoints", "loras", "vae", "controlnet", "clip_vision", "text_encoders", "clip", "diffusion_models", "unet", "upscale_models", "embeddings", "audio_encoders")
}
sys.modules.setdefault("server", server)
sys.modules.setdefault("folder_paths", folder_paths)
sys.path.insert(0, str(Path.cwd().parent))

from ComfyUI_FindModels.find_models import (
    KNOWN_MODEL_SOURCES,
    QUARK_MODEL_LIBRARIES,
    _allowed_download_url,
    _allowed_quark_download_url,
    _annotate_registered_widget_categories,
    _clear_filename_cache,
    _choose_external_folder,
    _content_range_total,
    _direct_web_fallback,
    _exact_model_name,
    _exact_source_sort_key,
    _external_model_index,
    _external_model_index_for_names,
    _first_line,
    _install_success_text,
    _load_external_folders,
    _provider_rank,
    _quark_library_payload,
    _save_external_folders,
    _registered_model_extensions,
    _resolve_model_category,
    _is_model_payload,
    _move_external_model,
    _official_relative_model_name,
    _public_download_job,
    _quark_candidates_walk,
    _reveal_external_model,
    _transfer_external_model,
    _load_quark_cookie,
    _quark_download_url,
    _quark_token,
    _save_quark_cookie,
    _safe_filename,
    _size_value,
    _target_directory,
    scan_models,
)
import ComfyUI_FindModels.find_models as fm_module


# 模块级保险：任何用例忘记 patch 登录态路径时，也只会写到临时目录，
# 绝不允许碰到真实的 quark_auth/<key>.json（一次 _save_quark_cookie("") 就能删掉用户的真 Cookie）。
_AUTH_HOME = Path(tempfile.mkdtemp(prefix="fm-test-auth-"))
_AUTH_ORIGINAL = (
    fm_module.QUARK_AUTH_DIR,
    fm_module.QUARK_AUTH_CONFIG,
    fm_module.QUARK_LIBRARIES_CONFIG,
    fm_module.EXTERNAL_FOLDER_CONFIG,
)


def setUpModule():
    fm_module.QUARK_AUTH_DIR = _AUTH_HOME / "quark_auth"
    fm_module.QUARK_AUTH_CONFIG = _AUTH_HOME / "legacy_absent.json"
    # 模型库配置同样指向临时目录：用例里写配置不会污染插件目录，也不会被真实配置干扰
    fm_module.QUARK_LIBRARIES_CONFIG = _AUTH_HOME / "quark_libraries.json"
    # 外部模型库配置也隔离：用例里增删目录不会改动用户真实的 external_model_folder.json
    fm_module.EXTERNAL_FOLDER_CONFIG = _AUTH_HOME / "external_model_folder.json"


def tearDownModule():
    (
        fm_module.QUARK_AUTH_DIR,
        fm_module.QUARK_AUTH_CONFIG,
        fm_module.QUARK_LIBRARIES_CONFIG,
        fm_module.EXTERNAL_FOLDER_CONFIG,
    ) = _AUTH_ORIGINAL
    shutil.rmtree(_AUTH_HOME, ignore_errors=True)


class FastIndexWarmupTests(unittest.TestCase):
    """扫描要「提示一出现就有答案」：模型目录列表与外部索引不能每次都从头读（1.57.0）。

    锁住三条：
    1. custom_nodes 这类插件源码目录不算模型目录，读它纯属浪费（本机 4.4 万文件）；
    2. 外部库的分类映射一轮只构造一次，绝不放进逐文件的内层循环；
    3. /findmodels/warm 存在且可重复调用，同一时间只跑一份。
    """

    def test_plugin_source_folder_is_not_a_model_category(self):
        self.assertIn("custom_nodes", fm_module.LISTING_SKIP_CATEGORIES)
        # 连 folder_paths 都不该问：一旦去问，就是 4.4 万个文件
        with patch.object(folder_paths, "get_filename_list", side_effect=AssertionError("不应读取")):
            listing = fm_module._memoized_filename_list()
            self.assertEqual(listing("custom_nodes"), [])
            self.assertEqual(listing("custom_nodes"), [])

    def test_category_name_map_is_built_once_per_index(self):
        import inspect

        source = inspect.getsource(fm_module._external_model_index)
        # 映射在循环外构造：放进 for 里就退化成「每个文件几十次 Path.resolve」
        self.assertLess(source.index("official_names = _external_category_name_map()"),
                        source.index("for directory, _, files in os.walk"))
        hint = fm_module._external_category_hint(
            Path("E:/外部库/lora/Qwen/a.safetensors").resolve(),
            Path("E:/外部库").resolve(),
            {"lora": "loras"},
        )
        self.assertEqual(hint, "loras")

    def test_warm_route_exists_and_reports_state(self):
        import inspect

        self.assertTrue(inspect.iscoroutinefunction(fm_module._warm_model_indexes))
        self.assertTrue(inspect.iscoroutinefunction(fm_module.warm_model_indexes))
        for key in ("running", "ok", "categories", "external", "local"):
            self.assertIn(key, fm_module.WARM_STATE)

    def test_scan_returns_local_and_external_in_one_response(self):
        import inspect

        source = inspect.getsource(fm_module.scan_models)
        # 同一次响应里既有本地匹配结论（local_ready / local_relink），也有外部库候选
        self.assertIn('result["local_ready"] = local["ready"]', source)
        self.assertIn('model["external_candidates"] = candidates', source)
        # 外部索引必须走缓存入口，而不是每次请求都遍历外部库
        self.assertIn("await _external_candidates_index(", source)


class DownloadHelperTests(unittest.TestCase):
    def test_normalizes_quark_file_token_shapes(self):
        self.assertEqual(_quark_token(" token "), "token")
        self.assertEqual(_quark_token(["token"]), "token")
        self.assertEqual(_quark_token({"share_fid_token": "token"}), "token")

    def test_quick_scan_includes_exact_external_library_search(self):
        class Request:
            async def json(self):
                return {"quick": True, "nodes": []}

        analyzed = {
            "models": [],
            "summary": {"unresolved": 0, "references": 0},
        }
        with (
            patch("ComfyUI_FindModels.find_models.analyze", return_value=analyzed),
            patch("ComfyUI_FindModels.find_models._external_candidates_index", return_value={}) as external_search,
            patch("ComfyUI_FindModels.find_models._load_external_folders", return_value=[]),
        ):
            response = asyncio.run(scan_models(Request()))

        external_search.assert_called_once()
        self.assertIn(b'"quick": true', response.body)

    def test_allows_known_model_hosts(self):
        self.assertTrue(_allowed_download_url("https://civitai.com/api/download/models/1"))
        self.assertTrue(_allowed_download_url("https://huggingface.co/repo/resolve/main/model.safetensors"))
        self.assertTrue(_allowed_download_url("https://cdn-lfs.hf.co/file"))

    def test_rejects_unknown_or_insecure_hosts(self):
        self.assertFalse(_allowed_download_url("http://huggingface.co/model.safetensors"))
        self.assertFalse(_allowed_download_url("https://example.com/model.safetensors"))

    def test_allows_only_official_quark_download_hosts(self):
        self.assertTrue(_allowed_quark_download_url("https://download.uc.cn/model.safetensors"))
        self.assertTrue(_allowed_quark_download_url("https://drive-pc.quark.cn/model.safetensors"))
        self.assertFalse(_allowed_quark_download_url("https://example.com/model.safetensors"))

    def test_sanitizes_filename(self):
        self.assertEqual(_safe_filename("../../model.safetensors"), "model.safetensors")

    def test_normalizes_source_sizes(self):
        self.assertEqual(_size_value(1024), 1024)
        self.assertEqual(_size_value(2048, 1024), 2097152)
        self.assertIsNone(_size_value(None))

    def test_reads_total_size_from_content_range(self):
        self.assertEqual(_content_range_total("bytes 1024-2047/8192"), 8192)
        self.assertIsNone(_content_range_total(None))

    def test_public_download_job_hides_resume_payload_and_temp_path(self):
        public = _public_download_job({
            "id": "job",
            "status": "paused",
            "payload": {"url": "secret"},
            "temp_path": "private.part",
        })
        self.assertEqual(public, {"id": "job", "status": "paused"})

    def test_public_download_job_reports_speed_elapsed_and_eta(self):
        with patch("ComfyUI_FindModels.find_models.time.time", return_value=110):
            public = _public_download_job({
                "id": "job",
                "status": "downloading",
                "started_at": 100,
                "downloaded": 1000,
                "total": 5000,
            })
        self.assertEqual(public["elapsed"], 10)
        self.assertEqual(public["speed"], 100)
        self.assertEqual(public["eta"], 40)

    def test_source_filename_must_match_missing_model_exactly(self):
        self.assertTrue(_exact_model_name("folder/model.safetensors", "model.safetensors"))
        self.assertFalse(_exact_model_name("model-v1.safetensors", "model-v2.safetensors"))

    def test_rejects_git_lfs_pointer_as_model(self):
        path = Path.cwd() / "test-lfs-pointer.safetensors"
        path.write_bytes(b"version https://git-lfs.github.com/spec/v1\n" + b"x" * 1024)
        try:
            self.assertFalse(_is_model_payload(path))
        finally:
            path.unlink()

    def test_uses_matching_comfyui_model_folder(self):
        self.assertEqual(_target_directory("loras"), (Path.cwd() / "models" / "loras").resolve())

    def test_rejects_unknown_download_folder(self):
        with self.assertRaises(Exception):
            _target_directory("unknown")

    def test_supports_registered_dynamic_model_folder(self):
        original = folder_paths.get_folder_paths
        folder_paths.get_folder_paths = lambda category: (
            [str(Path.cwd() / "models" / category)] if category == "audio_encoders" else []
        )
        try:
            self.assertEqual(
                _target_directory("audio_encoders"),
                (Path.cwd() / "models" / "audio_encoders").resolve(),
            )
        finally:
            folder_paths.get_folder_paths = original

    def test_unknown_model_category_uses_exact_external_official_folder_hint(self):
        category = _resolve_model_category(
            {"name": "model.bin", "category": "unknown", "node_type": "CustomLoader", "widget": "model"},
            [{"path": "models/audio_encoders/model.bin", "category_hint": "audio_encoders"}],
        )
        self.assertEqual(category, "audio_encoders")

    def test_unknown_model_category_uses_exact_local_candidate_registration(self):
        category = _resolve_model_category(
            {
                "name": "model.bin",
                "category": "unknown",
                "node_type": "CustomLoader",
                "widget": "model",
                "match": {"name": "model.bin", "category": "audio_encoders"},
            },
            [],
        )
        self.assertEqual(category, "audio_encoders")

    def test_registered_node_category_overrides_generic_clip_guess(self):
        class ClipLoaderGGUF:
            @classmethod
            def INPUT_TYPES(cls):
                return {"required": {"clip_name": (["Z-Image-Engineer-V6-Q8_0.gguf"],)}}

        nodes = types.ModuleType("nodes")
        nodes.NODE_CLASS_MAPPINGS = {"CLIPLoader (GGUF)": ClipLoaderGGUF}
        original_get_filename_list = folder_paths.get_filename_list
        folder_paths.get_filename_list = lambda category: (
            ["Z-Image-Engineer-V6-Q8_0.gguf"] if category == "clip" else []
        )
        try:
            with patch.dict(sys.modules, {"nodes": nodes}):
                category = _resolve_model_category(
                    {
                        "name": "Z-Image-Engineer-V6-Q8_0.gguf",
                        "category": "text_encoders",
                        "node_type": "CLIPLoader (GGUF)",
                        "widget": "clip_name",
                    },
                    [],
                )
        finally:
            folder_paths.get_filename_list = original_get_filename_list

        self.assertEqual(category, "clip")

    def test_scan_annotation_resolves_clip_gguf_from_registered_node_folder(self):
        class ClipLoaderGGUF:
            @classmethod
            def INPUT_TYPES(cls):
                return {"required": {"clip_name": (["Z-Image-Engineer-V6-Q8_0.gguf"],)}}

        nodes = types.ModuleType("nodes")
        nodes.NODE_CLASS_MAPPINGS = {"CLIPLoader (GGUF)": ClipLoaderGGUF}
        original_get_filename_list = folder_paths.get_filename_list
        folder_paths.get_filename_list = lambda category: (
            ["Z-Image-Engineer-V6-Q8_0.gguf"] if category == "clip" else []
        )
        payload = {
            "nodes": [{
                "id": 75,
                "type": "CLIPLoader (GGUF)",
                "widgets": [{"name": "clip_name", "value": "Z-Image-Engineer-V6-Q8_0.gguf"}],
            }]
        }
        try:
            with patch.dict(sys.modules, {"nodes": nodes}):
                annotated = _annotate_registered_widget_categories(payload)
                result = scan_models.__globals__["analyze"](
                    annotated,
                    folder_paths.get_filename_list,
                    folder_paths.folder_names_and_paths.keys(),
                )
        finally:
            folder_paths.get_filename_list = original_get_filename_list

        self.assertEqual(annotated["nodes"][0]["widgets"][0]["directory"], "clip")
        self.assertEqual(result["models"], [])

    def test_supports_legacy_comfyui_folder_aliases(self):
        original = folder_paths.get_folder_paths
        folder_paths.get_folder_paths = lambda category: [] if category == "text_encoders" else [str(Path.cwd() / "models" / category)]
        try:
            self.assertEqual(_target_directory("text_encoders"), (Path.cwd() / "models" / "clip").resolve())
        finally:
            folder_paths.get_folder_paths = original

    def test_clears_matching_model_cache_after_download(self):
        folder_paths.filename_list_cache = {"loras": ("cached",), "vae": ("keep",)}
        _clear_filename_cache("loras")
        self.assertNotIn("loras", folder_paths.filename_list_cache)
        self.assertIn("vae", folder_paths.filename_list_cache)

    def test_default_libraries_are_empty(self):
        # 模型库默认必须为空：不替用户预置任何分享链接，列表只来自本机手动添加
        self.assertEqual(tuple(QUARK_MODEL_LIBRARIES), ())
        self.assertEqual(fm_module._quark_libraries(), [])

    def test_quark_download_uses_refreshed_singular_fid_token(self):
        calls = []

        async def fake_quark_json(session, method, path, *, share_id, data=None):
            calls.append((method, path, data))
            if "sharepage/token" in path:
                return {"data": {"stoken": "fresh-stoken"}}
            return {"data": [{"download_url": "https://download.uc.cn/model.safetensors"}]}

        async def fake_candidates(session, name, category, library):
            return [{
                "name": name,
                "quark": {
                    "share_id": library["share_id"],
                    "fid": "fresh-fid",
                    "fid_token": "fresh-token",
                    "filename": name,
                },
            }]

        with patch("ComfyUI_FindModels.find_models._quark_json", side_effect=fake_quark_json), patch(
            "ComfyUI_FindModels.find_models._quark_candidates", side_effect=fake_candidates
        ):
            url = asyncio.run(_quark_download_url(None, {
                "share_id": "share",
                "fid": "stale-fid",
                "fid_token": "stale-token",
                "filename": "model.safetensors",
            }))

        self.assertEqual(url, "https://download.uc.cn/model.safetensors")
        download_payload = calls[-1][2]
        self.assertEqual(download_payload["fids"], ["fresh-fid"])
        self.assertNotIn("fids_token", download_payload)
        self.assertEqual(download_payload["fid_token"], ["fresh-token"])

    def test_quark_search_recurses_and_paginates_until_exact_file(self):
        calls = []

        async def fake_quark_json(session, method, path, *, share_id, data=None):
            calls.append(path)
            if "sharepage/token" in path:
                return {"data": {"stoken": "token"}}
            if "pdir_fid=0" in path:
                return {"data": {"list": [{"dir": True, "fid": "nested", "file_name": "models"}]}}
            if "_page=1" in path:
                return {"data": {"list": [
                    {"dir": False, "fid": str(index), "file_name": f"other-{index}.safetensors", "share_fid_token": "x"}
                    for index in range(200)
                ]}}
            return {"data": {"list": [{
                "dir": False,
                "fid": "wanted",
                "file_name": "MODEL.SAFETENSORS",
                "share_fid_token": "wanted-token",
                "size": 2048,
            }]}}

        library = {"name": "Quark", "share_id": "share", "url": "https://pan.quark.cn/s/share"}
        with patch("ComfyUI_FindModels.find_models._quark_json", side_effect=fake_quark_json):
            # 逐层遍历是索引不可用时的兜底路径；正常路径走持久化索引（见 test_scan_performance.py）
            result = asyncio.run(_quark_candidates_walk(None, "model.safetensors", "unknown", library))

        self.assertEqual(result[-1]["name"], "MODEL.SAFETENSORS")
        self.assertEqual(result[-1]["confidence"], 1.0)
        # 兜底遍历与索引路径保持同一份“最小信息”：不下发任何访问令牌
        self.assertNotIn("fid_token", result[-1]["quark"])
        self.assertNotIn("wanted-token", str(result))
        self.assertEqual(result[-1]["browse_url"], f"{library['url']}?fid=nested")
        self.assertTrue(any("_page=2" in path for path in calls))

    def test_saves_and_clears_quark_cookie_locally(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "quark_auth.json"
            # 必须同时隔离目录：只改 QUARK_AUTH_CONFIG 会让读写落到真实 quark_auth/<key>.json，
            # 测试结束时的“清除”会把用户真实登录态删掉。
            with patch("ComfyUI_FindModels.find_models.QUARK_AUTH_CONFIG", config), patch(
                "ComfyUI_FindModels.find_models.QUARK_AUTH_DIR", Path(directory) / "quark_auth"
            ):
                _save_quark_cookie("foo=bar")
                self.assertEqual(_load_quark_cookie(), "foo=bar")
                _save_quark_cookie("")
                self.assertEqual(_load_quark_cookie(), "")
                self.assertFalse(config.exists())

    def test_direct_fallback_accepts_only_verified_exact_filename(self):
        async def fake_huggingface(session, name):
            return [
                {"provider": "Hugging Face", "name": name, "url": "https://huggingface.co/repo/resolve/main/model.safetensors"},
                {"provider": "Hugging Face", "name": "wrong.safetensors", "url": "https://huggingface.co/repo/resolve/main/wrong.safetensors"},
            ]

        async def fake_validate(session, candidate):
            return candidate

        with patch("ComfyUI_FindModels.find_models._huggingface_candidates", side_effect=fake_huggingface), patch(
            "ComfyUI_FindModels.find_models._civitai_candidates", return_value=[]
        ), patch("ComfyUI_FindModels.find_models._validate_web_candidate", side_effect=fake_validate):
            result = asyncio.run(_direct_web_fallback(None, "model.safetensors"))

        self.assertEqual(result["name"], "model.safetensors")

    def test_contains_verified_fantasytalking_source(self):
        source = KNOWN_MODEL_SOURCES["fantasytalking_fp16.safetensors"]
        self.assertEqual(source["name"], "fantasytalking_fp16.safetensors")
        self.assertTrue(source["url"].startswith("https://huggingface.co/Kijai/WanVideo_comfy/"))

    def test_external_model_index_only_contains_model_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "nested" / "wanted.safetensors"
            model.parent.mkdir()
            model.write_bytes(b"x" * 2048)
            (root / "notes.txt").write_text("not a model", encoding="utf-8")
            index = _external_model_index(root)
            self.assertEqual(index["wanted.safetensors"][0]["path"], str(model.resolve()))
            self.assertNotIn("notes.txt", index)

    def test_external_model_index_searches_deep_registered_model_extensions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "archive" / "models" / "detection" / "people" / "pose.pt2"
            model.parent.mkdir(parents=True)
            model.write_bytes(b"x" * 2048)
            index = _external_model_index(root)
            self.assertEqual(index["pose.pt2"][0]["path"], str(model.resolve()))
            self.assertEqual(index["pose.pt2"][0]["category_hint"], "detection")

    def test_external_priority_scan_finds_exact_deep_gguf_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wanted = root / "diffusion_models" / "Wan" / "Wan2.1-InfiniteTalk_Single_Q6_K.gguf"
            unrelated = root / "diffusion_models" / "Wan" / "another-model.gguf"
            duplicate = root / "archive" / "Wan2.1-InfiniteTalk_Single_Q6_K.gguf"
            wanted.parent.mkdir(parents=True)
            duplicate.parent.mkdir(parents=True)
            wanted.write_bytes(b"x" * 2048)
            unrelated.write_bytes(b"x" * 2048)
            duplicate.write_bytes(b"x" * 2048)

            index = _external_model_index_for_names(
                root,
                {"Wan/Wan2.1-InfiniteTalk_Single_Q6_K.gguf"},
                {"Wan/Wan2.1-InfiniteTalk_Single_Q6_K.gguf": "diffusion_models"},
            )

            self.assertEqual(list(index), ["wan2.1-infinitetalk_single_q6_k.gguf"])
            self.assertEqual(len(index["wan2.1-infinitetalk_single_q6_k.gguf"]), 1)
            self.assertEqual(index["wan2.1-infinitetalk_single_q6_k.gguf"][0]["path"], str(wanted.resolve()))
            self.assertEqual(index["wan2.1-infinitetalk_single_q6_k.gguf"][0]["category_hint"], "diffusion_models")

    def test_external_priority_scan_rejects_unicode_punctuation_variant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "loras" / "Qwen" / "任务拆解二次元,.safetensors"
            model.parent.mkdir(parents=True)
            model.write_bytes(b"x" * 2048)
            wanted = "Qwen/任务拆解二次元， .safetensors"

            index = _external_model_index_for_names(root, {wanted}, {wanted: "loras"})

            self.assertEqual(index, {})

    def test_external_model_index_scans_every_root_and_nested_subfolder(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            one = Path(first) / "a" / "b" / "one.safetensors"
            two = Path(second) / "deep" / "deeper" / "two.safetensors"
            one.parent.mkdir(parents=True)
            two.parent.mkdir(parents=True)
            one.write_bytes(b"x" * 2048)
            two.write_bytes(b"x" * 2048)

            index = _external_model_index([Path(first), Path(second)])

        self.assertEqual(sorted(index), ["one.safetensors", "two.safetensors"])
        self.assertEqual(index["two.safetensors"][0]["root"], str(Path(second).resolve()))

    def test_external_priority_scan_uses_later_roots_too(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            Path(first).joinpath("loras").mkdir()
            wanted = Path(second) / "loras" / "nested" / "Qwen" / "wanted.safetensors"
            wanted.parent.mkdir(parents=True)
            wanted.write_bytes(b"x" * 2048)

            index = _external_model_index_for_names(
                [Path(first), Path(second)],
                {"wanted.safetensors"},
                {"wanted.safetensors": "loras"},
            )

        self.assertEqual(index["wanted.safetensors"][0]["path"], str(wanted.resolve()))
        self.assertEqual(index["wanted.safetensors"][0]["category_hint"], "loras")

    def test_external_folders_roundtrip_and_legacy_single_path(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            saved = _save_external_folders([first, second, first, ""])
            self.assertEqual([str(path) for path in saved], [str(Path(first).resolve()), str(Path(second).resolve())])
            self.assertEqual([str(path) for path in _load_external_folders()], [str(Path(first).resolve()), str(Path(second).resolve())])

            # 旧版单目录配置必须照读：用户已有设置不能因为升级而失效
            fm_module.EXTERNAL_FOLDER_CONFIG.write_text(
                '{"path": ' + __import__("json").dumps(str(Path(second).resolve())) + "}",
                encoding="utf-8",
            )
            self.assertEqual([str(path) for path in _load_external_folders()], [str(Path(second).resolve())])

    def test_moves_external_model_from_any_configured_root(self):
        with (
            tempfile.TemporaryDirectory() as first,
            tempfile.TemporaryDirectory() as second,
            tempfile.TemporaryDirectory() as models,
        ):
            source = Path(second) / "nested" / "wanted.safetensors"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"x" * 2048)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                result = _move_external_model(
                    str(source),
                    "wanted.safetensors",
                    "loras",
                    [Path(first), Path(second)],
                )
            finally:
                folder_paths.get_folder_paths = original

        self.assertTrue(result["moved"])
        self.assertFalse(source.exists())

    def test_external_model_index_uses_custom_registered_extensions(self):
        original = folder_paths.folder_names_and_paths
        folder_paths.folder_names_and_paths = {
            **original,
            "custom_weights": ([str(Path.cwd() / "models" / "custom_weights")], {".weights"}),
        }
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                model = root / "many" / "nested" / "custom.weights"
                model.parent.mkdir(parents=True)
                model.write_bytes(b"x" * 2048)
                self.assertIn(".weights", _registered_model_extensions())
                self.assertIn("custom.weights", _external_model_index(root))
        finally:
            folder_paths.folder_names_and_paths = original

    def test_native_folder_selector_returns_selected_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = types.SimpleNamespace(returncode=0, stdout=f"\ufeff{directory}\n", stderr="")
            with patch("ComfyUI_FindModels.find_models.subprocess.run", return_value=completed) as run:
                self.assertEqual(_choose_external_folder(), Path(directory).resolve())
            script = run.call_args.args[0][-1]
            self.assertIn("$owner.TopMost = $true", script)
            self.assertIn("$dialog.ShowDialog($owner)", script)

    def test_moves_external_model_to_official_category_root(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as models:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                result = _move_external_model(
                    str(source),
                    "Wan/wanted.safetensors",
                    "diffusion_models",
                    Path(external).resolve(),
                )
            finally:
                folder_paths.get_folder_paths = original
            self.assertFalse(source.exists())
            self.assertTrue((Path(models) / "diffusion_models" / "wanted.safetensors").exists())
            self.assertEqual(result["relative_name"], "wanted.safetensors")

    def test_external_move_strips_redundant_official_folder_prefix(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as models:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                result = _move_external_model(
                    str(source),
                    "models/loras/characters/wanted.safetensors",
                    "loras",
                    Path(external).resolve(),
                )
            finally:
                folder_paths.get_folder_paths = original
            expected = Path(models) / "loras" / "wanted.safetensors"
            self.assertTrue(expected.exists())
            self.assertEqual(result["relative_name"], "wanted.safetensors")

    def test_official_relative_name_ignores_node_subfolders(self):
        self.assertEqual(
            _official_relative_model_name("Wan/wanted.safetensors", "diffusion_models").as_posix(),
            "wanted.safetensors",
        )

    def test_target_directory_prefers_canonical_official_folder_over_legacy_alias(self):
        original = folder_paths.get_folder_paths
        folder_paths.get_folder_paths = lambda category: [
            str(Path.cwd() / "models" / "unet"),
            str(Path.cwd() / "models" / "diffusion_models"),
        ] if category == "diffusion_models" else []
        try:
            self.assertEqual(
                _target_directory("diffusion_models"),
                (Path.cwd() / "models" / "diffusion_models").resolve(),
            )
        finally:
            folder_paths.get_folder_paths = original

    def test_target_directory_supports_official_uppercase_llm_category(self):
        original = folder_paths.get_folder_paths
        folder_paths.get_folder_paths = lambda category: [str(Path.cwd() / "models" / "LLM")] if category == "LLM" else []
        try:
            self.assertEqual(
                _target_directory("LLM"),
                (Path.cwd() / "models" / "LLM").resolve(),
            )
        finally:
            folder_paths.get_folder_paths = original

    def test_target_directory_supports_official_instantid_category(self):
        original = folder_paths.get_folder_paths
        folder_paths.get_folder_paths = lambda category: [str(Path.cwd() / "models" / "instantid")] if category == "instantid" else []
        try:
            self.assertEqual(
                _target_directory("instantid"),
                (Path.cwd() / "models" / "instantid").resolve(),
            )
        finally:
            folder_paths.get_folder_paths = original

    def test_external_move_rejects_wrong_filename(self):
        with tempfile.TemporaryDirectory() as external:
            source = Path(external) / "wrong.safetensors"
            source.write_bytes(b"x" * 2048)
            with self.assertRaises(Exception):
                _move_external_model(
                    str(source),
                    "wanted.safetensors",
                    "checkpoints",
                    Path(external).resolve(),
                )

    def test_external_move_rejects_punctuation_variant_filename(self):
        with tempfile.TemporaryDirectory() as external:
            source = Path(external) / "model,.safetensors"
            source.write_bytes(b"x" * 2048)
            with self.assertRaises(Exception):
                _move_external_model(
                    str(source),
                    "model，.safetensors",
                    "checkpoints",
                    Path(external).resolve(),
                )

    def test_external_move_never_overwrites_existing_model(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as models:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            target = Path(models) / "checkpoints" / "wanted.safetensors"
            target.parent.mkdir()
            target.write_bytes(b"existing" * 256)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                with self.assertRaises(Exception):
                    _move_external_model(
                        str(source),
                        "wanted.safetensors",
                        "checkpoints",
                        Path(external).resolve(),
                    )
            finally:
                folder_paths.get_folder_paths = original
            self.assertTrue(source.exists())
            self.assertTrue(target.exists())

    def test_copies_external_model_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as models:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                result = _transfer_external_model(
                    str(source),
                    "wanted.safetensors",
                    "loras",
                    Path(external).resolve(),
                    "copy",
                )
            finally:
                folder_paths.get_folder_paths = original
            target = Path(models) / "loras" / "wanted.safetensors"
            self.assertTrue(result["copied"])
            self.assertFalse(result["moved"])
            self.assertEqual(result["action"], "copy")
            # 复制的语义：源文件还在，目标文件内容与源一致
            self.assertTrue(source.exists())
            self.assertTrue(target.exists())
            self.assertEqual(source.read_bytes(), target.read_bytes())

    def test_copy_refuses_existing_target_and_leaves_source(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as models:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            target = Path(models) / "loras" / "wanted.safetensors"
            target.parent.mkdir()
            target.write_bytes(b"existing" * 256)
            original = folder_paths.get_folder_paths
            folder_paths.get_folder_paths = lambda category: [str(Path(models) / category)]
            try:
                with self.assertRaises(Exception):
                    _transfer_external_model(
                        str(source),
                        "wanted.safetensors",
                        "loras",
                        Path(external).resolve(),
                        "copy",
                    )
            finally:
                folder_paths.get_folder_paths = original
            self.assertTrue(source.exists())
            self.assertEqual(target.read_bytes(), b"existing" * 256)

    def test_reveal_opens_explorer_selecting_the_file(self):
        with tempfile.TemporaryDirectory() as external:
            source = Path(external) / "wanted.safetensors"
            source.write_bytes(b"x" * 2048)
            with patch("ComfyUI_FindModels.find_models.subprocess.Popen") as popen:
                result = _reveal_external_model(str(source), Path(external).resolve())
            popen.assert_called_once()
            command = popen.call_args.args[0]
            self.assertIn("/select,", command)
            # 路径必须整体带引号：explorer 遇到空格会从空格处截断
            self.assertIn(f'/select,"{source}"', command)
            self.assertEqual(result["name"], "wanted.safetensors")

    def test_reveal_rejects_path_outside_external_folders(self):
        with tempfile.TemporaryDirectory() as external, tempfile.TemporaryDirectory() as other:
            outside = Path(other) / "wanted.safetensors"
            outside.write_bytes(b"x" * 2048)
            with patch("ComfyUI_FindModels.find_models.subprocess.Popen") as popen:
                with self.assertRaises(Exception):
                    _reveal_external_model(str(outside), Path(external).resolve())
            popen.assert_not_called()

class QuarkLibraryLinkTests(unittest.TestCase):
    """模型库链接的解析、规范化、落盘与索引失效。"""

    def setUp(self):
        home = Path(tempfile.mkdtemp(prefix="fm-libs-"))
        self.config = home / "quark_libraries.json"
        self.check_config = home / "quark_library_check.json"
        self.pwd_config = home / "quark_passcodes.json"
        self._original = fm_module.QUARK_LIBRARIES_CONFIG
        self._original_check = fm_module.QUARK_LIBRARY_CHECK_CONFIG
        self._original_pwd = fm_module.QUARK_PASSCODES_CONFIG
        self._original_index = fm_module._QUARK_INDEX
        fm_module.QUARK_LIBRARIES_CONFIG = self.config
        # 检测结论同样隔离：否则真实 quark_library_check.json 会给 payload 补上 reachable 字段
        fm_module.QUARK_LIBRARY_CHECK_CONFIG = self.check_config
        # 提取码也必须隔离：本类有用例会写 quark_passcodes.json，绝不许可写用户的真实文件
        fm_module.QUARK_PASSCODES_CONFIG = self.pwd_config
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_PWD_CACHE = None
        fm_module._QUARK_INDEX = None

    def tearDown(self):
        fm_module.QUARK_LIBRARIES_CONFIG = self._original
        fm_module.QUARK_LIBRARY_CHECK_CONFIG = self._original_check
        fm_module.QUARK_PASSCODES_CONFIG = self._original_pwd
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_PWD_CACHE = None
        fm_module._QUARK_INDEX = self._original_index
        shutil.rmtree(self.config.parent, ignore_errors=True)

    def test_accepts_share_links_variants_and_bare_ids(self):
        for value in (
            "https://pan.quark.cn/s/fb913d649b18",
            "https://pan.quark.cn/s/fb913d649b18?pwd=1234",
            "https://pan.quark.cn/s/fb913d649b18?fid=abc#top",
            "pan.quark.cn/s/fb913d649b18",
            "  fb913d649b18  ",
            "<https://pan.quark.cn/s/fb913d649b18>",
        ):
            self.assertEqual(fm_module._parse_quark_share(value), "fb913d649b18", value)

    def test_rejects_foreign_hosts_and_non_share_paths(self):
        for value in (
            "",
            "https://evil.example/s/fb913d649b18",
            "https://pan.quark.cn/disk/fb913d649b18",
            "https://pan.quark.cn/s/",
            "ftp://pan.quark.cn/s/fb913d649b18",
            "偷懒的分享",
        ):
            self.assertEqual(fm_module._parse_quark_share(value), "", value)

    def test_normalizes_url_and_defaults_name(self):
        entry = fm_module._normalize_quark_library({"url": "https://pan.quark.cn/s/abcd1234?pwd=9", "name": "  我的 库  "}, 0)
        self.assertEqual(entry, {"name": "我的 库", "share_id": "abcd1234", "url": "https://pan.quark.cn/s/abcd1234"})
        unnamed = fm_module._normalize_quark_library({"share_id": "abcd1234"}, 2)
        self.assertEqual(unnamed["name"], "夸克模型库 3")

    def test_missing_config_stays_empty(self):
        # 没有配置文件 = 用户还没添加过库：保持空列表，不能凭空冒出分享链接
        self.assertFalse(self.config.exists())
        self.assertEqual(fm_module._quark_libraries(), [])

    def test_broken_config_stays_empty(self):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text("{ not json", encoding="utf-8")
        fm_module._QUARK_LIB_CACHE = None
        self.assertEqual(fm_module._quark_libraries(), [])

    def test_explicit_empty_list_stays_empty(self):
        # 用户删光链接是明确意图：不能因为空列表就偷偷把默认库加回来
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text('{"version": 1, "libraries": []}', encoding="utf-8")
        self.assertEqual(fm_module._quark_libraries(), [])

    def test_save_dedupes_and_invalidates_index(self):
        fm_module._QUARK_INDEX = object()  # 模拟已建好的索引
        libraries = [
            {"name": "库 A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "库 B", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
        ]
        fm_module._save_quark_libraries(libraries)
        self.assertIsNone(fm_module._QUARK_INDEX)
        payload = __import__("json").loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual([item["share_id"] for item in payload["libraries"]], ["aaa111", "bbb222"])
        self.assertEqual(fm_module._quark_libraries(), libraries)

    def test_stored_entries_are_canonicalized_on_read(self):
        # 手改配置文件塞进带参数的链接/重复项：读出来必须规范化去重
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(
            '{"version": 1, "libraries": ['
            '{"name": "A", "url": "https://pan.quark.cn/s/aaa111?pwd=1"},'
            '{"name": "A2", "url": "https://pan.quark.cn/s/aaa111"},'
            '{"name": "坏", "url": "https://example.com/s/bbb222"}]}',
            encoding="utf-8",
        )
        self.assertEqual(
            fm_module._quark_libraries(),
            [{"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"}],
        )

    def test_payload_treats_every_library_identically(self):
        # 用户后加的第 3、4…个库不得被标成“自定义”，结构必须与库 1、库 2 完全一致
        libraries = [
            {"name": "夸克模型库 1", "share_id": "fb913d649b18", "url": "https://pan.quark.cn/s/fb913d649b18"},
            {"name": "夸克模型库 2", "share_id": "4680ac866516", "url": "https://pan.quark.cn/s/4680ac866516"},
            {"name": "素材库", "share_id": "ccc333", "url": "https://pan.quark.cn/s/ccc333"},
        ]
        fm_module._save_quark_libraries(libraries)
        payload = _quark_library_payload()

        self.assertEqual(payload["count"], 3)
        self.assertEqual([item["share_id"] for item in payload["libraries"]], [item["share_id"] for item in libraries])
        self.assertEqual([item["index"] for item in payload["libraries"]], [0, 1, 2])
        for item in payload["libraries"]:
            self.assertEqual(set(item), {"name", "share_id", "url", "index"})

    def test_payload_merges_last_link_check(self):
        # 界面上的“连接正常 / 连接失败”来自上次检测结论，不必每次进面板都重新联网
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "B", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
        ])
        fm_module._save_library_check({
            "at": 1700000000.0,
            "source": "startup",
            "results": [
                {"share_id": "aaa111", "reachable": True, "reason": "", "checked_at": 1700000000.0},
                {"share_id": "bbb222", "reachable": False, "reason": "需要提取码，无法自动读取", "checked_at": 1700000000.0},
            ],
        })
        payload = _quark_library_payload()

        self.assertNotIn("defaults", payload)
        self.assertEqual(payload["link_check"]["source"], "startup")
        self.assertEqual(payload["link_check"]["at"], 1700000000.0)
        first, second = payload["libraries"]
        self.assertTrue(first["reachable"])
        self.assertFalse(second["reachable"])
        self.assertEqual(second["reason"], "需要提取码，无法自动读取")

    def test_payload_without_check_has_no_reachable_field(self):
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
        ])
        payload = _quark_library_payload()
        self.assertEqual(set(payload["libraries"][0]), {"name", "share_id", "url", "index"})
        self.assertEqual(payload["link_check"]["results"], [])

    def test_link_probe_reason_explains_failure(self):
        self.assertEqual(fm_module._library_probe_reason({"data": {"stoken": "x"}}), "")
        self.assertIn("网络", fm_module._library_probe_reason(None))
        self.assertIn("提取码", fm_module._library_probe_reason({"code": 41004, "message": "分享需要提取码"}))
        self.assertEqual(fm_module._library_probe_reason({"code": 41000, "message": "分享已取消"}), "分享已取消")
        self.assertIn("不可访问", fm_module._library_probe_reason({"code": 1}))

    def test_passcode_reason_is_not_a_dead_link(self):
        """「需要提取码」不是失效。

        没填码或带码被拒时，后端都会给出 needs_passcode=True；界面必须能用它
        把「卡在提取码」和「分享真的挂了」分开，否则用户填完码还会看到
        「1 个链接不可访问」。
        """
        need = fm_module._library_probe_reason({"code": 41004, "message": "分享需要提取码"})
        dead = fm_module._library_probe_reason({"code": 1})
        self.assertTrue(fm_module._library_needs_passcode(need))
        self.assertFalse(fm_module._library_needs_passcode(dead))
        self.assertFalse(fm_module._library_needs_passcode(""))
        self.assertFalse(fm_module._library_needs_passcode(None))

    def test_payload_marks_passcode_rows_explicitly(self):
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "B", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
        ])
        fm_module._save_library_check({
            "at": 1700000000.0,
            "source": "startup",
            "results": [
                {"share_id": "aaa111", "reachable": True, "reason": "", "checked_at": 1.0},
                {"share_id": "bbb222", "reachable": False, "reason": "需要提取码，无法自动读取", "checked_at": 1.0},
            ],
        })
        first, second = _quark_library_payload()["libraries"]
        self.assertFalse(first["needs_passcode"])
        self.assertTrue(second["needs_passcode"], "前端靠这个字段分流，不能再靠文本猜")

    def test_run_library_check_persists_startup_result(self):
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
        ])

        async def fake_probe(libraries, passcodes=None, timeout=None):
            return [
                {"share_id": item["share_id"], "reachable": True, "reason": "", "checked_at": 42.0}
                for item in libraries
            ]

        with patch.object(fm_module, "_probe_library_links", fake_probe):
            state = asyncio.run(fm_module._run_library_check("startup"))

        self.assertEqual(state["source"], "startup")
        self.assertFalse(state["running"])
        self.assertEqual([item["share_id"] for item in state["results"]], ["aaa111"])
        self.assertEqual(fm_module._load_library_check()["results"][0]["share_id"], "aaa111")

    def test_startup_check_verifies_saved_passcode(self):
        """启动检测必须把带码探测的结论回写到提取码表（这就是“每次启动联网校验”）。"""
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
        ])
        fm_module._save_quark_passcodes({"aaa111": {"code": "a1b2", "verified": None}})
        seen = {}

        async def fake_probe(libraries, passcodes=None, timeout=None):
            seen["codes"] = passcodes or {}
            return [
                {
                    "share_id": item["share_id"],
                    "reachable": True,
                    "reason": "",
                    "checked_at": 42.0,
                    "passcode_used": True,
                    "passcode_ok": True,
                }
                for item in libraries
            ]

        with patch.object(fm_module, "_probe_library_links", fake_probe):
            asyncio.run(fm_module._run_library_check("startup"))

        self.assertEqual(seen["codes"]["aaa111"]["code"], "a1b2", "探测必须拿到本机保存的码")
        saved = fm_module._quark_passcodes()["aaa111"]
        self.assertIs(saved["verified"], True)
        self.assertGreater(saved["verified_at"], 0)

    def test_run_library_check_marks_empty_config(self):
        fm_module._save_quark_libraries([])
        state = asyncio.run(fm_module._run_library_check("startup"))
        self.assertEqual(state["skipped"], "empty")
        self.assertEqual(state["results"], [])

    def test_quark_library_scope_text_follows_configuration(self):
        fm_module._save_quark_libraries([
            {"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "B", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
            {"name": "C", "share_id": "ccc333", "url": "https://pan.quark.cn/s/ccc333"},
        ])
        self.assertEqual(fm_module._quark_library_scope_text(), "3 个夸克模型库")
        fm_module._save_quark_libraries([])
        self.assertEqual(fm_module._quark_library_scope_text(), "当前配置的夸克模型库")

    def test_quark_rank_does_not_depend_on_library_name(self):
        # 第 4 个库的名字不在任何硬编码表里，也必须按夸克来源优先
        quark4 = {"provider": "夸克模型库 4", "quark": {"share_id": "ddd444"}, "confidence": 1.0}
        huggingface = {"provider": "Hugging Face", "confidence": 1.0}
        self.assertEqual(_provider_rank(quark4), 2)
        self.assertEqual(_provider_rank(huggingface), 0)
        ordered = sorted([huggingface, quark4], key=_exact_source_sort_key)
        self.assertEqual(ordered[0]["provider"], "夸克模型库 4")

    def test_index_hits_ignore_removed_library(self):
        index = fm_module.QuarkLibraryIndex(
            self.config.parent / "index.json",
            [{"name": "A", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"}],
            user_agent="test-agent",
            cookie=lambda: "",
        )
        index._data = {
            "files": {
                "m.safetensors": [
                    {"file_name": "m.safetensors", "fid": "keep", "size": 1, "dir_fid": "0", "share_id": "aaa111"},
                    {"file_name": "m.safetensors", "fid": "stale", "size": 1, "dir_fid": "0", "share_id": "zzz999"},
                ]
            }
        }
        index._loaded = True
        hits = index._hits("m.safetensors", index._data)
        self.assertEqual([hit["fid"] for hit in hits], ["keep"])

    def test_index_discards_cache_when_library_set_changed(self):
        import ComfyUI_FindModels.quark_library_index as qli

        cache = self.config.parent / "index.json"
        cache.write_text(
            '{"version": %d, "files": {}, "libraries": {"aaa111": {}}, "share_ids": ["aaa111"]}'
            % qli.INDEX_VERSION,
            encoding="utf-8",
        )
        index = fm_module.QuarkLibraryIndex(
            cache,
            [{"name": "B", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"}],
            user_agent="test-agent",
            cookie=lambda: "",
        )
        self.assertIsNone(index._read_disk())
        self.assertIsNone(index._current())


class QuarkLibraryOrderTests(unittest.TestCase):
    """拖拽排序：目标下标按“移动后的位置”算，越界按首尾钳制，无效目标不动。"""

    def setUp(self):
        home = Path(tempfile.mkdtemp(prefix="fm-order-"))
        self.config = home / "quark_libraries.json"
        self._original = fm_module.QUARK_LIBRARIES_CONFIG
        self._original_check = fm_module.QUARK_LIBRARY_CHECK_CONFIG
        self._original_index = fm_module._QUARK_INDEX
        fm_module.QUARK_LIBRARIES_CONFIG = self.config
        fm_module.QUARK_LIBRARY_CHECK_CONFIG = home / "quark_library_check.json"
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_INDEX = None
        self.libraries = [
            {"name": "夸克模型库 1", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "夸克模型库 2", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
            {"name": "夸克模型库 3", "share_id": "ccc333", "url": "https://pan.quark.cn/s/ccc333"},
            {"name": "夸克模型库 4", "share_id": "ddd444", "url": "https://pan.quark.cn/s/ddd444"},
        ]

    def tearDown(self):
        fm_module.QUARK_LIBRARIES_CONFIG = self._original
        fm_module.QUARK_LIBRARY_CHECK_CONFIG = self._original_check
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_INDEX = self._original_index
        shutil.rmtree(self.config.parent, ignore_errors=True)

    def _ids(self, libraries):
        return [item["share_id"] for item in libraries]

    def test_move_down_and_up_reorders_in_place(self):
        updated, position, reason = fm_module._move_quark_library(self.libraries, "aaa111", 2)
        self.assertEqual(reason, "")
        self.assertEqual(position, 2)
        self.assertEqual(self._ids(updated), ["bbb222", "ccc333", "aaa111", "ddd444"])
        # 原列表不被就地改动：调用方靠它做失败回滚
        self.assertEqual(self._ids(self.libraries), ["aaa111", "bbb222", "ccc333", "ddd444"])

        updated, position, _ = fm_module._move_quark_library(self.libraries, "ddd444", 1)
        self.assertEqual(position, 1)
        self.assertEqual(self._ids(updated), ["aaa111", "ddd444", "bbb222", "ccc333"])

    def test_move_clamps_to_top_and_bottom(self):
        # 拖到首行上方 / 末行下方时前端可能多算一格，必须按边界落地而不是丢弃
        updated, position, _ = fm_module._move_quark_library(self.libraries, "ddd444", -3)
        self.assertEqual(position, 0)
        self.assertEqual(self._ids(updated)[0], "ddd444")

        updated, position, _ = fm_module._move_quark_library(self.libraries, "aaa111", 99)
        self.assertEqual(position, 3)
        self.assertEqual(self._ids(updated)[-1], "aaa111")

    def test_invalid_targets_change_nothing(self):
        for target, reason in ((2, "same"), (None, "target"), ("x", "target"), ("", "target")):
            updated, position, got = fm_module._move_quark_library(self.libraries, "ccc333", target)
            self.assertEqual((position, got), (-1, reason), target)
            self.assertEqual(self._ids(updated), self._ids(self.libraries))

    def test_unknown_share_reports_missing(self):
        updated, position, reason = fm_module._move_quark_library(self.libraries, "zzz999", 0)
        self.assertEqual((position, reason), (-1, "missing"))
        self.assertEqual(self._ids(updated), self._ids(self.libraries))

    def test_adjacent_steps_match_a_one_row_drag(self):
        """相邻位置就是 to = 当前位置 ∓ 1：一步一格，来回一次回到原顺序。"""
        updated, position, reason = fm_module._move_quark_library(self.libraries, "ccc333", 1)
        self.assertEqual((reason, position), ("", 1))
        self.assertEqual(self._ids(updated), ["aaa111", "ccc333", "bbb222", "ddd444"])

        back, position, _ = fm_module._move_quark_library(updated, "ccc333", 2)
        self.assertEqual(position, 2)
        self.assertEqual(self._ids(back), self._ids(self.libraries))

    def test_auto_names_follow_the_new_positions(self):
        """移动后自动名里的数字要跟着位置走：序号是位置的函数，名字里的数字也是。"""
        updated, _, _ = fm_module._move_quark_library(self.libraries, "ddd444", 0)
        renamed = fm_module._renumber_quark_names(updated)
        self.assertEqual(self._ids(renamed), ["ddd444", "aaa111", "bbb222", "ccc333"])
        self.assertEqual(
            [item["name"] for item in renamed],
            ["夸克模型库 1", "夸克模型库 2", "夸克模型库 3", "夸克模型库 4"],
        )
        # 原列表不动：调用方靠它回滚
        self.assertEqual(self.libraries[0]["name"], "夸克模型库 1")

    def test_custom_names_are_never_rewritten(self):
        """用户自己写的备注名一个字都不许动，只扶正自动名。"""
        libraries = [
            {"name": "赤峰东 道具库", "share_id": "x1", "url": "https://pan.quark.cn/s/x1"},
            {"name": "夸克模型库 7", "share_id": "x2", "url": "https://pan.quark.cn/s/x2"},
            {"name": "夸克模型库", "share_id": "x3", "url": "https://pan.quark.cn/s/x3"},
            {"name": "", "share_id": "x4", "url": "https://pan.quark.cn/s/x4"},
        ]
        renamed = fm_module._renumber_quark_names(libraries)
        self.assertEqual(
            [item["name"] for item in renamed],
            ["赤峰东 道具库", "夸克模型库 2", "夸克模型库 3", "夸克模型库 4"],
        )

    def test_delete_heals_names_that_drifted(self):
        """删掉中间一条后，后面的名字要整体前移：不能出现第 2 项叫「夸克模型库 9」。"""
        drifted = [
            {"name": "夸克模型库 1", "share_id": "a", "url": "https://pan.quark.cn/s/a"},
            {"name": "夸克模型库 9", "share_id": "b", "url": "https://pan.quark.cn/s/b"},
        ]
        self.assertEqual(
            [item["name"] for item in fm_module._renumber_quark_names(drifted)],
            ["夸克模型库 1", "夸克模型库 2"],
        )

    def test_loading_the_config_heals_drifted_names(self):
        """用户不动列表也要看到正确编号：读取时就得扶正，不必等到下一次增删改。"""
        drifted = [
            {"name": "夸克模型库 1", "share_id": "aaa111", "url": "https://pan.quark.cn/s/aaa111"},
            {"name": "夸克模型库 9", "share_id": "bbb222", "url": "https://pan.quark.cn/s/bbb222"},
            {"name": "赤峰东 道具库", "share_id": "ccc333", "url": "https://pan.quark.cn/s/ccc333"},
        ]
        self.config.write_text(
            __import__("json").dumps({"libraries": drifted}, ensure_ascii=False), encoding="utf-8"
        )
        fm_module._QUARK_LIB_CACHE = None
        self.assertEqual(
            [item["name"] for item in fm_module._quark_libraries()],
            ["夸克模型库 1", "夸克模型库 2", "赤峰东 道具库"],
        )
        # 只读不写：文件内容保持原样，等下一次增删改再落盘
        self.assertIn("夸克模型库 9", self.config.read_text(encoding="utf-8"))

    def test_move_persists_and_invalidates_index(self):
        fm_module._save_quark_libraries(self.libraries)
        fm_module._QUARK_INDEX = object()  # 模拟已建好的索引：顺序变了就不该继续用
        current = fm_module._quark_libraries()
        updated, position, _ = fm_module._move_quark_library(current, "bbb222", 3)
        self.assertGreaterEqual(position, 0)
        fm_module._save_quark_libraries(updated)
        self.assertIsNone(fm_module._QUARK_INDEX)
        self.assertEqual(self._ids(fm_module._quark_libraries()), ["aaa111", "ccc333", "ddd444", "bbb222"])
        payload = __import__("json").loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(self._ids(payload["libraries"]), ["aaa111", "ccc333", "ddd444", "bbb222"])


class QuarkPasscodeTests(unittest.TestCase):
    """分享提取码：本机保存、联网校验（1.53.0 起）、结论只落 verified 一个字段。"""

    def setUp(self):
        home = Path(tempfile.mkdtemp(prefix="fm-pwd-"))
        self.libs = home / "quark_libraries.json"
        self.pwds = home / "quark_passcodes.json"
        self._original_libs = fm_module.QUARK_LIBRARIES_CONFIG
        self._original_pwds = fm_module.QUARK_PASSCODES_CONFIG
        fm_module.QUARK_LIBRARIES_CONFIG = self.libs
        fm_module.QUARK_PASSCODES_CONFIG = self.pwds
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_PWD_CACHE = None
        # 两个库：一个要提取码，一个普通分享
        fm_module._save_quark_libraries(
            [
                {"name": "需要密码的库", "share_id": "abc12345", "url": "https://pan.quark.cn/s/abc12345"},
                {"name": "普通库", "share_id": "def67890", "url": "https://pan.quark.cn/s/def67890"},
            ]
        )

    def tearDown(self):
        fm_module.QUARK_LIBRARIES_CONFIG = self._original_libs
        fm_module.QUARK_PASSCODES_CONFIG = self._original_pwds
        fm_module._QUARK_LIB_CACHE = None
        fm_module._QUARK_PWD_CACHE = None
        shutil.rmtree(self.libs.parent, ignore_errors=True)

    def test_code_is_normalised_and_stored_locally(self):
        fm_module._save_quark_passcodes(
            {"abc12345": {"code": " a1 B2 ", "verified": True, "verified_at": 1700000000.0}}
        )
        self.assertTrue(self.pwds.exists(), "提取码必须落到本机 json")
        saved = json.loads(self.pwds.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["passcodes"]["abc12345"]["code"], "a1B2")
        self.assertIs(saved["passcodes"]["abc12345"]["verified"], True)
        self.assertNotIn("invalid", saved["passcodes"]["abc12345"], "状态只能有一个字段")

    def test_bad_codes_are_rejected(self):
        for value in ("", "   ", "a1$b", "123456789"):
            self.assertEqual(fm_module._normalize_passcode(value), "", value)
        self.assertEqual(fm_module._normalize_passcode("9x8y"), "9x8y")

    def test_legacy_invalid_flag_migrates_to_verified_false(self):
        """1.51/1.52 落盘的 invalid=True 要当成一次未通过的校验读回来。"""
        self.pwds.write_text(
            json.dumps({"version": 1, "passcodes": {"abc12345": {"code": "a1b2", "invalid": True}}}),
            encoding="utf-8",
        )
        fm_module._QUARK_PWD_CACHE = None
        item = fm_module._quark_passcodes()["abc12345"]
        self.assertIs(item["verified"], False)
        self.assertNotIn("invalid", item)

    def test_verified_state_survives_round_trip(self):
        fm_module._save_quark_passcodes({"abc12345": {"code": "a1b2", "verified": False}})
        self.assertIs(fm_module._quark_passcodes()["abc12345"]["verified"], False)
        fm_module._save_quark_passcodes({})
        self.assertEqual(fm_module._quark_passcodes(), {})

    def test_apply_verdicts_only_writes_decisive_results(self):
        """网络异常（passcode_ok=None）不得把用户的码标成失效。"""
        passcodes = {
            "abc12345": {"code": "a1b2", "verified": None, "verified_at": 0},
            "def67890": {"code": "zzzz", "verified": True, "verified_at": 5},
        }
        changed = fm_module._apply_passcode_verdicts(
            passcodes,
            [
                {"share_id": "abc12345", "passcode_used": True, "passcode_ok": None},
                {"share_id": "def67890", "passcode_used": True, "passcode_ok": False},
            ],
        )
        self.assertTrue(changed)
        self.assertIsNone(passcodes["abc12345"]["verified"], "无法判定的结果不能覆盖旧结论")
        self.assertIs(passcodes["def67890"]["verified"], False)

    def test_apply_verdicts_skips_rows_without_passcode(self):
        passcodes = {"abc12345": {"code": "a1b2", "verified": None, "verified_at": 0}}
        changed = fm_module._apply_passcode_verdicts(
            passcodes,
            [{"share_id": "abc12345", "passcode_used": False, "passcode_ok": None}],
        )
        self.assertFalse(changed)
        self.assertIsNone(passcodes["abc12345"]["verified"])

    def test_passcode_of_removed_share_is_pruned(self):
        """分享链接被替换（share_id 变了）后，旧码必须作废并如实回报。"""
        fm_module._save_quark_passcodes(
            {
                "abc12345": {"code": "a1b2", "verified": True},
                "gone0000": {"code": "zzzz", "verified": True},
            }
        )
        payload = fm_module._quark_passcode_payload()
        self.assertIn("abc12345", payload["passcodes"])
        self.assertNotIn("gone0000", payload["passcodes"])
        self.assertEqual(payload["pruned"], ["gone0000"])

    def test_payload_exposes_single_verdict_field(self):
        fm_module._save_quark_passcodes(
            {"abc12345": {"code": "a1b2", "verified": True, "verified_at": 1700000000.0}}
        )
        item = fm_module._quark_passcode_payload()["passcodes"]["abc12345"]
        self.assertIs(item["verified"], True)
        self.assertEqual(item["verified_at"], 1700000000.0)
        self.assertNotIn("invalid", item)

    def test_library_passcode_feed_is_shared_with_index_and_download(self):
        """索引、直链、客户端转存都必须从同一个入口取码。"""
        fm_module._save_quark_passcodes({"abc12345": {"code": "a1b2", "verified": True}})
        self.assertEqual(fm_module._library_passcode("abc12345"), "a1b2")
        self.assertEqual(fm_module._library_passcode("https://pan.quark.cn/s/abc12345"), "a1b2")
        self.assertEqual(fm_module._library_passcode("def67890"), "")
        self.assertEqual(fm_module._library_passcode(""), "")

    def test_probe_sends_saved_passcode_and_reports_verdict(self):
        """启动检测必须带码请求，并把结果分成 reachable / needs_passcode / passcode_ok。"""
        source = Path(fm_module.__file__).read_text(encoding="utf-8")
        start = source.index("async def _probe_library_links(")
        body = source[start : source.index("\ndef ", start + 1)]
        self.assertIn('"passcode": code', body, "检测请求必须带本机保存的提取码")
        self.assertIn('"passcode_ok"', body)
        self.assertIn('"passcode_used"', body)
        # 校验结论只允许通过 _apply_passcode_verdicts 落地
        checker = source[source.index("async def _run_library_check(") :]
        checker = checker[: checker.index("\ndef ", checker.index("async def _run_library_check(") + 1)]
        self.assertIn("_apply_passcode_verdicts", checker)
        self.assertIn("_quark_passcodes()", checker)

    def test_passcode_is_never_printed(self):
        """码可以进请求体，但绝不能进日志或异常文案。"""
        source = Path(fm_module.__file__).read_text(encoding="utf-8")
        for line in source.splitlines():
            if "print(" not in line:
                continue
            self.assertNotIn("passcode", line.lower(), f"日志里出现提取码变量：{line.strip()}")


class QuarkClientCookieSourceTests(unittest.TestCase):
    """独立 CLI 的 load_cookie 必须能读加密存储，而不是只认已删除的明文文件。"""

    def setUp(self):
        import ComfyUI_FindModels.quark_auth_crypto as crypto
        import ComfyUI_FindModels.quark_client_fetch as qcf

        self.crypto = crypto
        self.qcf = qcf
        self._original = qcf.PLUGIN_DIR
        self.root = Path(tempfile.mkdtemp(prefix="fm-qcf-cookie-"))
        qcf.PLUGIN_DIR = self.root

    def tearDown(self):
        self.qcf.PLUGIN_DIR = self._original
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_encrypted(self, name: str, cookie: str) -> None:
        auth_dir = self.root / "quark_auth"
        auth_dir.mkdir(parents=True, exist_ok=True)
        blob = self.crypto.encrypt_payload({"cookie": cookie}, auth_dir)
        (auth_dir / name).write_text(__import__("json").dumps(blob), encoding="utf-8")

    def test_reads_default_visitor_record(self):
        self._write_encrypted("local.json", "__pus=A; __puus=B")
        self.assertEqual(self.qcf.load_cookie(), "__pus=A; __puus=B")

    def test_reads_single_visitor_record(self):
        self._write_encrypted("u_deadbeef0000000000.json", "__pus=C")
        self.assertEqual(self.qcf.load_cookie(), "__pus=C")

    def test_falls_back_to_legacy_plaintext(self):
        (self.root / "quark_auth.json").write_text('{"cookie": "__pus=OLD"}', encoding="utf-8")
        self.assertEqual(self.qcf.load_cookie(), "__pus=OLD")

    def test_returns_empty_when_nothing_stored(self):
        self.assertEqual(self.qcf.load_cookie(), "")


class TestConfigIsolationTests(unittest.TestCase):
    """护栏：任何会写提取码配置的测试类都必须在 setUp 里换掉真实路径。

    背景（真实事故）：`QuarkLibraryLinkTests` 曾经没隔离 `QUARK_PASSCODES_CONFIG`，
    新增的「启动校验回写」用例把用户的真实 `quark_passcodes.json` 覆盖成了测试假值，
    用户已保存的提取码当场丢失。隔离配置不能靠自觉，要有源码级检查。
    """

    def test_passcode_writers_isolate_the_real_file(self):
        source = Path(__file__).read_text(encoding="utf-8")
        blocks: list[tuple[str, str]] = []
        current = ""
        for line in source.splitlines():
            if line.startswith("class "):
                current = line.split("(")[0].replace("class ", "").strip()
                blocks.append((current, ""))
            elif blocks:
                blocks[-1] = (blocks[-1][0], blocks[-1][1] + line + "\n")
        writers = [(name, body) for name, body in blocks if "_save_quark_passcodes(" in body]
        self.assertTrue(writers, "至少应有一个写提取码的测试类，护栏本身要能生效")
        for name, body in writers:
            self.assertIn(
                "QUARK_PASSCODES_CONFIG =",
                body,
                f"{name} 会调用 _save_quark_passcodes，必须先把 QUARK_PASSCODES_CONFIG 指到临时目录",
            )
            self.assertIn(
                "_QUARK_PWD_CACHE = None",
                body,
                f"{name} 换路径后必须清掉提取码缓存，否则会读到上一份配置",
            )


class InstallResultTextTests(unittest.TestCase):
    """M4：安装结束只输出一句话，成功说清耗时/依赖，失败说清阶段。"""

    def test_success_text_lists_duration_and_dependencies(self):
        text = _install_success_text(
            {"title": "a/b"},
            {"title": "a/b", "action": "installed", "duration": 12.4, "dependencies": 3},
        )
        self.assertEqual(text, "a/b 安装完成 · 耗时 12.4s · 依赖 3 个")

    def test_update_with_install_py_and_renamed_dir_is_reported(self):
        text = _install_success_text(
            {},
            {
                "title": "ComfyUI-Foo",
                "action": "updated",
                "duration": 3.0,
                "dependencies": 0,
                "install_py": True,
                "renamed_from": "ComfyUI-Foo.git",
            },
        )
        self.assertIn("ComfyUI-Foo 更新完成", text)
        self.assertIn("已执行 install.py", text)
        self.assertIn("目录已从 ComfyUI-Foo.git 改名", text)

    def test_rescue_text_does_not_claim_a_usable_install(self):
        text = _install_success_text({}, {"title": "x", "rescue": True})
        self.assertIn("救援模式", text)
        self.assertIn(".disabled", text)

    def test_failure_reason_uses_first_non_empty_line(self):
        self.assertEqual(_first_line("fatal: not found\nsecond line"), "fatal: not found")
        self.assertEqual(_first_line("\n   \n"), "未知错误")

    def test_failure_reason_prefers_error_line_over_progress_noise(self):
        # git 的第一行只是 “Cloning into …”，真正的原因在最后一行
        self.assertEqual(
            _first_line("Cloning into 'x'...\nfatal: could not read Username for 'https://github.com'"),
            "fatal: could not read Username for 'https://github.com'",
        )


if __name__ == "__main__":
    unittest.main()
