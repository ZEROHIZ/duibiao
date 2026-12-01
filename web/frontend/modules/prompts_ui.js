/**
 * web/frontend/modules/prompts_ui.js
 * 核心职责：「提示词管理中心」前端交互模块。
 * 主要功能：
 * 1. 按工作流分类（视频拉片与框架拆解 / 故事种子与素材库 / 融合改编与剧本生成 / AI 探索发散）和步骤顺序展示全站 AI 提示词。
 * 2. 支持关键词搜索、分类筛选、仅看已修改过滤，以及未保存状态感知。
 * 3. 支持实时保存热生效（PUT /api/prompts/{id}）、展开对比系统默认原文、单条恢复默认与一键重置全部。
 */

window.PromptsUI = (function () {
    const state = {
        initialized: false,
        categories: [],
        items: [],
        customizedCount: 0,
        totalCount: 0,
        activeCategory: "all",
        onlyCustom: false,
        searchQuery: "",
        activeId: null,
        dirty: false,
        showDefaultPreview: false,
    };

    function _esc(str) {
        return String(str ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function _toast(msg, type = "info") {
        if (typeof window.showToast === "function") {
            window.showToast(msg, type);
        }
    }

    async function _api(url, options = {}) {
        const res = await fetch(url, options);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(data.detail || `HTTP ${res.status}`);
        }
        return data;
    }

    function _getFilteredItems() {
        const q = (state.searchQuery || "").trim().toLowerCase();
        return (state.items || []).filter((it) => {
            if (state.activeCategory !== "all" && it.category !== state.activeCategory) return false;
            if (state.onlyCustom && !it.is_customized) return false;
            if (!q) return true;
            const hay = `${it.step_badge} ${it.title} ${it.description} ${it.code_ref} ${it.content}`.toLowerCase();
            return hay.includes(q);
        });
    }

    function _renderSummaryBadge() {
        const el = document.getElementById("pm-summary-badge");
        if (!el) return;
        el.textContent = `共 ${state.totalCount} 条提示词 · 已自定义 ${state.customizedCount} 条`;
    }

    function _renderCategoryFilters() {
        const box = document.getElementById("pm-cat-filters");
        if (!box) return;
        const counts = {};
        (state.items || []).forEach((it) => {
            counts[it.category] = (counts[it.category] || 0) + 1;
        });

        const allBtn = `<button type="button" class="filter-tag ${state.activeCategory === "all" ? "active" : ""}" data-pm-cat="all">全部分类 (${state.items.length})</button>`;
        const catBtns = (state.categories || [])
            .map(
                (c) =>
                    `<button type="button" class="filter-tag ${state.activeCategory === c.id ? "active" : ""}" data-pm-cat="${_esc(c.id)}">${_esc(c.label)} (${counts[c.id] || 0})</button>`
            )
            .join("");
        box.innerHTML = allBtn + catBtns;

        box.querySelectorAll("[data-pm-cat]").forEach((btn) => {
            btn.addEventListener("click", () => {
                if (state.dirty && !confirm("当前提示词尚未保存，切换分类会丢失未保存内容，确定切换？")) {
                    return;
                }
                state.activeCategory = btn.getAttribute("data-pm-cat") || "all";
                state.dirty = false;
                _renderCategoryFilters();
                _renderStepList();
            });
        });
    }

    function _renderStepList() {
        const listEl = document.getElementById("pm-step-list");
        if (!listEl) return;

        const filtered = _getFilteredItems();
        if (!filtered.length) {
            listEl.innerHTML = `<div class="ss-empty-hint" style="padding:1rem;">未找到匹配的提示词条目</div>`;
            return;
        }

        const catMap = {};
        (state.categories || []).forEach((c) => {
            catMap[c.id] = c;
        });

        const grouped = {};
        filtered.forEach((it) => {
            if (!grouped[it.category]) grouped[it.category] = [];
            grouped[it.category].push(it);
        });

        // 若当前选中项不在过滤后列表内，自动选中第一项
        if (!filtered.some((it) => it.id === state.activeId)) {
            state.activeId = filtered[0].id;
            state.dirty = false;
            state.showDefaultPreview = false;
            _renderEditor();
        }

        const html = (state.categories || [])
            .filter((c) => grouped[c.id] && grouped[c.id].length)
            .map((cat) => {
                const rows = grouped[cat.id]
                    .map((it) => {
                        const isActive = it.id === state.activeId;
                        return `
                            <button type="button" class="pm-step-item ${isActive ? "active" : ""}" data-pm-id="${_esc(it.id)}">
                                <div class="pm-step-item-top">
                                    <span class="pm-step-badge">${_esc(it.step_badge)}</span>
                                    ${it.is_customized ? `<span class="pm-custom-dot">已改</span>` : ""}
                                </div>
                                <div class="pm-step-title">${_esc(it.title)}</div>
                            </button>
                        `;
                    })
                    .join("");
                return `
                    <div class="pm-cat-group">
                        <div class="pm-cat-head">
                            <span class="pm-cat-title">${_esc(cat.label)}</span>
                            <span class="pm-cat-desc">${_esc(cat.description)}</span>
                        </div>
                        <div class="pm-cat-items">${rows}</div>
                    </div>
                `;
            })
            .join("");

        listEl.innerHTML = html;

        listEl.querySelectorAll("[data-pm-id]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const targetId = btn.getAttribute("data-pm-id");
                if (!targetId || targetId === state.activeId) return;
                if (state.dirty && !confirm("当前提示词尚未保存，切换条目将放弃未保存编辑，确定继续？")) {
                    return;
                }
                state.activeId = targetId;
                state.dirty = false;
                state.showDefaultPreview = false;
                _renderStepList();
                _renderEditor();
            });
        });
    }

    function _renderEditor() {
        const pane = document.getElementById("pm-editor-pane");
        if (!pane) return;

        const item = (state.items || []).find((x) => x.id === state.activeId);
        if (!item) {
            pane.innerHTML = `<div class="ss-empty-hint" style="padding:1.5rem;">请从左侧选择一条提示词开始编辑</div>`;
            return;
        }

        const catObj = (state.categories || []).find((c) => c.id === item.category);
        const catLabel = catObj ? catObj.label : item.category;

        pane.innerHTML = `
            <div class="pm-editor-head">
                <div>
                    <div class="pm-editor-meta-top">
                        <span class="pm-editor-cat">${_esc(catLabel)}</span>
                        <span class="pm-step-badge">${_esc(item.step_badge)}</span>
                        <span class="pm-status-pill ${item.is_customized ? "custom" : ""}">${item.is_customized ? "已自定义生效" : "系统默认"}</span>
                    </div>
                    <h3 class="pm-editor-title">${_esc(item.title)}</h3>
                </div>
            </div>

            <div class="pm-editor-info">
                <p class="pm-editor-desc">${_esc(item.description)}</p>
                <div class="pm-editor-ref">
                    <span>调用代码位置：<code>${_esc(item.code_ref)}</code></span>
                    ${item.updated_at ? `<span>最近修改：${_esc(item.updated_at)}</span>` : ""}
                </div>
            </div>

            <div class="pm-textarea-wrap">
                <div class="pm-textarea-bar">
                    <label for="pm-editor-textarea">当前生效提示词正文</label>
                    <div class="pm-textarea-stats">
                        <span id="pm-unsaved-tag" class="pm-unsaved-tag" style="display:${state.dirty ? "inline-block" : "none"};">● 未保存修改</span>
                        <span id="pm-char-count">${_esc(String((item.content || "").length))} 字</span>
                    </div>
                </div>
                <textarea id="pm-editor-textarea" class="pm-editor-textarea" rows="15">${_esc(item.content || "")}</textarea>
            </div>

            <div class="pm-editor-actions">
                <button type="button" id="pm-btn-save" class="btn-primary" style="width:auto; padding:0.48rem 1.35rem;">保存并立即生效</button>
                <button type="button" id="pm-btn-toggle-default" class="btn-text pm-btn-outline">${state.showDefaultPreview ? "收起系统默认对照" : "查看系统默认对照"}</button>
                <button type="button" id="pm-btn-reset-one" class="btn-text pm-btn-outline" ${item.is_customized ? "" : "disabled"}>恢复此条默认</button>
            </div>

            <div id="pm-default-preview" class="pm-default-preview" style="display:${state.showDefaultPreview ? "block" : "none"};">
                <div class="pm-default-preview-head">
                    <span>系统默认原文（只读参照）</span>
                    <button type="button" id="pm-btn-fill-default" class="btn-text" style="font-size:0.76rem; border:1px solid var(--border-primary); padding:0.18rem 0.55rem;">填入编辑框（未保存）</button>
                </div>
                <pre class="pm-default-pre">${_esc(item.default_content || "")}</pre>
            </div>
        `;

        const ta = document.getElementById("pm-editor-textarea");
        const countEl = document.getElementById("pm-char-count");
        const unsavedEl = document.getElementById("pm-unsaved-tag");

        if (ta) {
            ta.addEventListener("input", () => {
                const cur = ta.value || "";
                state.dirty = cur.trim() !== String(item.content || "").trim();
                if (countEl) countEl.textContent = `${cur.length} 字`;
                if (unsavedEl) unsavedEl.style.display = state.dirty ? "inline-block" : "none";
            });
        }

        document.getElementById("pm-btn-save")?.addEventListener("click", () => _handleSaveCurrent(item.id));
        document.getElementById("pm-btn-toggle-default")?.addEventListener("click", () => {
            state.showDefaultPreview = !state.showDefaultPreview;
            _renderEditor();
        });
        document.getElementById("pm-btn-fill-default")?.addEventListener("click", () => {
            if (!ta) return;
            ta.value = item.default_content || "";
            state.dirty = ta.value.trim() !== String(item.content || "").trim();
            if (countEl) countEl.textContent = `${ta.value.length} 字`;
            if (unsavedEl) unsavedEl.style.display = state.dirty ? "inline-block" : "none";
            _toast("已将系统默认原文填入编辑框，点击「保存并立即生效」后覆盖", "info");
        });
        document.getElementById("pm-btn-reset-one")?.addEventListener("click", () => _handleResetOne(item.id));
    }

    async function _handleSaveCurrent(promptId) {
        const ta = document.getElementById("pm-editor-textarea");
        const btn = document.getElementById("pm-btn-save");
        const content = (ta?.value || "").trim();
        if (!content) {
            _toast("提示词正文不能为空", "error");
            return;
        }
        if (btn) {
            btn.disabled = true;
            btn.textContent = "保存中...";
        }
        try {
            const resp = await _api(`/api/prompts/${encodeURIComponent(promptId)}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ content }),
            });
            const updated = resp.data;
            const idx = state.items.findIndex((x) => x.id === promptId);
            if (idx >= 0 && updated) {
                state.items[idx] = updated;
            }
            state.customizedCount = state.items.filter((x) => x.is_customized).length;
            state.dirty = false;
            _renderSummaryBadge();
            _renderStepList();
            _renderEditor();
            _toast("提示词已保存，无需重启立即生效", "success");
        } catch (err) {
            _toast(`保存失败: ${err.message}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = "保存并立即生效";
            }
        }
    }

    async function _handleResetOne(promptId) {
        if (!confirm("确认将该条提示词恢复为系统默认版本？")) return;
        try {
            const resp = await _api(`/api/prompts/${encodeURIComponent(promptId)}/reset`, { method: "POST" });
            const updated = resp.data;
            const idx = state.items.findIndex((x) => x.id === promptId);
            if (idx >= 0 && updated) {
                state.items[idx] = updated;
            }
            state.customizedCount = state.items.filter((x) => x.is_customized).length;
            state.dirty = false;
            _renderSummaryBadge();
            _renderStepList();
            _renderEditor();
            _toast("已恢复此条提示词为系统默认", "success");
        } catch (err) {
            _toast(`恢复失败: ${err.message}`, "error");
        }
    }

    async function _handleResetAll() {
        if (!state.customizedCount) {
            _toast("当前全部提示词均已是系统默认", "info");
            return;
        }
        if (!confirm(`确认将全部 ${state.customizedCount} 条已自定义提示词恢复为系统默认？`)) return;
        try {
            const resp = await _api("/api/prompts/reset-all", { method: "POST" });
            const data = resp.data || {};
            state.categories = data.categories || state.categories;
            state.items = data.items || [];
            state.customizedCount = data.customized_count || 0;
            state.totalCount = data.total_count || state.items.length;
            state.dirty = false;
            _renderSummaryBadge();
            _renderCategoryFilters();
            _renderStepList();
            _renderEditor();
            _toast("已恢复全部提示词为系统默认", "success");
        } catch (err) {
            _toast(`批量恢复失败: ${err.message}`, "error");
        }
    }

    function _bindEventsOnce() {
        if (state.initialized) return;
        state.initialized = true;

        const searchEl = document.getElementById("pm-search-input");
        if (searchEl) {
            searchEl.addEventListener("input", () => {
                state.searchQuery = searchEl.value || "";
                _renderStepList();
            });
        }

        const onlyCustomEl = document.getElementById("pm-only-custom");
        if (onlyCustomEl) {
            onlyCustomEl.addEventListener("change", () => {
                state.onlyCustom = !!onlyCustomEl.checked;
                _renderStepList();
            });
        }

        document.getElementById("pm-btn-reset-all")?.addEventListener("click", _handleResetAll);
    }

    async function loadPrompts() {
        try {
            const resp = await _api("/api/prompts");
            const data = resp.data || {};
            state.categories = data.categories || [];
            state.items = data.items || [];
            state.customizedCount = data.customized_count || 0;
            state.totalCount = data.total_count || state.items.length;
            if (!state.activeId && state.items.length) {
                state.activeId = state.items[0].id;
            }
            _renderSummaryBadge();
            _renderCategoryFilters();
            _renderStepList();
            _renderEditor();
        } catch (err) {
            _toast(`加载提示词列表失败: ${err.message}`, "error");
        }
    }

    function initOrRefresh() {
        _bindEventsOnce();
        loadPrompts();
    }

    return { initOrRefresh };
})();

