"""扫描性能 / 自动下载（模型库索引）/ 嵌套本地模型识别 的回归测试。

覆盖三个线上问题的根因：
1. “扫描失败：Fetch timeout” —— 单轮扫描内每个模型目录只读一次；
2. “自动下载未启动：Fetch timeout” —— 自动下载接口立即返回，查库走持久化索引并在任务内完成；
3. 模型在 models 的嵌套子目录里 —— 文件名完全一致 + 位于节点模型目录 + 魔数/大小校验 + 候选唯一 才算匹配。
"""

import asyncio
import base64
import importlib
import json
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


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
    for category in ("loras", "checkpoints", "unet", "diffusion_models", "LLM")
}
sys.modules.setdefault("server", server)
sys.modules.setdefault("folder_paths", folder_paths)
# 插件模块引用的是 sys.modules 里登记的那份桩（可能来自先加载的测试模块）
folder_paths = sys.modules["folder_paths"]
sys.path.insert(0, str(Path.cwd().parent))
sys.path.insert(0, str(Path.cwd()))

from ComfyUI_FindModels import find_models as fm  # noqa: E402
from ComfyUI_FindModels import quark_auth_crypto as qac  # noqa: E402


# 模块级保险：登录态读写一律落到临时目录，防止某个用例漏 patch 时删掉用户真实 Cookie。
_AUTH_HOME = Path(tempfile.mkdtemp(prefix="fm-test-auth-"))
_AUTH_ORIGINAL = (fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG)


def setUpModule():
    fm.QUARK_AUTH_DIR = _AUTH_HOME / "quark_auth"
    fm.QUARK_AUTH_CONFIG = _AUTH_HOME / "legacy_absent.json"


def tearDownModule():
    fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG = _AUTH_ORIGINAL
    shutil.rmtree(_AUTH_HOME, ignore_errors=True)


class FakeIndex:
    """内存版夸克模型库索引：不触网。"""

    def __init__(self, hits, similar=()):
        self.hits = hits
        self.similar_items = list(similar)
        self.resolved = []
        self.invalidated = False
        self.ensure_calls = 0

    async def ensure(self, **_kwargs):
        self.ensure_calls += 1
        return {}

    async def lookup(self, filename):
        key = fm.basename(filename).casefold()
        hits = [hit for hit in self.hits if hit["file_name"].casefold() == key]
        hits.sort(key=lambda hit: 0 if hit["share_id"] == "fb913d649b18" else 1)
        return hits

    async def similar(self, name, **_kwargs):
        return self.similar_items

    async def resolve(self, entry):
        self.resolved.append(dict(entry))
        if entry.get("gone"):
            return None
        return {**entry, "fid_token": "fresh-token", "stoken": "stoken-" + entry["share_id"]}

    def invalidate(self):
        self.invalidated = True

    def status(self):
        return {"available": True, "files": 1623, "age_seconds": 120}


def library_hit(name="wanted.safetensors", share_id="fb913d649b18", size=4096, **extra):
    return {
        "file_name": name,
        "share_id": share_id,
        "fid": "fid-" + share_id,
        "fid_token": "stale-token",
        "dir_fid": "dir-" + share_id,
        "size": size,
        "provider": "夸克模型库 1" if share_id == "fb913d649b18" else "夸克模型库 2",
        "url": f"https://pan.quark.cn/s/{share_id}",
        **extra,
    }


def response_json(response):
    return json.loads(response.text)


class QuarkIndexCandidateTests(unittest.TestCase):
    def test_candidates_come_from_index_without_walking(self):
        index = FakeIndex(
            [library_hit(share_id="4680ac866516"), library_hit()],
            similar=[{**library_hit("wanted_v2.safetensors"), "confidence": 0.8}],
        )
        with patch.object(fm, "_quark_index", return_value=index), patch(
            "ComfyUI_FindModels.find_models._quark_json", side_effect=AssertionError("不应逐层遍历")
        ):
            result = asyncio.run(fm._quark_candidates(None, "folder/wanted.safetensors", "loras"))

        self.assertEqual([item["name"] for item in result[:2]], ["wanted.safetensors", "wanted.safetensors"])
        # 库 1 → 库 2
        self.assertEqual([item["provider"] for item in result[:2]], ["夸克模型库 1", "夸克模型库 2"])
        self.assertTrue(all(item["confidence"] == 1.0 for item in result[:2]))
        self.assertEqual(result[0]["quark"]["dir_fid"], "dir-fb913d649b18")
        self.assertEqual(result[2]["confidence"], 0.8)

    def test_index_failure_reports_real_reason(self):
        class Broken(FakeIndex):
            async def lookup(self, filename):
                raise fm.LibraryIndexError("no_cookie", "未找到夸克登录 Cookie")

        with patch.object(fm, "_quark_index", return_value=Broken([])):
            with self.assertRaises(fm.LibraryIndexError) as caught:
                asyncio.run(fm._quark_candidates(None, "wanted.safetensors", "loras"))
        self.assertEqual(caught.exception.message, "未找到夸克登录 Cookie")


