/**
 * web/frontend/modules/trending.js
 * 核心职责：全网热搜与流量外壳模块前端控制器。
 * 主要功能：
 * 1. 从 GET /api/trending 拉取飞书同步的近 3 天热点、跨平台共振事件簇、赛道交集与统计分布。
 * 2. 支持日期、平台降噪（默认隐藏极客/羊毛社区）、领域、情绪、选题价值、与我赛道交集与关键词多维筛选。
 * 3. 支持点击「同步飞书近3天热点」实时从飞书拉取最新数据并刷新看板。
 * 4. 遵守 prefers-reduced-motion 的 GSAP 轻量列表入场动画。
 */

let _trendingControlsBound = false;
let _trendingCurrentView = "clusters"; // "clusters" | "items"
let _trendingPayload = null;
let _trendingRenderedCount = 0;
const TRENDING_BATCH_SIZE = 20;

function _escapeHtml(str) {
    return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function _valueBadgeClass(tv) {
    if (!tv) return "tv-b";
    if (tv.startsWith("S")) return "tv-s";
    if (tv.startsWith("A")) return "tv-a";
    if (tv.includes("过滤")) return "tv-noise";
    return "tv-b";
}

function _bindTrendingControlsOnce() {
    if (_trendingControlsBound) return;
    _trendingControlsBound = true;

    const btnSync = document.getElementById("btn-sync-feishu-trending");
    if (btnSync) btnSync.addEventListener("click", triggerFeishuTrendingSync);

    const viewTabs = document.querySelectorAll("[data-trending-view]");
    viewTabs.forEach((btn) => {
        btn.addEventListener("click", () => {
            _trendingCurrentView = btn.getAttribute("data-trending-view") || "clusters";
            viewTabs.forEach((b) => b.classList.toggle("active", b === btn));
            _renderTrendingMainList(true);
        });
    });

    ["trending-toggle-geek", "trending-toggle-noise", "trending-toggle-niche-only",
     "trending-filter-domain", "trending-filter-emotion", "trending-filter-value"].forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.addEventListener("change", () => {
            if (id === "trending-toggle-niche-only") {
                _renderTrendingMainList(true);
            } else {
                loadTrendingTopicsData();
            }
        });
    });

    const searchInput = document.getElementById("trending-search-input");
    if (searchInput) {
        let timer = null;
        searchInput.addEventListener("input", () => {
            clearTimeout(timer);
            timer = setTimeout(() => loadTrendingTopicsData(), 280);
        });
    }

    const btnReset = document.getElementById("btn-trending-reset");
    if (btnReset) {
        btnReset.addEventListener("click", () => {
            document.querySelectorAll("#trending-date-pills .trending-pill").forEach((p) => {
                p.classList.toggle("active", p.getAttribute("data-date") === "all");
            });
            const geek = document.getElementById("trending-toggle-geek");
            const noise = document.getElementById("trending-toggle-noise");
            const nicheOnly = document.getElementById("trending-toggle-niche-only");
            const dom = document.getElementById("trending-filter-domain");
            const emo = document.getElementById("trending-filter-emotion");
            const val = document.getElementById("trending-filter-value");
            const q = document.getElementById("trending-search-input");
            if (geek) geek.checked = false;
            if (noise) noise.checked = true;
            if (nicheOnly) nicheOnly.checked = false;
            if (dom) dom.value = "all";
            if (emo) emo.value = "all";
            if (val) val.value = "all";
            if (q) q.value = "";
            loadTrendingTopicsData();
        });
    }

    const btnFocusNiche = document.getElementById("btn-trending-focus-niche");
    if (btnFocusNiche) {
        btnFocusNiche.addEventListener("click", () => {
            const nicheOnly = document.getElementById("trending-toggle-niche-only");
            if (nicheOnly) {
                nicheOnly.checked = !nicheOnly.checked;
                btnFocusNiche.textContent = nicheOnly.checked ? "✓ 已开启：仅看匹配我赛道" : "仅看匹配我赛道的热点";
                _renderTrendingMainList(true);
            }
        });
    }
}

