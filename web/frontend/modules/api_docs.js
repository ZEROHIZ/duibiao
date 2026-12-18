/**
 * api_docs.js
 * 核心职责：仿 Flow2API 卡片式结构渲染全站最新 API 文档（遵循 Editorial 杂志暖纸深墨 1px 线框风格）。
 * 主要功能：
 * 1. 请求 GET /api/docs/structured 拉取全站 10 个编号章节，自动将 {BASE_URL} 替换为当前访问 origin；
 * 2. 左侧渲染吸顶编号目录，点击平滑跳转并支持滚动高亮；
 * 3. 右侧为每章渲染独立卡片：双列接口速查卡（点击定位详情 + 一键复制路径）、极简横线参数/状态码表、带深墨方法药丸与请求/响应切换框的详细调用示例；
 * 4. 支持按接口路径、模块名或参数关键字实时筛选过滤，并暴露 window.ApiDocsUI.initOrRefresh。
 */
(() => {
    const state = {
        catalog: null,
        baseUrl: window.location.origin,
        searchQuery: "",
        eventsBound: false,
        activeChapterId: "",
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
        }
    }

    async function _copyText(text, triggerBtn = null) {
        const val = String(text || "");
        try {
            if (typeof window.copyTextToClipboard === "function") {
                await window.copyTextToClipboard(val);
            } else if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(val);
            }
            if (triggerBtn) {
                const prev = triggerBtn.textContent;
                triggerBtn.textContent = "已复制";
                setTimeout(() => {
                    triggerBtn.textContent = prev;
                }, 1400);
            } else {
                _toast("已复制到剪贴板", "success");
            }
        } catch (err) {
            _toast(`复制失败: ${err?.message || err}`, "error");
        }
    }

    function _replaceBase(str) {
        return String(str || "").replace(/\{BASE_URL\}/g, state.baseUrl);
    }

    function _renderInlineText(str) {
        const replaced = _replaceBase(str);
        return _esc(replaced).replace(/`([^`]+)`/g, "<code>$1</code>");
    }

    function _methodCls(method) {
        const m = String(method || "GET").trim().toUpperCase();
        if (m === "POST") return "is-post";
        if (m === "PUT" || m === "PATCH") return "is-put";
        if (m === "DELETE") return "is-delete";
        return "is-get";
    }

    function _matchesSearch(ch, q) {
        if (!q) return true;
        const bag = [
            ch.title,
            ch.subtitle,
            ch.callout,
            ...(ch.endpoint_grid || []).map((g) => `${g.method} ${g.path} ${g.desc}`),
            ...(ch.tables || []).flatMap((t) => [t.title, ...(t.rows || []).flat()]),
            ...(ch.endpoints || []).flatMap((e) => [
                e.title,
                e.method,
                e.path,
                e.summary,
                ...(e.params || []).map((p) => `${p.name} ${p.desc}`),
            ]),
        ]
            .join(" ")
            .toLowerCase();
        return bag.includes(q);
    }

    function _renderToc(chapters) {
        const tocEl = document.getElementById("api-docs-toc");
        if (!tocEl) return;
        if (!chapters.length) {
            tocEl.innerHTML = '<div class="api-docs-loading">无匹配章节</div>';
            return;
        }
        tocEl.innerHTML = chapters
            .map((ch) => {
                const isActive = (state.activeChapterId || chapters[0].id) === ch.id;
                return `<a href="#api-ch-${_esc(ch.id)}" class="toc-item api-doc-toc-link ${isActive ? "active" : ""}" data-doc-target="api-ch-${_esc(ch.id)}">${_esc(ch.title)}</a>`;
            })
            .join("");
    }

    function _renderTable(tbl) {
        const cols = tbl.columns || [];
        const rows = tbl.rows || [];
        if (!cols.length) return "";
        return `
            <div class="api-doc-table-wrap">
                ${tbl.title ? `<div class="api-doc-subhead">${_esc(tbl.title)}</div>` : ""}
                <table class="api-doc-table">
                    <thead>
                        <tr>${cols.map((c) => `<th>${_esc(c)}</th>`).join("")}</tr>
                    </thead>
                    <tbody>
                        ${rows
                            .map(
                                (r) =>
                                    `<tr>${r
                                        .map((cell, idx) => {
                                            const txt = _replaceBase(cell);
                                            const cls = idx === 0 ? "api-doc-td-mono" : idx === 1 ? "api-doc-td-code" : "";
                                            return `<td class="${cls}">${_renderInlineText(txt)}</td>`;
                                        })
                                        .join("")}</tr>`
                            )
                            .join("")}
                    </tbody>
                </table>
            </div>
        `;
    }

    function _renderEndpointGrid(grid) {
        if (!grid || !grid.length) return "";
        return `
            <div class="api-doc-ep-grid">
                ${grid
                    .map((item) => {
                        const m = String(item.method || "GET").toUpperCase();
                        const hasDetail = Boolean(item.detail_id);
                        return `
                            <div class="api-doc-ep-tile ${hasDetail ? "is-clickable" : ""}" ${hasDetail ? `data-jump-ep="api-ep-${_esc(item.detail_id)}"` : ""}>
                                <div class="api-doc-ep-tile-top">
                                    <div class="api-doc-ep-path-line">
                                        <span class="api-doc-method-tag ${_methodCls(m)}">${_esc(m)}</span>
                                        <code class="api-doc-ep-path">${_esc(item.path)}</code>
                                    </div>
                                    <button type="button" class="api-doc-tile-copy" data-copy-val="${_esc(state.baseUrl + item.path)}" title="复制完整接口地址">复制</button>
                                </div>
                                <div class="api-doc-ep-desc">${_esc(item.desc || "")}${hasDetail ? ' <span class="api-doc-ep-more">↓ 详情</span>' : ""}</div>
                            </div>
                        `;
                    })
                    .join("")}
            </div>
        `;
    }

    function _renderEndpointDetail(ep) {
        const m = String(ep.method || "GET").toUpperCase();
        const params = ep.params || [];
        const reqEx = _replaceBase(ep.request_example || "").trim();
        const resEx = _replaceBase(ep.response_example || "").trim();
        const notes = ep.notes || [];

        const paramsHtml = params.length
            ? `
                <table class="api-doc-table">
                    <thead>
                        <tr>
                            <th>字段</th>
                            <th>位置</th>
                            <th>类型</th>
                            <th>必填</th>
                            <th>说明</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${params
                            .map(
                                (p) => `
                            <tr>
                                <td class="api-doc-td-mono">${_esc(p.name)}</td>
                                <td><span class="api-doc-in-pill">${_esc(p.in || "Body")}</span></td>
                                <td class="api-doc-td-type">${_esc(p.type || "string")}</td>
                                <td>${_esc(p.required || "否")}</td>
                                <td>${_renderInlineText(p.desc || "")}</td>
                            </tr>
                        `
                            )
                            .join("")}
                    </tbody>
                </table>
            `
            : "";

        const ioGridHtml =
            reqEx || resEx
                ? `
            <div class="api-doc-io-grid">
                ${
                    reqEx
                        ? `
                    <div class="api-doc-code-box">
                        <div class="api-doc-code-head">
                            <span>请求示例</span>
                            <button type="button" class="api-doc-copy-btn" data-copy-val="${_esc(reqEx)}">复制</button>
                        </div>
                        <pre><code>${_esc(reqEx)}</code></pre>
                    </div>
                `
                        : ""
                }
                ${
                    resEx
                        ? `
                    <div class="api-doc-code-box">
                        <div class="api-doc-code-head">
                            <span>响应格式示例</span>
                            <button type="button" class="api-doc-copy-btn" data-copy-val="${_esc(resEx)}">复制</button>
                        </div>
                        <pre><code>${_esc(resEx)}</code></pre>
                    </div>
                `
                        : ""
                }
            </div>
        `
                : "";

        const notesHtml = notes.length
            ? `
            <div class="api-doc-note-box">
                <div class="api-doc-note-title">调用与返回说明</div>
                <ul>
                    ${notes.map((n) => `<li>${_renderInlineText(n)}</li>`).join("")}
                </ul>
            </div>
        `
            : "";

        return `
            <div id="api-ep-${_esc(ep.id)}" class="api-doc-endpoint">
                <div class="api-doc-ep-head">
                    <h4 class="api-doc-ep-title">${_esc(ep.title)}</h4>
                    <div class="api-doc-ep-pills">
                        <span class="api-doc-head-pill ${_methodCls(m)}">${_esc(m)} ${_esc(ep.path)}</span>
                        <button type="button" class="api-doc-copy-btn" data-copy-val="${_esc(state.baseUrl + ep.path)}">复制URL</button>
                    </div>
                </div>
                ${ep.summary ? `<p class="api-doc-ep-summary">${_renderInlineText(ep.summary)}</p>` : ""}
                ${paramsHtml}
                ${ioGridHtml}
                ${notesHtml}
            </div>
        `;
    }

    function _renderChapterCard(ch) {
        const gridHtml = _renderEndpointGrid(ch.endpoint_grid || []);
        const tablesHtml = (ch.tables || []).map(_renderTable).join("");
        const epsHtml = (ch.endpoints || []).map(_renderEndpointDetail).join("");

        return `
            <section id="api-ch-${_esc(ch.id)}" class="api-doc-card" data-chapter-id="${_esc(ch.id)}">
                <div class="api-doc-card-head">
                    <h3 class="api-doc-card-title">${_esc(ch.title)}</h3>
                    ${ch.badge ? `<span class="api-doc-head-pill">${_esc(ch.badge)}</span>` : ""}
                </div>
                ${ch.subtitle ? `<p class="api-doc-card-sub">${_renderInlineText(ch.subtitle)}</p>` : ""}
                ${ch.callout ? `<div class="api-doc-callout">${_renderInlineText(ch.callout)}</div>` : ""}
                ${gridHtml}
                ${tablesHtml}
                ${epsHtml}
            </section>
        `;
    }

    function _renderAll() {
        const contentEl = document.getElementById("api-docs-content");
        const baseUrlEl = document.getElementById("api-docs-base-url");
        if (baseUrlEl) baseUrlEl.textContent = state.baseUrl;
        if (!contentEl) return;

        const chapters = state.catalog?.chapters || [];
        const q = state.searchQuery.trim().toLowerCase();
        const filtered = chapters.filter((ch) => _matchesSearch(ch, q));

        _renderToc(filtered);
        if (!filtered.length) {
            contentEl.innerHTML = `<div class="api-doc-card"><div class="empty-state-box">未找到匹配「${_esc(state.searchQuery)}」的接口或章节，换个关键词试试。</div></div>`;
            return;
        }
        contentEl.innerHTML = filtered.map(_renderChapterCard).join("");
    }

    function _bindEventsOnce() {
        if (state.eventsBound) return;
        state.eventsBound = true;

        const searchEl = document.getElementById("api-docs-search");
        if (searchEl) {
            searchEl.addEventListener("input", () => {
                state.searchQuery = String(searchEl.value || "");
                _renderAll();
            });
        }

        const tocEl = document.getElementById("api-docs-toc");
        if (tocEl) {
            tocEl.addEventListener("click", (e) => {
                const link = e.target.closest("[data-doc-target]");
                if (!link) return;
                e.preventDefault();
                const targetId = link.getAttribute("data-doc-target");
                const targetEl = targetId ? document.getElementById(targetId) : null;
                if (targetEl) {
                    state.activeChapterId = targetId.replace(/^api-ch-/, "");
                    tocEl.querySelectorAll(".toc-item").forEach((el) => el.classList.remove("active"));
                    link.classList.add("active");
                    targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
                }
            });
        }

        const contentEl = document.getElementById("api-docs-content");
        if (contentEl) {
            contentEl.addEventListener("click", (e) => {
                const copyBtn = e.target.closest("[data-copy-val]");
                if (copyBtn) {
                    e.stopPropagation();
                    _copyText(copyBtn.getAttribute("data-copy-val") || "", copyBtn);
                    return;
                }
                const tile = e.target.closest("[data-jump-ep]");
                if (tile) {
                    const epId = tile.getAttribute("data-jump-ep");
                    const targetEl = epId ? document.getElementById(epId) : null;
                    if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
                }
            });
        }
    }

    async function initOrRefresh(forceReload = false) {
        _bindEventsOnce();
        state.baseUrl = window.location.origin;
        const baseUrlEl = document.getElementById("api-docs-base-url");
        if (baseUrlEl) baseUrlEl.textContent = state.baseUrl;

        if (state.catalog && !forceReload) {
            _renderAll();
            return;
        }

        const contentEl = document.getElementById("api-docs-content");
        const tocEl = document.getElementById("api-docs-toc");
        if (contentEl) contentEl.innerHTML = '<div class="api-docs-loading">正在加载全站 API 文档...</div>';
        if (tocEl) tocEl.innerHTML = '<div class="api-docs-loading">正在生成目录...</div>';

        try {
            const resp = await fetch("/api/docs/structured");
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const json = await resp.json();
            state.catalog = json?.data || { chapters: [] };
            if (!state.activeChapterId && state.catalog.chapters?.length) {
                state.activeChapterId = state.catalog.chapters[0].id;
            }
            _renderAll();
            if (forceReload) _toast("API 文档已同步刷新", "success");
        } catch (err) {
            if (contentEl) {
                contentEl.innerHTML = `<div class="api-docs-error">加载 API 文档失败：${_esc(err?.message || err)}</div>`;
            }
            if (tocEl) tocEl.innerHTML = '<div class="api-docs-loading">暂无目录</div>';
        }
    }

    window.ApiDocsUI = {
        initOrRefresh,
    };
})();