class AutoFetchTests(unittest.TestCase):
    def setUp(self):
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()

    def tearDown(self):
        for task in fm.DOWNLOAD_TASKS.values():
            task.cancel()
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()

    def test_auto_fetch_returns_immediately_then_downloads_with_resolved_hit(self):
        index = FakeIndex([library_hit()])
        downloaded = []

        async def fake_download(payload, progress=None):
            downloaded.append((dict(payload), progress is not None))
            return {"downloaded": True, "size": 4096, "filename": payload["filename"]}

        async def scenario():
            request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "wanted.safetensors", "category": "loras"}))
            response = await fm.auto_fetch_model(request)
            body = response_json(response)
            self.assertEqual(body["status"], "started")
            self.assertEqual(body["job"]["status"], "searching")
            self.assertNotIn("payload", body["job"])
            await fm.DOWNLOAD_TASKS[body["job"]["id"]]
            return body["job"]["id"]

        with patch.object(fm, "_quark_index", return_value=index), patch(
            "ComfyUI_FindModels.find_models._download_model_payload", side_effect=fake_download
        ):
            job_id = asyncio.run(scenario())

        job = fm.DOWNLOAD_JOBS[job_id]
        self.assertEqual(job["status"], "completed")
        payload = downloaded[0][0]
        self.assertEqual(payload["size"], 4096)
        self.assertEqual(payload["quark"]["fid"], "fid-fb913d649b18")
        self.assertEqual(payload["quark"]["dir_fid"], "dir-fb913d649b18")
        # 查库阶段刷新过 token 的文件信息交给下载阶段复用，不暴露给前端
        self.assertEqual(job["provider"], "夸克模型库 1")
        self.assertNotIn("quark_hit", fm._public_download_job(job))
        self.assertNotIn("quark_hit", job)

    def test_auto_fetch_failure_states(self):
        # 库 1 的文件已不在原目录（索引过期）→ 转库 2；库 2 正常
        index = FakeIndex([library_hit(gone=True), library_hit(share_id="4680ac866516")])
        index.status = lambda: {"available": True, "files": 1623, "age_seconds": 600}
        seen = []

        async def fake_download(payload, progress=None):
            seen.append(payload)
            return {"downloaded": True, "size": 4096, "filename": payload["filename"]}

        async def scenario():
            request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "Wanted.safetensors", "category": "loras"}))
            response = await fm.auto_fetch_model(request)
            await fm.DOWNLOAD_TASKS[response_json(response)["job"]["id"]]

        with patch.object(fm, "_quark_index", return_value=index), patch(
            "ComfyUI_FindModels.find_models._download_model_payload", side_effect=fake_download
        ):
            asyncio.run(scenario())
        self.assertEqual(seen[0]["quark"]["share_id"], "4680ac866516")
        self.assertFalse(index.invalidated)

    def test_auto_fetch_reports_real_reason_when_missing(self):
        index = FakeIndex([])
        index.status = lambda: {"available": True, "files": 1623, "age_seconds": 7200}

        async def scenario():
            request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "absent.safetensors", "category": "loras"}))
            response = await fm.auto_fetch_model(request)
            # 接口返回时任务刚创建、尚未让出事件循环：接口本身不等查库结果
            task = fm.DOWNLOAD_TASKS[response_json(response)["job"]["id"]]
            self.assertEqual(index.ensure_calls, 0)
            await task
            self.assertEqual(index.ensure_calls, 1)

        with patch.object(fm, "_quark_index", return_value=index), patch(
            "ComfyUI_FindModels.find_models._download_model_payload", side_effect=AssertionError("不应下载")
        ):
            asyncio.run(scenario())

        job = next(iter(fm.DOWNLOAD_JOBS.values()))
        self.assertEqual(job["status"], "failed")
        self.assertIn("均未找到文件名完全一致", job["error"])
        self.assertTrue("1623" in job["error"])
        # 纯未命中不能把索引清掉，否则下一次查询又要重建 40 秒
        self.assertFalse(index.invalidated)
        self.assertIsNone(job["phase"])

    def test_failed_job_does_not_block_a_retry(self):
        index = FakeIndex([])

        async def scenario():
            request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "absent.safetensors", "category": "loras"}))
            first = response_json(await fm.auto_fetch_model(request))
            await fm.DOWNLOAD_TASKS[first["job"]["id"]]
            self.assertEqual(fm.DOWNLOAD_JOBS[first["job"]["id"]]["status"], "failed")
            index.hits.append(library_hit("absent.safetensors"))  # 文件随后被加进模型库 → 再次复制同名应当能重试成功
            second = response_json(await fm.auto_fetch_model(request))
            self.assertEqual(second["status"], "started")
            self.assertNotEqual(second["job"]["id"], first["job"]["id"])
            await fm.DOWNLOAD_TASKS[second["job"]["id"]]

        with patch.object(fm, "_quark_index", return_value=index), patch(
            "ComfyUI_FindModels.find_models._download_model_payload",
            side_effect=AsyncMock(return_value={"downloaded": True, "size": 4096, "filename": "absent.safetensors"}),
        ):
            asyncio.run(scenario())
        self.assertEqual(len(fm.DOWNLOAD_JOBS), 1)
        self.assertEqual(next(iter(fm.DOWNLOAD_JOBS.values()))["status"], "completed")

    def test_paused_job_is_reported_as_duplicate(self):
        paused = {"id": "paused-job", "status": "paused", "filename": "absent.safetensors", "category": "loras"}
        fm.DOWNLOAD_JOBS[paused["id"]] = paused

        async def scenario():
            request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "absent.safetensors", "category": "loras"}))
            return response_json(await fm.auto_fetch_model(request))

        body = asyncio.run(scenario())
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(body["job"]["id"], "paused-job")
        self.assertEqual(len(fm.DOWNLOAD_JOBS), 1)

    def test_elapsed_freezes_when_job_is_finished(self):
        now = time.time()
        failed = {"id": "f", "status": "failed", "filename": "a.bin", "started_at": now - 900, "updated_at": now - 800}
        self.assertEqual(fm._public_download_job(failed)["elapsed"], 100.0)
        failed["updated_at"] = now - 899.9
        self.assertEqual(fm._public_download_job(failed)["elapsed"], 0.1)
        running = {"id": "r", "status": "downloading", "filename": "a.bin", "started_at": now - 5, "updated_at": now - 4, "downloaded": 500}
        self.assertGreaterEqual(fm._public_download_job(running)["elapsed"], 5.0)

    def test_active_statuses_cover_searching(self):
        self.assertIn("searching", fm.ACTIVE_DOWNLOAD_STATUSES)


