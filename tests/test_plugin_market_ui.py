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
        mk = self.js.index("<section class=\"fm-block fm-mk\"")
        wf = self.js.index("<section class=\"fm-wf fm-block\" data-wf>")
        self.assertLess(pu, mk, "官方插件市场必须在「插件节点更新」之后")
        self.assertLess(mk, wf, "必须在「工作流识别安装」之前")

    def test_market_is_headless_and_opens_with_the_tab_strip(self):
        """市场板块按参考图去掉了「3 官方插件市场」标题头，直接以 tab 条开场。

        标题头留着会和大 tab 条重复：参考图里这块的顶部只有一排 tab。
        """
        market = self.js[self.js.index("<section class=\"fm-block fm-mk\" data-mk"):]
        market = market[: market.index("</section>")]
        self.assertNotIn("fm-block-head", market, "市场板块不该再有自己的标题头")
        self.assertIn('<div class="fm-mk-tabs" role="tablist"', market)
        self.assertLess(market.index("fm-mk-tabs"), market.index("fm-mk-toolbar"), "tab 条必须在搜索行之前")
        # 工作流仍占第 4 块，序号不能因为市场去头而整体前移
        work = self.js[self.js.index("<section class=\"fm-wf fm-block\" data-wf>"):]
        work_head = work[: work.index("</header>")]
        self.assertIn('fm-block-index" aria-hidden="true">4<', work_head, "工作流仍是第 4 块")

    def test_tab_strip_reproduces_the_reference_five_tabs(self):
        market = self.js[self.js.index("fm-mk-tabs"):]
        market = market[: market.index("fm-mk-toolbar")]
        order = [
            market.index(">ComfyUI更新<"),
            market.index(">插件节点更新<"),
            market.index(">官方插件市场<"),
            market.index(">TE插件市场<"),
            market.index(">工作流识别安装<"),
        ]
        self.assertEqual(order, sorted(order), "五个 tab 的顺序必须与参考图一致")
        self.assertIn('class="fm-mk-tab is-active"', market, "当前板块必须有选中态")
        self.assertEqual(market.count("data-mk-tab="), 5, "只能有五个 tab")

    def test_toolbar_matches_the_official_market_row(self):
        section = self.js[self.js.index('<section class="fm-block fm-mk"') :]
        section = section[: section.index("fm-mk-statusbar")]
        for marker in (
            "<span class=\"fm-mk-label\">搜索插件:</span>",
            'placeholder="输入插件名 / 节点名"',
            "data-mk-mirror",
            "fm-mk-pill-icon",
            "屏蔽已安装插件",
            "data-mk-refresh",
        ):
            self.assertIn(marker, section, f"搜索行缺 {marker}")
        # 图2 的「镜像」与板块 2 的「搜索引擎」是同一个偏好，不能各存一份
        self.assertIn("setNodeMirror(", self.js, "切换镜像必须走同一个 nodeMirrorKey")

    def test_data_mode_pill_is_cyan_and_the_screen_toggle_is_plain(self):
        """参考图里两个开关不是一套样式：数据模式是青色描边胶囊，屏蔽已安装是裸勾选框。"""
        self.assertIn('class="fm-mk-pill"', self.js)
        self.assertIn('class="fm-mk-toggle"', self.js)
        pill = self.css[self.css.index(".fm-mk-pill {"):]
        pill = pill[: pill.index("}")]
        self.assertIn("background: var(--fm-mk-cyan-bg);", pill)
        self.assertIn("border: 1px solid var(--fm-mk-cyan-edge);", pill)
        self.assertIn("color: var(--fm-mk-cyan);", pill)
        toggle = self.css[self.css.index(".fm-mk-toggle {"):]
        toggle = toggle[: toggle.index("}")]
        self.assertNotIn("border: 1px solid", toggle, "屏蔽已安装插件没有外框")

    def test_data_mode_is_off_by_default(self):
        self.assertIn('<input type="checkbox" data-mk-data-mode>', self.js, "图2 的简介列只有描述，默认不该插仓库地址")
        self.assertIn("dataMode: false,", self.js)

    def test_table_has_three_columns_with_a_sortable_title(self):
        section = self.js[self.js.index('<section class="fm-block fm-mk"') :]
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

    def test_palette_is_the_one_measured_from_the_reference(self):
        """这套值是从参考截图逐像素取的众数色，别再凭印象调。

        历史教训：1.50.x 用的是中性灰 #202020/#2b2b2b/#3a3a3a，比参考亮一整档，
        所以对着截图永远「颜色不对」。
        """
        shell = self.css[self.css.index(".fm-mk {"):]
        shell = shell[: shell.index("}")]
        for token in (
            "--fm-mk-bg: #0b0d12;",
            "--fm-mk-row: #10141c;",
            "--fm-mk-line: #1d2330;",
            "--fm-mk-head: #1c222e;",
            "--fm-mk-field: #1a1f29;",
            "--fm-mk-edge: #252b38;",
            "--fm-mk-text: #e7eaf0;",
            "--fm-mk-dim: #8a93a6;",
            "--fm-mk-accent: #7c5cff;",
            "--fm-mk-cyan: #4cc3f7;",
        ):
            self.assertIn(token, shell, f"调色板缺 {token}")

    def test_rows_have_no_zebra_stripes(self):
        """参考图整片 #10141c，只靠 1px 分隔；斑马纹会让它变成另一个界面。"""
        self.assertNotIn(".fm-mk-row:nth-child(even)", self.css)
        row = self.css[self.css.index(".fm-mk-row {"):]
        row = row[: row.index("}")]
        self.assertIn("border-bottom: 1px solid var(--fm-mk-line);", row)

    def test_selected_row_uses_the_market_accent(self):
        """选中态必须在新底色上看得见：行底 #10141c，选中用分隔色 #1d2330 + 紫条。

        #15181c 是上一版的中性灰，压在 #10141c 上几乎不可分辨，已随改色一并废弃。
        """
        row = self.css[self.css.index(".fm-mk-row.is-selected {"):]
        row = row[: row.index("}")]
        self.assertIn("background: #1d2330;", row)
        self.assertIn("var(--fm-mk-accent)", row)
        self.assertNotIn("15181c", row, "#15181c 在 #10141c 行底上等于没选中")
        self.assertNotIn("2b3a4d", row, "不许回到蓝底")

    def test_market_never_reuses_the_updater_classes(self):
        """两套事件委托混用会把「更新」按钮接到市场行上。"""
        section = self.js[self.js.index('<section class="fm-block fm-mk"') :]
        section = section[: section.index("data-wf>")]
        for cls in ("fm-pu-row", "data-pu-row", "data-pu-update", "data-pu-uninstall"):
            self.assertNotIn(cls, section, f"市场板块不许出现 {cls}")


