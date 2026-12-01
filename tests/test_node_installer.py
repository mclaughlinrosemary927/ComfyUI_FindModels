import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from node_installer import (
    InstallError,
    _run,
    _would_install_packages,
    allowed_repo_url,
    clone_url,
    declared_dependency_conflicts,
    dependency_conflicts,
    duplicate_name_key,
    duplicate_plugin_groups,
    fix_legacy_git_dir,
    github_fallback_candidates,
    installed_plugins,
    install_conflicts,
    install_plugin,
    missing_node_types,
    missing_workflow_node_packages,
    missing_workflow_node_types,
    node_search_terms,
    normalize_mirror,
    progress_reporter,
    rank_github_repos,
    repo_dir_name,
    resolve_activation_target,
    resolve_target_dir,
)


class NodeInstallerTests(unittest.TestCase):
    def test_finds_only_unregistered_node_types(self):
        self.assertEqual(missing_node_types(["Known", "Missing", "Missing"], ["Known"]), ["Missing"])

    def test_ignores_frontend_annotation_nodes(self):
        self.assertEqual(missing_node_types(["Markdown注释", "注释+(mtb)", "Note"], []), [])

    def test_ignores_nodes_registered_by_frontend_extensions(self):
        nodes = [
            {"type": "获取点", "frontend_registered": True, "active": True},
            {"type": "ActualMissingNode", "frontend_registered": False, "active": True},
            {"type": "InactiveMissingNode", "frontend_registered": False, "active": False},
        ]
        self.assertEqual(missing_workflow_node_types(nodes, []), ["ActualMissingNode"])

    def test_groups_missing_nodes_by_workflow_package_id(self):
        nodes = [
            {
                "id": 230,
                "type": "AudioDurationToFrames",
                "package_id": "syq890610-crypto/Comfyui-Mk-tools",
                "package_version": "70cd94a6",
            },
            {
                "id": 241,
                "type": "PresetSizeSelector",
                "package_id": "syq890610-crypto/Comfyui-Mk-tools",
                "package_version": "70cd94a6",
            },
        ]
        packages = missing_workflow_node_packages(nodes, [])
        self.assertEqual(len(packages), 1)
        self.assertEqual(packages[0]["id"], "syq890610-crypto/Comfyui-Mk-tools")
        self.assertEqual(packages[0]["count"], 2)
        self.assertEqual(packages[0]["node_ids"], ["230", "241"])

    def test_groups_unmapped_missing_node_as_unknown_package(self):
        packages = missing_workflow_node_packages([{"id": 1, "type": "UnknownNode"}], [])
        self.assertFalse(packages[0]["known"])
        self.assertEqual(packages[0]["node_types"], ["UnknownNode"])

    def test_builds_github_fallback_from_workflow_package_id(self):
        result = github_fallback_candidates(
            "syq890610-crypto/Comfyui-Mk-tools",
            "AudioDurationToFrames",
            {},
        )
        self.assertEqual(result[0]["repo_url"], "https://github.com/syq890610-crypto/Comfyui-Mk-tools")
        self.assertEqual(result[0]["reason"], "workflow_package_github")

    def test_builds_github_fallback_from_manager_mapping(self):
        result = github_fallback_candidates(
            "",
            "MappedNode",
            {"https://github.com/example/mapped-pack": [["MappedNode"], {}]},
        )
        self.assertEqual(result[0]["repo_url"], "https://github.com/example/mapped-pack")
        self.assertEqual(result[0]["reason"], "comfy_manager_github")

    def test_does_not_install_from_untrusted_package_text(self):
        self.assertEqual(github_fallback_candidates("not a github repository", "UnknownNode", {}), [])

    def test_rejects_non_github_install_urls(self):
        self.assertFalse(allowed_repo_url("https://example.com/plugin"))
        self.assertTrue(allowed_repo_url("https://github.com/example/plugin"))

    def test_blocks_core_runtime_dependency_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "requirements.txt").write_text("torch>=2.0\nrequests\n", encoding="utf-8")
            self.assertTrue(any("核心运行依赖" in item for item in dependency_conflicts(path)))

    def test_blocks_declared_core_runtime_dependency_changes(self):
        self.assertTrue(declared_dependency_conflicts(["xformers>=0.0.30"]))
        self.assertFalse(declared_dependency_conflicts(["torch"]))


