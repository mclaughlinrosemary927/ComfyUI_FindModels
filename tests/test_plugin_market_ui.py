"""官方插件市场板块的源码护栏：位置、结构、样式与交互约定。

这些断言不跑浏览器，只盯住「改版时最容易失手的地方」——板块被挪走、列被删、同步信号
被换成异步聚合、禁用态被面板通用样式吃掉。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class MarketBlockUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_block_sits_between_plugin_updater_and_workflow(self):
        pu = self.js.index('<section class="fm-block fm-pu"')
        mk = self.js.index('<section class="fm-block fm-mk"')
        wf = self.js.index('<section class="fm-wf fm-block"')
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
        work = self.js[self.js.index('<section class="fm-wf fm-block"'):]
        work_head = work[: work.index("</header>")]
        self.assertIn('fm-block-index" aria-hidden="true">4<', work_head, "工作流仍是第 4 块")

    def test_market_header_indent_matches_the_other_numbered_blocks(self):
        """面板把 .fm-block 的 padding 归零了，标题行必须自带内边距，否则会贴到描边上。"""
        head = self.css[self.css.index(".fm-mk > .fm-block-head {"):]
        head = head[: head.index("}")]
        self.assertIn("padding: 12px 14px 0 12px;", head)
        self.assertIn(".fm-block-aside > .fm-mk-chip", self.css, "chip 要跟 1/2/4 一样右对齐 + 窄栏换行")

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
        section = section[: section.index("data-wf")]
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


class QuarkLibraryCollapseUiTests(unittest.TestCase):
    """「模型库链接」折叠：标题行是开关，收起只藏内容本体。"""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")
        start = cls.js.index('<section class="fm-quark-libs" data-quark-libs>')
        cls.block = cls.js[start : cls.js.index("</section>", start)]

    def test_head_is_a_real_toggle_button(self):
        self.assertIn('data-quark-libs-toggle', self.block)
        self.assertIn('aria-expanded="true"', self.block, "默认展开")
        self.assertIn('aria-controls="fm-quark-libs-body"', self.block)
        self.assertIn('type="button"', self.block, "不能当提交按钮用")
        self.assertLess(
            self.block.index("data-quark-libs-toggle"),
            self.block.index("data-quark-libs-body"),
            "开关必须在内容之前",
        )

    def test_body_wraps_every_list_control(self):
        body = self.block[self.block.index('data-quark-libs-body') :]
        for marker in (
            'data-quark-libraries',
            'data-quark-lib-check',
            'class="fm-quark-lib-add"',
            'data-action="add-quark-library"',
            'data-action="check-quark-libraries"',
            'data-quark-lib-feedback',
        ):
            self.assertIn(marker, body, f"{marker} 必须落在可收起的包裹层里")

    def test_collapsing_hides_only_the_body(self):
        self.assertIn(".fm-quark-libs.is-collapsed .fm-quark-libs-body { display: none; }", self.css)
        self.assertNotIn(".fm-quark-libs.is-collapsed .fm-quark-libs-head { display: none", self.css)
        # 收起后标题与数量胶囊仍是入口，所以必须有可点的整行开关
        self.assertIn(".fm-quark-libs-head {", self.css)
        self.assertIn("cursor: pointer", self.css[self.css.index(".fm-quark-libs-head {") :][:400])

    def test_chevron_flips_and_title_shrinks_on_narrow_width(self):
        self.assertIn(".fm-quark-libs.is-collapsed .fm-quark-libs-chevron", self.css)
        self.assertIn("rotate(-45deg)", self.css)
        head = self.css[self.css.index(".fm-quark-libs-head > strong {") :][:240]
        self.assertIn("min-width: 0", head, "窄面板下标题要能省略，不能把箭头挤出容器")
        self.assertIn("text-overflow: ellipsis", head)

    def test_toggle_updates_aria_and_persists_choice(self):
        self.assertIn("fm-quark-libs-collapsed", self.js)
        self.assertIn('setAttribute("aria-expanded"', self.js)
        self.assertIn("window.localStorage.setItem(QUARK_LIBS_COLLAPSED_KEY", self.js)
        # 隐私模式下 localStorage 会抛错：读写都必须包在 try 里，否则整个面板初始化会挂
        setter = self.js[self.js.index("const setQuarkLibsCollapsed =") :]
        setter = setter[: setter.index("// ── 列表拖拽排序")]
        self.assertIn("try {", setter)
        self.assertIn("catch (error)", setter)

    def test_toggle_is_wired_on_init(self):
        self.assertIn('panel.querySelector("[data-quark-libs-toggle]")', self.js)
        self.assertIn("setQuarkLibsCollapsed(quarkLibsCollapsed())", self.js)


class QuarkLibraryDragOrderTests(unittest.TestCase):
    """模型库列表拖拽排序的源码护栏。

    这里锁住四条最容易在后续改版里失效的约定：
    1. 只有鼠标左键、只有行本体（按钮/链接/输入框除外）能起手；
    2. 一次只允许一个拖拽，且顺序落盘期间拒绝新的拖拽（否则目标下标算在旧列表上）；
    3. 松手后必须把 `share_id` + `to` 交给 `op=move`，并由后端返回的列表重绘；
    4. 拖动/取消都要清干净浮层、占位框与 `body` 上的抓取态，否则列表会留下幽灵节点。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")
        start = cls.js.index("const bindQuarkLibraryDrag = (box) =>")
        cls.drag = cls.js[start : cls.js.index("const renderQuarkLibraries = (result) =>", start)]

    def test_rows_carry_order_identity(self):
        self.assertIn('data-quark-lib-row="${escapeHtml(library.share_id || "")}"', self.js)
        self.assertIn('data-quark-lib-index="${index}"', self.js)
        self.assertIn("libraries.length > 1", self.js, "只有一条时不该挂拖拽标识")

    def test_left_button_and_interactive_targets_are_excluded(self):
        self.assertIn("event.button !== 0", self.drag, "拖拽只认鼠标左键")
        self.assertIn("event.target.closest(LIB_DRAG_IGNORE)", self.drag)
        self.assertIn(
            'const LIB_DRAG_IGNORE = "button, a, input, textarea, select, label, [data-quark-pwd-editor]";',
            self.js,
        )

    def test_single_drag_and_saving_guard(self):
        self.assertIn("quarkOrder.busy", self.drag, "落盘期间必须拒绝新的拖拽")
        self.assertIn("const quarkOrder = { busy: false, drag: null };", self.js)
        # 上一次拖拽丢了 pointerup（窗口外松手）时，新一次 pointerdown 必须先清掉旧的，
        # 否则 quarkOrder.drag 一直占着，列表看起来永久卡死
        self.assertIn("cleanup(quarkOrder.drag)", self.drag)
        self.assertIn('window.addEventListener("blur", onBlur)', self.drag)

    def test_drop_posts_move_with_target_index(self):
        self.assertIn('post("/findmodels/quark-libraries", { op: "move", share_id: shareId, to })', self.js)
        self.assertIn("placeholderIndex(drag)", self.drag, "目标下标取自占位框在列表中的位置")

    def test_dragging_updates_the_row_numbers_immediately(self):
        # 乐观重排：先按目标顺序重画（编号立刻变），再用服务端返回校正
        self.assertIn("reordered.splice(to, 0, reordered.splice(from, 1)[0])", self.js)
        self.assertIn("renderQuarkLibraries({ ...snapshot, libraries: reordered })", self.js)
        self.assertIn("renderQuarkLibraries(snapshot)", self.js, "失败必须回滚到拖动前的顺序")

    def test_cancel_paths_clean_up_ghost_and_placeholder(self):
        self.assertIn("drag.ghost?.remove()", self.drag)
        self.assertIn("drag.placeholder?.remove()", self.drag)
        self.assertIn('document.body.classList.remove("fm-quark-dragging")', self.drag)
        self.assertIn('window.removeEventListener("pointermove", drag.onMove)', self.drag)
        self.assertIn('event.key !== "Escape"', self.drag, "锦上添花但要能按 Esc 取消")

    def test_invalid_placement_is_rejected_without_guessing(self):
        self.assertIn("const inside = drag.lastY >= boxRect.top", self.drag)
        self.assertIn("请把条目拖到列表范围内再松手", self.js)
        self.assertIn("Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY)", self.drag)

    def test_boundary_drag_uses_row_midpoints(self):
        self.assertIn("if (y < rect.top + rect.height / 2)", self.drag)
        self.assertIn("box.appendChild(placeholder)", self.drag, "末行下方松手要能落到最后")

    def test_placeholder_index_ignores_the_hidden_source_row(self):
        """原行只是 display:none，仍在 DOM 里；算下标时漏掉它会向下拖时整整多挪一位。"""
        self.assertIn('el.matches("[data-quark-lib-row]") && el !== drag.row', self.drag)

    def test_ghost_is_cloned_before_the_source_is_hidden(self):
        clone = self.drag.index("const ghost = drag.row.cloneNode(true)")
        hide = self.drag.index('drag.row.classList.add("is-drag-origin")')
        self.assertLess(clone, hide, "先隐藏再克隆，浮层会带着 display:none（实测高度 0，等于拖了个看不见的东西）")

    def test_drag_visuals_are_styled(self):
        for selector in (
            ".fm-quark-drag-placeholder",
            ".fm-quark-drag-ghost",
            ".fm-quark-library.is-drag-origin",
            "body.fm-quark-dragging",
        ):
            self.assertIn(selector, self.css, f"缺少 {selector} 的样式")


