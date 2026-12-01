import json
import os
import tempfile
import unittest
from pathlib import Path

import plugin_market


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def make_user(tmp: str, entries, node_map=None, name: str = "111_custom-node-list.json") -> Path:
    user = Path(tmp) / "user"
    cache = user / "__manager" / "cache"
    write(cache / name, json.dumps({"custom_nodes": entries}, ensure_ascii=False))
    if node_map is not None:
        write(cache / "222_extension-node-map.json", json.dumps(node_map, ensure_ascii=False))
    return user


ENTRIES = [
    {
        "title": "🦄 MurMur",
        "author": "vladgohn",
        "description": "Tiny ComfyUI styling utility for fast node and group coloring",
        "reference": "https://github.com/vladgohn/comfyui-murmur",
    },
    {
        "title": "Audio General",
        "author": "niknah",
        "description": "General audio nodes. Mix, Bass/Treble, Concatenate",
        "reference": "https://github.com/niknah/audio-general-comfyui",
    },
    {
        "title": "Gist Only Nodes",
        "author": "someone",
        "description": "单文件节点，只能手动复制",
        "reference": "https://gist.github.com/someone/abcdef",
    },
]


class MarketRepoKeyTests(unittest.TestCase):
    def test_normalises_github_and_gist_urls(self):
        self.assertEqual(plugin_market.repo_key("https://github.com/A/B.git"), "a/b")
        self.assertEqual(plugin_market.repo_key("https://github.com/A/B/"), "a/b")
        self.assertEqual(plugin_market.repo_key("https://gh-proxy.com/https://github.com/A/B/"), "a/b")
        self.assertEqual(plugin_market.repo_key(""), "")


class MarketIndexTests(unittest.TestCase):
    def test_missing_cache_tells_the_user_how_to_build_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = plugin_market.plugin_market(Path(tmp) / "user", [])
            self.assertEqual(state["items"], [])
            self.assertEqual(state["all"], 0)
            self.assertIn("Manager", state["message"], "空索引要给得出「去刷新插件列表」的指引")

    def test_parses_title_author_description_and_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES)
            state = plugin_market.plugin_market(user, [], limit=10)
            self.assertEqual(state["all"], 3)
            # 排序按 title.lower() 走：'a' < emoji 的码点，所以 Audio General 在前
            self.assertEqual([row["title"] for row in state["items"]], ["Audio General", "Gist Only Nodes", "🦄 MurMur"])
            first = state["items"][0]
            self.assertEqual(first["author"], "niknah")
            self.assertEqual(first["repo"], "niknah/audio-general-comfyui")
            self.assertTrue(first["installable"])
            murmur = state["items"][2]
            self.assertEqual(murmur["title"], "🦄 MurMur", "emoji 是标题的一部分，不能被清掉")
            self.assertEqual(murmur["repo"], "vladgohn/comfyui-murmur")

    def test_gist_reference_is_listed_but_not_installable(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES)
            rows = plugin_market.plugin_market(user, [], limit=10)["items"]
            gist = next(row for row in rows if row["title"] == "Gist Only Nodes")
            self.assertFalse(gist["installable"], "gist 不是 GitHub 仓库，界面不能给「安装」")

    def test_description_is_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            long_text = "x" * 500
            user = make_user(tmp, [{"title": "Long", "author": "a", "description": long_text, "reference": "https://github.com/a/long"}])
            row = plugin_market.plugin_market(user, [], limit=5)["items"][0]
            self.assertEqual(len(row["description"]), plugin_market.DESCRIPTION_LIMIT)

    def test_newest_cache_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES, name="111_custom-node-list.json")
            cache = user / "__manager" / "cache"
            newer = write(
                cache / "999_custom-node-list.json",
                json.dumps({"custom_nodes": [{"title": "Only New", "author": "n", "reference": "https://github.com/n/new"}]}),
            )
            os.utime(cache / "111_custom-node-list.json", (1000, 1000))
            os.utime(newer, (2000, 2000))
            state = plugin_market.plugin_market(user, [], limit=5)
            self.assertEqual([row["title"] for row in state["items"]], ["Only New"], "哈希前缀会变，只能按 mtime 挑最新")
            self.assertEqual(state["source"], "999_custom-node-list.json")


