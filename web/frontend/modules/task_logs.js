/**
 * web/frontend/modules/task_logs.js
 * 核心职责：全链路「任务运行与日志中心 (#page-logs)」前端交互与状态管理。
 * 1. 顶部条件式「进行中实况监控抽屉 (#logs-live-monitor)」：仅当存在 running / queued 任务时展开，支持切换实时输出流、抓取截图与一键中止。
 * 2. 分类胶囊筛选（全部 / AI生成 / 蒸馏与拆解 / 采集与转录）、仅看失败开关与关键词搜索。
 * 3. 全宽记录表（操作类型 / 目标对象 / 引擎模型 / 状态 / 耗时 / 结果摘要 / 时间 / 操作），单行点击或点「详情」打开结构化详情弹窗 (#modal-task-run-detail)。
 * 4. 仅在 currentTab === "logs" 且仍有活跃任务时按 3s 轻量轮询，离开页面或任务全部结束即刻停止。
 */

let _tlControlsBound = false;
let _tlCategory = "all"; // all | ai_gen | distill | crawl
let _tlOnlyFailed = false;
let _tlSearchQuery = "";
let _tlSearchDebounce = null;
let _tlLiveTaskId = null;
let _tlPollTimer = null;
let _tlCurrentRuns = [];
let _tlRunningTasks = [];
let _tlDetailTaskId = null;
let _tlDetailFullMode = false;
let _tlDetailLogText = "";