class QuarkLibraryDragHandleUiTests(unittest.TestCase):
    """模型库列表「拖动排序」的源码护栏。

    锁住四条约定：
    1. 排序只有一个入口（拖动），行内不再出现 ↑↓ 按钮：方框箭头会把行撑高、窄屏挤行；
    2. 行首抓手是唯一的拖动提示，只有一条记录时不出现（点了也没有目标位置）；
    3. 状态文案（含「提取码已验证」）是行头的固定一格、紧跟备注名，不跟着按钮一起换行；
    4. 按钮顺序固定为 提取码 → 打开 → 删除，所有识别到提取码的行都同款排版。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")
        cls.py = (ROOT / "find_models.py").read_text(encoding="utf-8")

    def test_arrow_buttons_are_gone(self):
        for token in (
            "data-quark-lib-up",
            "data-quark-lib-down",
            "fm-quark-lib-move",
            "const moveOps",
            "const canUp",
        ):
            self.assertNotIn(token, self.js, f"↑↓ 按钮已废弃，不该再出现 {token}")
        self.assertNotIn(".fm-quark-lib-move", self.css, "↑↓ 按钮的样式应一并删除")

    def test_drag_handle_sits_at_the_start_of_the_row_head(self):
        self.assertIn('\'<span class="fm-quark-lib-handle" aria-hidden="true"></span>\'', self.js)
        self.assertLess(
            self.js.index('class="fm-quark-lib-handle"'),
            self.js.index('class="fm-quark-lib-index"'),
            "抓手应在序号左边，成为行首唯一的手势提示",
        )

    def test_single_row_has_no_handle(self):
        self.assertIn("const draggable = libraries.length > 1;", self.js)

    def test_status_sits_next_to_the_name_not_inside_the_action_group(self):
        self.assertNotIn("fm-quark-lib-state", self.js, "状态文案不该再和按钮包在同一个容器里")
        self.assertNotIn(".fm-quark-lib-state", self.css)
        status = self.js.index('data-quark-lib-status')
        self.assertLess(status, self.js.index('class="fm-quark-lib-ops"'), "状态文案必须在按钮组之前")
        self.assertLess(self.js.index("<strong>${escapeHtml(library.name)}</strong>"), status, "状态文案紧跟备注名")

    def test_passcode_button_comes_first_then_open_then_remove(self):
        pwd = self.js.index('class="fm-quark-pwd${pwdClass}"')
        self.assertLess(pwd, self.js.index('class="fm-quark-open"'), "提取码按钮应排在打开之前")
        self.assertLess(self.js.index('class="fm-quark-open"'), self.js.index('class="fm-quark-lib-remove"'))
        # 操作组靠右、可压缩：不然极窄时以固定宽度硬顶行框（实测 320px 溢出 40px）
        self.assertIn(".fm-quark-lib-ops { flex: 0 1 auto; flex-wrap: wrap; min-width: 0; margin-left: auto; }", self.css)

    def test_handle_style_does_not_depend_on_a_glyph(self):
        self.assertIn(".fm-quark-lib-handle {", self.css)
        self.assertIn("radial-gradient(circle, #8b96a8 1px, transparent 1.2px)", self.css)

    def test_row_number_is_the_position_and_auto_names_follow_it(self):
        self.assertIn('<span class="fm-quark-lib-index">${index + 1}</span>', self.js)
        # 序号不落盘：payload 按 enumerate 位置临时生成
        self.assertIn('entry: dict[str, Any] = {**item, "index": position}', self.py)
        # 名字里的数字同样不落盘为“固定值”：读取与增删改都按下标重写自动名
        self.assertIn("def _renumber_quark_names(", self.py)
        self.assertIn("libraries = _renumber_quark_names(libraries)", self.py)
        self.assertIn("updated = _renumber_quark_names(updated)", self.py)
        self.assertIn("remaining = _renumber_quark_names(remaining)", self.py)


class NodesTabBlockCollapseUiTests(unittest.TestCase):
    """「缺失节点安装」页第 2 / 3 / 4 项折叠的源码护栏。

    锁住五条约定：
    1. 只有这三块带 `data-block-collapse`，第 1 项不带——点它的标题不能有任何反应；
    2. 折叠判据只有 section 上的 `.is-collapsed`，写入口只有 `setBlockCollapsed()`；
    3. 隐藏的是标题行的同级兄弟（`> :not(.fm-block-head)`），DOM 不搬动，
       所以展开态与改造前逐像素一致，块内控件与已绑定的监听都不受影响；
    4. 初次加载默认收起（第 2/3/4 项），但不持久化、展开后的版式与交互都不变；
    5. 标题行不是原生 button（块 1 的标题行里还有主按钮），键盘 Enter / Space 要自己处理。
    """

    ASIDE = re.compile(
        r'<span class="fm-block-aside">\s*'
        r'<span class="(fm-pu-chip|fm-mk-chip|fm-wf-chip)"[^>]*>[^<]*</span>\s*'
        r'<span class="fm-block-chevron" aria-hidden="true"></span>\s*'
        r'</span>'
    )

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")
        start = cls.js.index("// ── 板块折叠（第 2 / 3 / 4 项）")
        cls.binding = cls.js[start : cls.js.index("loadQuarkAuth();", start)]

    def test_only_blocks_two_three_four_are_collapsible(self):
        for markup in (
            '<section class="fm-block fm-pu" data-pu data-block-collapse>',
            '<section class="fm-block fm-mk" data-mk aria-label="官方插件市场" data-block-collapse>',
            '<section class="fm-wf fm-block" data-wf data-block-collapse>',
        ):
            self.assertIn(markup, self.js, f"缺少可折叠标记：{markup}")
        # 第 1 项必须留在外面：它标题行里是「安装缺失节点」主按钮，整行可点会误触
        self.assertIn('<section class="fm-block" data-node-block>', self.js)
        self.assertNotIn("data-node-block data-block-collapse", self.js)

    def test_each_head_pairs_the_chip_with_a_chevron(self):
        heads = self.ASIDE.findall(self.js)
        self.assertEqual(len(heads), 3, f"三个标题行各要一组「胶囊 + 箭头」，实际 {len(heads)} 组")
        self.assertEqual(set(heads), {"fm-pu-chip", "fm-mk-chip", "fm-wf-chip"})
        self.assertEqual(self.js.count('class="fm-block-chevron"'), 3)

    def test_collapse_hides_siblings_instead_of_moving_dom(self):
        self.assertIn(
            ".fm-block[data-block-collapse].is-collapsed > :not(.fm-block-head) { display: none; }",
            self.css,
        )
        # 收起时标题行不能留着 10px 下外边距，否则底部多一条空白
        self.assertIn(".fm-block[data-block-collapse].is-collapsed > .fm-block-head { margin-bottom: 0; }", self.css)
        # 标题行整行可点：指针变手型，且点按不会顺带选中说明文字（否则拖选一下就折叠了）
        self.assertIn(
            ".fm-block[data-block-collapse] > .fm-block-head { cursor: pointer; user-select: none; }", self.css
        )
        # 市场板块自身 padding 为 0，收起时要补回下内边距
        self.assertIn(
            ".fm-mk[data-block-collapse].is-collapsed > .fm-block-head { padding-bottom: 12px; }", self.css
        )

    def test_single_judgement_and_single_writer(self):
        self.assertIn('block.classList.toggle("is-collapsed", !!collapsed);', self.binding)
        self.assertIn("const setBlockCollapsed = (block, collapsed) => {", self.binding)
        # 标题行只通过 setBlockCollapsed 改状态，不自己碰 classList
        self.assertNotIn("head.classList", self.binding)
        self.assertIn('head.setAttribute("aria-expanded", collapsed ? "false" : "true");', self.binding)

    def test_defaults_to_collapsed_and_does_not_persist(self):
        # 初次加载就合上：初始化必须传 true，传 false 会退回「一进来全摊开」
        self.assertIn("setBlockCollapsed(block, true);", self.binding)
        self.assertNotIn("setBlockCollapsed(block, false);", self.binding)
        # 初始化只遍历带标记的三块：第 1 项（节点块）不在选择器里，默认态因此不受影响
        self.assertIn('panel.querySelectorAll("[data-block-collapse]")', self.binding)
        self.assertNotIn("data-node-block", self.binding)
        for storage in ("localStorage", "sessionStorage"):
            self.assertNotIn(storage, self.binding, "折叠状态不做持久化：每次打开都回到收起")

    def test_click_and_keyboard_are_equivalent(self):
        self.assertIn('head.setAttribute("role", "button");', self.binding)
        self.assertIn("head.tabIndex = 0;", self.binding)
        self.assertIn('if (event.key !== "Enter" && event.key !== " ") return;', self.binding)
        self.assertIn('head.addEventListener("click", toggle);', self.binding)

    def test_chevron_matches_the_existing_library_chevron(self):
        self.assertIn(".fm-block-chevron {", self.css)
        self.assertIn("transform: rotate(45deg);", self.css)
        self.assertIn(".fm-block[data-block-collapse].is-collapsed .fm-block-chevron { transform: rotate(-45deg); }", self.css)
        # 窄栏时胶囊与箭头整组换行，不能被压出标题行
        self.assertIn(".fm-block-aside { display: flex; min-width: 0; align-items: center; gap: 8px; justify-self: end; }", self.css)
        self.assertIn(".fm-block-head > .fm-block-aside,", self.css)


class WorkflowOpenAutoSearchUiTests(unittest.TestCase):
    """打开新工作流后「缺失模型 + 关联节点 + 来源搜索」自动同步的源码护栏。

    锁住五条约定：
    1. 换工作流时不认旧结论：签名一变就置为「识别中」，不允许继续显示「未发现缺失模型」；
    2. 识别出缺失就自动查来源，不再要求用户点「查找下载来源」；并发与单次数量有上限；
    3. 同一「工作流签名 + 模型名」只自动查一次，用户手动点按钮仍可再查；
    4. 手动与自动走同一个渲染函数，候选结论不会分叉；
    5. 插件把节点改指向本地文件后，ComfyUI 加载时那条「缺少所需的模型文件」要一起撤掉，
       否则界面就是「节点说缺失、面板说已就绪」。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_card_carries_a_stable_name_hook(self):
        # 自动搜索回来时面板可能已经重绘过，必须靠稳定标识找回「当前活着的卡片」
        self.assertIn('data-model-name="${escapeHtml(model.name)}"', self.js)
        self.assertIn("function modelCardElement(name) {", self.js)

    def test_workflow_switch_invalidates_the_previous_verdict(self):
        # 判据是「屏幕上这份结论的签名」，不是 activeSignature：后者在首份结果落地前是空的
        self.assertIn("if (signature !== renderedSignature) markScanPending(panel, snapshot);", self.js)
        self.assertIn("function markScanPending(panel, snapshot = null, known = null) {", self.js)
        self.assertIn("正在识别当前工作流的缺失模型", self.js)
        self.assertIn("renderedSignature = signature;", self.js)
        # 换签名必须发生在渲染之前：顺序反了会把刚排上队的自动搜索当成上一份画布的残留
        body = self.js[self.js.index("async function scan("):]
        body = body[: body.index("function rescanWorkflow()")]
        self.assertLess(body.index("activeSignature = signature;"), body.index("render(result);"))
        self.assertLess(body.index("render(result);"), body.index("renderedSignature = signature;"))

    def test_missing_models_are_searched_automatically(self):
        self.assertIn("autoSearchMissingModels(result.models);", self.js)
        self.assertIn("function autoSearchMissingModels(models) {", self.js)
        # 节点自己判定缺失的排前面：它们的结论最硬，先搜它们
        self.assertIn("official_missing", self.js[self.js.index("function autoSearchMissingModels(models) {"):][:400])
        self.assertIn("AUTO_SEARCH_CONCURRENCY = 2;", self.js)
        self.assertIn("AUTO_SEARCH_LIMIT = 6;", self.js)

    def test_auto_search_is_deduplicated_by_signature(self):
        self.assertIn("const autoSearchState = { signature: \"\", searched: new Set(), queue: [], running: 0 };", self.js)
        self.assertIn("if (autoSearchState.searched.has(key)) return;", self.js)
        self.assertIn("function resetAutoSearch(signature) {", self.js)
        # 排队期间换了工作流：这份任务属于上一份画布，必须丢弃
        self.assertIn("if (autoSearchState.signature !== activeSignature) continue;", self.js)

    def test_manual_and_auto_share_one_renderer(self):
        self.assertIn("async function requestModelSources(model, card, { auto = false } = {}) {", self.js)
        self.assertIn("function sourcesHtmlFrom(entry, model) {", self.js)
        # 点按钮那条路径也必须走 requestModelSources，不能各自拼一份候选 HTML
        click = self.js[self.js.index('const sourceButton = event.target.closest("[data-source]");'):][:600]
        self.assertIn("await requestModelSources(model, sourceButton.closest(\".fm-item\"));", click)
        self.assertNotIn("quark_exact_count", click)

    def test_search_results_survive_a_rescan(self):
        # 扫描会重绘卡片，不缓存的话自动搜到的候选会在下一次渲染里凭空消失
        self.assertIn("const sourceCache = new Map();", self.js)
        self.assertIn("function cachedSources(model) {", self.js)
        self.assertIn("${officialSourceHtml(model)}${sourcesHtmlFrom(cachedSources(model), model)}", self.js)
        # 结果写回时必须重新认一次当前卡片，否则会落进已脱离文档的旧节点
        self.assertIn("const liveCard = () => (card?.isConnected ? card : modelCardElement(model.name));", self.js)
        # 查询在飞时也要留在缓存里：冷启动建索引几十秒，重绘后不能变成空白
        self.assertIn("sourceCache.set(key, { ...(sourceCache.get(key) || {}), pending: true, at: Date.now() });", self.js)
        self.assertIn("if (entry.pending) {", self.js)
        self.assertIn("sourceCache.delete(sourceCacheKey(activeSignature, model.name));", self.js)

    def test_referencing_nodes_are_spelled_out(self):
        self.assertIn("个引用节点${shown ? ` · 节点 ${shown}${more}`", self.js)

    def test_stale_native_missing_toast_is_dismissed(self):
        self.assertIn("function dismissStaleMissingToasts(names) {", self.js)
        self.assertIn("缺少所需的模型文件|required model file|missing model file", self.js)
        # 两条修好节点的路径都要撤提示：补进下拉选项、以及改指向本地文件
        self.assertIn("dismissStaleMissingToasts(adopted);", self.js)
        self.assertIn("if (outcome.names?.length) {", self.js)
        self.assertIn("dismissStaleMissingToasts(outcome.names);", self.js)
        # 只点「关闭」按钮，不直接删别人的 DOM
        self.assertIn("close.click();", self.js)

    def test_pending_state_and_placeholders_have_styles(self):
        self.assertIn(".fm-source-pending {", self.css)
        self.assertIn(".fm-empty-pending {", self.css)

    def test_narrow_panel_wraps_candidate_buttons(self):
        # 停靠窄侧栏时「打开网盘 + 用夸克客户端下载」并排会把文件名挤成一列竖排字
        self.assertIn("@container (max-width: 380px) {", self.css)
        self.assertIn(".fm-source { grid-template-columns: minmax(0, 1fr); }", self.css)
        # 列表不在 .fm-block 里：不自己声明容器，上面那条 @container 永远不匹配（实测踩过）
        self.assertIn(".fm-model-list { container-type: inline-size; }", self.css)


