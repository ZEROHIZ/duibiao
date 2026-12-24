/**
 * web/frontend/modules/note_works.js
 * 核心职责：
 * 1. 统一渲染作品展开抽屉（完整文案 / AI 摘要双 Tab 切换 + 脱敏热门评论），按作用域隔离 DOM ID 避免跨表冲突。
 * 2. 驱动对标博主详情页「全部作品」Tab：支持全量拉取、多维排序（最新/获赞/收藏/评论）、状态筛选（全部/有摘要/已转录/待转录）、关键词搜索与分批加载。
 * 3. 提供全局复用方法：renderNoteDrawerInnerHtml、toggleCommentsDrawer、switchNoteContentTab、copyNoteDrawerContent、loadBloggerAllWorks。
 */

(function () {
    const _nwNotesByKey = new Map();
    const _nwActiveTabByKey = new Map();
    let _worksControlsBound = false;
    let _worksCurrentBlogger = "";
    let _worksAllNotes = [];
    let _worksFilteredNotes = [];
    let _worksFilterMode = "all";
    let _worksSortMode = "latest";
    let _worksSearchQuery = "";
    let _worksVisibleLimit = 30;
    const WORKS_BATCH_SIZE = 30;

    function _nwEscapeHtml(val) {
        return String(val == null ? "" : val)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function _nwSafeAttr(val) {
        return _nwEscapeHtml(val);
    }

    function _nwIsUrlDesc(desc) {
        const s = String(desc || "").trim();
        return s.startsWith("http://") || s.startsWith("https://");
    }

    function _nwIsFailedDesc(desc) {
        const s = String(desc || "").trim();
        return s.startsWith("[转录失败");
    }

    function _nwHasTranscript(note) {
        const desc = String(note && note.desc ? note.desc : "").trim();
        return Boolean(desc && !_nwIsUrlDesc(desc) && !_nwIsFailedDesc(desc) && !desc.startsWith("[已取消转录]"));
    }

    function _nwHasSummary(note) {
        const s1 = String(note && note.summary ? note.summary : "").trim();
        const s2 = String(note && note.cleaned_summary ? note.cleaned_summary : "").trim();
        return Boolean(s1 || s2);
    }

    function _nwRenderDescHtml(note) {
        const desc = String(note && note.desc ? note.desc : "");
        const noteId = _nwSafeAttr(note && note.id ? note.id : "");
        const txBtn = noteId && (note.type === "video" || _nwIsUrlDesc(desc))
            ? ` <button type="button" class="btn-single-transcribe" onclick="window.triggerSingleNoteTranscribe && window.triggerSingleNoteTranscribe('${noteId}', this)">🎙️ 单条转录</button>`
            : "";
        if (_nwIsUrlDesc(desc)) {
            const safeUrl = _nwSafeAttr(desc);
            if (note.is_transcribe === 0) {
                return `<span class="note-status-tip">🚫 等得到同步中（已关自动转录） (直链: <a href="${safeUrl}" target="_blank" rel="noopener noreferrer" class="note-inline-link">在新窗口播放</a>)${txBtn}</span>`;
            }
            return `<span class="note-status-tip">⏳ 视频已导入，后台语音转录队列正在排队处理中... (直链: <a href="${safeUrl}" target="_blank" rel="noopener noreferrer" class="note-inline-link">在新窗口播放</a>)${txBtn}</span>`;
        }
        if (_nwIsFailedDesc(desc)) {
            const httpIdx = desc.indexOf("http");
            const cleanUrl = httpIdx >= 0 ? desc.substring(httpIdx).trim() : "#";
            return `<span class="note-status-tip is-warn">❌ 语音转译失败。原视频链接: <a href="${_nwSafeAttr(cleanUrl)}" target="_blank" rel="noopener noreferrer" class="note-inline-link">点击去原视频播放</a>${txBtn}</span>`;
        }
        if (!desc.trim()) {
            return `<span class="note-status-tip">暂无完整文案内容${txBtn}</span>`;
        }
        return `<div class="note-full-text">${_nwEscapeHtml(desc)}</div>`;
    }

    function _nwFormatMarkdownSummary(rawMd, cleanedSummary) {
        const mdText = String(rawMd || "").trim();
        if (mdText) {
            const safeMdInput = mdText.replace(/</g, "&lt;").replace(/>/g, "&gt;");
            if (window.marked && typeof window.marked.parse === "function") {
                try {
                    return `<div class="note-summary-markdown markdown-body">${window.marked.parse(safeMdInput)}</div>`;
                } catch (e) {
                    // fallback below
                }
            }
            return `<div class="note-full-text">${_nwEscapeHtml(mdText)}</div>`;
        }

        const cleanText = String(cleanedSummary || "").trim();
        if (cleanText) {
            const lines = cleanText.split(/<br\s*\/?>|\r?\n/i).map(line => _nwEscapeHtml(line));
            return `<div class="note-summary-markdown">${lines.join("<br>")}</div>`;
        }

        return `<span class="note-status-tip">暂无 Get 笔记 AI 摘要（执行一次「一键同步得到文案」即可自动补齐）。</span>`;
    }

    function _nwBuildCommentsHtml(note) {
        const commentsList = Array.isArray(note && note.comments_list) ? [...note.comments_list] : [];
        if (commentsList.length === 0) {
            return `<div class="lead-text" style="font-style: italic;">暂无采集到的热门评论，待后续脚本自动同步。</div>`;
        }

        commentsList.sort((a, b) => {
            const likesA = a.likeCount !== undefined ? Number(a.likeCount) : (a.likes !== undefined ? Number(a.likes) : 0);
            const likesB = b.likeCount !== undefined ? Number(b.likeCount) : (b.likes !== undefined ? Number(b.likes) : 0);
            return likesB - likesA;
        });

        return commentsList.map(c => {
            const isAuthorBadge = c.is_author ? ` <span class="k-card-niche" style="font-size:0.65rem; padding: 0.05rem 0.25rem;">作者回复</span>` : "";
            const username = _nwEscapeHtml(c.speaker || c.user || "匿名");
            const likes = c.likeCount !== undefined ? Number(c.likeCount) : (c.likes !== undefined ? Number(c.likes) : 0);
            const content = _nwEscapeHtml(c.content || "");
            return `
                <div class="drawer-comment-item">
                    <div style="display: flex; justify-content: space-between; align-items: center;">
                        <span class="drawer-comment-user">${username}${isAuthorBadge}：</span>
                        <span style="font-size: 0.75rem; color: var(--ink-tertiary);">👍 ${isNaN(likes) ? 0 : likes}</span>
                    </div>
                    <div class="drawer-comment-content">${content}</div>
                </div>
            `;
        }).join("");
    }

    function renderNoteDrawerInnerHtml(note, scope = "timeline") {
        const safeScope = String(scope || "timeline").replace(/[^a-zA-Z0-9_-]/g, "");
        const noteId = String(note && note.id ? note.id : "");
        const safeId = _nwSafeAttr(noteId);
        const key = `${safeScope}:${noteId}`;
        _nwNotesByKey.set(key, note);
        if (!_nwActiveTabByKey.has(key)) {
            _nwActiveTabByKey.set(key, "desc");
        }
        const activeTab = _nwActiveTabByKey.get(key) || "desc";

        const hasTx = _nwHasTranscript(note);
        const hasSum = _nwHasSummary(note);
        const descLenLabel = hasTx ? ` (${String(note.desc || "").trim().length}字)` : "";
        const sumStatusLabel = hasSum ? "已生成" : "暂无";

        const descHtml = _nwRenderDescHtml(note);
        const summaryHtml = _nwFormatMarkdownSummary(note.summary, note.cleaned_summary);
        const commentsHtml = _nwBuildCommentsHtml(note);

        const bijiLinkHtml = note && note.biji_post_url
            ? `<a href="${_nwSafeAttr(note.biji_post_url)}" target="_blank" rel="noopener noreferrer" class="note-content-ext-link">得到原文 ↗</a>`
            : "";

        return `
            <div class="comments-drawer-inner" id="drawer-inner-${safeScope}-${safeId}">
                <div class="note-drawer-content-block">
                    <div class="note-content-tabs-row">
                        <div class="note-content-tabs" role="tablist">
                            <button type="button"
                                class="note-content-tab-btn${activeTab === "desc" ? " active" : ""}"
                                id="note-tab-btn-${safeScope}-${safeId}-desc"
                                onclick="switchNoteContentTab('${safeScope}', '${safeId}', 'desc')">
                                完整文案 / 语音转录<span class="note-tab-count">${descLenLabel}</span>
                            </button>
                            <button type="button"
                                class="note-content-tab-btn${activeTab === "summary" ? " active" : ""}"
                                id="note-tab-btn-${safeScope}-${safeId}-summary"
                                onclick="switchNoteContentTab('${safeScope}', '${safeId}', 'summary')">
                                AI 摘要 <span class="note-tab-badge${hasSum ? " is-ready" : ""}">${sumStatusLabel}</span>
                            </button>
                        </div>
                        <div class="note-content-actions">
                            ${bijiLinkHtml}
                            <button type="button" class="note-content-copy-btn" onclick="copyNoteDrawerContent('${safeScope}', '${safeId}')">复制当前内容</button>
                        </div>
                    </div>

                    <div id="note-panel-${safeScope}-${safeId}-desc" class="note-content-panel${activeTab === "desc" ? " active" : ""}">
                        ${descHtml}
                    </div>
                    <div id="note-panel-${safeScope}-${safeId}-summary" class="note-content-panel${activeTab === "summary" ? " active" : ""}">
                        ${summaryHtml}
                    </div>
                </div>

                <h4 class="comments-drawer-title">脱敏热门评论与作者互动监控</h4>
                <div class="drawer-comments-box">
                    ${commentsHtml}
                </div>
            </div>
        `;
    }

    function switchNoteContentTab(scope, noteId, targetTab) {
        const tab = targetTab === "summary" ? "summary" : "desc";
        const key = `${scope}:${noteId}`;
        _nwActiveTabByKey.set(key, tab);

        const descBtn = document.getElementById(`note-tab-btn-${scope}-${noteId}-desc`);
        const sumBtn = document.getElementById(`note-tab-btn-${scope}-${noteId}-summary`);
        const descPanel = document.getElementById(`note-panel-${scope}-${noteId}-desc`);
        const sumPanel = document.getElementById(`note-panel-${scope}-${noteId}-summary`);

        if (descBtn) descBtn.classList.toggle("active", tab === "desc");
        if (sumBtn) sumBtn.classList.toggle("active", tab === "summary");
        if (descPanel) descPanel.classList.toggle("active", tab === "desc");
        if (sumPanel) sumPanel.classList.toggle("active", tab === "summary");
    }

    async function copyNoteDrawerContent(scope, noteId) {
        const key = `${scope}:${noteId}`;
        const note = _nwNotesByKey.get(key);
        if (!note) return;

        const activeTab = _nwActiveTabByKey.get(key) || "desc";
        let textToCopy = "";
        if (activeTab === "summary") {
            textToCopy = String(note.summary || "").trim();
            if (!textToCopy && note.cleaned_summary) {
                textToCopy = String(note.cleaned_summary).replace(/<br\s*\/?>/gi, "\n").trim();
            }
        } else {
            textToCopy = String(note.desc || "").trim();
        }

        if (!textToCopy) {
            if (typeof showToast === "function") {
                showToast(activeTab === "summary" ? "该作品暂无可复制的 AI 摘要" : "该作品暂无可复制的文案内容", "info");
            }
            return;
        }

        try {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(textToCopy);
            } else {
                const ta = document.createElement("textarea");
                ta.value = textToCopy;
                ta.style.position = "fixed";
                ta.style.opacity = "0";
                document.body.appendChild(ta);
                ta.select();
                document.execCommand("copy");
                document.body.removeChild(ta);
            }
            if (typeof showToast === "function") {
                showToast(activeTab === "summary" ? "✓ 已复制 AI 摘要" : "✓ 已复制完整文案", "success");
            }
        } catch (err) {
            if (typeof showToast === "function") {
                showToast(`复制失败: ${err.message}`, "error");
            }
        }
    }

    function toggleCommentsDrawer(noteId, scope) {
        let innerDiv = scope
            ? document.getElementById(`drawer-inner-${scope}-${noteId}`)
            : null;

        if (!innerDiv) {
            innerDiv = document.getElementById(`drawer-inner-${noteId}`)
                || document.querySelector(`[id^="drawer-inner-"][id$="-${noteId}"]`);
        }
        if (!innerDiv) return;

        const isVisible = window.getComputedStyle(innerDiv).display !== "none";
        const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

        if (isVisible) {
            if (reducedMotion || typeof gsap === "undefined") {
                innerDiv.style.display = "none";
                innerDiv.style.opacity = "0";
            } else {
                gsap.to(innerDiv, {
                    opacity: 0,
                    y: -8,
                    duration: 0.2,
                    ease: "power2.in",
                    onComplete: () => {
                        innerDiv.style.display = "none";
                    }
                });
            }
        } else {
            innerDiv.style.display = "block";
            if (reducedMotion || typeof gsap === "undefined") {
                innerDiv.style.opacity = "1";
                innerDiv.style.transform = "none";
            } else {
                gsap.fromTo(
                    innerDiv,
                    { opacity: 0, y: -8 },
                    { opacity: 1, y: 0, duration: 0.28, ease: "power2.out", clearProps: "transform" }
                );
            }
        }
    }

    function _renderWorksBadgesHtml(note) {
        const parts = [];
        if (_nwHasSummary(note)) {
            parts.push(`<span class="note-meta-badge">AI 摘要</span>`);
        }
        if (_nwIsUrlDesc(note.desc) || _nwIsFailedDesc(note.desc)) {
            parts.push(`<span class="note-meta-badge is-pending">待转录</span>`);
        }
        return parts.length ? `<div class="note-title-badges">${parts.join("")}</div>` : "";
    }

    function _applyWorksFilterAndRender(resetLimit = true) {
        if (resetLimit) {
            _worksVisibleLimit = WORKS_BATCH_SIZE;
        }
        const kw = _worksSearchQuery.trim().toLowerCase();

        _worksFilteredNotes = _worksAllNotes.filter(note => {
            if (_worksFilterMode === "has_summary" && !_nwHasSummary(note)) return false;
            if (_worksFilterMode === "transcribed" && !_nwHasTranscript(note)) return false;
            if (_worksFilterMode === "pending" && !(_nwIsUrlDesc(note.desc) || _nwIsFailedDesc(note.desc))) return false;

            if (kw) {
                const hay = [
                    note.title || "",
                    _nwHasTranscript(note) ? (note.desc || "") : "",
                    note.summary || "",
                    note.cleaned_summary || "",
                    note.category || "",
                ].join("\n").toLowerCase();
                if (!hay.includes(kw)) return false;
            }
            return true;
        });

        const countEl = document.getElementById("works-count-summary");
        if (countEl) {
            const sumTotal = _worksAllNotes.filter(_nwHasSummary).length;
            countEl.textContent = `显示 ${_worksFilteredNotes.length} / 共 ${_worksAllNotes.length} 篇（含 AI 摘要 ${sumTotal} 篇）`;
        }

        const tbody = document.querySelector("#table-blogger-all-works tbody");
        const loadMoreWrap = document.getElementById("blogger-works-load-more-wrap");
        const loadMoreBtn = document.getElementById("btn-works-load-more");
        if (!tbody) return;

        if (_worksFilteredNotes.length === 0) {
            tbody.innerHTML = `<tr><td colspan="7" class="lead-text" style="font-style: italic;">当前筛选条件下暂无匹配作品。</td></tr>`;
            if (loadMoreWrap) loadMoreWrap.style.display = "none";
            return;
        }

        const slice = _worksFilteredNotes.slice(0, _worksVisibleLimit);
        tbody.innerHTML = "";
        slice.forEach(note => {
            const safeId = _nwSafeAttr(note.id);
            const pubTime = note.published_at ? _nwEscapeHtml(String(note.published_at).substring(0, 16)) : "—";
            const teardownBtnHtml = note.type === "video"
                ? `<button type="button" class="btn-text" style="color: var(--accent-primary); font-weight: 600; margin-left: 0.45rem;" onclick="triggerVideoTeardown('${safeId}')">AI 拆解</button>`
                : "";

            const tr = document.createElement("tr");
            tr.id = `works-row-${note.id}`;
            tr.innerHTML = `
                <td><span style="font-size: 0.82rem; color: var(--ink-secondary); white-space: nowrap;">${pubTime}</span></td>
                <td>
                    <div style="font-weight: 500; font-family: var(--font-serif);">${_nwEscapeHtml(note.title || "无标题")}</div>
                    ${_renderWorksBadgesHtml(note)}
                </td>
                <td><span style="font-size: 0.8rem; background-color: var(--bg-secondary); padding: 0.15rem 0.4rem;">${note.type === "video" ? "视频" : "图文"}</span></td>
                <td style="color: var(--accent-primary); font-family: var(--font-serif);">${Number(note.likes || 0).toLocaleString()}</td>
                <td>${Number(note.collects || 0).toLocaleString()}</td>
                <td>${Number(note.comments || 0).toLocaleString()}</td>
                <td style="white-space: nowrap;">
                    <button type="button" class="btn-text" style="color: var(--ink-primary); font-weight: 600;" onclick="toggleCommentsDrawer('${safeId}', 'works')">展开内容</button>
                    ${teardownBtnHtml}
                </td>
            `;
            tbody.appendChild(tr);

            const drawerTr = document.createElement("tr");
            drawerTr.className = "row-comments-drawer";
            drawerTr.id = `comments-drawer-works-${note.id}`;
            drawerTr.innerHTML = `<td colspan="7">${renderNoteDrawerInnerHtml(note, "works")}</td>`;
            tbody.appendChild(drawerTr);
        });

        const remaining = _worksFilteredNotes.length - slice.length;
        if (loadMoreWrap && loadMoreBtn) {
            if (remaining > 0) {
                loadMoreWrap.style.display = "flex";
                loadMoreBtn.textContent = `加载更多作品（剩余 ${remaining} 篇）`;
            } else {
                loadMoreWrap.style.display = "none";
            }
        }
    }

    function _bindWorksControlsOnce() {
        if (_worksControlsBound) return;
        _worksControlsBound = true;

        const sortSel = document.getElementById("works-sort-select");
        if (sortSel) {
            sortSel.addEventListener("change", () => {
                _worksSortMode = sortSel.value || "latest";
                if (_worksCurrentBlogger) {
                    loadBloggerAllWorks(_worksCurrentBlogger, { preserveFilters: true });
                }
            });
        }

        const searchInput = document.getElementById("works-search-input");
        let debounceTimer = null;
        if (searchInput) {
            searchInput.addEventListener("input", () => {
                clearTimeout(debounceTimer);
                debounceTimer = setTimeout(() => {
                    _worksSearchQuery = searchInput.value || "";
                    _applyWorksFilterAndRender(true);
                }, 180);
            });
        }

        document.querySelectorAll("#detail-tab-works .works-filter-pill").forEach(btn => {
            btn.addEventListener("click", () => {
                document.querySelectorAll("#detail-tab-works .works-filter-pill").forEach(b => b.classList.remove("active"));
                btn.classList.add("active");
                _worksFilterMode = btn.getAttribute("data-works-filter") || "all";
                _applyWorksFilterAndRender(true);
            });
        });

        const loadMoreBtn = document.getElementById("btn-works-load-more");
        if (loadMoreBtn) {
            loadMoreBtn.addEventListener("click", () => {
                _worksVisibleLimit += WORKS_BATCH_SIZE;
                _applyWorksFilterAndRender(false);
            });
        }
    }

    async function loadBloggerAllWorks(bloggerName, options = {}) {
        _bindWorksControlsOnce();
        const preserveFilters = Boolean(options && options.preserveFilters);
        _worksCurrentBlogger = bloggerName;

        if (!preserveFilters) {
            _worksFilterMode = "all";
            _worksSortMode = "latest";
            _worksSearchQuery = "";
            const sortSel = document.getElementById("works-sort-select");
            if (sortSel) sortSel.value = "latest";
            const searchInp = document.getElementById("works-search-input");
            if (searchInp) searchInp.value = "";
            document.querySelectorAll("#detail-tab-works .works-filter-pill").forEach(btn => {
                btn.classList.toggle("active", btn.getAttribute("data-works-filter") === "all");
            });
        }

        const tbody = document.querySelector("#table-blogger-all-works tbody");
        if (tbody) {
            tbody.innerHTML = `<tr><td colspan="7" class="lead-text">正在加载该博主全部作品...</td></tr>`;
        }

        try {
            const apiBase = typeof API_BASE !== "undefined" ? API_BASE : "";
            const url = `${apiBase}/api/bloggers/${encodeURIComponent(bloggerName)}/notes?limit=500&sort=${encodeURIComponent(_worksSortMode)}`;
            const res = await fetch(url);
            const data = await res.json();
            _worksAllNotes = Array.isArray(data) ? data : [];

            const tabBtn = document.getElementById("detail-tab-btn-works");
            if (tabBtn) {
                tabBtn.textContent = `全部作品 (${_worksAllNotes.length})`;
            }

            _applyWorksFilterAndRender(true);
        } catch (err) {
            if (tbody) {
                tbody.innerHTML = `<tr><td colspan="7" style="color: var(--accent-primary);">全部作品加载失败</td></tr>`;
            }
        }
    }

    function focusBloggerWorkNote(noteId) {
        const targetId = String(noteId || "").trim();
        if (!targetId) return;

        let idx = _worksFilteredNotes.findIndex((n) => String(n.id) === targetId);
        if (idx === -1) {
            _worksFilterMode = "all";
            _worksSearchQuery = "";
            const searchInp = document.getElementById("works-search-input");
            if (searchInp) searchInp.value = "";
            document.querySelectorAll("#detail-tab-works .works-filter-pill").forEach((btn) => {
                btn.classList.toggle("active", btn.getAttribute("data-works-filter") === "all");
            });
            _applyWorksFilterAndRender(true);
            idx = _worksFilteredNotes.findIndex((n) => String(n.id) === targetId);
        }

        if (idx >= _worksVisibleLimit) {
            _worksVisibleLimit = idx + 10;
            _applyWorksFilterAndRender(false);
        }

        const row = document.getElementById(`works-row-${targetId}`);
        if (!row) return;

        const drawer = document.getElementById(`drawer-works-${targetId}`);
        if (!drawer || drawer.style.display === "none") {
            toggleCommentsDrawer(targetId, "works");
        }
        switchNoteContentTab("works", targetId, "desc");
        setTimeout(() => {
            row.scrollIntoView({ behavior: "smooth", block: "center" });
        }, 120);
    }

    window.renderNoteDrawerInnerHtml = renderNoteDrawerInnerHtml;
    window.switchNoteContentTab = switchNoteContentTab;
    window.copyNoteDrawerContent = copyNoteDrawerContent;
    window.toggleCommentsDrawer = toggleCommentsDrawer;
    window.loadBloggerAllWorks = loadBloggerAllWorks;
    window.focusBloggerWorkNote = focusBloggerWorkNote;
})();