function _tlEsc(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function _tlFmtDuration(ms, status) {
    const n = Number(ms || 0);
    if (!n && (status === "running" || status === "queued")) return "进行中...";
    if (!n) return "—";
    if (n < 1000) return `${n}ms`;
    const sec = n / 1000;
    if (sec < 60) return `${sec.toFixed(1)}s`;
    const m = Math.floor(sec / 60);
    const s = Math.round(sec % 60);
    return `${m}m ${s}s`;
}

function _tlFmtTimeParts(rawStr) {
    const s = String(rawStr || "").trim();
    if (!s) return { date: "—", time: "" };
    const clean = s.replace("T", " ").slice(0, 19);
    const [d, t] = clean.split(" ");
    return { date: d || clean, time: t || "" };
}

function _tlStatusMeta(status) {
    switch (String(status || "").toLowerCase()) {
        case "running":
            return { text: "进行中", cls: "running" };
        case "queued":
            return { text: "排队中", cls: "queued" };
        case "success":
            return { text: "成功", cls: "success" };
        case "cancelled":
            return { text: "已中止", cls: "cancelled" };
        case "failed":
            return { text: "失败", cls: "failed" };
        default:
            return { text: status || "未知", cls: "queued" };
    }
}

function _tlEngineDisplay(engine, modelName) {
    const engMap = {
        agy: "Google CLI",
        codex: "Codex CLI",
        openai_api: "OpenAI API",
        cli: "本地 CLI",
        pipeline: "采集管线",
        whisper: "Whisper",
        playwright: "Playwright",
        protocol: "协议接口",
        feishu_api: "飞书 API",
        legacy: "历史日志",
    };
    const engRaw = String(engine || "").trim();
    const engLabel = engMap[engRaw] || (engRaw || "系统引擎");
    const mod = String(modelName || "").trim();
    return { engLabel, mod };
}

function _tlCategoryLabel(cat) {
    switch (cat) {
        case "ai_gen":
            return "AI 生成";
        case "distill":
            return "蒸馏拆解";
        case "crawl":
            return "采集转录";
        default:
            return "全部";
    }
}

function _tlSafeNotify(msg, type = "info") {
    if (typeof showToast === "function") {
        showToast(msg, type);
    } else {
        console.log(`[TaskLogs][${type}] ${msg}`);
    }
}

function _tlJumpToOutputTarget(outputData) {
    if (!outputData || typeof outputData !== "object") return;
    const modal = document.getElementById("modal-task-run-detail");
    if (modal) modal.style.display = "none";

    const nav = String(outputData.nav_tab || "").trim();
    if (!nav || typeof switchTab !== "function") return;

    switchTab(nav);
    setTimeout(() => {
        if (nav === "bloggers" && outputData.blogger && typeof loadBloggerDetail === "function") {
            loadBloggerDetail(outputData.blogger);
        }
    }, 180);
}

function stopTaskLogsPolling() {
    if (_tlPollTimer) {
        clearTimeout(_tlPollTimer);
        _tlPollTimer = null;
    }
}

function _tlSchedulePolling(hasRunning) {
    stopTaskLogsPolling();
    if (!hasRunning) return;
    if (typeof currentTab !== "undefined" && currentTab !== "logs") return;
    _tlPollTimer = setTimeout(() => {
        if (typeof currentTab === "undefined" || currentTab === "logs") {
            loadLogsPageData();
        }
    }, 3000);
}

function _tlRenderCounts(counts) {
    const c = counts || {};
    document.querySelectorAll("#logs-cat-pills [data-tl-cat]").forEach((btn) => {
        const key = btn.getAttribute("data-tl-cat") || "all";
        const countSpan = btn.querySelector(".tl-pill-count");
        if (countSpan) {
            const val = Number(c[key] ?? 0);
            countSpan.textContent = String(val);
        }
        btn.classList.toggle("active", key === _tlCategory);
    });
}

async function _tlRefreshLiveMonitor(runningTasks) {
    const banner = document.getElementById("logs-live-monitor");
    if (!banner) return;

    if (!runningTasks || runningTasks.length === 0) {
        banner.style.display = "none";
        _tlLiveTaskId = null;
        return;
    }

    banner.style.display = "block";
    if (!_tlLiveTaskId || !runningTasks.some((t) => t.id === _tlLiveTaskId)) {
        _tlLiveTaskId = runningTasks[0].id;
    }

    const activeSummary = runningTasks.find((t) => t.id === _tlLiveTaskId) || runningTasks[0];
    const switcherEl = document.getElementById("logs-live-switcher");
    if (switcherEl) {
        if (runningTasks.length > 1) {
            switcherEl.style.display = "flex";
            switcherEl.innerHTML = runningTasks
                .map((t) => {
                    const isAct = t.id === _tlLiveTaskId;
                    return `<button type="button" class="tl-live-chip ${isAct ? "active" : ""}" data-live-id="${_tlEsc(t.id)}">${_tlEsc(t.task_label)} · ${_tlEsc(t.target_name || t.id.slice(0, 12))}</button>`;
                })
                .join("");
            switcherEl.querySelectorAll("[data-live-id]").forEach((btn) => {
                btn.addEventListener("click", () => {
                    _tlLiveTaskId = btn.getAttribute("data-live-id");
                    _tlRefreshLiveMonitor(runningTasks);
                });
            });
        } else {
            switcherEl.style.display = "none";
            switcherEl.innerHTML = "";
        }
    }

    const titleEl = document.getElementById("logs-live-title");
    const stepEl = document.getElementById("logs-live-step");
    const metaEl = document.getElementById("logs-live-meta");
    const consoleEl = document.getElementById("logs-live-console");
    const cancelBtn = document.getElementById("btn-live-cancel-task");
    const ssBox = document.getElementById("logs-live-screenshots-box");
    const ssGrid = document.getElementById("logs-live-screenshots-grid");

    if (titleEl) {
        titleEl.textContent = `${activeSummary.task_label || "运行任务"} · ${activeSummary.target_name || activeSummary.id}`;
    }
    if (cancelBtn) {
        cancelBtn.setAttribute("data-task-id", activeSummary.id);
    }

    const eng = _tlEngineDisplay(activeSummary.engine, activeSummary.model_name);
    if (metaEl) {
        metaEl.textContent = `${eng.engLabel}${eng.mod ? " / " + eng.mod : ""} · ${_tlStatusMeta(activeSummary.status).text}`;
    }

    try {
        const res = await fetch(`${API_BASE}/api/task-runs/${encodeURIComponent(activeSummary.id)}?full=false`);
        const json = await res.json();
        const run = json.run || {};
        if (stepEl) {
            stepEl.textContent = run.current_step || "正在执行中，请稍候...";
        }
        if (consoleEl) {
            consoleEl.textContent = run.log_text || "正在等待后台输出日志...\n";
            consoleEl.scrollTop = consoleEl.scrollHeight;
        }
        if (ssBox && ssGrid) {
            const shots = Array.isArray(run.screenshots) ? run.screenshots : [];
            if (shots.length > 0) {
                ssGrid.innerHTML = shots
                    .map((url) => {
                        const bn = url.split("/").pop();
                        return `
                            <div class="tl-shot-card">
                                <a href="${_tlEsc(url)}" target="_blank"><img src="${_tlEsc(url)}" alt="${_tlEsc(bn)}"></a>
                                <div class="tl-shot-name">${_tlEsc(bn)}</div>
                            </div>
                        `;
                    })
                    .join("");
                ssBox.style.display = "block";
            } else {
                ssGrid.innerHTML = "";
                ssBox.style.display = "none";
            }
        }
    } catch (e) {
        if (consoleEl) consoleEl.textContent = `实况拉取暂不可用: ${e.message}`;
    }
}

function _tlRenderTable(runs) {
    const tbody = document.getElementById("task-runs-tbody");
    if (!tbody) return;

    if (!runs || runs.length === 0) {
        tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; padding: 2.5rem 1rem; color: var(--ink-secondary); font-family: var(--font-mono); font-size: 0.82rem;">当前筛选条件下暂无任务运行记录</td></tr>`;
        return;
    }

    tbody.innerHTML = runs
        .map((r) => {
            const st = _tlStatusMeta(r.status);
            const eng = _tlEngineDisplay(r.engine, r.model_name);
            const tm = _tlFmtTimeParts(r.created_at);
            const durText = _tlFmtDuration(r.duration_ms, r.status);
            const isActive = r.status === "running" || r.status === "queued";

            const summaryText = r.error_msg && r.status === "failed"
                ? r.error_msg
                : (r.summary || r.error_msg || (isActive ? "正在后台执行..." : "已完成"));
            const summaryCls =
                r.status === "failed"
                    ? "tl-summary-failed"
                    : r.status === "cancelled"
                    ? "tl-summary-muted"
                    : r.status === "success"
                    ? "tl-summary-success"
                    : "";

            return `
                <tr class="tl-run-row" data-run-id="${_tlEsc(r.id)}">
                    <td>
                        <div class="tl-type-label">${_tlEsc(r.task_label || r.task_type)}</div>
                        <div class="tl-type-cat">${_tlEsc(_tlCategoryLabel(r.category))}</div>
                    </td>
                    <td>
                        <div class="tl-target-name" title="${_tlEsc(r.target_name || r.id)}">${_tlEsc(r.target_name || "—")}</div>
                    </td>
                    <td>
                        <span class="tl-engine-chip">${_tlEsc(eng.engLabel)}</span>
                        ${eng.mod ? `<div class="tl-model-sub" title="${_tlEsc(eng.mod)}">${_tlEsc(eng.mod)}</div>` : ""}
                    </td>
                    <td><span class="status-badge ${st.cls}">${st.text}</span></td>
                    <td class="tl-mono-cell">${_tlEsc(durText)}</td>
                    <td>
                        <div class="tl-summary-cell ${summaryCls}" title="${_tlEsc(summaryText)}">${_tlEsc(summaryText)}</div>
                    </td>
                    <td class="tl-mono-cell">
                        <div>${_tlEsc(tm.date)}</div>
                        ${tm.time ? `<div style="color: var(--ink-tertiary); font-size: 0.68rem;">${_tlEsc(tm.time)}</div>` : ""}
                    </td>
                    <td style="text-align: right; white-space: nowrap;">
                        ${isActive ? `<button type="button" class="btn-text tl-btn-cancel" data-cancel-id="${_tlEsc(r.id)}">中止</button>` : ""}
                        <button type="button" class="btn-text tl-btn-detail" data-detail-id="${_tlEsc(r.id)}">详情</button>
                    </td>
                </tr>
            `;
        })
        .join("");

    tbody.querySelectorAll(".tl-run-row").forEach((tr) => {
        tr.addEventListener("click", (e) => {
            if (e.target.closest("button")) return;
            const rid = tr.getAttribute("data-run-id");
            if (rid) openTaskRunDetail(rid);
        });
    });

    tbody.querySelectorAll("[data-detail-id]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const rid = btn.getAttribute("data-detail-id");
            if (rid) openTaskRunDetail(rid);
        });
    });

    tbody.querySelectorAll("[data-cancel-id]").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const rid = btn.getAttribute("data-cancel-id");
            if (!rid) return;
            if (!confirm("确定要中止该任务吗？")) return;
            await _tlCancelTaskRun(rid);
        });
    });
}