class InstantPanelUiTests(unittest.TestCase):
    """面板一出现就得有内容：不等后端扫完本地 / 外部模型库。

    锁住四条约定：
    1. 先用客户端证据（控件下拉选项）把缺失模型列出来，判据只有 `model_value_valid === false`，
       不允许再引入第二套「像不像模型名」的猜测；
    2. 缺失模型角标按这份证据先给条数，缺失节点仍等后端，保持「…」；
    3. 同一画布已有扫描在飞时，重复触发复用那一次，不叠请求（fresh 手动重扫例外）；
    4. 面板已有关键结论时，重开面板零请求直接显示。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_provisional_list_trusts_the_combo_evidence(self):
        self.assertIn("function provisionalMissingModels(snapshot) {", self.js)
        # ComfyUI 校验就是拿 options.values 字面比对，这条判据与后端一致，不做二次猜测
        self.assertIn("if (!widget.model_selector || widget.model_value_valid !== false) continue;", self.js)
        # 旁路 / 静音节点上的缺失与后端 inactive 口径一致，不进列表
        self.assertIn("if (node.active === false) continue;", self.js)

    def test_pending_state_renders_known_models_instead_of_an_empty_box(self):
        self.assertIn("function markScanPending(panel, snapshot = null, known = null) {", self.js)
        # 提示观察器已经把「节点控件 + 提示文本」对过一遍：这次结论直接传进来，不再重算
        self.assertIn("const provisional = known || (snapshot ? provisionalMissingModels(snapshot) : []);", self.js)
        self.assertIn("provisional.length\n    ? provisionalListHtml(provisional)", self.js)
        self.assertIn("if (signature !== renderedSignature) markScanPending(panel, snapshot);", self.js)

    def test_badge_counts_models_first_and_leaves_nodes_pending(self):
        self.assertIn('badge.dataset.tabCount === "models"', self.js)
        self.assertIn('[data-tab-count="nodes"], [data-section-count="nodes"]', self.js)
        self.assertIn('badge.textContent = isModels && provisional.length ? String(provisional.length) : "…";', self.js)

    def test_duplicate_triggers_reuse_the_inflight_scan(self):
        self.assertIn("let scanInFlightSignature = \"\";", self.js)
        self.assertIn("if (!fresh && scanInFlight && scanInFlightSignature === signature) return;", self.js)
        self.assertIn("scanInFlightSignature = signature;", self.js)
        # 去重必须发生在自增请求号之前，否则被跳过的那次也会把在飞的请求作废
        body = self.js[self.js.index("async function scan("):]
        body = body[: body.index("function rescanWorkflow()")]
        self.assertLess(body.index("scanInFlightSignature === signature) return;"),
                        body.index("const requestId = ++scanRequestId;"))

    def test_reopening_the_panel_costs_no_request(self):
        body = self.js[self.js.index("existing.onclick = async () => {"):]
        body = body[: body.index("if (toolbar) {")]
        self.assertIn("if (renderedSignature === signature && lastResult) return;", body)
        self.assertIn("if (!wasOpen && renderedSignature !== signature) markScanPending(panel, snapshot);", body)

    def test_provisional_styles_exist(self):
        self.assertIn(".fm-provisional-hint {", self.css)
        self.assertIn(".fm-provisional-hint strong {", self.css)


class MissingToastInstantSyncUiTests(unittest.TestCase):
    """原生「缺少所需的模型文件」提示一出现，就同步开始加载本地 + 外部模型（1.57.0）。

    锁住五条约定：
    1. 触发点是那条原生提示本身，不是 250 毫秒的画布轮询 —— 提示出现时面板必须已经在动；
    2. 面板先出内容再等网络：这条路径不允许出现「正在识别」空白；
    3. 本地模型与外部模型来自同一个扫描响应，不搞「先本地、再外部」两轮；
    4. 同一份画布只发一次扫描，绝不为多来的一个提示叠请求；
    5. 后端索引在页面就绪时预热一次，之后那次扫描才是立刻有答案。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web" / "find_models.css").read_text(encoding="utf-8")

    def test_native_missing_toast_is_the_trigger(self):
        self.assertIn("function startMissingToastWatch() {", self.js)
        self.assertIn("toastObserver.observe(document.body, { childList: true, subtree: true });", self.js)
        # 只认这一类提示：别的通知（下载完成、错误提示）不触发扫描
        self.assertIn("if (!MISSING_TOAST_PATTERN.test(text) || text.length > 400) return false;", self.js)
        self.assertIn('instantSyncMissing("toast", text);', self.js)

    def test_panel_has_content_before_any_response(self):
        body = self.js[self.js.index("function instantSyncMissing("):]
        body = body[: body.index("function startMissingToastWatch()")]
        # 先落面板，再发请求：顺序反了，用户看到的就还是空白 + 「正在识别」
        self.assertLess(body.index("markScanPending(panel, snapshot, provisional);"),
                        body.index('void scan(true, { quick: true });'))
        self.assertIn('data-model-name="${escapeHtml(item.name)}"', self.js)
        self.assertIn("正在同步查询本地模型库与外部模型库…", self.js)

    def test_local_and_external_come_from_one_scan(self):
        body = self.js[self.js.index("function instantSyncMissing("):]
        body = body[: body.index("function startMissingToastWatch()")]
        # 只准发一次扫描；本地匹配与外部库候选都在这一次响应里
        self.assertEqual(body.count("void scan("), 1)
        self.assertNotIn("scheduleEnrichedScan", body)

    def test_one_scan_per_canvas(self):
        self.assertIn("const INSTANT_SYNC_WINDOW_MS = 1200;", self.js)
        self.assertIn("const inFlight = scanInFlight && scanInFlightSignature === signature;", self.js)
        self.assertIn("if (!inFlight && !recentlyFired) {", self.js)
        self.assertIn("window.clearTimeout(scanTimer);", self.js)
        self.assertIn("window.clearTimeout(enrichTimer);", self.js)

    def test_graph_hook_does_not_wait_for_the_monitor(self):
        body = self.js[self.js.index("async afterConfigureGraph()"):]
        body = body[: body.index("});", body.index('instantSyncMissing("graph");'))]
        self.assertIn('instantSyncMissing("graph");', body)
        self.assertNotIn("scheduleScan(0, true);", body)
        # 观察器在 setup 里挂上，且只挂一次
        self.assertIn("startMissingToastWatch();", self.js)
        self.assertIn("if (typeof MutationObserver !== \"function\" || toastObserver) return;", self.js)

    def test_backend_index_is_warmed_once(self):
        self.assertIn("function warmBackendCaches() {", self.js)
        self.assertIn('void post("/findmodels/warm", {}).catch(', self.js)
        self.assertIn("if (backendWarmed) return;", self.js)
        # 名字从节点控件值里对，不从提示文本里抠正则：模型名带空格 / 括号 / 中文
        self.assertIn("function modelsNamedInText(snapshot, text) {", self.js)
        self.assertIn("const base = value.split(/[\\\\/]/).pop().toLowerCase();", self.js)

    def test_source_search_runs_alongside_the_scan(self):
        body = self.js[self.js.index("function instantSyncMissing("):]
        body = body[: body.index("function startMissingToastWatch()")]
        # 来源搜索不排在扫描之后：两者并行，提示出现就开始查
        self.assertIn("provisional.forEach((model) => autoSearchCard(model));", body)