class DownloadJobListTests(unittest.TestCase):
    """下载任务的选源顺序、已取消任务移除、暂停/取消竞争、瞬时速度。

    线上问题（2026-11-26）：
    1. 夸克库里有同名模型，但“查找下载来源”把 Hugging Face 排在第一位，用户点了第一个 → 走境外直链 9 MB/s；
    2. 取消任务后它一直以“已取消”留在下载任务列表里；
    3. 暂停过程中点取消，任务被改回“已暂停”；
    4. 任务列表里的速度是“自启动以来的平均值”，被查库/转存的等待时间拖低，看不出真实下载速度。
    """

    def setUp(self):
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()

    def tearDown(self):
        for task in fm.DOWNLOAD_TASKS.values():
            task.cancel()
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()

    def test_quark_source_ranks_before_web_sources_with_same_confidence(self):
        candidates = [
            {"provider": "Hugging Face", "name": "m.safetensors", "confidence": 1.0},
            {"provider": "夸克模型库 2", "name": "m.safetensors", "confidence": 1.0, "quark": {"share_id": "lib2"}},
            {"provider": "Civitai", "name": "m.safetensors", "confidence": 1.0},
            {"provider": "夸克模型库 1", "name": "m.safetensors", "confidence": 1.0, "quark": {"share_id": "lib1"}},
        ]
        candidates.sort(key=fm._exact_source_sort_key)
        self.assertEqual(
            [candidate["provider"] for candidate in candidates],
            ["夸克模型库 1", "夸克模型库 2", "Hugging Face", "Civitai"],
        )
        # 夸克内部仍按库 1 → 库 2；网页来源内部按置信度
        web = [
            {"provider": "Hugging Face", "name": "m.safetensors", "confidence": 0.9},
            {"provider": "Civitai", "name": "m.safetensors", "confidence": 1.0},
        ]
        web.sort(key=fm._exact_source_sort_key)
        self.assertEqual([candidate["provider"] for candidate in web], ["Civitai", "Hugging Face"])

    def test_find_sources_puts_exact_quark_candidate_first(self):
        web = [{"provider": "Hugging Face", "name": "wanted.safetensors", "url": "https://huggingface.co/a/b/resolve/main/wanted.safetensors", "confidence": 1.0}]
        quark = [fm._quark_candidate(library_hit(), 1.0)]
        request = types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"name": "folder/wanted.safetensors", "category": "loras"}))
        with patch.object(fm, "_civitai_candidates", new=AsyncMock(return_value=[])), patch.object(
            fm, "_huggingface_candidates", new=AsyncMock(return_value=list(web))
        ), patch.object(fm, "_quark_candidates", new=AsyncMock(return_value=list(quark))), patch.object(
            fm, "_validate_web_candidate", new=AsyncMock(side_effect=lambda session, candidate: dict(candidate))
        ):
            body = response_json(asyncio.run(fm.find_sources(request)))
        providers = [candidate["provider"] for candidate in body["candidates"]]
        self.assertEqual(body["exact_count"], 2)
        self.assertEqual(body["quark_exact_count"], 1)
        self.assertEqual(providers[0], "夸克模型库 1")
        self.assertEqual(providers[1], "Hugging Face")
        self.assertTrue(body["candidates"][0]["downloadable"] and body["candidates"][0]["exact"])

    def test_refresh_drops_cancelled_jobs_and_keeps_the_rest(self):
        now = time.time()
        fm.DOWNLOAD_JOBS.update({
            "cancelled": {"id": "cancelled", "status": "cancelled", "filename": "a.safetensors", "created_at": now, "updated_at": now},
            "failed": {"id": "failed", "status": "failed", "filename": "b.safetensors", "created_at": now, "updated_at": now},
            "downloading": {"id": "downloading", "status": "downloading", "filename": "c.safetensors", "created_at": now, "updated_at": now},
        })
        body = response_json(asyncio.run(fm.download_model_jobs(types.SimpleNamespace())))
        self.assertEqual([job["id"] for job in body["jobs"]], ["failed", "downloading"])
        self.assertNotIn("cancelled", fm.DOWNLOAD_JOBS)
        # 再刷新一次：列表稳定，不会反复变动
        again = response_json(asyncio.run(fm.download_model_jobs(types.SimpleNamespace())))
        self.assertEqual([job["id"] for job in again["jobs"]], ["failed", "downloading"])

    @staticmethod
    def _request(job_id):
        return types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"job_id": job_id}))

    @staticmethod
    async def _blocked_download(_payload, progress=None):
        progress.update(status="downloading", downloaded=0, total=1, updated_at=1.0)
        await asyncio.sleep(3600)

    def _running_job(self):
        job = {"id": "j", "status": "queued", "filename": "wanted.safetensors", "category": "loras", "created_at": time.time()}
        fm.DOWNLOAD_JOBS[job["id"]] = job
        fm.DOWNLOAD_TASKS["j"] = asyncio.create_task(fm._run_download_job("j", {"filename": "wanted.safetensors", "category": "loras"}))
        return job

    def test_cancel_clicked_while_pausing_stays_cancelled(self):
        async def scenario():
            job = self._running_job()
            await asyncio.sleep(0.05)
            self.assertEqual(job["status"], "downloading")
            pausing = asyncio.create_task(fm.pause_download_model(self._request("j")))
            await asyncio.sleep(0.05)  # 暂停请求已发出，任务刚停下、暂停请求还没返回
            self.assertIn(job["status"], {"pausing", "paused"})
            await fm.cancel_download_model(self._request("j"))  # 用户此时点了“取消”
            await pausing
            return job

        with patch.object(fm, "_download_model_payload", new=self._blocked_download):
            job = asyncio.run(scenario())
        self.assertEqual(job["status"], "cancelled")
        # 之后刷新任务列表：已取消的任务不再出现
        body = response_json(asyncio.run(fm.download_model_jobs(types.SimpleNamespace())))
        self.assertEqual(body["jobs"], [])

    def test_pause_without_cancel_ends_paused(self):
        async def scenario():
            job = self._running_job()
            await asyncio.sleep(0.05)
            paused = response_json(await fm.pause_download_model(self._request("j")))
            self.assertEqual(paused["status"], "paused")
            return job

        with patch.object(fm, "_download_model_payload", new=self._blocked_download):
            job = asyncio.run(scenario())
        self.assertEqual(job["status"], "paused")
        # 已暂停的任务仍然显示在任务列表里，可以“继续”
        body = response_json(asyncio.run(fm.download_model_jobs(types.SimpleNamespace())))
        self.assertEqual([item["id"] for item in body["jobs"]], ["j"])

    def test_failed_job_does_not_block_download_start(self):
        url = "https://huggingface.co/a/b/resolve/main/wanted.safetensors"
        payload = {"url": url, "filename": "wanted.safetensors", "category": "loras", "size": 4096}
        attempts = []

        async def flaky(_payload, progress=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("第一次失败")
            return {"downloaded": True, "filename": "wanted.safetensors", "relative_name": "wanted.safetensors", "category": "loras", "size": 4096}

        def request():
            return types.SimpleNamespace(json=lambda: asyncio.sleep(0, result=dict(payload)))

        async def scenario():
            first = response_json(await fm.start_download_model(request()))
            await fm.DOWNLOAD_TASKS[first["id"]]
            self.assertEqual(fm.DOWNLOAD_JOBS[first["id"]]["status"], "failed")
            second = response_json(await fm.start_download_model(request()))
            await fm.DOWNLOAD_TASKS[second["id"]]
            return first, second

        with patch.object(fm, "_download_model_payload", new=flaky):
            first, second = asyncio.run(scenario())
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(fm.DOWNLOAD_JOBS), 1)
        self.assertEqual(fm.DOWNLOAD_JOBS[second["id"]]["status"], "completed")

    def test_speed_reports_recent_rate_and_hides_private_probe_state(self):
        job = {"id": "j", "status": "downloading", "started_at": 100.0, "downloaded": 1000, "total": 50000}
        with patch.object(fm.time, "time", return_value=110.0):
            first = fm._public_download_job(job)  # 第一次没有样本：仍是平均速度
        self.assertEqual(first["speed"], 100)
        with patch.object(fm.time, "time", return_value=112.0):
            job["downloaded"] = 41000  # 这 2 秒里下了 40000 字节 = 20000 B/s
            second = fm._public_download_job(job)
        self.assertEqual(second["speed"], 20000.0)
        self.assertEqual(second["eta"], 0.5)  # 剩 9000 字节，按瞬时速度约 0.45 秒
        for key in ("_speed_at", "_speed_bytes", "_speed_now"):
            self.assertIn(key, job)
            self.assertNotIn(key, second)