async function _tlCancelTaskRun(taskId) {
    _tlSafeNotify("正在请求中止任务...", "info");
    try {
        const res = await fetch(`${API_BASE}/api/task-runs/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            _tlSafeNotify(json.message || "任务已中止", "success");
            await loadLogsPageData();
            if (_tlDetailTaskId === taskId) {
                await openTaskRunDetail(taskId, _tlDetailFullMode);
            }
        } else {
            _tlSafeNotify(`中止失败: ${json.detail || json.message || "未知原因"}`, "error");
        }
    } catch (err) {
        _tlSafeNotify(`请求中止异常: ${err.message}`, "error");
    }
}

async function openTaskRunDetail(taskId, full = false) {
    const modal = document.getElementById("modal-task-run-detail");
    if (!modal) return;
    _tlDetailTaskId = taskId;
    _tlDetailFullMode = Boolean(full);

    modal.style.display = "flex";
    const titleEl = document.getElementById("tl-detail-title");
    const badgeEl = document.getElementById("tl-detail-badge");
    const inputPre = document.getElementById("tl-detail-input-json");
    const bannerEl = document.getElementById("tl-detail-result-banner");
    const jumpBtn = document.getElementById("tl-detail-btn-jump");
    const cancelBtn = document.getElementById("tl-detail-btn-cancel");
    const metaGrid = document.getElementById("tl-detail-meta-grid");
    const ssSection = document.getElementById("tl-detail-screenshots-section");
    const ssGrid = document.getElementById("tl-detail-screenshots-grid");
    const logDetails = document.getElementById("tl-detail-log-details");
    const logPre = document.getElementById("tl-detail-raw-log");
    const logMetaLabel = document.getElementById("tl-detail-log-meta");
    const loadFullBtn = document.getElementById("tl-detail-btn-full-log");

    if (titleEl) titleEl.textContent = `日志详情 · ${taskId}`;
    if (logPre) logPre.textContent = "正在加载执行日志...";

    try {
        const res = await fetch(`${API_BASE}/api/task-runs/${encodeURIComponent(taskId)}?full=${full ? "true" : "false"}`);
        const json = await res.json();
        if (!res.ok || !json.run) {
            throw new Error(json.detail || "未能找到该任务详情");
        }
        const run = json.run;
        const st = _tlStatusMeta(run.status);
        const eng = _tlEngineDisplay(run.engine, run.model_name);

        if (titleEl) {
            titleEl.textContent = `${run.task_label || run.task_type} · ${run.target_name || run.id}`;
        }
        if (badgeEl) {
            badgeEl.className = `status-badge ${st.cls}`;
            badgeEl.textContent = st.text;
        }
        if (inputPre) {
            const hasIn = run.input_data && Object.keys(run.input_data).length > 0;
            inputPre.textContent = hasIn
                ? JSON.stringify(run.input_data, null, 2)
                : "（本次运行无额外请求参数）";
        }
        if (bannerEl) {
            bannerEl.className = `tl-detail-banner is-${run.status || "queued"}`;
            if (run.status === "failed" || run.status === "cancelled") {
                const msg = run.error_msg || run.summary || (run.status === "cancelled" ? "任务已被用户中止" : "任务执行失败");
                bannerEl.innerHTML = `<strong>${run.status === "cancelled" ? "已中止" : "失败原因"}：</strong>${_tlEsc(msg)}`;
            } else if (run.status === "success") {
                bannerEl.innerHTML = `<strong>执行完成：</strong>${_tlEsc(run.summary || "任务正常结束")}`;
            } else {
                bannerEl.innerHTML = `<strong>正在执行：</strong>${_tlEsc(run.current_step || "后台处理中...")}`;
            }
        }

        const outData = run.output_data || {};
        if (jumpBtn) {
            if (outData.nav_tab) {
                jumpBtn.style.display = "inline-flex";
                jumpBtn.onclick = () => _tlJumpToOutputTarget(outData);
            } else {
                jumpBtn.style.display = "none";
                jumpBtn.onclick = null;
            }
        }
        if (cancelBtn) {
            const isActive = run.status === "running" || run.status === "queued";
            cancelBtn.style.display = isActive ? "inline-flex" : "none";
            cancelBtn.onclick = () => {
                if (confirm("确定中止当前任务吗？")) _tlCancelTaskRun(run.id);
            };
        }

        if (metaGrid) {
            metaGrid.innerHTML = `
                <div class="tl-meta-cell"><span>任务 ID</span><strong class="mono">${_tlEsc(run.id)}</strong></div>
                <div class="tl-meta-cell"><span>业务类别</span><strong>${_tlEsc(_tlCategoryLabel(run.category))} / ${_tlEsc(run.task_label || run.task_type)}</strong></div>
                <div class="tl-meta-cell"><span>引擎 / 模型</span><strong>${_tlEsc(eng.engLabel)}${eng.mod ? " · " + _tlEsc(eng.mod) : ""}</strong></div>
                <div class="tl-meta-cell"><span>执行耗时</span><strong class="mono">${_tlEsc(_tlFmtDuration(run.duration_ms, run.status))}</strong></div>
                <div class="tl-meta-cell"><span>创建时间</span><strong class="mono">${_tlEsc(run.created_at || "—")}</strong></div>
                <div class="tl-meta-cell"><span>结束时间</span><strong class="mono">${_tlEsc(run.finished_at || "—")}</strong></div>
            `;
        }

        if (ssSection && ssGrid) {
            const shots = Array.isArray(run.screenshots) ? run.screenshots : [];
            if (shots.length > 0) {
                ssGrid.innerHTML = shots
                    .map((url) => {
                        const bn = url.split("/").pop();
                        return `
                            <div class="tl-shot-card">
                                <a href="${_tlEsc(url)}" target="_blank"><img src="${_tlEsc(url)}" alt="${_tlEsc(bn)}"></a>
                                <div class="tl-shot-name">${_tlEsc(bn)}</div>
                            </div>
                        `;
                    })
                    .join("");
                ssSection.style.display = "block";
            } else {
                ssGrid.innerHTML = "";
                ssSection.style.display = "none";
            }
        }

        _tlDetailLogText = run.log_text || "";
        const bytes = Number(run.log_size ?? run.log_size_bytes ?? 0);
        if (logMetaLabel) {
            const sizeTxt = bytes > 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${bytes} B`;
            logMetaLabel.textContent = run.log_path
                ? `${run.log_path.split(/[\\/]/).pop()} · ${sizeTxt}${full ? "（完整输出）" : "（末尾 250 行）"}`
                : "无关联物理日志文件";
        }
        if (logPre) {
            logPre.textContent = _tlDetailLogText || "（该记录暂无文本输出日志）";
        }
        if (loadFullBtn) {
            loadFullBtn.style.display = !full && (run.is_truncated || bytes > 8192) ? "inline-flex" : "none";
            loadFullBtn.onclick = () => openTaskRunDetail(taskId, true);
        }
        if (logDetails) {
            logDetails.open = full || run.status === "failed" || run.status === "running";
        }
    } catch (err) {
        if (bannerEl) {
            bannerEl.className = "tl-detail-banner is-failed";
            bannerEl.innerHTML = `<strong>加载失败：</strong>${_tlEsc(err.message)}`;
        }
        if (logPre) logPre.textContent = "";
    }
}