class NodeSearchTests(unittest.TestCase):
    def test_search_terms_drop_generic_words(self):
        self.assertEqual(node_search_terms("DLSS5Settings"), ["DLSS5"])
        self.assertEqual(node_search_terms("DLSS5EnhanceImages"), ["DLSS5"])
        self.assertEqual(node_search_terms("AnyNode", "Blueforcer/ComfyUI-DLSS5-Enhancer"), ["DLSS5"])

    def test_search_terms_ignore_non_ascii_node_names(self):
        # 中文节点名拆不出可用于 GitHub 的检索词，交给搜索链接兜底
        self.assertEqual(node_search_terms("忽略多框"), [])
        self.assertEqual(node_search_terms("忽略多框", "__unknown__"), [])

    def test_rank_keeps_only_relevant_github_repos(self):
        items = [
            {"html_url": "https://github.com/Blueforcer/ComfyUI-DLSS5-Enhancer", "stargazers_count": 337,
             "description": "DLSS5 upscaling"},
            {"html_url": "https://github.com/someone/unrelated-tool", "stargazers_count": 9999,
             "description": "nothing to do with it"},
            {"html_url": "https://gitlab.com/Blueforcer/ComfyUI-DLSS5-Enhancer", "stargazers_count": 5,
             "description": "wrong host"},
        ]
        ranked = rank_github_repos(items, "DLSS5")
        self.assertEqual([item["id"] for item in ranked], ["Blueforcer/ComfyUI-DLSS5-Enhancer"])
        self.assertEqual(ranked[0]["reason"], "github_search")
        self.assertFalse(ranked[0]["installable"])

    def test_rank_prefers_name_match_over_stars(self):
        items = [
            {"html_url": "https://github.com/a/ComfyUI-DLSS5-Enhancer", "stargazers_count": 10, "description": ""},
            {"html_url": "https://github.com/b/some-dlss5-thing", "stargazers_count": 500, "description": ""},
        ]
        ranked = rank_github_repos(items, "DLSS5", limit=2)
        self.assertEqual(ranked[0]["id"], "a/ComfyUI-DLSS5-Enhancer")


class InstallProgressTests(unittest.TestCase):
    """安装进度必须是可核对的真实数据：git 百分比、pip 待装包数、单调不回退。"""

    def test_reads_packages_from_pip_dry_run(self):
        # 实测格式（pip 24.x）：只有一行 "Would install a b"；老版本可能带括号来源尾巴
        output = (
            "Collecting packaging==23.0 (from -r requirements.txt (line 1))\n"
            "Would install packaging-23.0 numpy-1.26.4\n"
        )
        self.assertEqual(_would_install_packages(output), ["packaging-23.0", "numpy-1.26.4"])
        self.assertEqual(_would_install_packages("Would install foo-1.0 (from -r req.txt)\n"), ["foo-1.0"])

    def test_dry_run_without_new_packages_reports_nothing(self):
        self.assertEqual(_would_install_packages("Requirement already satisfied: numpy\n"), [])

    def test_progress_never_moves_backwards(self):
        seen = []
        report = progress_reporter(lambda percent, message: seen.append((percent, message)))
        report(30, "克隆 30%")
        report(12, "解包 12%")
        report(60, "依赖 1/3")
        report(60, "依赖 1/3")
        report(60, "依赖 2/3")
        report(100, "完成")
        self.assertEqual(
            seen,
            [(30, "克隆 30%"), (60, "依赖 1/3"), (60, "依赖 2/3"), (100, "完成")],
        )

    def test_progress_without_callback_is_a_noop(self):
        report = progress_reporter(None)
        report(50, "任意阶段")

    def test_run_streams_every_line(self):
        lines = []
        output = _run(
            [sys.executable, "-c", "print('one'); print('two: 42%')"],
            Path.cwd(),
            os.environ.copy(),
            on_line=lines.append,
        )
        self.assertEqual(lines, ["one", "two: 42%"])
        self.assertEqual(output, "one\ntwo: 42%")

    def test_run_still_raises_with_command_output(self):
        with self.assertRaises(RuntimeError) as context:
            _run([sys.executable, "-c", "raise SystemExit('boom')"], Path.cwd(), os.environ.copy())
        self.assertIn("boom", str(context.exception))


