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

    def test_market_block_keeps_its_numbered_header(self):
        """板块 3 必须与 1 / 2 / 4 同构：序号 3 + 标题「官方插件市场」+ 说明 + 右侧计数。

        1.52.0 把这块的标题头换成了五 tab 条，页面序号就跳成 1、2、4，
        第 3 项等于没有自己的标题；这里锁住「标题头在、tab 条不在」。
        """
        market = self.js[self.js.index('<section class="fm-block fm-mk" data-mk'):]
        market = market[: market.index("</section>")]
        head = market[: market.index("</header>")]
        self.assertIn('class="fm-block-head"', head, "板块 3 必须有与 1/2/4 相同的标题行")
        self.assertIn('fm-block-index" aria-hidden="true">3<', head, "序号必须是 3")
        self.assertIn("<strong>官方插件市场</strong>", head)
        self.assertIn("ComfyUI-Manager 官方索引里的全部插件", head, "说明行不能丢")
        self.assertIn('class="fm-mk-chip" data-mk-chip', head, "计数 chip 在标题行右侧")
        self.assertLess(market.index("fm-block-head"), market.index("fm-mk-shell"), "标题行在面板之前")
        # 工作流仍占第 4 块，序号不能因为板块 3 换结构而整体前移
        work = self.js[self.js.index('<section class="fm-wf fm-block" data-wf>'):]
        work_head = work[: work.index("</header>")]
        self.assertIn('fm-block-index" aria-hidden="true">4<', work_head, "工作流仍是第 4 块")

    def test_market_header_indent_matches_the_other_numbered_blocks(self):
        """面板把 .fm-block 的 padding 归零了，标题行必须自带内边距，否则会贴到描边上。"""
        head = self.css[self.css.index(".fm-mk > .fm-block-head {"):]
        head = head[: head.index("}")]
        self.assertIn("padding: 12px 14px 0 12px;", head)
        self.assertIn(".fm-block-head > .fm-mk-chip", self.css, "chip 要跟 1/2/4 一样右对齐 + 窄栏换行")

    def test_tab_strip_is_gone(self):
        """tab 条与它的跳转逻辑一并删掉：留着既有死代码，又会和标题行重复。"""
        for dead in ("fm-mk-tabs", "data-mk-tab=", "fm-mk-tab is-active"):
            self.assertNotIn(dead, self.js, f"web/find_models.js 里还有 {dead}")
        # 注意 .fm-mk-table 含 "fm-mk-tab" 子串，这里按选择器形态精确匹配
        self.assertNotIn(".fm-mk-tabs", self.css)
        self.assertNotIn("#find-models-panel .fm-mk-tab", self.css)
        self.assertNotIn(".fm-block.is-flash", self.css, "tab 跳转的高亮样式已无使用者")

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
    """模型库「需要提取码 / 提取码失效 / 链接失效」的分流护栏。

    背景：检测链路会带本机保存的提取码去联网校验（1.53.0 起）。带码被拒时后端
    同样标 needs_passcode=True，因此界面必须靠 verified=False 先分辨“码错了”，
    否则会把「码被拒」说成「还没填」。行状态、告警条、检测反馈仍共用同一套判定。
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

        self.assertIn("libNeedsPwdOf", self.js[self.js.index("const pwdHintOf =") :][:400])

    def test_no_bare_reachable_filter_left(self):
        """裸 filter 是这次 bug 的成因，不许再出现。"""
        self.assertNotIn(
            "filter((library) => library.reachable === false)",
            self.js,
            "需要提取码 ≠ 失效：请改用 libFailedOf",
        )

    def test_passcode_state_has_one_source_of_truth(self):
        """前端只认 verified：码被拒 → invalid，其余 → set，不允许再看 invalid 字段。"""
        state = self.js[self.js.index("const pwdStateOf =") :][:900]
        self.assertIn('typeof item.verified === "boolean"', state)
        self.assertIn('verified === false ? "invalid" : "set"', state)
        self.assertNotIn("item.invalid", self.js)

    def test_rejected_passcode_wins_over_missing(self):
        """pwdHintOf 必须先判 invalid：码被拒时后端同样标 needs_passcode。"""
        hint = self.js[self.js.index("const pwdHintOf =") :]
        hint = hint[: hint.index("const renderQuarkLibraries =")]
        self.assertLess(hint.index('state.kind === "invalid"'), hint.index("libNeedsPwdOf"))

    def test_check_line_reports_verified_and_rejected(self):
        """结论行要能说清“校验通过 / 被拒 / 这次没校验成功”三种结果。"""
        check_line = self.js[self.js.index("const renderLibraryCheckLine =") :]
        check_line = check_line[: check_line.index("const quarkPwd =")]
        self.assertIn("pwdRejected", check_line)
        self.assertIn("pwdUnverified", check_line)
        self.assertIn("pwdVerified", check_line)
        self.assertIn("已联网校验通过", check_line)
        self.assertIn("没能确认校验结果", check_line)
        self.assertNotIn("未联网校验", check_line, "校验已经联网，不能再写“未联网”")

    def test_row_shows_verified_state(self):
        self.assertIn('"提取码已验证"', self.js)
        self.assertIn("启动检测时已联网校验", self.js)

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
