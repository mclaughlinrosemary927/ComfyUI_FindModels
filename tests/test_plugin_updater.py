"""plugin_updater 的离线回归测试（1.47.0）。

覆盖范围刻意避开网络与真实 git 进程：
1. `.git` 文本解析（HEAD / refs / packed-refs / detached HEAD）—— 首屏版本号全靠它，读错就会
   把「7 位短哈希」显示成空；
2. 目录定位的安全边界（拒绝 ``../``、子路径、不存在的目录）—— 卸载是改名操作，越界就是灾难；
3. 本地扫描的分类（Git / 非 Git / ``.disabled`` / 自身）；
4. 停用（改名）不删文件；
5. 任务入口的入参校验。

6. 1.48.0 新增：冲突文件解析、``_dirty_files`` 的条目解析，以及「本地有改动不再一律跳过」这条
   语义反转（``_update_one`` 的 docstring 必须把原因写清，否则很容易被改回去）。

真正的 fetch / merge / checkout 行为由 ``scratch/check_plugin_updater.py`` 用临时 bare 仓库验证，
「脏但不冲突仍可快进」由 ``scratch/probe_update_e2e.py`` 在真实仓库副本上验证。
"""

import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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


GIT = shutil.which("git")


def git(directory: Path, *args: str) -> str:
    """跑一条 git 命令；失败直接抛，测试里不该静默忽略。"""
    result = subprocess.run(
        [GIT or "git", *args],
        cwd=str(directory),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)} 失败：{result.stderr.strip()}")
    return (result.stdout or "") + (result.stderr or "")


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


class NodeIndexTests(unittest.TestCase):
    """「按节点名搜插件」的数据来源：清单里每个插件要带上自己的节点名。"""

    def test_nodes_are_attached_per_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "custom_nodes" / "Alpha" / "__init__.py", "x = 1\n")
            write(Path(tmp) / "custom_nodes" / "Beta.disabled" / "__init__.py", "x = 1\n")
            state = plugin_updater.list_plugins(
                fake_folder_paths(Path(tmp)),
                {"Alpha": ["AlphaNode", "AlphaNode2"], "Ghost": ["Nope"]},
            )
            by_dir = {plugin["directory"]: plugin for plugin in state["plugins"]}
            self.assertEqual(by_dir["Alpha"]["nodes"], ["AlphaNode", "AlphaNode2"])
            self.assertEqual(by_dir["Alpha"]["node_count"], 2)
            # 停用目录里的节点不会注册，拿不到就是空列表，不能因此报错
            self.assertEqual(by_dir["Beta.disabled"]["nodes"], [])
            self.assertEqual(by_dir["Beta.disabled"]["node_count"], 0)

    def test_without_index_the_field_still_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "custom_nodes" / "Alpha" / "__init__.py", "x = 1\n")
            state = plugin_updater.list_plugins(fake_folder_paths(Path(tmp)))
            plugin = state["plugins"][0]
            self.assertEqual(plugin["nodes"], [])
            self.assertEqual(plugin["node_count"], 0)

    def test_node_names_are_capped(self):
        limit = plugin_updater.NODE_NAME_LIMIT
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "custom_nodes" / "Alpha" / "__init__.py", "x = 1\n")
            state = plugin_updater.list_plugins(
                fake_folder_paths(Path(tmp)),
                {"Alpha": [f"Node{i}" for i in range(limit + 40)]},
            )
            plugin = state["plugins"][0]
            self.assertEqual(len(plugin["nodes"]), limit)
            self.assertEqual(plugin["node_count"], limit + 40, "计数要反映真实数量，不能等于截断后的长度")


