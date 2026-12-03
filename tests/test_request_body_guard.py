"""请求体守卫：空 body / 非法 JSON 必须回 400，不能抛成 500 堆栈。

起因：8899 验证实例的日志里出现过 20 次 JSONDecodeError 堆栈，
全部落在 `POST /findmodels/local-roots` 与 `/findmodels/external-folders`。
根因是处理器直接 `await request.json()`：客户端没带 body 时 aiohttp 抛
JSONDecodeError，被 aiohttp 兜成 500「Server got itself in trouble」，
日志里留一页堆栈，而真实原因只是「客户端没带 body」。
"""
import asyncio
import json
import sys
import types
import unittest
from pathlib import Path

from aiohttp import web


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
    for category in ("checkpoints", "loras", "vae", "controlnet")
}
sys.modules.setdefault("server", server)
sys.modules.setdefault("folder_paths", folder_paths)
sys.path.insert(0, str(Path.cwd().parent))

from ComfyUI_FindModels.find_models import _json_body  # noqa: E402

MODULE_PATH = Path(__file__).resolve().parent.parent / "find_models.py"


class _FakeRequest:
    """只实现 request.json()：要么返回预设值，要么抛预设异常。"""

    def __init__(self, payload=None, *, error=None):
        self._payload = payload
        self._error = error

    async def json(self):
        if self._error is not None:
            raise self._error
        return self._payload


class JsonBodyGuardTests(unittest.TestCase):
    def _run(self, request):
        return asyncio.run(_json_body(request))

    def test_object_body_passes_through(self):
        body = self._run(_FakeRequest({"roots": ["E:/tmp"]}))
        self.assertEqual(body, {"roots": ["E:/tmp"]})

    def test_null_body_becomes_empty_object(self):
        # JSON 的 null 等价于「没有参数」，让处理器走自己的默认分支
        self.assertEqual(self._run(_FakeRequest(None)), {})

    def test_empty_body_is_a_400_not_a_500(self):
        error = json.JSONDecodeError("Expecting value", "", 0)
        with self.assertRaises(web.HTTPBadRequest) as ctx:
            self._run(_FakeRequest(error=error))
        self.assertEqual(ctx.exception.status, 400)

    def test_broken_utf8_is_a_400(self):
        with self.assertRaises(web.HTTPBadRequest) as ctx:
            self._run(_FakeRequest(error=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")))
        self.assertEqual(ctx.exception.status, 400)

    def test_non_object_body_is_a_400(self):
        # 处理器普遍按 dict 取值（payload.get），列表/字符串会变成 AttributeError 500
        for payload in ([1, 2], "text", 42):
            with self.assertRaises(web.HTTPBadRequest):
                self._run(_FakeRequest(payload))

    def test_no_handler_reads_the_body_without_a_guard(self):
        # 护栏：处理器里读 body 一律走 _json_body(request)；
        # 想自己兜异常的话必须写在 try 里（缩进 8 空格），否则又会退回 500
        source = MODULE_PATH.read_text(encoding="utf-8")
        unguarded = [
            line
            for line in source.splitlines()
            if line.startswith("    payload = await request.json()")
            or line.startswith("    job_id = str((await request.json())")
        ]
        self.assertEqual(unguarded, [], f"仍有未加守卫的请求体读取：{unguarded}")


if __name__ == "__main__":
    unittest.main()