class LocateReferenceNodeUiTests(unittest.TestCase):
    """「定位引用节点」必须找得到、看得见、认得出（1.58.0）。

    锁住六条约定：
    1. 同一模型被多个节点引用时，按钮带上全部编号，点一次换一个，不静默只认第一个；
    2. 缩放过小 / 过大先纠正档位再居中 —— `centerOnNode` 用的是当前 scale，顺序反了会算偏；
    3. 命中后 `selectNode` 单选，并挂一段短暂的画布描边，收尾只在回调还是自己时才还原；
    4. 高亮绝不写 `color` / `bgcolor` / `flags` —— 这些字段会被序列化进用户的工作流；
    5. 子图内部节点定位到最外层实例节点，不擅自切换画布当前图层；
    6. 节点被删 / 画布已切换要给出可执行的原因，折叠 / 静音 / 旁路各自说明。
    """

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "web" / "find_models.js").read_text(encoding="utf-8")
        cls.block = cls.js[cls.js.index("// ── 定位引用节点"):]
        cls.block = cls.block[: cls.block.index("// 搜索来源（夸克")]
        cls.handler = cls.js[cls.js.index('const locateButton = event.target.closest("[data-locate-node]");'):]
        cls.handler = cls.handler[: cls.handler.index('const browseButton = event.target.closest("[data-quark-browse]");')]

    def test_button_carries_every_reference_id(self):
        self.assertIn("function referenceNodeIds(model) {", self.block)
        # 同一模型被多个节点引用：编号去重后全部带上，不许只留第一个
        self.assertIn("if (!ids.includes(id)) ids.push(id);", self.block)
        self.assertIn('data-locate-nodes="${escapeHtml(list.join(","))}"', self.block)
        self.assertIn('const suffix = list.length > 1 ? ` ${nextLocateIndex(list) + 1}/${list.length}` : "";', self.block)
        self.assertIn("${locateReferenceButtonHtml(model)}", self.js)
        # 「待确认」临时卡片（面板刚弹出、权威结果还没回来）也要能直接跳过去
        self.assertIn("${locateButtonFromIds(item.node_ids) ?", self.js)

    def test_multiple_references_cycle_instead_of_picking_one(self):
        # 游标必须存在模块里：扫描结果一落地卡片整块重建，dataset 上的游标会丢，
        # 用户点第二次就被重置回第一个（1.58.0 实机探针踩到过）。
        self.assertIn("const locateCursor = new Map();", self.block)
        self.assertIn("function nextLocateIndex(list) {", self.block)
        self.assertIn(
            "return Number.isInteger(last) && last >= 0 && last < list.length ? (last + 1) % list.length : 0;",
            self.block,
        )
        self.assertIn("const start = nextLocateIndex(list);", self.block)
        self.assertIn("rememberLocateIndex(list, index);", self.block)
        self.assertIn("button.textContent = `定位引用节点 ${nextLocateIndex(list) + 1}/${total}`;", self.block)
        self.assertNotIn("dataset.locateIndex", self.block, "游标不许再挂在会被重绘换掉的按钮上")
        # 逐个试：前一个编号找不到就继续下一个，不能直接放弃；跳过要说出来
        self.assertIn("for (let step = 0; step < total; step += 1) {", self.block)
        self.assertIn("引用节点 ${firstFailed} 已不存在", self.block)

    def test_zoom_is_fixed_before_centering(self):
        body = self.block[self.block.index("function focusCanvasNode(node) {"):]
        body = body[: body.index("function nodeStateHints(node) {")]
        self.assertIn("if (scale < 0.5 || scale > 1.6) ds.scale = 0.85;", body)
        self.assertLess(body.index("ds.scale = 0.85"), body.index("canvas.centerOnNode(node)"),
                        "先居中再改 scale 会把节点算到视口外")
        # centerOnNode 不在时按 litegraph 同一公式手算偏移，不能直接放弃定位
        self.assertIn("ds.offset[0] = -node.pos[0] - size[0] * 0.5 + width * 0.5 / (ds.scale * dpr);", body)

    def test_selected_state_and_flash_do_not_touch_serialized_fields(self):
        self.assertIn("canvas.selectNode(node, false);", self.block)
        self.assertIn("ctx.strokeStyle = `rgba(124, 92, 255, ${0.35 + 0.55 * pulse})`;", self.block)
        # 原有 onDrawForeground 先跑，收尾只在「还是我们自己」时才还原
        self.assertIn("if (previous) {", self.block)
        self.assertIn("if (canvas.onDrawForeground === handler) canvas.onDrawForeground = previous;", self.block)
        self.assertIn("if (Date.now() - started > LOCATE_FLASH_MS || frames > 80) {", self.block)
        for forbidden in ("node.color =", "node.bgcolor", "flags.collapsed =", "node.selected = true;"):
            self.assertNotIn(forbidden, self.block, f"高亮写了 {forbidden}，会污染工作流 / 破坏多选语义")

    def test_subgraph_nodes_resolve_to_the_outer_instance(self):
        self.assertIn("const inner = node?.subgraph;", self.block)
        self.assertIn("const hit = search(inner, ancestors.concat([node]));", self.block)
        self.assertIn("const nested = found.ancestors.length > 0;", self.block)
        self.assertIn("const target = nested ? found.ancestors[0] : found.node;", self.block)
        self.assertIn("已定位到子图入口（双击进入后可见）", self.block)

    def test_unreachable_node_states_are_explained(self):
        self.assertIn("未找到引用节点 ${firstFailed || list[0]}", self.block)
        self.assertIn("可能已被删除或当前画布已切换，请重新识别", self.block)
        self.assertIn('if (!app?.canvas) return { ok: false, message: "画布尚未就绪，请稍后再点一次。" };', self.block)
        self.assertIn("该节点已折叠，点标题栏可展开", self.block)
        self.assertIn("该节点处于静音状态", self.block)
        self.assertIn("该节点处于旁路状态", self.block)

    def test_click_handler_reads_the_packed_ids(self):
        self.assertIn('String(locateButton.dataset.locateNodes || "")', self.handler)
        self.assertIn('.split(",")', self.handler)
        self.assertIn("const outcome = locateReferenceNode(ids, locateButton);", self.handler)
        self.assertIn("if (summary && outcome.message) summary.textContent = outcome.message;", self.handler)
        # 旧实现只认 dataset.locateNode 一个编号，且失败文案没有原因
        self.assertNotIn("无法定位节点，节点可能已被删除。", self.handler)

if __name__ == "__main__":
    unittest.main()