class MirrorAndInstalledPluginTests(unittest.TestCase):
    """镜像克隆地址与「已安装插件」清单：界面工具栏直接依赖这两块数据。"""

    def test_clone_url_prefixes_supported_mirrors(self):
        repo = "https://github.com/Blueforcer/ComfyUI-DLSS5-Enhancer"
        self.assertEqual(clone_url(repo, "github"), repo)
        self.assertEqual(clone_url(repo, "gh-proxy"), f"https://gh-proxy.com/{repo}")
        self.assertEqual(clone_url(repo, "qninq"), f"https://gh.qninq.cn/{repo}")
        self.assertEqual(clone_url(repo, "ghfast"), f"https://ghfast.top/{repo}")
        self.assertEqual(clone_url(repo, "llkk"), f"https://gh.llkk.cc/{repo}")

    def test_unknown_or_unsupported_mirror_falls_back_to_github(self):
        # 极狐（gitcode）的仓库路径带随机短码，无法由 owner/repo 推导，克隆必须退回官方地址
        repo = "https://github.com/a/b"
        self.assertEqual(clone_url(repo, "gitcode"), repo)
        self.assertEqual(clone_url(repo, "made-up"), repo)
        self.assertEqual(normalize_mirror("GITCODE"), "github")
        self.assertEqual(normalize_mirror("ghfast"), "ghfast")
        self.assertEqual(normalize_mirror(""), "github")

    def test_installed_plugins_reads_git_origin_and_disabled_dirs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ComfyUI"
            custom_nodes = root / "custom_nodes"
            custom_nodes.mkdir(parents=True)
            (root / "folder_paths.py").write_text("", encoding="utf-8")
            (custom_nodes / "ComfyUI-DLSS5-Enhancer" / ".git").mkdir(parents=True)
            (custom_nodes / "ComfyUI-DLSS5-Enhancer" / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/Blueforcer/ComfyUI-DLSS5-Enhancer.git\n',
                encoding="utf-8",
            )
            (custom_nodes / "ComfyUI-Broken.disabled" / ".git").mkdir(parents=True)
            (custom_nodes / "ComfyUI-Broken.disabled" / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/x/ComfyUI-Broken\n',
                encoding="utf-8",
            )
            # 安装临时目录、__pycache__、没有 .git 的普通目录都要按规则处理
            (custom_nodes / ".findmodels-install-abc123").mkdir()
            (custom_nodes / "__pycache__").mkdir()
            (custom_nodes / "PlainFolder").mkdir()
            state = installed_plugins(types.SimpleNamespace(__file__=str(root / "folder_paths.py")))
            by_name = {plugin["name"]: plugin for plugin in state["plugins"]}
            self.assertEqual(set(by_name), {"ComfyUI-DLSS5-Enhancer", "ComfyUI-Broken", "PlainFolder"})
            self.assertEqual(
                by_name["ComfyUI-DLSS5-Enhancer"]["repo"], "Blueforcer/ComfyUI-DLSS5-Enhancer"
            )
            self.assertTrue(by_name["ComfyUI-Broken"]["disabled"])
            self.assertEqual(by_name["PlainFolder"]["repo"], "")
            self.assertEqual(state["count"], 3)
            self.assertEqual(state["disabled_count"], 1)
            self.assertEqual(Path(state["root"]), custom_nodes)


class DuplicatePluginTests(unittest.TestCase):
    """custom_nodes 重复节点检测：同名目录、同一仓库、副本后缀都要算作重复。"""

    @staticmethod
    def _plugin(name, repo="", directory=None, disabled=False):
        return {
            "name": name,
            "directory": directory or (f"{name}.disabled" if disabled else name),
            "repo": repo,
            "disabled": disabled,
        }

    def test_duplicate_name_variants_share_one_key(self):
        for name in (
            "ComfyUI-Foo",
            "ComfyUI-Foo.git",
            "ComfyUI-Foo.disabled",
            "ComfyUI-Foo-main",
            "ComfyUI-Foo - 副本",
            "ComfyUI-Foo (1)",
            "ComfyUI-Foo_old",
        ):
            self.assertEqual(duplicate_name_key(name), "comfyui-foo", name)

    def test_numbered_suffix_is_not_treated_as_copy(self):
        # ComfyUI-Flux-2 / ComfyUI-Flux-3 是两个插件，不能被折叠成同一个键
        self.assertNotEqual(duplicate_name_key("ComfyUI-Flux-2"), duplicate_name_key("ComfyUI-Flux-3"))

    def test_same_name_directories_are_grouped(self):
        groups = duplicate_plugin_groups(
            [
                self._plugin("ComfyUI-Foo", "owner/ComfyUI-Foo"),
                self._plugin("ComfyUI-Foo-main"),
                self._plugin("ComfyUI-Bar", "owner/ComfyUI-Bar"),
            ]
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "同名目录")
        self.assertEqual(groups[0]["directories"], ["ComfyUI-Foo", "ComfyUI-Foo-main"])
        self.assertTrue(groups[0]["reason"])

    def test_same_repo_different_directories_are_grouped(self):
        groups = duplicate_plugin_groups(
            [
                self._plugin("ComfyUI-Foo", "owner/ComfyUI-Foo"),
                self._plugin("comfyui-foo-mirror", "Owner/ComfyUI-Foo"),
            ]
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "同一仓库")
        self.assertEqual(groups[0]["label"].lower(), "owner/comfyui-foo")

    def test_disabled_copy_counts_as_duplicate(self):
        groups = duplicate_plugin_groups(
            [
                self._plugin("ComfyUI-Foo", "owner/ComfyUI-Foo"),
                self._plugin("ComfyUI-Foo", "owner/ComfyUI-Foo", directory="ComfyUI-Foo.disabled", disabled=True),
            ]
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["directories"], ["ComfyUI-Foo", "ComfyUI-Foo.disabled"])

    def test_unique_directories_report_nothing(self):
        self.assertEqual(
            duplicate_plugin_groups(
                [
                    self._plugin("ComfyUI-Foo", "owner/ComfyUI-Foo"),
                    self._plugin("ComfyUI-Bar"),
                    self._plugin("PlainFolder"),
                ]
            ),
            [],
        )
        self.assertEqual(duplicate_plugin_groups([]), [])

    def test_installed_plugins_payload_exposes_duplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ComfyUI"
            custom_nodes = root / "custom_nodes"
            custom_nodes.mkdir(parents=True)
            (root / "folder_paths.py").write_text("", encoding="utf-8")
            for name in ("ComfyUI-Foo", "ComfyUI-Foo-main"):
                (custom_nodes / name / ".git").mkdir(parents=True)
                (custom_nodes / name / ".git" / "config").write_text(
                    '[remote "origin"]\n\turl = https://github.com/owner/ComfyUI-Foo.git\n',
                    encoding="utf-8",
                )
            state = installed_plugins(types.SimpleNamespace(__file__=str(root / "folder_paths.py")))
            self.assertEqual(state["count"], 2)
            self.assertEqual(state["duplicate_count"], 1)
            self.assertEqual(
                sorted(state["duplicates"][0]["directories"]),
                ["ComfyUI-Foo", "ComfyUI-Foo-main"],
            )


