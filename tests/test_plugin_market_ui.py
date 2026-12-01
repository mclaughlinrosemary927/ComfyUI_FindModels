"""官方插件市场板块的源码护栏：位置、结构、样式与交互约定。

这些断言不跑浏览器，只盯住「改版时最容易失手的地方」——板块被挪走、列被删、同步信号
被换成异步聚合、禁用态被面板通用样式吃掉。
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class MarketBlockUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_block_sits_between_plugin_updater_and_workflow(self):
        pu = self.js.index("<section class=\"fm-block fm-pu\" data-pu>")
        mk = self.js.index("<section class=\"fm-block fm-mk\" data-mk>")
        wf = self.js.index("<section class=\"fm-wf fm-block\" data-wf>")
        self.assertLess(pu, mk, "官方插件市场必须在「插件节点更新」之后")
        self.assertLess(mk, wf, "必须在「工作流识别安装」之前")

    def test_block_indexes_shift_by_one(self):
        market = self.js[self.js.index('data-mk>') :]
        market_head = market[: market.index("</header>")]
        self.assertIn('fm-block-index" aria-hidden="true">3<', market_head, "市场是第 3 块")
        work = self.js[self.js.index("<section class=\"fm-wf fm-block\" data-wf>"):]
        work_head = work[: work.index("</header>")]
        self.assertIn('fm-block-index" aria-hidden="true">4<', work_head, "工作流要让到第 4 块")

    def test_toolbar_matches_the_official_market_row(self):
        section = self.js[self.js.index('data-mk>') :]
        section = section[: section.index("fm-mk-statusbar")]
        for marker in (
            "<span class=\"fm-mk-label\">搜索插件:</span>",
            'placeholder="输入插件名 / 节点名"',
            "data-mk-mirror",
            "fm-mk-pill-dot",
            "屏蔽已安装插件",
            "data-mk-refresh",
        ):
            self.assertIn(marker, section, f"搜索行缺 {marker}")
        # 图2 的「镜像」与板块 2 的「搜索引擎」是同一个偏好，不能各存一份
        self.assertIn("setNodeMirror(", self.js, "切换镜像必须走同一个 nodeMirrorKey")

    def test_data_mode_is_off_by_default(self):
        self.assertIn('<input type="checkbox" data-mk-data-mode>', self.js, "图2 的简介列只有描述，默认不该插仓库地址")
        self.assertIn("dataMode: false,", self.js)

    def test_table_has_three_columns_with_a_sortable_title(self):
        section = self.js[self.js.index('data-mk>') :]
        section = section[: section.index("fm-mk-statusbar")]
        self.assertIn('data-mk-sort="title"', section)
        self.assertIn('data-mk-sort="author"', section)
        self.assertIn(">简介</span>", section)
        self.assertIn("var(--fm-mk-cols)", self.css, "三列必须共用同一个列模板")

    def test_head_leaves_room_for_the_scrollbar(self):
        """表头不让出滚动条那 10px，三列会比数据行整体窄 10px（实测 353/612/908 vs 353/609/902）。"""
        head = self.css[self.css.index(".fm-mk-head {") :]
        head = head[: head.index("}")]
        self.assertIn("padding: 0 20px 0 10px;", head)

    def test_loading_signal_is_a_single_source(self):
        """排序箭头是同步翻的；只用它判断「数据到位」会读到上一轮的顺序。"""
        load = self.js[self.js.index("async function mkLoad("):]
        load = load[: load.index("function mkToggleRow(")]
        self.assertIn('mkShell(panel)?.classList.add("is-loading")', load)
        self.assertIn('mkShell(panel)?.classList.remove("is-loading")', load)

    def test_install_button_needs_a_selection_and_says_how_many(self):
        sync = self.js[self.js.index("function mkSyncChrome("):]
        sync = sync[: sync.index("function mkRenderRows(")]
        self.assertIn("install.disabled = count === 0", sync)
        self.assertIn("安装选中插件（${count}）", sync)

    def test_disabled_market_buttons_are_actually_grey(self):
        # 面板通用 button:disabled 只给 opacity，而这两个按钮的背景是显式色，必须自己写
        self.assertIn("#find-models-panel .fm-mk-primary:disabled", self.css)
        self.assertIn("opacity: 1;", self.css[self.css.index("#find-models-panel .fm-mk-primary:disabled") :][:400])

    def test_statusbar_shows_git_state_with_a_dot(self):
        self.assertIn("Git加载成功（自带Git）", self.js)
        self.assertIn(".fm-mk-git i {", self.css)
        self.assertIn("background: #4caf50;", self.css)

    def test_poll_uses_the_backend_finish_statuses(self):
        """后端 INSTALL_FINISHED_STATUSES 只有 completed / failed。

        写成 done / error 时，装成功的任务永远算「还在跑」：状态栏卡在 100%、
        installs 清不掉，install.disabled = count === 0 || installs.size > 0 恒为 true，
        选中行再多按钮也是死的（浏览器对 disabled 按钮不派发 click）。
        """
        poll = self.js[self.js.index("async function mkPollInstalls("):]
        poll = poll[: poll.index("async function mkInstall(")]
        self.assertIn('job.status === "completed"', poll, "必须认 completed")
        self.assertIn('job.status === "failed"', poll, "必须认 failed")
        self.assertNotIn('job.status === "done"', poll, "后端没有 done 这个终态")
        self.assertNotIn('job.status === "error"', poll, "后端没有 error 这个终态")

    def test_poll_clears_jobs_the_server_forgot(self):
        """任务被 _purge_install_jobs 回收或 ComfyUI 重启后，本地 id 永远等不到终态。"""
        poll = self.js[self.js.index("async function mkPollInstalls("):]
        poll = poll[: poll.index("async function mkInstall(")]
        self.assertIn("const seen = new Set(", poll)
        self.assertIn("!seen.has(String(id))", poll)

    def test_outcome_is_written_after_the_list_refresh(self):
        """mkLoad 收尾会用「插件扫描完成」覆盖状态栏，结论必须排在它后面。"""
        poll = self.js[self.js.index("async function mkPollInstalls("):]
        poll = poll[: poll.index("async function mkInstall(")]
        refresh = poll.index("await mkLoad(panel, { reset: true });")
        self.assertGreater(poll.index("if (outcome) mkSetStatus("), refresh)

    def test_selected_row_uses_the_requested_grey(self):
        """选中行底色锁定 #15181c——用户指着 ComfyUI 原生界面指定的颜色。

        历史上两轮都改过：先是蓝底 #2b3a4d（和灰阶表格冲突），再是 #3a3a3a
       （比面板底还亮，Hover 一加压就和未选中行分不清）。这一版用更暗的
        #15181c，靠左侧强调条与白字保证可识别。
        """
        row = self.css[self.css.index(".fm-mk-row.is-selected {"):]
        row = row[: row.index("}")]
        self.assertIn("background: #15181c;", row)
        self.assertNotIn("2b3a4d", row, "不许回到蓝底")
        self.assertNotIn("#3a3a3a", row, "#3a3a3a 已被用户指掉的旧值")

    def test_market_never_reuses_the_updater_classes(self):
        """两套事件委托混用会把「更新」按钮接到市场行上。"""
        section = self.js[self.js.index('data-mk>') :]
        section = section[: section.index("data-wf>")]
        for cls in ("fm-pu-row", "data-pu-row", "data-pu-update", "data-pu-uninstall"):
            self.assertNotIn(cls, section, f"市场板块不许出现 {cls}")


if __name__ == "__main__":
    unittest.main()
