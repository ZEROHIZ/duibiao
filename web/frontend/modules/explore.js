/**
 * web/frontend/modules/explore.js
 * 核心职责：AI 跨界视野扩展与垂直找号探索 + 抖音协议实搜找对标前端模块。
 * 主要功能：
 * 1. 加载并渲染已覆盖领域大盘与 AI 推荐细分赛道表格。
 * 2. 点击赛道联动右侧看板，关键词标签点击即复制并自动填入实搜框。
 * 3. 调用 POST /api/douyin/search 通过协议接口实时搜索抖音爆款视频与对标博主。
 */

// 1. 获取发散探索数据
async function loadNichesExploration() {
    try {
        const res = await fetch(`${API_BASE}/api/niches-exploration`);
        const data = await res.json();

        const coveredContainer = document.getElementById("covered-niches-tags");
        if (coveredContainer) {
            if (data.covered && data.covered.length > 0) {
                coveredContainer.innerHTML = data.covered.map(niche =>
                    `<span class="k-card-niche" style="font-size: 0.8rem; border-color: var(--ink-secondary); color: var(--ink-secondary); padding: 0.2rem 0.6rem; cursor: default;">${niche}</span>`
                ).join("");
            } else {
                coveredContainer.innerHTML = `<span style="font-size: 0.8rem; color: var(--ink-tertiary); font-style: italic;">暂无博主分类数据，请先录入对标账号。</span>`;
            }
        }

        renderNichesExploration(data.niches || []);
    } catch (e) {
        console.error("Failed to load niches exploration data", e);
        showToast("读取跨界视野探索数据失败", "error");
    }
}