class InstallConflictTests(unittest.TestCase):
    """安装前判重：同一插件已存在时必须拦下来问用户，不能静默再克隆一份。

    判重看三样：同一 GitHub 仓库、同名目录（哪怕换了源）、目录名的副本变体（-main / - 副本）。
    """

    @staticmethod
    def _root(temp: str) -> tuple[Path, Path, types.SimpleNamespace]:
        root = Path(temp) / "ComfyUI"
        custom_nodes = root / "custom_nodes"
        custom_nodes.mkdir(parents=True)
        (root / "folder_paths.py").write_text("", encoding="utf-8")
        return root, custom_nodes, types.SimpleNamespace(__file__=str(root / "folder_paths.py"))

    @staticmethod
    def _plugin_dir(custom_nodes: Path, name: str, repo: str) -> Path:
        directory = custom_nodes / name
        (directory / ".git").mkdir(parents=True)
        (directory / ".git" / "config").write_text(
            f'[remote "origin"]\n\turl = https://github.com/{repo}.git\n', encoding="utf-8"
        )
        return directory

    def _candidate(self, repo_url: str) -> dict:
        return {
            "id": "owner/ComfyUI-Foo",
            "title": "owner/ComfyUI-Foo",
            "repo_url": repo_url,
            "installable": True,
            "pip": [],
            "apt_dependency": [],
        }

    def test_clean_directory_is_not_blocking(self):
        with tempfile.TemporaryDirectory() as temp:
            _, _, folder_paths = self._root(temp)
            check = install_conflicts(
                folder_paths, self._candidate("https://github.com/owner/ComfyUI-Foo")
            )
            self.assertFalse(check["blocking"])
            self.assertEqual(check["conflicts"], [])
            self.assertEqual(check["dir_name"], "ComfyUI-Foo")

    def test_same_repo_in_other_directory_blocks(self):
        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            self._plugin_dir(custom_nodes, "ComfyUI-Foo-main", "owner/ComfyUI-Foo")
            check = install_conflicts(
                folder_paths, self._candidate("https://github.com/Owner/ComfyUI-Foo")
            )
            self.assertTrue(check["blocking"])
            self.assertEqual([item["directory"] for item in check["conflicts"]], ["ComfyUI-Foo-main"])
            # 缩进里带着仓库名一样算：origin 大小写不同也是同一个仓库
            self.assertEqual(check["conflicts"][0]["kind"], "同一仓库")
            self.assertFalse(check["conflicts"][0]["replaces_dir"])

    def test_same_name_from_other_repo_blocks_and_marks_replacement(self):
        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            self._plugin_dir(custom_nodes, "ComfyUI-Foo", "someone/Other-Foo")
            check = install_conflicts(
                folder_paths, self._candidate("https://github.com/owner/ComfyUI-Foo")
            )
            self.assertTrue(check["blocking"])
            self.assertEqual(check["conflicts"][0]["kind"], "同名目录")
            self.assertTrue(check["conflicts"][0]["replaces_dir"])

    def test_disabled_copy_also_blocks(self):
        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            self._plugin_dir(custom_nodes, "ComfyUI-Foo.disabled", "owner/ComfyUI-Foo")
            check = install_conflicts(
                folder_paths, self._candidate("https://github.com/owner/ComfyUI-Foo")
            )
            self.assertTrue(check["blocking"])
            self.assertTrue(check["conflicts"][0]["disabled"])

    def test_install_without_overwrite_is_refused_and_touches_nothing(self):
        from unittest import mock

        import node_installer

        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            self._plugin_dir(custom_nodes, "ComfyUI-Foo", "owner/ComfyUI-Foo")
            with mock.patch.object(node_installer, "_run") as run:
                with self.assertRaises(InstallError) as caught:
                    install_plugin(
                        folder_paths,
                        self._candidate("https://github.com/owner/ComfyUI-Foo"),
                        False,
                        None,
                    )
            self.assertEqual(caught.exception.stage, "resolve")
            self.assertIn("重复安装已阻止", str(caught.exception))
            # 一个 git 命令都没跑：既没克隆也没 pull，目录保持原样
            run.assert_not_called()
            self.assertEqual(sorted(item.name for item in custom_nodes.iterdir()), ["ComfyUI-Foo"])

    def test_overwrite_same_repo_updates_in_place(self):
        from unittest import mock

        import node_installer

        calls = []

        def fake_run(command, cwd, env, timeout=900, allow_failure=False, on_line=None):
            calls.append(list(command))
            return ""

        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            directory = self._plugin_dir(custom_nodes, "ComfyUI-Foo", "owner/ComfyUI-Foo")
            (directory / "__init__.py").write_text("NODE_CLASS_MAPPINGS = {}\n", encoding="utf-8")
            with mock.patch.object(node_installer, "_run", side_effect=fake_run):
                result = install_plugin(
                    folder_paths,
                    self._candidate("https://github.com/owner/ComfyUI-Foo"),
                    False,
                    None,
                    overwrite=True,
                )
            self.assertEqual(result["action"], "updated")
            self.assertEqual(Path(result["path"]), directory)
            self.assertEqual(result["replaced_from"], "")
            self.assertEqual(result["duplicate_left"], 0)
            self.assertTrue(any("pull" in command for command in calls), calls)
            self.assertFalse(any("clone" in command for command in calls), calls)

    def test_overwrite_same_name_other_repo_backs_up_old_directory(self):
        from unittest import mock

        import node_installer

        def fake_run(command, cwd, env, timeout=900, allow_failure=False, on_line=None):
            if "clone" in command:
                target = Path(command[-1])
                (target / ".git").mkdir(parents=True, exist_ok=True)
                (target / ".git" / "config").write_text("", encoding="utf-8")
                (target / "__init__.py").write_text("NODE_CLASS_MAPPINGS = {}\n", encoding="utf-8")
            return ""

        with tempfile.TemporaryDirectory() as temp:
            _, custom_nodes, folder_paths = self._root(temp)
            old = self._plugin_dir(custom_nodes, "ComfyUI-Foo", "someone/Other-Foo")
            (old / "old_marker.txt").write_text("keep me", encoding="utf-8")
            with mock.patch.object(node_installer, "_run", side_effect=fake_run):
                result = install_plugin(
                    folder_paths,
                    self._candidate("https://github.com/owner/ComfyUI-Foo"),
                    False,
                    None,
                    overwrite=True,
                )
            names = sorted(item.name for item in custom_nodes.iterdir())
            self.assertEqual(result["dir_name"], "ComfyUI-Foo")
            self.assertTrue(result["replaced_from"].startswith("ComfyUI-Foo.replaced-"), result)
            self.assertTrue(result["replaced_from"].endswith(".disabled"))
            self.assertIn(result["replaced_from"], names)
            # 旧目录只是改名备份（不再被 ComfyUI 加载），内容留着；新目录是本次仓库的代码
            backup = custom_nodes / result["replaced_from"]
            self.assertEqual((backup / "old_marker.txt").read_text(encoding="utf-8"), "keep me")
            self.assertTrue((custom_nodes / "ComfyUI-Foo" / "__init__.py").is_file())
            self.assertEqual(result["duplicate_left"], 0)


