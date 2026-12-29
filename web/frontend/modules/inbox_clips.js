/**
 * web/frontend/modules/inbox_clips.js
 * 核心职责：全局「⚡ 快捷投喂」弹窗与「对标灵感 → 单条灵感库」交互模块。
 * 主要功能：
 * 1. 全局快捷投喂弹窗（#modal-quick-feed）：粘贴分享口令自动识别「单条视频」或「博主主页」，
 *    支持中文多选分类（好开头[切前15秒] / 好故事 / 好创意 / 好选题 / 仅收藏）、手打标签（带历史快选）、备注与自动拆解开关。
 * 2. 单条灵感库（#inbox-clips-root）：两排筛选（固定类型 + 动态手打标签汇总）、关键词搜索、
 *    独立 AI 引擎/模型选择器（复用 /api/story-studio/engines 并持久化到 localStorage）、
 *    关键帧拼图缩略图展示、原地多选编辑分类/标签/备注、轮询 AI 拆解结果、已拉片态展示与直达报告、转存细节库、
 *    仅对勾选「好选题」的条目开放目标选题库选择并结合对标账号 AI 改写推入、以及一键关注作者。
 */

(function () {
    const KIND_META = {
        all: { label: "全部" },
        hook: { label: "⚡ 好开头" },
        story: { label: "🎬 好故事" },
        idea: { label: "💡 好创意" },
        topic: { label: "🎯 好选题" },
        ai_pick: { label: "🤖 AI找的" },
        inbox: { label: "📌 仅收藏" },
    };

    const EDITABLE_KINDS = [
        { key: "hook", label: "⚡ 好开头" },
        { key: "story", label: "🎬 好故事" },
        { key: "idea", label: "💡 好创意" },
        { key: "topic", label: "🎯 好选题" },
        { key: "ai_pick", label: "🤖 AI找的" },
    ];

    const state = {
        kind: "all",
        tag: "",
        q: "",
        items: [],
        counts: { all: 0, hook: 0, story: 0, idea: 0, topic: 0, ai_pick: 0, inbox: 0 },
        allTags: [],
        pendingTranscribeCount: 0,
        topicAccounts: [],
        topicAccountsLoaded: false,
        selectedTargetAcc: {},
        detectedKind: "unknown", // unknown | video | blogger
        selectedModes: ["好开头"],
        detectTimer: null,
        editingId: "",
        activeJobs: {},
        enginesMeta: null,
        selectedEngine: localStorage.getItem("inbox_clips_ai_engine") || "auto",
        selectedModel: localStorage.getItem("inbox_clips_ai_model") || "",
    };

    function _esc(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function _toast(msg, type = "info") {
        if (typeof window.showToast === "function") {
            window.showToast(msg, type);
        } else {
            console.log(`[InboxClips:${type}] ${msg}`);
        }
    }

    async function _api(url, opts = {}) {
        const resp = await fetch(url, opts);
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
        }
        return data;
    }

    function _fmtCount(n) {
        const v = Number(n || 0);
        if (v >= 10000) return `${(v / 10000).toFixed(1)}万`;
        return String(v);
    }

    // ----------------------------------------------------------
    // 全局「⚡ 快捷投喂」弹窗
    // ----------------------------------------------------------

    function openQuickFeedModal(prefillMode = "") {
        const modal = document.getElementById("modal-quick-feed");
        if (!modal) return;
        modal.style.display = "flex";
        if (prefillMode && ["好开头", "好故事", "好创意", "好选题", "AI找的", "仅收藏"].includes(prefillMode)) {
            state.selectedModes = [prefillMode];
        } else if (!state.selectedModes.length) {
            state.selectedModes = ["好开头"];
        }
        _syncModePills();
        _renderQuickFeedHistoryTags();
        const ta = document.getElementById("qf-input-text");
        if (ta) {
            setTimeout(() => ta.focus(), 60);
        }
    }

    function closeQuickFeedModal() {
        const modal = document.getElementById("modal-quick-feed");
        if (modal) modal.style.display = "none";
    }

    function _syncModePills() {
        document.querySelectorAll(".qf-mode-pill").forEach((btn) => {
            const m = btn.getAttribute("data-qf-mode") || "";
            btn.classList.toggle("active", state.selectedModes.includes(m));
        });
    }

    function _toggleQuickFeedMode(mode) {
        if (!mode) return;
        if (mode === "仅收藏") {
            state.selectedModes = ["仅收藏"];
        } else {
            const next = state.selectedModes.filter((x) => x !== "仅收藏");
            const idx = next.indexOf(mode);
            if (idx >= 0) {
                next.splice(idx, 1);
            } else {
                next.push(mode);
            }
            state.selectedModes = next.length ? next : ["仅收藏"];
        }
        _syncModePills();
        _syncVideoSubmitLabel();
    }

    function _renderQuickFeedHistoryTags() {
        const wrap = document.getElementById("qf-history-tags");
        if (!wrap) return;
        if (!state.allTags.length) {
            wrap.innerHTML = `<span class="inbox-muted">暂无历史标签，直接输入框手打（逗号/空格分隔）</span>`;
            return;
        }
        wrap.innerHTML = state.allTags
            .slice(0, 14)
            .map(
                (t) =>
                    `<button type="button" class="inbox-tag-chip is-picker" data-qf-pick-tag="${_esc(t.tag)}">#${_esc(t.tag)} <small>${t.count}</small></button>`
            )
            .join("");
        wrap.querySelectorAll("[data-qf-pick-tag]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const tg = btn.getAttribute("data-qf-pick-tag") || "";
                const inp = document.getElementById("qf-tags-input");
                if (!inp || !tg) return;
                const cur = inp.value
                    .split(/[,，、;\s]+/)
                    .map((x) => x.replace(/^#/, "").trim())
                    .filter(Boolean);
                if (!cur.includes(tg)) cur.push(tg);
                inp.value = cur.join("，");
            });
        });
    }

    function _syncVideoSubmitLabel() {
        const submitBtn = document.getElementById("qf-btn-submit");
        if (!submitBtn || state.detectedKind !== "video") return;
        const doAuto = Boolean(document.getElementById("qf-auto-analyze")?.checked);
        const modes = state.selectedModes;
        const isOnlyInbox = modes.length === 1 && modes[0] === "仅收藏";
        if (!doAuto || isOnlyInbox) {
            submitBtn.textContent = "仅保存灵感";
            return;
        }
        const hasHook = modes.includes("好开头");
        const hasTopic = modes.includes("好选题");
        const hasStory = modes.includes("好故事");
        const hasIdea = modes.includes("好创意");
        if (hasStory && hasIdea) {
            submitBtn.textContent = hasTopic ? "抓评 + 全片抽帧：拉片与拆脑洞" : "全片抽帧：拉片 + 拆脑洞";
        } else if (hasStory || hasIdea) {
            submitBtn.textContent = hasTopic ? "抓评 + 全片抽帧拉片" : "全片抽帧拉片";
        } else if (hasHook && hasTopic) {
            submitBtn.textContent = "抓评入队 + 切前15秒拆解";
        } else if (hasTopic) {
            submitBtn.textContent = "抓热评并入转录队列";
        } else {
            submitBtn.textContent = "切前15秒并拆开头";
        }
    }

    function _updateDetectUI(info) {
        const badge = document.getElementById("qf-detect-badge");
        const videoFields = document.getElementById("qf-video-fields");
        const bloggerFields = document.getElementById("qf-blogger-fields");
        const submitBtn = document.getElementById("qf-btn-submit");

        const kind = (info && info.kind) || "unknown";
        state.detectedKind = kind;

        if (!badge) return;
        if (kind === "video") {
            badge.className = "qf-detect-badge is-video";
            badge.textContent = "🎬 识别为：抖音单条视频";
            if (videoFields) videoFields.style.display = "block";
            if (bloggerFields) bloggerFields.style.display = "none";
            _syncVideoSubmitLabel();
        } else if (kind === "blogger") {
            badge.className = "qf-detect-badge is-blogger";
            badge.textContent = `👤 识别为：博主主页${info.platform ? `（${info.platform}）` : ""}`;
            if (videoFields) videoFields.style.display = "none";
            if (bloggerFields) bloggerFields.style.display = "block";
            if (submitBtn) submitBtn.textContent = "录入对标博主";
        } else {
            badge.className = "qf-detect-badge";
            badge.textContent = "粘贴链接或分享口令后自动识别";
            if (videoFields) videoFields.style.display = "block";
            if (bloggerFields) bloggerFields.style.display = "none";
            if (submitBtn) submitBtn.textContent = "立即投喂";
        }
    }

    function _scheduleDetectLink(text) {
        clearTimeout(state.detectTimer);
        const val = String(text || "").trim();
        if (!val || (!/https?:\/\//i.test(val) && !/^\d{15,22}$/.test(val))) {
            _updateDetectUI({ kind: "unknown" });
            return;
        }
        const badge = document.getElementById("qf-detect-badge");
        if (badge) {
            badge.className = "qf-detect-badge";
            badge.textContent = "正在识别链接类型...";
        }
        state.detectTimer = setTimeout(async () => {
            try {
                const res = await _api("/api/inbox/detect-link", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ text: val }),
                });
                _updateDetectUI(res.data || {});
            } catch (_) {
                _updateDetectUI({ kind: "unknown" });
            }
        }, 320);
    }

    async function handleQuickFeedSubmit(e) {
        e.preventDefault();
        const text = (document.getElementById("qf-input-text")?.value || "").trim();
        if (!text) {
            _toast("请先粘贴分享口令或链接", "error");
            return;
        }
        const btn = document.getElementById("qf-btn-submit");
        const origLabel = btn ? btn.textContent : "立即投喂";
        if (btn) {
            btn.disabled = true;
            btn.textContent = state.detectedKind === "video" ? "下载与入库中..." : "提交中...";
        }
        try {
            const isBlogger = state.detectedKind === "blogger";
            const url = isBlogger ? "/api/bloggers" : "/api/inbox/clip";
            const payload = isBlogger
                ? {
                    home_url: text,
                    name: (document.getElementById("qf-blogger-name")?.value || "").trim(),
                }
                : {
                    text,
                    mode: state.selectedModes.slice(),
                    tags: (document.getElementById("qf-tags-input")?.value || "").trim(),
                    note: (document.getElementById("qf-note-input")?.value || "").trim(),
                    auto_analyze: Boolean(document.getElementById("qf-auto-analyze")?.checked),
                    engine: state.selectedEngine || "auto",
                    model: state.selectedEngine === "auto" ? "" : (state.selectedModel || ""),
                };
            const res = await _api(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            _toast(res.message || "录入成功", "success");
            document.getElementById("qf-form")?.reset();
            _updateDetectUI({ kind: "unknown" });
            closeQuickFeedModal();

            if (!isBlogger) {
                await loadItems();
                if (typeof window.switchTab === "function") window.switchTab("bloggers");
                if (typeof window.switchBloggerSubTab === "function") window.switchBloggerSubTab("inbox");
            } else if (typeof window.loadBloggersList === "function") {
                window.loadBloggersList();
            }
        } catch (err) {
            _toast(`投喂失败：${err.message}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = origLabel;
            }
        }
    }

    function bindQuickFeedModal() {
        const openBtn = document.getElementById("btn-open-quick-feed");
        if (openBtn) openBtn.addEventListener("click", () => openQuickFeedModal());

        const closeBtn = document.getElementById("qf-btn-close");
        if (closeBtn) closeBtn.addEventListener("click", closeQuickFeedModal);

        const overlay = document.getElementById("modal-quick-feed");
        if (overlay) {
            overlay.addEventListener("click", (e) => {
                if (e.target === overlay) closeQuickFeedModal();
            });
        }

        const ta = document.getElementById("qf-input-text");
        if (ta) {
            ta.addEventListener("input", () => _scheduleDetectLink(ta.value));
            ta.addEventListener("paste", () => setTimeout(() => _scheduleDetectLink(ta.value), 50));
        }

        document.querySelectorAll(".qf-mode-pill").forEach((btn) => {
            btn.addEventListener("click", () => {
                _toggleQuickFeedMode(btn.getAttribute("data-qf-mode") || "");
            });
        });

        document.getElementById("qf-auto-analyze")?.addEventListener("change", _syncVideoSubmitLabel);

        const form = document.getElementById("qf-form");
        if (form) form.addEventListener("submit", handleQuickFeedSubmit);
    }

    // ----------------------------------------------------------
    // 「单条灵感库」列表、筛选、播放、拆解
    // ----------------------------------------------------------

    async function loadTopicAccounts() {
        try {
            const res = await _api("/api/my-accounts");
            state.topicAccounts = Array.isArray(res.accounts) ? res.accounts : [];
            state.topicAccountsLoaded = true;
        } catch (_) {
            state.topicAccounts = [];
        }
    }

    async function loadEngines(forceRefresh = false) {
        try {
            const res = await _api(`/api/story-studio/engines${forceRefresh ? "?refresh=true" : ""}`);
            state.enginesMeta = res.data || null;
            const engines = state.enginesMeta?.engines || [];
            if (state.selectedEngine !== "auto" && !engines.some((x) => x.id === state.selectedEngine)) {
                state.selectedEngine = "auto";
                state.selectedModel = "";
                localStorage.setItem("inbox_clips_ai_engine", "auto");
                localStorage.setItem("inbox_clips_ai_model", "");
            } else if (state.selectedEngine !== "auto") {
                const curEng = engines.find((x) => x.id === state.selectedEngine);
                const models = curEng?.models || [];
                if (state.selectedModel && !models.some((m) => m.id === state.selectedModel)) {
                    state.selectedModel = curEng?.default_model || models[0]?.id || "";
                    localStorage.setItem("inbox_clips_ai_model", state.selectedModel);
                }
            }
            if (forceRefresh) {
                _toast("已刷新可用引擎与模型列表", "success");
                renderInboxView();
            }
        } catch (err) {
            if (forceRefresh) _toast(`刷新模型列表失败：${err.message}`, "error");
        }
    }

    function _buildGroupedModelOptionsHtml(models) {
        if (!models || !models.length) {
            return `<option value="">默认模型</option>`;
        }
        const providers = [];
        const byProvider = new Map();
        models.forEach((m) => {
            const p = String(m?.provider || "").trim() || "默认服务商";
            if (!byProvider.has(p)) {
                byProvider.set(p, []);
                providers.push(p);
            }
            byProvider.get(p).push(m);
        });
        const hasRealProviders = providers.length > 1 || (providers.length === 1 && providers[0] !== "默认服务商");
        if (!hasRealProviders) {
            return models.map((m) => `<option value="${_esc(m.id)}">${_esc(m.label || m.id)}</option>`).join("");
        }
        return providers
            .map((p) => {
                const list = byProvider.get(p) || [];
                const visCnt = list.filter((x) => x.supports_images === true).length;
                const grpLabel = visCnt > 0 ? `${p}（${list.length} 个 · ${visCnt} 识图）` : `${p}（${list.length} 个）`;
                const opts = list.map((m) => `<option value="${_esc(m.id)}">${_esc(m.label || m.id)}</option>`).join("");
                return `<optgroup label="${_esc(grpLabel)}">${opts}</optgroup>`;
            })
            .join("");
    }

    function _syncInboxModelSelect() {
        const modSel = document.getElementById("inbox-ai-model");
        if (!modSel) return;
        if (state.selectedEngine === "auto") {
            modSel.innerHTML = `<option value="">跟随系统默认模型</option>`;
            modSel.disabled = true;
            return;
        }
        const eng = (state.enginesMeta?.engines || []).find((x) => x.id === state.selectedEngine);
        const models = eng?.models || [];
        modSel.disabled = false;
        modSel.innerHTML = _buildGroupedModelOptionsHtml(models);
        if (state.selectedModel && models.some((m) => m.id === state.selectedModel)) {
            modSel.value = state.selectedModel;
        } else if (eng?.default_model && models.some((m) => m.id === eng.default_model)) {
            state.selectedModel = eng.default_model;
            modSel.value = state.selectedModel;
            localStorage.setItem("inbox_clips_ai_model", state.selectedModel);
        } else if (models[0]?.id) {
            state.selectedModel = models[0].id;
            modSel.value = state.selectedModel;
            localStorage.setItem("inbox_clips_ai_model", state.selectedModel);
        }
    }

    function _renderEngineToolbarHtml() {
        const engines = state.enginesMeta?.engines || [];
        const engOptions = `<option value="auto" ${state.selectedEngine === "auto" ? "selected" : ""}>智能自动优选 (优先 agy → 降级 HTTP)</option>` +
            engines.map((eng) => `<option value="${_esc(eng.id)}" ${state.selectedEngine === eng.id ? "selected" : ""}>${_esc(eng.label)}</option>`).join("");
        return `
            <div class="inbox-tag-row" style="align-items:center; gap:0.5rem; flex-wrap:wrap; margin-top:0.45rem;">
                <span class="inbox-tag-label">拆解/拉片模型：</span>
                <select id="inbox-ai-engine" class="input-search" style="width:auto; min-width:190px; padding:0.25rem 0.5rem;">${engOptions}</select>
                <select id="inbox-ai-model" class="input-search" style="width:auto; min-width:190px; max-width:340px; padding:0.25rem 0.5rem;" ${state.selectedEngine === "auto" ? "disabled" : ""}><option value="">跟随系统默认模型</option></select>
                <button type="button" id="inbox-btn-refresh-engines" class="btn-text" title="刷新可用引擎与模型列表">↻ 刷新模型</button>
            </div>
        `;
    }

    async function loadItems() {
        const params = new URLSearchParams();
        if (state.kind && state.kind !== "all") params.set("kind", state.kind);
        if (state.tag) params.set("tag", state.tag);
        if (state.q.trim()) params.set("q", state.q.trim());
        try {
            const jobs = [
                _api(`/api/inbox/items${params.toString() ? `?${params.toString()}` : ""}`),
                loadTopicAccounts(),
            ];
            if (!state.enginesMeta) jobs.push(loadEngines(false));
            const [res] = await Promise.all(jobs);
            const data = res.data || {};
            state.items = data.items || [];
            state.counts = data.counts || { all: 0, hook: 0, story: 0, idea: 0, topic: 0, ai_pick: 0, inbox: 0 };
            state.allTags = data.all_tags || [];
            state.pendingTranscribeCount = Number(data.pending_transcribe_count || 0);
            renderInboxView();
            _renderQuickFeedHistoryTags();
        } catch (err) {
            _toast(`加载单条灵感库失败：${err.message}`, "error");
        }
    }

    function _getItemKinds(it) {
        if (Array.isArray(it.inbox_kinds) && it.inbox_kinds.length) return it.inbox_kinds;
        return [it.inbox_kind || "inbox"];
    }

    function _pickActionAnalyzeModes(kinds) {
        const fullModes = ["story", "idea"].filter((m) => kinds.includes(m));
        if (fullModes.length) return fullModes;
        if (kinds.includes("hook")) return ["hook"];
        return [];
    }

    function _formatAccountOptionLabel(acc) {
        const refs = Array.isArray(acc.ref_bloggers_detail)
            ? acc.ref_bloggers_detail.map((r) => r && r.name).filter(Boolean)
            : [];
        const refText = refs.length ? refs.slice(0, 3).join("/") : "未绑定";
        return `${acc.name}（${acc.category || "通用"} · 对标：${refText}）`;
    }

    function _renderAnalysisCard(it) {
        const a = it.analysis || {};
        const fwId = Number(it.extracted_framework_id || 0);
        const blocks = [];

        if (fwId > 0) {
            blocks.push(`
                <div class="inbox-analysis-box">
                    <div class="inbox-analysis-head">🎬 已完成完整拉片，已入母本库 <strong>#FW-${fwId}</strong></div>
                    <button type="button" class="btn-text inbox-jump-fw-btn" data-jump-fw="${fwId}">前往故事工坊查看报告 →</button>
                </div>
            `);
        }

        if (a && a.kind === "hook") {
            const formulas = Array.isArray(a.reusable_formulas) ? a.reusable_formulas : [];
            const sheets = Array.isArray(a.contact_sheets) ? a.contact_sheets : [];
            const sheetsHtml = sheets.length
                ? `<div class="inbox-analysis-row" style="margin-top:6px;"><div style="font-size:0.76rem;color:var(--ink-tertiary);margin-bottom:4px;">关键帧拼图（共 ${sheets.length} 张，横向滚动 · 点击查看大图）</div><div style="display:flex;gap:6px;overflow-x:auto;padding-bottom:4px;">${sheets.map((u, idx) => `<a href="${_esc(u)}" target="_blank" rel="noopener noreferrer" title="第 ${idx + 1} 张，点击查看大图" style="flex-shrink:0;"><img src="${_esc(u)}" alt="关键帧拼图 ${idx + 1}" style="height:64px;border-radius:4px;border:1px solid var(--border-color);object-fit:cover;display:block;"></a>`).join("")}</div></div>`
                : "";
            blocks.push(`
                <div class="inbox-analysis-box is-hook">
                    <div class="inbox-analysis-head">⚡ 前 15 秒开头拆解</div>
                    <div class="inbox-analysis-row"><span>前 3 秒画面：</span>${_esc(a.hook_3s_visual || "—")}</div>
                    <div class="inbox-analysis-row"><span>第一句/字幕：</span><strong>${_esc(a.hook_3s_line || "—")}</strong></div>
                    <div class="inbox-analysis-row"><span>4~15 秒留人：</span>${_esc(a.keep_watching_4_15s || "—")}</div>
                    <div class="inbox-analysis-row"><span>为啥好：</span>${_esc(a.why_it_works || "—")}</div>
                    ${formulas.length
                    ? `<div class="inbox-analysis-row"><span>换题材照抄句式：</span><ul>${formulas.map((f) => `<li>${_esc(f)}</li>`).join("")}</ul></div>`
                    : ""
                }
                    ${sheetsHtml}
                </div>
            `);
        } else if (a && a.kind === "idea") {
            const edits = Array.isArray(a.editing_techniques) ? a.editing_techniques : [];
            const tricks = Array.isArray(a.visual_tricks) ? a.visual_tricks : [];
            const angles = Array.isArray(a.adapt_angles) ? a.adapt_angles : [];
            const sheets = Array.isArray(a.contact_sheets) ? a.contact_sheets : [];
            const sheetsHtml = sheets.length
                ? `<div class="inbox-analysis-row" style="margin-top:6px;"><div style="font-size:0.76rem;color:var(--ink-tertiary);margin-bottom:4px;">关键帧拼图（共 ${sheets.length} 张，横向滚动 · 点击查看大图）</div><div style="display:flex;gap:6px;overflow-x:auto;padding-bottom:4px;">${sheets.map((u, idx) => `<a href="${_esc(u)}" target="_blank" rel="noopener noreferrer" title="第 ${idx + 1} 张，点击查看大图" style="flex-shrink:0;"><img src="${_esc(u)}" alt="关键帧拼图 ${idx + 1}" style="height:64px;border-radius:4px;border:1px solid var(--border-color);object-fit:cover;display:block;"></a>`).join("")}</div></div>`
                : "";
            blocks.push(`
                <div class="inbox-analysis-box is-idea">
                    <div class="inbox-analysis-head">💡 创意与剪辑手法拆解</div>
                    <div class="inbox-analysis-row"><span>核心脑洞：</span><strong>${_esc(a.core_idea || "—")}</strong></div>
                    ${edits.length ? `<div class="inbox-analysis-row"><span>剪辑手法：</span>${_esc(edits.join("；"))}</div>` : ""}
                    ${tricks.length ? `<div class="inbox-analysis-row"><span>画面亮点：</span>${_esc(tricks.join("；"))}</div>` : ""}
                    <div class="inbox-analysis-row"><span>低成本复刻：</span>${_esc(a.low_cost_repro || "—")}</div>
                    ${angles.length
                    ? `<div class="inbox-analysis-row"><span>还能套到哪些题材：</span><ul>${angles.map((f) => `<li>${_esc(f)}</li>`).join("")}</ul></div>`
                    : ""
                }
                    ${sheetsHtml}
                </div>
            `);
        }
        return blocks.join("");
    }

    function _renderClipCard(it) {
        const job = state.activeJobs[it.id];
        const isEditing = state.editingId === it.id;
        const kinds = _getItemKinds(it);
        const isOnlyHook = kinds.includes("hook") && !kinds.includes("story") && !kinds.includes("idea");
        const hasTopicKind = Boolean(it.has_topic_kind || kinds.includes("topic"));
        const actionModes = _pickActionAnalyzeModes(kinds);
        const fwId = Number(it.extracted_framework_id || 0);
        const isStoryDone = fwId > 0;
        const isHookDone = Boolean(it.analysis && it.analysis.kind === "hook");
        const isIdeaDone = Boolean(it.analysis && it.analysis.kind === "idea");
        const hasHookIdeaAnalysis = isHookDone || isIdeaDone;
        const pushedTopics = Array.isArray(it.analysis?.pushed_topics) ? it.analysis.pushed_topics : [];

        const mediaHtml = it.local_video_path
            ? `
                <div class="inbox-media-wrap">
                    <video src="${_esc(it.local_video_path)}" controls preload="metadata" poster="${_esc(it.cover_url || "")}"></video>
                    ${isOnlyHook ? `<span class="inbox-slice-pill">前15s切片</span>` : `<span class="inbox-slice-pill">${it.duration_sec ? `${it.duration_sec}s` : "原视频"}</span>`}
                </div>
            `
            : `
                <div class="inbox-media-wrap is-empty">
                    ${it.cover_url ? `<img src="${_esc(it.cover_url)}" alt="${_esc(it.title)}">` : `<span>无封面 · 点击原链观看</span>`}
                </div>
            `;

        const videoStatusBadge = it.local_video_path
            ? `<span class="inbox-tx-pill is-ok">🎬 ${isOnlyHook ? "已下前15s" : "已下原视频"}</span>`
            : `<span class="inbox-tx-pill is-wait">🔗 仅存链接</span>`;
        const cmtBadge = Number(it.comments_count || 0) > 0
            ? ` <span class="inbox-tx-pill is-ok">💬 热评 ${Number(it.comments_count)}</span>`
            : "";
        const txStateBadge = it.has_transcript
            ? ` <span class="inbox-tx-pill is-ok">🟢 已有逐字稿</span>`
            : (it.transcribe_requested ? ` <span class="inbox-tx-pill is-wait">⏳ 转录排队中</span>` : "");
        const fwDoneBadge = isStoryDone
            ? ` <span class="inbox-tx-pill is-ok">🎬 已拉片 #FW-${fwId}</span>`
            : "";
        const txBadge = `${videoStatusBadge}${txStateBadge}${fwDoneBadge}${cmtBadge}`;

        const kindPillsHtml = kinds
            .map((k) => `<span class="inbox-kind-pill is-${_esc(k)}">${_esc(KIND_META[k]?.label || k)}</span>`)
            .join("");

        const tagsHtml = (it.custom_tags || []).length
            ? it.custom_tags.map((tg) => `<span class="inbox-tag-chip is-static" data-filter-tag="${_esc(tg)}">#${_esc(tg)}</span>`).join("")
            : `<span class="inbox-muted">未打标签</span>`;

        const editHtml = isEditing
            ? `
                <div class="inbox-edit-box">
                    <div class="inbox-edit-kinds" data-id="${_esc(it.id)}">
                        ${EDITABLE_KINDS.map(
                (opt) => `
                            <label class="inbox-edit-kind-item">
                                <input type="checkbox" class="inbox-edit-kind-cb" data-id="${_esc(it.id)}" value="${opt.key}" ${kinds.includes(opt.key) ? "checked" : ""}>
                                <span>${opt.label}</span>
                            </label>`
            ).join("")}
                        <span class="inbox-muted">（可多选；全不选则自动归为「仅收藏」）</span>
                    </div>
                    <input type="text" class="inbox-edit-tags" data-id="${_esc(it.id)}" value="${_esc((it.custom_tags || []).join("，"))}" placeholder="手打标签，逗号或空格分隔">
                    <input type="text" class="inbox-edit-note" data-id="${_esc(it.id)}" value="${_esc(it.user_note || "")}" placeholder="顺手记一句为啥存它">
                    <div class="inbox-edit-ops">
                        <button type="button" class="btn-primary inbox-btn-save-edit" data-id="${_esc(it.id)}" style="width:auto; padding:0.28rem 0.8rem;">保存</button>
                        <button type="button" class="btn-text inbox-btn-cancel-edit" data-id="${_esc(it.id)}">取消</button>
                    </div>
                </div>
            `
            : "";

        const pushedHtml = pushedTopics.length
            ? `<div class="inbox-pushed-list">${pushedTopics
                .map((p) => `<span class="inbox-pushed-badge">✅ 已改写推入：${_esc(p.account_name || "未知库")} (#${_esc(p.topic_id || "")})</span>`)
                .join("")}</div>`
            : "";

        const selectedAccId = state.selectedTargetAcc[it.id] || (state.topicAccounts[0]?.id ? String(state.topicAccounts[0].id) : "");
        const pushBarHtml = hasTopicKind
            ? state.topicAccounts.length
                ? `
                    <div class="inbox-push-bar">
                        <span class="inbox-push-label">推入选题库：</span>
                        <select class="inbox-target-acc-select" data-id="${_esc(it.id)}">
                            ${state.topicAccounts
                    .map((acc) => `<option value="${acc.id}" ${String(acc.id) === String(selectedAccId) ? "selected" : ""}>${_esc(_formatAccountOptionLabel(acc))}</option>`)
                    .join("")}
                        </select>
                        <button type="button" class="btn-primary inbox-btn-push-topic" data-id="${_esc(it.id)}" ${job ? "disabled" : ""}>🚀 结合对标改写推入</button>
                    </div>
                `
                : `<div class="inbox-push-bar"><span class="inbox-muted">暂无选题库，请先到「选题与成稿库」新建一个目标选题库。</span></div>`
            : "";

        const hasPendingStory = actionModes.includes("story") && !isStoryDone;
        const actionBtnsHtml = actionModes.length
            ? actionModes
                .map((m) => {
                    if (m === "story") {
                        return isStoryDone
                            ? `<button type="button" class="btn-outline-flat inbox-jump-fw-btn" data-jump-fw="${fwId}">📋 查看拉片报告 (#FW-${fwId})</button><button type="button" class="btn-text inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="story" data-reanalyze="1" ${job ? "disabled" : ""}>↻ 重新拉片</button>`
                            : `<button type="button" class="btn-primary inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="story" style="width:auto; padding:0.32rem 0.8rem;" ${job ? "disabled" : ""}>🎬 完整拉片</button>`;
                    }
                    if (m === "idea") {
                        if (isIdeaDone) {
                            return `<button type="button" class="btn-text inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="idea" data-reanalyze="1" ${job ? "disabled" : ""}>↻ 重新拆脑洞</button>`;
                        }
                        const ideaCls = hasPendingStory ? "btn-outline-flat" : "btn-primary";
                        const ideaStyle = hasPendingStory ? "" : `style="width:auto; padding:0.32rem 0.8rem;"`;
                        return `<button type="button" class="${ideaCls} inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="idea" ${ideaStyle} ${job ? "disabled" : ""}>💡 拆剪辑脑洞</button>`;
                    }
                    if (m === "hook") {
                        return isHookDone
                            ? `<button type="button" class="btn-text inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="hook" data-reanalyze="1" ${job ? "disabled" : ""}>↻ 重新拆开头</button>`
                            : `<button type="button" class="btn-primary inbox-btn-analyze" data-id="${_esc(it.id)}" data-mode="hook" style="width:auto; padding:0.32rem 0.8rem;" ${job ? "disabled" : ""}>⚡ 拆前15秒开头</button>`;
                    }
                    return "";
                })
                .join("")
            : `<span class="inbox-muted">${hasTopicKind ? "仅标记「好选题」，可直接选择上方选题库改写推入" : "如需拆解或推选题，请先「改标签/分类」"}</span>`;

        return `
            <article class="inbox-clip-card" data-clip-id="${_esc(it.id)}">
                ${mediaHtml}
                <div class="inbox-card-body">
                    <div class="inbox-card-top">
                        ${kindPillsHtml}
                        ${txBadge}
                        <span class="inbox-meta-info">作者：${_esc(it.author_name || "未知")} · 赞 ${_fmtCount(it.likes)}</span>
                        <a href="${_esc(it.work_url)}" target="_blank" rel="noopener noreferrer" class="inbox-orig-link">原链 ↗</a>
                    </div>
                    <h4 class="inbox-card-title">${_esc(it.title)}</h4>
                    ${it.user_note ? `<div class="inbox-note-line">📝 ${_esc(it.user_note)}</div>` : ""}
                    <div class="inbox-card-tags">${tagsHtml} <button type="button" class="btn-text inbox-btn-edit" data-id="${_esc(it.id)}">✎ 改标签/分类</button></div>
                    ${editHtml}
                    ${it.has_transcript
                ? `<details class="inbox-tx-details"><summary>查看逐字稿（${it.transcript_text.length} 字）</summary><div class="inbox-tx-body">${_esc(it.transcript_text)}</div></details>`
                : ""
            }
                    ${job ? `<div class="inbox-job-bar">⏳ ${_esc(job.step || "处理中...")}（${job.progress || 0}%）</div>` : ""}
                    ${_renderAnalysisCard(it)}
                    ${pushedHtml}
                    ${pushBarHtml}
                    <div class="inbox-card-actions">
                        ${actionBtnsHtml}
                        ${!it.has_transcript ? `<button type="button" class="btn-text inbox-btn-transcribe" data-id="${_esc(it.id)}">${it.transcribe_requested ? "⏳ 转录中" : "🎙️ 转录"}</button>` : ""}
                        ${hasHookIdeaAnalysis ? `<button type="button" class="btn-text inbox-btn-save-detail" data-id="${_esc(it.id)}">💾 存细节库</button>` : ""}
                        ${it.author_url ? `<button type="button" class="btn-text inbox-btn-follow" data-id="${_esc(it.id)}">➕ 关注作者</button>` : ""}
                        <button type="button" class="btn-text inbox-btn-delete" data-id="${_esc(it.id)}">删</button>
                    </div>
                </div>
            </article>
        `;
    }

    function renderInboxView() {
        const root = document.getElementById("inbox-clips-root");
        if (!root) return;

        const kindButtons = ["all", "hook", "story", "idea", "topic", "ai_pick", "inbox"]
            .map((k) => {
                const cnt = state.counts[k] || 0;
                return `<button type="button" class="filter-tag ${state.kind === k ? "active" : ""}" data-inbox-kind="${k}">${KIND_META[k].label} <span>(${cnt})</span></button>`;
            })
            .join("");

        const tagPills = state.allTags.length
            ? `<button type="button" class="inbox-tag-chip ${!state.tag ? "active" : ""}" data-inbox-tag="">全部标签</button>` +
            state.allTags
                .map(
                    (t) =>
                        `<button type="button" class="inbox-tag-chip ${state.tag === t.tag ? "active" : ""}" data-inbox-tag="${_esc(t.tag)}">#${_esc(t.tag)} <small>${t.count}</small></button>`
                )
                .join("")
            : `<span class="inbox-muted">还没有手打标签，投喂或编辑时输入标签会自动汇总到这里方便筛选。</span>`;

        const listHtml = state.items.length
            ? state.items.map(_renderClipCard).join("")
            : `<div class="aside-box"><p class="lead-text">暂无符合条件的单条灵感视频。点击右侧「⚡ 快捷投喂」贴入抖音链接即可直接下载收藏（好开头自动切前 15 秒）。</p></div>`;

        root.innerHTML = `
            <div class="inbox-toolbar">
                <div class="inbox-filter-row">
                    <div class="filter-tags">${kindButtons}</div>
                    <div class="inbox-toolbar-right">
                        <input type="text" id="inbox-search-input" class="input-search" value="${_esc(state.q)}" placeholder="搜标题 / 备注 / 作者 / 标签 / 逐字稿...">
                        <button type="button" id="inbox-btn-flush-tx" class="btn-outline-flat" ${state.pendingTranscribeCount > 0 ? "" : "disabled"} title="立即把队列里所有待转录视频打包送去转录（Kaggle 模式会跳过攒批等待）">🎙️ 批量转录 (${state.pendingTranscribeCount})</button>
                        <button type="button" id="inbox-btn-new-feed" class="btn-primary" style="width:auto; padding:0.38rem 0.9rem;">⚡ 快捷投喂</button>
                    </div>
                </div>
                <div class="inbox-tag-row">
                    <span class="inbox-tag-label">手打标签：</span>
                    <div class="inbox-tag-list">${tagPills}</div>
                </div>
                ${_renderEngineToolbarHtml()}
            </div>
            <div class="inbox-list">${listHtml}</div>
        `;

        _syncInboxModelSelect();
        const aiEngSel = document.getElementById("inbox-ai-engine");
        if (aiEngSel) {
            aiEngSel.addEventListener("change", () => {
                state.selectedEngine = aiEngSel.value || "auto";
                localStorage.setItem("inbox_clips_ai_engine", state.selectedEngine);
                if (state.selectedEngine === "auto") {
                    state.selectedModel = "";
                    localStorage.setItem("inbox_clips_ai_model", "");
                } else {
                    const eng = (state.enginesMeta?.engines || []).find((x) => x.id === state.selectedEngine);
                    state.selectedModel = eng?.default_model || eng?.models?.[0]?.id || "";
                    localStorage.setItem("inbox_clips_ai_model", state.selectedModel);
                }
                _syncInboxModelSelect();
            });
        }
        const aiModSel = document.getElementById("inbox-ai-model");
        if (aiModSel) {
            aiModSel.addEventListener("change", () => {
                state.selectedModel = aiModSel.value || "";
                localStorage.setItem("inbox_clips_ai_model", state.selectedModel);
            });
        }
        document.getElementById("inbox-btn-refresh-engines")?.addEventListener("click", () => loadEngines(true));

        // 绑定工具栏事件
        root.querySelectorAll("[data-inbox-kind]").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.kind = btn.getAttribute("data-inbox-kind") || "all";
                loadItems();
            });
        });
        root.querySelectorAll("[data-inbox-tag]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const tg = btn.getAttribute("data-inbox-tag") || "";
                state.tag = state.tag === tg ? "" : tg;
                loadItems();
            });
        });
        root.querySelectorAll("[data-filter-tag]").forEach((el) => {
            el.addEventListener("click", () => {
                state.tag = el.getAttribute("data-filter-tag") || "";
                loadItems();
            });
        });
        document.getElementById("inbox-btn-new-feed")?.addEventListener("click", () => openQuickFeedModal());
        const flushBtn = document.getElementById("inbox-btn-flush-tx");
        if (flushBtn) {
            flushBtn.addEventListener("click", async () => {
                flushBtn.disabled = true;
                try {
                    const res = await _api("/api/transcribe/trigger", { method: "POST" });
                    _toast(res.message || "已触发批量转录", "success");
                    setTimeout(loadItems, 800);
                } catch (err) {
                    _toast(`触发批量转录失败：${err.message}`, "error");
                    flushBtn.disabled = false;
                }
            });
        }
        const searchInp = document.getElementById("inbox-search-input");
        if (searchInp) {
            searchInp.addEventListener("keydown", (e) => {
                if (e.key === "Enter") {
                    state.q = searchInp.value;
                    loadItems();
                }
            });
            searchInp.addEventListener("blur", () => {
                if (searchInp.value !== state.q) {
                    state.q = searchInp.value;
                    loadItems();
                }
            });
        }

        // 绑定卡片事件
        root.querySelectorAll(".inbox-btn-edit").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.editingId = btn.getAttribute("data-id") || "";
                renderInboxView();
            });
        });
        root.querySelectorAll(".inbox-btn-cancel-edit").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.editingId = "";
                renderInboxView();
            });
        });
        root.querySelectorAll(".inbox-btn-save-edit").forEach((btn) => {
            btn.addEventListener("click", async () => {
                const id = btn.getAttribute("data-id");
                const checkedKinds = Array.from(
                    root.querySelectorAll(`.inbox-edit-kind-cb[data-id="${id}"]:checked`)
                ).map((cb) => cb.value);
                const inboxKinds = checkedKinds.length ? checkedKinds : ["inbox"];
                const tags = root.querySelector(`.inbox-edit-tags[data-id="${id}"]`)?.value || "";
                const note = root.querySelector(`.inbox-edit-note[data-id="${id}"]`)?.value || "";
                try {
                    await _api(`/api/inbox/items/${id}`, {
                        method: "PATCH",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ inbox_kinds: inboxKinds, custom_tags: tags, user_note: note }),
                    });
                    state.editingId = "";
                    _toast("已更新标签与分类", "success");
                    loadItems();
                } catch (err) {
                    _toast(`保存失败：${err.message}`, "error");
                }
            });
        });
        root.querySelectorAll(".inbox-target-acc-select").forEach((sel) => {
            sel.addEventListener("change", () => {
                const id = sel.getAttribute("data-id");
                if (id) state.selectedTargetAcc[id] = sel.value;
            });
        });
        root.querySelectorAll(".inbox-btn-push-topic").forEach((btn) => {
            btn.addEventListener("click", () => {
                const id = btn.getAttribute("data-id");
                const sel = root.querySelector(`.inbox-target-acc-select[data-id="${id}"]`);
                const accountId = Number(sel?.value || state.selectedTargetAcc[id] || 0);
                if (!accountId) {
                    _toast("请先选择目标选题库", "error");
                    return;
                }
                startPushTopic(id, accountId);
            });
        });
        root.querySelectorAll(".inbox-btn-analyze").forEach((btn) => {
            btn.addEventListener("click", () => {
                if (btn.getAttribute("data-reanalyze") === "1") {
                    if (!confirm("这条视频已经拆解/拉片过，确认重新运行并覆盖/生成新记录吗？")) return;
                }
                startAnalyze(btn.getAttribute("data-id"), btn.getAttribute("data-mode"));
            });
        });
        root.querySelectorAll(".inbox-btn-save-detail").forEach((btn) => {
            btn.addEventListener("click", async () => {
                const id = btn.getAttribute("data-id");
                try {
                    const res = await _api(`/api/inbox/items/${id}/save-to-details`, { method: "POST" });
                    _toast(`已存入细节库：${res.data?.title || ""}`, "success");
                } catch (err) {
                    _toast(`转存失败：${err.message}`, "error");
                }
            });
        });
        root.querySelectorAll(".inbox-btn-transcribe").forEach((btn) => {
            btn.addEventListener("click", () => {
                const id = btn.getAttribute("data-id");
                if (typeof window.triggerSingleNoteTranscribe === "function") {
                    window.triggerSingleNoteTranscribe(id, btn).then(() => setTimeout(loadItems, 600));
                }
            });
        });
        root.querySelectorAll(".inbox-btn-follow").forEach((btn) => {
            btn.addEventListener("click", async () => {
                const id = btn.getAttribute("data-id");
                try {
                    const res = await _api(`/api/inbox/items/${id}/follow-author`, { method: "POST" });
                    _toast(res.message || "已加入对标监控", "success");
                } catch (err) {
                    _toast(`关注失败：${err.message}`, "error");
                }
            });
        });
        root.querySelectorAll(".inbox-btn-delete").forEach((btn) => {
            btn.addEventListener("click", async () => {
                const id = btn.getAttribute("data-id");
                if (!confirm("确认移出这条灵感视频？（虚拟收件箱视频会同时删除本地文件）")) return;
                try {
                    await _api(`/api/inbox/items/${id}`, { method: "DELETE" });
                    _toast("已删除", "success");
                    loadItems();
                } catch (err) {
                    _toast(`删除失败：${err.message}`, "error");
                }
            });
        });
        root.querySelectorAll("[data-jump-fw]").forEach((btn) => {
            btn.addEventListener("click", async () => {
                const fwId = Number(btn.getAttribute("data-jump-fw") || 0);
                if (typeof window.switchTab === "function") window.switchTab("story-studio");
                if (fwId > 0 && window.StoryStudio) {
                    if (typeof window.StoryStudio.initOrRefresh === "function") {
                        await window.StoryStudio.initOrRefresh();
                    }
                    if (typeof window.StoryStudio.jumpToFrameworkDetail === "function") {
                        await window.StoryStudio.jumpToFrameworkDetail(fwId);
                    }
                }
            });
        });
    }

    async function startAnalyze(noteId, mode) {
        try {
            const engine = state.selectedEngine || "auto";
            const model = engine === "auto" ? "" : (state.selectedModel || "");
            const res = await _api(`/api/inbox/items/${noteId}/analyze`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ mode, engine, model }),
            });
            const jobId = res.job_id;
            state.activeJobs[noteId] = { jobId, step: "已启动后台拆解...", progress: 10, jobKind: "analyze" };
            renderInboxView();
            pollJob(noteId, jobId);
        } catch (err) {
            _toast(`启动拆解失败：${err.message}`, "error");
        }
    }

    async function startPushTopic(noteId, accountId) {
        try {
            const engine = state.selectedEngine || "auto";
            const model = engine === "auto" ? "" : (state.selectedModel || "");
            const res = await _api(`/api/inbox/items/${noteId}/push-topic`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ account_id: accountId, engine, model }),
            });
            const jobId = res.job_id;
            state.activeJobs[noteId] = {
                jobId,
                step: `正在结合「${res.account_name || "目标库"}」对标账号改写选题...`,
                progress: 12,
                jobKind: "push_topic",
            };
            renderInboxView();
            pollJob(noteId, jobId);
        } catch (err) {
            _toast(`改写推入失败：${err.message}`, "error");
        }
    }

    async function pollJob(noteId, jobId) {
        try {
            const res = await _api(`/api/inbox/jobs/${jobId}`);
            const job = res.data || {};
            if (job.status === "success") {
                const jobKind = state.activeJobs[noteId]?.jobKind || job.mode || "";
                delete state.activeJobs[noteId];
                if (jobKind === "push_topic") {
                    const accName = job.result?.account_name || "选题库";
                    const title = job.result?.title || "";
                    _toast(`已改写并推入「${accName}」：${title}`, "success");
                } else {
                    _toast("单条灵感拆解完成！", "success");
                }
                loadItems();
                return;
            }
            if (job.status === "failed") {
                delete state.activeJobs[noteId];
                _toast(`处理失败：${job.error || "未知错误"}`, "error");
                renderInboxView();
                return;
            }
            const prevKind = state.activeJobs[noteId]?.jobKind || job.mode || "";
            state.activeJobs[noteId] = { jobId, step: job.step || "处理中...", progress: job.progress || 25, jobKind: prevKind };
            renderInboxView();
            setTimeout(() => pollJob(noteId, jobId), 2000);
        } catch (_) {
            setTimeout(() => pollJob(noteId, jobId), 2500);
        }
    }

    function init() {
        bindQuickFeedModal();
    }

    window.InboxClips = {
        init,
        load: loadItems,
        openQuickFeed: openQuickFeedModal,
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();