class QuarkLibraryVerdictUiTests(unittest.TestCase):
    """模型库「需要提取码」与「链接失效」的分流护栏。

    背景：检测链路固定发空 passcode（提取码不出本机），所以带码的分享必然
    reachable=False。行状态早就用 needPwd 排除了它，但告警条与检测反馈各写了
    一份 `library.reachable === false` 的 filter，于是出现「行上绿字『提取码已存』、
    下面红色『1 个链接不可访问』」的自相矛盾界面。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_single_verdict_helpers_exist(self):
        self.assertIn("const libNeedsPwdOf = (library) =>", self.js)
        self.assertIn("const libFailedOf = (library) =>", self.js)

    def test_all_three_places_share_the_helper(self):
        """行状态、告警条、检测反馈必须共用 libFailedOf。"""
        check_line = self.js[self.js.index("const renderLibraryCheckLine =") :]
        check_line = check_line[: check_line.index("const quarkPwd =")]
        self.assertIn("libraries.filter(libFailedOf)", check_line)

        feedback = self.js[self.js.index('[data-action="check-quark-libraries"]') :]
        feedback = feedback[: feedback.index("[data-action=\"reset-quark-libraries\"]")]
        self.assertIn("libraries.filter(libFailedOf)", feedback)

        self.assertIn("const failed = library.reachable === false && !needPwd;", self.js)
        self.assertIn("libNeedsPwdOf", self.js[self.js.index("const pwdHintOf =") :][:400])

    def test_no_bare_reachable_filter_left(self):
        """裸 filter 是这次 bug 的成因，不许再出现。"""
        self.assertNotIn(
            "filter((library) => library.reachable === false)",
            self.js,
            "需要提取码 ≠ 失效：请改用 libFailedOf",
        )

    def test_saved_passcode_is_not_reported_as_dead_link(self):
        """已存码的行必须走「已保存、未联网校验」这条文案。"""
        check_line = self.js[self.js.index("const renderLibraryCheckLine =") :]
        check_line = check_line[: check_line.index("const quarkPwd =")]
        self.assertIn("pwdSaved", check_line)
        self.assertIn("未联网校验", check_line)
        self.assertIn("填一次即可", check_line)

    def test_add_link_fields_ignore_browser_autofill(self):
        """备注名框缺 autocomplete 时 Chrome 会把历史输入（实测是下载目录路径）填回来。"""
        add_block = self.js[self.js.index('class="fm-quark-lib-add"') :]
        add_block = add_block[: add_block.index("</div>", add_block.index("data-quark-lib-name"))]
        self.assertIn('data-quark-lib-url', add_block)
        self.assertEqual(add_block.count('autocomplete="off"'), 2, "两个输入框都要关掉自动填充")

    def test_feedback_has_warn_style(self):
        """setLibFeedback("warn") 用到的新色调必须有样式，否则话题落到灰底默认值。"""
        self.assertIn(".fm-quark-lib-feedback.warn", self.css)


if __name__ == "__main__":
    unittest.main()
