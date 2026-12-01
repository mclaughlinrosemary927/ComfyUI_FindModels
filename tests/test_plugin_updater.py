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

    def test_blocked_status_is_one_short_word(self):
        self.assertEqual(plugin_updater.STATUS_LABELS.get("blocked"), "更新受阻")
        source = (ROOT / "plugin_updater.py").read_text(encoding="utf-8")
        body = source[source.index("def _update_one(") : source.index("def _switch_one(")]
        self.assertIn('"status_text": "更新受阻"', body)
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

    def test_summary_counts_are_exclusive(self):
        rows = (
            [{"status": "blocked", "blocked_reason": "local"} for _ in range(4)]
            + [{"status": "blocked", "blocked_reason": "untracked"}]
            + [{"status": "blocked", "blocked_reason": "mixed"}]
        )
        note = plugin_updater._blocked_note(rows)
        self.assertIn("4 个有本地改动", note)
        self.assertIn("1 个有同名未跟踪文件", note)
        self.assertIn("1 个两者都有", note)
        self.assertNotIn("5 个有本地改动", note, "mixed 不能再被算进「有本地改动」")
        self.assertNotIn("2 个有同名未跟踪文件", note, "mixed 不能再被算进「同名未跟踪文件」")
        numbers = [int(item) for item in re.findall(r"(\d+) 个", note)]
        self.assertEqual(sum(numbers), len(rows), "三个桶必须互斥，求和要等于受阻数")

    def test_summary_never_invents_a_reason(self):
        # 旧任务结果里没有 blocked_reason，不能硬算成「有本地改动」把用户送去清理空气。
        note = plugin_updater._blocked_note([{"status": "blocked"}, {"status": "blocked"}])
        self.assertIn("2 个原因未知", note)
        self.assertNotIn("本地改动", note)

    def test_summary_handles_single_reason(self):
        self.assertEqual(
            plugin_updater._blocked_note([{"blocked_reason": "untracked"}]),
            "1 个有同名未跟踪文件，挡住了更新",
        )
        self.assertEqual(
            plugin_updater._blocked_note([{"blocked_reason": "local"} for _ in range(3)]),
            "3 个有本地改动，挡住了更新",
        )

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


if __name__ == "__main__":
    unittest.main()
