/**
 * web/frontend/modules/x_lists.js
 * 核心职责：X (Twitter) List 海外情报监控前端模块。
 * 主要功能：
 * 1. 加载并管理监控的 X List 清单、登录态与代理状态、以及定时策略（每日固定时间点 / 按小时间隔）。
 * 2. 支持 Docker + noVNC 一键唤起/关闭 X 登录浏览器，并与远程桌面 Tab 联动。
 * 3. 多维筛选海外推文流（高收藏干货 / 小号黑马 / 语种 / 去转推 / 时间窗 / 排序 / 关键词搜索）。
 * 4. 推文卡片快捷操作：跳转原文、标星/忽略、一键转入「故事框架与素材」库。
 */

(function () {
    const state = {
        initialized: false,
        lists: [],
        stats: {},
        auth: {},
        schedule: {},
        syncState: {},
        selectedListId: "all",
        signal: "all",
        aiCategory: "all",
        lang: "all",
        hideRetweets: true,
        statusFilter: "active",
        days: 7,
        sort: "published_at",
        q: "",
        page: 1,
        pageSize: 30,
        hasMore: false,
        tweets: [],
        pollTimer: null,
        asideCollapsed: null,
    };

    const ASIDE_STORAGE_KEY = "x_lists_aside_collapsed";

    function _mediaProxyUrl(rawUrl) {
        return `${_apiBase()}/api/x-lists/media-proxy?url=${encodeURIComponent(rawUrl || "")}`;
    }

    function applyAsideCollapsed(collapsed, persist = false) {
        state.asideCollapsed = !!collapsed;
        if (persist) {
            try { localStorage.setItem(ASIDE_STORAGE_KEY, state.asideCollapsed ? "1" : "0"); } catch (_) {}
        }
        const layout = document.getElementById("x-lists-layout");
        const btn = document.getElementById("btn-x-toggle-aside");
        if (layout) layout.classList.toggle("is-aside-collapsed", state.asideCollapsed);
        if (btn) {
            btn.setAttribute("aria-expanded", state.asideCollapsed ? "false" : "true");
            btn.textContent = state.asideCollapsed ? "⚙ 展开配置栏 ◂" : "⚙ 收起配置栏 ▸";
        }
    }

    function _openLightbox(imgUrl) {
        const box = document.getElementById("ss-image-lightbox");
        const img = document.getElementById("ss-image-lightbox-img");
        if (box && img) {
            img.src = imgUrl;
            box.style.display = "flex";
            box.onclick = () => { box.style.display = "none"; img.src = ""; };
        } else {
            window.open(imgUrl, "_blank", "noopener,noreferrer");
        }
    }

    function _apiBase() {
        return typeof API_BASE !== "undefined" ? API_BASE : "";
    }

    function _esc(str) {
        return String(str ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function _fmtNum(n) {
        const num = Number(n || 0);
        if (num >= 1000000) return (num / 1000000).toFixed(1) + "M";
        if (num >= 10000) return (num / 10000).toFixed(1) + "w";
        if (num >= 1000) return (num / 1000).toFixed(1) + "k";
        return String(num);
    }

    function _fmtTime(isoStr) {
        if (!isoStr) return "—";
        const d = new Date(isoStr);
        if (Number.isNaN(d.getTime())) return isoStr;
        const pad = (x) => String(x).padStart(2, "0");
        return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }

    function _notify(msg, isError = false) {
        const el = document.getElementById("x-lists-toast");
        if (!el) return;
        el.textContent = msg;
        el.className = "x-lists-toast show" + (isError ? " is-error" : "");
        clearTimeout(el._hideTimer);
        el._hideTimer = setTimeout(() => {
            el.classList.remove("show");
        }, 4000);
    }

    async function loadOverview(isPolling = false) {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            state.lists = data.lists || [];
            state.stats = data.stats || {};
            state.auth = data.auth || {};
            state.schedule = data.schedule || {};
            state.syncState = data.sync_state || {};

            renderAuthBox(data.proxy_configured, data.proxy_preview);
            renderListsPanel();
            // 后台轮询时不覆盖正在编辑的定时/接口配置表单，防止用户输入被冲掉
            const schedFormEl = document.getElementById("x-schedule-form");
            const isEditingForm = !!(schedFormEl && schedFormEl.contains(document.activeElement));
            if (!isPolling && !isEditingForm) {
                renderScheduleForm();
            }
            renderStatsStrip();

            // 首次进入时：若已有本地偏好按偏好执行，否则已有 List 时默认收起右侧配置栏以留出全宽阅读区
            if (state.asideCollapsed === null) {
                let saved = null;
                try { saved = localStorage.getItem(ASIDE_STORAGE_KEY); } catch (_) {}
                if (saved === "1" || saved === "0") {
                    applyAsideCollapsed(saved === "1", false);
                } else {
                    applyAsideCollapsed(state.lists.length > 0, false);
                }
            }

            if (state.syncState.is_syncing) {
                startSyncPolling();
            } else {
                stopSyncPolling();
            }
        } catch (err) {
            _notify(`加载 X 情报概览失败: ${err.message}`, true);
        }
    }

    function startSyncPolling() {
        if (state.pollTimer) return;
        state.pollTimer = setInterval(async () => {
            await loadOverview(true);
            if (!state.syncState.is_syncing) {
                await loadTweets(true);
                _notify("X List 同步已完成，推文列表已刷新。");
            }
        }, 4000);
    }

    function stopSyncPolling() {
        if (state.pollTimer) {
            clearInterval(state.pollTimer);
            state.pollTimer = null;
        }
    }

    function renderStatsStrip() {
        const el = document.getElementById("x-lists-stats-strip");
        if (!el) return;
        const s = state.stats || {};
        el.innerHTML = `
            <button type="button" class="x-stat-item x-stat-btn" data-stat-jump="all" title="查看全部推文">
                <span class="x-stat-val">${_fmtNum(s.total_tweets || 0)}</span>
                <span class="x-stat-lbl">已入库推文</span>
            </button>
            <button type="button" class="x-stat-item x-stat-btn" data-stat-jump="dry_goods" title="一键筛选高收藏干货">
                <span class="x-stat-val x-accent">${_fmtNum(s.dry_goods_count || 0)}</span>
                <span class="x-stat-lbl">高收藏干货</span>
            </button>
            <button type="button" class="x-stat-item x-stat-btn" data-stat-jump="dark_horse" title="一键筛选小号黑马">
                <span class="x-stat-val x-accent">${_fmtNum(s.dark_horse_count || 0)}</span>
                <span class="x-stat-lbl">小号黑马</span>
            </button>
            <button type="button" class="x-stat-item x-stat-btn" data-stat-jump="starred" title="一键查看已标星推文">
                <span class="x-stat-val">${_fmtNum(s.starred_count || 0)}</span>
                <span class="x-stat-lbl">★ 已标星（待看夹）</span>
            </button>
        `;
        el.querySelectorAll("[data-stat-jump]").forEach((btn) => {
            btn.onclick = () => {
                const target = btn.getAttribute("data-stat-jump");
                if (target === "starred") {
                    state.signal = "all";
                    state.statusFilter = "starred";
                    state.days = 0;
                    const stSel = document.getElementById("x-filter-status");
                    const daysSel = document.getElementById("x-filter-days");
                    if (stSel) stSel.value = "starred";
                    if (daysSel) daysSel.value = "0";
                } else {
                    state.signal = target;
                    state.statusFilter = "active";
                    const stSel = document.getElementById("x-filter-status");
                    if (stSel) stSel.value = "active";
                }
                document.querySelectorAll("[data-x-signal]").forEach((b) => {
                    b.classList.toggle("active", b.getAttribute("data-x-signal") === state.signal);
                });
                loadTweets(true);
            };
        });
    }

    function renderAuthBox(proxyConfigured, proxyPreview) {
        const box = document.getElementById("x-auth-status-box");
        if (!box) return;
        const auth = state.auth || {};
        const sync = state.syncState || {};
        const isLoggedIn = auth.auth_state === "logged_in" && !!auth.has_credentials;
        const isBrowserOpen = !!auth.login_browser_open;
        const isDocker = !!auth.is_docker;
        const credLine = auth.has_credentials
            ? `纯协议凭证就绪：auth_token (${_esc(auth.auth_token_masked)}) / ct0 (${_esc(auth.ct0_masked)})`
            : "尚未提取凭证：请下方粘贴 auth_token/ct0，或打开浏览器登录自动提取。";

        const statusBadge = isBrowserOpen
            ? `<span class="x-badge is-warn">登录提参窗口已开启 (${isDocker ? "远程桌面" : "本机窗口"})</span>`
            : isLoggedIn
            ? `<span class="x-badge is-ok">纯协议模式已就绪</span>`
            : `<span class="x-badge is-err">未配置凭证 / 已失效</span>`;

        const proxyText = proxyConfigured
            ? `复用系统代理：${_esc(proxyPreview)}`
            : `未配置系统代理（如国内访问受限请先在「系统设置」配置 proxy_url）`;

        const syncText = sync.is_syncing
            ? `正在纯协议采集 List ${_esc(sync.current_list_id)}...`
            : sync.last_batch_sync_iso
            ? `上次全量同步：${_esc(sync.last_batch_sync_iso)}`
            : `尚未执行全量同步`;

        box.innerHTML = `
            <div class="x-auth-row">${statusBadge}</div>
            <p class="x-aside-meta">${credLine}</p>
            <p class="x-aside-meta">${proxyText}</p>
            <p class="x-aside-meta">${syncText}</p>
            ${auth.last_error ? `<p class="x-aside-err">提示：${_esc(auth.last_error)}</p>` : ""}
            <div class="x-btn-stack">
                ${
                    isBrowserOpen
                        ? `${isDocker ? `<button type="button" class="btn-primary" id="btn-x-goto-novnc">前往远程桌面完成登录</button>` : ""}
                           <button type="button" class="btn-secondary" id="btn-x-close-login">关闭并提取凭证</button>`
                        : `<button type="button" class="btn-secondary" id="btn-x-open-login">${isDocker ? "打开远程桌面登录并提取凭证" : "打开本机浏览器登录并提取凭证"}</button>`
                }
                <button type="button" class="btn-primary" id="btn-x-sync-all" ${sync.is_syncing ? "disabled" : ""}>
                    ${sync.is_syncing ? "同步中..." : "立即同步全部 List"}
                </button>
            </div>
        `;

        const btnOpen = document.getElementById("btn-x-open-login");
        if (btnOpen) btnOpen.onclick = openLoginBrowser;
        const btnClose = document.getElementById("btn-x-close-login");
        if (btnClose) btnClose.onclick = closeLoginBrowser;
        const btnVnc = document.getElementById("btn-x-goto-novnc");
        if (btnVnc) btnVnc.onclick = () => { if (typeof switchTab === "function") switchTab("novnc"); };
        const btnSyncAll = document.getElementById("btn-x-sync-all");
        if (btnSyncAll) btnSyncAll.onclick = syncAllLists;
    }

    function renderListsPanel() {
        const container = document.getElementById("x-lists-sidebar-items");
        const selectEl = document.getElementById("x-filter-list");
        if (!container) return;

        if (selectEl) {
            const cur = state.selectedListId;
            selectEl.innerHTML = `<option value="all">全部监控 List (${state.lists.length})</option>` +
                state.lists.map((l) => `<option value="${_esc(l.list_id)}" ${cur === l.list_id ? "selected" : ""}>${_esc(l.name)} (${l.tweet_count || 0})</option>`).join("");
        }

        if (!state.lists.length) {
            container.innerHTML = `<p class="x-empty-hint">暂未添加 X List，请在下方粘贴 List 链接添加。</p>`;
            return;
        }

        container.innerHTML = state.lists.map((item) => {
            const statusMap = {
                ok: "正常",
                running: "采集中",
                auth_required: "需登录",
                error: "失败",
                idle: "待同步",
            };
            const stText = statusMap[item.last_status] || item.last_status || "待同步";
            const isActive = state.selectedListId === item.list_id;
            return `
                <div class="x-list-card ${isActive ? "is-selected" : ""} ${item.enabled ? "" : "is-disabled"}">
                    <div class="x-list-card-head">
                        <button type="button" class="x-list-name-btn" data-select-list="${_esc(item.list_id)}">
                            ${_esc(item.name)}
                        </button>
                        <span class="x-list-status is-${_esc(item.last_status || "idle")}">${stText}</span>
                    </div>
                    <div class="x-list-card-meta">
                        <span>ID: ${_esc(item.list_id)}</span>
                        <span>推文 ${item.tweet_count || 0} · 高信号 ${item.signal_count || 0}</span>
                    </div>
                    <div class="x-list-card-meta">
                        <span>上次同步：${_fmtTime(item.last_synced_at)}</span>
                    </div>
                    ${item.last_error ? `<div class="x-aside-err">${_esc(item.last_error)}</div>` : ""}
                    <div class="x-list-card-actions">
                        <button type="button" class="btn-text" data-sync-list="${_esc(item.list_id)}">同步</button>
                        <button type="button" class="btn-text" data-toggle-list="${_esc(item.list_id)}" data-enabled="${item.enabled ? 1 : 0}">
                            ${item.enabled ? "停用" : "启用"}
                        </button>
                        <button type="button" class="btn-text x-danger-text" data-del-list="${_esc(item.list_id)}">删除</button>
                    </div>
                </div>
            `;
        }).join("");

        container.querySelectorAll("[data-select-list]").forEach((btn) => {
            btn.onclick = () => {
                const lid = btn.getAttribute("data-select-list");
                state.selectedListId = state.selectedListId === lid ? "all" : lid;
                renderListsPanel();
                loadTweets(true);
            };
        });
        container.querySelectorAll("[data-sync-list]").forEach((btn) => {
            btn.onclick = () => syncSingleList(btn.getAttribute("data-sync-list"));
        });
        container.querySelectorAll("[data-toggle-list]").forEach((btn) => {
            btn.onclick = () => toggleListEnabled(
                btn.getAttribute("data-toggle-list"),
                btn.getAttribute("data-enabled") !== "1"
            );
        });
        container.querySelectorAll("[data-del-list]").forEach((btn) => {
            btn.onclick = () => deleteList(btn.getAttribute("data-del-list"));
        });
    }

    function renderScheduleForm() {
        const s = state.schedule || {};
        const chk = document.getElementById("x-sched-enabled");
        const modeSel = document.getElementById("x-sched-mode");
        const dailyInp = document.getElementById("x-sched-daily-times");
        const intInp = document.getElementById("x-sched-interval-hours");
        const stopInp = document.getElementById("x-sched-stop-existing");
        const qidInp = document.getElementById("x-sched-query-id");
        const pMinInp = document.getElementById("x-sched-page-min");
        const pMaxInp = document.getElementById("x-sched-page-max");
        const aiChk = document.getElementById("x-sched-ai-enabled");
        const aiTimesInp = document.getElementById("x-sched-ai-times");
        const aiRoundsInp = document.getElementById("x-sched-ai-rounds");
        const aiBatchInp = document.getElementById("x-sched-ai-batch");

        if (chk) chk.checked = s.x_list_sync_enabled !== false;
        if (modeSel) modeSel.value = s.x_list_schedule_mode || "daily_times";
        if (dailyInp) dailyInp.value = (s.x_list_daily_times || ["08:30", "14:00", "21:00"]).join(", ");
        if (intInp) intInp.value = s.x_list_interval_hours || 4;
        if (stopInp) stopInp.value = s.x_list_stop_after_existing ?? 15;
        if (qidInp) qidInp.value = s.x_list_query_id || "UMc_lPEeKz_WiKSY8ZT7yw";
        if (pMinInp) pMinInp.value = s.x_list_page_count_min ?? 2;
        if (pMaxInp) pMaxInp.value = s.x_list_page_count_max ?? 4;
        if (aiChk) aiChk.checked = !!s.x_list_ai_classify_enabled;
        if (aiTimesInp) aiTimesInp.value = (s.x_list_ai_classify_times || ["09:00", "21:30"]).join(", ");
        if (aiRoundsInp) aiRoundsInp.value = s.x_list_ai_classify_rounds ?? 2;
        if (aiBatchInp) aiBatchInp.value = s.x_list_ai_classify_batch_size ?? 20;
        updateScheduleModeVisibility();
    }

    function updateScheduleModeVisibility() {
        const mode = document.getElementById("x-sched-mode")?.value || "daily_times";
        const dailyGrp = document.getElementById("x-sched-daily-group");
        const intGrp = document.getElementById("x-sched-interval-group");
        if (dailyGrp) dailyGrp.style.display = mode === "daily_times" ? "block" : "none";
        if (intGrp) intGrp.style.display = mode === "interval_hours" ? "block" : "none";
    }

    async function loadTweets(reset = true) {
        if (reset) {
            state.page = 1;
            state.tweets = [];
        }
        const params = new URLSearchParams({
            list_id: state.selectedListId,
            signal: state.signal,
            ai_category: state.aiCategory,
            lang: state.lang,
            hide_retweets: state.hideRetweets ? "true" : "false",
            status: state.statusFilter,
            days: String(state.days),
            sort: state.sort,
            q: state.q,
            page: String(state.page),
            page_size: String(state.pageSize),
        });
        const feedEl = document.getElementById("x-tweets-feed");
        if (reset && feedEl) {
            feedEl.innerHTML = `<div class="x-empty-hint">正在加载推文...</div>`;
        }
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets?${params.toString()}`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            const items = data.items || [];
            state.tweets = reset ? items : state.tweets.concat(items);
            state.hasMore = !!data.has_more;
            renderTweetsFeed(data.total || 0);
        } catch (err) {
            if (feedEl) feedEl.innerHTML = `<div class="x-aside-err">加载失败：${_esc(err.message)}</div>`;
        }
    }

    function renderTweetsFeed(totalCount) {
        const feedEl = document.getElementById("x-tweets-feed");
        const countEl = document.getElementById("x-feed-total-count");
        const moreBtn = document.getElementById("btn-x-load-more");
        if (countEl) countEl.textContent = `共 ${totalCount} 条匹配推文`;
        if (moreBtn) moreBtn.style.display = state.hasMore ? "inline-block" : "none";
        if (!feedEl) return;

        if (!state.tweets.length) {
            feedEl.innerHTML = `
                <div class="x-empty-state">
                    <h4 class="serif-title">当前筛选条件下暂无推文</h4>
                    <p>请先在右侧添加 X List 并点击同步，或放宽上方信号/时间窗筛选条件。</p>
                </div>
            `;
            return;
        }

        feedEl.innerHTML = state.tweets.map((tw) => {
            const badges = [];
            const aiCatMap = {
                skill: "可做 Skill",
                tutorial: "实操教程",
                business: "商业案例",
                trend: "观点趋势",
                skip: "纯资讯跳过",
            };
            if (tw.ai_category && aiCatMap[tw.ai_category]) {
                const isSkip = tw.ai_category === "skip";
                badges.push(`<span class="x-signal-badge ${isSkip ? "is-muted" : "is-ai"}">AI · ${aiCatMap[tw.ai_category]}</span>`);
            }
            if (tw.signal_tag === "dry_goods" || tw.signal_tag === "both") {
                badges.push(`<span class="x-signal-badge is-dry">高收藏干货 · 收藏比 ${Number(tw.bookmark_ratio || 0).toFixed(2)}</span>`);
            }
            if (tw.signal_tag === "dark_horse" || tw.signal_tag === "both") {
                badges.push(`<span class="x-signal-badge is-dark">小号黑马 · ${Number(tw.viral_ratio || 0).toFixed(1)}x</span>`);
            }
            if (tw.is_retweet) {
                badges.push(`<span class="x-signal-badge is-muted">转推</span>`);
            }
            if (tw.lang) {
                badges.push(`<span class="x-signal-badge is-muted">${_esc(tw.lang.toUpperCase())}</span>`);
            }

            const mediaItems = tw.media || [];
            const photos = mediaItems.filter((m) => m.type !== "video" && m.url);
            const videos = mediaItems.filter((m) => m.type === "video" && m.url);
            let mediaHtml = "";
            if (photos.length) {
                const gridClass = photos.length === 1 ? "cols-1" : photos.length === 2 ? "cols-2" : photos.length <= 4 ? "cols-3" : "cols-4";
                mediaHtml += `<div class="x-media-grid ${gridClass}">` +
                    photos.map((m, idx) => {
                        const proxied = _mediaProxyUrl(m.url);
                        return `<button type="button" class="x-media-thumb-btn" data-zoom-img="${_esc(proxied)}" title="点击放大查看图片 #${idx + 1}">
                            <img src="${_esc(proxied)}" alt="推文配图 ${idx + 1}" loading="lazy" class="x-media-img" onerror="this.closest('.x-media-thumb-btn').innerHTML='[图片加载失败]'">
                        </button>`;
                    }).join("") +
                    `</div>`;
            }
            if (videos.length) {
                mediaHtml += `<div class="x-media-videos">` +
                    videos.map((m) => {
                        const proxied = _mediaProxyUrl(m.url);
                        return `<video class="x-media-video" controls preload="metadata" playsinline src="${_esc(proxied)}"></video>`;
                    }).join("") +
                    `</div>`;
            }

            const isZh = String(tw.lang || "").toLowerCase().startsWith("zh");
            const hasZh = !!(tw.text_zh && tw.text_zh.trim());
            const isStarred = tw.status === "starred";
            const isUsed = tw.status === "used" || Number(tw.material_id || 0) > 0;

            return `
                <article class="x-tweet-card" data-tweet-id="${_esc(tw.tweet_id)}">
                    <div class="x-tweet-header">
                        <div class="x-tweet-author">
                            <strong class="x-author-name">${_esc(tw.author_name || tw.author || "Unknown")}</strong>
                            <span class="x-author-handle">@${_esc(tw.author || "")}</span>
                            ${tw.is_blue_verified ? `<span class="x-verified-dot" title="蓝 V 认证">✓</span>` : ""}
                            <span class="x-author-followers">粉丝 ${_fmtNum(tw.followers)}</span>
                        </div>
                        <time class="x-tweet-time">${_fmtTime(tw.published_at || tw.first_seen_at)}</time>
                    </div>

                    ${badges.length ? `<div class="x-tweet-badges">${badges.join("")}</div>` : ""}

                    ${tw.ai_summary ? `<div class="x-ai-summary-bar"><span class="x-zh-label">AI 爆点速览</span> ${_esc(tw.ai_summary)}</div>` : ""}

                    <div class="x-tweet-body">${_esc(tw.text).replace(/\n/g, "<br>")}</div>

                    ${hasZh ? `<details class="x-tweet-zh" open><summary class="x-zh-label">中文译文（点击收起 / 展开）</summary><div class="x-zh-text">${_esc(tw.text_zh).replace(/\n/g, "<br>")}</div></details>` : ""}

                    ${mediaHtml ? `<div class="x-tweet-media-wrap">${mediaHtml}</div>` : ""}

                    <div class="x-tweet-footer">
                        <div class="x-tweet-metrics">
                            <span class="x-metric-chip"><small>曝光</small><b>${_fmtNum(tw.views)}</b></span>
                            <span class="x-metric-chip"><small>点赞</small><b>${_fmtNum(tw.likes)}</b></span>
                            <span class="x-metric-chip ${Number(tw.bookmarks || 0) >= 100 ? "is-hot" : ""}"><small>收藏</small><b>${_fmtNum(tw.bookmarks)}</b></span>
                            <span class="x-metric-chip"><small>转发</small><b>${_fmtNum(tw.retweets)}</b></span>
                            <span class="x-metric-chip ${Number(tw.bookmark_ratio || 0) >= 0.4 ? "is-hot" : ""}"><small>收藏比</small><b>${Number(tw.bookmark_ratio || 0).toFixed(2)}</b></span>
                            <span class="x-metric-chip ${Number(tw.viral_ratio || 0) >= 5.0 ? "is-hot" : ""}"><small>爆文倍</small><b>${Number(tw.viral_ratio || 0).toFixed(1)}x</b></span>
                        </div>
                        <div class="x-tweet-actions">
                            ${!isZh ? `<button type="button" class="btn-text" data-translate-tweet="${_esc(tw.tweet_id)}">${hasZh ? "重译" : "译成中文"}</button>` : ""}
                            <a class="btn-text" href="${_esc(tw.url)}" target="_blank" rel="noopener noreferrer">跳转原文 ↗</a>
                            <button type="button" class="btn-text ${isUsed ? "x-used-text" : "x-accent-text"}" data-to-material="${_esc(tw.tweet_id)}">
                                ${isUsed ? "已入素材库" : "转入故事素材"}
                            </button>
                            <button type="button" class="btn-text" data-star-tweet="${_esc(tw.tweet_id)}" data-starred="${isStarred ? 1 : 0}">
                                ${isStarred ? "★ 已标星" : "☆ 标星"}
                            </button>
                            <button type="button" class="btn-text" data-ignore-tweet="${_esc(tw.tweet_id)}">忽略</button>
                        </div>
                    </div>
                </article>
            `;
        }).join("");

        feedEl.querySelectorAll("[data-zoom-img]").forEach((btn) => {
            btn.onclick = () => _openLightbox(btn.getAttribute("data-zoom-img"));
        });
        feedEl.querySelectorAll("[data-translate-tweet]").forEach((btn) => {
            btn.onclick = () => translateSingleTweet(btn.getAttribute("data-translate-tweet"), btn);
        });

        feedEl.querySelectorAll("[data-to-material]").forEach((btn) => {
            btn.onclick = () => sendToMaterial(btn.getAttribute("data-to-material"), btn);
        });
        feedEl.querySelectorAll("[data-star-tweet]").forEach((btn) => {
            btn.onclick = () => {
                const tid = btn.getAttribute("data-star-tweet");
                const nextStatus = btn.getAttribute("data-starred") === "1" ? "unread" : "starred";
                updateTweetStatus(tid, nextStatus);
            };
        });
        feedEl.querySelectorAll("[data-ignore-tweet]").forEach((btn) => {
            btn.onclick = () => updateTweetStatus(btn.getAttribute("data-ignore-tweet"), "ignored");
        });
    }

    async function addNewList(e) {
        e.preventDefault();
        const urlInp = document.getElementById("x-new-list-url");
        const nameInp = document.getElementById("x-new-list-name");
        const url = (urlInp?.value || "").trim();
        const name = (nameInp?.value || "").trim();
        if (!url || !name) {
            _notify("请填写 X List 链接和名称。", true);
            return;
        }
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ url, name }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            urlInp.value = "";
            nameInp.value = "";
            _notify(`已添加 X List「${name}」`);
            await loadOverview();
        } catch (err) {
            _notify(`添加失败: ${err.message}`, true);
        }
    }

    async function toggleListEnabled(listId, enabled) {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/${encodeURIComponent(listId)}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ enabled }),
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            _notify(enabled ? "已启用该 List" : "已停用该 List");
            await loadOverview();
        } catch (err) {
            _notify(`操作失败: ${err.message}`, true);
        }
    }

    async function deleteList(listId) {
        if (!confirm(`确认删除监控 List (${listId}) 吗？（已入库推文不会删除）`)) return;
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/${encodeURIComponent(listId)}`, { method: "DELETE" });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            if (state.selectedListId === listId) state.selectedListId = "all";
            _notify("已删除该 List");
            await loadOverview();
            await loadTweets(true);
        } catch (err) {
            _notify(`删除失败: ${err.message}`, true);
        }
    }

    async function syncSingleList(listId) {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/${encodeURIComponent(listId)}/sync`, { method: "POST" });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || "已开始同步");
            await loadOverview();
            startSyncPolling();
        } catch (err) {
            _notify(`同步启动失败: ${err.message}`, true);
        }
    }

    async function syncAllLists() {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/sync-all`, { method: "POST" });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || "已启动全量同步");
            await loadOverview();
            startSyncPolling();
        } catch (err) {
            _notify(`同步启动失败: ${err.message}`, true);
        }
    }

    async function openLoginBrowser() {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/auth/open-browser`, { method: "POST" });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || "已在远程桌面启动 X 登录浏览器");
            await loadOverview();
        } catch (err) {
            _notify(`启动登录浏览器失败: ${err.message}`, true);
        }
    }

    async function closeLoginBrowser() {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/auth/close-browser`, { method: "POST" });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || "已关闭并保存登录态");
            await loadOverview();
        } catch (err) {
            _notify(`关闭失败: ${err.message}`, true);
        }
    }

    async function saveManualCredentials(e) {
        e.preventDefault();
        const atInp = document.getElementById("x-cred-auth-token");
        const ct0Inp = document.getElementById("x-cred-ct0");
        const auth_token = (atInp?.value || "").trim();
        const ct0 = (ct0Inp?.value || "").trim();
        if (!auth_token || !ct0) {
            _notify("请同时填写 auth_token 和 ct0。", true);
            return;
        }
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/auth/credentials`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ auth_token, ct0 }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            if (atInp) atInp.value = "";
            if (ct0Inp) ct0Inp.value = "";
            _notify(data.message || "X 协议凭证已保存");
            await loadOverview(false);
        } catch (err) {
            _notify(`保存凭证失败: ${err.message}`, true);
        }
    }

    async function saveSchedule(e) {
        e.preventDefault();
        const enabled = !!document.getElementById("x-sched-enabled")?.checked;
        const mode = document.getElementById("x-sched-mode")?.value || "daily_times";
        const dailyRaw = document.getElementById("x-sched-daily-times")?.value || "";
        const dailyTimes = dailyRaw.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
        const intervalHours = Number(document.getElementById("x-sched-interval-hours")?.value || 4);
        const stopAfter = Number(document.getElementById("x-sched-stop-existing")?.value || 15);
        const queryId = (document.getElementById("x-sched-query-id")?.value || "").trim() || "UMc_lPEeKz_WiKSY8ZT7yw";
        const pageMin = Number(document.getElementById("x-sched-page-min")?.value || 2);
        const pageMax = Number(document.getElementById("x-sched-page-max")?.value || 4);
        const aiEnabled = !!document.getElementById("x-sched-ai-enabled")?.checked;
        const aiTimesRaw = document.getElementById("x-sched-ai-times")?.value || "";
        const aiTimes = aiTimesRaw.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
        const aiRounds = Number(document.getElementById("x-sched-ai-rounds")?.value || 2);
        const aiBatch = Number(document.getElementById("x-sched-ai-batch")?.value || 20);
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/schedule`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    x_list_sync_enabled: enabled,
                    x_list_schedule_mode: mode,
                    x_list_daily_times: dailyTimes,
                    x_list_interval_hours: intervalHours,
                    x_list_stop_after_existing: stopAfter,
                    x_list_query_id: queryId,
                    x_list_page_count_min: pageMin,
                    x_list_page_count_max: pageMax,
                    x_list_ai_classify_enabled: aiEnabled,
                    x_list_ai_classify_times: aiTimes,
                    x_list_ai_classify_rounds: aiRounds,
                    x_list_ai_classify_batch_size: aiBatch,
                }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            state.schedule = data.schedule || {};
            renderScheduleForm();
            _notify("协议与定时配置已保存");
        } catch (err) {
            _notify(`保存配置失败: ${err.message}`, true);
        }
    }

    async function translateSingleTweet(tweetId, btn) {
        try {
            if (btn) { btn.disabled = true; btn.textContent = "翻译中..."; }
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets/${encodeURIComponent(tweetId)}/translate`, {
                method: "POST",
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            const target = state.tweets.find((t) => t.tweet_id === tweetId);
            if (target) target.text_zh = data.text_zh || "";
            renderTweetsFeed(state.tweets.length);
        } catch (err) {
            _notify(`翻译失败: ${err.message}`, true);
            if (btn) { btn.disabled = false; btn.textContent = "译成中文"; }
        }
    }

    async function runAiClassify() {
        const btn = document.getElementById("btn-x-ai-classify");
        const batchSize = Number(state.schedule?.x_list_ai_classify_batch_size || document.getElementById("x-sched-ai-batch")?.value || 20);
        try {
            if (btn) { btn.disabled = true; btn.textContent = `🤖 AI 打标中 (${batchSize}条)...`; }
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets/ai-classify`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    list_id: state.selectedListId,
                    days: state.days || 7,
                    signal: state.signal === "all" ? "signal_any" : state.signal,
                    limit: batchSize,
                    force: false,
                }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || `AI 分类打标完成（${data.classified_count || 0} 条）`);
            await loadTweets(true);
        } catch (err) {
            _notify(`AI 分类打标失败: ${err.message}`, true);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = "🤖 AI 分类打标"; }
        }
    }

    async function translateCurrentPage() {
        const btn = document.getElementById("btn-x-translate-page");
        const ids = state.tweets
            .filter((t) => !String(t.lang || "").toLowerCase().startsWith("zh") && !(t.text_zh && t.text_zh.trim()))
            .map((t) => t.tweet_id)
            .slice(0, 25);
        if (!ids.length) {
            _notify("当前页外文推文均已翻译（或全是中文）。");
            return;
        }
        try {
            if (btn) { btn.disabled = true; btn.textContent = `翻译中 (${ids.length})...`; }
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets/translate-batch`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ tweet_ids: ids }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            const map = data.translated || {};
            state.tweets.forEach((t) => {
                if (map[t.tweet_id]) t.text_zh = map[t.tweet_id];
            });
            renderTweetsFeed(state.tweets.length);
            _notify(`已完成 ${data.count || 0} 条外文推文翻译并缓存。`);
        } catch (err) {
            _notify(`批量翻译失败: ${err.message}`, true);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = "译 · 翻译本页外文"; }
        }
    }

    async function sendToMaterial(tweetId, btn) {
        try {
            if (btn) btn.disabled = true;
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets/${encodeURIComponent(tweetId)}/to-material`, {
                method: "POST",
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
            _notify(data.message || "已转入故事素材库");
            await loadTweets(true);
        } catch (err) {
            _notify(`转入素材库失败: ${err.message}`, true);
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function updateTweetStatus(tweetId, status) {
        try {
            const res = await fetch(`${_apiBase()}/api/x-lists/tweets/${encodeURIComponent(tweetId)}/status`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ status }),
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            await loadOverview();
            await loadTweets(true);
        } catch (err) {
            _notify(`状态更新失败: ${err.message}`, true);
        }
    }

    function bindEvents() {
        document.querySelectorAll("[data-x-signal]").forEach((btn) => {
            btn.onclick = () => {
                document.querySelectorAll("[data-x-signal]").forEach((b) => b.classList.remove("active"));
                btn.classList.add("active");
                state.signal = btn.getAttribute("data-x-signal") || "all";
                loadTweets(true);
            };
        });

        const listSel = document.getElementById("x-filter-list");
        if (listSel) listSel.onchange = () => { state.selectedListId = listSel.value; renderListsPanel(); loadTweets(true); };

        const aiCatSel = document.getElementById("x-filter-ai-cat");
        if (aiCatSel) aiCatSel.onchange = () => { state.aiCategory = aiCatSel.value; loadTweets(true); };

        const langSel = document.getElementById("x-filter-lang");
        if (langSel) langSel.onchange = () => { state.lang = langSel.value; loadTweets(true); };

        const daysSel = document.getElementById("x-filter-days");
        if (daysSel) daysSel.onchange = () => { state.days = Number(daysSel.value); loadTweets(true); };

        const sortSel = document.getElementById("x-filter-sort");
        if (sortSel) sortSel.onchange = () => { state.sort = sortSel.value; loadTweets(true); };

        const statusSel = document.getElementById("x-filter-status");
        if (statusSel) statusSel.onchange = () => { state.statusFilter = statusSel.value; loadTweets(true); };

        const hideRt = document.getElementById("x-filter-hide-rt");
        if (hideRt) hideRt.onchange = () => { state.hideRetweets = !!hideRt.checked; loadTweets(true); };

        const searchInp = document.getElementById("x-filter-q");
        if (searchInp) {
            let timer = null;
            searchInp.oninput = () => {
                clearTimeout(timer);
                timer = setTimeout(() => {
                    state.q = searchInp.value.trim();
                    loadTweets(true);
                }, 320);
            };
        }

        const moreBtn = document.getElementById("btn-x-load-more");
        if (moreBtn) {
            moreBtn.onclick = () => {
                state.page += 1;
                loadTweets(false);
            };
        }

        const addForm = document.getElementById("x-add-list-form");
        if (addForm) addForm.onsubmit = addNewList;

        const credForm = document.getElementById("x-cred-form");
        if (credForm) credForm.onsubmit = saveManualCredentials;

        const schedForm = document.getElementById("x-schedule-form");
        if (schedForm) schedForm.onsubmit = saveSchedule;

        const schedMode = document.getElementById("x-sched-mode");
        if (schedMode) schedMode.onchange = updateScheduleModeVisibility;

        const toggleAsideBtn = document.getElementById("btn-x-toggle-aside");
        if (toggleAsideBtn) {
            toggleAsideBtn.onclick = () => applyAsideCollapsed(!state.asideCollapsed, true);
        }

        const headerSyncBtn = document.getElementById("btn-x-header-sync");
        if (headerSyncBtn) headerSyncBtn.onclick = syncAllLists;

        const translatePageBtn = document.getElementById("btn-x-translate-page");
        if (translatePageBtn) translatePageBtn.onclick = translateCurrentPage;

        const aiClassifyBtn = document.getElementById("btn-x-ai-classify");
        if (aiClassifyBtn) aiClassifyBtn.onclick = runAiClassify;
    }

    async function initOrRefresh() {
        if (!state.initialized) {
            state.initialized = true;
            bindEvents();
        }
        await loadOverview();
        await loadTweets(true);
    }

    window.XListsUI = { initOrRefresh };
})();