function _bindTaskLogsEvents() {
    if (_tlControlsBound) return;
    _tlControlsBound = true;

    document.querySelectorAll("#logs-cat-pills [data-tl-cat]").forEach((btn) => {
        btn.addEventListener("click", () => {
            _tlCategory = btn.getAttribute("data-tl-cat") || "all";
            loadLogsPageData();
        });
    });

    const onlyFailedEl = document.getElementById("logs-only-failed");
    if (onlyFailedEl) {
        onlyFailedEl.addEventListener("change", () => {
            _tlOnlyFailed = Boolean(onlyFailedEl.checked);
            loadLogsPageData();
        });
    }

    const searchInput = document.getElementById("logs-search-input");
    if (searchInput) {
        searchInput.addEventListener("input", () => {
            clearTimeout(_tlSearchDebounce);
            _tlSearchDebounce = setTimeout(() => {
                _tlSearchQuery = searchInput.value.trim();
                loadLogsPageData();
            }, 220);
        });
    }

    document.getElementById("btn-logs-refresh")?.addEventListener("click", () => loadLogsPageData());

    document.getElementById("btn-clear-finished-runs")?.addEventListener("click", async () => {
        try {
            const res = await fetch(`${API_BASE}/api/task-runs/clear`, { method: "POST" });
            const json = await res.json();
            if (res.ok && json.status === "success") {
                _tlSafeNotify(`已清理 ${json.deleted_count || 0} 条已结束历史记录`, "success");
                await loadLogsPageData();
            } else {
                _tlSafeNotify("清理历史记录失败", "error");
            }
        } catch (err) {
            _tlSafeNotify(`请求清理出错: ${err.message}`, "error");
        }
    });

    document.getElementById("btn-live-cancel-task")?.addEventListener("click", (e) => {
        const tid = e.currentTarget.getAttribute("data-task-id") || _tlLiveTaskId;
        if (tid && confirm("确定要强制中止当前正在运行的任务吗？")) {
            _tlCancelTaskRun(tid);
        }
    });

    document.getElementById("btn-live-view-detail")?.addEventListener("click", () => {
        if (_tlLiveTaskId) openTaskRunDetail(_tlLiveTaskId, false);
    });

    document.getElementById("tl-detail-btn-close")?.addEventListener("click", () => {
        const modal = document.getElementById("modal-task-run-detail");
        if (modal) modal.style.display = "none";
        _tlDetailTaskId = null;
    });

    document.getElementById("tl-detail-btn-copy-log")?.addEventListener("click", () => {
        const text = _tlDetailLogText || document.getElementById("tl-detail-raw-log")?.textContent || "";
        if (!text) return;
        if (typeof copyTextToClipboard === "function") {
            copyTextToClipboard(text)
                .then(() => _tlSafeNotify("已复制原始日志", "success"))
                .catch((err) => _tlSafeNotify("复制失败: " + err, "error"));
        }
    });

    const modalOverlay = document.getElementById("modal-task-run-detail");
    if (modalOverlay) {
        modalOverlay.addEventListener("click", (e) => {
            if (e.target === modalOverlay) {
                modalOverlay.style.display = "none";
                _tlDetailTaskId = null;
            }
        });
    }
}