class UpdateRollbackTests(unittest.TestCase):
    """覆盖安装同一仓库时，pull 成功但后续失败，必须把 Git 提交退回去。"""

    GIT = shutil.which("git")
    IDENT = ["-c", "user.email=t@t", "-c", "user.name=t"]
    REPO_URL = "https://github.com/owner/ComfyUI-Foo.git"

    @classmethod
    def _git(cls, cwd: Path, *args: str) -> str:
        return subprocess.check_output(
            [cls.GIT or "git", *args], cwd=cwd, text=True, encoding="utf-8", errors="replace"
        ).strip()

    @classmethod
    def _fixture(cls, temp: str) -> tuple[Path, types.SimpleNamespace, str]:
        root = Path(temp) / "ComfyUI"
        custom_nodes = root / "custom_nodes"
        custom_nodes.mkdir(parents=True)
        (root / "folder_paths.py").write_text("", encoding="utf-8")
        folder_paths = types.SimpleNamespace(__file__=str(root / "folder_paths.py"))

        remote = Path(temp) / "remote.git"
        remote.mkdir()
        cls._git(remote, "init", "-q", "--bare", "-b", "main")
        seed = Path(temp) / "seed"
        seed.mkdir()
        cls._git(seed, "init", "-q", "-b", "main")
        (seed / "readme.txt").write_text("v1\n", encoding="utf-8")
        (seed / "notes.txt").write_text("upstream\n", encoding="utf-8")
        cls._git(seed, *cls.IDENT, "add", "-A")
        cls._git(seed, *cls.IDENT, "commit", "-qm", "v1")
        cls._git(seed, "remote", "add", "origin", str(remote))
        cls._git(seed, "push", "-q", "-u", "origin", "main")

        local = custom_nodes / "ComfyUI-Foo"
        cls._git(custom_nodes, "clone", "-q", str(remote), str(local))
        old_head = cls._git(local, "rev-parse", "HEAD")
        # 上游只改 readme.txt，本地改 notes.txt：pull 能成功，且本地改动不会冲突。
        (seed / "readme.txt").write_text("v2\n", encoding="utf-8")
        cls._git(seed, *cls.IDENT, "commit", "-qam", "v2")
        cls._git(seed, "push", "-q")
        (local / "notes.txt").write_text("local\n", encoding="utf-8")
        return local, folder_paths, old_head

    def _candidate(self) -> dict:
        return {
            "id": "owner/ComfyUI-Foo",
            "title": "owner/ComfyUI-Foo",
            "repo_url": self.REPO_URL,
            "installable": True,
            "pip": [],
            "apt_dependency": None,
        }

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_failed_init_rolls_back_pull_and_keeps_local_changes(self):
        from unittest import mock

        import node_installer

        with tempfile.TemporaryDirectory() as temp:
            local, folder_paths, old_head = self._fixture(temp)
            with mock.patch.object(node_installer, "_git_origin_url", return_value=self.REPO_URL):
                with self.assertRaises(InstallError) as caught:
                    install_plugin(folder_paths, self._candidate(), False, None, overwrite=True)
            self.assertEqual(caught.exception.stage, "init", str(caught.exception))
            self.assertEqual(self._git(local, "rev-parse", "HEAD"), old_head)
            self.assertEqual((local / "readme.txt").read_text(encoding="utf-8"), "v1\n")
            self.assertEqual((local / "notes.txt").read_text(encoding="utf-8"), "local\n")
            self.assertIn("notes.txt", self._git(local, "status", "--porcelain"))
            self.assertIn("已将 Git 回退到", str(caught.exception))
            self.assertIn("本地未提交改动保留", str(caught.exception))

    @unittest.skipUnless(GIT, "需要本机 git")
    def test_failed_rollback_is_reported_honestly(self):
        from unittest import mock

        import node_installer

        real_run = node_installer._run

        def fake_run(command, cwd, env, timeout=900, allow_failure=False, on_line=None):
            if "reset" in command and "--keep" in command:
                return "error: simulated rollback failure"
            return real_run(command, cwd, env, timeout=timeout, allow_failure=allow_failure, on_line=on_line)

        with tempfile.TemporaryDirectory() as temp:
            local, folder_paths, old_head = self._fixture(temp)
            with mock.patch.object(node_installer, "_git_origin_url", return_value=self.REPO_URL), mock.patch.object(
                node_installer, "_run", side_effect=fake_run
            ):
                with self.assertRaises(InstallError) as caught:
                    install_plugin(folder_paths, self._candidate(), False, None, overwrite=True)
            self.assertIn("自动回退失败", str(caught.exception))
            self.assertNotEqual(self._git(local, "rev-parse", "HEAD"), old_head)

    def test_rollback_never_destroys_uncommitted_changes(self):
        import node_installer

        source = Path(node_installer.__file__).read_text(encoding="utf-8")
        body = source[source.index("def _rollback_failed_update(") : source.index("def install_plugin(")]
        self.assertIn('"reset", "--keep"', body)
        self.assertNotIn('"--hard"', body)