class MarketSearchTests(unittest.TestCase):
    def test_keyword_hits_title_author_and_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES)
            self.assertEqual(plugin_market.plugin_market(user, [], keyword="murmur")["total"], 1)
            self.assertEqual(plugin_market.plugin_market(user, [], keyword="niknah")["total"], 1)
            self.assertEqual(plugin_market.plugin_market(user, [], keyword="bass/treble")["total"], 1)

    def test_node_search_uses_extension_node_map(self):
        node_map = {
            "https://github.com/niknah/audio-general-comfyui": [
                ["AudioBassTreble", "AudioConcat", "AudioMix"],
                {"title_aux": "Audio General"},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES, node_map=node_map)
            on = plugin_market.plugin_market(user, [], keyword="AudioBassTreble", node_search=True)
            off = plugin_market.plugin_market(user, [], keyword="AudioBassTreble", node_search=False)
            self.assertEqual([row["title"] for row in on["items"]], ["Audio General"], "节点类名要能反查到所属插件")
            self.assertEqual(off["total"], 0, "关掉开关就不该按节点名命中")

    def test_node_names_are_capped_but_count_is_real(self):
        node_map = {
            "https://github.com/niknah/audio-general-comfyui": [
                [f"Node{i}" for i in range(40)],
                {},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES, node_map=node_map)
            rows = plugin_market.plugin_market(user, [], limit=10)["items"]
            row = next(item for item in rows if item["title"] == "Audio General")
            self.assertEqual(len(row["nodes"]), plugin_market.NODE_LIMIT)
            self.assertEqual(row["node_count"], 40, "截断的是列表，计数必须是真实总数")

    def test_hide_installed_drops_repo_and_directory_matches(self):
        installed = [
            {"name": "audio-general-comfyui", "directory": "audio-general-comfyui", "repo": "niknah/audio-general-comfyui"},
            {"name": "murmur", "directory": "murmur.disabled", "repo": "vladgohn/comfyui-murmur"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, ENTRIES)
            all_rows = plugin_market.plugin_market(user, installed, limit=10)
            kept = plugin_market.plugin_market(user, installed, hide_installed=True, limit=10)
            self.assertEqual(all_rows["total"], 3)
            self.assertEqual(kept["total"], 1, "已安装（含 .disabled）都要被屏蔽")
            self.assertEqual(kept["items"][0]["title"], "Gist Only Nodes")
            self.assertTrue(all_rows["items"][0]["installed"])


class MarketPagingTests(unittest.TestCase):
    def _entries(self, count: int):
        return [
            {"title": f"Plugin {index:03d}", "author": "a", "description": "d", "reference": f"https://github.com/a/p{index}"}
            for index in range(count)
        ]

    def test_paging_walks_window_and_has_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, self._entries(25))
            first = plugin_market.plugin_market(user, [], offset=0, limit=10)
            second = plugin_market.plugin_market(user, [], offset=10, limit=10)
            last = plugin_market.plugin_market(user, [], offset=20, limit=10)
            self.assertEqual(first["total"], 25)
            self.assertTrue(first["has_more"])
            self.assertEqual(len(first["items"]) + len(second["items"]) + len(last["items"]), 25)
            self.assertFalse(last["has_more"])
            self.assertEqual(second["offset"], 10)

    def test_offset_past_the_end_returns_empty_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, self._entries(3))
            state = plugin_market.plugin_market(user, [], offset=99, limit=10)
            self.assertEqual(state["items"], [])
            self.assertEqual(state["offset"], 3, "越界要夹到总数，不能返回负窗口")
            self.assertFalse(state["has_more"])

    def test_limit_is_clamped(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, self._entries(5))
            self.assertEqual(plugin_market.plugin_market(user, [], limit=0)["limit"], 1)
            self.assertEqual(plugin_market.plugin_market(user, [], limit=10**6)["limit"], plugin_market.PAGE_LIMIT)

    def test_sort_desc_puts_the_last_title_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, self._entries(5))
            asc = plugin_market.plugin_market(user, [], order="asc", limit=1)["items"][0]["title"]
            desc = plugin_market.plugin_market(user, [], order="desc", limit=1)["items"][0]["title"]
            self.assertEqual(asc, "Plugin 000")
            self.assertEqual(desc, "Plugin 004")

    def test_sort_by_author_keeps_empty_author_last(self):
        entries = [
            {"title": "B", "author": "zzz", "reference": "https://github.com/a/b"},
            {"title": "A", "author": "", "reference": "https://github.com/a/a"},
            {"title": "C", "author": "aaa", "reference": "https://github.com/a/c"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            user = make_user(tmp, entries)
            rows = plugin_market.plugin_market(user, [], sort="author", limit=10)["items"]
            self.assertEqual([row["author"] for row in rows], ["aaa", "zzz", ""], "空作者排最后，不能顶到第一位")


if __name__ == "__main__":
    unittest.main()