// 2. 渲染发散赛道表格
function renderNichesExploration(niches) {
    const tbody = document.querySelector("#table-recommended-niches tbody");
    if (!tbody) return;

    document.getElementById("selected-niche-title").innerText = "找号探索看板";
    document.getElementById("niche-detail-body").innerHTML = `
        <p style="font-size: 0.88rem; color: var(--ink-secondary); line-height: 1.6; margin-bottom: 0;">
            请点击左侧列表中的推荐细分赛道，在此获取针对性的商业变现简介以及可在平台直接用来精准找号的硬核项目/产品词。
        </p>
    `;
    document.getElementById("keywords-copy-container").style.display = "none";

    if (niches.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="3" style="text-align: center; color: var(--ink-secondary); font-style: italic; padding: 2rem 0;">
                    暂无发散建议。若已在“系统设置”配置 OpenAI 密钥，请点击上方“AI 智能探索发散”开始生成。
                </td>
            </tr>
        `;
        return;
    }

    tbody.innerHTML = "";
    niches.forEach((niche) => {
        const tr = document.createElement("tr");
        tr.style.cursor = "pointer";
        tr.style.transition = "background-color 0.2s";

        const isBreakout = niche.strategy_type === "破茧跨界灵感";
        const strategyBadge = isBreakout
            ? `<span class="status-badge running" style="font-size: 0.65rem; border-radius: 2px; padding: 0.05rem 0.35rem; color: var(--accent-primary); border-color: var(--accent-primary); animation: none; font-weight: 500;">破茧灵感</span>`
            : `<span class="status-badge queued" style="font-size: 0.65rem; border-radius: 2px; padding: 0.05rem 0.35rem; color: var(--ink-secondary); border-color: var(--ink-secondary); font-weight: 500;">能力延展</span>`;

        tr.innerHTML = `
            <td><strong>${niche.name}</strong></td>
            <td><span style="font-size: 0.8rem; background-color: var(--bg-secondary); padding: 0.15rem 0.4rem;">${niche.type}</span></td>
            <td>${strategyBadge}</td>
        `;

        tr.addEventListener("click", () => {
            tbody.querySelectorAll("tr").forEach(r => r.style.backgroundColor = "transparent");
            tr.style.backgroundColor = "var(--bg-secondary)";
            selectNicheExploration(niche);
        });

        tbody.appendChild(tr);
    });
}

// 3. 选择某一发散领域，联动右侧看板
function selectNicheExploration(niche) {
    const titleEl = document.getElementById("selected-niche-title");
    const bodyEl = document.getElementById("niche-detail-body");
    const copyContainer = document.getElementById("keywords-copy-container");
    const keywordsEl = document.getElementById("selected-niche-keywords");

    if (!titleEl || !bodyEl || !copyContainer || !keywordsEl) return;

    titleEl.innerHTML = `<span style="font-size: 0.72rem; display: block; color: var(--ink-tertiary); font-family: var(--font-mono); font-weight: bold; letter-spacing: 0.05em; margin-bottom: 0.15rem;">${niche.strategy_type} • ${niche.type}</span>${niche.name}`;
    bodyEl.innerHTML = `
        <div style="font-size: 0.9rem; line-height: 1.6; color: var(--ink-primary); margin-bottom: 1rem;">
            <strong style="color: var(--accent-primary);">商业变现逻辑：</strong>${niche.business}
        </div>
        <p style="font-size: 0.82rem; color: var(--ink-secondary); margin-bottom: 0;">
            💡 <strong>找号思路</strong>：该赛道具有独特的变现闭环。点击下方专业搜索词即可复制到剪贴板并自动填入下方实搜框，直接找对标博主。
        </p>
    `;

    if (niche.keywords && niche.keywords.length > 0) {
        keywordsEl.innerHTML = "";
        niche.keywords.forEach(rawKw => {
            const kw = String(rawKw || "").trim();
            if (!kw) return;
            const tag = document.createElement("span");
            tag.className = "filter-tag";
            tag.style.cssText = "border: 1px solid var(--border-primary); padding: 0.25rem 0.6rem; cursor: pointer; transition: all 0.15s; font-size: 0.8rem;";
            tag.title = "点击复制该搜索词并填入实搜框";
            tag.textContent = kw;
            tag.addEventListener("click", () => {
                const searchInput = document.getElementById("input-dy-search-keyword");
                if (searchInput) searchInput.value = kw;
                copyTextToClipboard(kw).then(() => {
                    tag.style.borderColor = "var(--accent-primary)";
                    tag.style.color = "var(--accent-primary)";
                    setTimeout(() => {
                        tag.style.borderColor = "var(--border-primary)";
                        tag.style.color = "";
                    }, 800);
                    showToast(`✓ 已复制并填入实搜词: ${kw}`, "success");
                }).catch(() => {
                    showToast("复制失败，请手动选择复制", "error");
                });
            });
            keywordsEl.appendChild(tag);
        });
        copyContainer.style.display = "block";

        if (typeof gsap !== "undefined") {
            gsap.fromTo("#keywords-copy-container",
                { opacity: 0, y: 5 },
                { opacity: 1, y: 0, duration: 0.3, ease: "power2.out" }
            );
        }
    } else {
        copyContainer.style.display = "none";
    }
}

// 4. 重新触发 AI 发散探索事件
async function handleRefreshNichesClick() {
    const btn = document.getElementById("btn-refresh-niches");
    if (!btn) return;

    const originalText = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `⏳ AI 智能分析发散中...`;
    btn.style.opacity = "0.6";
    btn.style.cursor = "not-allowed";

    showToast("已向 AI 助手提交发散探索任务，分析已有分类版图并搜索垂直空白词中，请稍候...", "info");

    try {
        const res = await fetch(`${API_BASE}/api/niches-exploration/refresh`, { method: "POST" });
        const json = await res.json();

        if (res.status === 200) {
            showToast("🎉 AI 探索发散大盘重算成功！已更新全局视野扩展推荐。", "success");
            await loadNichesExploration();
        } else {
            showToast(`重新探索失败: ${json.detail || "接口返回异常"}`, "error");
        }
    } catch (e) {
        console.error("Refresh niches exploration failed", e);
        showToast("请求后端异常，请确认网络连接或 OpenAI 配置是否正确", "error");
    } finally {
        btn.disabled = false;
        btn.innerHTML = originalText;
        btn.style.opacity = "1";
        btn.style.cursor = "pointer";
    }
}

// 5. 抖音协议实搜找对标（视频 / 博主）
async function runDouyinProtocolSearch(explicitKeyword = null) {
    const inputEl = document.getElementById("input-dy-search-keyword");
    const typeEl = document.getElementById("select-dy-search-type");
    const sortEl = document.getElementById("select-dy-search-sort");
    const btn = document.getElementById("btn-dy-protocol-search");
    const container = document.getElementById("dy-search-results-container");
    if (!container) return;

    const keyword = (explicitKeyword !== null ? explicitKeyword : (inputEl?.value || "")).trim();
    if (!keyword) {
        showToast("请先输入或点击一个搜索词", "error");
        return;
    }
    const search_type = typeEl?.value || "video";
    const sort_type = sortEl?.value || "0";

    if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ 实搜中...";
    }
    container.innerHTML = `<p style="margin:0; font-size:0.85rem; color:var(--ink-secondary); text-align:center;">正在通过协议接口搜索抖音「${keyword}」...</p>`;

    try {
        const res = await fetch(`${API_BASE}/api/douyin/search`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ keyword, search_type, sort_type })
        });
        const data = await res.json();
        if (!res.ok || data.status !== "success") {
            const msg = data.detail || "搜索失败，请检查系统设置中的抖音 Cookie 是否有效";
            container.innerHTML = `<p style="margin:0; font-size:0.85rem; color:var(--accent-primary); text-align:center;">❌ ${msg}</p>`;
            showToast(msg, "error");
            return;
        }

        const items = data.items || [];
        if (items.length === 0) {
            container.innerHTML = `<p style="margin:0; font-size:0.85rem; color:var(--ink-secondary); text-align:center;">未搜到相关结果，请尝试换一个词。</p>`;
            return;
        }

        if (search_type === "user") {
            const rows = items.map(u => `
                <tr>
                    <td><strong>${u.nickname || "未知"}</strong></td>
                    <td style="font-family:var(--font-mono);">${Number(u.follower_count || 0).toLocaleString()}</td>
                    <td style="font-family:var(--font-mono);">${Number(u.total_favorited || 0).toLocaleString()}</td>
                    <td style="max-width:340px; font-size:0.8rem; color:var(--ink-secondary);">${(u.signature || "-").slice(0, 70)}</td>
                    <td style="white-space:nowrap;">
                        <button type="button" class="btn-text btn-copy-dy-url" data-url="${u.home_url}" style="font-size:0.75rem; border:1px solid var(--border-primary); padding:0.15rem 0.5rem; margin-right:0.35rem;">复制主页</button>
                        <a href="${u.home_url}" target="_blank" rel="noopener" style="font-size:0.75rem; color:var(--accent-primary);">打开 ↗</a>
                    </td>
                </tr>
            `).join("");
            container.innerHTML = `
                <table class="magazine-table" style="margin:0; font-size:0.85rem;">
                    <thead><tr><th>博主昵称</th><th>粉丝数</th><th>总获赞</th><th>简介</th><th>操作</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table>
            `;
        } else {
            const rows = items.map(v => `
                <tr>
                    <td><strong>${v.nickname || "未知"}</strong></td>
                    <td style="max-width:360px; font-size:0.82rem;">${(v.desc || "无标题").slice(0, 75)}</td>
                    <td style="font-family:var(--font-mono); white-space:nowrap;">👍 ${Number(v.digg_count || 0).toLocaleString()} / 💬 ${Number(v.comment_count || 0).toLocaleString()} / ⭐ ${Number(v.collect_count || 0).toLocaleString()}</td>
                    <td style="white-space:nowrap;">
                        ${v.home_url ? `<button type="button" class="btn-text btn-copy-dy-url" data-url="${v.home_url}" style="font-size:0.75rem; border:1px solid var(--border-primary); padding:0.15rem 0.5rem; margin-right:0.35rem;">复制博主主页</button>` : ""}
                        ${v.video_url ? `<a href="${v.video_url}" target="_blank" rel="noopener" style="font-size:0.75rem; color:var(--accent-primary);">看视频 ↗</a>` : ""}
                    </td>
                </tr>
            `).join("");
            container.innerHTML = `
                <table class="magazine-table" style="margin:0; font-size:0.85rem;">
                    <thead><tr><th>博主</th><th>视频内容</th><th>互动数据 (赞/评/藏)</th><th>操作</th></tr></thead>
                    <tbody>${rows}</tbody>
                </table>
            `;
        }

        container.querySelectorAll(".btn-copy-dy-url").forEach(b => {
            b.addEventListener("click", () => {
                const url = b.getAttribute("data-url") || "";
                if (!url) return;
                copyTextToClipboard(url).then(() => showToast("✓ 已复制博主主页链接，可直接去『对标灵感』添加采集", "success"));
            });
        });
        showToast(`✓ 协议实搜完成，返回 ${items.length} 条结果`, "success");
    } catch (e) {
        console.error("Douyin protocol search failed:", e);
        container.innerHTML = `<p style="margin:0; font-size:0.85rem; color:var(--accent-primary); text-align:center;">❌ 请求异常: ${e.message}</p>`;
        showToast(`协议搜索异常: ${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "🔍 协议实搜";
        }
    }
}