class MirrorAndRescueInstallTests(unittest.TestCase):
    """镜像克隆与救援模式的命令序列：不联网，拦截 _run 后核对真实执行了什么。"""

    def _fake_folder_paths(self, root: Path):
        (root / "custom_nodes").mkdir(parents=True, exist_ok=True)
        (root / "folder_paths.py").write_text("", encoding="utf-8")
        return types.SimpleNamespace(__file__=str(root / "folder_paths.py"), models_dir=str(root / "models"))

    def _install(self, **kwargs):
        from unittest import mock

        import node_installer

        calls = []
        repo_url = kwargs.get("repo_url", "https://github.com/a/b")
        fail_on = kwargs.get("fail_on", "")
        skip_init = kwargs.get("skip_init", False)

        def fake_run(command, cwd, env, timeout=900, allow_failure=False, on_line=None):
            calls.append(list(command))
            if fail_on and fail_on in command:
                raise RuntimeError("fatal: repository not found")
            # 模拟 git clone 建出目标目录（后续步骤要读 requirements / .git/config / __init__.py）
            if "clone" in command:
                target = Path(command[-1])
                (target / ".git").mkdir(parents=True, exist_ok=True)
                (target / ".git" / "config").write_text("", encoding="utf-8")
                if not skip_init:
                    (target / "__init__.py").write_text("NODE_CLASS_MAPPINGS = {}\n", encoding="utf-8")
            return ""

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ComfyUI"
            folder_paths = self._fake_folder_paths(root)
            with mock.patch.object(node_installer, "_run", side_effect=fake_run):
                result = install_plugin(
                    folder_paths,
                    {
                        "id": "a/b",
                        "title": "a/b",
                        "repo_url": repo_url,
                        "installable": True,
                        "pip": [],
                        "apt_dependency": [],
                    },
                    kwargs.get("install_dependencies", False),
                    None,
                    mirror=kwargs.get("mirror", ""),
                    rescue=kwargs.get("rescue", False),
                )
            return result, calls, Path(result["path"])

    def test_mirror_is_used_for_clone_then_origin_points_back_to_github(self):
        result, calls, path = self._install(mirror="ghfast")
        clone = next(command for command in calls if "clone" in command)
        self.assertEqual(clone[-2], "https://ghfast.top/https://github.com/a/b")
        # 镜像可能把 404 变成 401：必须禁用凭证助手，否则任务会卡在 5%
        self.assertIn("credential.helper=", clone)
        reset = [command for command in calls if len(command) > 4 and command[1:4] == ["remote", "set-url", "origin"]]
        self.assertEqual(len(reset), 1, calls)
        self.assertEqual(reset[0][4], "https://github.com/a/b")
        self.assertEqual(result["mirror"], "ghfast")
        self.assertFalse(result["rescue"])
        self.assertEqual(path.name, "b")

    def test_rescue_mode_skips_dependencies_and_disables_package(self):
        result, calls, path = self._install(mirror="github", rescue=True, install_dependencies=True)
        self.assertTrue(result["rescue"])
        self.assertTrue(result["disabled"])
        self.assertTrue(result["dependencies_skipped"])
        self.assertEqual(path.name, "b.disabled")
        self.assertFalse(any("pip" in part for command in calls for part in command))
        # 救援模式没有可加载的插件，不应诱导重启
        self.assertFalse(result["restart_required"])

    def test_git_suffix_url_lands_in_directory_without_dot_git(self):
        """用户粘贴 …/repo.git 时，落盘目录必须是 repo —— 带点号的目录 ComfyUI 加载不了。"""
        result, calls, path = self._install(repo_url="https://github.com/a/b.git")
        self.assertEqual(path.name, "b")
        self.assertEqual(result["dir_name"], "b")
        self.assertEqual(result["stage"], "init")
        self.assertGreaterEqual(result["duration"], 0)

    def test_clone_failure_is_attributed_to_clone_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            from unittest import mock

            import node_installer

            root = Path(temp) / "ComfyUI"
            folder_paths = self._fake_folder_paths(root)

            def fake_run(command, cwd, env, timeout=900, allow_failure=False, on_line=None):
                raise RuntimeError("fatal: repository 'https://github.com/a/b' not found")

            with mock.patch.object(node_installer, "_run", side_effect=fake_run):
                with self.assertRaises(InstallError) as caught:
                    install_plugin(
                        folder_paths,
                        {
                            "id": "a/b",
                            "title": "a/b",
                            "repo_url": "https://github.com/a/b",
                            "installable": True,
                            "pip": [],
                            "apt_dependency": [],
                        },
                        False,
                        None,
                    )
            self.assertEqual(caught.exception.stage, "clone")
            self.assertEqual(caught.exception.stage_label, "克隆仓库")
            self.assertIn("not found", caught.exception.log_tail)

    def test_repo_without_python_files_fails_at_init_stage(self):
        with self.assertRaises(InstallError) as caught:
            self._install(skip_init=True)
        self.assertEqual(caught.exception.stage, "init")