def valid_safetensors(path: Path, size=4096):
    """最小的合法 safetensors：8 字节小端头长度 + JSON 头 + 数据区。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b'{"__metadata__":{}}'
    path.write_bytes(len(header).to_bytes(8, "little") + header + b" " * (size - 8 - len(header)))
    return path


class NestedLocalMatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        fm._NODE_CATEGORY_CACHE.clear()
        fm._LISTING_SET_CACHE.clear()

    def tearDown(self):
        self.temp.cleanup()
        fm._NODE_CATEGORY_CACHE.clear()
        fm._LISTING_SET_CACHE.clear()

    def run_match(self, listing, model=None, value="v16_int8_convrot.safetensors", expected_size=None):
        payload = {"nodes": [{"id": 3, "type": "UNETLoader", "widgets": [{"name": "unet_name", "value": value}]}]}
        model = model or {
            "name": "v16_int8_convrot.safetensors",
            "category": "diffusion_models",
            "node_id": 3,
            "widget": "unet_name",
            "node_type": "UNETLoader",
            "source_size": expected_size,
        }
        with patch.object(folder_paths, "get_filename_list", lambda category: list(listing)), patch.object(
            folder_paths, "get_folder_paths", lambda category: [str(self.root)]
        ), patch.object(fm, "_node_registered_category", return_value="diffusion_models"):
            result = fm._match_local_models(payload, [model], [self.root])
        return result

    def test_nested_file_with_exact_name_is_matched_and_relinked(self):
        valid_safetensors(self.root / "Krea2" / "v16_int8_convrot.safetensors")
        result = self.run_match(["Krea2/v16_int8_convrot.safetensors"])
        self.assertEqual(len(result["ready"]), 1)
        self.assertEqual(result["relink"], [])
        reference = result["ready"][0]["references"][0]
        self.assertEqual(reference["relative_name"], "Krea2/v16_int8_convrot.safetensors")
        self.assertTrue(reference["needs_relink"])
        self.assertNotIn("path", reference)

    def test_reference_already_targeting_nested_file_needs_no_relink(self):
        valid_safetensors(self.root / "Krea2" / "v16_int8_convrot.safetensors")
        result = self.run_match(["Krea2/v16_int8_convrot.safetensors"], value="Krea2/v16_int8_convrot.safetensors")
        self.assertFalse(result["ready"][0]["references"][0]["needs_relink"])

    def test_trusted_size_mismatch_keeps_model_missing(self):
        valid_safetensors(self.root / "Krea2" / "v16_int8_convrot.safetensors", size=2048)
        result = self.run_match(["Krea2/v16_int8_convrot.safetensors"], expected_size=4096)
        self.assertEqual(result, {"ready": [], "relink": []})

    def test_invalid_payload_keeps_model_missing(self):
        path = self.root / "Krea2" / "v16_int8_convrot.safetensors"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"<html>login" + b" " * 4096)
        result = self.run_match(["Krea2/v16_int8_convrot.safetensors"])
        self.assertEqual(result, {"ready": [], "relink": []})

    def test_ambiguous_duplicates_are_not_matched(self):
        valid_safetensors(self.root / "a" / "v16_int8_convrot.safetensors")
        valid_safetensors(self.root / "b" / "v16_int8_convrot.safetensors")
        result = self.run_match(["a/v16_int8_convrot.safetensors", "b/v16_int8_convrot.safetensors"])
        self.assertEqual(result, {"ready": [], "relink": []})

    def test_other_folder_only_gets_a_hint(self):
        valid_safetensors(self.root / "elsewhere" / "v16_int8_convrot.safetensors")
        result = self.run_match([])  # 该节点的模型目录列不出这个文件
        self.assertEqual(result, {"ready": [], "relink": []})
        index = fm._local_scan_index([self.root])
        model = {"name": "v16_int8_convrot.safetensors"}
        fm._reset_local_scan_cache()
        hints = fm._local_elsewhere(index, model)
        self.assertEqual(hints[0]["relative"], "elsewhere/v16_int8_convrot.safetensors")
        self.assertTrue(hints[0]["valid"])

    def test_widget_spanning_several_folders_confirms_file_in_each_candidate(self):
        """VAELoader 被插件扩展为 vae + vae_approx 时：选项横跨两个目录，唯一分类解析不出来，
        但本地识别要在每个候选目录里分别确认 —— 文件只在 vae_approx 里就按 vae_approx 认。"""
        approx = self.root / "vae_approx"
        valid_safetensors(approx / "taew2.safetensors")

        class PatchedVaeLoader:
            @staticmethod
            def INPUT_TYPES():
                return {"required": {"vae_name": (["a.safetensors", "taew2.safetensors"],)}}

        nodes = types.ModuleType("nodes")
        nodes.NODE_CLASS_MAPPINGS = {"PatchedVaeLoader": PatchedVaeLoader}
        listings = {
            "vae": ["a.safetensors"],
            "vae_approx": ["taew2.safetensors"],
            "loras": ["x.safetensors"],
        }
        registered = {category: ([str(self.root / category)], {".safetensors"}) for category in listings}

        def folder_paths_for(category):
            return [str(self.root / "vae")] if category == "vae" else [str(approx)] if category == "vae_approx" else []

        payload = {"nodes": [{"id": 7, "type": "PatchedVaeLoader", "widgets": [{"name": "vae_name", "value": "taew2.safetensors"}]}]}
        model = {"name": "taew2.safetensors", "category": "unknown", "node_id": 7, "widget": "vae_name", "node_type": "PatchedVaeLoader",
                 "referencing_nodes": [{"node_id": 7, "widget": "vae_name", "node_type": "PatchedVaeLoader"}]}
        with patch.dict(sys.modules, {"nodes": nodes}), patch.object(folder_paths, "folder_names_and_paths", registered), patch.object(
            folder_paths, "get_filename_list", lambda category: list(listings.get(category, []))
        ), patch.object(folder_paths, "get_folder_paths", folder_paths_for):
            try:
                fm._NODE_CATEGORY_CACHE.clear()
                fm._new_listing_generation()
                candidates = fm._node_category_candidates("PatchedVaeLoader", "vae_name", "absent.safetensors")
                self.assertEqual(sorted(candidates), ["vae", "vae_approx"])
                self.assertIsNone(fm._node_registered_category("PatchedVaeLoader", "vae_name", "absent.safetensors"))
                # 引用值就在其中一个候选目录里 → 分类可收窄
                self.assertEqual(fm._node_category_candidates("PatchedVaeLoader", "vae_name", "a.safetensors"), ["vae"])
                result = fm._match_local_models(payload, [model], [self.root])
            finally:
                fm._NODE_CATEGORY_CACHE.clear()
                fm._LISTING_SET_CACHE.clear()

        self.assertEqual(len(result["ready"]), 1)
        reference = result["ready"][0]["references"][0]
        self.assertEqual((reference["category"], reference["relative_name"]), ("vae_approx", "taew2.safetensors"))

    def test_v3_schema_node_uses_schema_source_folder(self):
        """V3 节点（io.ComfyNode + define_schema）没有 v1 选项列表：
        必须从 schema 源码里认出它读的是 vae_approx，否则会把 vae 目录里的同名文件当成已安装。"""
        approx = self.root / "vae_approx"
        valid_safetensors(approx / "taeh3.safetensors")
        valid_safetensors(self.root / "vae" / "taeh3.safetensors")

        class V3PreviewOverride:
            @staticmethod
            def define_schema():
                return {"inputs": ["tiny_vae"]}

        nodes = types.ModuleType("nodes")
        nodes.NODE_CLASS_MAPPINGS = {"V3PreviewOverride": V3PreviewOverride}
        listings = {"vae": ["taeh3.safetensors"], "vae_approx": ["taeh3.safetensors"]}
        registered = {category: ([str(self.root / category)], {".safetensors"}) for category in listings}
        schema_source = (
            "def define_schema(cls):\n"
            "    return io.Schema(inputs=[io.Combo.Input('tiny_vae', "
            "options=['none'] + folder_paths.get_filename_list('vae_approx'))])\n"
        )
        with patch.dict(sys.modules, {"nodes": nodes}), patch.object(
            folder_paths, "folder_names_and_paths", registered
        ), patch.object(
            folder_paths, "get_filename_list", lambda category: list(listings.get(category, []))
        ), patch.object(
            fm.inspect, "getsource", lambda method: schema_source
        ):
            try:
                fm._NODE_CATEGORY_CACHE.clear()
                fm._new_listing_generation()
                self.assertEqual(
                    fm._node_registered_category("V3PreviewOverride", "tiny_vae", "taeh3.safetensors"),
                    "vae_approx",
                )
            finally:
                fm._NODE_CATEGORY_CACHE.clear()
                fm._LISTING_SET_CACHE.clear()

    def test_v3_combo_spec_options_are_parsed(self):
        self.assertEqual(
            fm._spec_option_values(["COMBO", {"options": ["none", "taeh3.safetensors"]}]),
            ["none", "taeh3.safetensors"],
        )
        self.assertEqual(fm._spec_option_values([["a.safetensors"], {"default": "a.safetensors"}]), ["a.safetensors"])
        self.assertIsNone(fm._spec_option_values(["STRING", {}]))

    def test_category_listing_is_read_once_per_scan(self):
        calls = []

        def listing(category):
            calls.append(category)
            return [f"{len(calls)}.safetensors"]

        with patch.object(folder_paths, "get_filename_list", listing), patch.object(
            fm, "_LISTING_GENERATION", 0
        ):
            fm._new_listing_generation()
            first = fm._category_listing_set("loras")
            second = fm._category_listing_set("loras")
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 1)
            fm._new_listing_generation()
            fm._category_listing_set("loras")
            self.assertEqual(len(calls), 2)
        fm._LISTING_SET_CACHE.clear()


class ExistingLocalModelTests(unittest.TestCase):
    """点“下载”时目标文件已存在：完整合法判为“本地已就绪（完成）”，残缺则备份后重下。

    线上问题：夸克客户端已经把文件下完，接着又点一次下载，后端用一句
    “Model already exists” 把任务判成 failed，界面显示“下载失败”，与实际磁盘状态相反。
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.loras = Path(self.temp.name) / "loras"
        self.loras.mkdir(parents=True, exist_ok=True)
        self.patchers = [
            patch.object(folder_paths, "folder_names_and_paths", {"loras": ([str(self.loras)], set())}),
            patch.object(folder_paths, "get_folder_paths", lambda category: [str(self.loras)]),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    @staticmethod
    def payload(size):
        return {
            "filename": "wanted.safetensors",
            "category": "loras",
            "url": "https://huggingface.co/x/y",
            "size": size,
        }

    def test_existing_complete_model_completes_instead_of_failing(self):
        valid_safetensors(self.loras / "wanted.safetensors", size=4096)
        progress = {"id": "j", "status": "queued"}
        result = asyncio.run(fm._download_model_payload(self.payload(4096), progress))
        self.assertTrue(result["local_existing"])
        self.assertEqual(result["size"], 4096)
        self.assertEqual(result["relative_name"], "wanted.safetensors")
        self.assertEqual(progress["status"], "completed")
        self.assertEqual(progress["phase"], "local_exists")
        self.assertTrue((self.loras / "wanted.safetensors").exists())

    def test_local_model_ready_requires_payload_and_matching_size(self):
        truncated = self.loras / "tiny.safetensors"
        truncated.write_bytes(b"\x00" * 64)
        self.assertFalse(fm._local_model_ready(truncated, None))
        page = self.loras / "page.safetensors"
        page.write_bytes(b"<html><body>login</body></html>" + b" " * 2048)
        self.assertFalse(fm._local_model_ready(page, None))
        good = valid_safetensors(self.loras / "good.safetensors", size=4096)
        self.assertTrue(fm._local_model_ready(good, 4096))
        # 大小超出 1MB 容差：不能认成同一个文件
        self.assertFalse(fm._local_model_ready(good, 8 * 1024 * 1024))

    def test_invalid_existing_file_is_backed_up_before_redownload(self):
        broken = self.loras / "wanted.safetensors"
        broken.write_bytes(b"\x00" * 64)
        progress = {"id": "j", "status": "queued"}
        payload = self.payload(None)
        payload["url"] = "https://127.0.0.1:9/none"
        with patch.object(fm, "_allowed_download_url", return_value=True):
            with self.assertRaises(fm.web.HTTPException):
                asyncio.run(fm._download_model_payload(payload, progress))
        backups = list(self.loras.glob("wanted.safetensors.invalid-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_size, 64)  # 用户文件被保留，只是改名
        self.assertFalse(broken.exists())


class QuarkCookieIsolationTests(unittest.TestCase):
    """多用户隔离：每个访问者一份登录态，互不可见，接口与任务列表都不泄露 Cookie。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original = (fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG)
        fm.QUARK_AUTH_DIR = self.root / "quark_auth"
        fm.QUARK_AUTH_CONFIG = self.root / "legacy_absent.json"
        fm._CURRENT_USER.set(fm.LOCAL_USER_KEY)
        fm.DOWNLOAD_JOBS.clear()

    def tearDown(self):
        fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG = self.original
        fm._CURRENT_USER.set(fm.LOCAL_USER_KEY)
        fm.DOWNLOAD_JOBS.clear()
        self.temp.cleanup()

    @staticmethod
    def request(client_id=None, comfy_user=None):
        headers = {}
        if client_id:
            headers[fm.CLIENT_ID_HEADER] = client_id
        if comfy_user:
            headers["Comfy-User"] = comfy_user
        return types.SimpleNamespace(headers=headers, query={})

    def test_each_client_gets_its_own_cookie(self):
        key_a = fm._bind_request_user(self.request(client_id="alice"))
        fm._save_quark_cookie("cookie-A", key_a)
        key_b = fm._bind_request_user(self.request(client_id="bob"))
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(fm._load_quark_cookie(key_a), "cookie-A")
        self.assertEqual(fm._load_quark_cookie(key_b), "")

    def test_storage_name_does_not_expose_identity(self):
        key = fm._storage_key(fm._identity_seed(self.request(client_id="alice-secret-id")))
        self.assertTrue(key.startswith("u_"))
        self.assertNotIn("alice", key)

    def test_comfy_user_header_takes_priority(self):
        request = self.request(client_id="c1", comfy_user=json.dumps({"id": "u42"}))
        self.assertEqual(fm._identity_seed(request), "comfy:u42")

    def test_legacy_single_file_only_serves_local_identity(self):
        legacy = self.root / "legacy.json"
        legacy.write_text(json.dumps({"cookie": "legacy-cookie"}), encoding="utf-8")
        fm.QUARK_AUTH_CONFIG = legacy
        self.assertEqual(fm._load_quark_cookie(fm.LOCAL_USER_KEY), "legacy-cookie")
        self.assertEqual(fm._load_quark_cookie(fm._storage_key("client:stranger")), "")

    def test_auth_response_never_contains_cookie_value(self):
        key = fm._bind_request_user(self.request(client_id="alice"))
        fm._save_quark_cookie("SECRET-COOKIE-VALUE", key)
        request = self.request(client_id="alice")
        request.method = "GET"
        with patch.object(
            fm, "_quark_member_state",
            new=AsyncMock(return_value={"valid": True, "nickname": "n", "member_type": "SUPER_VIP"}),
        ):
            body = response_json(asyncio.run(fm._quark_auth_dispatch(request)))
        text = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("SECRET-COOKIE-VALUE", text)
        self.assertNotIn("cookie", text.lower())
        self.assertTrue(body["configured"])
        self.assertTrue(body["isolated"])

    def test_clearing_one_cookie_leaves_others(self):
        key_a = fm._bind_request_user(self.request(client_id="alice"))
        fm._save_quark_cookie("cookie-A", key_a)
        key_b = fm._bind_request_user(self.request(client_id="bob"))
        fm._save_quark_cookie("cookie-B", key_b)
        fm._save_quark_cookie("", key_a)
        self.assertEqual(fm._load_quark_cookie(key_a), "")
        self.assertEqual(fm._load_quark_cookie(key_b), "cookie-B")

    def test_quark_candidate_hides_access_tokens_and_exposes_browse_url(self):
        hit = {
            "file_name": "a.safetensors", "share_id": "sh1", "fid": "f1",
            "fid_token": "TOKEN-SECRET", "dir_fid": "d1", "size": 1024,
            "provider": "夸克模型库 1",
        }
        candidate = fm._quark_candidate(hit, 1.0)
        self.assertNotIn("fid_token", candidate["quark"])
        self.assertNotIn("stoken", candidate["quark"])
        self.assertNotIn("TOKEN-SECRET", json.dumps(candidate, ensure_ascii=False))
        self.assertEqual(candidate["browse_url"], "https://pan.quark.cn/s/sh1?fid=d1")

    def test_jobs_are_filtered_by_owner(self):
        now = time.time()
        key_alice = fm._storage_key(fm._identity_seed(self.request(client_id="alice")))
        fm.DOWNLOAD_JOBS.update({
            "a": {"id": "a", "status": "downloading", "filename": "a.safetensors", "owner": key_alice,
                  "created_at": now, "updated_at": now, "started_at": now},
            "b": {"id": "b", "status": "downloading", "filename": "b.safetensors", "owner": "u_someoneelse",
                  "created_at": now, "updated_at": now, "started_at": now},
        })
        body = response_json(asyncio.run(fm.download_model_jobs(self.request(client_id="alice"))))
        self.assertEqual([job["id"] for job in body["jobs"]], ["a"])

    def test_foreign_job_cannot_be_cancelled(self):
        now = time.time()
        fm.DOWNLOAD_JOBS["x"] = {"id": "x", "status": "downloading", "filename": "x.safetensors",
                                 "owner": "u_someoneelse", "created_at": now, "updated_at": now, "started_at": now}
        request = self.request(client_id="alice")
        request.json = lambda: asyncio.sleep(0, result={"job_id": "x"})
        with self.assertRaises(fm.web.HTTPNotFound):
            asyncio.run(fm.cancel_download_model(request))
        self.assertEqual(fm.DOWNLOAD_JOBS["x"]["status"], "downloading")


class DownloadSpeedReportTests(unittest.TestCase):
    """实时速度：优先客户端自报值，且不把内部字段暴露给前端。"""

    def test_client_reported_speed_is_used_and_source_is_marked(self):
        now = time.time()
        job = {
            "id": "j", "status": "downloading", "started_at": now - 10, "updated_at": now,
            "downloaded": 1024, "total": 100 * 1024 * 1024,
            "client_speed": 45 * 1024 * 1024, "client_speed_at": now,
        }
        public = fm._public_download_job(job)
        self.assertAlmostEqual(public["speed"], float(45 * 1024 * 1024), places=1)
        self.assertEqual(public["speed_source"], "client")
        self.assertNotIn("client_speed", public)

    def test_stale_client_speed_falls_back_to_estimate(self):
        now = time.time()
        job = {
            "id": "j", "status": "downloading", "started_at": now - 20, "updated_at": now,
            "downloaded": 10 * 1024 * 1024, "total": 100 * 1024 * 1024,
            "client_speed": 45 * 1024 * 1024, "client_speed_at": now - 600,
        }
        public = fm._public_download_job(job)
        self.assertNotEqual(public["speed_source"], "client")

    def test_completed_job_speed_is_frozen(self):
        now = time.time()
        job = {
            "id": "j", "status": "completed", "started_at": now - 100, "updated_at": now - 50,
            "downloaded": 100 * 1024 * 1024, "total": 100 * 1024 * 1024,
        }
        first = fm._public_download_job(job)
        time.sleep(0.05)
        second = fm._public_download_job(job)
        self.assertEqual(first["speed"], second["speed"])
        self.assertEqual(first["elapsed"], second["elapsed"])


class ClientDownloadViaClientTests(unittest.TestCase):
    """quark_client_fetch.download_via_client：命中信息由索引提供时不再逐层查库。"""

    def test_uses_provided_hit_and_skips_library_walk(self):
        qcf = importlib.import_module("quark_client_fetch")

        steps = []
        hit = {"share_id": "s", "fid": "f", "fid_token": "t", "stoken": "st", "size": 4096, "file_name": "wanted.safetensors"}

        def fake_wait(cdp_port, info, target, save_path, timeout, poll=3.0, on_progress=None, cancel_check=None):
            steps.append("wait")
            valid_safetensors(target, 4096)
            return {"elapsed": 0.1, "speed": 1}

        with tempfile.TemporaryDirectory() as temp, patch.object(qcf, "load_cookie", return_value="cookie"), patch.object(
            qcf, "ensure_client", return_value={"ok": True}
        ), patch.object(qcf, "find_share_hit", side_effect=AssertionError("不应逐层查库")), patch.object(
            qcf, "ensure_drive_folder", return_value="folder"
        ), patch.object(
            qcf, "save_share_file", lambda cookie, hit, folder: {**hit, "fid": "saved", "size": 4096, "dir_fid": "folder", "file_name": "wanted.safetensors"}
        ), patch.object(qcf, "create_client_task", lambda *args, **kwargs: steps.append("create")), patch.object(
            qcf, "wait_for_download", fake_wait
        ):
            result = qcf.download_via_client("wanted.safetensors", temp, expected_size=4096, hit=hit)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["size"], 4096)
        self.assertEqual(steps, ["create", "wait"])

    def test_wait_for_download_accepts_string_save_path(self):
        """save_path 由调用方以 str 传入：轮询临时文件时必须先转 Path，不能抛 AttributeError。"""
        qcf = importlib.import_module("quark_client_fetch")
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "wanted.safetensors"
            with patch.object(qcf, "client_state", return_value={}), patch.object(
                qcf, "cancel_client_task", lambda *args, **kwargs: None
            ):
                with self.assertRaises(qcf.ClientError) as caught:
                    qcf.wait_for_download(9224, {"fid": "f", "size": 4096}, target, temp, timeout=0.05, poll=0.02)
        self.assertEqual(caught.exception.code, "download_timeout")

    def test_size_mismatch_stops_before_transfer(self):
        qcf = importlib.import_module("quark_client_fetch")

        hit = {"share_id": "s", "fid": "f", "fid_token": "t", "stoken": "st", "size": 10, "file_name": "wanted.safetensors"}
        with tempfile.TemporaryDirectory() as temp, patch.object(qcf, "load_cookie", return_value="cookie"), patch.object(
            qcf, "ensure_client", return_value={"ok": True}
        ), patch.object(qcf, "save_share_file", side_effect=AssertionError("不应转存")):
            with self.assertRaises(qcf.ClientError) as caught:
                qcf.download_via_client("wanted.safetensors", temp, expected_size=4096, hit=hit)
        self.assertEqual(caught.exception.code, "size_mismatch")

    def test_incomplete_existing_target_is_not_reported_as_completed(self):
        """目标位置已有同名但残缺的文件时，不能直接报“已存在/已完成”，必须让用户处理。"""
        qcf = importlib.import_module("quark_client_fetch")
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "wanted.safetensors").write_bytes(b"\x00" * 64)
            with self.assertRaises(qcf.ClientError) as caught:
                qcf.download_via_client("wanted.safetensors", temp, expected_size=4096)
        self.assertEqual(caught.exception.code, "existing_incomplete")
        self.assertIn("不可用", caught.exception.message)

    def test_complete_existing_target_short_circuits(self):
        qcf = importlib.import_module("quark_client_fetch")
        with tempfile.TemporaryDirectory() as temp:
            valid_safetensors(Path(temp) / "wanted.safetensors", size=4096)
            result = qcf.download_via_client("wanted.safetensors", temp, expected_size=4096)
        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["size"], 4096)


class ClientLifecycleTests(unittest.TestCase):
    """夸克客户端生命周期：不强杀、不擅自关闭用户正在用的客户端。"""

    def setUp(self):
        self.qcf = importlib.import_module("quark_client_fetch")

    def test_running_client_without_debug_port_is_never_closed_automatically(self):
        qcf = self.qcf
        with patch.object(qcf, "desktop_info", return_value={"data": {"isLogin": True}}), patch.object(
            qcf, "cdp_ready", return_value=False
        ), patch.object(qcf, "close_client_gracefully", side_effect=AssertionError("不应擅自关闭客户端")), patch.object(
            qcf, "_launch_client", side_effect=AssertionError("不应再次启动")
        ):
            with self.assertRaises(qcf.ClientError) as caught:
                qcf.ensure_client(9224)
        self.assertEqual(caught.exception.code, "client_restart_required")
        self.assertIn("托盘", caught.exception.message)

    def test_not_running_client_is_launched(self):
        qcf = self.qcf
        with patch.object(qcf, "desktop_info", return_value=None), patch.object(
            qcf, "_launch_client", return_value={"data": {"isLogin": True, "quarkVersion": "7.5.2"}}
        ) as launch:
            state = qcf.ensure_client(9333)
        launch.assert_called_once_with(9333)
        self.assertEqual(state["version"], "7.5.2")
        self.assertIn("自动启动", state["reason"])

    def test_restart_reports_tray_exit_steps_when_client_stays_in_tray(self):
        qcf = self.qcf
        with patch.object(qcf, "desktop_info", return_value={"data": {"isLogin": True}}), patch.object(
            qcf, "close_client_gracefully", return_value=False
        ), patch.object(qcf, "_launch_client", side_effect=AssertionError("未退出不应再启动")):
            with self.assertRaises(qcf.ClientError) as caught:
                qcf.restart_client_with_cdp(9224)
        self.assertEqual(caught.exception.code, "client_restart_required")
        # 指引必须是用户做得到的：托盘右键退出 → 重试；并说明不会丢登录
        self.assertIn("托盘", caught.exception.message)
        self.assertIn("重试", caught.exception.message)
        self.assertIn("登录状态不受影响", caught.exception.message)

    def test_tasklist_parsing(self):
        qcf = self.qcf
        output = types.SimpleNamespace(stdout='"quark.exe","33416","Console","1","337,904 K"\n"quark.exe","5620","Console","1","564,060 K"\n"QuarkProxy.exe","1","Console","1","1 K"\n')
        with patch.object(qcf.subprocess, "run", return_value=output):
            self.assertEqual(qcf.quark_pids(), {33416, 5620})

    def test_close_with_no_running_client_touches_nothing(self):
        qcf = self.qcf
        with patch.object(qcf, "quark_pids", return_value=set()), patch.object(
            qcf.subprocess, "run", side_effect=AssertionError("不应调用 taskkill")
        ):
            self.assertTrue(qcf.close_client_gracefully())

    def test_close_only_sends_close_message_and_never_escalates(self):
        qcf = self.qcf
        posted = []
        commands = []

        def post(hwnds, message, wparam, lparam):
            posted.append((tuple(hwnds), message, wparam, lparam))

        def run(command, **_kwargs):
            commands.append(command)
            return types.SimpleNamespace(stdout="")

        # 客户端默认驻留托盘：关闭请求之后仍未退出 → 如实返回 False，绝不强杀、不再升级手段
        with patch.object(qcf, "quark_pids", return_value={33416}), patch.object(
            qcf, "_client_windows", return_value=[101, 102]
        ), patch.object(qcf, "_post_to_windows", side_effect=post), patch.object(
            qcf, "_wait_client_exit", return_value=False
        ), patch.object(qcf.subprocess, "run", side_effect=run):
            self.assertFalse(qcf.close_client_gracefully())
        self.assertEqual(posted, [((101, 102), 0x0010, 0, 0)])
        self.assertEqual(commands, [])

    def test_restart_after_tray_exit_launches_client_with_debug_port(self):
        qcf = self.qcf
        with patch.object(qcf, "desktop_info", return_value=None), patch.object(
            qcf, "quark_pids", return_value=set()
        ), patch.object(qcf, "close_client_gracefully", side_effect=AssertionError("客户端未运行，不应关闭")), patch.object(
            qcf, "_launch_client", return_value={"data": {"isLogin": True, "quarkVersion": "7.5.2"}}
        ) as launch:
            state = qcf.restart_client_with_cdp(9224)
        launch.assert_called_once_with(9224)
        self.assertIn("重启", state["reason"])


class DownloadLifecycleRobustnessTests(unittest.TestCase):
    """任务生命周期的边界情况：字段异常、任务被提前移除、暂停后立刻继续。"""

    def setUp(self):
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.loras = Path(self.temp.name) / "loras"
        self.loras.mkdir(parents=True, exist_ok=True)
        self.patchers = [
            patch.object(folder_paths, "folder_names_and_paths", {"loras": ([str(self.loras)], set())}),
            patch.object(folder_paths, "get_folder_paths", lambda category: [str(self.loras)]),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        for task in list(fm.DOWNLOAD_TASKS.values()):
            task.cancel()
        for patcher in reversed(self.patchers):
            patcher.stop()
        fm.DOWNLOAD_JOBS.clear()
        fm.DOWNLOAD_TASKS.clear()
        self.temp.cleanup()

    def test_public_job_tolerates_non_numeric_speed_fields(self):
        """任务字典里混入 "45 MB/s" / 非数字时间戳时，列表接口不能 500。"""
        now = time.time()
        job = {
            "id": "j", "status": "downloading", "started_at": now - 5, "updated_at": now,
            "downloaded": 1024, "total": 4096,
            "client_speed": "45 MB/s", "client_speed_at": "刚刚",
            # 每次执行新增的内部对象：序列化时必须被过滤掉（含 threading.Event，无法 JSON 化）
            "_cancel_event": object(), "_worker_done": object(), "_run_id": "run-1",
        }
        public = fm._public_download_job(job)
        self.assertEqual(public["speed_source"], "average")
        self.assertIsInstance(public["speed"], float)
        self.assertIsInstance(public["speed_at"], float)
        for hidden in ("_cancel_event", "_worker_done", "_run_id"):
            self.assertNotIn(hidden, public)
        json.dumps(public)  # 必须可 JSON 序列化，否则任务列表接口 500

        job["client_speed"] = float("inf")
        job["client_speed_at"] = float("nan")
        public = fm._public_download_job(job)
        self.assertFalse(public["speed"] != public["speed"])  # 不是 NaN

    def test_run_download_job_ignores_a_job_removed_before_it_starts(self):
        """取消后任务会被列表接口移除；已被移除的任务再被调度到时必须安静退出。"""
        asyncio.run(fm._run_download_job("ghost-job", {"filename": "a.safetensors", "category": "loras"}))
        self.assertNotIn("ghost-job", fm.DOWNLOAD_TASKS)

    def test_pause_then_resume_keeps_the_old_run_cancelled(self):
        """暂停后立刻“继续”：旧线程仍能被自己的取消事件叫停，不会出现两个客户端任务。"""
        import threading

        job = {
            "id": "j", "status": "queued", "filename": "wanted.safetensors", "category": "loras",
            "created_at": time.time(), "updated_at": time.time(),
            "payload": {"filename": "wanted.safetensors", "category": "loras",
                        "quark": {"share_id": "s", "fid": "f", "filename": "wanted.safetensors"}},
        }
        fm.DOWNLOAD_JOBS["j"] = job
        events = []
        started = threading.Event()

        def fake_pipeline(quark, filename, category, size, target_dir, progress, hit,
                          cancel_event=None, run_id=None):
            events.append(cancel_event)
            started.set()
            # 模拟客户端轮询：只有自己的取消事件被置位才收手
            cancel_event.wait(3)
            raise RuntimeError("stopped by cancel")

        def request():
            return types.SimpleNamespace(json=lambda: asyncio.sleep(0, result={"job_id": "j"}))

        async def scenario():
            fm.DOWNLOAD_TASKS["j"] = asyncio.create_task(fm._run_download_job("j", dict(job["payload"])))
            await asyncio.to_thread(started.wait, 3)
            await fm.pause_download_model(request())
            self.assertEqual(job["status"], "paused")
            resumed = await fm.resume_download_model(request())
            self.assertEqual(resumed.status, 200)
            return job

        with patch.object(fm, "_quark_verified_hit", new=AsyncMock(return_value=None)), patch.object(
            fm, "_quark_client_pipeline", side_effect=fake_pipeline
        ):
            asyncio.run(scenario())

        self.assertGreaterEqual(len(events), 1)
        # 旧一轮的事件在“继续”之后依然是置位状态（不会被新一轮的 cancel_requested=False 抹掉）
        self.assertTrue(events[0].is_set())
        self.assertFalse(job["cancel_requested"])
        if len(events) > 1:
            self.assertIsNot(events[0], events[1])

    def test_auth_accepts_cookie_when_verification_endpoint_is_unreachable(self):
        """校验接口超时（valid=None）时仍保存 Cookie，但明确标记为未验证；失效（False）才拒绝。"""
        temp = tempfile.TemporaryDirectory()
        original = (fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG)
        fm.QUARK_AUTH_DIR = Path(temp.name) / "quark_auth"
        fm.QUARK_AUTH_CONFIG = Path(temp.name) / "legacy_absent.json"
        try:
            request = types.SimpleNamespace(
                headers={fm.CLIENT_ID_HEADER: "alice"}, query={}, method="POST",
                json=lambda: asyncio.sleep(0, result={"cookie": "COOKIE-VALUE"}),
            )
            with patch.object(
                fm, "_quark_member_state",
                new=AsyncMock(return_value={"valid": None, "reason": "TimeoutError: timed out"}),
            ):
                body = response_json(asyncio.run(fm._quark_auth_dispatch(request)))
            self.assertTrue(body["saved"])
            self.assertIsNone(body["valid"])
            self.assertTrue(body["unverified"])
            self.assertNotIn("COOKIE-VALUE", json.dumps(body, ensure_ascii=False))

            request = types.SimpleNamespace(
                headers={fm.CLIENT_ID_HEADER: "bob"}, query={}, method="POST",
                json=lambda: asyncio.sleep(0, result={"cookie": "BAD-COOKIE"}),
            )
            with patch.object(
                fm, "_quark_member_state",
                new=AsyncMock(return_value={"valid": False, "reason": "HTTP 401"}),
            ):
                body = response_json(asyncio.run(fm._quark_auth_dispatch(request)))
            self.assertFalse(body["saved"])
            self.assertFalse(fm._load_quark_cookie(fm._storage_key("client:bob")))
        finally:
            fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG = original
            temp.cleanup()


class QuarkCookieEncryptionTests(unittest.TestCase):
    """Cookie 加密存储：落盘无明文、可解密、旧格式自动升级、篡改/密钥丢失可检出。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original = (fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG, fm.QUARK_LIBRARIES_CONFIG)
        fm.QUARK_AUTH_DIR = self.root / "quark_auth"
        fm.QUARK_AUTH_CONFIG = self.root / "legacy_absent.json"
        # 模型库列表也隔离：用户可能在实际界面里增删过库，断言不能绑死运行时配置
        fm.QUARK_LIBRARIES_CONFIG = self.root / "quark_libraries.json"
        fm._QUARK_LIB_CACHE = None
        fm.QUARK_AUTH_DIR.mkdir(parents=True, exist_ok=True)
        fm._AUTH_READ_ERRORS.clear()
        fm._CURRENT_USER.set(fm.LOCAL_USER_KEY)
        qac.reset_key_cache()

    def tearDown(self):
        fm.QUARK_AUTH_DIR, fm.QUARK_AUTH_CONFIG, fm.QUARK_LIBRARIES_CONFIG = self.original
        fm._QUARK_LIB_CACHE = None
        fm._AUTH_READ_ERRORS.clear()
        fm._CURRENT_USER.set(fm.LOCAL_USER_KEY)
        qac.reset_key_cache()
        self.temp.cleanup()

    def cookie_file(self) -> Path:
        return fm._quark_cookie_path(fm.LOCAL_USER_KEY)

    def test_saved_cookie_is_encrypted_on_disk(self):
        fm._save_quark_cookie("__pus=SECRET123; __puus=SECRET456")
        raw = self.cookie_file().read_text(encoding="utf-8")
        self.assertNotIn("SECRET123", raw)
        self.assertNotIn("SECRET456", raw)
        self.assertNotIn('"cookie"', raw)
        blob = json.loads(raw)
        self.assertEqual(blob["version"], 2)
        self.assertIn("ciphertext", blob)
        self.assertTrue(blob["scheme"])
        self.assertEqual(fm._load_quark_cookie(), "__pus=SECRET123; __puus=SECRET456")

    def test_record_roundtrip_keeps_metadata(self):
        fm._update_auth_record(
            fm.LOCAL_USER_KEY,
            cookie="c=1",
            nickname="小明",
            member_type="SUPER_VIP",
            valid=True,
            checked_at=123.0,
        )
        state = fm._quark_auth_state(fm.LOCAL_USER_KEY)
        self.assertTrue(state["configured"])
        self.assertTrue(state["readable"])
        self.assertIs(state["valid"], True)
        self.assertEqual(state["nickname"], "小明")
        self.assertEqual(state["member_type"], "SUPER_VIP")
        self.assertEqual(state["fingerprint"], fm._cookie_fingerprint("c=1"))
        self.assertEqual(state["checked_at"], 123.0)
        self.assertTrue(state["encryption"])
        self.assertNotIn("cookie", json.dumps(state, ensure_ascii=False).lower())

    def test_legacy_plaintext_is_migrated_and_removed(self):
        legacy = self.root / "legacy.json"
        legacy.write_text(json.dumps({"cookie": "PLAIN-COOKIE", "updated_at": 1}), encoding="utf-8")
        fm.QUARK_AUTH_CONFIG = legacy
        self.assertEqual(fm._load_quark_cookie(fm.LOCAL_USER_KEY), "PLAIN-COOKIE")
        # 迁进统一目录后旧文件被移除，且新文件里没有明文
        self.assertFalse(legacy.exists())
        migrated = self.cookie_file().read_text(encoding="utf-8")
        self.assertNotIn("PLAIN-COOKIE", migrated)
        self.assertIn("ciphertext", migrated)
        self.assertEqual(fm._load_quark_cookie(fm.LOCAL_USER_KEY), "PLAIN-COOKIE")

    def test_tampered_ciphertext_is_detected(self):
        fm._save_quark_cookie("cookie-x")
        path = self.cookie_file()
        blob = json.loads(path.read_text(encoding="utf-8"))
        cipher = base64.b64decode(blob["ciphertext"])
        blob["ciphertext"] = base64.b64encode(bytes([cipher[0] ^ 0xFF]) + cipher[1:]).decode("ascii")
        path.write_text(json.dumps(blob), encoding="utf-8")
        qac.reset_key_cache()
        self.assertEqual(fm._load_quark_cookie(), "")
        state = fm._quark_auth_state(fm.LOCAL_USER_KEY)
        self.assertTrue(state["configured"])       # 不能说成“未配置”误导用户
        self.assertFalse(state["readable"])
        self.assertTrue(state["reason"])

    def test_missing_key_is_reported_not_silently_empty(self):
        fm._save_quark_cookie("cookie-y")
        (fm.QUARK_AUTH_DIR / ".key").unlink()
        qac.reset_key_cache()
        self.assertEqual(fm._load_quark_cookie(), "")
        state = fm._quark_auth_state(fm.LOCAL_USER_KEY)
        self.assertTrue(state["configured"])
        self.assertFalse(state["readable"])
        self.assertTrue(state["reason"])

    def test_stream_cipher_fallback_round_trips(self):
        with patch.object(qac, "_AESGCM", None):
            fm._save_quark_cookie("fallback-cookie")
            blob = json.loads(self.cookie_file().read_text(encoding="utf-8"))
            self.assertTrue(blob["scheme"].startswith("hmacctr/"))
            self.assertIn("tag", blob)
            qac.reset_key_cache()
            self.assertEqual(fm._load_quark_cookie(), "fallback-cookie")
        # 恢复 AES-GCM 后仍按 scheme 正确解密旧文件
        qac.reset_key_cache()
        self.assertEqual(fm._load_quark_cookie(), "fallback-cookie")

    def test_auth_payload_exposes_login_url_but_no_cookie(self):
        fm._save_quark_cookie("__pus=LEAK-CHECK; __puus=ALSO-SECRET")
        body = fm._auth_payload(fm._quark_auth_state(fm.LOCAL_USER_KEY))
        text = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("LEAK-CHECK", text)
        self.assertNotIn("ALSO-SECRET", text)
        self.assertNotIn('"cookie"', text)
        self.assertTrue(body["quark_login_url"].startswith("https://pan.quark.cn"))
        self.assertEqual(len(body["libraries"]), len(fm.QUARK_MODEL_LIBRARIES))

    def test_verify_endpoint_without_cookie(self):
        request = types.SimpleNamespace(headers={fm.CLIENT_ID_HEADER: "alice"}, query={})
        body = response_json(asyncio.run(fm._quark_auth_verify(request)))
        self.assertFalse(body["verified"])
        self.assertFalse(body["configured"])

    def test_verify_endpoint_persists_result(self):
        fm._save_quark_cookie("cookie-z")
        request = types.SimpleNamespace(headers={}, query={})
        with patch.object(
            fm,
            "_quark_member_state",
            new=AsyncMock(return_value={"valid": True, "nickname": "张三", "member_type": "SUPER_VIP"}),
        ):
            body = response_json(asyncio.run(fm._quark_auth_verify(request)))
        self.assertTrue(body["verified"])
        self.assertIs(body["valid"], True)
        self.assertEqual(body["nickname"], "张三")
        self.assertGreater(body["checked_at"], 0)
        # 校验结果已加密落盘，可直接从文件复读出同一状态
        state = fm._quark_auth_state(fm.LOCAL_USER_KEY)
        self.assertIs(state["valid"], True)
        self.assertEqual(state["nickname"], "张三")

    def test_rejected_cookie_leaves_no_file(self):
        request = types.SimpleNamespace(
            headers={fm.CLIENT_ID_HEADER: "bob"},
            query={},
            method="POST",
            json=lambda: asyncio.sleep(0, result={"cookie": "BAD"}),
        )
        with patch.object(
            fm, "_quark_member_state", new=AsyncMock(return_value={"valid": False, "reason": "HTTP 401"})
        ):
            body = response_json(asyncio.run(fm._quark_auth_dispatch(request)))
        self.assertFalse(body["saved"])
        self.assertFalse(fm._quark_cookie_path(fm._storage_key("client:bob")).exists())


if __name__ == "__main__":
    unittest.main()