class PurgeTests(unittest.TestCase):
    """「卸载」只改名（DisableTests 已锁），真删文件必须走 _purge_one。"""

    def test_purge_really_removes_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "SomePlugin"
            write(directory / "node.py", "print(1)\n")
            write(directory / ".git" / "config", "[core]\n")
            result = plugin_updater._purge_one(directory)
            self.assertEqual(result["status"], "purged")
            self.assertFalse(directory.exists(), "目录必须真的消失，不能只是改名")
            self.assertEqual(result["files"], 2)
            self.assertIn("已彻底删除", result["message"])
            self.assertIn("释放", result["message"], "结论要给出释放空间，用户才能核对磁盘")
            self.assertRegex(result["message"], r"释放 \d+(\.\d+)? (B|KB|MB)", "容量要带可读单位")

    def test_purge_reports_freed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "Big"
            write(directory / "blob.bin", "x" * 2048)
            result = plugin_updater._purge_one(directory)
            self.assertGreaterEqual(result["bytes"], 2048)

    def test_purge_refuses_self(self):
        """删自己会当场打断模块导入，必须拒绝并给出理由。"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "ComfyUI_FindModels"
            write(directory / "__init__.py", "x = 1\n")
            result = plugin_updater._purge_one(directory)
            self.assertEqual(result["status"], "error")
            self.assertTrue(directory.exists())
            self.assertIn("自身", result["message"])

    def test_purge_guards_against_links(self):
        """联接点会让 rmtree 顺着删到 custom_nodes 之外，源码里必须显式判掉。"""
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        block = source[source.index("def _purge_one("):]
        block = block[: block.index("def _ref_decorations(")]
        self.assertIn("is_junction", block, "必须判联接点")
        self.assertIn("is_symlink", block, "必须判符号链接")
        self.assertIn("shutil.rmtree", block, "彻底删除靠 rmtree，不是 os.rename")

    def test_uninstall_kind_stays_rename_only(self):
        """语义锁：uninstall 走 _disable_one，purge 才走 _purge_one。"""
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        start = source.index('elif kind == "uninstall":')
        block = source[start : start + 110]
        self.assertIn("_disable_one", block)
        self.assertNotIn("_purge_one", block)
        purge_block = source[source.index('elif kind == "purge":') :][:160]
        self.assertIn("_purge_one", purge_block)

    def test_purge_kind_is_accepted_by_start_job(self):
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        start = source.index("if kind not in {")
        self.assertIn('"purge"', source[start : start + 120], "白名单不放行就会被 ValueError 拦掉")


    def test_size_text_switches_unit_by_magnitude(self):
        """小插件写「0.0 MB」等于没说，必须按量级换单位。"""
        self.assertEqual(plugin_updater._size_text(512), "512 B")
        self.assertEqual(plugin_updater._size_text(4096), "4 KB")
        self.assertEqual(plugin_updater._size_text(5 * 1024 * 1024), "5.0 MB")

    def test_purge_removes_read_only_git_objects(self):
        """Windows 上 ``.git/objects/**`` 是只读的，直接 rmtree 会 WinError 5。

        探针实测就卡在第一个 object 上，结论报「彻底删除失败：没有目录被删除」——
        用户看到的是「彻底删除也删不掉」。必须清只读位后重试。
        """
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "SomePlugin"
            obj = directory / ".git" / "objects" / "ab" / "cdef0123"
            write(obj, "binary-object")
            os.chmod(obj, 0o444)
            result = plugin_updater._purge_one(directory)
            self.assertEqual(result["status"], "purged", result.get("message"))
            self.assertFalse(directory.exists(), "只读文件也必须删掉")


class PurgeUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")

    def test_purge_button_exists_next_to_uninstall(self):
        self.assertIn("data-pu-purge", self.js)
        uninstall_at = self.js.index("data-pu-uninstall>卸载<")
        purge_at = self.js.index("data-pu-purge")
        self.assertGreater(purge_at, uninstall_at, "彻底删除排在卸载右侧")
        self.assertLess(purge_at - uninstall_at, 400, "两个按钮必须相邻，别散到别处")

    def test_purge_button_follows_the_same_disable_rule(self):
        """已停用的插件更要能删：禁用条件只许「自身 / 运行中」。"""
        start = self.js.index("function puSyncButtons(")
        block = self.js[start : self.js.index("function ", start + 10)]
        self.assertIn('set("[data-pu-purge]", selfBlocked)', block)
        self.assertNotIn("plugin.disabled", block, "disabled 一旦进入禁用条件，按钮变真 disabled，点了没反应")

    def test_purge_needs_two_clicks(self):
        start = self.js.index('section.querySelector("[data-pu-purge]")')
        block = self.js[start : start + 1800]
        self.assertIn("确认彻底删除？", block)
        self.assertIn('puStart(panel, "purge"', block)
        self.assertIn("不可恢复", block)

    def test_purge_triggers_the_forced_reload_like_uninstall(self):
        """删完目录清单必须重读，并把结论补回状态栏，否则只剩「插件扫描完成」。"""
        start = self.js.index("async function puPoll(")
        block = self.js[start : self.js.index("async function puStart(", start)]
        self.assertIn('data.job?.kind === "purge"', block)

    def test_subtitle_explains_the_two_semantics(self):
        self.assertIn("只改名停用", self.js, "副标题必须说清「卸载」不删文件")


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

    def test_first_disable_is_not_flagged_as_already(self):
        """新改名的必须 already=False，否则任务结束语会把「改名 1 个」算成「此前已停用」。"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "SomePlugin"
            write(directory / "node.py", "print(1)\n")
            result = plugin_updater._disable_one(directory)
            self.assertFalse(result["already"])
            self.assertIn("已改名为 SomePlugin.disabled", result["message"])

    def test_second_disable_reports_already_and_keeps_name(self):
        """已停用目录必须幂等成功并说清事实：不能再套一层 .disabled，也不能假装刚改名。"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "zhihui_nodes_comfyui.disabled"
            directory.mkdir()
            result = plugin_updater._disable_one(directory)
            self.assertEqual(result["status"], "disabled")
            self.assertTrue(result["already"])
            self.assertEqual(result["directory"], "zhihui_nodes_comfyui.disabled")
            self.assertIn("此前已是停用状态", result["message"])
            self.assertIn("改回不带 .disabled 的原名即可恢复", result["message"])
            self.assertTrue(directory.exists())
            self.assertFalse((Path(tmp) / "zhihui_nodes_comfyui.disabled.disabled").exists())


class DirtyAndConflictParsingTests(unittest.TestCase):
    """1.48.0：更新前不再「有改动就跳过」，所以这两段解析必须稳。"""

    def test_conflict_files_parsed_from_merge_error(self):
        output = (
            "error: Your local changes to the following files would be overwritten by merge:\n"
            "\tconfig.json\n"
            "\tnodes/extra.py\n"
            "Please commit your changes or stash them before you merge.\n"
            "Aborting\n"
        )
        self.assertEqual(
            plugin_updater._conflict_files(output),
            ["config.json", "nodes/extra.py"],
        )

    def test_conflict_files_empty_when_not_a_conflict(self):
        self.assertEqual(plugin_updater._conflict_files("Already up to date."), [])
        self.assertEqual(plugin_updater._conflict_files(""), [])

    def test_conflict_files_ignores_non_indented_lines(self):
        output = (
            "error: The following untracked working tree files would be overwritten by merge:\n"
            "\tbody.py\n"
            "Aborting\n"
            "error: unrelated error\n"
        )
        self.assertEqual(plugin_updater._conflict_files(output), ["body.py"])

    def test_last_line_trims_to_one_line(self):
        self.assertEqual(plugin_updater._last_line("a\n\nb\n"), "b")
        self.assertEqual(plugin_updater._last_line(""), "")

    def test_update_never_pre_skips_dirty_tree(self):
        """语义反转的护栏：``_update_one`` 里不允许再出现「脏了就 return」。"""
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        start = source.index("def _update_one(")
        end = source.index("def _switch_one(")
        body = source[start:end]
        self.assertNotIn('"dirty"', body, "dirty 预跳过会让运行时改写 config.json 的插件永远更新不了")
        self.assertIn("_dirty_files(", body, "更新时必须记住本地改动，好在结果里告诉用户保留了多少")
        self.assertIn("_conflict_files(", body, "合并被拒时必须把具体文件带回去")

    def test_local_entry_starts_unchecked(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "PlainPlugin"
            directory.mkdir()
            entry = plugin_updater._local_entry(directory)
            self.assertIsNotNone(entry)
            self.assertFalse(entry["checked"])
            self.assertIsNone(entry["has_update"], "未检查时必须是 None，不能默认 False")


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
        for code in ("unknown", "latest", "update", "ahead", "dirty", "blocked", "error", "disabled", "self", "busy"):
            self.assertIn(code, plugin_updater.STATUS_LABELS)


class CheckBatchTests(unittest.TestCase):
    """1.49.0 并发检查的护栏（不碰网络、不起 git 子进程）。"""

    def _job(self, total: int) -> dict:
        now = time.time()
        return {
            "id": "test",
            "kind": "check",
            "status": "running",
            "progress": 0,
            "message": "",
            "total": total,
            "done": 0,
            "results": {},
            "log": [],
            "created_at": now,
            "updated_at": now,
        }

    def _entries(self, root: Path, count: int) -> list[dict]:
        entries = []
        for index in range(count):
            directory = root / f"Plugin{index}"
            directory.mkdir(parents=True, exist_ok=True)
            entries.append(
                {
                    "name": f"Plugin{index}",
                    "directory": f"Plugin{index}",
                    "path": str(directory),
                    "version": "",
                    "remote": "https://github.com/example/repo",
                }
            )
        return entries

    def test_batch_runs_concurrently(self):
        """8 个 0.2s 的任务必须并行跑完：串行是 1.6s，并发应远低于它。"""
        original = plugin_updater._check_result_for
        lock = threading.Lock()
        active = {"now": 0, "peak": 0}

        def slow(entry, git, env, mirror):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.2)
            with lock:
                active["now"] -= 1
            return {"status": "latest", "status_text": "最新", "checked": True}

        plugin_updater._check_result_for = slow
        try:
            with tempfile.TemporaryDirectory() as tmp:
                entries = self._entries(Path(tmp), 8)
                job = self._job(8)
                started = time.time()
                plugin_updater._run_check_batch(job, entries, "git", {}, "github")
                elapsed = time.time() - started
        finally:
            plugin_updater._check_result_for = original

        self.assertGreaterEqual(active["peak"], 2, "检查必须并发执行，不能退回串行 for 循环")
        self.assertLess(elapsed, 1.6 * 0.8, f"并发没有生效：8 个 0.2s 任务用了 {elapsed:.2f}s")
        self.assertEqual(job["done"], 8)
        self.assertEqual(job["progress"], 100)
        self.assertEqual(len(job["results"]), 8, "并发写结果不能丢行")

    def test_batch_isolates_single_row_failure(self):
        """一行抛异常只能让这一行失败，其他行照旧完成。"""
        original = plugin_updater._check_result_for

        def flaky(entry, git, env, mirror):
            if entry["name"] == "Plugin1":
                raise KeyError("boom")
            return {"status": "latest", "status_text": "最新"}

        plugin_updater._check_result_for = flaky
        try:
            with tempfile.TemporaryDirectory() as tmp:
                entries = self._entries(Path(tmp), 3)
                job = self._job(3)
                plugin_updater._run_check_batch(job, entries, "git", {}, "github")
        finally:
            plugin_updater._check_result_for = original

        self.assertEqual(job["done"], 3)
        self.assertEqual(job["results"]["Plugin1"]["status_text"], "检查失败")
        self.assertEqual(job["results"]["Plugin0"]["status_text"], "最新")

    def test_upstream_and_counts_merged_into_one_git_call(self):
        """rev-parse @{u} + rev-list 合并成一次 rev-list，别退回两条子进程。"""
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def _upstream_counts(") : source.index("def _commit_meta(")]
        self.assertIn("rev-list", body)
        self.assertNotIn("_upstream_ref(", body, "合并后不该再为拿上游名字多跑一次 rev-parse")

    def test_check_kind_goes_through_batch(self):
        """check 必须走并发批处理，串行 for 循环不再处理 check。"""
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def _run_job(") : source.index("threading.Thread(target=_run_job")]
        self.assertIn("_run_check_batch(", body)
        self.assertNotIn(
            "result = _check_one(", body, "check 不应再在串行 for 循环里逐个 fetch"
        )
        self.assertGreaterEqual(plugin_updater.CHECK_CONCURRENCY, 2)


class UpdateButtonTests(unittest.TestCase):
    """底部「更新」按钮的两条死因护栏：disabled 与「只认单选」。"""

    def _js(self) -> str:
        return (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")

    def test_update_button_accepts_checked_rows(self):
        """按钮可用性必须走 puUpdateTargets()，不能只看 puState.selected。"""
        source = self._js()
        self.assertIn("function puUpdateTargets(", source)
        start = source.index("function puSyncButtons(")
        body = source[start : source.index("function puSelectPlugin(")]
        self.assertIn(
            'set("[data-pu-update]", puState.running || !updateTargets.length)',
            body,
            "只按 selfBlocked 判定会让勾选了整批的用户看到 disabled 按钮，"
            "而 disabled 的按钮浏览器不派发 click",
        )
        self.assertNotIn(
            'set("[data-pu-update]", selfBlocked)', body, "不该退回「只认 selected」的旧判据"
        )

    def test_update_click_uses_same_targets(self):
        """点击处理必须和可用性用同一套目标解析。"""
        source = self._js()
        start = source.index("    update.onclick = () => {")
        body = source[start : source.index("const switchButton")]
        self.assertIn("puUpdateTargets()", body)
        self.assertIn("puStart(panel, \"update\", targets)", body)
        self.assertNotIn("puSelectedPlugin()", body, "否则勾选态点下去还是会被判成「没选插件」")

    def test_blocked_keeps_has_update(self):
        """blocked = 确实落后但装不上，不能因此把它当已最新（红标会掉、也勾不上）。"""
        source = self._js()
        self.assertIn("plugin.has_update = result.behind > 0;", source)
        self.assertNotIn(
            'plugin.has_update = result.behind > 0 && result.status === "update";',
            source,
            "把 status 也塞进判据，会让 blocked/error 的行被误判成「无更新」",
        )

    def test_blocked_status_reads_unknown(self):
        """1.49.5：被挡住时「装不装得上」判定不出来，状态词统一是「未知」。"""
        self.assertEqual(plugin_updater.STATUS_LABELS.get("blocked"), "未知")
        self.assertEqual(plugin_updater.UNKNOWN_TEXT, "未知")
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def _update_one(") : source.index("def _switch_one(")]
        self.assertIn('"status_text": "未知"', body)
        self.assertNotIn('"status_text": "更新受阻"', body, "不要再给用户一个看着像结论的词")
        self.assertIn('"behind": behind', body, "blocked 必须回传落后数，否则前端无法保留「有更新」")


class UntrackedConflictParsingTests(unittest.TestCase):
    """1.49.2：git 的单文件形态把路径写在报错行里，旧正则一条都抠不出来。"""

    def test_single_untracked_inline(self):
        output = "error: Untracked working tree file 'py/utils_graph.py' would be overwritten by merge.\n"
        self.assertEqual(plugin_updater._conflict_files(output), ["py/utils_graph.py"])

    def test_not_uptodate_inline(self):
        output = "error: Entry 'nodes/extra.py' not uptodate. Cannot merge.\nAborting\n"
        self.assertEqual(plugin_updater._conflict_files(output), ["nodes/extra.py"])

    def test_plural_still_collects_indented_block(self):
        output = (
            "error: The following untracked working tree files would be overwritten by merge:\n"
            "\tCHANGELOG.md\n"
            "\ttests/test_crop.py\n"
            "Please move or remove them before you merge.\n"
        )
        self.assertEqual(
            plugin_updater._conflict_files(output), ["CHANGELOG.md", "tests/test_crop.py"]
        )


@unittest.skipUnless(GIT, "需要本机 git 才能验证真删/真不删")
class UntrackedSalvageTests(unittest.TestCase):
    """1.49.2 的核心行为：只清「与上游逐字节相同」的未跟踪副本。"""

    def _repo(self, tmp: Path) -> tuple[Path, str]:
        work = tmp / "repo"
        work.mkdir()
        ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
        git(work, "init", "-q", "-b", "main")
        write(work / "keep.py", "print(1)\n")
        git(work, *ident, "add", ".")
        git(work, *ident, "commit", "-qm", "base")
        base = git(work, "rev-parse", "HEAD").strip()
        write(work / "same.py", "SAME\n")
        write(work / "differs.py", "UPSTREAM\n")
        git(work, *ident, "add", ".")
        git(work, *ident, "commit", "-qm", "add two files")
        upstream = git(work, "rev-parse", "HEAD").strip()
        # 回到 base：两个文件变成「未跟踪副本」，正是覆盖安装留下的那种状态
        git(work, "reset", "--mixed", "-q", base)
        write(work / "differs.py", "LOCAL EDIT\n")
        return work, upstream

    def test_only_identical_copies_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, upstream = self._repo(Path(tmp))
            self.assertEqual(
                git(work, "status", "--porcelain", "--untracked-files=all").strip().splitlines(),
                ["?? differs.py", "?? same.py"],
                "前置条件：两个文件都必须是未跟踪且同名的",
            )
            backup = work / ".git" / "fm-salvage-test"
            removed = plugin_updater._salvage_untracked(
                work, GIT, dict(os.environ), upstream, ["same.py", "differs.py"], backup
            )
            self.assertEqual(removed, ["same.py"], "只允许挪开与上游完全一致的那个")
            self.assertFalse((work / "same.py").exists())
            self.assertTrue(
                (backup / "same.py").is_file(), "必须是挪进备份而不是删掉，合并失败才能放回"
            )
            self.assertTrue((work / "differs.py").exists(), "内容不同的副本一个都不能动")
            self.assertEqual((work / "differs.py").read_text(encoding="utf-8"), "LOCAL EDIT\n")

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_dot_directory_copy_is_salvaged(self):
        """``.lstrip("./")`` 会把 ``.github/x.yml`` 削成 ``github/x.yml``，于是永远匹配不上。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            work.mkdir()
            ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
            git(work, "init", "-q", "-b", "main")
            write(work / "keep.py", "print(1)\n")
            git(work, *ident, "add", ".")
            git(work, *ident, "commit", "-qm", "base")
            base = git(work, "rev-parse", "HEAD").strip()
            write(work / ".github" / "note.yml", "NOTE\n")
            git(work, *ident, "add", ".")
            git(work, *ident, "commit", "-qm", "add dot dir")
            upstream = git(work, "rev-parse", "HEAD").strip()
            git(work, "reset", "--mixed", "-q", base)
            self.assertEqual(
                plugin_updater._salvage_untracked(
                    work, GIT, dict(os.environ), upstream, [".github/note.yml"], work / ".git" / "bk"
                ),
                [".github/note.yml"],
            )
            self.assertFalse((work / ".github" / "note.yml").exists())

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_failed_merge_puts_copies_back(self):
        """挪开后合并仍失败时，文件必须原样回到磁盘（少一个文件都是事故）。"""
        with tempfile.TemporaryDirectory() as tmp:
            work, upstream = self._repo(Path(tmp))
            backup = work / ".git" / "fm-salvage-test"
            moved = plugin_updater._salvage_untracked(
                work, GIT, dict(os.environ), upstream, ["same.py"], backup
            )
            self.assertEqual(moved, ["same.py"])
            plugin_updater._restore_salvage(work, backup, moved)
            plugin_updater._drop_backup(backup)
            self.assertEqual((work / "same.py").read_text(encoding="utf-8"), "SAME\n")
            self.assertFalse(backup.exists())
    def test_untracked_list_keeps_cjk_and_skips_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            work.mkdir()
            git(work, "init", "-q", "-b", "main")
            write(work / ".gitignore", "ignored.txt\n")
            write(work / "ignored.txt", "x\n")
            write(work / "双色裁剪V2.py", "x\n")
            found = plugin_updater._untracked_files(work, GIT, dict(os.environ))
            self.assertIn(".gitignore", found)
            self.assertIn("双色裁剪V2.py", found, "中文名不能被 quotepath 转义成 \\346\\217 串")
            self.assertNotIn("ignored.txt", found, "被 .gitignore 忽略的不该算未跟踪")


class UntrackedFixGuardTests(unittest.TestCase):
    """1.49.2 的源码护栏：清副本后必须重试，受阻原因必须分层。"""

    def _source(self) -> str:
        return (ROOT / "plugin_updater.py").read_text(encoding="utf-8")

    def _update_body(self) -> str:
        source = self._source()
        return source[source.index("def _update_one(") : source.index("def _switch_one(")]

    def test_update_retries_once_after_salvage(self):
        body = self._update_body()
        self.assertIn("_salvage_untracked(", body)
        self.assertGreaterEqual(
            body.count("_merge_ff("), 2, "清掉同内容副本后必须再合一次，否则等于没修"
        )

    def test_blocked_carries_reason(self):
        body = self._update_body()
        self.assertIn('"blocked_reason": reason', body)
        self.assertIn('"untracked_conflict_files": untracked_hits[:12]', body)
        self.assertNotIn(
            "这些文件你本地有未提交改动或未跟踪版本",
            body,
            "两种原因混成一句，会把没改过任何东西的用户送去清理空气",
        )

    def test_summary_is_uniform_unknown(self):
        """1.49.5：底部提示不再分桶报数，任何受阻组合都只回「未知」。

        规则来自用户：有本地改动（4 个）、有同名未跟踪文件（1 个）、两者都有（1 个）
        这三种情况都不许把实际内容摆出来，统一「未知」。所以这里连数字都要挡死——
        只要还出现「4 个」「1 个」或者「本地改动」这类词，说明旧文案又回来了。
        """
        rows = (
            [{"status": "blocked", "blocked_reason": "local"} for _ in range(4)]
            + [{"status": "blocked", "blocked_reason": "untracked"}]
            + [{"status": "blocked", "blocked_reason": "mixed"}]
        )
        note = plugin_updater._blocked_note(rows)
        self.assertEqual(note, "未知")
        self.assertNotRegex(note, r"\d", "状态里不许再出现任何计数")
        for word in ("本地改动", "未跟踪", "两者都有", "挡住了更新", "原因未知"):
            self.assertNotIn(word, note)

    def test_summary_covers_old_rows_without_reason(self):
        """旧任务结果没有 blocked_reason，同样只报未知，不许猜成别的类。"""
        note = plugin_updater._blocked_note([{"status": "blocked"}, {"status": "blocked"}])
        self.assertEqual(note, "未知")

    def test_summary_empty_when_nothing_blocked(self):
        self.assertEqual(plugin_updater._blocked_note([]), "")

    def test_path_outputs_disable_quotepath(self):
        self.assertIn('"core.quotepath=false"', self._source())
        source = self._source()
        body = source[source.index("def _dirty_files(") : source.index("def _is_dirty(")]
        self.assertIn(
            "_PATH_SAFE_OPTIONS", body, "中文文件名必须原样回填，不能再输出 \\346\\217 转义串"
        )


class PreserveLocalTests(unittest.TestCase):
    """1.49.4：本地改动与上游撞车时，先 stash 保住改动再快进，不能原地卡死。"""

    IDENT = ["-c", "user.email=t@t", "-c", "user.name=t"]

    def _fixture(self, tmp: Path) -> tuple[Path, Path]:
        remote = tmp / "remote.git"
        remote.mkdir()
        git(remote, "init", "-q", "--bare", "-b", "main")
        seed = tmp / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        write(seed / "node.py", "print('v1')\n")
        write(seed / "keep.txt", "keep\n")
        git(seed, *self.IDENT, "add", "-A")
        git(seed, *self.IDENT, "commit", "-q", "-m", "v1")
        git(seed, "remote", "add", "origin", str(remote))
        git(seed, "push", "-q", "-u", "origin", "main")
        local = tmp / "local"
        git(tmp, "clone", "-q", str(remote), str(local))
        write(seed / "node.py", "print('v2')\n")
        git(seed, *self.IDENT, "commit", "-qam", "v2")
        git(seed, "push", "-q")
        return local, seed

    def _entry(self, local: Path) -> dict:
        return {
            "name": local.name,
            "directory": local.name,
            "path": str(local),
            "remote": git(local, "remote", "get-url", "origin").strip(),
            "branch": "main",
            "version": git(local, "rev-parse", "--short", "HEAD").strip(),
        }

    def test_conflicting_local_edit_still_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, _ = self._fixture(Path(tmp))
            # 本地也改 node.py，与上游 v2 冲突
            write(local / "node.py", "print('local-patch')\n")
            result = plugin_updater._update_one(
                local, self._entry(local), GIT, dict(os.environ), "github", False, sys.executable, True
            )
            self.assertEqual(result["status"], "latest", result.get("message"))
            self.assertEqual(result["status_text"], "已更新")
            self.assertEqual(git(local, "log", "-1", "--format=%s").strip(), "v2", "代码必须先到最新")
            self.assertIn("stash", result["message"])
            self.assertIn("fm-auto-", git(local, "stash", "list"), "本地改动必须原样留在 stash 里")
            self.assertEqual(
                git(local, "diff", "--name-only", "--diff-filter=U").strip(),
                "",
                "不能把冲突标记留在工作区，否则插件直接加载失败",
            )
            self.assertEqual((local / "node.py").read_text(encoding="utf-8"), "print('v2')\n")

    def test_disabling_preserve_keeps_old_blocked_behaviour(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, _ = self._fixture(Path(tmp))
            write(local / "node.py", "print('local-patch')\n")
            result = plugin_updater._update_one(
                local, self._entry(local), GIT, dict(os.environ), "github", False, sys.executable, False
            )
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(git(local, "log", "-1", "--format=%s").strip(), "v1", "关闭保留时不许动 HEAD")
            self.assertEqual((local / "node.py").read_text(encoding="utf-8"), "print('local-patch')\n")
        # 1.49.5：被挡住时状态词统一「未知」，但 behind 必须留着（红标与勾选靠它），
        # 明细只留在 message 里给日志用，界面不渲染。
        self.assertEqual(result["status_text"], "未知")
        self.assertEqual(result["blocked_reason"], "local")
        self.assertGreater(result["behind"], 0)
        self.assertIn("node.py", result["message"])

    def test_untracked_name_clash_still_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, seed = self._fixture(Path(tmp))
            # 上游新增一个本地也有同名未跟踪文件、且内容不同的路径
            write(seed / "extra.py", "print('upstream')\n")
            git(seed, *self.IDENT, "add", "-A")
            git(seed, *self.IDENT, "commit", "-q", "-m", "add extra")
            git(seed, "push", "-q")
            write(local / "extra.py", "print('local-copy')\n")
            result = plugin_updater._update_one(
                local, self._entry(local), GIT, dict(os.environ), "github", False, sys.executable, True
            )
            self.assertEqual(result["status"], "latest", result.get("message"))
            self.assertEqual(git(local, "log", "-1", "--format=%s").strip(), "add extra")
            self.assertIn("fm-auto-", git(local, "stash", "list"))

    def test_clean_local_tree_is_unaffected(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, _ = self._fixture(Path(tmp))
            result = plugin_updater._update_one(
                local, self._entry(local), GIT, dict(os.environ), "github", False, sys.executable, True
            )
            self.assertEqual(result["status"], "latest")
            self.assertEqual(git(local, "stash", "list").strip(), "", "没冲突就不该凭空造出 stash")


class ConflictDetailTests(unittest.TestCase):
    """1.49.3：两类被挡住的文件必须都露脸，不能被另一类挤掉。"""

    def test_mixed_shows_both_groups(self):
        detail = plugin_updater._conflict_detail(
            ["nodes/Qwen image 2.1 提示词优化.py", "web/js/GoohaiNote.js"],
            ["nodes/外补画板（可视化）.py", "web/js/goohai_outpaint_visual.js"],
        )
        self.assertIn("本地改动", detail)
        self.assertIn("未跟踪同名", detail)
        self.assertIn("外补画板（可视化）.py", detail, "未跟踪那一类必须出现在提示里")
        self.assertIn("GoohaiNote.js", detail)

    def test_untracked_only_has_no_local_claim(self):
        detail = plugin_updater._conflict_detail([], ["py/utils_graph.py"])
        self.assertEqual(detail, "未跟踪同名 py/utils_graph.py")

    def test_long_group_is_capped_but_reports_total(self):
        names = [f"f{i}.py" for i in range(9)]
        detail = plugin_updater._conflict_detail([], names)
        self.assertIn("等 9 个", detail)
        self.assertNotIn("f8.py", detail, "超过上限只列前几个，但总数要如实报")

    def test_empty_conflicts_stay_explicit(self):
        self.assertEqual(plugin_updater._conflict_detail([], []), "未能定位具体文件")

    def test_update_uses_grouped_detail(self):
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def _update_one(") : source.index("def _switch_one(")]
        self.assertIn("_conflict_detail(", body)
        self.assertNotIn('"、".join(conflicts[:6])', body, "不能再按原始顺序截断，否则后一类被挤掉")


class DirtyFileNameTests(unittest.TestCase):
    """1.49.2：``_dirty_files`` 必须原样给出磁盘上的文件名。"""

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_names_survive_leading_status_blank(self):
        """``__init__.py`` 曾被读成 ``_init__.py``（状态位前导空格被 _run 的 strip 吃掉）。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            work.mkdir()
            ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
            git(work, "init", "-q", "-b", "main")
            write(work / "__init__.py", "a\n")
            write(work / "nodes/extra.py", "b\n")
            git(work, *ident, "add", ".")
            git(work, *ident, "commit", "-qm", "base")
            write(work / "__init__.py", "a-changed\n")
            write(work / "nodes/extra.py", "b-changed\n")
            self.assertEqual(
                plugin_updater._dirty_files(work, GIT, dict(os.environ)),
                ["__init__.py", "nodes/extra.py"],
            )

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_staged_changes_count_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            work.mkdir()
            ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
            git(work, "init", "-q", "-b", "main")
            write(work / "a.py", "1\n")
            git(work, *ident, "add", ".")
            git(work, *ident, "commit", "-qm", "base")
            write(work / "a.py", "2\n")
            git(work, *ident, "add", ".")
            self.assertEqual(plugin_updater._dirty_files(work, GIT, dict(os.environ)), ["a.py"])


class UnknownStatusDisplayTests(unittest.TestCase):
    """1.49.5：判定不出来时状态统一「未知」，而且这个「未知」不许被样式藏起来。

    两组护栏：
    * 数据面——blocked 行只能给「未知」，且不许把文件名 / 计数回放进行 tooltip；
    * 版式面——``.fm-pu-row.is-locked{opacity:.55}`` 会把状态文字一起压暗，
      ``.fm-pu-git{flex:0 0 auto}`` 会让长备注把左侧结论挤成 0 宽，
      两者都会让「未知」看着像没显示。
    """

    def _css(self) -> str:
        return (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def _js(self) -> str:
        return (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")

    @staticmethod
    def _block(source: str, selector: str) -> str:
        start = source.index(selector)
        return source[start : source.index("}", start) + 1]

    def test_row_status_is_unknown_when_blocked(self):
        source = self._js()
        self.assertIn(
            'const unknownState = plugin.status === "blocked";',
            source,
            "后端文案之外还要有前端兜底：旧任务结果里的 status_text 可能是过期说法",
        )
        self.assertIn('unknownState ? "未知" : (plugin.status_text || "未知")', source)

    def test_blocked_row_never_echoes_file_names(self):
        source = self._js()
        start = source.index('title="${escapeHtml([plugin.name, nodeNote, url, statusText')
        title = source[start : source.index(">", start)]
        self.assertIn('unknownState ? "" : plugin.message', title, "被挡住的行不许把明细塞回 title")
        self.assertNotIn(
            "statusText, lagNote, plugin.message, dirtyNote]",
            title,
            "这就是旧写法：blocked 行会原样回放「本地改动 …；未跟踪同名 …」",
        )
        self.assertIn(
            "!unknownState && (plugin.dirty_files || []).length",
            source,
            "本地改动清单同样要挡掉，规则的第二种情况",
        )

    def test_locked_rows_do_not_dim_the_status_cell(self):
        css = self._css()
        block = self._block(css, ".fm-pu-row.is-locked {")
        self.assertNotIn("opacity", block, "整行降透明度会把「未知」一起压到读不出来")
        self.assertIn(
            ".fm-pu-row.is-locked .fm-pu-state { opacity: 1; }",
            css,
            "状态格必须显式恢复全不透明，不能跟着整行灰",
        )

    def test_status_cell_shrinks_into_its_track(self):
        # 换行锚定，避免匹配到 `.fm-pu-row.is-locked .fm-pu-state {` 这条子规则
        block = self._block(self._css(), "\n.fm-pu-state {")
        self.assertIn(
            "justify-self: stretch",
            block,
            "justify-self:start 时格子按内容定宽，超宽会被 .fm-pu-rows 的 overflow-x 裁掉",
        )
        self.assertIn("min-width: 0", block)
        self.assertIn("text-overflow: ellipsis", block)

    def test_statusbar_never_crushes_a_side(self):
        css = self._css()
        self.assertIn(
            "flex-wrap: wrap",
            self._block(css, ".fm-pu-statusbar {"),
            "单一 flex 行放不下时长备注会溢出面板被裁",
        )
        git_note = self._block(css, ".fm-pu-git {")
        self.assertNotIn("flex: 0 0 auto", git_note, "不许收缩就会把左侧「更新完成…」挤成 0 宽")
        self.assertIn("overflow-wrap: anywhere", git_note)
        self.assertIn("flex: 1 1 auto", self._block(css, ".fm-pu-status {"))


class VersionListTests(unittest.TestCase):
    """1.49.6：切换版本改成「提交历史表」，后端必须给出 版本ID / 日期 / 提交说明。"""

    IDENT = ["-c", "user.email=t@t", "-c", "user.name=t"]

    def _repo(self, tmp: Path) -> tuple[Path, Path]:
        remote = tmp / "remote.git"
        remote.mkdir()
        git(remote, "init", "-q", "--bare", "-b", "main")
        seed = tmp / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        write(seed / "node.py", "print('v1')\n")
        git(seed, *self.IDENT, "add", "-A")
        git(seed, *self.IDENT, "commit", "-q", "-m", "first commit")
        git(seed, "tag", "v1.0.0")
        git(seed, "remote", "add", "origin", str(remote))
        git(seed, "push", "-q", "-u", "origin", "main")
        git(seed, "push", "-q", "--tags")
        local = tmp / "local"
        git(tmp, "clone", "-q", str(remote), str(local))
        write(seed / "node.py", "print('v2')\n")
        git(seed, *self.IDENT, "commit", "-qam", "second commit")
        git(seed, "push", "-q")
        git(local, "fetch", "-q", "origin")  # 只拿对象，不合并：本地落后一个是常态
        return local, seed

    def test_decorations_become_switchable_names(self):
        cases = {
            "HEAD -> main, origin/main, tag: v0.1.4, origin/HEAD -> origin/main": ["main", "v0.1.4"],
            "tag: v1.0.0": ["v1.0.0"],
            "HEAD": [],
            "origin/HEAD -> origin/main": [],
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(plugin_updater._ref_decorations(raw), expected)

    def test_rows_cover_head_and_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, _ = self._repo(Path(tmp))
            _, git_bin, env = plugin_updater._install_environment(Path(tmp))
            rows, total, truncated = plugin_updater._version_rows(local, git_bin or GIT, env, "main")
        self.assertEqual([row["subject"] for row in rows], ["second commit", "first commit"], "必须新→旧")
        self.assertEqual(total, 2)
        self.assertFalse(truncated)
        self.assertRegex(rows[0]["date"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", "日期列要能直接显示")
        self.assertEqual(len(rows[0]["id"]), 7, "版本ID 用短哈希，和面板其它地方一致")
        self.assertIn("main", rows[0]["refs"])
        self.assertIn("v1.0.0", rows[1]["refs"], "标签要挂在它指向的那个提交上")

    def test_refs_response_keeps_old_keys_and_adds_versions(self):
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def plugin_refs(") : source.index("def _purge_jobs(")]
        for key in ('"tags"', '"branches"', '"version"', '"versions"', '"total"', '"truncated"'):
            self.assertIn(key, body, f"前端与回归脚本都依赖 {key}")


class VersionModalUiTests(unittest.TestCase):
    """切换版本弹窗的交互契约：选中驱动按钮、当前行不可切、✕ / 双击 / 键盘都要接上。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def _fn(self, name: str) -> str:
        start = self.js.index(f"function {name}(")
        rest = self.js[start + 1 :]
        keys = ["\nfunction ", "\nasync function "]
        end = min([rest.index(key) for key in keys if key in rest] or [len(rest)])
        return self.js[start : start + 1 + end]

    def test_three_columns_match_the_reference_layout(self):
        modal = self._fn("puEnsureVersionModal")
        for label in ("版本ID", "更新日期", "更新内容"):
            self.assertIn(label, modal, f"表头缺少「{label}」列")
        self.assertIn('role="listbox"', modal)
        self.assertIn("data-pu-ver-rows", modal)
        self.assertIn("data-pu-version-close", modal, "右上角必须有 ✕")
        self.assertIn("当前版本", modal)
        self.assertNotIn("data-pu-version-input", modal, "自由文本输入已被提交列表取代")

    def test_selection_drives_the_switch_button(self):
        sync = self._fn("puVerSync")
        self.assertIn("ok.disabled", sync, "按钮可用性必须由选中态决定")
        self.assertIn('aria-selected', sync)
        self.assertIn("is-selected", sync)
        self.assertIn("这已经是当前版本", sync, "选中 HEAD 时不能让人点出一个空操作")

    def test_commit_prefers_branch_name(self):
        commit = self._fn("puVerCommit")
        self.assertIn("puSelectedRef", commit, "点分支徽章时按分支名 checkout，不能退化成分离 HEAD")
        self.assertIn('"switch"', commit)
        self.assertIn("modal.hidden = true", commit, "切换后立刻关窗，结果由任务轮询回填")

    def test_keyboard_and_double_click_are_wired(self):
        modal = self._fn("puEnsureVersionModal")
        for key in ("ArrowDown", "ArrowUp", "Enter", "Escape", "Home", "End"):
            self.assertIn(key, modal, f"缺 {key} 键处理")
        self.assertIn('"dblclick"', self.js, "双击行应直接切换")
        self.assertIn("data-pu-version-retry", self.js, "读取失败必须有重试入口")

    def test_rows_scroll_inside_a_fixed_height_card(self):
        for selector in (".fm-pu-modal-card.is-versions {", ".fm-pu-ver-rows {", ".fm-pu-ver-head,"):
            self.assertIn(selector, self.css, f"缺样式 {selector}")
        card = self.css[self.css.index(".fm-pu-modal-card.is-versions {") :]
        card = card[: card.index("}")]
        self.assertIn("minmax(0, 1fr)", card, "中间表格要能收缩，否则长列表把按钮顶出屏幕")
        rows = self.css[self.css.index(".fm-pu-ver-rows {") :]
        rows = rows[: rows.index("}")]
        self.assertIn("overflow-y: auto", rows)
        self.assertIn(".fm-pu-ver-row.is-selected", self.css)
        self.assertIn("grid-template-columns: 132px 132px minmax(0, 1fr)", self.css, "三列宽度要与表头一致")


class SearchRowUiTests(unittest.TestCase):
    """搜索行要跟「官方插件市场」一致：标签 + 宽输入 + 搜索引擎 + 勾选项 + 刷新。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_toolbar_has_the_labeled_wide_search(self):
        self.assertIn('class="fm-pu-search-label">搜索插件<', self.js)
        self.assertIn('placeholder="输入插件名 / 节点名"', self.js)
        self.assertNotIn('placeholder="按插件名过滤"', self.js, "旧占位符已被新口径取代")
        self.assertIn(".fm-pu-search-label {", self.css)

    def test_engine_select_and_toggles_share_the_row(self):
        toolbar = self.js[self.js.index('class="fm-pu-toolbar"'):]
        toolbar = toolbar[: toolbar.index("fm-pu-table")]
        for token in ("搜索引擎", "data-pu-mirror", "data-pu-data-mode", "data-pu-only-updates", "data-pu-refresh"):
            self.assertIn(token, toolbar, f"搜索行缺 {token}")
        # 原来在操作区的镜像源控件已经移上来：标记只有一处，其余是三个读取/绑定点
        self.assertEqual(self.js.count("<select data-pu-mirror>"), 1, "镜像源下拉只能有一个")
        section = self.js[self.js.index('class="fm-block fm-pu"'):]
        section = section[: section.index("fm-pu-progress")]
        self.assertNotIn("依赖镜像源", section, "本板块操作区的重复控件必须移除（板块 3 的保留）")

    def test_search_button_is_replaced_by_live_filter(self):
        self.assertNotIn("data-pu-search-run", self.js, "图2 的搜索是输入即筛，没有按钮")
        self.assertIn("puSearchTimer", self.js, "按钮的计数反馈要由防抖提示接住")

    def test_keyword_matches_node_names(self):
        block = self.js[self.js.index("function puVisiblePlugins("):]
        block = block[: block.index("function puIsUpdatable(")]
        self.assertIn("plugin.nodes", block, "关键词要能命中节点名")
        self.assertIn("toLowerCase().includes(keyword)", block)


class UninstallUiTests(unittest.TestCase):
    """卸载按钮的可点性契约：停用状态必须能点，否则浏览器不派发 click = 点了没反应。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def _fn(self, name: str) -> str:
        start = self.js.index(f"function {name}(")
        rest = self.js[start + 1 :]
        keys = ["\nfunction ", "\nasync function "]
        end = min([rest.index(key) for key in keys if key in rest] or [len(rest)])
        return self.js[start : start + 1 + end]

    def _uninstall_handler(self) -> str:
        anchor = 'const uninstall = section.querySelector("[data-pu-uninstall]");'
        start = self.js.index(anchor)
        return self.js[start : start + 1600]

    def test_disabled_plugin_keeps_the_uninstall_button_clickable(self):
        sync = self._fn("puSyncButtons")
        line = next(
            (row for row in sync.splitlines() if "const selfBlocked" in row),
            "",
        )
        self.assertTrue(line, "puSyncButtons 里找不到 selfBlocked")
        self.assertNotIn("plugin.disabled", line, "停用不能作为禁用条件：disabled 按钮不派发 click")
        self.assertIn("plugin.self", line, "自身仍然要挡住——改名正在运行的模块会当场崩")

    def test_disabled_plugin_skips_the_second_click_confirmation(self):
        handler = self._uninstall_handler()
        self.assertIn("if (plugin.disabled)", handler, "已停用要走自己的分支")
        self.assertIn('puStart(panel, "uninstall"', handler)
        self.assertIn("puUninstallTimer", handler, "切分支时要把挂着的确认倒计时清掉")

    def test_confirm_text_does_not_stack_another_suffix(self):
        handler = self._uninstall_handler()
        self.assertIn("${plugin.directory}.disabled", handler)
        self.assertNotIn("${plugin.directory}.disabled.disabled", handler)

    def test_uninstall_conclusion_survives_the_forced_reload(self):
        """卸载后要强制重读目录，puLoad 会把状态栏刷成扫描摘要——结论必须补回去。"""
        poll = self.js[self.js.index("async function puPoll("):]
        poll = poll[: poll.index("async function puStart(")]
        block = poll[poll.index('if (data.job?.kind === "uninstall" ||'):]
        self.assertIn("conclusion", block, "要把 job.message 存下来")
        self.assertIn("puSetStatus(panel, conclusion)", block, "重读结束后补回结论，否则用户只看到「插件扫描完成」")
        self.assertLess(block.index("await puLoad"), block.index("puSetStatus(panel, conclusion)"), "必须写在重读之后")

    def test_danger_button_has_a_disabled_look(self):
        self.assertIn(".fm-pu-danger:disabled", self.css, "危险按钮禁用态必须显式配色")
        block = self.css[self.css.index(".fm-pu-danger:disabled") :]
        block = block[: block.index("}")]
        self.assertIn("!important", block, "三处颜色都是 !important，禁用态也得带 !important 才压得住")


if __name__ == "__main__":
    unittest.main()