class RepoDirectoryNameTests(unittest.TestCase):
    """M1：目录名去 `.git`、清洗非法字符、拒绝保留名、修历史遗留目录。"""

    def test_git_suffix_is_stripped_regardless_of_case(self):
        self.assertEqual(repo_dir_name("https://github.com/owner/repo.git"), "repo")
        self.assertEqual(repo_dir_name("https://github.com/owner/repo.GIT"), "repo")
        self.assertEqual(repo_dir_name("https://github.com/owner/repo/"), "repo")

    def test_illegal_characters_are_replaced(self):
        self.assertEqual(repo_dir_name("https://example.com/x/a:b"), "a-b")
        self.assertEqual(repo_dir_name("https://example.com/x/a|b*c"), "a-b-c")

    def test_reserved_names_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            for name in ("models", "custom_nodes", "web"):
                with self.assertRaises(InstallError) as caught:
                    resolve_target_dir(Path(temp), f"https://github.com/owner/{name}")
                self.assertEqual(caught.exception.stage, "resolve")

    def test_target_dir_keeps_custom_nodes_inside_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "custom_nodes"
            root.mkdir()
            target = resolve_target_dir(root, "https://github.com/owner/ComfyUI-Foo.git")
            self.assertEqual(target.name, "ComfyUI-Foo")
            self.assertEqual(target.parent.name, "custom_nodes")

    def test_legacy_dot_git_directory_is_renamed(self):
        with tempfile.TemporaryDirectory() as temp:
            legacy = Path(temp) / "ComfyUI-Foo.git"
            legacy.mkdir()
            (legacy / "__init__.py").write_text("", encoding="utf-8")
            fixed, original = fix_legacy_git_dir(legacy)
            self.assertEqual(original, "ComfyUI-Foo.git")
            self.assertEqual(fixed, Path(temp) / "ComfyUI-Foo")
            self.assertTrue(fixed.is_dir())
            self.assertFalse(legacy.exists())

    def test_legacy_rename_does_not_overwrite_existing_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            legacy = Path(temp) / "a.git"
            legacy.mkdir()
            (Path(temp) / "a").mkdir()
            fixed, original = fix_legacy_git_dir(legacy)
            self.assertEqual((fixed, original), (legacy, ""))
            self.assertTrue(legacy.exists())