async function triggerFeishuTrendingSync() {
    const btn = document.getElementById("btn-sync-feishu-trending");
    if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ 正在拉取飞书近3天数据...";
    }
    showToast("正在从飞书多维表格同步近 3 天热点数据，请稍候...", "info");
    try {
        const res = await fetch(`${API_BASE}/api/trending/sync`, { method: "POST" });
        const data = await res.json();
        if (!res.ok) {
            throw new Error(data.detail || "同步失败");
        }
        showToast(`🎉 同步完成！涵盖 ${(data.synced_dates || []).join(", ")}，共 ${data.total_records || 0} 条`, "success");
        await loadTrendingTopicsData();
        if (typeof fetchDashboardStats === "function") fetchDashboardStats();
    } catch (e) {
        showToast(`飞书热点同步失败: ${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "🔄 同步飞书近3天热点";
        }
    }
}

async function loadTrendingTopicsData() {
    _bindTrendingControlsOnce();

    const container = document.getElementById("trending-list-container");
    if (container) {
        container.innerHTML = `<div class="lead-text">正在加载飞书近 3 天全网热点与共振聚类...</div>`;
    }

    const activeDateBtn = document.querySelector("#trending-date-pills .trending-pill.active");
    const dateVal = activeDateBtn ? activeDateBtn.getAttribute("data-date") : "all";
    const includeGeek = document.getElementById("trending-toggle-geek")?.checked ? "true" : "false";
    const hideNoise = document.getElementById("trending-toggle-noise")?.checked !== false ? "true" : "false";
    const domain = document.getElementById("trending-filter-domain")?.value || "all";
    const emotion = document.getElementById("trending-filter-emotion")?.value || "all";
    const topicValue = document.getElementById("trending-filter-value")?.value || "all";
    const q = (document.getElementById("trending-search-input")?.value || "").trim();

    const qs = new URLSearchParams({
        date: dateVal,
        include_geek: includeGeek,
        hide_noise: hideNoise,
        domain,
        emotion,
        topic_value: topicValue,
        q,
        t: String(Date.now()),
    });

    try {
        const res = await fetch(`${API_BASE}/api/trending?${qs.toString()}`);
        const payload = await res.json();
        if (!res.ok || payload.status !== "success") {
            throw new Error(payload.detail || "接口返回异常");
        }
        _trendingPayload = payload;
        _renderTrendingMetaAndFilters(payload, dateVal);
        _renderTrendingAside(payload.stats || {});
        _renderTrendingMainList(true);
    } catch (e) {
        if (container) {
            container.innerHTML = `<div class="lead-text" style="color: var(--accent-primary);">热点数据加载失败：${_escapeHtml(e.message)}</div>`;
        }
    }
}

function _renderTrendingMetaAndFilters(payload, activeDate) {
    const meta = payload.meta || {};
    const stats = payload.stats || {};
    const metaEl = document.getElementById("trending-sync-meta");
    if (metaEl) {
        if (meta.last_synced_at) {
            metaEl.textContent = `上次同步：${meta.last_synced_at} | 保留日期：${(meta.available_dates || []).join(" / ") || "-"}`;
        } else {
            metaEl.textContent = "尚未同步飞书数据，请点击右侧按钮立即同步";
        }
    }

    // 日期胶囊
    const pillsEl = document.getElementById("trending-date-pills");
    if (pillsEl) {
        const dates = meta.available_dates || [];
        const pills = [`<button type="button" class="trending-pill ${activeDate === "all" ? "active" : ""}" data-date="all">近 3 天全部</button>`];
        dates.forEach((d) => {
            pills.push(`<button type="button" class="trending-pill ${activeDate === d ? "active" : ""}" data-date="${d}">${d}</button>`);
        });
        pillsEl.innerHTML = pills.join("");
        pillsEl.querySelectorAll(".trending-pill").forEach((btn) => {
            btn.addEventListener("click", () => {
                pillsEl.querySelectorAll(".trending-pill").forEach((b) => b.classList.remove("active"));
                btn.classList.add("active");
                loadTrendingTopicsData();
            });
        });
    }

    // 动态同步领域与情绪选项（保留当前选中值）
    const fillSelect = (id, defaultLabel, items) => {
        const sel = document.getElementById(id);
        if (!sel) return;
        const cur = sel.value || "all";
        const opts = [`<option value="all">${defaultLabel}</option>`];
        const seen = new Set(["all"]);
        (items || []).forEach((it) => {
            if (it.name && !seen.has(it.name)) {
                seen.add(it.name);
                opts.push(`<option value="${_escapeHtml(it.name)}">${_escapeHtml(it.name)} (${it.count})</option>`);
            }
        });
        if (!seen.has(cur)) {
            opts.push(`<option value="${_escapeHtml(cur)}">${_escapeHtml(cur)}</option>`);
        }
        sel.innerHTML = opts.join("");
        sel.value = cur;
    };
    fillSelect("trending-filter-domain", "全部领域", stats.domains);
    fillSelect("trending-filter-emotion", "全部传播情绪", stats.emotions);
}

function _renderTrendingAside(stats) {
    // 1. 赛道交集
    const summaryEl = document.getElementById("trending-niche-match-summary");
    const focusBtn = document.getElementById("btn-trending-focus-niche");
    const nicheOnlyChecked = document.getElementById("trending-toggle-niche-only")?.checked;
    if (summaryEl) {
        const cats = stats.my_categories || [];
        if (cats.length === 0) {
            summaryEl.innerHTML = "当前博主库暂无已诊断赛道分类，完成博主蒸馏后将自动高亮匹配您的热搜外壳。";
        } else {
            summaryEl.innerHTML = `已对比您博主库覆盖的 <strong>${cats.length}</strong> 个赛道（${_escapeHtml(cats.slice(0, 4).join("、"))}），当前筛选结果中有 <strong style="color: var(--accent-primary);">${stats.matched_niche_count || 0}</strong> 条可直接嫁接的热点。`;
        }
    }
    if (focusBtn) {
        focusBtn.textContent = nicheOnlyChecked ? "✓ 已开启：仅看匹配我赛道" : "仅看匹配我赛道的热点";
    }

    // 2. 条形分布渲染
    const renderBars = (containerId, list, filterSelectId) => {
        const el = document.getElementById(containerId);
        if (!el) return;
        const top = (list || []).slice(0, 6);
        if (top.length === 0) {
            el.innerHTML = `<span style="font-size:0.78rem;color:var(--ink-tertiary);font-style:italic;">暂无统计数据</span>`;
            return;
        }
        const maxCnt = Math.max(...top.map((x) => x.count), 1);
        el.innerHTML = top.map((item) => {
            const pct = Math.max(6, Math.round((item.count / maxCnt) * 100));
            return `
                <div class="trending-bar-row" data-filter-target="${filterSelectId}" data-filter-val="${_escapeHtml(item.name)}" title="点击按「${_escapeHtml(item.name)}」筛选">
                    <div style="display:flex;justify-content:space-between;font-size:0.78rem;margin-bottom:0.15rem;">
                        <span>${_escapeHtml(item.name)}</span>
                        <span style="font-family:var(--font-mono);color:var(--ink-secondary);">${item.count}</span>
                    </div>
                    <div class="trending-bar-track"><div class="trending-bar-fill" style="width:${pct}%;"></div></div>
                </div>
            `;
        }).join("");

        el.querySelectorAll(".trending-bar-row").forEach((row) => {
            row.addEventListener("click", () => {
                const targetId = row.getAttribute("data-filter-target");
                const val = row.getAttribute("data-filter-val");
                const sel = document.getElementById(targetId);
                if (sel && val) {
                    sel.value = sel.value === val ? "all" : val;
                    loadTrendingTopicsData();
                }
            });
        });
    };
    renderBars("trending-domain-bars", stats.domains, "trending-filter-domain");
    renderBars("trending-emotion-bars", stats.emotions, "trending-filter-emotion");

    // 3. 高频热词
    const kwBox = document.getElementById("trending-hot-keywords");
    if (kwBox) {
        const kws = stats.hot_keywords || [];
        if (kws.length === 0) {
            kwBox.innerHTML = `<span style="font-size:0.78rem;color:var(--ink-tertiary);font-style:italic;">暂无高频词</span>`;
        } else {
            kwBox.innerHTML = kws.map((k) =>
                `<span class="filter-tag trending-kw-tag" data-kw="${_escapeHtml(k.name)}" style="border:1px solid var(--border-primary);padding:0.2rem 0.55rem;font-size:0.76rem;cursor:pointer;">${_escapeHtml(k.name)} <small style="opacity:0.65;">${k.count}</small></span>`
            ).join("");
            kwBox.querySelectorAll(".trending-kw-tag").forEach((tag) => {
                tag.addEventListener("click", () => {
                    const kw = tag.getAttribute("data-kw") || "";
                    const input = document.getElementById("trending-search-input");
                    if (input) {
                        input.value = input.value.trim() === kw ? "" : kw;
                        loadTrendingTopicsData();
                    }
                });
            });
        }
    }
}

function _getActiveDataset() {
    if (!_trendingPayload) return [];
    const nicheOnly = document.getElementById("trending-toggle-niche-only")?.checked;
    const rawList = _trendingCurrentView === "clusters"
        ? (_trendingPayload.clusters || [])
        : (_trendingPayload.items || []);
    if (!nicheOnly) return rawList;
    return rawList.filter((it) => it.is_niche_match);
}

function _renderTrendingMainList(reset = true) {
    const container = document.getElementById("trending-list-container");
    const summary = document.getElementById("trending-count-summary");
    if (!container) return;

    const dataset = _getActiveDataset();
    if (reset) {
        _trendingRenderedCount = 0;
        container.innerHTML = "";
    }

    if (summary) {
        summary.textContent = _trendingCurrentView === "clusters"
            ? `共 ${dataset.length} 个事件簇`
            : `共 ${dataset.length} 条热点`;
    }

    if (dataset.length === 0) {
        container.innerHTML = `<div class="lead-text" style="font-style:italic;padding:1.5rem 0;">当前筛选条件下暂无热点数据。可尝试放宽筛选或点击右上角「同步飞书近3天热点」。</div>`;
        return;
    }

    const oldMore = document.getElementById("trending-load-more-wrap");
    if (oldMore) oldMore.remove();

    const batch = dataset.slice(_trendingRenderedCount, _trendingRenderedCount + TRENDING_BATCH_SIZE);
    const createdEls = [];

    batch.forEach((entry, idx) => {
        const rank = _trendingRenderedCount + idx + 1;
        const card = document.createElement("div");

        if (_trendingCurrentView === "clusters") {
            card.className = "trending-cluster-card";
            const platBadges = (entry.platforms || []).slice(0, 5).map((p) =>
                `<span class="trending-badge">${_escapeHtml(p)}</span>`
            ).join("");
            const extraPlat = (entry.platforms || []).length > 5 ? `<span class="trending-badge">+${entry.platforms.length - 5}</span>` : "";
            const resonateBadge = entry.platform_count >= 2
                ? `<span class="trending-badge trending-badge-hot">🔥 ${entry.platform_count}平台共振</span>`
                : "";
            const nicheBadge = entry.is_niche_match
                ? `<span class="trending-badge trending-badge-niche">🎯 匹配我赛道</span>`
                : "";
            const angleText = entry.graft_angle || entry.hot_reason || "";
            const subItemsHtml = (entry.items || []).map((sub) => `
                <div class="trending-sub-item">
                    <span class="trending-badge">${_escapeHtml(sub.source)}</span>
                    <a href="${_escapeHtml(sub.url || "#")}" target="_blank" rel="noopener">${_escapeHtml(sub.title)}</a>
                    <span style="font-family:var(--font-mono);font-size:0.72rem;color:var(--ink-secondary);margin-left:auto;">${_escapeHtml(sub.heat)}</span>
                </div>
            `).join("");

            card.innerHTML = `
                <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:0.75rem;">
                    <div style="display:flex;gap:0.65rem;align-items:baseline;flex:1;">
                        <span class="trending-rank">${rank}</span>
                        <a href="${_escapeHtml(entry.rep_url || "#")}" target="_blank" rel="noopener" class="trending-title" style="font-weight:600;">${_escapeHtml(entry.rep_title)}</a>
                    </div>
                    <div style="display:flex;gap:0.4rem;align-items:center;flex-shrink:0;">
                        <span class="trending-heat">${_escapeHtml(entry.max_heat || "-")}</span>
                        <button type="button" class="btn-text btn-send-trend-topic" data-trend-idx="${_trendingRenderedCount + idx}" style="font-size:0.72rem;padding:0.12rem 0.48rem;border:1px solid var(--accent-primary);color:var(--accent-primary);" title="直接送进选题与成稿库">🚀 送选题</button>
                        <button type="button" class="btn-text btn-copy-trend" data-copy="${_escapeHtml(entry.rep_title)}" style="font-size:0.72rem;padding:0.1rem 0.4rem;border:1px solid var(--border-primary);" title="复制标题">复制</button>
                    </div>
                </div>
                <div style="display:flex;flex-wrap:wrap;gap:0.35rem;margin-top:0.5rem;align-items:center;">
                    ${resonateBadge}
                    ${nicheBadge}
                    <span class="trending-badge ${_valueBadgeClass(entry.topic_value)}">${_escapeHtml(entry.topic_value || "B级-泛资讯")}</span>
                    <span class="trending-badge">${_escapeHtml(entry.domain || "其他")}</span>
                    <span class="trending-badge">${_escapeHtml(entry.emotion || "其他")}</span>
                    ${platBadges}${extraPlat}
                    <span style="font-family:var(--font-mono);font-size:0.7rem;color:var(--ink-tertiary);margin-left:auto;">${_escapeHtml(entry.date_str)}</span>
                </div>
                ${angleText ? `<div class="trending-angle-line"><strong>💡 切入/爆点：</strong>${_escapeHtml(angleText)}</div>` : ""}
                ${(entry.items || []).length > 1 ? `<details class="trending-sub-details"><summary>展开全部 ${entry.items.length} 条关联源热搜</summary>${subItemsHtml}</details>` : ""}
            `;
        } else {
            card.className = "trending-cluster-card";
            const angleText = entry.graft_angle || entry.hot_reason || "";
            card.innerHTML = `
                <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:0.75rem;">
                    <div style="display:flex;gap:0.65rem;align-items:baseline;flex:1;">
                        <span class="trending-rank">${rank}</span>
                        <a href="${_escapeHtml(entry.url || "#")}" target="_blank" rel="noopener" class="trending-title">${_escapeHtml(entry.title)}</a>
                    </div>
                    <div style="display:flex;gap:0.4rem;align-items:center;flex-shrink:0;">
                        <span class="trending-badge">${_escapeHtml(entry.source)}</span>
                        <span class="trending-heat">${_escapeHtml(entry.heat || "-")}</span>
                        <button type="button" class="btn-text btn-send-trend-topic" data-trend-idx="${_trendingRenderedCount + idx}" style="font-size:0.72rem;padding:0.12rem 0.48rem;border:1px solid var(--accent-primary);color:var(--accent-primary);" title="直接送进选题与成稿库">🚀 送选题</button>
                        <button type="button" class="btn-text btn-copy-trend" data-copy="${_escapeHtml(entry.title)}" style="font-size:0.72rem;padding:0.1rem 0.4rem;border:1px solid var(--border-primary);">复制</button>
                    </div>
                </div>
                <div style="display:flex;flex-wrap:wrap;gap:0.35rem;margin-top:0.45rem;align-items:center;">
                    ${entry.is_niche_match ? `<span class="trending-badge trending-badge-niche">🎯 匹配我赛道</span>` : ""}
                    <span class="trending-badge ${_valueBadgeClass(entry.topic_value)}">${_escapeHtml(entry.topic_value || "B级-泛资讯")}</span>
                    <span class="trending-badge">${_escapeHtml(entry.domain || "其他")}</span>
                    <span class="trending-badge">${_escapeHtml(entry.emotion || "其他")}</span>
                    ${entry.keywords ? `<span style="font-size:0.73rem;color:var(--ink-secondary);">词: ${_escapeHtml(entry.keywords)}</span>` : ""}
                    <span style="font-family:var(--font-mono);font-size:0.7rem;color:var(--ink-tertiary);margin-left:auto;">${_escapeHtml(entry.date_str)}</span>
                </div>
                ${angleText ? `<div class="trending-angle-line"><strong>💡 切入/爆点：</strong>${_escapeHtml(angleText)}</div>` : ""}
            `;
        }

        container.appendChild(card);
        createdEls.push(card);
    });

    container.querySelectorAll(".btn-copy-trend").forEach((btn) => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "1";
        btn.addEventListener("click", () => {
            const text = btn.getAttribute("data-copy") || "";
            if (text) {
                copyTextToClipboard(text).then(() => showToast("✓ 已复制热搜标题", "success"));
            }
        });
    });

    container.querySelectorAll(".btn-send-trend-topic").forEach((btn) => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "1";
        btn.addEventListener("click", async () => {
            const idxNum = Number(btn.getAttribute("data-trend-idx"));
            const entry = dataset[idxNum];
            if (!entry) return;
            const repTitle = entry.rep_title || entry.title || "";
            const repItem = Array.isArray(entry.items) && entry.items.length ? entry.items[0] : entry;
            const prevTxt = btn.textContent;
            btn.disabled = true;
            btn.textContent = "送入中...";
            try {
                const res = await fetch(`${API_BASE}/api/recommendations/send-to-topic`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        account_id: 0,
                        title: repTitle,
                        before_text: entry.hot_reason || "",
                        after_text: entry.graft_angle || "",
                        why_today: `${entry.topic_value || ""} · ${repItem.source || ""}`,
                        source_type: "trending",
                        item_id: String(repItem.id || ""),
                        item_key: repItem.id ? `trend:${repItem.id}` : "",
                        source_label: `全网热点 · ${repItem.source || (entry.platforms || [])[0] || "热榜"}`,
                        url: entry.rep_url || entry.url || "",
                        domain: "commentary",
                    }),
                });
                const json = await res.json();
                if (!res.ok) throw new Error(json.detail || "送入选题库失败");
                const d = json.data || {};
                btn.textContent = "✓ 已送";
                showToast(`✅ 已送进【${d.account_name || "选题池"}】！前往「选题与成稿库」即可出稿`, "success");
            } catch (e) {
                showToast(`送入选题库失败: ${e.message}`, "error");
                btn.disabled = false;
                btn.textContent = prevTxt;
            }
        });
    });

    _trendingRenderedCount += batch.length;

    if (typeof gsap !== "undefined" && createdEls.length > 0) {
        const mm = gsap.matchMedia();
        mm.add("(prefers-reduced-motion: no-preference)", () => {
            gsap.fromTo(
                createdEls,
                { autoAlpha: 0, y: 10 },
                { autoAlpha: 1, y: 0, duration: 0.28, stagger: 0.025, ease: "power2.out", overwrite: "auto", clearProps: "transform" }
            );
        });
    }

    if (_trendingRenderedCount < dataset.length) {
        const wrap = document.createElement("div");
        wrap.id = "trending-load-more-wrap";
        wrap.style.cssText = "margin-top: 1.25rem; text-align: center;";
        wrap.innerHTML = `
            <button type="button" id="btn-trending-load-more" class="btn-text" style="border: 1px dashed var(--ink-secondary); padding: 0.45rem 1.35rem; font-size: 0.82rem; color: var(--accent-primary);">
                👇 加载更多 (${_trendingRenderedCount} / ${dataset.length})
            </button>
        `;
        container.appendChild(wrap);
        document.getElementById("btn-trending-load-more")?.addEventListener("click", () => _renderTrendingMainList(false));
    }
}