async function loadLogsPageData(focusTaskId = null) {
    _bindTaskLogsEvents();
    if (focusTaskId) {
        _tlLiveTaskId = focusTaskId;
    }

    const params = new URLSearchParams();
    params.set("category", _tlCategory);
    if (_tlOnlyFailed) params.set("only_failed", "true");
    if (_tlSearchQuery) params.set("q", _tlSearchQuery);
    params.set("limit", "120");

    try {
        const res = await fetch(`${API_BASE}/api/task-runs?${params.toString()}`);
        const json = await res.json();
        _tlCurrentRuns = Array.isArray(json.runs) ? json.runs : (Array.isArray(json.items) ? json.items : []);
        _tlRunningTasks = Array.isArray(json.running_tasks) ? json.running_tasks : [];

        _tlRenderCounts(json.counts);
        _tlRenderTable(_tlCurrentRuns);
        await _tlRefreshLiveMonitor(_tlRunningTasks);
        _tlSchedulePolling(_tlRunningTasks.length > 0);
    } catch (err) {
        console.error("加载全链路任务日志中心失败:", err);
        const tbody = document.getElementById("task-runs-tbody");
        if (tbody) {
            tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; color: var(--accent-primary); padding: 2rem;">加载日志列表失败: ${_tlEsc(err.message)}</td></tr>`;
        }
    }
}

window.loadLogsPageData = loadLogsPageData;
window.openTaskRunDetail = openTaskRunDetail;
window.stopTaskLogsPolling = stopTaskLogsPolling;
window.loadSettingsPageTasks = function (focusTaskId = null) {
    return loadLogsPageData(focusTaskId);
};
window.selectConsoleTask = function (taskId) {
    if (taskId) _tlLiveTaskId = taskId;
};