class ActivationTargetTests(unittest.TestCase):
    """`/findnodes/activate` 只允许加载 custom_nodes 的一级插件目录。"""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.custom_nodes = self.root / "custom_nodes"
        self.custom_nodes.mkdir()
        self.folder_paths = types.SimpleNamespace(__file__=str(self.root / "folder_paths.py"))

    def tearDown(self):
        self._temp.cleanup()

    def _plugin(self, name="Demo-Node", init=True):
        path = self.custom_nodes / name
        path.mkdir()
        if init:
            (path / "__init__.py").write_text("NODE_CLASS_MAPPINGS = {}\n", encoding="utf-8")
        return path

    def test_accepts_plain_package_directory(self):
        path = self._plugin()
        target, reason = resolve_activation_target(self.folder_paths, str(path))
        self.assertEqual(target, path.resolve())
        self.assertEqual(reason, "")

    def test_rejects_disabled_package(self):
        path = self._plugin(name="Demo-Node.disabled")
        target, reason = resolve_activation_target(self.folder_paths, str(path))
        self.assertIsNone(target)
        self.assertIn("禁用", reason)

    def test_rejects_nested_directory(self):
        nested = self._plugin() / "inner"
        nested.mkdir()
        target, reason = resolve_activation_target(self.folder_paths, str(nested))
        self.assertIsNone(target)
        self.assertIn("一级", reason)

    def test_rejects_path_outside_custom_nodes(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        (outside / "__init__.py").write_text("", encoding="utf-8")
        target, reason = resolve_activation_target(self.folder_paths, str(outside))
        self.assertIsNone(target)
        self.assertIn("custom_nodes", reason)

    def test_rejects_sibling_directory_sharing_prefix(self):
        # custom_nodes_backup 这类同前缀目录不能被当成长在 custom_nodes 下
        sibling = self.root / "custom_nodes_backup" / "Demo-Node"
        sibling.mkdir(parents=True)
        (sibling / "__init__.py").write_text("", encoding="utf-8")
        target, reason = resolve_activation_target(self.folder_paths, str(sibling))
        self.assertIsNone(target)
        self.assertIn("custom_nodes", reason)

    def test_rejects_package_without_init(self):
        path = self._plugin(init=False)
        target, reason = resolve_activation_target(self.folder_paths, str(path))
        self.assertIsNone(target)
        self.assertIn("__init__.py", reason)

    def test_rejects_empty_path(self):
        target, reason = resolve_activation_target(self.folder_paths, "  ")
        self.assertIsNone(target)
        self.assertIn("缺少", reason)


if __name__ == "__main__":
    unittest.main()