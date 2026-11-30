"""plugin_updater 的离线回归测试（1.47.0）。

覆盖范围刻意避开网络与真实 git 进程：
1. `.git` 文本解析（HEAD / refs / packed-refs / detached HEAD）—— 首屏版本号全靠它，读错就会
   把「7 位短哈希」显示成空；
2. 目录定位的安全边界（拒绝 ``../``、子路径、不存在的目录）—— 卸载是改名操作，越界就是灾难；
3. 本地扫描的分类（Git / 非 Git / ``.disabled`` / 自身）；
4. 停用（改名）不删文件；
5. 任务入口的入参校验。

真正的 fetch / merge / checkout 行为由 ``scratch/check_plugin_updater.py`` 用临时 bare 仓库验证。
"""

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if "findmodels_under_test" not in sys.modules:
    _package = types.ModuleType("findmodels_under_test")
    _package.__path__ = [str(ROOT)]
    sys.modules[_package.__name__] = _package
plugin_updater = importlib.import_module("findmodels_under_test.plugin_updater")


def fake_folder_paths(root: Path):
    module = types.ModuleType("folder_paths")
    module.__file__ = str(root / "folder_paths.py")
    return module


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class HeadStateTests(unittest.TestCase):
    def test_loose_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / ".git"
            write(git_dir / "HEAD", "ref: refs/heads/main\n")
            write(git_dir / "refs" / "heads" / "main", "a" * 40 + "\n")
            self.assertEqual(plugin_updater._head_state(git_dir), ("main", "a" * 40))

    def test_packed_ref_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / ".git"
            write(git_dir / "HEAD", "ref: refs/heads/dev\n")
            write(git_dir / "packed-refs", f"# pack-refs with: peeled\n{'b' * 40} refs/heads/dev\n")
            self.assertEqual(plugin_updater._head_state(git_dir), ("dev", "b" * 40))

    def test_detached_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / ".git"
            write(git_dir / "HEAD", "c" * 40 + "\n")
            self.assertEqual(plugin_updater._head_state(git_dir), ("", "c" * 40))

    def test_unreadable_head_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(plugin_updater._head_state(Path(tmp) / "missing"), ("", ""))

    def test_short_hash_len(self):
        self.assertEqual(plugin_updater._short("abcdef1234"), "abcdef1")
        self.assertEqual(plugin_updater._short(""), "")


class ResolvePluginDirTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "custom_nodes" / "GoodPlugin" / ".git").mkdir(parents=True)
        self.fake = fake_folder_paths(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_accepts_direct_child(self):
        target = plugin_updater.resolve_plugin_dir(self.fake, "GoodPlugin")
        self.assertEqual(target.name, "GoodPlugin")

    def test_rejects_traversal(self):
        for bad in ("..", "../comfy", "GoodPlugin/../..", "a/b", "", "  "):
            with self.assertRaises(ValueError, msg=bad):
                plugin_updater.resolve_plugin_dir(self.fake, bad)

    def test_rejects_missing(self):
        with self.assertRaises(ValueError):
            plugin_updater.resolve_plugin_dir(self.fake, "NotThere")


class LocalScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.custom_nodes = self.root / "custom_nodes"
        self.fake = fake_folder_paths(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_classifies_entries(self):
        repo = self.custom_nodes / "DemoPlugin"
        write(repo / ".git" / "HEAD", "ref: refs/heads/main\n")
        write(repo / ".git" / "refs" / "heads" / "main", "d" * 40 + "\n")
        write(repo / ".git" / "config", '[remote "origin"]\n\turl = https://github.com/owner/DemoPlugin.git\n')
        write(repo / "requirements.txt", "")
        (self.custom_nodes / "PlainPlugin").mkdir()
        (self.custom_nodes / "OldPlugin.disabled").mkdir()
        (self.custom_nodes / "ComfyUI_FindModels").mkdir()
        (self.custom_nodes / "__pycache__").mkdir()

        state = plugin_updater.list_plugins(self.fake)
        by_name = {item["name"]: item for item in state["plugins"]}
        self.assertEqual(sorted(by_name), ["ComfyUI_FindModels", "DemoPlugin", "OldPlugin", "PlainPlugin"])
        demo = by_name["DemoPlugin"]
        self.assertTrue(demo["git"])
        self.assertEqual(demo["version"], "ddddddd")
        self.assertEqual(demo["branch"], "main")
        self.assertEqual(demo["repo"], "owner/DemoPlugin")
        self.assertEqual(demo["url"], "https://github.com/owner/DemoPlugin")
        self.assertTrue(demo["requirements"])
        self.assertFalse(demo["self"])
        self.assertEqual(by_name["OldPlugin"]["status"], "disabled")
        self.assertFalse(by_name["PlainPlugin"]["git"])
        self.assertEqual(by_name["ComfyUI_FindModels"]["status"], "self")
        self.assertEqual(state["count"], 4)
        self.assertEqual(state["git_count"], 1)
        self.assertEqual(state["disabled_count"], 1)

    def test_missing_custom_nodes_is_not_an_error(self):
        state = plugin_updater.list_plugins(self.fake)
        self.assertEqual(state["count"], 0)
        self.assertEqual(state["plugins"], [])


class DisableTests(unittest.TestCase):
    def test_rename_keeps_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "SomePlugin"
            write(directory / "node.py", "print(1)\n")
            result = plugin_updater._disable_one(directory)
            self.assertEqual(result["status"], "disabled")
            self.assertTrue((Path(tmp) / "SomePlugin.disabled" / "node.py").exists())
            self.assertFalse(directory.exists())

    def test_second_disable_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "SomePlugin.disabled"
            directory.mkdir()
            result = plugin_updater._disable_one(directory)
            self.assertEqual(result["status"], "disabled")
            self.assertTrue(directory.exists())


class JobEntryTests(unittest.TestCase):
    def test_empty_selection_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "custom_nodes").mkdir()
            with self.assertRaises(ValueError):
                plugin_updater.start_job(fake_folder_paths(Path(tmp)), "check", [], {})

    def test_unknown_kind_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "custom_nodes").mkdir()
            with self.assertRaises(ValueError):
                plugin_updater.start_job(fake_folder_paths(Path(tmp)), "reboot", ["x"], {})

    def test_missing_job_returns_none(self):
        self.assertIsNone(plugin_updater.get_job("nope"))

    def test_status_labels_cover_codes(self):
        for code in ("unknown", "latest", "update", "ahead", "dirty", "error", "disabled", "self", "busy"):
            self.assertIn(code, plugin_updater.STATUS_LABELS)


if __name__ == "__main__":
    unittest.main()
