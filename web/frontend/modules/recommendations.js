/**
 * recommendations.js
 * XiaoHu.ai 风格全赛道每日情报早报总览（方案 A）与可插拔双轨制作台前端模块：
 * 1. 全动态赛道渲染：胶囊标签、色标、导语与工作流轨道全部读取后端 story_domains 注册表，支持任意扩展与排序；
 * 2. 故事拉片轨（track === "story"）：近 7 天滚动池（可切 7天/30天）、跨天不冷却、转录状态标注、母题聚类 + 常青抽屉；
 * 3. 口播快车道（track === "talk"）：Top 4 图文卡 + 下层「以前 → 这样」极速对比行，支持原地看全文与一键送选题/存弹药；
 * 4. 可插拔赛道管理弹窗（[⚙ 管理赛道]）：新增、改名、改导语/判类标准、切换工作流轨道、选杂志色标、启停排序与删除迁移。
 */
(() => {
    const ACCENT_COLOR_PRESETS = [
        { color: "#9E3B2B", name: "赤陶红" },
        { color: "#2D7A5E", name: "松柏绿" },
        { color: "#B06A22", name: "赭石琥珀" },
        { color: "#3D5B8A", name: "藏青靛" },
        { color: "#7E3F6B", name: "梅子紫" },
        { color: "#556B2F", name: "橄榄绿" },
        { color: "#8C5A3C", name: "焦糖棕" },
        { color: "#4A5568", name: "墨岩灰" },
    ];

    const FALLBACK_DOMAIN_META = {
        story: {
            name: "故事剧情",
            track: "story",
            accent_color: "#9E3B2B",
            description: "对标账号近7天新爆与刚转录的故事，拉片拆解或跳过才移出。",
        },
        knowledge: {
            name: "知识干货",
            track: "talk",
            accent_color: "#2D7A5E",
            description: "新工具、保姆级工作流与实操玩法，合适就送选题直出终稿。",
        },
        business: {
            name: "商业财经",
            track: "talk",
            accent_color: "#B06A22",
            description: "商业案例、赚钱逻辑与行业数据，适合口播拆解与论据引用。",
        },
        commentary: {
            name: "观点锐评",
            track: "talk",
            accent_color: "#3D5B8A",
            description: "全网热点与高争议观点交锋，快速抓取借势切口与金句。",
        },
    };

    const state = {
        config: null,
        allData: null,
        currentDate: "",
        activeFilter: localStorage.getItem("rec_active_filter") || "all",
        configDomain: localStorage.getItem("rec_config_domain") || "story",
        storyWindowDays: Number(localStorage.getItem("rec_story_window_days") || 7) || 7,
        asideCollapsed: localStorage.getItem("rec_aside_collapsed") !== "0",
        starredOnly: false,
        searchQuery: "",
        expandedSections: new Set(),
        loadingDomains: new Set(),
        bindingOptions: { bloggers: [], x_lists: [], topic_accounts: [] },
        engines: null,
        activeJobs: {},
        sentMap: {},
        modalItem: null,
        dmDomains: [],
        dmSelectedId: null,
        dmSelectedColor: "#2D7A5E",
        eventsBound: false,
        initialized: false,
        requestSeq: 0,
        abortController: null,
    };

    function _esc(s) {
        return String(s ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function _toast(msg, type = "info") {
        if (typeof window.showToast === "function") {
            window.showToast(msg, type);
            return;
        }
        console.log(`[Recommendations] ${type}: ${msg}`);
    }

    async function _api(url, options = {}) {
        const resp = await fetch(url, options);
        const text = await resp.text();
        let data = null;
        try {
            data = text ? JSON.parse(text) : {};
        } catch {
            throw new Error(`接口返回非 JSON (${resp.status})`);
        }
        if (!resp.ok) {
            const detail = data?.detail || data?.message || resp.statusText || "请求失败";
            throw new Error(detail);
        }
        return data;
    }

    function _getDomainMeta(dom) {
        const key = String(dom || "").trim().toLowerCase() || "story";
        const fromAll = state.allData?.domains_meta?.[key];
        const fromDm = (state.dmDomains || []).find((d) => d.id === key);
        const fb = FALLBACK_DOMAIN_META[key] || {};
        const track =
            fromAll?.track ||
            fromDm?.track ||
            state.allData?.domains?.[key]?.track ||
            fb.track ||
            (key === "story" ? "story" : "talk");
        return {
            id: key,
            name: fromAll?.name || fromDm?.name || state.allData?.domain_names?.[key] || fb.name || key,
            track,
            accent_color:
                fromAll?.accent_color ||
                fromDm?.accent_color ||
                fb.accent_color ||
                (track === "story" ? "#9E3B2B" : "#4A5568"),
            description:
                fromAll?.description ||
                fromDm?.description ||
                fb.description ||
                (track === "story"
                    ? "对标账号近7天新爆与刚转录的剧情故事，拉片拆解或跳过才移出。"
                    : "筛选当日高价值实战玩法、案例数据与观点切口，一键直通选题库。"),
        };
    }

    function _getDomainLabel(dom) {
        return _getDomainMeta(dom).name;
    }

    function _isStoryDomain(dom) {
        return _getDomainMeta(dom).track === "story";
    }

    function _getDomainColor(dom) {
        return _getDomainMeta(dom).accent_color || "#4A5568";
    }

    function _applyAsideCollapsed() {
        const layout = document.getElementById("rec-brief-layout");
        const aside = document.getElementById("rec-brief-aside");
        const btn = document.getElementById("rec-btn-toggle-aside");
        if (layout) layout.classList.toggle("is-aside-collapsed", state.asideCollapsed);
        if (aside) aside.setAttribute("aria-hidden", state.asideCollapsed ? "true" : "false");
        if (btn) {
            btn.textContent = state.asideCollapsed ? "⚙ 绑定与配置" : "✕ 收起配置栏";
            btn.setAttribute("aria-expanded", state.asideCollapsed ? "false" : "true");
        }
    }

    function _bindEventsOnce() {
        if (state.eventsBound) return;
        state.eventsBound = true;

        const asideBtn = document.getElementById("rec-btn-toggle-aside");
        if (asideBtn) {
            asideBtn.addEventListener("click", () => {
                state.asideCollapsed = !state.asideCollapsed;
                localStorage.setItem("rec_aside_collapsed", state.asideCollapsed ? "1" : "0");
                _applyAsideCollapsed();
            });
        }

        const tabsWrap = document.getElementById("rec-domain-tabs");
        if (tabsWrap) {
            tabsWrap.addEventListener("click", (e) => {
                const tab = e.target.closest("[data-rec-domain]");
                if (!tab) return;
                const next = tab.getAttribute("data-rec-domain") || "all";
                if (next === state.activeFilter) return;
                state.activeFilter = next;
                localStorage.setItem("rec_active_filter", next);
                if (next !== "all") {
                    state.configDomain = next;
                    localStorage.setItem("rec_config_domain", next);
                    if (state.config) _applyConfigToForm(state.config);
                }
                _renderAllViews();
            });
        }

        const starBtn = document.getElementById("rec-btn-starred-only");
        if (starBtn) {
            starBtn.addEventListener("click", () => {
                state.starredOnly = !state.starredOnly;
                _renderAllViews();
            });
        }

        const searchEl = document.getElementById("rec-search-input");
        if (searchEl) {
            searchEl.addEventListener("input", () => {
                state.searchQuery = String(searchEl.value || "").trim().toLowerCase();
                _renderAllViews();
            });
        }

        const prevBtn = document.getElementById("rec-btn-prev-issue");
        if (prevBtn) prevBtn.addEventListener("click", () => _stepIssue(1));
        const nextBtn = document.getElementById("rec-btn-next-issue");
        if (nextBtn) nextBtn.addEventListener("click", () => _stepIssue(-1));
        const regenBtn = document.getElementById("rec-btn-regenerate");
        if (regenBtn) regenBtn.addEventListener("click", handleRegenerateCurrent);

        const saveBtn = document.getElementById("rec-btn-save-config");
        if (saveBtn) saveBtn.addEventListener("click", handleSaveConfig);
        const runBtn = document.getElementById("rec-btn-auto-run");
        if (runBtn) runBtn.addEventListener("click", handleManualAutoRun);
        const clearBtn = document.getElementById("rec-btn-clear-feedback");
        if (clearBtn) clearBtn.addEventListener("click", handleClearFeedback);

        const engineSel = document.getElementById("rec-auto-engine");
        if (engineSel) {
            engineSel.addEventListener("change", () => _refreshModelDropdown());
        }

        [
            ["rec-w-benchmark", "rec-w-benchmark-val"],
            ["rec-w-trending", "rec-w-trending-val"],
            ["rec-w-x", "rec-w-x-val"],
        ].forEach(([sliderId, valId]) => {
            const slider = document.getElementById(sliderId);
            const valEl = document.getElementById(valId);
            if (slider && valEl) {
                slider.addEventListener("input", () => {
                    valEl.textContent = `${slider.value}%`;
                });
            }
        });

        ["rec-hero-bento", "rec-stream-root"].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.addEventListener("click", _onMainAreaClick);
        });

        const modalEl = document.getElementById("rec-fulltext-modal");
        const closeBtn = document.getElementById("rec-ft-close");
        const modalActions = document.getElementById("rec-ft-actions");
        if (closeBtn) closeBtn.addEventListener("click", _closeFulltextModal);
        if (modalEl) {
            modalEl.addEventListener("click", (e) => {
                if (e.target === modalEl) _closeFulltextModal();
            });
        }
        if (modalActions) {
            modalActions.addEventListener("click", _onModalActionClick);
        }
        document.addEventListener("keydown", (e) => {
            if (e.key === "Escape") {
                _closeFulltextModal();
                _closeDomainManagerModal();
            }
        });

        const manageBtn = document.getElementById("rec-btn-manage-domains");
        if (manageBtn) manageBtn.addEventListener("click", _openDomainManagerModal);

        const dmModal = document.getElementById("rec-domain-mgr-modal");
        const dmClose = document.getElementById("rec-dm-close");
        if (dmClose) dmClose.addEventListener("click", _closeDomainManagerModal);
        if (dmModal) {
            dmModal.addEventListener("click", (e) => {
                if (e.target === dmModal) _closeDomainManagerModal();
            });
        }
        const dmNewBtn = document.getElementById("rec-dm-btn-new");
        if (dmNewBtn) dmNewBtn.addEventListener("click", () => _selectDomainFormItem(null));
        const dmReclassBtn = document.getElementById("rec-dm-btn-reclassify");
        if (dmReclassBtn) dmReclassBtn.addEventListener("click", _handleReclassifyCache);
        const dmList = document.getElementById("rec-dm-list");
        if (dmList) dmList.addEventListener("click", _onDomainListClick);
        const dmColors = document.getElementById("rec-dm-colors");
        if (dmColors) dmColors.addEventListener("click", _onDomainColorClick);
        const dmForm = document.getElementById("rec-dm-form");
        if (dmForm) dmForm.addEventListener("submit", _handleSaveDomainForm);
        const dmDelBtn = document.getElementById("rec-dm-delete");
        if (dmDelBtn) dmDelBtn.addEventListener("click", _handleDeleteCustomDomain);
    }

    async function _loadMeta() {
        const [engRes, bindRes] = await Promise.allSettled([
            _api("/api/story-studio/engines"),
            _api("/api/recommendations/binding-options"),
        ]);
        if (engRes.status === "fulfilled") state.engines = engRes.value?.data || null;
        if (bindRes.status === "fulfilled") {
            const bData = bindRes.value?.data || {};
            state.bindingOptions = {
                bloggers: Array.isArray(bData.bloggers) ? bData.bloggers : [],
                x_lists: Array.isArray(bData.x_lists) ? bData.x_lists : [],
                topic_accounts: Array.isArray(bData.topic_accounts) ? bData.topic_accounts : [],
            };
        }
        _populateEngineSelect();
        _refreshModelDropdown();
        if (state.config) _applyConfigToForm(state.config);
    }

    function _populateEngineSelect() {
        const sel = document.getElementById("rec-auto-engine");
        if (!sel) return;
        const cur = state.config?.auto_engine || sel.value || "auto";
        const enginesList = Array.isArray(state.engines?.engines) ? state.engines.engines : [];
        sel.innerHTML = [
            '<option value="auto">自动选择可用引擎</option>',
            ...enginesList.map((eng) => `<option value="${_esc(eng.id)}">${_esc(eng.label || eng.id)}</option>`),
        ].join("");
        sel.value = Array.from(sel.options).some((o) => o.value === cur) ? cur : "auto";
    }

    function _refreshModelDropdown() {
        const sel = document.getElementById("rec-auto-model");
        const engSel = document.getElementById("rec-auto-engine");
        if (!sel) return;
        const wanted = state.config?.auto_model ?? sel.value ?? "";
        const enginesList = Array.isArray(state.engines?.engines) ? state.engines.engines : [];
        const selectedEngId = engSel?.value || state.config?.auto_engine || "auto";

        let engObj = selectedEngId && selectedEngId !== "auto" ? enginesList.find((x) => x.id === selectedEngId) : null;
        if (!engObj && state.engines?.default_engine) {
            engObj = enginesList.find((x) => x.id === state.engines.default_engine) || null;
        }
        if (!engObj) engObj = enginesList.find((x) => Array.isArray(x.models) && x.models.length > 0) || null;

        const items = [{ id: "", name: "默认推荐模型" }];
        (engObj?.models || []).forEach((m) => {
            if (typeof m === "string") items.push({ id: m, name: m });
            else if (m && m.id) {
                items.push({ id: m.id, name: m.provider ? `[${m.provider}] ${m.name || m.id}` : (m.name || m.id) });
            }
        });
        sel.innerHTML = items.map((m) => `<option value="${_esc(m.id)}">${_esc(m.name)}</option>`).join("");
        sel.value = wanted && items.some((x) => x.id === wanted) ? wanted : "";
    }

    function _renderBindingControls(domCfg) {
        const cfg = domCfg || {};
        const accSel = document.getElementById("rec-default-topic-account");
        const bloggerBox = document.getElementById("rec-bound-bloggers");
        const xBox = document.getElementById("rec-bound-x-lists");

        if (accSel) {
            const targetId = String(cfg.default_topic_account_id || "");
            const accOpts = ['<option value="">（每次手动选池 / 不指定）</option>'];
            (state.bindingOptions.topic_accounts || []).forEach((acc) => {
                const extra = [acc.account_mode, acc.category].filter(Boolean).join(" · ");
                accOpts.push(`<option value="${_esc(acc.id)}">${_esc(extra ? `${acc.name} (${extra})` : acc.name)}</option>`);
            });
            accSel.innerHTML = accOpts.join("");
            accSel.value = targetId && Array.from(accSel.options).some((o) => o.value === targetId) ? targetId : "";
        }

        if (bloggerBox) {
            const boundSet = new Set((cfg.bound_blogger_ids || []).map((x) => Number(x)));
            const bloggers = state.bindingOptions.bloggers || [];
            bloggerBox.innerHTML = !bloggers.length
                ? '<div class="rec-hint-text">暂无对标博主</div>'
                : bloggers
                      .map((b) => {
                          const checked = boundSet.has(Number(b.id)) ? "checked" : "";
                          return `<label class="rec-bind-chk"><input type="checkbox" value="${_esc(b.id)}" ${checked}><span>${_esc(b.name)}</span>${b.category ? `<span class="rec-bind-cat">${_esc(b.category)}</span>` : ""}</label>`;
                      })
                      .join("");
        }

        if (xBox) {
            const boundXSet = new Set((cfg.bound_x_list_ids || []).map((x) => String(x)));
            const xLists = state.bindingOptions.x_lists || [];
            xBox.innerHTML = !xLists.length
                ? '<div class="rec-hint-text">暂无启用中的 X List</div>'
                : xLists
                      .map((xl) => {
                          const checked = boundXSet.has(String(xl.list_id)) ? "checked" : "";
                          return `<label class="rec-bind-chk"><input type="checkbox" value="${_esc(xl.list_id)}" ${checked}><span>${_esc(xl.name || xl.list_id)}</span></label>`;
                      })
                      .join("");
        }
    }

    function _applyConfigToForm(cfg) {
        if (!cfg) return;
        const dom = state.configDomain || "story";
        const domCfg = (cfg.domain_configs || {})[dom] || {};
        const domNameEl = document.getElementById("rec-cfg-domain-name");
        if (domNameEl) domNameEl.textContent = _getDomainLabel(dom);

        const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = Boolean(v); };
        const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v ?? ""; };

        setChk("rec-dom-enabled", domCfg.enabled !== false);
        setVal("rec-w-benchmark", domCfg.weight_benchmark ?? 40);
        setVal("rec-w-trending", domCfg.weight_trending ?? 30);
        setVal("rec-w-x", domCfg.weight_x ?? 30);
        const wb = document.getElementById("rec-w-benchmark-val"); if (wb) wb.textContent = `${domCfg.weight_benchmark ?? 40}%`;
        const wt = document.getElementById("rec-w-trending-val"); if (wt) wt.textContent = `${domCfg.weight_trending ?? 30}%`;
        const wx = document.getElementById("rec-w-x-val"); if (wx) wx.textContent = `${domCfg.weight_x ?? 30}%`;

        setVal("rec-boost-keywords", domCfg.boost_keywords || "");
        setVal("rec-block-keywords", domCfg.block_keywords || "");
        setVal("rec-min-viral-mult", domCfg.min_viral_multiple ?? 1.2);
        const isStoryTrack = _isStoryDomain(dom);
        setVal("rec-freshness-days", domCfg.freshness_days ?? (isStoryTrack ? 7 : 30));
        setVal("rec-half-life-days", domCfg.half_life_days ?? (isStoryTrack ? 7 : 14));
        setChk("rec-auto-text-enabled", domCfg.auto_text_ingest_enabled !== false);
        setVal("rec-auto-text-limit", domCfg.auto_text_daily_limit ?? 3);
        setChk("rec-auto-video-enabled", Boolean(domCfg.auto_video_extract_enabled));
        setVal("rec-auto-video-limit", domCfg.auto_video_daily_limit ?? 1);

        _renderBindingControls(domCfg);

        const engSel = document.getElementById("rec-auto-engine");
        if (engSel && cfg.auto_engine) engSel.value = cfg.auto_engine;
        _refreshModelDropdown();
        const modSel = document.getElementById("rec-auto-model");
        if (modSel && cfg.auto_model) modSel.value = cfg.auto_model;

        const statusLine = document.getElementById("rec-auto-status-line");
        if (statusLine) {
            statusLine.textContent = `最近自动巡检：${cfg.last_auto_run_at || "暂未执行"} · ${cfg.last_auto_summary || "每日按各频道独立额度执行轻量入库"}`;
        }
    }

    async function loadConfig() {
        try {
            const resp = await _api("/api/recommendations/config");
            state.config = resp.data || {};
            _applyConfigToForm(state.config);
        } catch (e) {
            _toast(`加载推荐配置失败: ${e.message}`, "error");
        }
    }

    async function loadAllBriefings(targetDate = "") {
        const reqId = ++state.requestSeq;
        if (state.abortController) {
            try { state.abortController.abort(); } catch {}
        }
        state.abortController = new AbortController();

        const root = document.getElementById("rec-stream-root");
        if (root && !state.allData) {
            root.innerHTML = '<div class="empty-state-box">⏳ 正在读取全部赛道早报总览...</div>';
        }

        const params = new URLSearchParams();
        if (targetDate) params.set("date", targetDate);
        if (state.storyWindowDays > 0) params.set("story_window_days", String(state.storyWindowDays));

        try {
            const resp = await _api(`/api/recommendations/briefing/all?${params.toString()}`, {
                signal: state.abortController.signal,
            });
            if (reqId !== state.requestSeq) return;
            const data = resp.data || {};
            state.allData = data;
            state.currentDate = data.brief_date || "";
            if (data.config) {
                state.config = data.config;
                _applyConfigToForm(data.config);
            }
            _renderAllViews();

            const missing = Array.isArray(data.missing_domains) ? data.missing_domains : [];
            if (missing.length && data.is_today) {
                _hydrateMissingDomains(missing, data.brief_date, reqId);
            }
        } catch (e) {
            if (e && e.name === "AbortError") return;
            if (reqId !== state.requestSeq) return;
            if (root) root.innerHTML = `<div class="empty-state-box">早报加载失败：${_esc(e.message)}</div>`;
        }
    }

    async function _hydrateMissingDomains(domainsQueue, briefDate, parentReqId) {
        const queue = [...domainsQueue];
        async function worker() {
            while (queue.length) {
                if (parentReqId !== state.requestSeq) return;
                const dom = queue.shift();
                state.loadingDomains.add(dom);
                _renderAllViews();
                try {
                    const params = new URLSearchParams({ date: briefDate || "", domain: dom });
                    if (_isStoryDomain(dom) && state.storyWindowDays > 0) {
                        params.set("story_window_days", String(state.storyWindowDays));
                    }
                    await _api(`/api/recommendations/briefing?${params.toString()}`);
                } catch (err) {
                    console.warn(`[Recommendations] hydrate ${dom} failed:`, err);
                } finally {
                    state.loadingDomains.delete(dom);
                }
                if (parentReqId !== state.requestSeq) return;
                try {
                    const q = new URLSearchParams({ date: briefDate || "" });
                    if (state.storyWindowDays > 0) q.set("story_window_days", String(state.storyWindowDays));
                    const ov = await _api(`/api/recommendations/briefing/all?${q.toString()}`);
                    if (parentReqId === state.requestSeq && ov?.data) {
                        state.allData = ov.data;
                    }
                } catch {}
                _renderAllViews();
            }
        }
        await Promise.all([worker(), worker()]);
    }

    async function _refreshSingleDomain(dom, forceRefresh = true, targetDate = "") {
        const bDate = targetDate || state.currentDate || "";
        state.loadingDomains.add(dom);
        _renderAllViews();
        try {
            const params = new URLSearchParams({ domain: dom });
            if (bDate) params.set("date", bDate);
            if (forceRefresh) params.set("refresh", "true");
            if (_isStoryDomain(dom) && state.storyWindowDays > 0) {
                params.set("story_window_days", String(state.storyWindowDays));
            }
            await _api(`/api/recommendations/briefing?${params.toString()}`);
            const q = new URLSearchParams();
            if (bDate) q.set("date", bDate);
            if (state.storyWindowDays > 0) q.set("story_window_days", String(state.storyWindowDays));
            const ov = await _api(`/api/recommendations/briefing/all?${q.toString()}`);
            if (ov?.data) {
                state.allData = ov.data;
                state.currentDate = ov.data.brief_date || state.currentDate;
            }
        } catch (e) {
            _toast(`刷新【${_getDomainLabel(dom)}】失败: ${e.message}`, "error");
        } finally {
            state.loadingDomains.delete(dom);
            _renderAllViews();
        }
    }

    function _getItemEffectiveState(item) {
        const states = state.allData?.item_states || {};
        const explicit = states[item.brief_id];
        if (explicit) return explicit;
        const src = item.source || {};
        if (state.sentMap[item.brief_id] || src.extracted_framework_id > 0 || src.already_ingested) return "done";
        return "pending";
    }

    function _collectDomainCards(domObj) {
        if (!domObj) return [];
        return [
            ...(domObj.benchmark_cases || []),
            ...(domObj.trends_plays || []),
            ...(domObj.actionable_details || []),
            ...(domObj.evergreen_stories || []),
        ];
    }

    function _findBriefItem(briefId) {
        const doms = state.allData?.domains || {};
        for (const domObj of Object.values(doms)) {
            const hit = _collectDomainCards(domObj).find((x) => x.brief_id === briefId);
            if (hit) return hit;
        }
        return (state.allData?.hero_items || []).find((x) => x.brief_id === briefId) || null;
    }

    function _matchesFilter(item) {
        if (state.starredOnly && _getItemEffectiveState(item) !== "starred") return false;
        const q = state.searchQuery;
        if (!q) return true;
        const src = item.source || {};
        const hay = `${item.title || ""} ${item.before_text || ""} ${item.after_text || ""} ${item.why_today || ""} ${src.source_label || ""} ${src.blogger_name || ""}`.toLowerCase();
        return hay.includes(q);
    }

    function _renderAllViews() {
        const d = state.allData;
        if (!d) return;
        const order = d.domains_order || [];
        if (state.activeFilter !== "all" && order.length && !order.includes(state.activeFilter)) {
            state.activeFilter = "all";
            localStorage.setItem("rec_active_filter", "all");
        }
        _renderIssueBar(d);
        _renderStickyTabs(d);
        _renderHeroBento(d);
        _renderStreamBands(d);
    }

    function _renderIssueBar(data) {
        const lbl = document.getElementById("rec-issue-label");
        const counts = data.domain_counts || {};
        const total = Object.values(counts).reduce((a, b) => a + Number(b || 0), 0);
        if (lbl) {
            const datePart = data.brief_date || "今天";
            const issuePart = data.issue_no ? `第 ${data.issue_no} 期` : "新建本期";
            const tag = data.is_today ? "今日全盘" : "往期归档";
            const filterTxt = state.activeFilter === "all" ? `全 ${(data.domains_order || []).length} 个赛道` : `只看【${_getDomainLabel(state.activeFilter)}】`;
            lbl.textContent = `${datePart} · ${issuePart}（${tag}） · ${filterTxt} · 共 ${total} 条`;
        }
        const avail = (data.available_dates || []).map((x) => x.date);
        const curIdx = avail.indexOf(data.brief_date);
        const prevBtn = document.getElementById("rec-btn-prev-issue");
        const nextBtn = document.getElementById("rec-btn-next-issue");
        if (prevBtn) prevBtn.disabled = !(curIdx >= 0 && curIdx + 1 < avail.length);
        if (nextBtn) nextBtn.disabled = !(curIdx > 0);
    }

    function _renderStickyTabs(data) {
        const wrap = document.getElementById("rec-domain-tabs");
        const order = data.domains_order || ["story", "knowledge", "business", "commentary"];
        const counts = data.domain_counts || {};
        const totalAll = Object.values(counts).reduce((a, b) => a + Number(b || 0), 0);

        if (wrap) {
            const pills = [
                `<button type="button" class="rec-pill-btn ${state.activeFilter === "all" ? "is-active" : ""}" data-rec-domain="all" role="tab">
                    <span>全部赛道</span><span class="rec-pill-cnt">${totalAll}</span>
                </button>`,
                ...order.map((domId) => {
                    const active = state.activeFilter === domId ? "is-active" : "";
                    const label = _getDomainLabel(domId);
                    const subTag = _isStoryDomain(domId) ? `·近${state.storyWindowDays}天` : "";
                    const isBusy = state.loadingDomains.has(domId);
                    const cntTxt = isBusy ? "…" : String(counts[domId] ?? 0);
                    const dotColor = _getDomainColor(domId);
                    return `<button type="button" class="rec-pill-btn ${active}" data-rec-domain="${_esc(domId)}" role="tab">
                        <span class="rec-pill-dot" style="background:${_esc(dotColor)}"></span>
                        <span>${_esc(label)}${_esc(subTag)}</span>
                        <span class="rec-pill-cnt">${cntTxt}</span>
                    </button>`;
                }),
            ];
            wrap.innerHTML = pills.join("");
        }

        let starredTotal = 0;
        Object.values(data.domains || {}).forEach((domObj) => {
            _collectDomainCards(domObj).forEach((c) => {
                if (_getItemEffectiveState(c) === "starred") starredTotal += 1;
            });
        });
        const starBtn = document.getElementById("rec-btn-starred-only");
        if (starBtn) {
            starBtn.classList.toggle("is-active", state.starredOnly);
            starBtn.setAttribute("aria-pressed", state.starredOnly ? "true" : "false");
            starBtn.textContent = state.starredOnly ? `★ 仅看标星 (${starredTotal})` : `★ 待拍 (${starredTotal})`;
        }
    }

    function _formatShortDate(pubStr) {
        const s = String(pubStr || "").trim();
        const m = s.match(/(\d{4})-(\d{2})-(\d{2})/);
        if (m) return `${m[2]}/${m[3]}`;
        return s.slice(5, 10).replace("-", "/") || "近期";
    }

    function _pickHeroChip(item) {
        const src = item.source || {};
        if (src.viral_multiple >= 1.2) return `×${src.viral_multiple}`;
        if (src.bookmark_ratio >= 0.015) return `藏比${(src.bookmark_ratio * 100).toFixed(1)}%`;
        if (src.bookmarks >= 50) return `藏${src.bookmarks}`;
        if (src.likes >= 1000) return `赞${src.likes >= 10000 ? `${(src.likes / 10000).toFixed(1)}万` : src.likes}`;
        return src.metrics_text ? src.metrics_text.split("·")[0].trim() : "";
    }

    function _renderHeroBento(data) {
        const host = document.getElementById("rec-hero-bento");
        if (!host) return;
        const shouldHide = state.activeFilter !== "all" || state.starredOnly || Boolean(state.searchQuery);
        if (shouldHide) {
            host.style.display = "none";
            return;
        }
        const rawHero = (data.hero_items || []).filter((x) => _getItemEffectiveState(x) !== "skipped");
        if (!rawHero.length) {
            host.style.display = "none";
            return;
        }
        host.style.display = "grid";
        const mainItem = rawHero[0];
        const subItems = rawHero.slice(1, 5);

        const buildHeroCard = (item, isMain) => {
            const src = item.source || {};
            const dom = item.domain || "story";
            const imgUrl = src.media_url || "";
            const hasCover = Boolean(imgUrl);
            const chip = _pickHeroChip(item);
            const txBadge = _isStoryDomain(dom)
                ? src.has_transcript
                    ? '<span class="rec-badge-pill">🟢 已转录</span>'
                    : '<span class="rec-badge-pill">🟡 待转录</span>'
                : "";
            return `
                <article class="rec-hero-card ${isMain ? "is-hero-main" : ""} ${hasCover ? "has-cover" : ""}" data-open-card="${_esc(item.brief_id)}">
                    ${hasCover ? `<img class="rec-hero-img" src="${_esc(imgUrl)}" alt="" loading="lazy" onerror="this.closest('.rec-hero-card').classList.remove('has-cover');this.remove();">` : ""}
                    <div class="rec-hero-top">
                        <div class="rec-hero-badge-group">
                            <span class="rec-badge-pill is-accent">${_esc(_getDomainLabel(dom))}</span>
                            ${chip ? `<span class="rec-badge-pill">${_esc(chip)}</span>` : ""}
                        </div>
                        ${txBadge}
                    </div>
                    <div class="rec-hero-body">
                        <div class="rec-hero-title">${_esc(item.title || "")}</div>
                        ${isMain ? `<div class="rec-hero-contrast">
                            <div class="rec-hero-contrast-line"><span class="rec-contrast-tag">${_isStoryDomain(dom) ? "局面" : "以前"}</span><span>${_esc(item.before_text || "")}</span></div>
                            <div class="rec-hero-contrast-line"><span class="rec-contrast-tag is-after">${_isStoryDomain(dom) ? "落点" : "这样"}</span><span>${_esc(item.after_text || "")}</span></div>
                        </div>` : ""}
                        <div class="rec-hero-foot">
                            <span>${_esc(src.source_label || "")}</span>
                            <span>点看全文 →</span>
                        </div>
                    </div>
                </article>
            `;
        };

        host.innerHTML = `
            ${buildHeroCard(mainItem, true)}
            <div class="rec-hero-subgrid">
                ${subItems.map((it) => buildHeroCard(it, false)).join("")}
            </div>
        `;
    }

    function _renderStreamBands(data) {
        const root = document.getElementById("rec-stream-root");
        if (!root) return;
        const order = data.domains_order || ["story", "knowledge", "business", "commentary"];
        const targetDomains = state.activeFilter === "all" ? order : order.filter((d) => d === state.activeFilter);

        if (!targetDomains.length) {
            root.innerHTML = '<div class="empty-state-box">暂无已启用的赛道，请在右侧配置栏开启。</div>';
            return;
        }
        root.innerHTML = targetDomains.map((domId) => _renderSingleDomainBand(domId, data)).join("");
    }

    function _renderSingleDomainBand(domId, data) {
        const isStory = _isStoryDomain(domId);
        const domObj = (data.domains || {})[domId] || null;
        const domMeta = _getDomainMeta(domId);
        const domName = domMeta.name;
        const isBusy = state.loadingDomains.has(domId);
        const domCfg = (state.config?.domain_configs || {})[domId] || {};
        const accObj = (state.bindingOptions.topic_accounts || []).find(
            (a) => Number(a.id) === Number(domCfg.default_topic_account_id || 0)
        );

        let leftStatsHtml = "";
        if (isStory) {
            const winDays = domObj?.window_days || state.storyWindowDays || 7;
            const poolCards = domObj ? [...(domObj.benchmark_cases || []), ...(domObj.actionable_details || [])] : [];
            const txOk = poolCards.filter((c) => c.source?.has_transcript).length;
            const txWait = Math.max(0, poolCards.length - txOk);
            leftStatsHtml = `
                <div class="rec-band-tag">近 ${winDays} 天滚动池</div>
                <div class="rec-band-desc">${_esc(domMeta.description)}</div>
                <div class="rec-band-stats">
                    <span>主池：${poolCards.length} 条（不跨天冷却）</span>
                    <span>🟢 已转录 ${txOk} · 🟡 待转录 ${txWait}</span>
                </div>
                <div class="rec-window-switch" role="group" aria-label="故事时间窗">
                    <button type="button" class="rec-win-btn ${winDays <= 7 ? "is-active" : ""}" data-brief-act="set_story_window" data-domain="${_esc(domId)}" data-window-days="7">7 天</button>
                    <button type="button" class="rec-win-btn ${winDays > 7 ? "is-active" : ""}" data-brief-act="set_story_window" data-domain="${_esc(domId)}" data-window-days="30">30 天</button>
                </div>
            `;
        } else {
            const cnt = data.domain_counts?.[domId] ?? 0;
            const boundCnt = (domCfg.bound_x_list_ids || []).length + (domCfg.bound_blogger_ids || []).length;
            leftStatsHtml = `
                <div class="rec-band-tag">今日早报 · 口播快车道</div>
                <div class="rec-band-desc">${_esc(domMeta.description)}</div>
                <div class="rec-band-stats">
                    <span>精选：${cnt} 条${boundCnt ? ` · 已绑 ${boundCnt} 源` : ""}</span>
                    <span>目标库：${_esc(accObj?.name || "自动/弹窗选")}</span>
                </div>
            `;
        }

        let rightHtml = "";
        if (isBusy && !domObj) {
            rightHtml = `<div class="empty-state-box">⏳ 正在为【${_esc(domName)}】挑选并结构化今日早报...</div>`;
        } else if (!domObj) {
            rightHtml = `<div class="empty-state-box">今日尚未生成【${_esc(domName)}】早报。<button type="button" class="btn-primary rec-btn-sm" style="margin-left:0.6rem;" data-brief-act="refresh_domain" data-domain="${_esc(domId)}">立即生成</button></div>`;
        } else if (isStory) {
            rightHtml = _renderStoryBandContent(domObj);
        } else {
            rightHtml = _renderTalkBandContent(domObj, domId);
        }

        return `
            <section id="rec-band-${_esc(domId)}" class="rec-domain-band">
                <aside class="rec-band-guide">
                    <div class="rec-band-accent" style="background:${_esc(domMeta.accent_color)}"></div>
                    <h3 class="rec-band-title">${_esc(domName)}</h3>
                    ${leftStatsHtml}
                    <div class="rec-band-actions">
                        <button type="button" class="rec-band-btn" data-brief-act="refresh_domain" data-domain="${_esc(domId)}" ${isBusy ? "disabled" : ""}>${isBusy ? "⏳ 刷新中..." : "↻ 重刷本类目"}</button>
                        <button type="button" class="rec-band-btn" data-brief-act="open_domain_config" data-domain="${_esc(domId)}">⚙ 绑定数据源 / 调参数</button>
                    </div>
                </aside>
                <div class="rec-band-main">${rightHtml}</div>
            </section>
        `;
    }

    function _renderStoryBandContent(domObj) {
        const bench = (domObj.benchmark_cases || []).filter(_matchesFilter);
        const dets = (domObj.actionable_details || []).filter(_matchesFilter);
        const combined = [...bench, ...dets];
        const sortedPool = [
            ...combined.filter((c) => _getItemEffectiveState(c) !== "skipped"),
            ...combined.filter((c) => _getItemEffectiveState(c) === "skipped"),
        ];
        const topCards = sortedPool.slice(0, 4);
        const restRows = sortedPool.slice(4);
        const motifGroups = domObj.motif_groups || [];
        const evergreen = (domObj.evergreen_stories || []).filter(_matchesFilter);

        const blocks = [];
        if (!sortedPool.length && !evergreen.length) {
            blocks.push('<div class="empty-state-box">近滚动窗口内暂无命中条件的故事（可点击左侧切换「30 天」或「⚙ 绑定故事博主」）。</div>');
        } else {
            if (topCards.length) {
                blocks.push(`
                    <div>
                        <div class="rec-subblock-head">
                            <span class="rec-subblock-title">高潜爆款故事与动作细节</span>
                            <span class="rec-subblock-meta">点击卡片原地看逐字稿 · 按近7天热度与转录就绪排序</span>
                        </div>
                        <div class="rec-card-grid">${topCards.map((c) => _renderVisualCard(c, true)).join("")}</div>
                    </div>
                `);
            }
            if (restRows.length) {
                blocks.push(_renderCompactListBlock("story_rest", restRows, true, "其余故事 & 动作细节"));
            }
        }

        if (motifGroups.length && !state.searchQuery && !state.starredOnly) {
            blocks.push(`
                <div>
                    <div class="rec-subblock-head">
                        <span class="rec-subblock-title">高频撞车母题 / 共性招数（${motifGroups.length} 组）</span>
                        <span class="rec-subblock-meta">零额外 Token 自动聚类：多条高赞都在用同一个情绪发动机</span>
                    </div>
                    <div class="rec-motif-list">
                        ${motifGroups.map((g, gi) => `
                            <div class="rec-motif-group-card">
                                <div class="rec-motif-group-left">
                                    <span class="rec-motif-group-kicker">母题 ${gi + 1} · ${g.count || (g.items || []).length} 条共鸣</span>
                                    <div class="rec-motif-group-title">${_esc(g.title || "")}</div>
                                    <div class="rec-motif-group-sum">${_esc(g.summary || "")}</div>
                                </div>
                                <div class="rec-motif-group-right">
                                    ${(g.items || []).map((m) => {
                                        const mSrc = m.source || {};
                                        const bid = m.brief_id || "";
                                        return `<div class="rec-motif-member" ${bid ? `data-open-card="${_esc(bid)}"` : ""}>
                                            <span>· ${_esc(m.title || m.label || "")}</span>
                                            <span style="font-family:var(--font-mono);font-size:0.72rem;color:var(--ink-tertiary);">${_esc(mSrc.metrics_text || m.why || "")}</span>
                                        </div>`;
                                    }).join("")}
                                </div>
                            </div>
                        `).join("")}
                    </div>
                </div>
            `);
        }

        if (evergreen.length) {
            blocks.push(`
                <details class="rec-evergreen-drawer">
                    <summary>▸ 展开往期未拉片高赞常青爆款（发布超滚动窗，共 ${evergreen.length} 条）</summary>
                    <div class="rec-compact-wrap">
                        ${evergreen.map((c) => _renderCompactRow(c, true)).join("")}
                    </div>
                </details>
            `);
        }
        return blocks.join("");
    }

    function _renderTalkBandContent(domObj, domId) {
        const tutorials = (domObj.actionable_details || []).filter(_matchesFilter);
        const news = (domObj.trends_plays || []).filter(_matchesFilter);
        const refs = (domObj.benchmark_cases || []).filter(_matchesFilter);
        const combined = [...tutorials, ...news, ...refs];

        if (!combined.length) {
            return `<div class="empty-state-box">当前筛选下暂无【${_esc(_getDomainLabel(domId))}】推荐条目。</div>`;
        }

        const topCards = combined.slice(0, 4);
        const restRows = combined.slice(4);
        const blocks = [
            `<div>
                <div class="rec-subblock-head">
                    <span class="rec-subblock-title">今日精选直达（玩法 / 快讯 / 案例 Top ${topCards.length}）</span>
                    <span class="rec-subblock-meta">点击卡片看全文译文 · 点 🚀 直接送选题出稿</span>
                </div>
                <div class="rec-card-grid">${topCards.map((c) => _renderVisualCard(c, false)).join("")}</div>
            </div>`,
        ];
        if (restRows.length) {
            blocks.push(_renderCompactListBlock(`talk_rest_${domId}`, restRows, false, "其余快讯、观点与可复用弹药（以前 → 这样 极速扫读）"));
        }
        return blocks.join("");
    }

    function _renderVisualCard(item, isStory) {
        const src = item.source || {};
        const rowState = _getItemEffectiveState(item);
        const imgUrl = src.media_url || "";
        const dateTxt = _formatShortDate(src.published_at || state.currentDate);
        const chipTxt = _pickHeroChip(item);
        const sentInfo = state.sentMap[item.brief_id] || item._sent_topic;

        let txPill = "";
        if (isStory && src.source_type === "benchmark") {
            txPill = src.has_transcript
                ? `<span class="rec-tx-pill is-ok">🟢 已转录${src.transcript_chars ? ` ${src.transcript_chars}字` : ""}</span>`
                : `<span class="rec-tx-pill is-wait">🟡 待转录(可先拉片)</span>`;
        }

        let opsHtml = "";
        if (isStory) {
            if (src.source_type === "benchmark") {
                const act = src.needs_video_extract ? "video_extract" : "open_fusion";
                const lbl = src.needs_video_extract ? "🎬 拉片拆母题" : "⚡ 去融合改写";
                opsHtml = `<button type="button" class="btn-primary rec-btn-sm" data-brief-act="${act}" data-brief-id="${_esc(item.brief_id)}">${lbl}</button>`;
            } else {
                const act = src.already_ingested ? "open_fusion" : "text_split";
                const lbl = src.already_ingested ? "⚡ 去融合改写" : "📥 存细节";
                opsHtml = `<button type="button" class="btn-primary rec-btn-sm" data-brief-act="${act}" data-brief-id="${_esc(item.brief_id)}">${lbl}</button>`;
            }
        } else {
            opsHtml = `
                <button type="button" class="btn-primary rec-btn-sm" data-brief-act="send_to_topic" data-brief-id="${_esc(item.brief_id)}">${sentInfo ? "🚀 再送" : "🚀 送选题"}</button>
                <button type="button" class="rec-ops-secondary" data-brief-act="detail_only" data-brief-id="${_esc(item.brief_id)}" ${src.already_ingested ? "disabled" : ""}>${src.already_ingested ? "✓ 弹药" : "📥 弹药"}</button>
            `;
        }

        const tagA = isStory ? "局面" : "以前";
        const tagB = isStory ? "落点" : "这样";
        const starCls = rowState === "starred" ? "is-active" : "";
        const skipCls = rowState === "skipped" ? "is-active" : "";

        return `
            <article class="rec-vcard is-state-${_esc(rowState)}" data-open-card="${_esc(item.brief_id)}">
                <div class="rec-vcard-media ${imgUrl ? "has-img" : ""}">
                    ${imgUrl ? `<img src="${_esc(imgUrl)}" alt="" loading="lazy" onerror="this.closest('.rec-vcard-media').classList.add('is-broken');this.remove();">` : ""}
                    <div class="rec-vcard-media-top">
                        <span class="rec-vcard-date">${_esc(dateTxt)}</span>
                        ${chipTxt ? `<span class="rec-vcard-metric-chip">${_esc(chipTxt)}</span>` : ""}
                    </div>
                    <div class="rec-vcard-typo-cover">${_esc(item.title || "")}</div>
                </div>
                <div class="rec-vcard-body">
                    <h4 class="rec-vcard-title">${_esc(item.title || "")}</h4>
                    <div class="rec-vcard-contrast">
                        <div class="rec-vcard-contrast-row"><span class="rec-contrast-tag">${tagA}</span><span>${_esc(item.before_text || "—")}</span></div>
                        <div class="rec-vcard-contrast-row"><span class="rec-contrast-tag is-after">${tagB}</span><span>${_esc(item.after_text || "—")}</span></div>
                    </div>
                    ${txPill || sentInfo ? `<div class="rec-vcard-badges">
                        ${txPill}
                        ${sentInfo ? `<button type="button" class="btn-text rec-jump-topic-btn" data-brief-act="open_sent_topic" data-brief-id="${_esc(item.brief_id)}">✓ 已送「${_esc(sentInfo.account_name || "选题库")}」→</button>` : ""}
                    </div>` : ""}
                    <div class="rec-card-job-status" data-job-status-for="${_esc(item.brief_id)}" style="display:none;"></div>
                </div>
                <div class="rec-vcard-foot">
                    <div class="rec-vcard-src-row">
                        <span class="rec-vcard-src-name">${_esc(src.source_label || src.source_type || "")}</span>
                        ${src.url ? `<a href="${_esc(src.url)}" target="_blank" rel="noopener noreferrer" class="rec-ext-link">原链↗</a>` : ""}
                    </div>
                    <div class="rec-vcard-ops">
                        ${opsHtml}
                        <button type="button" class="btn-text rec-mini-btn ${starCls}" data-brief-act="toggle_star" data-brief-id="${_esc(item.brief_id)}" title="标星待拍">★</button>
                        <button type="button" class="btn-text rec-mini-btn ${skipCls}" data-brief-act="toggle_skip" data-brief-id="${_esc(item.brief_id)}" title="跳过">✕</button>
                    </div>
                </div>
            </article>
        `;
    }

    function _renderCompactListBlock(secKey, rows, isStory, heading) {
        const expanded = state.expandedSections.has(secKey);
        const visible = expanded ? rows : rows.slice(0, 5);
        const hiddenCount = Math.max(0, rows.length - visible.length);
        return `
            <div>
                <div class="rec-subblock-head">
                    <span class="rec-subblock-title">${_esc(heading)}</span>
                    <span class="rec-subblock-meta">共 ${rows.length} 条 · 点行展开全文</span>
                </div>
                <div class="rec-compact-wrap">
                    <div class="rec-compact-head">
                        <span>${isStory ? "故事局面" : "以前"}</span>
                        <span></span>
                        <span>${isStory ? "反转落点 & 来源" : "这样 & 来源"}</span>
                        <span>动作</span>
                    </div>
                    ${visible.map((c) => _renderCompactRow(c, isStory)).join("")}
                    ${hiddenCount > 0 || (expanded && rows.length > 5) ? `
                        <div class="rec-expand-bar">
                            <button type="button" class="btn-text rec-btn-outline" data-brief-act="toggle_expand" data-sec-key="${_esc(secKey)}">
                                ${expanded ? "▴ 收起部分条目" : `▾ 展开其余 ${hiddenCount} 条`}
                            </button>
                        </div>
                    ` : ""}
                </div>
            </div>
        `;
    }

    function _renderCompactRow(item, isStory) {
        const src = item.source || {};
        const rowState = _getItemEffectiveState(item);
        const sentInfo = state.sentMap[item.brief_id] || item._sent_topic;
        const txNote = isStory && src.source_type === "benchmark" ? (src.has_transcript ? " · 🟢已转录" : " · 🟡待转录") : "";
        const opsHtml = isStory
            ? src.source_type === "benchmark"
                ? `<button type="button" class="btn-primary rec-btn-sm" data-brief-act="${src.needs_video_extract ? "video_extract" : "open_fusion"}" data-brief-id="${_esc(item.brief_id)}">${src.needs_video_extract ? "🎬 拉片" : "⚡ 改写"}</button>`
                : `<button type="button" class="btn-primary rec-btn-sm" data-brief-act="${src.already_ingested ? "open_fusion" : "text_split"}" data-brief-id="${_esc(item.brief_id)}">${src.already_ingested ? "⚡ 改写" : "📥 细节"}</button>`
            : `<button type="button" class="btn-primary rec-btn-sm" data-brief-act="send_to_topic" data-brief-id="${_esc(item.brief_id)}">${sentInfo ? "🚀 再送" : "🚀 选题"}</button>
               <button type="button" class="rec-ops-secondary" data-brief-act="detail_only" data-brief-id="${_esc(item.brief_id)}" ${src.already_ingested ? "disabled" : ""}>${src.already_ingested ? "✓ 弹药" : "📥 弹药"}</button>`;

        return `
            <div class="rec-compact-row is-state-${_esc(rowState)}" data-open-card="${_esc(item.brief_id)}">
                <div class="rec-compact-before">${_esc(item.before_text || item.why_today || "—")}</div>
                <div class="rec-compact-arrow">→</div>
                <div class="rec-compact-after">
                    <div class="rec-compact-after-title">${_esc(item.title || "")}</div>
                    <div class="rec-compact-after-sub">${_esc(item.after_text || "")} · ${_esc(src.source_label || "")} ${_esc(src.metrics_text || "")}${txNote}</div>
                    <div class="rec-card-job-status" data-job-status-for="${_esc(item.brief_id)}" style="display:none;"></div>
                    ${sentInfo ? `<button type="button" class="btn-text rec-jump-topic-btn" style="align-self:flex-start;" data-brief-act="open_sent_topic" data-brief-id="${_esc(item.brief_id)}">✓ 已送「${_esc(sentInfo.account_name || "选题库")}」→</button>` : ""}
                </div>
                <div class="rec-compact-ops">
                    ${opsHtml}
                    <button type="button" class="btn-text rec-mini-btn ${rowState === "starred" ? "is-active" : ""}" data-brief-act="toggle_star" data-brief-id="${_esc(item.brief_id)}">★</button>
                    <button type="button" class="btn-text rec-mini-btn ${rowState === "skipped" ? "is-active" : ""}" data-brief-act="toggle_skip" data-brief-id="${_esc(item.brief_id)}">跳过</button>
                </div>
            </div>
        `;
    }

    async function _onMainAreaClick(e) {
        if (e.target.closest("a")) return;

        const actBtn = e.target.closest("[data-brief-act]");
        if (actBtn) {
            e.stopPropagation();
            const act = actBtn.getAttribute("data-brief-act");
            if (act === "toggle_expand") {
                const secKey = actBtn.getAttribute("data-sec-key");
                if (secKey) {
                    if (state.expandedSections.has(secKey)) state.expandedSections.delete(secKey);
                    else state.expandedSections.add(secKey);
                    _renderAllViews();
                }
                return;
            }
            if (act === "set_story_window") {
                const days = Number(actBtn.getAttribute("data-window-days") || 7);
                const winDom = actBtn.getAttribute("data-domain") || "story";
                if (days && days !== state.storyWindowDays) {
                    state.storyWindowDays = days;
                    localStorage.setItem("rec_story_window_days", String(days));
                    await _refreshSingleDomain(winDom, true, state.currentDate);
                }
                return;
            }
            if (act === "refresh_domain") {
                const dom = actBtn.getAttribute("data-domain") || "story";
                await _refreshSingleDomain(dom, true, state.currentDate);
                return;
            }
            if (act === "open_domain_config") {
                const dom = actBtn.getAttribute("data-domain") || "story";
                state.configDomain = dom;
                localStorage.setItem("rec_config_domain", dom);
                if (state.config) _applyConfigToForm(state.config);
                state.asideCollapsed = false;
                localStorage.setItem("rec_aside_collapsed", "0");
                _applyAsideCollapsed();
                return;
            }

            const briefId = actBtn.getAttribute("data-brief-id") || "";
            const item = _findBriefItem(briefId);
            if (!item) return;

            if (act === "toggle_star") {
                const cur = _getItemEffectiveState(item);
                await _setBriefRowState(item, cur === "starred" ? "pending" : "starred");
            } else if (act === "toggle_skip") {
                const cur = _getItemEffectiveState(item);
                await _setBriefRowState(item, cur === "skipped" ? "pending" : "skipped");
            } else if (act === "text_split") {
                await _ingestSource(item, item.source, actBtn, "", "text_split");
            } else if (act === "detail_only") {
                await _ingestSource(item, item.source, actBtn, "", "detail_only");
            } else if (act === "video_extract") {
                await _startVideoExtract(item, actBtn);
            } else if (act === "open_fusion") {
                _openInFusion(item);
            } else if (act === "send_to_topic") {
                await _sendItemToTopic(item, actBtn);
            } else if (act === "open_sent_topic") {
                const sent = state.sentMap[item.brief_id] || item._sent_topic;
                if (sent && typeof window.openMyAccountTopic === "function") {
                    window.openMyAccountTopic(sent.account_id, sent.topic_id);
                } else {
                    _toast("未找到已送入的选题位置", "error");
                }
            } else if (act === "open_benchmark_orig") {
                const src = item.source || {};
                const bloggerName = src.blogger_name || (src.meta && src.meta.blogger_name) || String(src.source_label || "").replace(/^对标\s*·\s*/, "").trim();
                if (typeof window.openBenchmarkNoteOriginal === "function" && bloggerName) {
                    window.openBenchmarkNoteOriginal(bloggerName, src.item_id || "");
                } else {
                    _toast("未找到对应对标博主信息", "error");
                }
            }
            return;
        }

        const cardEl = e.target.closest("[data-open-card]");
        if (cardEl) {
            const bid = cardEl.getAttribute("data-open-card");
            const item = bid ? _findBriefItem(bid) : null;
            if (item) _openFulltextModal(item);
        }
    }

    async function _setBriefRowState(item, nextState) {
        const src = item.source || {};
        try {
            const resp = await _api("/api/recommendations/briefing/state", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    brief_date: state.currentDate,
                    brief_item_id: item.brief_id,
                    state: nextState,
                    item_key: src.item_key || "",
                    source_type: src.source_type || "",
                    meta: src.meta || {},
                }),
            });
            if (state.allData) {
                state.allData.item_states = resp.data?.item_states || state.allData.item_states || {};
                _renderAllViews();
            }
        } catch (e) {
            _toast(`状态更新失败: ${e.message}`, "error");
        }
    }

    async function _ingestSource(parentItem, srcObj, btn, customLabel = "", actionOverride = "") {
        const src = srcObj || {};
        const dom = src.domain || parentItem.domain || "knowledge";
        const action = actionOverride || (_isStoryDomain(dom) ? "text_split" : "detail_only");
        const prevText = btn.textContent;
        btn.disabled = true;
        btn.textContent = action === "detail_only" ? "收弹药..." : "拆解中...";
        try {
            const resp = await _api("/api/recommendations/ingest", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    item_type: src.source_type,
                    item_id: String(src.item_id),
                    action,
                    domain: dom,
                    engine: state.config?.auto_engine || "auto",
                    model: state.config?.auto_model || "",
                }),
            });
            const d = resp.data || {};
            const dec = d.decision || (action === "detail_only" ? "detail_only" : "new_motif");
            const detCnt = d.details_count ?? (d.details || []).length;
            if (dec === "skip") {
                _toast(`守门过滤跳过：${d.skip_reason || "无可用套路或细节"}`, "info");
                if (!customLabel) await _setBriefRowState(parentItem, "skipped");
            } else {
                src.already_ingested = true;
                if (d.motif && d.motif.id) src.matched_motif_id = Number(d.motif.id);
                const newDetIds = (d.details || []).map((x) => Number(x && x.id)).filter((n) => Number.isFinite(n) && n > 0);
                if (newDetIds.length) {
                    const prevIds = Array.isArray(src.ingested_material_ids) ? src.ingested_material_ids : [];
                    src.ingested_material_ids = Array.from(new Set([...prevIds, ...newDetIds]));
                }
                _toast(
                    dec === "detail_only"
                        ? `✅ 已存入弹药库 ${detCnt} 条细节`
                        : dec === "attach_existing"
                        ? `✅ 已挂入已有母题《${d.motif?.title || "母题"}》 + ${detCnt} 条细节`
                        : `✅ 已入库新母题《${d.motif?.title || customLabel || parentItem.title}》 + ${detCnt} 条细节`,
                    "success"
                );
                if (!customLabel) await _setBriefRowState(parentItem, "done");
                else _renderAllViews();
            }
        } catch (e) {
            _toast(`收库失败: ${e.message}`, "error");
            btn.disabled = false;
            btn.textContent = prevText;
        }
    }

    async function _startVideoExtract(item, btn) {
        const src = item.source || {};
        const statusEl = document.querySelector(`[data-job-status-for="${CSS.escape(item.brief_id)}"]`);
        btn.disabled = true;
        btn.textContent = "拉片中...";
        try {
            const resp = await _api("/api/recommendations/ingest", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    item_type: "benchmark",
                    item_id: String(src.item_id),
                    action: "video_extract",
                    domain: src.domain || item.domain || "story",
                    engine: state.config?.auto_engine || "auto",
                    model: state.config?.auto_model || "",
                }),
            });
            const jobId = resp.data?.job_id;
            if (!jobId) throw new Error("未返回拉片任务 ID");
            if (statusEl) {
                statusEl.style.display = "block";
                statusEl.textContent = `⏳ 正在执行视频抽帧拉片与两轮拆母题 (${jobId})...`;
            }
            _pollVideoExtractJob(jobId, item, btn, statusEl);
        } catch (e) {
            btn.disabled = false;
            btn.textContent = "🎬 拉片拆母题";
            _toast(`启动拉片失败: ${e.message}`, "error");
        }
    }

    function _pollVideoExtractJob(jobId, item, btn, statusEl) {
        if (state.activeJobs[item.brief_id]) clearInterval(state.activeJobs[item.brief_id]);
        const timer = setInterval(async () => {
            try {
                const resp = await _api(`/api/story-studio/jobs/${encodeURIComponent(jobId)}`);
                const job = resp.data || {};
                if (statusEl) {
                    statusEl.style.display = "block";
                    statusEl.textContent = `⏳ ${job.step || "处理中"} (${job.progress ?? 0}%)`;
                }
                if (job.status === "success") {
                    clearInterval(timer);
                    delete state.activeJobs[item.brief_id];
                    const res = job.result || {};
                    if (item.source) {
                        item.source.extracted_framework_id = res.framework?.id || 1;
                        item.source.needs_video_extract = false;
                    }
                    await _setBriefRowState(item, "done");
                    _toast("✅ 视频拉片与两轮母题拆解完成！", "success");
                } else if (job.status === "failed") {
                    clearInterval(timer);
                    delete state.activeJobs[item.brief_id];
                    if (statusEl) statusEl.textContent = `❌ 拉片失败：${job.error || "未知错误"}`;
                    btn.disabled = false;
                    btn.textContent = "🎬 重试拉片";
                    _toast(`拉片失败: ${job.error || "未知错误"}`, "error");
                }
            } catch {
                clearInterval(timer);
                delete state.activeJobs[item.brief_id];
                btn.disabled = false;
                btn.textContent = "🎬 拉片拆母题";
            }
        }, 2500);
        state.activeJobs[item.brief_id] = timer;
    }

    function _openInFusion(item) {
        if (!window.StoryStudio || typeof window.StoryStudio.openPrefilledFusion !== "function") {
            _toast("故事工坊模块尚未加载", "error");
            return;
        }
        const src = item.source || {};
        const collected = [src.matched_motif_id, ...(Array.isArray(src.ingested_material_ids) ? src.ingested_material_ids : [])]
            .map((x) => Number(x))
            .filter((n) => Number.isFinite(n) && n > 0);
        window.StoryStudio.openPrefilledFusion({
            frameworkId: src.extracted_framework_id || 0,
            materialIds: Array.from(new Set(collected)),
            domain: item.domain || src.domain || "story",
            customIdea: `选题「${item.title}」：局面（${item.before_text || ""}）→ 落点（${item.after_text || ""}）。`,
        });
    }

    async function _sendItemToTopic(item, btn, overrideAccountId = 0) {
        const dom = item.domain || "knowledge";
        const domCfg = (state.config?.domain_configs || {})[dom] || {};
        const accounts = state.bindingOptions.topic_accounts || [];
        let accountId = Number(overrideAccountId || domCfg.default_topic_account_id || 0);
        if (!accountId && accounts.length === 1) accountId = Number(accounts[0].id);
        if (!accountId) {
            if (!accounts.length) {
                _toast("暂无目标选题库，请先去「选题与成稿库」新建一个选题库", "error");
                return;
            }
            _toast("当前类目尚未绑定默认选题库，请在弹窗中选择目标选题库", "info");
            _openFulltextModal(item, true);
            return;
        }

        const src = item.source || {};
        const prevText = btn ? btn.textContent : "";
        if (btn) {
            btn.disabled = true;
            btn.textContent = "送入中...";
        }
        try {
            const resp = await _api("/api/recommendations/send-to-topic", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    account_id: accountId,
                    title: item.title || "",
                    before_text: item.before_text || "",
                    after_text: item.after_text || "",
                    why_today: item.why_today || "",
                    source_type: src.source_type || "",
                    item_id: String(src.item_id || ""),
                    item_key: src.item_key || "",
                    source_label: src.source_label || "",
                    url: src.url || "",
                    full_content: src.full_content || "",
                    brief_date: state.currentDate,
                    brief_item_id: item.brief_id,
                    domain: dom,
                }),
            });
            const d = resp.data || {};
            item._sent_topic = d;
            state.sentMap[item.brief_id] = d;
            _toast(`🚀 已送入「${d.account_name || "选题库"}」选题池`, "success");
            await _setBriefRowState(item, "done");
            if (state.modalItem && state.modalItem.brief_id === item.brief_id) {
                _openFulltextModal(item);
            }
        } catch (e) {
            _toast(`送进选题库失败: ${e.message}`, "error");
            if (btn) {
                btn.disabled = false;
                btn.textContent = prevText;
            }
        }
    }

    function _openFulltextModal(item, focusAccountPicker = false) {
        const modal = document.getElementById("rec-fulltext-modal");
        if (!modal || !item) return;
        state.modalItem = item;
        const src = item.source || {};
        const isStory = _isStoryDomain(item.domain);

        const metaEl = document.getElementById("rec-ft-meta");
        const titleEl = document.getElementById("rec-ft-title");
        const contrastEl = document.getElementById("rec-ft-contrast");
        const mediaEl = document.getElementById("rec-ft-media");
        const bodyEl = document.getElementById("rec-ft-body");
        const actionsEl = document.getElementById("rec-ft-actions");

        if (metaEl) {
            metaEl.textContent = [_getDomainLabel(item.domain), src.source_label || src.source_type, src.metrics_text].filter(Boolean).join(" · ");
        }
        if (titleEl) titleEl.textContent = item.title || "无标题";
        if (contrastEl) {
            contrastEl.innerHTML = `
                <div><strong>推荐理由：</strong>${_esc(item.why_today || "—")}</div>
                <div style="margin-top:0.35rem;"><span class="rec-contrast-tag">${isStory ? "局面" : "以前"}</span> ${_esc(item.before_text || "—")}</div>
                <div style="margin-top:0.25rem;"><span class="rec-contrast-tag is-after">${isStory ? "落点" : "这样"}</span> ${_esc(item.after_text || "—")}</div>
            `;
        }
        if (mediaEl) {
            if (src.media_url) {
                mediaEl.style.display = "block";
                mediaEl.innerHTML = `<img src="${_esc(src.media_url)}" alt="" onerror="this.parentElement.style.display='none';">`;
            } else {
                mediaEl.style.display = "none";
                mediaEl.innerHTML = "";
            }
        }
        if (bodyEl) {
            bodyEl.textContent = src.full_content || item.why_today || "暂无完整正文缓存，可点击下方「原链接 ↗」查看。";
        }
        if (actionsEl) {
            const parts = [];
            const sentInfo = state.sentMap[item.brief_id] || item._sent_topic;
            if (!isStory) {
                const domCfg = (state.config?.domain_configs || {})[item.domain || "knowledge"] || {};
                const defaultAcc = String(domCfg.default_topic_account_id || "");
                const accounts = state.bindingOptions.topic_accounts || [];
                if (accounts.length) {
                    const opts = accounts.map((a) => `<option value="${_esc(a.id)}" ${String(a.id) === defaultAcc ? "selected" : ""}>${_esc(a.name)}</option>`).join("");
                    parts.push(`<select id="rec-ft-account-select" class="rec-ft-select" aria-label="选择目标选题库">${opts}</select>`);
                }
                parts.push(`<button type="button" class="btn-primary rec-btn-sm" data-modal-act="send_to_topic">🚀 送进该选题库</button>`);
                parts.push(`<button type="button" class="btn-secondary rec-btn-sm" data-modal-act="detail_only" ${src.already_ingested ? "disabled" : ""}>${src.already_ingested ? "✓ 已存弹药" : "📥 顺手存弹药"}</button>`);
                if (sentInfo) {
                    parts.push(`<button type="button" class="btn-text rec-jump-topic-btn" data-modal-act="open_sent_topic">已送入「${_esc(sentInfo.account_name)}」· 去写终稿 →</button>`);
                }
            } else {
                if (src.source_type === "benchmark" && src.needs_video_extract) {
                    parts.push('<button type="button" class="btn-primary rec-btn-sm" data-modal-act="video_extract">🎬 拉片拆母题</button>');
                } else if (!src.already_ingested && src.source_type !== "benchmark") {
                    parts.push('<button type="button" class="btn-primary rec-btn-sm" data-modal-act="text_split">📥 拆解并入库</button>');
                } else {
                    parts.push('<button type="button" class="btn-primary rec-btn-sm" data-modal-act="open_fusion">⚡ 去融合改写</button>');
                }
                if (src.source_type === "benchmark") {
                    parts.push('<button type="button" class="btn-secondary rec-btn-sm" data-modal-act="open_benchmark_orig">跳转对标库查看原文 →</button>');
                }
            }
            if (src.url) {
                parts.push(`<a href="${_esc(src.url)}" target="_blank" rel="noopener noreferrer" class="btn-text rec-ext-link">原链接 ↗</a>`);
            }
            actionsEl.innerHTML = parts.join(" ");
        }

        modal.style.display = "flex";
        if (focusAccountPicker) {
            const sel = document.getElementById("rec-ft-account-select");
            if (sel) sel.focus();
        }
    }

    function _closeFulltextModal() {
        const modal = document.getElementById("rec-fulltext-modal");
        if (modal) modal.style.display = "none";
        state.modalItem = null;
    }

    async function _onModalActionClick(e) {
        const btn = e.target.closest("[data-modal-act]");
        if (!btn || !state.modalItem) return;
        const item = state.modalItem;
        const act = btn.getAttribute("data-modal-act");
        if (act === "send_to_topic") {
            const sel = document.getElementById("rec-ft-account-select");
            await _sendItemToTopic(item, btn, Number(sel?.value || 0));
        } else if (act === "detail_only") {
            await _ingestSource(item, item.source, btn, "", "detail_only");
        } else if (act === "text_split") {
            await _ingestSource(item, item.source, btn, "", "text_split");
        } else if (act === "video_extract") {
            _closeFulltextModal();
            await _startVideoExtract(item, btn);
        } else if (act === "open_fusion") {
            _closeFulltextModal();
            _openInFusion(item);
        } else if (act === "open_sent_topic") {
            const sent = state.sentMap[item.brief_id] || item._sent_topic;
            _closeFulltextModal();
            if (sent && typeof window.openMyAccountTopic === "function") {
                window.openMyAccountTopic(sent.account_id, sent.topic_id);
            }
        } else if (act === "open_benchmark_orig") {
            const src = item.source || {};
            const bloggerName = src.blogger_name || (src.meta && src.meta.blogger_name) || String(src.source_label || "").replace(/^对标\s*·\s*/, "").trim();
            _closeFulltextModal();
            if (typeof window.openBenchmarkNoteOriginal === "function" && bloggerName) {
                window.openBenchmarkNoteOriginal(bloggerName, src.item_id || "");
            }
        }
    }

    function _stepIssue(delta) {
        const avail = (state.allData?.available_dates || []).map((x) => x.date);
        const curIdx = avail.indexOf(state.currentDate);
        const nextIdx = curIdx + delta;
        if (nextIdx >= 0 && nextIdx < avail.length) {
            loadAllBriefings(avail[nextIdx]);
        }
    }

    async function handleRegenerateCurrent() {
        const btn = document.getElementById("rec-btn-regenerate");
        if (btn) btn.disabled = true;
        try {
            if (state.activeFilter === "all") {
                const order = state.allData?.domains_order || ["story", "knowledge", "business", "commentary"];
                for (const dom of order) {
                    await _refreshSingleDomain(dom, true, state.currentDate);
                }
                _toast("已重新生成全部启用赛道早报！", "success");
            } else {
                await _refreshSingleDomain(state.activeFilter, true, state.currentDate);
                _toast(`已重新生成【${_getDomainLabel(state.activeFilter)}】早报！`, "success");
            }
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function handleSaveConfig() {
        const btn = document.getElementById("rec-btn-save-config");
        if (btn) btn.disabled = true;
        const targetDom = state.configDomain || "story";
        try {
            const boundBloggerIds = Array.from(document.querySelectorAll('#rec-bound-bloggers input[type="checkbox"]:checked'))
                .map((el) => Number(el.value))
                .filter((n) => Number.isFinite(n) && n > 0);
            const boundXListIds = Array.from(document.querySelectorAll('#rec-bound-x-lists input[type="checkbox"]:checked'))
                .map((el) => String(el.value || "").trim())
                .filter(Boolean);
            const defaultTopicAccId = Number(document.getElementById("rec-default-topic-account")?.value || 0);
            const freshDays = Number(document.getElementById("rec-freshness-days")?.value || 7);

            const payload = {
                domain: targetDom,
                domain_config: {
                    enabled: Boolean(document.getElementById("rec-dom-enabled")?.checked),
                    weight_benchmark: Number(document.getElementById("rec-w-benchmark")?.value || 40),
                    weight_trending: Number(document.getElementById("rec-w-trending")?.value || 30),
                    weight_x: Number(document.getElementById("rec-w-x")?.value || 30),
                    boost_keywords: document.getElementById("rec-boost-keywords")?.value || "",
                    block_keywords: document.getElementById("rec-block-keywords")?.value || "",
                    min_viral_multiple: Number(document.getElementById("rec-min-viral-mult")?.value || 1.2),
                    freshness_days: freshDays,
                    half_life_days: Number(document.getElementById("rec-half-life-days")?.value || 7),
                    auto_text_ingest_enabled: Boolean(document.getElementById("rec-auto-text-enabled")?.checked),
                    auto_text_daily_limit: Number(document.getElementById("rec-auto-text-limit")?.value || 3),
                    auto_video_extract_enabled: Boolean(document.getElementById("rec-auto-video-enabled")?.checked),
                    auto_video_daily_limit: Number(document.getElementById("rec-auto-video-limit")?.value || 1),
                    bound_blogger_ids: boundBloggerIds,
                    bound_x_list_ids: boundXListIds,
                    default_topic_account_id: defaultTopicAccId,
                },
                auto_engine: document.getElementById("rec-auto-engine")?.value || "auto",
                auto_model: document.getElementById("rec-auto-model")?.value || "",
            };
            const resp = await _api("/api/recommendations/config", {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            state.config = resp.data || state.config;
            if (_isStoryDomain(targetDom) && freshDays > 0) {
                state.storyWindowDays = freshDays;
                localStorage.setItem("rec_story_window_days", String(freshDays));
            }
            _applyConfigToForm(state.config);
            _renderAllViews();
            _toast(`已保存【${_getDomainLabel(targetDom)}】数据源绑定与算法配置，可点击该赛道「↻ 重刷本类目」立即生效。`, "success");
        } catch (e) {
            _toast(`保存配置失败: ${e.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function handleClearFeedback() {
        if (!confirm("确定清空过往所有 ★/跳过 偏好记忆吗？")) return;
        try {
            await _api("/api/recommendations/feedback", { method: "DELETE" });
            _toast("已清空偏好学习记忆。", "info");
            await loadAllBriefings(state.currentDate);
        } catch (e) {
            _toast(`清空失败: ${e.message}`, "error");
        }
    }

    async function handleManualAutoRun() {
        const btn = document.getElementById("rec-btn-auto-run");
        if (btn) btn.disabled = true;
        try {
            const resp = await _api("/api/recommendations/auto-run", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ force_text: false, force_video: false }),
            });
            _toast(resp.data?.message || "已在后台启动一轮守门拆解", "info");
            setTimeout(() => loadConfig(), 6000);
        } catch (e) {
            _toast(`触发自动拆解失败: ${e.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    // ----------------------------------------------------------
    // 可插拔赛道管理弹窗（新增 / 编辑 / 轨道切换 / 色标 / 排序 / 删除归并 / 重判缓存）
    // ----------------------------------------------------------

    async function _openDomainManagerModal() {
        const modal = document.getElementById("rec-domain-mgr-modal");
        if (!modal) return;
        modal.style.display = "flex";
        await _loadAllDomainsForModal();
    }

    function _closeDomainManagerModal() {
        const modal = document.getElementById("rec-domain-mgr-modal");
        if (modal) modal.style.display = "none";
    }

    async function _loadAllDomainsForModal(preferredId = "") {
        try {
            const resp = await _api("/api/story-studio/domains?include_disabled=true");
            state.dmDomains = Array.isArray(resp.data) ? resp.data : [];
            _renderDomainManagerList();
            const pickId = preferredId || state.dmSelectedId || (state.dmDomains[0]?.id || "");
            const targetObj = state.dmDomains.find((d) => d.id === pickId) || state.dmDomains[0] || null;
            _selectDomainFormItem(targetObj);
        } catch (e) {
            _toast(`加载赛道列表失败: ${e.message}`, "error");
        }
    }

    function _renderDomainManagerList() {
        const listEl = document.getElementById("rec-dm-list");
        const warnEl = document.getElementById("rec-dm-warn");
        const list = state.dmDomains || [];
        const enabledCount = list.filter((d) => d.enabled).length;

        if (warnEl) {
            if (enabledCount > 6) {
                warnEl.style.display = "block";
                warnEl.textContent = `当前已启用 ${enabledCount} 个赛道。超过 6 个时 AI 判类容易交叉打架且耗时较长，建议停用暂不做的赛道。`;
            } else {
                warnEl.style.display = "none";
                warnEl.textContent = "";
            }
        }

        if (!listEl) return;
        if (!list.length) {
            listEl.innerHTML = '<div class="empty-state-box">暂无赛道，请点击右上角「+ 新增赛道」。</div>';
            return;
        }
        listEl.innerHTML = list
            .map((d, idx) => {
                const isSel = state.dmSelectedId === d.id;
                const trackName = d.track === "story" ? "故事拉片轨" : "口播快车道";
                return `
                    <div class="rec-dm-row ${isSel ? "is-selected" : ""} ${d.enabled ? "" : "is-disabled"}" data-dm-select="${_esc(d.id)}">
                        <span class="rec-dm-swatch" style="background:${_esc(d.accent_color || "#4A5568")}"></span>
                        <div class="rec-dm-row-main">
                            <div class="rec-dm-row-name">${_esc(d.name)}</div>
                            <div class="rec-dm-row-sub">
                                <span>${_esc(trackName)}</span>
                                <span>·</span>
                                <span>${d.enabled ? "已启用" : "已停用"}</span>
                                ${d.is_builtin ? "<span>· 内置</span>" : ""}
                            </div>
                        </div>
                        <div class="rec-dm-row-actions">
                            <button type="button" class="rec-dm-mini-btn" data-dm-act="move_up" data-dm-id="${_esc(d.id)}" ${idx === 0 ? "disabled" : ""} title="上移">↑</button>
                            <button type="button" class="rec-dm-mini-btn" data-dm-act="move_down" data-dm-id="${_esc(d.id)}" ${idx === list.length - 1 ? "disabled" : ""} title="下移">↓</button>
                            <button type="button" class="rec-dm-mini-btn" data-dm-act="toggle_enable" data-dm-id="${_esc(d.id)}" title="${d.enabled ? "点击停用" : "点击启用"}">${d.enabled ? "开" : "关"}</button>
                        </div>
                    </div>
                `;
            })
            .join("");
    }

    function _renderColorSwatches() {
        const box = document.getElementById("rec-dm-colors");
        if (!box) return;
        const activeColor = String(state.dmSelectedColor || "#2D7A5E").toUpperCase();
        box.innerHTML = ACCENT_COLOR_PRESETS.map(
            (p) => `
            <button type="button" class="rec-dm-color-btn ${p.color.toUpperCase() === activeColor ? "is-active" : ""}" data-dm-color="${_esc(p.color)}">
                <span class="rec-dm-color-chip" style="background:${_esc(p.color)}"></span>
                <span>${_esc(p.name)}</span>
            </button>
        `
        ).join("");
    }

    function _selectDomainFormItem(domObj) {
        const editIdEl = document.getElementById("rec-dm-editing-id");
        const modeEl = document.getElementById("rec-dm-form-mode");
        const badgeEl = document.getElementById("rec-dm-id-badge");
        const nameEl = document.getElementById("rec-dm-name");
        const descEl = document.getElementById("rec-dm-desc");
        const trackStoryEl = document.getElementById("rec-dm-track-story");
        const trackTalkEl = document.getElementById("rec-dm-track-talk");
        const enabledEl = document.getElementById("rec-dm-enabled");
        const delBox = document.getElementById("rec-dm-delete-box");
        const migSel = document.getElementById("rec-dm-migrate-to");

        if (!domObj) {
            state.dmSelectedId = "";
            if (editIdEl) editIdEl.value = "";
            if (modeEl) modeEl.textContent = "新增自定义赛道";
            if (badgeEl) badgeEl.textContent = "保存时自动分配 ID";
            if (nameEl) nameEl.value = "";
            if (descEl) descEl.value = "";
            if (trackTalkEl) trackTalkEl.checked = true;
            if (enabledEl) enabledEl.checked = true;
            state.dmSelectedColor = ACCENT_COLOR_PRESETS[(state.dmDomains.length || 0) % ACCENT_COLOR_PRESETS.length].color;
            if (delBox) delBox.style.display = "none";
        } else {
            state.dmSelectedId = domObj.id;
            if (editIdEl) editIdEl.value = domObj.id;
            if (modeEl) modeEl.textContent = `编辑赛道 · ${domObj.name}`;
            if (badgeEl) badgeEl.textContent = `${domObj.id}${domObj.is_builtin ? " · 内置" : " · 自定义"}`;
            if (nameEl) nameEl.value = domObj.name || "";
            if (descEl) descEl.value = domObj.description || "";
            if (domObj.track === "story" && trackStoryEl) trackStoryEl.checked = true;
            else if (trackTalkEl) trackTalkEl.checked = true;
            if (enabledEl) enabledEl.checked = domObj.enabled !== false;
            state.dmSelectedColor = domObj.accent_color || (domObj.track === "story" ? "#9E3B2B" : "#4A5568");
            if (delBox) {
                if (domObj.is_builtin) {
                    delBox.style.display = "none";
                } else {
                    delBox.style.display = "flex";
                    if (migSel) {
                        const others = (state.dmDomains || []).filter((d) => d.id !== domObj.id);
                        migSel.innerHTML = others
                            .map((d) => `<option value="${_esc(d.id)}">${_esc(d.name)}</option>`)
                            .join("");
                    }
                }
            }
        }
        _renderDomainManagerList();
        _renderColorSwatches();
    }

    function _onDomainColorClick(e) {
        const btn = e.target.closest("[data-dm-color]");
        if (!btn) return;
        state.dmSelectedColor = btn.getAttribute("data-dm-color") || "#2D7A5E";
        _renderColorSwatches();
    }

    async function _onDomainListClick(e) {
        const actBtn = e.target.closest("[data-dm-act]");
        if (actBtn) {
            e.stopPropagation();
            const act = actBtn.getAttribute("data-dm-act");
            const domId = actBtn.getAttribute("data-dm-id");
            if (!domId) return;
            if (act === "move_up") await _swapDomainOrder(domId, -1);
            else if (act === "move_down") await _swapDomainOrder(domId, 1);
            else if (act === "toggle_enable") await _toggleDomainEnabledQuick(domId);
            return;
        }
        const rowEl = e.target.closest("[data-dm-select]");
        if (rowEl) {
            const domId = rowEl.getAttribute("data-dm-select");
            const domObj = (state.dmDomains || []).find((d) => d.id === domId);
            if (domObj) _selectDomainFormItem(domObj);
        }
    }

    async function _swapDomainOrder(domId, delta) {
        const list = state.dmDomains || [];
        const idx = list.findIndex((d) => d.id === domId);
        const swapIdx = idx + delta;
        if (idx < 0 || swapIdx < 0 || swapIdx >= list.length) return;

        const nextList = [...list];
        const tmp = nextList[idx];
        nextList[idx] = nextList[swapIdx];
        nextList[swapIdx] = tmp;

        try {
            await Promise.all(
                nextList.map((d, i) =>
                    _api(`/api/story-studio/domains/${encodeURIComponent(d.id)}`, {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            id: d.id,
                            name: d.name,
                            description: d.description || "",
                            sort_order: (i + 1) * 10,
                            enabled: Boolean(d.enabled),
                            track: d.track || "talk",
                            accent_color: d.accent_color || "",
                        }),
                    })
                )
            );
            await _loadAllDomainsForModal(domId);
            await _syncDashboardAfterDomainChange();
        } catch (err) {
            _toast(`调整顺序失败: ${err.message}`, "error");
        }
    }

    async function _toggleDomainEnabledQuick(domId) {
        const domObj = (state.dmDomains || []).find((d) => d.id === domId);
        if (!domObj) return;
        const nextEnabled = !domObj.enabled;
        try {
            await _api(`/api/story-studio/domains/${encodeURIComponent(domId)}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    id: domObj.id,
                    name: domObj.name,
                    description: domObj.description || "",
                    sort_order: domObj.sort_order ?? 100,
                    enabled: nextEnabled,
                    track: domObj.track || "talk",
                    accent_color: domObj.accent_color || "",
                }),
            });
            _toast(`已${nextEnabled ? "启用" : "停用"}赛道「${domObj.name}」`, "success");
            await _loadAllDomainsForModal(domId);
            await _syncDashboardAfterDomainChange();
        } catch (err) {
            _toast(`状态切换失败: ${err.message}`, "error");
        }
    }

    async function _handleSaveDomainForm(e) {
        e.preventDefault();
        const saveBtn = document.getElementById("rec-dm-save");
        const editingId = String(document.getElementById("rec-dm-editing-id")?.value || "").trim();
        const name = String(document.getElementById("rec-dm-name")?.value || "").trim();
        const description = String(document.getElementById("rec-dm-desc")?.value || "").trim();
        const track = document.querySelector('input[name="rec-dm-track"]:checked')?.value || "talk";
        const enabled = Boolean(document.getElementById("rec-dm-enabled")?.checked);
        const accent_color = state.dmSelectedColor || (track === "story" ? "#9E3B2B" : "#4A5568");

        if (!name) {
            _toast("请填写赛道名称", "error");
            return;
        }
        if (saveBtn) saveBtn.disabled = true;
        try {
            const existing = editingId ? (state.dmDomains || []).find((d) => d.id === editingId) : null;
            const url = editingId ? `/api/story-studio/domains/${encodeURIComponent(editingId)}` : "/api/story-studio/domains";
            const resp = await _api(url, {
                method: editingId ? "PUT" : "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    id: editingId,
                    name,
                    description,
                    track,
                    accent_color,
                    enabled,
                    sort_order: existing ? existing.sort_order : undefined,
                }),
            });
            const saved = resp.data || {};
            _toast(`赛道「${saved.name || name}」已保存！${!editingId ? "（新建赛道建议在左侧绑定对标源或点「重判近7天分类缓存」）" : ""}`, "success");
            await _loadAllDomainsForModal(saved.id || editingId);
            await _syncDashboardAfterDomainChange();
        } catch (err) {
            _toast(`保存赛道失败: ${err.message}`, "error");
        } finally {
            if (saveBtn) saveBtn.disabled = false;
        }
    }

    async function _handleDeleteCustomDomain() {
        const editingId = String(document.getElementById("rec-dm-editing-id")?.value || "").trim();
        if (!editingId) return;
        const domObj = (state.dmDomains || []).find((d) => d.id === editingId);
        const migrateTo = String(document.getElementById("rec-dm-migrate-to")?.value || "story").trim();
        if (!confirm(`确定删除自定义赛道「${domObj?.name || editingId}」吗？其名下已拆解素材与框架会自动归并到所选保留赛道，不会丢失。`)) return;
        try {
            const resp = await _api(
                `/api/story-studio/domains/${encodeURIComponent(editingId)}?migrate_to=${encodeURIComponent(migrateTo)}`,
                { method: "DELETE" }
            );
            const st = resp.data || {};
            _toast(`已删除赛道（已归并素材 ${st.materials || 0} / 框架 ${st.frameworks || 0}）`, "success");
            state.dmSelectedId = "";
            await _loadAllDomainsForModal();
            await _syncDashboardAfterDomainChange();
        } catch (err) {
            _toast(`删除失败: ${err.message}`, "error");
        }
    }

    async function _handleReclassifyCache() {
        if (!confirm("确定清除最近 7 天未手动锁定的 AI 判类缓存吗？下一次生成/刷新早报时将按当前全部赛道重新分流（手动绑定的对标博主/X List 不受影响）。")) return;
        const btn = document.getElementById("rec-dm-btn-reclassify");
        if (btn) btn.disabled = true;
        try {
            const resp = await _api("/api/recommendations/reclassify-cache", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ days: 7 }),
            });
            const cleared = resp.data?.cleared || 0;
            _toast(`已清理近 7 天 ${cleared} 条自动判类缓存，可点「重刷本类目」或「重刷当前」按新赛道重新分流。`, "success");
        } catch (err) {
            _toast(`清理缓存失败: ${err.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function _syncDashboardAfterDomainChange() {
        await loadConfig();
        await loadAllBriefings(state.currentDate);
    }

    async function initOrRefresh() {
        _bindEventsOnce();
        _applyAsideCollapsed();
        if (!state.initialized) {
            state.initialized = true;
            await loadConfig();
            await _loadMeta();
        }
        await loadAllBriefings(state.currentDate);
    }

    window.RecommendationsBoard = {
        initOrRefresh,
        loadAllBriefings,
        loadBriefing: (d = "", r = false, dom = "") => (dom ? _refreshSingleDomain(dom, r, d) : loadAllBriefings(d)),
        loadConfig,
    };
})();
