/**
 * 信息源监控看板 — 前端逻辑控制 (app.js)
 * 核心职责：处理 Tab 页面路由、图表渲染、系统设置与 CLI 默认模型同步、博主管理与 OAuth 绑定，并协同 modules/task_logs.js。
 */

// 1. 全局配置与状态
const API_BASE = ""; // 因为是同源托管，使用相对路径即可
let currentTab = "dashboard";
let activeBloggerName = null;
let categoryChartInstance = null; // 用于存储 Chart.js 实例防止重绘冲突
let bloggerLayoutMode = "table"; // 默认表格管理视图
let bloggerSubTab = "list"; // 默认博主监控列表

function canUseGsapMotion() {
    return typeof gsap !== "undefined" && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

// 2. 初始化加载
document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    initSidebarReorder();
    setupEventListeners();
    switchTab("dashboard", true); // 首屏强制加载仪表盘统计数据
});

// 2.5 左侧主导航手动排序（拖拽 + 上下箭头，双写 localStorage 与 /api/ui/sidebar-order）
let _sidebarIsReordering = false;
function initSidebarReorder() {
    const nav = document.querySelector(".main-nav");
    const toggleBtn = document.getElementById("btn-sidebar-reorder-toggle");
    const resetBtn = document.getElementById("btn-sidebar-reorder-reset");
    if (!nav || !toggleBtn || !resetBtn) return;

    const STORAGE_KEY = "sidebar_nav_order_v1";
    const defaultNodes = Array.from(nav.children);
    const tabMap = new Map();
    nav.querySelectorAll(".nav-tab").forEach(btn => {
        const key = btn.getAttribute("data-tab");
        if (key) {
            tabMap.set(key, btn);
            btn.setAttribute("data-default-label", btn.textContent.trim());
        }
    });

    let dragSrcEl = null;

    function _clearDragIndicators() {
        nav.querySelectorAll(".nav-tab").forEach(el => {
            el.classList.remove("is-dragging", "is-drag-over-top", "is-drag-over-bottom");
        });
    }

    function _restoreDefaultText() {
        nav.querySelectorAll(".nav-tab").forEach(btn => {
            const orig = btn.getAttribute("data-default-label") || btn.textContent.trim();
            btn.textContent = orig;
            btn.removeAttribute("draggable");
        });
    }

    function applySidebarOrder(orderList) {
        const list = Array.isArray(orderList) ? orderList.filter(k => tabMap.has(k)) : [];
        if (!list.length) {
            defaultNodes.forEach(node => {
                if (node.classList.contains("nav-group-label")) node.style.display = "";
                nav.appendChild(node);
            });
            return;
        }
        defaultNodes.forEach(node => {
            if (node.classList.contains("nav-group-label")) node.style.display = "none";
        });
        const used = new Set();
        list.forEach(key => {
            const btn = tabMap.get(key);
            if (btn && !used.has(key)) {
                nav.appendChild(btn);
                used.add(key);
            }
        });
        tabMap.forEach((btn, key) => {
            if (!used.has(key)) nav.appendChild(btn);
        });
    }

    function _getCurrentOrder() {
        return Array.from(nav.querySelectorAll(".nav-tab"))
            .map(b => b.getAttribute("data-tab"))
            .filter(Boolean);
    }

    function _moveTab(btn, dir) {
        const tabs = Array.from(nav.querySelectorAll(".nav-tab"));
        const idx = tabs.indexOf(btn);
        const targetIdx = idx + dir;
        if (idx < 0 || targetIdx < 0 || targetIdx >= tabs.length) return;
        const target = tabs[targetIdx];
        if (dir < 0) nav.insertBefore(btn, target);
        else nav.insertBefore(btn, target.nextSibling);
    }

    function _enterReorderMode() {
        _sidebarIsReordering = true;
        nav.classList.add("is-reordering");
        toggleBtn.textContent = "✓ 完成排序";
        toggleBtn.classList.add("is-active");
        resetBtn.style.display = "inline-block";
        defaultNodes.forEach(node => {
            if (node.classList.contains("nav-group-label")) node.style.display = "none";
        });
        nav.querySelectorAll(".nav-tab").forEach(btn => {
            const labelText = btn.getAttribute("data-default-label") || btn.textContent.trim();
            btn.setAttribute("draggable", "true");
            btn.innerHTML = "";

            const handle = document.createElement("span");
            handle.className = "nav-drag-handle";
            handle.textContent = "⠿";
            handle.setAttribute("aria-hidden", "true");

            const label = document.createElement("span");
            label.className = "nav-tab-label";
            label.textContent = labelText;

            const ops = document.createElement("span");
            ops.className = "nav-move-ops";

            const upBtn = document.createElement("span");
            upBtn.className = "nav-move-btn";
            upBtn.setAttribute("role", "button");
            upBtn.setAttribute("tabindex", "0");
            upBtn.setAttribute("title", "上移");
            upBtn.textContent = "↑";
            upBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                e.preventDefault();
                _moveTab(btn, -1);
            });

            const downBtn = document.createElement("span");
            downBtn.className = "nav-move-btn";
            downBtn.setAttribute("role", "button");
            downBtn.setAttribute("tabindex", "0");
            downBtn.setAttribute("title", "下移");
            downBtn.textContent = "↓";
            downBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                e.preventDefault();
                _moveTab(btn, 1);
            });

            ops.appendChild(upBtn);
            ops.appendChild(downBtn);
            btn.appendChild(handle);
            btn.appendChild(label);
            btn.appendChild(ops);
        });
    }

    async function _persistOrder(orderList) {
        if (orderList.length) localStorage.setItem(STORAGE_KEY, JSON.stringify(orderList));
        else localStorage.removeItem(STORAGE_KEY);
        try {
            await fetch(`${API_BASE}/api/ui/sidebar-order`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ order: orderList }),
            });
        } catch (_) { }
    }

    async function _exitReorderMode(save = true) {
        const orderList = _getCurrentOrder();
        _sidebarIsReordering = false;
        nav.classList.remove("is-reordering");
        toggleBtn.textContent = "⇅ 调整排序";
        toggleBtn.classList.remove("is-active");
        resetBtn.style.display = "none";
        _clearDragIndicators();
        _restoreDefaultText();
        if (save) {
            await _persistOrder(orderList);
            if (typeof showToast === "function") showToast("已保存左侧菜单顺序", "success");
        }
    }

    nav.addEventListener("dragstart", (e) => {
        if (!_sidebarIsReordering) return;
        const tab = e.target.closest(".nav-tab");
        if (!tab) return;
        dragSrcEl = tab;
        tab.classList.add("is-dragging");
        if (e.dataTransfer) {
            e.dataTransfer.effectAllowed = "move";
            e.dataTransfer.setData("text/plain", tab.getAttribute("data-tab") || "");
        }
    });

    nav.addEventListener("dragover", (e) => {
        if (!_sidebarIsReordering || !dragSrcEl) return;
        const target = e.target.closest(".nav-tab");
        if (!target || target === dragSrcEl) return;
        e.preventDefault();
        _clearDragIndicators();
        dragSrcEl.classList.add("is-dragging");
        const rect = target.getBoundingClientRect();
        const isTop = (e.clientY - rect.top) < rect.height / 2;
        target.classList.add(isTop ? "is-drag-over-top" : "is-drag-over-bottom");
    });

    nav.addEventListener("dragleave", (e) => {
        const target = e.target.closest(".nav-tab");
        if (target) target.classList.remove("is-drag-over-top", "is-drag-over-bottom");
    });

    nav.addEventListener("drop", (e) => {
        if (!_sidebarIsReordering || !dragSrcEl) return;
        const target = e.target.closest(".nav-tab");
        if (!target || target === dragSrcEl) return;
        e.preventDefault();
        const rect = target.getBoundingClientRect();
        const isTop = (e.clientY - rect.top) < rect.height / 2;
        if (isTop) nav.insertBefore(dragSrcEl, target);
        else nav.insertBefore(dragSrcEl, target.nextSibling);
        _clearDragIndicators();
    });

    nav.addEventListener("dragend", () => {
        dragSrcEl = null;
        _clearDragIndicators();
    });

    toggleBtn.addEventListener("click", () => {
        if (_sidebarIsReordering) _exitReorderMode(true);
        else _enterReorderMode();
    });

    resetBtn.addEventListener("click", async () => {
        _sidebarIsReordering = false;
        nav.classList.remove("is-reordering");
        toggleBtn.textContent = "⇅ 调整排序";
        toggleBtn.classList.remove("is-active");
        resetBtn.style.display = "none";
        _clearDragIndicators();
        _restoreDefaultText();
        applySidebarOrder([]);
        await _persistOrder([]);
        if (typeof showToast === "function") showToast("已恢复默认菜单顺序", "success");
    });

    // 同步读取 localStorage 立即应用（避免刷新闪烁），再与服务端配置对齐
    try {
        const cached = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
        if (Array.isArray(cached) && cached.length) applySidebarOrder(cached);
    } catch (_) { }
    fetch(`${API_BASE}/api/ui/sidebar-order`)
        .then(r => (r.ok ? r.json() : null))
        .then(data => {
            const remoteOrder = data && Array.isArray(data.order) ? data.order : null;
            if (remoteOrder && remoteOrder.length && !_sidebarIsReordering) {
                localStorage.setItem(STORAGE_KEY, JSON.stringify(remoteOrder));
                applySidebarOrder(remoteOrder);
            }
        })
        .catch(() => { });
}

// 3. 主题系统 (Dark / Light Mode Toggle)
function initTheme() {
    const savedTheme = localStorage.getItem("theme");
    const systemPrefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;

    if (savedTheme === "dark" || (!savedTheme && systemPrefersDark)) {
        document.documentElement.setAttribute("data-theme", "dark");
        document.getElementById("theme-toggle").innerText = "LIGHT MODE";
    } else {
        document.documentElement.setAttribute("data-theme", "light");
        document.getElementById("theme-toggle").innerText = "DARK MODE";
    }
}

function toggleTheme() {
    const currentTheme = document.documentElement.getAttribute("data-theme");
    const toggleBtn = document.getElementById("theme-toggle");

    if (currentTheme === "dark") {
        document.documentElement.setAttribute("data-theme", "light");
        localStorage.setItem("theme", "light");
        toggleBtn.innerText = "DARK MODE";
    } else {
        document.documentElement.setAttribute("data-theme", "dark");
        localStorage.setItem("theme", "dark");
        toggleBtn.innerText = "LIGHT MODE";
    }

    // 如果博主图表已渲染，在主题切换后重新渲染以配合文字颜色
    if (activeBloggerName) {
        refreshCategoryChartTheme();
    }
}

// 远程桌面 (noVNC) 弹窗控制逻辑 (全局函数，便于从 HTML 或扫码弹窗唤起)
function openNoVncModal() {
    const modal = document.getElementById("novnc-modal");
    const iframe = document.getElementById("novnc-iframe");
    const urlLabel = document.getElementById("novnc-url-label");
    const extLink = document.getElementById("novnc-external-link");
    if (!modal || !iframe) return;

    // 动态确定当前 Host 与 6080 端口 (适配本地与远程 Docker 部署)
    const host = window.location.hostname || "localhost";
    const vncPort = 6080;
    const vncUrl = `http://${host}:${vncPort}/vnc.html?autoconnect=true&resize=remote`;

    iframe.src = vncUrl;
    if (urlLabel) urlLabel.textContent = `http://${host}:${vncPort}`;
    if (extLink) extLink.href = vncUrl;

    modal.style.display = "flex";
}

function closeNoVncModal() {
    const modal = document.getElementById("novnc-modal");
    const iframe = document.getElementById("novnc-iframe");
    if (modal) modal.style.display = "none";
    if (iframe) iframe.src = "";
}

// 4. 事件监听器配置
function setupEventListeners() {
    // 顶栏 Tab 导航点击事件
    document.querySelectorAll(".nav-tab").forEach(tab => {
        tab.addEventListener("click", (e) => {
            if (_sidebarIsReordering) {
                e.preventDefault();
                return;
            }
            const tabId = e.currentTarget.getAttribute("data-tab");
            switchTab(tabId);
        });
    });

    // 仪表盘指标卡快捷点击跳转
    document.querySelectorAll(".stat-card").forEach(card => {
        card.addEventListener("click", (e) => {
            const targetTab = e.currentTarget.getAttribute("data-tab-link");
            if (targetTab) switchTab(targetTab);
        });
    });

    // 主题切换按钮
    document.getElementById("theme-toggle").addEventListener("click", toggleTheme);

    // 远程桌面 (noVNC) 弹窗按钮绑定
    const btnOpenNovnc = document.getElementById("btn-open-novnc");
    if (btnOpenNovnc) {
        btnOpenNovnc.addEventListener("click", openNoVncModal);
    }
    const btnCloseNovnc = document.getElementById("btn-close-novnc");
    if (btnCloseNovnc) {
        btnCloseNovnc.addEventListener("click", closeNoVncModal);
    }
    const btnRefreshTabNovnc = document.getElementById("btn-refresh-tab-novnc");
    if (btnRefreshTabNovnc) {
        btnRefreshTabNovnc.addEventListener("click", () => {
            const iframe = document.getElementById("tab-novnc-iframe");
            if (iframe) {
                const currentSrc = iframe.src;
                iframe.src = "about:blank";
                setTimeout(() => { iframe.src = currentSrc; }, 100);
            }
        });
    }

    // 远程桌面左侧边栏控制事件
    const platformSelect = document.getElementById("sidebar-select-platform");
    const customUrlInput = document.getElementById("sidebar-input-custom-url");
    if (platformSelect && customUrlInput) {
        platformSelect.addEventListener("change", (e) => {
            customUrlInput.style.display = e.target.value === "custom" ? "block" : "none";
        });
    }

    const btnSidebarLaunch = document.getElementById("btn-sidebar-launch-browser");
    if (btnSidebarLaunch) {
        btnSidebarLaunch.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) {
                showToast("请先在左侧选择一个账号沙箱！", "error");
                return;
            }
            const plat = platformSelect ? platformSelect.value : "biji";
            let customUrl = customUrlInput ? customUrlInput.value.trim() : "";

            showToast(`正在发送指令拉起账号 [${selectedSidebarAccountId}] 的浏览器...`, "info");

            try {
                const res = await fetch(`${API_BASE}/api/biji/browser/launch`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        account_id: selectedSidebarAccountId,
                        platform: plat,
                        target_url: customUrl
                    })
                });
                const data = await res.json();
                if (data.status === "success") {
                    showToast(`⚡ 成功手动启动浏览器进程！画面已渲染至右侧 VNC 桌面。`, "success");
                    loadSidebarAccounts();

                    const iframe = document.getElementById("tab-novnc-iframe");
                    if (iframe && (!iframe.src || iframe.src.includes("about:blank"))) {
                        const host = window.location.hostname || "localhost";
                        iframe.src = `http://${host}:6080/vnc.html?autoconnect=true&resize=remote`;
                    }
                } else {
                    showToast(data.message || "拉起浏览器失败", "error");
                }
            } catch (err) {
                showToast(`请求失败: ${err.message}`, "error");
            }
        });
    }

    const btnSidebarClose = document.getElementById("btn-sidebar-close-browser");
    if (btnSidebarClose) {
        btnSidebarClose.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) return;
            try {
                const res = await fetch(`${API_BASE}/api/biji/browser/close`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ account_id: selectedSidebarAccountId })
                });
                const data = await res.json();
                showToast(data.message || "已关闭浏览器会话", "info");
                setTimeout(loadSidebarAccounts, 500);
            } catch (err) {
                showToast(`关闭请求失败: ${err.message}`, "error");
            }
        });
    }

    const btnSidebarSaveAlias = document.getElementById("btn-sidebar-save-alias");
    if (btnSidebarSaveAlias) {
        btnSidebarSaveAlias.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) return;
            const aliasInput = document.getElementById("sidebar-input-alias");
            const newAlias = aliasInput ? aliasInput.value.trim() : "";
            if (!newAlias) {
                showToast("账号别名不能为空！", "error");
                return;
            }
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts/${selectedSidebarAccountId}/alias`, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ alias_name: newAlias })
                });
                const data = await res.json();
                if (data.status === "success") {
                    showToast(`✓ 账号别名已更新为“${newAlias}”，且已全站广播同步！`, "success");
                    loadSidebarAccounts();
                    refreshAllAccountDropdowns();
                } else {
                    showToast(data.message || "保存别名失败", "error");
                }
            } catch (err) {
                showToast(`保存别名请求错误: ${err.message}`, "error");
            }
        });
    }

    const btnSidebarAddAcc = document.getElementById("btn-sidebar-add-account");
    if (btnSidebarAddAcc) {
        btnSidebarAddAcc.addEventListener("click", async () => {
            const aliasName = prompt("请输入新账号沙箱的别名（例如：账号_03）：");
            if (aliasName === null) return;
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ alias_name: aliasName.trim() })
                });
                const data = await res.json();
                if (data.status === "success") {
                    showToast(`✓ 成功创建新账号沙箱 [${data.account.account_id}]！`, "success");
                    selectedSidebarAccountId = data.account.account_id;
                    loadSidebarAccounts();
                    refreshAllAccountDropdowns();
                } else {
                    showToast(data.message || "创建账号失败", "error");
                }
            } catch (err) {
                showToast(`创建失败: ${err.message}`, "error");
            }
        });
    }

    const btnSidebarDeleteAcc = document.getElementById("btn-sidebar-delete-account");
    if (btnSidebarDeleteAcc) {
        btnSidebarDeleteAcc.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) {
                showToast("请先在左侧选择要删除的沙箱！", "error");
                return;
            }
            if (selectedSidebarAccountId === "account_01") {
                showToast("默认基础账号 (account_01) 无法删除！", "error");
                return;
            }
            if (!confirm(`确定要删除浏览器沙箱 [${selectedSidebarAccountId}] 吗？\n此操作将清除其本地登录 Session！`)) {
                return;
            }
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts/${selectedSidebarAccountId}`, {
                    method: "DELETE"
                });
                const data = await res.json();
                if (res.ok && data.status === "success") {
                    showToast(`✓ 已成功删除账号沙箱 [${selectedSidebarAccountId}]！`, "success");
                    selectedSidebarAccountId = "account_01";
                    loadSidebarAccounts();
                    refreshAllAccountDropdowns();
                } else {
                    showToast(data.detail || data.message || "删除账号失败", "error");
                }
            } catch (err) {
                showToast(`删除失败: ${err.message}`, "error");
            }
        });
    }

    const btnSaveCreds = document.getElementById("btn-sidebar-save-creds");
    if (btnSaveCreds) {
        btnSaveCreds.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) {
                showToast("请先在左侧选择一个账号！", "error");
                return;
            }
            const rt = (document.getElementById("sidebar-input-refresh-token")?.value || "").trim();
            const devId = (document.getElementById("sidebar-input-device-id")?.value || "").trim();
            const proxyUrl = (document.getElementById("sidebar-input-biji-proxy")?.value || "").trim();
            showToast("正在保存得到协议凭证并验证连通性...", "info");
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts/${selectedSidebarAccountId}/credentials`, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        refresh_token: rt || null,
                        device_id: devId,
                        proxy_url: proxyUrl,
                        verify: true
                    })
                });
                const data = await res.json();
                if (res.ok && data.verified) {
                    showToast(`✅ ${data.message || "凭证保存并验证通过"}`, "success");
                    const rtInp = document.getElementById("sidebar-input-refresh-token");
                    if (rtInp) rtInp.value = "";
                } else {
                    showToast(data.detail || data.message || "保存或验证未通过", "error");
                }
                loadSidebarAccounts();
                refreshAllAccountDropdowns();
            } catch (err) {
                showToast(`保存凭证失败: ${err.message}`, "error");
            }
        });
    }

    const btnExtractCreds = document.getElementById("btn-sidebar-extract-creds");
    if (btnExtractCreds) {
        btnExtractCreds.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) return;
            showToast(`正在从账号 [${selectedSidebarAccountId}] 浏览器沙箱提取凭证...`, "info");
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts/${selectedSidebarAccountId}/extract-credentials`, {
                    method: "POST"
                });
                const data = await res.json();
                if (res.ok && data.status === "success") {
                    showToast(`✅ ${data.message || "已从浏览器提取并验证通过"}`, "success");
                    loadSidebarAccounts();
                    refreshAllAccountDropdowns();
                } else {
                    showToast(data.detail || data.message || "提取凭证失败", "error");
                }
            } catch (err) {
                showToast(`提取凭证异常: ${err.message}`, "error");
            }
        });
    }

    const btnVerifyCreds = document.getElementById("btn-sidebar-verify-creds");
    if (btnVerifyCreds) {
        btnVerifyCreds.addEventListener("click", async () => {
            if (!selectedSidebarAccountId) return;
            showToast(`正在测试账号 [${selectedSidebarAccountId}] 协议连通性...`, "info");
            try {
                const res = await fetch(`${API_BASE}/api/biji/accounts/${selectedSidebarAccountId}/verify`, {
                    method: "POST"
                });
                const data = await res.json();
                if (res.ok && data.status === "success") {
                    showToast(`✅ ${data.message || "协议连通性验证通过"}`, "success");
                    loadSidebarAccounts();
                    refreshAllAccountDropdowns();
                } else {
                    showToast(data.detail || data.message || "协议验证失败", "error");
                }
            } catch (err) {
                showToast(`验证请求出错: ${err.message}`, "error");
            }
        });
    }

    const btnCopyF12 = document.getElementById("btn-sidebar-copy-f12");
    if (btnCopyF12) {
        btnCopyF12.addEventListener("click", async () => {
            const codeText = document.getElementById("sidebar-biji-f12-code")?.innerText || "";
            if (!codeText) return;
            try {
                if (navigator.clipboard && window.isSecureContext) {
                    await navigator.clipboard.writeText(codeText);
                } else {
                    const ta = document.createElement("textarea");
                    ta.value = codeText;
                    ta.style.position = "fixed";
                    ta.style.opacity = "0";
                    document.body.appendChild(ta);
                    ta.select();
                    document.execCommand("copy");
                    document.body.removeChild(ta);
                }
                showToast("✓ 已复制 F12 提取脚本，打开 biji.com 按 F12 粘贴到 Console 运行即可", "success");
            } catch (err) {
                showToast(`复制失败: ${err.message}`, "error");
            }
        });
    }

    // 快速投喂故事素材表单提交
    const quickMatForm = document.getElementById("quick-material-form");
    if (quickMatForm) {
        quickMatForm.addEventListener("submit", handleQuickMaterialSubmit);
    }

    // 返回博主列表按钮
    document.getElementById("btn-back-bloggers").addEventListener("click", () => {
        showBloggerSubview("list");
    });

    // AI 蒸馏报告跳转按钮（右上角，模式 A）
    const btnOpenReport = document.getElementById("btn-open-ai-report");
    if (btnOpenReport) {
        btnOpenReport.addEventListener("click", () => {
            const reportUrl = btnOpenReport.getAttribute("data-report-url");
            if (reportUrl) {
                window.open(reportUrl, "_blank");
            } else {
                alert(`博主“${activeBloggerName}”的 AI 蒸馏报告 (模式 A) 尚未生成。请等待 Codex 后台蒸馏任务生成并上传。`);
            }
        });
    }

    // AI 诊断报告跳转按钮（右上角，模式 B）
    const btnOpenDiagnosis = document.getElementById("btn-open-ai-diagnosis");
    if (btnOpenDiagnosis) {
        btnOpenDiagnosis.addEventListener("click", () => {
            const reportUrl = btnOpenDiagnosis.getAttribute("data-report-url");
            if (reportUrl) {
                window.open(reportUrl, "_blank");
            } else {
                alert(`博主“${activeBloggerName}”的 AI 诊断报告 (模式 B) 尚未生成。请等待 Codex 后台诊断任务生成并上传。`);
            }
        });
    }

    // 绑定 Markdown 选项卡内的模式切换
    document.querySelectorAll(".mode-toggle-bar").forEach(bar => {
        const targetType = bar.getAttribute("data-toggle-target"); // "skill" 或 "soul"
        bar.querySelectorAll(".btn-mode-toggle").forEach(btn => {
            btn.addEventListener("click", (e) => {
                // 清理同级的 active 并给当前加上
                bar.querySelectorAll(".btn-mode-toggle").forEach(b => {
                    b.classList.remove("active");
                    b.style.background = "transparent";
                    b.style.color = "var(--ink-primary)";
                });

                e.target.classList.add("active");
                e.target.style.background = "var(--ink-primary)";
                e.target.style.color = "var(--bg-primary)";

                const modeVal = e.target.getAttribute("data-mode-val");

                if (activeBloggerName) {
                    loadMarkdownFile(activeBloggerName, targetType, modeVal);
                }
            });
        });
    });

    // 同步更新数据按钮事件 (轻量 Toast 排队模式，支持数量自定义)
    const btnSyncCrawler = document.getElementById("btn-sync-crawler");
    if (btnSyncCrawler) {
        btnSyncCrawler.addEventListener("click", () => {
            if (!activeBloggerName) {
                showToast("未选定当前激活的博主！", "error");
                return;
            }

            const maxVideosInput = document.getElementById("detail-max-videos");
            const maxVideos = maxVideosInput ? parseInt(maxVideosInput.value) : 5;

            showToast(`已开始将博主“${activeBloggerName}”的同步任务(抓取 ${maxVideos} 条)提交至后台队列...`, "info");

            // 请求后端开始同步，传递 max_videos 覆盖参数
            fetch(`${API_BASE}/api/crawl/run?blogger=${encodeURIComponent(activeBloggerName)}&max_videos=${maxVideos}`, { method: "POST" })
                .then(res => res.json())
                .then(json => {
                    if (json.status === "success" && json.task_id) {
                        showToast(`已加入同步队列！正在排队执行。您可以在‘任务日志’页查看进度。`, "success");
                        if (currentTab === "logs") {
                            loadSettingsPageTasks();
                        }
                    } else {
                        throw new Error(json.message || "后端任务创建失败");
                    }
                })
                .catch(err => {
                    showToast(`启动同步任务失败: ${err.message}`, "error");
                });
        });
    }

    // 手动抓取该博主全部作品按钮（传 max_videos=0）
    const btnSyncCrawlerAll = document.getElementById("btn-sync-crawler-all");
    if (btnSyncCrawlerAll) {
        btnSyncCrawlerAll.addEventListener("click", () => {
            if (!activeBloggerName) {
                showToast("未选定当前激活的博主！", "error");
                return;
            }
            if (!confirm(`确定要手动抓取博主“${activeBloggerName}”的全部历史作品吗？\n\n若系统设置已开启『跳过已抓取视频』，将自动跳过已入库视频，仅补抓尚未抓取的历史作品。`)) {
                return;
            }
            showToast(`已将博主“${activeBloggerName}”的全部作品抓取任务提交至后台队列...`, "info");
            fetch(`${API_BASE}/api/crawl/run?blogger=${encodeURIComponent(activeBloggerName)}&max_videos=0`, { method: "POST" })
                .then(res => res.json())
                .then(json => {
                    if (json.status === "success" && json.task_id) {
                        showToast(`已加入全量抓取队列！您可以在‘任务日志’页查看进度。`, "success");
                        if (currentTab === "logs") {
                            loadSettingsPageTasks();
                        }
                    } else {
                        throw new Error(json.message || "后端任务创建失败");
                    }
                })
                .catch(err => {
                    showToast(`启动全部作品抓取失败: ${err.message}`, "error");
                });
        });
    }

    // 系统设置页面专属事件绑定
    const settingsForm = document.getElementById("system-settings-form");
    if (settingsForm) {
        settingsForm.addEventListener("submit", handleSystemSettingsSubmit);
    }

    const btnSyncAll = document.getElementById("btn-sync-all");
    if (btnSyncAll) {
        btnSyncAll.addEventListener("click", handleSyncAllClick);
    }

    const btnCancelAllQueued = document.getElementById("btn-cancel-all-queued");
    if (btnCancelAllQueued) {
        btnCancelAllQueued.addEventListener("click", handleCancelAllQueuedClick);
    }

    const btnTranscribeNow = document.getElementById("btn-transcribe-now");
    if (btnTranscribeNow) {
        btnTranscribeNow.addEventListener("click", handleTranscribeNowClick);
    }

    const btnTestFeishu = document.getElementById("btn-test-feishu");
    if (btnTestFeishu) {
        btnTestFeishu.addEventListener("click", handleTestFeishuClick);
    }

    // 系统设置页 CLI 模型选择器与自定义输入框联动 + 拉取可用列表
    const settingGoogleSelect = document.getElementById("setting-google-model");
    const settingGoogleCustom = document.getElementById("setting-google-model-custom");
    if (settingGoogleSelect && settingGoogleCustom) {
        settingGoogleSelect.addEventListener("change", (e) => {
            if (e.target.value === "custom") {
                settingGoogleCustom.style.display = "inline-block";
                settingGoogleCustom.focus();
            } else {
                settingGoogleCustom.style.display = "none";
            }
        });
    }

    const settingOpenaiSelect = document.getElementById("setting-openai-cli-model");
    const settingOpenaiCustom = document.getElementById("setting-openai-cli-model-custom");
    if (settingOpenaiSelect && settingOpenaiCustom) {
        settingOpenaiSelect.addEventListener("change", (e) => {
            if (e.target.value === "custom") {
                settingOpenaiCustom.style.display = "inline-block";
                settingOpenaiCustom.focus();
            } else {
                settingOpenaiCustom.style.display = "none";
            }
        });
    }

    const btnSettingsFetchGoogle = document.getElementById("btn-settings-fetch-google-models");
    if (btnSettingsFetchGoogle && settingGoogleSelect) {
        btnSettingsFetchGoogle.addEventListener("click", async () => {
            btnSettingsFetchGoogle.disabled = true;
            btnSettingsFetchGoogle.textContent = "拉取中...";
            try {
                const res = await fetch(`${API_BASE}/api/auth/cli/models?provider=google`);
                const data = await res.json();
                if (data.status === "success" && Array.isArray(data.models) && data.models.length > 0) {
                    const prevVal = settingGoogleSelect.value === "custom" ? (settingGoogleCustom?.value || "").trim() : settingGoogleSelect.value;
                    populateCliModelSelect(settingGoogleSelect, settingGoogleCustom, data.model_items || data.models, prevVal, "跟随 agy 内置默认 (自动校验)");
                    showToast(`已获取 ${data.models.length} 个 Google CLI 模型`, "success");
                } else {
                    showToast(`获取失败: ${data.message || "请检查 agy 登录态或代理"}`, "error");
                }
            } catch (err) {
                showToast(`拉取模型异常: ${err.message}`, "error");
            } finally {
                btnSettingsFetchGoogle.disabled = false;
                btnSettingsFetchGoogle.textContent = "拉取模型";
            }
        });
    }

    const btnSettingsFetchOpenai = document.getElementById("btn-settings-fetch-openai-models");
    if (btnSettingsFetchOpenai && settingOpenaiSelect) {
        btnSettingsFetchOpenai.addEventListener("click", async () => {
            btnSettingsFetchOpenai.disabled = true;
            btnSettingsFetchOpenai.textContent = "拉取中...";
            try {
                const res = await fetch(`${API_BASE}/api/auth/cli/models?provider=openai`);
                const data = await res.json();
                if (data.status === "success" && Array.isArray(data.models) && data.models.length > 0) {
                    const prevVal = settingOpenaiSelect.value === "custom" ? (settingOpenaiCustom?.value || "").trim() : settingOpenaiSelect.value;
                    populateCliModelSelect(settingOpenaiSelect, settingOpenaiCustom, data.model_items || data.models, prevVal, "跟随 codex 内置默认");
                    showToast(`已获取 ${data.models.length} 个 OpenAI CLI 模型`, "success");
                } else {
                    showToast(`获取失败: ${data.message || "请检查 OpenAI 配置"}`, "error");
                }
            } catch (err) {
                showToast(`拉取模型异常: ${err.message}`, "error");
            } finally {
                btnSettingsFetchOpenai.disabled = false;
                btnSettingsFetchOpenai.textContent = "拉取模型";
            }
        });
    }

    // 系统设置页：OpenAI HTTP API 上游模型选择器联动与主动拉取
    const settingOpenaiApiSelect = document.getElementById("setting-openai-model");
    const settingOpenaiApiCustom = document.getElementById("setting-openai-model-custom");
    if (settingOpenaiApiSelect) {
        settingOpenaiApiSelect.addEventListener("change", (e) => {
            if (settingOpenaiApiCustom) {
                if (e.target.value === "custom") {
                    settingOpenaiApiCustom.style.display = "inline-block";
                    settingOpenaiApiCustom.focus();
                } else {
                    settingOpenaiApiCustom.style.display = "none";
                }
            }
            if (typeof updateOpenaiApiModelHint === "function") {
                updateOpenaiApiModelHint(window._cachedOpenaiApiModels || []);
            }
        });
    }
    if (settingOpenaiApiCustom) {
        settingOpenaiApiCustom.addEventListener("input", () => {
            if (typeof updateOpenaiApiModelHint === "function") {
                updateOpenaiApiModelHint(window._cachedOpenaiApiModels || []);
            }
        });
    }

    const btnFetchOpenaiApi = document.getElementById("btn-settings-fetch-openai-api-models");
    if (btnFetchOpenaiApi) {
        btnFetchOpenaiApi.addEventListener("click", () => {
            if (typeof fetchOpenaiApiModelsForSettings === "function") {
                fetchOpenaiApiModelsForSettings(true, false);
            }
        });
    }

    // 智能体环境诊断与安装事件绑定
    const btnCliCheckUpdates = document.getElementById("btn-cli-check-updates");
    if (btnCliCheckUpdates) {
        btnCliCheckUpdates.addEventListener("click", checkCLIVersions);
    }
    const btnCliRefreshDiag = document.getElementById("btn-cli-refresh-diag");
    if (btnCliRefreshDiag) {
        btnCliRefreshDiag.addEventListener("click", runCLIDiagnostics);
    }
    const btnGoogleCliInstall = document.getElementById("btn-google-cli-install");
    if (btnGoogleCliInstall) {
        btnGoogleCliInstall.addEventListener("click", () => triggerCLIInstall("google", "install"));
    }
    const btnGoogleCliUpgrade = document.getElementById("btn-google-cli-upgrade");
    if (btnGoogleCliUpgrade) {
        btnGoogleCliUpgrade.addEventListener("click", () => triggerCLIInstall("google", "upgrade"));
    }
    const btnOpenaiCliInstall = document.getElementById("btn-openai-cli-install");
    if (btnOpenaiCliInstall) {
        btnOpenaiCliInstall.addEventListener("click", () => triggerCLIInstall("openai", "install"));
    }
    const btnOpenaiCliUpgrade = document.getElementById("btn-openai-cli-upgrade");
    if (btnOpenaiCliUpgrade) {
        btnOpenaiCliUpgrade.addEventListener("click", () => triggerCLIInstall("openai", "upgrade"));
    }

    // 抖音协议库更新检测与一键更新按钮
    const btnSpiderCheck = document.getElementById("btn-spider-check-update");
    if (btnSpiderCheck) {
        btnSpiderCheck.addEventListener("click", checkDouyinSpiderUpdate);
    }
    const btnSpiderUpdate = document.getElementById("btn-spider-do-update");
    if (btnSpiderUpdate) {
        btnSpiderUpdate.addEventListener("click", triggerDouyinSpiderUpdate);
    }

    // 智能体授权 终端登录与 Token 页面事件绑定
    const btnGoogleTerminalStart = document.getElementById("btn-google-terminal-start");

    if (btnGoogleTerminalStart) {
        btnGoogleTerminalStart.addEventListener("click", () => startTerminalAuth("google"));
    }
    const btnGoogleTerminalKill = document.getElementById("btn-google-terminal-kill");
    if (btnGoogleTerminalKill) {
        btnGoogleTerminalKill.addEventListener("click", () => killTerminalAuth("google"));
    }
    const btnGoogleBindToken = document.getElementById("btn-google-bind-token");
    if (btnGoogleBindToken) {
        btnGoogleBindToken.addEventListener("click", () => bindOAuthToken("google"));
    }
    const btnGoogleDisconnect = document.getElementById("btn-google-disconnect");
    if (btnGoogleDisconnect) {
        btnGoogleDisconnect.addEventListener("click", () => disconnectOAuth("google"));
    }

    const btnOpenaiTerminalStart = document.getElementById("btn-openai-terminal-start");
    if (btnOpenaiTerminalStart) {
        btnOpenaiTerminalStart.addEventListener("click", () => startTerminalAuth("openai"));
    }
    const btnOpenaiTerminalKill = document.getElementById("btn-openai-terminal-kill");
    if (btnOpenaiTerminalKill) {
        btnOpenaiTerminalKill.addEventListener("click", () => killTerminalAuth("openai"));
    }
    const btnOpenaiBindToken = document.getElementById("btn-openai-bind-token");
    if (btnOpenaiBindToken) {
        btnOpenaiBindToken.addEventListener("click", () => bindOAuthToken("openai"));
    }
    const btnOpenaiDisconnect = document.getElementById("btn-openai-disconnect");
    if (btnOpenaiDisconnect) {
        btnOpenaiDisconnect.addEventListener("click", () => disconnectOAuth("openai"));
    }
    // === 智能体运行模型下拉框与自定义输入框绑定联动 ===
    const selectGoogleModel = document.getElementById("select-google-model");
    const inputGoogleModelCustom = document.getElementById("input-google-model-custom");
    const btnSaveGoogleModel = document.getElementById("btn-save-google-model");

    if (selectGoogleModel && inputGoogleModelCustom) {
        selectGoogleModel.addEventListener("change", (e) => {
            if (e.target.value === "custom") {
                inputGoogleModelCustom.style.display = "inline-block";
                inputGoogleModelCustom.focus();
            } else {
                inputGoogleModelCustom.style.display = "none";
            }
        });
    }
    if (btnSaveGoogleModel) {
        btnSaveGoogleModel.addEventListener("click", async () => {
            let modelVal = selectGoogleModel.value;
            if (modelVal === "custom") {
                modelVal = inputGoogleModelCustom.value.trim();
                if (!modelVal) {
                    showToast("自定义模型名称不能为空！", "error");
                    return;
                }
            }
            try {
                const resGet = await fetch(`${API_BASE}/api/settings`);
                const settings = await resGet.json();
                settings.google_model = modelVal;

                const resPut = await fetch(`${API_BASE}/api/settings`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(settings)
                });
                if (resPut.ok) {
                    showToast(`Google 运行模型已成功设置为: ${modelVal || "跟随 CLI 默认"}`, "success");
                } else {
                    showToast("模型设置保存失败", "error");
                }
            } catch (err) {
                showToast("保存模型配置网络错误", "error");
            }
        });
    }

    const btnFetchGoogleModels = document.getElementById("btn-fetch-google-models");
    if (btnFetchGoogleModels) {
        btnFetchGoogleModels.addEventListener("click", async () => {
            btnFetchGoogleModels.disabled = true;
            btnFetchGoogleModels.textContent = "拉取中...";
            try {
                const res = await fetch(`${API_BASE}/api/auth/cli/models?provider=google`);
                const data = await res.json();
                if (data.status === "success" && data.models && data.models.length > 0) {
                    const prevVal = selectGoogleModel.value === "custom" ? (inputGoogleModelCustom?.value || "").trim() : selectGoogleModel.value;
                    populateCliModelSelect(selectGoogleModel, inputGoogleModelCustom, data.model_items || data.models, prevVal, "跟随 agy 内置默认 (自动校验)");
                    showToast("Google 可用模型列表拉取成功！", "success");
                } else {
                    const failMsg = data.message || "获取模型列表失败，请检查登录态或网络代理";
                    selectGoogleModel.innerHTML = `<option value="" disabled selected>❌ ${failMsg}</option><option value="custom">-- 自定义模型名称 --</option>`;
                    showToast(`❌ ${failMsg}`, "error");
                }
            } catch (err) {
                selectGoogleModel.innerHTML = `<option value="" disabled selected>❌ 网络请求错误: ${err.message}</option><option value="custom">-- 自定义模型名称 --</option>`;
                showToast(`网络请求出错: ${err.message}`, "error");
            } finally {
                btnFetchGoogleModels.disabled = false;
                btnFetchGoogleModels.textContent = "获取模型";
            }
        });
    }

    const selectOpenaiModel = document.getElementById("select-openai-model");
    const inputOpenaiModelCustom = document.getElementById("input-openai-model-custom");
    const btnSaveOpenaiModel = document.getElementById("btn-save-openai-model");
    const btnFetchOpenaiModels = document.getElementById("btn-fetch-openai-models");

    if (btnFetchOpenaiModels) {
        btnFetchOpenaiModels.addEventListener("click", async () => {
            btnFetchOpenaiModels.disabled = true;
            btnFetchOpenaiModels.textContent = "拉取中...";
            try {
                const res = await fetch(`${API_BASE}/api/auth/cli/models?provider=openai`);
                const data = await res.json();
                if (data.status === "success" && data.models && data.models.length > 0) {
                    const prevVal = selectOpenaiModel.value === "custom" ? (inputOpenaiModelCustom?.value || "").trim() : selectOpenaiModel.value;
                    populateCliModelSelect(selectOpenaiModel, inputOpenaiModelCustom, data.model_items || data.models, prevVal, "跟随 codex 内置默认");
                    showToast("OpenAI 可用模型列表拉取成功！", "success");
                } else {
                    const failMsg = data.message || "获取模型列表失败，请检查 API Key 与 Base URL 配置";
                    selectOpenaiModel.innerHTML = `<option value="" disabled selected>❌ ${failMsg}</option><option value="custom">-- 自定义模型名称 --</option>`;
                    showToast(`❌ ${failMsg}`, "error");
                }
            } catch (err) {
                selectOpenaiModel.innerHTML = `<option value="" disabled selected>❌ 网络请求错误: ${err.message}</option><option value="custom">-- 自定义模型名称 --</option>`;
                showToast(`网络请求出错: ${err.message}`, "error");
            } finally {
                btnFetchOpenaiModels.disabled = false;
                btnFetchOpenaiModels.textContent = "获取模型";
            }
        });
    }

    if (selectOpenaiModel && inputOpenaiModelCustom) {
        selectOpenaiModel.addEventListener("change", (e) => {
            if (e.target.value === "custom") {
                inputOpenaiModelCustom.style.display = "inline-block";
                inputOpenaiModelCustom.focus();
            } else {
                inputOpenaiModelCustom.style.display = "none";
            }
        });
    }
    if (btnSaveOpenaiModel) {
        btnSaveOpenaiModel.addEventListener("click", async () => {
            let modelVal = selectOpenaiModel.value;
            if (modelVal === "custom") {
                modelVal = inputOpenaiModelCustom.value.trim();
                if (!modelVal) {
                    showToast("自定义模型名称不能为空！", "error");
                    return;
                }
            }
            try {
                const resGet = await fetch(`${API_BASE}/api/settings`);
                const settings = await resGet.json();
                settings.openai_model = modelVal;

                const resPut = await fetch(`${API_BASE}/api/settings`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(settings)
                });
                if (resPut.ok) {
                    showToast(`OpenAI 运行模型已成功设置为: ${modelVal || "跟随 CLI 默认"}`, "success");
                } else {
                    showToast("模型设置保存失败", "error");
                }
            } catch (err) {
                showToast("保存模型配置网络错误", "error");
            }
        });
    }


    // 博主详情内页 Tab 点击事件
    document.querySelectorAll(".inner-tab").forEach(tab => {
        tab.addEventListener("click", () => {
            const detailTabId = tab.getAttribute("data-detail-tab");
            if (!detailTabId) return;
            switchBloggerDetailTab(detailTabId);
        });
    });

    // 表格/网格切换按钮事件
    const btnTable = document.getElementById("toggle-view-table");
    const btnGrid = document.getElementById("toggle-view-grid");
    if (btnTable && btnGrid) {
        btnTable.addEventListener("click", () => {
            btnGrid.classList.remove("active");
            btnTable.classList.add("active");
            switchBloggerLayout("table");
        });
        btnGrid.addEventListener("click", () => {
            btnTable.classList.remove("active");
            btnGrid.classList.add("active");
            switchBloggerLayout("grid");
        });
    }

    // 新增博主折叠按钮事件
    const btnToggleAdd = document.getElementById("btn-toggle-add-blogger");
    if (btnToggleAdd) {
        btnToggleAdd.addEventListener("click", toggleAddBloggerForm);
    }

    // 一键同步得到文案按钮事件
    const btnSyncBijiNow = document.getElementById("btn-sync-biji-now");
    if (btnSyncBijiNow) {
        btnSyncBijiNow.addEventListener("click", () => {
            showToast("正在提交得到文案自动化同步任务到后台...", "info");
            fetch(`${API_BASE}/api/biji/sync`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ account_id: "all", max_posts: 20 })
            })
                .then(res => res.json())
                .then(json => {
                    if (json.status === "success") {
                        const modeLabel = json.mode === "protocol" ? "协议模式" : "浏览器模式";
                        showToast(`⚡ 得到文案同步任务已启动 (${modeLabel})！正在跳至【任务日志】查看实时进度...`, "success");
                        switchTab("logs");
                        setTimeout(() => {
                            if (typeof loadLogsPageData === "function") {
                                loadLogsPageData(json.task_id);
                            }
                        }, 500);
                    } else {
                        showToast(`启动失败: ${json.message || "未知错误"}`, "error");
                    }
                })
                .catch(err => {
                    showToast(`网络请求失败: ${err.message}`, "error");
                });
        });
    }

    // === 得到文案后台定时同步设置 ===
    const btnOpenBijiSchedule = document.getElementById("btn-open-biji-schedule");
    const badgeBijiScheduleStatus = document.getElementById("badge-biji-schedule-status");
    const modalBijiSchedule = document.getElementById("modal-biji-schedule");
    const btnCancelBijiSchedule = document.getElementById("btn-cancel-biji-schedule");
    const formBijiSchedule = document.getElementById("form-biji-schedule");

    const radioDaily = document.getElementById("radio-mode-daily");
    const radioInterval = document.getElementById("radio-mode-interval");
    const boxDaily = document.getElementById("box-biji-schedule-daily");
    const boxInterval = document.getElementById("box-biji-schedule-interval");

    function updateModeBoxVisibility() {
        const isDaily = radioDaily && radioDaily.checked;
        if (boxDaily) boxDaily.style.display = isDaily ? "block" : "none";
        if (boxInterval) boxInterval.style.display = isDaily ? "none" : "block";
    }

    if (radioDaily) radioDaily.addEventListener("change", updateModeBoxVisibility);
    if (radioInterval) radioInterval.addEventListener("change", updateModeBoxVisibility);

    // 快捷常用间隔按钮点击绑定
    [1, 3, 6, 12, 24].forEach(hrs => {
        const qBtn = document.getElementById(`btn-quick-${hrs}h`);
        if (qBtn) {
            qBtn.addEventListener("click", () => {
                const inp = document.getElementById("input-biji-schedule-interval-hours");
                if (inp) inp.value = hrs;
            });
        }
    });

    function loadBijiScheduleStatus() {
        fetch(`${API_BASE}/api/biji/schedule`)
            .then(res => res.json())
            .then(json => {
                if (json.status === "success") {
                    const isDaily = json.schedule_mode === "daily";
                    if (badgeBijiScheduleStatus) {
                        if (json.enabled) {
                            badgeBijiScheduleStatus.className = "status-badge active";
                            if (isDaily) {
                                badgeBijiScheduleStatus.innerHTML = `🟢 定时: 每天 ${json.daily_time || '03:00'}`;
                            } else {
                                badgeBijiScheduleStatus.innerHTML = `🟢 定时: 每 ${json.interval_hours || 6} 小时`;
                            }
                        } else {
                            badgeBijiScheduleStatus.className = "status-badge queued";
                            badgeBijiScheduleStatus.innerHTML = `⚪ 定时: 已禁用`;
                        }
                    }

                    // 填入 Modal 字段
                    const selEnabled = document.getElementById("select-biji-schedule-enabled");
                    const inputDailyTime = document.getElementById("input-biji-schedule-daily-time");
                    const inputInterval = document.getElementById("input-biji-schedule-interval-hours");
                    const lastRunDiv = document.getElementById("biji-schedule-last-run");
                    const nextRunDiv = document.getElementById("biji-schedule-next-run");
                    const modeDescDiv = document.getElementById("biji-schedule-mode-desc");

                    if (selEnabled) selEnabled.value = json.enabled ? "true" : "false";
                    if (isDaily && radioDaily) radioDaily.checked = true;
                    if (!isDaily && radioInterval) radioInterval.checked = true;
                    updateModeBoxVisibility();

                    if (inputDailyTime) inputDailyTime.value = json.daily_time || "03:00";
                    if (inputInterval) inputInterval.value = json.interval_hours || 6;

                    if (modeDescDiv) {
                        modeDescDiv.innerHTML = isDaily
                            ? `模式: <b>每天固定时间 (${json.daily_time || '03:00'})</b>`
                            : `模式: <b>自定义时间间隔 (每 ${json.interval_hours || 6} 小时)</b>`;
                    }
                    if (lastRunDiv) lastRunDiv.innerHTML = `上次自动同步: <b>${json.last_sync_at}</b>`;
                    if (nextRunDiv) nextRunDiv.innerHTML = `下次预计同步: <b>${json.next_sync_at}</b>`;
                }
            })
            .catch(err => {
                console.error("加载得到定时同步设置失败:", err);
            });
    }

    if (btnOpenBijiSchedule) {
        btnOpenBijiSchedule.addEventListener("click", () => {
            loadBijiScheduleStatus();
            if (modalBijiSchedule) modalBijiSchedule.style.display = "flex";
        });
    }

    if (badgeBijiScheduleStatus) {
        badgeBijiScheduleStatus.addEventListener("click", () => {
            loadBijiScheduleStatus();
            if (modalBijiSchedule) modalBijiSchedule.style.display = "flex";
        });
    }

    if (btnCancelBijiSchedule && modalBijiSchedule) {
        btnCancelBijiSchedule.addEventListener("click", () => {
            modalBijiSchedule.style.display = "none";
        });
    }

    if (formBijiSchedule) {
        formBijiSchedule.addEventListener("submit", (e) => {
            e.preventDefault();
            const enabled = document.getElementById("select-biji-schedule-enabled").value === "true";
            const schedule_mode = radioDaily && radioDaily.checked ? "daily" : "interval";
            const interval_hours = parseInt(document.getElementById("input-biji-schedule-interval-hours").value, 10) || 6;
            const daily_time = document.getElementById("input-biji-schedule-daily-time").value || "03:00";

            fetch(`${API_BASE}/api/biji/schedule`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ enabled, schedule_mode, interval_hours, daily_time })
            })
                .then(res => res.json())
                .then(json => {
                    if (json.status === "success") {
                        showToast(json.message || "定时同步设置保存成功！", "success");
                        if (modalBijiSchedule) modalBijiSchedule.style.display = "none";
                        loadBijiScheduleStatus();
                    } else {
                        showToast(`保存失败: ${json.message}`, "error");
                    }
                })
                .catch(err => {
                    showToast(`网络请求异常: ${err.message}`, "error");
                });
        });
    }

    loadBijiScheduleStatus();

    // 展开/收起录入博主表单时拉取得到账号列表
    const btnToggleAddBlogger = document.getElementById("btn-toggle-add-blogger");
    if (btnToggleAddBlogger) {
        btnToggleAddBlogger.addEventListener("click", () => {
            loadBijiAccountsList();
        });
    }

    const bijiAccountSelect = document.getElementById("add-form-biji-account");
    const newAccountBox = document.getElementById("new-account-input-box");
    if (bijiAccountSelect) {
        bijiAccountSelect.addEventListener("change", (e) => {
            const val = e.target.value;
            if (newAccountBox) {
                newAccountBox.style.display = val === "new" ? "block" : "none";
            }
            _renderBijiQuotaHint(val);
            loadBijiTopicsForAccount(val);
        });
    }

    const bijiTopicSelect = document.getElementById("add-form-biji-topic");
    const newTopicBox = document.getElementById("new-topic-input-box");
    if (bijiTopicSelect) {
        bijiTopicSelect.addEventListener("change", (e) => {
            const val = e.target.value;
            if (newTopicBox) {
                newTopicBox.style.display = val === "new" ? "block" : "none";
            }
        });
    }

    const btnUploadPendingBiji = document.getElementById("btn-upload-pending-biji");
    if (btnUploadPendingBiji) {
        btnUploadPendingBiji.addEventListener("click", () => {
            uploadPendingBloggersToBiji(null);
        });
    }

    const addBloggerForm = document.getElementById("add-blogger-form");
    if (addBloggerForm) {
        addBloggerForm.addEventListener("submit", handleAddBloggerSubmit);
    }

    // 对标子页签事件
    const subtabList = document.getElementById("subtab-bloggers-list");
    const subtabTimeline = document.getElementById("subtab-notes-timeline");
    const subtabInbox = document.getElementById("subtab-inbox-clips");
    if (subtabList && subtabTimeline) {
        subtabList.addEventListener("click", () => switchBloggerSubTab("list"));
        subtabTimeline.addEventListener("click", () => switchBloggerSubTab("timeline"));
    }
    if (subtabInbox) {
        subtabInbox.addEventListener("click", () => switchBloggerSubTab("inbox"));
    }

    // 复制创作指南/灵魂底稿原始 Markdown
    function bindCopyBtn(btnId, contentId) {
        const btn = document.getElementById(btnId);
        if (!btn) return;
        btn.addEventListener("click", () => {
            const rawMd = document.getElementById(contentId)?.dataset.rawMd;
            if (!rawMd) {
                btn.textContent = "内容尚未加载";
                setTimeout(() => { btn.textContent = "复制"; }, 1500);
                return;
            }
            navigator.clipboard.writeText(rawMd).then(() => {
                btn.textContent = "✓ 已复制";
                setTimeout(() => { btn.textContent = "复制"; }, 1800);
            }).catch(() => {
                btn.textContent = "复制失败";
                setTimeout(() => { btn.textContent = "复制"; }, 1800);
            });
        });
    }
    bindCopyBtn("btn-copy-skill", "ai-skill-content");

    // AI 探索发散领域按钮与抖音协议实搜按钮
    const btnRefreshNiches = document.getElementById("btn-refresh-niches");
    if (btnRefreshNiches) {
        btnRefreshNiches.addEventListener("click", handleRefreshNichesClick);
    }
    const btnDyProtocolSearch = document.getElementById("btn-dy-protocol-search");
    if (btnDyProtocolSearch) {
        btnDyProtocolSearch.addEventListener("click", () => runDouyinProtocolSearch());
    }
    const inputDySearchKeyword = document.getElementById("input-dy-search-keyword");
    if (inputDySearchKeyword) {
        inputDySearchKeyword.addEventListener("keydown", (e) => {
            if (e.key === "Enter") {
                e.preventDefault();
                runDouyinProtocolSearch();
            }
        });
    }
}

// Toast 弹窗通知辅助函数 (全局作用域)
function showToast(message, type = "info") {
    const container = document.getElementById("toast-container");
    if (!container) return;

    const toast = document.createElement("div");
    toast.className = "toast";

    // 状态边框色适配
    if (type === "success") {
        toast.style.borderColor = "#4a8a5f";
    } else if (type === "error") {
        toast.style.borderColor = "#c94f3b";
    }

    toast.innerHTML = `
        <span>${message}</span>
        <button class="toast-close">✕</button>
    `;

    container.appendChild(toast);

    const removeToast = () => {
        if (!toast.parentNode) return;
        if (canUseGsapMotion()) {
            gsap.to(toast, {
                opacity: 0,
                y: -10,
                duration: 0.2,
                onComplete: () => toast.remove()
            });
        } else {
            toast.remove();
        }
    };

    // 绑定关闭按钮
    toast.querySelector(".toast-close").addEventListener("click", removeToast);

    // 飞入动画 (无 GSAP 时直接显示)
    if (canUseGsapMotion()) {
        gsap.to(toast, {
            opacity: 1,
            y: 0,
            duration: 0.35,
            ease: "power2.out"
        });
    } else {
        toast.style.opacity = "1";
        toast.style.transform = "translateY(0)";
    }

    // 4秒后自动移除
    setTimeout(removeToast, 4000);
}

// 5. 核心：单页面应用 (SPA) Tab 切换控制与 GSAP 动画
function switchTab(tabId, force = false) {
    if (tabId === "knowledge") {
        tabId = "story-studio";
    }
    const prevSection = document.querySelector(".page-section.active");
    const nextSection = document.getElementById(`page-${tabId}`);
    if (!nextSection) return;

    if (currentTab === tabId && nextSection.classList.contains("active")) {
        if (force) {
            loadTabData(tabId);
        }
        return;
    }

    const prevTab = currentTab;
    currentTab = tabId;
    if (prevTab === "logs" && tabId !== "logs" && typeof stopTaskLogsPolling === "function") {
        stopTaskLogsPolling();
    }

    // 切换导航按钮高亮状态
    document.querySelectorAll(".nav-tab").forEach(btn => btn.classList.remove("active"));
    const activeNav = document.querySelector(`.nav-tab[data-tab="${tabId}"]`);
    if (activeNav) activeNav.classList.add("active");

    // GSAP 动画过渡 (如果未加载 GSAP 或系统启用减少动画，则降级为无缝切换)
    if (!canUseGsapMotion() || !prevSection) {
        if (prevSection) {
            prevSection.classList.remove("active");
            prevSection.style.opacity = "";
            prevSection.style.transform = "";
        }
        nextSection.classList.add("active");
        nextSection.style.opacity = "";
        nextSection.style.transform = "";
        loadTabData(tabId);
    } else {
        gsap.to(prevSection, {
            opacity: 0,
            y: -10,
            duration: 0.2,
            ease: "power2.in",
            onComplete: () => {
                prevSection.classList.remove("active");
                prevSection.style.opacity = "";
                prevSection.style.transform = "";
                nextSection.classList.add("active");

                // 加载目标页数据
                loadTabData(tabId);

                gsap.fromTo(nextSection,
                    { opacity: 0, y: 15 },
                    { opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }
                );
            }
        });
    }
}

// 6. 数据中心加载路由
function loadTabData(tabId) {
    // 每次切换时都更新顶部的整体指标数据
    fetchDashboardStats();

    switch (tabId) {
        case "dashboard":
            if (window.RecommendationsBoard && typeof window.RecommendationsBoard.initOrRefresh === "function") {
                window.RecommendationsBoard.initOrRefresh();
            }
            break;
        case "story-studio":
            if (window.StoryStudio && typeof window.StoryStudio.initOrRefresh === "function") {
                window.StoryStudio.initOrRefresh();
            }
            break;
        case "bloggers":
            if (!activeBloggerName) {
                showBloggerSubview("list");
            }
            break;
        case "my-accounts":
            if (typeof loadMyAccountsPageData === "function") {
                loadMyAccountsPageData();
            }
            break;
        case "explore":
            loadNichesExploration();
            break;
        case "trending":
            loadTrendingTopicsData();
            break;
        case "x-lists":
            if (window.XListsUI && typeof window.XListsUI.initOrRefresh === "function") {
                window.XListsUI.initOrRefresh();
            }
            break;
        case "settings":
            loadSettingsPageData();
            break;
        case "logs":
            loadLogsPageData();
            break;
        case "oauth":
            loadOAuthPageData();
            break;
        case "api-docs":
            loadApiDocsPageData();
            break;
        case "prompts":
            if (window.PromptsUI && typeof window.PromptsUI.initOrRefresh === "function") {
                window.PromptsUI.initOrRefresh();
            }
            break;
        case "novnc":
            loadTabNoVncData();
            break;
    }
}

let selectedSidebarAccountId = "account_01";
let _sidebarAccountsCache = [];

function syncSidebarCredPanel(acc) {
    const statusEl = document.getElementById("sidebar-biji-cred-status");
    const rtInput = document.getElementById("sidebar-input-refresh-token");
    const devInput = document.getElementById("sidebar-input-device-id");
    const proxyInput = document.getElementById("sidebar-input-biji-proxy");
    if (!acc) return;

    if (statusEl) {
        if (acc.has_credentials) {
            const preview = acc.refresh_token_preview || "已配置";
            const uidStr = acc.user_id ? ` | UID:${acc.user_id}` : "";
            statusEl.style.color = "#4a8a5f";
            statusEl.textContent = `🔑 ${preview}${uidStr}`;
        } else {
            statusEl.style.color = "#c94f3b";
            statusEl.textContent = "⚪ 未配凭证";
        }
    }
    if (rtInput) {
        rtInput.value = "";
        rtInput.placeholder = acc.refresh_token_preview
            ? `已保存 (${acc.refresh_token_preview})，留空保持不变`
            : "粘贴 localStorage.getItem('refresh_token')";
    }
    if (devInput) devInput.value = acc.device_id || "";
    if (proxyInput) proxyInput.value = acc.proxy_url || "";
}

function loadTabNoVncData() {
    const iframe = document.getElementById("tab-novnc-iframe");
    const extLink = document.getElementById("tab-novnc-external-link");
    if (!iframe) return;

    const host = window.location.hostname || "localhost";
    const vncPort = 6080;
    const vncUrl = `http://${host}:${vncPort}/vnc.html?autoconnect=true&resize=remote`;

    if (!iframe.src || iframe.src.includes("about:blank") || iframe.src.includes(":8000")) {
        iframe.src = vncUrl;
    }
    if (extLink) {
        extLink.href = vncUrl;
    }

    // 每次进入远程桌面 TAB，刷取左侧账号列表
    loadSidebarAccounts();
}

async function loadSidebarAccounts() {
    const container = document.getElementById("sidebar-account-list");
    if (!container) return;

    try {
        const [accRes, sessRes] = await Promise.all([
            fetch(`${API_BASE}/api/biji/accounts`).then(r => r.json()),
            fetch(`${API_BASE}/api/biji/browser/active_sessions`).then(r => r.json())
        ]);

        const accounts = accRes.accounts || [];
        _sidebarAccountsCache = accounts;
        const activeSessions = sessRes.sessions || {};

        container.innerHTML = "";

        if (accounts.length === 0) {
            container.innerHTML = `<div style="font-size: 0.8rem; color: var(--ink-tertiary); text-align: center; padding: 1rem 0;">暂无账号沙箱</div>`;
            return;
        }

        accounts.forEach(acc => {
            const accId = acc.account_id;
            const alias = acc.alias_name || acc.nickname || accId;
            const isRunning = !!activeSessions[accId];
            const isSelected = accId === selectedSidebarAccountId;

            const card = document.createElement("div");
            card.className = "sidebar-account-card";
            card.style.border = isSelected ? "2px solid var(--accent-primary)" : "1px solid var(--border-primary)";
            card.style.background = isSelected ? "var(--bg-primary)" : "transparent";
            card.style.padding = "0.65rem 0.75rem";
            card.style.borderRadius = "3px";
            card.style.cursor = "pointer";
            card.style.transition = "all 0.2s ease";

            let badgeHtml = "";
            if (isRunning) {
                badgeHtml = `<span style="font-size: 0.7rem; background: rgba(74, 138, 95, 0.15); color: #4a8a5f; border: 1px solid #4a8a5f; padding: 0.1rem 0.4rem; font-weight: bold;">🟢 运行中</span>`;
            } else if (acc.status === "LOGGED_IN") {
                badgeHtml = `<span style="font-size: 0.7rem; color: var(--ink-tertiary);">🟢 已登录</span>`;
            } else {
                badgeHtml = `<span style="font-size: 0.7rem; color: #c94f3b;">🔴 需登录</span>`;
            }
            const credBadgeHtml = acc.has_credentials
                ? `<span style="font-size: 0.68rem; color: #4a8a5f; margin-left: 0.3rem;">🔑 协议就绪</span>`
                : `<span style="font-size: 0.68rem; color: var(--ink-tertiary); margin-left: 0.3rem;">⚪ 未配凭证</span>`;

            const usedCnt = Number(acc.used_count ?? acc.local_count ?? 0);
            const maxCnt = Number(acc.max_bloggers ?? 30);
            const quotaHtml = acc.is_full
                ? `<span style="color: #c94f3b; font-weight: 600;">${usedCnt}/${maxCnt} 已满</span>`
                : `<span>已用 ${usedCnt}/${maxCnt}</span>`;

            card.innerHTML = `
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.25rem; gap: 0.25rem;">
                    <span style="font-weight: bold; font-size: 0.88rem; color: var(--ink-primary);">${alias}</span>
                    <span>${badgeHtml}${credBadgeHtml}</span>
                </div>
                <div style="display: flex; justify-content: space-between; align-items: center; font-size: 0.72rem; color: var(--ink-tertiary); font-family: var(--font-mono); gap: 0.35rem;">
                    <span>ID: ${accId}</span>
                    <span>${quotaHtml}${acc.nickname ? ` · ${acc.nickname}` : ''}</span>
                </div>
            `;

            card.addEventListener("click", () => {
                selectedSidebarAccountId = accId;
                const aliasInput = document.getElementById("sidebar-input-alias");
                if (aliasInput) aliasInput.value = alias;
                syncSidebarCredPanel(acc);
                loadSidebarAccounts();
            });

            container.appendChild(card);
        });

        // 默认匹配更新输入框与协议凭证面板
        const selectedAcc = accounts.find(a => a.account_id === selectedSidebarAccountId) || accounts[0];
        if (selectedAcc) {
            selectedSidebarAccountId = selectedAcc.account_id;
            const aliasInput = document.getElementById("sidebar-input-alias");
            if (aliasInput) {
                aliasInput.value = selectedAcc.alias_name || selectedAcc.nickname || selectedAcc.account_id;
            }
            syncSidebarCredPanel(selectedAcc);
        }
    } catch (err) {
        console.error("加载侧边栏账号失败:", err);
    }
}

function refreshAllAccountDropdowns() {
    if (typeof loadBijiAccountsList === "function") {
        loadBijiAccountsList();
    }
    if (typeof loadBloggersData === "function") {
        loadBloggersData();
    }
}


// 7. 仪表盘数据接口与表单提交
async function fetchDashboardStats() {
    try {
        const res = await fetch(`${API_BASE}/api/dashboard`);
        const json = await res.json();
        if (json.status === "success") {
            const d = json.data;
            const fwCnt = d.story_frameworks_count !== undefined ? d.story_frameworks_count : 0;
            const matCnt = d.story_materials_count !== undefined ? d.story_materials_count : 0;
            document.getElementById("stat-k-count").innerText = `${fwCnt} / ${matCnt}`;
            document.getElementById("stat-b-count").innerText = d.bloggers_count;
            document.getElementById("stat-n-count").innerText = d.niches_count !== undefined ? d.niches_count : d.news_count;
            document.getElementById("stat-t-count").innerText = d.trending_count;
            const verEl = document.getElementById("app-version-badge");
            if (verEl && d.app_version) {
                verEl.innerText = `VERSION: ${d.app_version}`;
            }
        }
    } catch (e) {
        console.error("Failed to fetch dashboard stats", e);
    }
}

async function handleQuickMaterialSubmit(e) {
    e.preventDefault();
    const title = document.getElementById("quick-mat-title").value.trim();
    const material_type = document.getElementById("quick-mat-type").value;
    const tagsRaw = document.getElementById("quick-mat-tags").value.trim();
    const content = document.getElementById("quick-mat-content").value.trim();
    const tags = tagsRaw.split(/[,，、/\s]+/).map(x => x.trim()).filter(Boolean);

    try {
        const res = await fetch(`${API_BASE}/api/story-studio/materials`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                title,
                material_type,
                tags,
                summary: content.slice(0, 80),
                content,
                source_info: "仪表盘快速投喂"
            })
        });

        if (res.ok) {
            if (typeof showToast === "function") {
                showToast(`素材《${title}》已存入故事素材库！`, "success");
            }
            document.getElementById("quick-material-form").reset();
            fetchDashboardStats();
        } else {
            const err = await res.json();
            alert(`保存失败: ${err.detail || "未知错误"}`);
        }
    } catch (err) {
        alert("网络连接失败，请检查后端运行状态。");
    }
}

// 8. 理论与思维模型卡片逻辑 (Feed 1)
async function loadKnowledgeBaseData(niche = null, query = null) {
    const container = document.getElementById("knowledge-list-container");
    container.innerHTML = `<div class="lead-text">数据加载中...</div>`;

    let url = `${API_BASE}/api/knowledge`;
    const params = [];
    if (niche && niche !== "all") params.push(`niche=${encodeURIComponent(niche)}`);
    if (query) params.push(`q=${encodeURIComponent(query)}`);
    if (params.length > 0) url += `?${params.join("&")}`;

    try {
        const res = await fetch(url);
        const data = await res.json();

        if (!niche && !query) {
            renderNicheFilters(data);
        }

        if (data.length === 0) {
            container.innerHTML = `<div class="lead-text" style="font-style: italic;">没有匹配的思维模型。</div>`;
            return;
        }

        container.innerHTML = "";
        data.forEach(item => {
            const card = document.createElement("div");
            card.className = "k-card";
            card.innerHTML = `
                <div class="k-card-header">
                    <h3 class="k-card-title">${item.topic}</h3>
                    <span class="k-card-niche">${item.niche}</span>
                </div>
                <div class="k-text" style="font-size: 1.05rem; font-weight: 500; margin-bottom: 1rem;">
                    ${item.insight}
                </div>
                <div class="k-card-row">
                    <div>
                        <span class="k-label">大众常犯的误区</span>
                        <div class="k-text">${item.pitfall}</div>
                    </div>
                    <div>
                        <span class="k-label">生活化类比</span>
                        <div class="k-text">${item.analogy}</div>
                    </div>
                </div>
            `;
            container.appendChild(card);
        });

        if (canUseGsapMotion()) {
            gsap.from(".k-card", {
                opacity: 0,
                y: 15,
                duration: 0.5,
                stagger: 0.08,
                ease: "power2.out"
            });
        }
    } catch (e) {
        container.innerHTML = `<div class="lead-text" style="color: var(--accent-primary);">无法加载模型库数据，请确保后端服务正常。</div>`;
    }
}

function renderNicheFilters(data) {
    const filterContainer = document.getElementById("k-niche-filters");
    filterContainer.innerHTML = `<button class="filter-tag active" data-niche="all">全部赛道</button>`;

    const niches = new Set();
    data.forEach(item => {
        if (item.niche) {
            item.niche.split(/[/,，\s]+/).forEach(n => {
                const cleanN = n.trim();
                if (cleanN) niches.add(cleanN);
            });
        }
    });

    niches.forEach(niche => {
        const btn = document.createElement("button");
        btn.className = "filter-tag";
        btn.setAttribute("data-niche", niche);
        btn.innerText = niche;
        btn.addEventListener("click", (e) => {
            document.querySelectorAll(".filter-tag").forEach(b => b.classList.remove("active"));
            e.target.classList.add("active");
            loadKnowledgeBaseData(niche);
        });
        filterContainer.appendChild(btn);
    });

    filterContainer.querySelector('[data-niche="all"]').addEventListener("click", (e) => {
        document.querySelectorAll(".filter-tag").forEach(b => b.classList.remove("active"));
        e.target.classList.add("active");
        loadKnowledgeBaseData("all");
    });
}

// 9. 对标博主管理与子页签切换
function switchBloggerSubTab(tab) {
    bloggerSubTab = tab;
    const subtabList = document.getElementById("subtab-bloggers-list");
    const subtabTimeline = document.getElementById("subtab-notes-timeline");
    const subtabInbox = document.getElementById("subtab-inbox-clips");
    const listView = document.getElementById("blogger-list-view");
    const timelineView = document.getElementById("blogger-timeline-view");
    const inboxView = document.getElementById("blogger-inbox-view");

    [subtabList, subtabTimeline, subtabInbox].forEach((el) => el && el.classList.remove("active"));
    [listView, timelineView, inboxView].forEach((el) => el && el.classList.remove("active-subview"));

    if (tab === "list") {
        if (subtabList) subtabList.classList.add("active");
        if (listView) listView.classList.add("active-subview");
        loadBloggersList();
    } else if (tab === "inbox") {
        if (subtabInbox) subtabInbox.classList.add("active");
        if (inboxView) inboxView.classList.add("active-subview");
        if (window.InboxClips && typeof window.InboxClips.load === "function") {
            window.InboxClips.load();
        }
    } else {
        if (subtabTimeline) subtabTimeline.classList.add("active");
        if (timelineView) timelineView.classList.add("active-subview");
        loadAllWorksTimeline();
    }
}

function switchBloggerLayout(mode) {
    bloggerLayoutMode = mode;
    const tableContainer = document.getElementById("blogger-table-container");
    const gridContainer = document.getElementById("blogger-grid-container");

    if (mode === "table") {
        gridContainer.classList.remove("active-layout");
        tableContainer.classList.add("active-layout");
    } else {
        tableContainer.classList.remove("active-layout");
        gridContainer.classList.add("active-layout");
    }
}

function showBloggerSubview(view) {
    const headerSec = document.getElementById("blogger-header-section");
    if (view === "list") {
        activeBloggerName = null;
        document.getElementById("blogger-detail-view").classList.remove("active-subview");
        if (headerSec) headerSec.style.display = "block";
        switchBloggerSubTab(bloggerSubTab);
    } else {
        document.getElementById("blogger-list-view").classList.remove("active-subview");
        document.getElementById("blogger-timeline-view").classList.remove("active-subview");
        document.getElementById("blogger-detail-view").classList.add("active-subview");
        if (headerSec) headerSec.style.display = "none";
    }
}

function toggleAddBloggerForm() {
    const container = document.getElementById("add-blogger-form-container");
    if (!container) return;

    if (container.style.display === "none") {
        container.style.display = "block";
        if (canUseGsapMotion()) {
            gsap.fromTo(container, { opacity: 0, y: -10 }, { opacity: 1, y: 0, duration: 0.3, ease: "power2.out" });
        } else {
            container.style.opacity = "1";
            container.style.transform = "";
        }
    } else {
        if (canUseGsapMotion()) {
            gsap.to(container, {
                opacity: 0,
                y: -10,
                duration: 0.2,
                ease: "power2.in",
                onComplete: () => {
                    container.style.display = "none";
                }
            });
        } else {
            container.style.display = "none";
            container.style.opacity = "";
            container.style.transform = "";
        }
    }
}

let _bijiAccountsPayload = {
    accounts: [],
    recommended_account_id: "",
    recommended_status: "",
    recommended_reason: "",
    pending_upload_count: 0,
};

function _renderBijiQuotaHint(selectedVal) {
    const hintEl = document.getElementById("add-form-biji-quota-hint");
    if (!hintEl) return;
    const val = (selectedVal || "auto").trim();
    const accounts = _bijiAccountsPayload.accounts || [];

    if (val === "new") {
        hintEl.style.color = "var(--ink-secondary)";
        hintEl.innerHTML = "将新建得到浏览器账号；若暂未登录/配凭证，录入后需在「远程桌面」扫码或配 <code>refresh_token</code>。";
        return;
    }

    if (val === "auto" || !val) {
        const recId = _bijiAccountsPayload.recommended_account_id;
        if (recId) {
            const recAcc = accounts.find(a => a.account_id === recId);
            const name = recAcc ? (recAcc.alias_name || recAcc.account_id) : recId;
            const used = recAcc ? Number(recAcc.used_count || 0) : 0;
            const max = recAcc ? Number(recAcc.max_bloggers || 30) : 30;
            const rem = Math.max(0, max - used);
            hintEl.style.color = "var(--ink-secondary)";
            hintEl.innerHTML = `按顺序填满：本次将优先分配至 <strong>${name}</strong>（当前 ${used}/${max}，还剩 ${rem} 席），满 30 后自动切下一号。`;
        } else {
            const reason = _bijiAccountsPayload.recommended_reason || "当前所有得到账号已满 30/30 或未就绪";
            hintEl.style.color = "var(--accent-primary)";
            hintEl.innerHTML = `⚠️ ${reason}；若仍要录入，将先存入本地并标记「<strong>待上传得到</strong>」。`;
        }
        return;
    }

    const acc = accounts.find(a => a.account_id === val);
    if (!acc) {
        hintEl.textContent = "";
        return;
    }
    const used = Number(acc.used_count || 0);
    const max = Number(acc.max_bloggers || 30);
    if (acc.is_full) {
        hintEl.style.color = "var(--accent-primary)";
        hintEl.innerHTML = `⚠️ 该账号已满（${used}/${max}），提交后将先存入本地标记「<strong>待上传得到</strong>」，建议改选「⚡ 自动按顺序分配」或新增账号。`;
    } else {
        hintEl.style.color = "var(--ink-secondary)";
        hintEl.innerHTML = `当前已用 ${used}/${max} 席，还剩 ${Math.max(0, max - used)} 席。`;
    }
}

function _escHtmlBiji(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function renderBijiQuotaBar(payload) {
    const bar = document.getElementById("biji-accounts-quota-bar");
    if (!bar) return;
    const accounts = (payload && Array.isArray(payload.accounts)) ? payload.accounts : [];
    if (!accounts.length) {
        bar.innerHTML = `<span class="biji-quota-label">得到配额：</span><span class="biji-quota-pill is-unready">暂无得到账号</span><button type="button" class="btn-text biji-quota-manage-btn" onclick="switchTab('novnc')">⚙ 新增/配凭证</button>`;
        return;
    }

    const pills = accounts.map(acc => {
        const alias = acc.alias_name || acc.nickname || acc.account_id;
        const used = Number(acc.used_count ?? acc.local_count ?? 0);
        const max = Number(acc.max_bloggers ?? 30);
        const rem = Math.max(0, max - used);
        const localCnt = Number(acc.local_count ?? 0);
        const remoteCnt = Number(acc.remote_follow_count ?? 0);
        const cls = acc.is_full ? "is-full" : (!acc.is_ready ? "is-unready" : "");
        const stateText = acc.is_full ? "已满" : (!acc.is_ready ? "待配凭证" : `剩${rem}席`);
        const tip = `账号ID: ${acc.account_id} | 本地绑定 ${localCnt} | 云端校准 ${remoteCnt} | 上限 ${max}`;
        return `<span class="biji-quota-pill ${cls}" title="${_escHtmlBiji(tip)}">${_escHtmlBiji(alias)} ${used}/${max}（${stateText}）</span>`;
    }).join("");

    bar.innerHTML = `<span class="biji-quota-label">得到账号配额：</span>${pills}<button type="button" class="btn-text biji-quota-manage-btn" onclick="switchTab('novnc')">⚙ 管理/新增得到号</button>`;
}

async function loadBijiAccountsList() {
    const accountSelect = document.getElementById("add-form-biji-account");
    try {
        const res = await fetch(`${API_BASE}/api/biji/accounts?t=${Date.now()}`);
        const json = await res.json();
        if (json.status === "success" && json.accounts) {
            _bijiAccountsPayload = json;
            renderBijiQuotaBar(json);
            if (!accountSelect) return;

            const prevVal = accountSelect.value || "auto";
            const accountOpts = json.accounts.map(acc => {
                const used = Number(acc.used_count ?? acc.local_count ?? 0);
                const max = Number(acc.max_bloggers ?? 30);
                const rem = Math.max(0, max - used);
                const quotaText = acc.is_full ? `${used}/${max}·已满` : `${used}/${max}·剩${rem}席`;
                const readyLabel = acc.has_credentials ? "协议就绪" : (acc.status === "LOGGED_IN" ? "已就绪" : "待配凭证");
                return `<option value="${acc.account_id}">${_escHtmlBiji(acc.alias_name || acc.account_id)} [${quotaText} · ${readyLabel}]</option>`;
            }).join("");

            accountSelect.innerHTML =
                `<option value="auto">⚡ 自动按顺序分配未满账号（推荐）</option>` +
                accountOpts +
                `<option value="new">➕ 新增得到账号...</option>`;

            const hasPrev = Array.from(accountSelect.options).some(o => o.value === prevVal);
            accountSelect.value = hasPrev ? prevVal : "auto";
            _renderBijiQuotaHint(accountSelect.value);
            loadBijiTopicsForAccount(accountSelect.value);
        }
    } catch (e) {
        console.error("加载得到账号列表失败:", e);
    }
}

async function loadBijiTopicsForAccount(accountId) {
    const topicSelect = document.getElementById("add-form-biji-topic");
    const newTopicBox = document.getElementById("new-topic-input-box");
    if (!topicSelect) return;
    if (newTopicBox) newTopicBox.style.display = "none";

    if (accountId === "new") {
        topicSelect.innerHTML =
            `<option value="">暂不自动添加至得到</option>` +
            `<option value="new_default">➕ 自动新建「默认知识库」</option>` +
            `<option value="new">➕ 新建自定义得到知识库...</option>`;
        return;
    }
    try {
        const targetAcc = accountId || "auto";
        const res = await fetch(`${API_BASE}/api/biji/topics/${encodeURIComponent(targetAcc)}?t=${Date.now()}`);
        const json = await res.json();
        if (json.status === "success" && Array.isArray(json.topics)) {
            const topicOpts = json.topics.map(t => {
                const suffix = t.pending_create ? "待新号建同名库" : t.alias;
                return `<option value="${t.alias}">${t.name} (${suffix})</option>`;
            }).join("");
            const fallbackCreate = json.topics.length === 0
                ? `<option value="new_default">➕ 自动新建「默认知识库」</option>`
                : "";
            topicSelect.innerHTML =
                `<option value="">暂不自动添加至得到</option>` +
                topicOpts +
                fallbackCreate +
                `<option value="new">➕ 新建自定义得到知识库...</option>`;
            if (json.topics.length > 0) {
                topicSelect.value = json.topics[0].alias;
            } else {
                topicSelect.value = "new_default";
            }
        }
    } catch (e) {
        console.error("加载得到知识库列表失败:", e);
    }
}

async function uploadPendingBloggersToBiji(bloggerIds = null) {
    try {
        const payload = {
            blogger_ids: Array.isArray(bloggerIds) && bloggerIds.length ? bloggerIds : null,
            biji_account_id: "auto",
            topic_name: "",
        };
        const res = await fetch(`${API_BASE}/api/bloggers/biji/upload-pending`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const json = await res.json();
        if (!res.ok) {
            showToast(json.detail || "当前没有可用的未满得到账号，请先新增并配好新账号凭证。", "error");
            return;
        }
        showToast(`📤 ${json.message || "已启动补传任务"}，可在任务日志查看进度`, "success");
        if (json.task_id) {
            switchTab("logs");
            setTimeout(() => {
                if (typeof loadLogsPageData === "function") {
                    loadLogsPageData(json.task_id);
                }
            }, 400);
        } else {
            loadBloggersList();
            loadBijiAccountsList();
        }
    } catch (err) {
        showToast(`补传请求失败: ${err.message}`, "error");
    }
}

async function handleAddBloggerSubmit(e) {
    e.preventDefault();
    const nameInput = document.getElementById("add-form-name");
    const urlInput = document.getElementById("add-form-url");
    const platformSelect = document.getElementById("add-form-platform");
    const bijiAccountSelect = document.getElementById("add-form-biji-account");
    const newAccountInput = document.getElementById("add-form-new-account-alias");
    const bijiTopicSelect = document.getElementById("add-form-biji-topic");
    const newTopicInput = document.getElementById("add-form-new-topic-name");

    if (!nameInput) return;

    let selectedAccountId = bijiAccountSelect ? bijiAccountSelect.value : "auto";
    let selectedTopicAlias = bijiTopicSelect ? bijiTopicSelect.value : "";
    let selectedTopicName = "";

    // 1. 新增得到账号
    if (selectedAccountId === "new") {
        const aliasVal = newAccountInput ? newAccountInput.value.trim() : "";
        try {
            showToast("正在创建新得到浏览器账号...", "info");
            const accRes = await fetch(`${API_BASE}/api/biji/accounts`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ alias_name: aliasVal })
            });
            const accJson = await accRes.json();
            if (accJson.status === "success") {
                selectedAccountId = accJson.account.account_id;
                showToast(`✓ 已成功创建账号凭据: ${accJson.account.alias_name}`, "success");
            }
        } catch (err) {
            alert(`创建得到账号失败: ${err.message}`);
            return;
        }
    }

    // 2. 如果选择了新建得到知识库
    if (selectedTopicAlias === "new_default") {
        selectedTopicAlias = "new";
        selectedTopicName = "默认知识库";
    } else if (selectedTopicAlias === "new") {
        selectedTopicName = newTopicInput ? newTopicInput.value.trim() : "";
        if (!selectedTopicName) {
            alert("请输入新知识库的名称！");
            return;
        }
    }

    const payload = {
        name: nameInput ? nameInput.value.trim() : "",
        home_url: urlInput ? urlInput.value.trim() : "",
        platform: platformSelect ? platformSelect.value : "douyin",
        biji_account_id: selectedAccountId || "auto",
        biji_topic_alias: selectedTopicAlias,
        biji_topic_name: selectedTopicName
    };

    try {
        const res = await fetch(`${API_BASE}/api/bloggers`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });

        if (res.ok) {
            const jsonRes = await res.json();
            const displayName = (jsonRes.data && jsonRes.data.name) || payload.name || "新博主";
            document.getElementById("add-blogger-form").reset();
            document.getElementById("add-blogger-form-container").style.display = "none";
            fetchDashboardStats();
            loadBloggersList();
            loadBijiAccountsList();

            if (jsonRes.biji_sync_status === "pending_upload") {
                showToast(
                    `⏸️ 博主「${displayName}」已存入本地并标记为【待上传得到】：${jsonRes.pending_reason || "得到账号已满 30 个，请新增账号后点一键补传"}`,
                    "warning"
                );
            } else if (jsonRes.task_id) {
                const accInfo = jsonRes.assigned_biji_account ? `（分配至 ${jsonRes.assigned_biji_account}）` : "";
                showToast(`🎉 博主“${displayName}”已保存${accInfo}！正在跳转至【任务日志】实时推流...`, "success");
                switchTab("logs");
                setTimeout(() => {
                    if (typeof loadLogsPageData === "function") {
                        loadLogsPageData(jsonRes.task_id);
                    }
                }, 500);
            } else {
                showToast(`✅ 博主“${displayName}”已保存至本地监控池`, "success");
            }
        } else {
            const err = await res.json();
            alert(`录入失败: ${err.detail || "错误"}`);
        }
    } catch (e) {
        alert("接口调用失败，请确认后端运行状态。");
    }
}

async function loadBloggersList() {
    if (typeof loadBijiAccountsList === "function") {
        loadBijiAccountsList();
    }
    const tableBody = document.querySelector("#table-bloggers-management tbody");
    const gridContainer = document.getElementById("blogger-grid-container");

    tableBody.innerHTML = `<tr><td colspan="10" class="lead-text">加载对标账号中...</td></tr>`;
    gridContainer.innerHTML = `<div class="lead-text">加载对标账号中...</div>`;

    try {
        // 使用时间戳参数进行防浏览器缓存处理，保证删除/修改后立即可见
        const res = await fetch(`${API_BASE}/api/bloggers?t=${Date.now()}`);
        const data = await res.json();

        if (data.length === 0) {
            const emptyHtml = `<tr><td colspan="10" style="font-style: italic;" class="lead-text">暂无对标账号，点击上方“录入监控博主”进行添加。</td></tr>`;
            tableBody.innerHTML = emptyHtml;
            gridContainer.innerHTML = `<div class="lead-text" style="font-style: italic;">暂无对标账号。</div>`;
            const pendingBtn = document.getElementById("btn-upload-pending-biji");
            if (pendingBtn) pendingBtn.style.display = "none";
            return;
        }

        const pendingCount = data.filter(
            b => (b.biji_sync_status === "pending_upload" || b.biji_sync_status === "failed") && b.home_url
        ).length;
        const pendingBtn = document.getElementById("btn-upload-pending-biji");
        if (pendingBtn) {
            if (pendingCount > 0) {
                pendingBtn.style.display = "inline-block";
                pendingBtn.textContent = `📤 补传待上传博主 (${pendingCount})`;
            } else {
                pendingBtn.style.display = "none";
            }
        }

        // 1. 渲染表格管理视图
        tableBody.innerHTML = "";
        data.forEach(b => {
            const tr = document.createElement("tr");
            tr.style.cursor = "pointer";
            const urlVal = b.home_url || "";

            // 处理最新视频数据
            const latestTitle = b.latest_note_title ? b.latest_note_title.substring(0, 20) + "..." : "待更新/无数据";
            const latestTime = b.latest_note_time ? b.latest_note_time.substring(5, 16) : "—";

            // 主营定位标签
            const catVal = b.category || "待诊断";
            const categoryBadge = `<span class="editable-field" data-id="${b.id}" data-field="category" title="双击可直接修改主营定位领域" style="cursor: pointer; border-bottom: 1px dashed var(--ink-secondary); font-size: 0.95rem; font-family: var(--font-sans); display: inline-block; padding-bottom: 2px;">${catVal}</span>`;

            // 是否有深度蒸馏报告判断
            const hasDistilled = b.total_notes > 0;
            // 允许所有博主都可以点击进入详情页，对于未同步博主也提供详情按钮以方便同步
            const distillActionHtml = `<button class="btn-text" style="color: var(--accent-primary)" onclick="loadBloggerDetail('${b.name}')">蒸馏拆解</button>`;

            // 语音转录开关按钮（默认 0 = 等得到同步，可手动切为 1 = 自动转录）
            const isTranscribe = b.is_transcribe === 1;
            const transcribeBtnHtml = `<button class="btn-text" title="点击切换：等得到（默认，省算力） / 自动转录（新视频不等得到直接转）" style="color: ${isTranscribe ? 'var(--accent-primary)' : 'var(--ink-secondary)'}; border: 1px solid ${isTranscribe ? 'var(--accent-primary)' : 'var(--ink-tertiary)'}; padding: 0.15rem 0.45rem; font-size: 0.78rem; background: transparent; cursor: pointer; border-radius: 2px;" onclick="toggleBloggerTranscribe(${b.id}, ${isTranscribe ? 1 : 0})">${isTranscribe ? '自动转录' : '等得到'}</button>`;

            // 平台属性 Badge 标签
            const platformBadge = `<span class="editable-field" data-id="${b.id}" data-field="platform" title="双击可快速修改平台" style="cursor: pointer; font-size: 0.75rem; border: 1px solid var(--ink-tertiary); padding: 0.1rem 0.35rem; border-radius: 2px; color: var(--ink-secondary); font-family: var(--font-sans); display: inline-block; vertical-align: middle;">${b.platform === 'bilibili' ? 'B站' :
                b.platform === 'xiaohongshu' ? '小红书' :
                    b.platform === 'wechat_channels' ? '视频号' : '抖音'
                }</span>`;

            // 仅保留删除操作按钮，改名改为双击文字
            const deleteHtml = `<button class="btn-text" style="color: var(--accent-primary); margin-left: 0.75rem;" onclick="deleteBloggerConfirm(${b.id}, '${b.name}')">删除</button>`;
            const actionsHtml = `<div style="display: flex; align-items: center; justify-content: flex-start;">${distillActionHtml}${deleteHtml}</div>`;

            // 监控主页链接 Badge
            const urlBadge = urlVal
                ? `<span class="editable-field home-url-link" data-id="${b.id}" data-field="home_url" data-url="${urlVal}" title="单击在新标签页打开，双击编辑链接" style="cursor: pointer; border-bottom: 1px dashed var(--accent-primary); color: var(--accent-primary); font-family: var(--font-sans); font-size: 0.88rem; font-weight: 500; display: inline-block; padding-bottom: 2px;">主页链接 ↗</span>`
                : `<span class="editable-field home-url-link" data-id="${b.id}" data-field="home_url" data-url="" title="双击配置个人主页链接" style="cursor: pointer; border-bottom: 1px dashed var(--ink-tertiary); color: var(--ink-tertiary); font-family: var(--font-sans); font-size: 0.85rem; display: inline-block; padding-bottom: 2px;">未配置 (双击设置)</span>`;

            // 得到账号 & 上传状态 Badge
            const syncStatus = b.biji_sync_status || "";
            const syncErr = (b.biji_sync_error || "").replace(/"/g, "&quot;");
            let bijiAccountBadge = "";
            if (syncStatus === "pending_upload") {
                bijiAccountBadge = `
                    <div style="display: inline-flex; align-items: center; gap: 0.3rem;">
                        <span title="${syncErr || '等待新增/解锁得到账号后上传'}" style="font-size: 0.76rem; border: 1px dashed var(--accent-primary); background: var(--accent-light); padding: 0.15rem 0.45rem; color: var(--accent-primary); font-weight: 600;">⏳ 待上传得到</span>
                        ${urlVal ? `<button type="button" class="btn-text" style="font-size: 0.72rem; padding: 0.12rem 0.38rem; border: 1px solid var(--accent-primary); color: var(--accent-primary);" onclick="event.stopPropagation(); uploadPendingBloggersToBiji([${b.id}])">补传</button>` : ""}
                    </div>`;
            } else if (syncStatus === "failed") {
                bijiAccountBadge = `
                    <div style="display: inline-flex; align-items: center; gap: 0.3rem;">
                        <span title="${syncErr || '上传得到失败'}" style="font-size: 0.76rem; border: 1px solid #c94f3b; padding: 0.15rem 0.45rem; color: #c94f3b; font-weight: 600;">❌ 上传失败</span>
                        ${urlVal ? `<button type="button" class="btn-text" style="font-size: 0.72rem; padding: 0.12rem 0.38rem; border: 1px solid var(--ink-primary);" onclick="event.stopPropagation(); uploadPendingBloggersToBiji([${b.id}])">重试</button>` : ""}
                    </div>`;
            } else if (syncStatus === "skipped" || (!b.biji_account && !b.biji_url)) {
                bijiAccountBadge = `
                    <div style="display: inline-flex; align-items: center; gap: 0.3rem;">
                        <span style="font-size: 0.76rem; border: 1px dashed var(--border-primary); padding: 0.15rem 0.45rem; color: var(--ink-tertiary);">仅本地监控</span>
                        ${urlVal ? `<button type="button" class="btn-text" style="font-size: 0.72rem; padding: 0.12rem 0.38rem; border: 1px solid var(--border-primary);" onclick="event.stopPropagation(); uploadPendingBloggersToBiji([${b.id}])">上传</button>` : ""}
                    </div>`;
            } else {
                const accNameDisp = b.biji_account_name || b.biji_account || "得到账号_01";
                const rawAccId = b.biji_account || "account_01";
                const syncingTag = syncStatus === "syncing" ? " ⏳" : "";
                bijiAccountBadge = `<span title="账号凭据 ID: ${rawAccId}" style="font-size: 0.78rem; border: 1px solid var(--border-primary); background: var(--bg-tertiary); padding: 0.15rem 0.5rem; color: var(--ink-primary); font-weight: 500; font-family: var(--font-sans); display: inline-block;">${accNameDisp}${syncingTag}</span>`;
            }

            // 得到知识库 & biji_url Badge
            const topicNameStr = b.biji_topic_name || b.biji_topic_alias || "默认知识库";
            const bijiUrlBadge = b.biji_url
                ? `<div style="display: flex; flex-direction: column; gap: 3px;">
                    <span style="font-size: 0.85rem; font-weight: 500; color: var(--ink-primary);">${topicNameStr}</span>
                    <span class="editable-field biji-url-link" data-id="${b.id}" data-field="biji_url" data-url="${b.biji_url}" title="单击打开得到页面，双击编辑 BIJI_URL 链接" style="cursor: pointer; border-bottom: 1px dashed var(--accent-primary); color: var(--accent-primary); font-size: 0.78rem; display: inline-block;">✅ 得到链接 ↗</span>
                   </div>`
                : `<div style="display: flex; flex-direction: column; gap: 3px;">
                    <span style="font-size: 0.85rem; color: var(--ink-secondary);">${topicNameStr}</span>
                    <span class="editable-field biji-url-link" data-id="${b.id}" data-field="biji_url" data-url="" title="双击手动配置得到 BIJI_URL 链接" style="cursor: pointer; border-bottom: 1px dashed var(--ink-tertiary); color: var(--ink-tertiary); font-size: 0.78rem; display: inline-block;">⚠️ 未保存 (双击设置)</span>
                   </div>`;

            tr.innerHTML = `
                <td style="white-space: nowrap; vertical-align: middle;">
                    <span class="editable-field" data-id="${b.id}" data-field="name" title="双击可直接修改博主名称" style="cursor: pointer; border-bottom: 1px dashed var(--ink-secondary); font-size: 1.05rem; font-family: var(--font-serif); font-weight: 600; display: inline-block; padding-bottom: 2px; vertical-align: middle;">${b.name}</span>
                </td>
                <td style="white-space: nowrap; vertical-align: middle; text-align: center;">
                    ${platformBadge}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; max-width: 180px; overflow: hidden; text-overflow: ellipsis;">
                    ${categoryBadge}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; max-width: 280px; overflow: hidden; text-overflow: ellipsis;">
                    ${urlBadge}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; text-align: center;">
                    ${bijiAccountBadge}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; max-width: 200px;">
                    ${bijiUrlBadge}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; text-align: center;">
                    ${transcribeBtnHtml}
                </td>
                <td style="white-space: nowrap; vertical-align: middle; font-family: var(--font-serif); color: var(--accent-primary); font-weight: 500;">
                    ${hasDistilled ? b.avg_likes.toLocaleString() : '待同步/0'}
                </td>
                <td style="white-space: nowrap; vertical-align: middle;">
                    <span style="font-size: 0.85rem; color: var(--ink-secondary)">
                        ${hasDistilled ? `${b.avg_collects.toLocaleString()} / ${b.avg_comments.toLocaleString()}` : '待同步/0'}
                    </span>
                </td>
                <td style="font-size: 0.9rem; font-style: italic; color: var(--ink-secondary); max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: middle;">
                    ${latestTitle}
                </td>
                <td style="font-size: 0.85rem; color: var(--ink-tertiary); white-space: nowrap; vertical-align: middle;">${latestTime}</td>
                <td style="white-space: nowrap; vertical-align: middle;">
                    ${actionsHtml}
                </td>
            `;

            // 单击整行（避开编辑状态、按钮）即可直接进入深度蒸馏页面
            tr.addEventListener("click", (e) => {
                if (e.target.closest("button") || e.target.closest("input") || e.target.closest(".editable-field")) {
                    return;
                }
                loadBloggerDetail(b.name);
            });

            tableBody.appendChild(tr);
        });

        // 绑定双击编辑与单双击事件区分处理
        tableBody.querySelectorAll(".editable-field").forEach(el => {
            let clickTimer = null;
            const field = el.getAttribute("data-field");

            if (field === "home_url" || field === "biji_url") {
                el.addEventListener("click", (e) => {
                    e.stopPropagation();
                    const url = el.getAttribute("data-url");
                    if (!url || el.classList.contains("editing")) return;

                    if (clickTimer) clearTimeout(clickTimer);
                    clickTimer = setTimeout(() => {
                        window.open(url, "_blank");
                    }, 250);
                });

                el.addEventListener("dblclick", (e) => {
                    e.stopPropagation();
                    if (clickTimer) {
                        clearTimeout(clickTimer);
                        clickTimer = null;
                    }
                    startInlineEdit(e.currentTarget);
                });
            } else {
                el.addEventListener("dblclick", (e) => {
                    startInlineEdit(e.currentTarget);
                });
            }
        });

        // 2. 渲染网格卡片视图
        gridContainer.innerHTML = "";
        data.forEach(b => {
            const card = document.createElement("div");
            card.className = "blogger-item-card";
            const hasDistilled = b.total_notes > 0;
            card.innerHTML = `
                <h3 class="blogger-item-name">${b.name}</h3>
                <div class="blogger-item-stat-row">
                    <span>总采集笔记数</span>
                    <span class="blogger-item-stat-val">${hasDistilled ? `${b.total_notes} 条` : '0'}</span>
                </div>
                <div class="blogger-item-stat-row">
                    <span>均赞表现</span>
                    <span class="blogger-item-stat-val" style="color: var(--accent-primary); font-family: var(--font-serif); font-size: 1.1rem;">
                        ${hasDistilled ? b.avg_likes.toLocaleString() : '0'}
                    </span>
                </div>
            `;
            card.addEventListener("click", () => {
                loadBloggerDetail(b.name);
            });
            if (!hasDistilled) {
                card.style.opacity = "0.8";
                card.style.cursor = "pointer";
            }
            gridContainer.appendChild(card);
        });

        switchBloggerLayout(bloggerLayoutMode);

        if (canUseGsapMotion()) {
            if (bloggerLayoutMode === "table") {
                gsap.from("#table-bloggers-management tbody tr", {
                    opacity: 0,
                    x: -10,
                    duration: 0.4,
                    stagger: 0.05,
                    ease: "power2.out"
                });
            } else {
                gsap.from(".blogger-item-card", {
                    opacity: 0,
                    y: 15,
                    duration: 0.4,
                    stagger: 0.08,
                    ease: "power2.out"
                });
            }
        }
    } catch (e) {
        tableBody.innerHTML = `<tr><td colspan="9" style="color: var(--accent-primary)">数据加载失败</td></tr>`;
        gridContainer.innerHTML = `<div class="lead-text" style="color: var(--accent-primary)">无法加载博主列表。</div>`;
    }
}

// 双击编辑内联元素实现函数
function startInlineEdit(el) {
    if (el.classList.contains("editing")) return;
    el.classList.add("editing");

    const bloggerId = el.getAttribute("data-id");
    const field = el.getAttribute("data-field");
    let originalValue = el.innerText;
    if (field === "home_url" || field === "biji_url") {
        originalValue = el.getAttribute("data-url") || "";
    } else if (originalValue === "未配置 (双击设置)" || originalValue === "双击配置个人主页链接..." || originalValue === "⚠️ 未保存 (双击设置)") {
        originalValue = "";
    }

    let input;
    if (field === "platform") {
        input = document.createElement("select");
        const optionsData = [
            { value: "douyin", text: "抖音" },
            { value: "bilibili", text: "B站" },
            { value: "xiaohongshu", text: "小红书" },
            { value: "wechat_channels", text: "视频号" }
        ];
        optionsData.forEach(opt => {
            const option = document.createElement("option");
            option.value = opt.value;
            option.textContent = opt.text;
            if (originalValue === opt.text || originalValue === opt.value) {
                option.selected = true;
            }
            input.appendChild(option);
        });
    } else {
        input = document.createElement("input");
        input.type = "text";
        input.value = originalValue;
    }

    input.style.width = "100%";
    input.style.fontFamily = (field === "home_url" || field === "biji_url") ? "var(--font-mono)" : "var(--font-sans)";
    input.style.fontSize = el.style.fontSize;
    input.style.fontWeight = el.style.fontWeight;
    input.style.border = "1px solid var(--accent-primary)";
    input.style.background = "var(--bg-secondary)";
    input.style.color = "var(--ink-primary)";
    input.style.padding = "0.2rem 0.4rem";
    input.style.boxSizing = "border-box";

    el.innerHTML = "";
    el.appendChild(input);
    input.focus();
    if (input.select) {
        input.select();
    }

    let finished = false;

    const finishEdit = async (save) => {
        if (finished) return;
        finished = true;

        const newValue = input.value.trim();
        let hasChanged = newValue !== originalValue;
        if (field === "platform") {
            const textMap = { "抖音": "douyin", "B站": "bilibili", "小红书": "xiaohongshu", "视频号": "wechat_channels" };
            const origValNormalized = textMap[originalValue] || originalValue;
            hasChanged = newValue !== origValNormalized;
        }

        if (save && hasChanged) {
            el.innerText = "保存中...";
            try {
                let url;
                let payload;
                if (field === "home_url") {
                    url = `${API_BASE}/api/bloggers/${bloggerId}/home_url`;
                    payload = { home_url: newValue };
                } else if (field === "biji_url") {
                    url = `${API_BASE}/api/bloggers/${bloggerId}/biji_url`;
                    payload = { biji_url: newValue };
                } else if (field === "category") {
                    url = `${API_BASE}/api/bloggers/${bloggerId}/category`;
                    payload = { category: newValue };
                } else if (field === "platform") {
                    url = `${API_BASE}/api/bloggers/${bloggerId}/platform`;
                    payload = { platform: newValue };
                } else {
                    url = `${API_BASE}/api/bloggers/${bloggerId}/name`;
                    payload = { name: newValue };
                }

                const res = await fetch(url, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });

                if (res.ok) {
                    showToast("保存成功", "success");
                    loadBloggersList();
                    if (field === "name") {
                        fetchDashboardStats();
                    }
                    if (field === "category") {
                        loadNichesExploration();
                    }
                } else {
                    const err = await res.json();
                    showToast(`修改失败: ${err.detail || "冲突或错误"}`, "error");
                    resetElState();
                }
            } catch (err) {
                showToast("网络请求失败", "error");
                resetElState();
            }
        } else {
            resetElState();
        }

        function resetElState() {
            if (field === "home_url") {
                const urlVal = originalValue;
                el.innerHTML = urlVal ? "主页链接 ↗" : "未配置 (双击设置)";
                el.setAttribute("data-url", urlVal);
                el.style.color = urlVal ? "var(--accent-primary)" : "var(--ink-tertiary)";
                el.style.borderBottomColor = urlVal ? "var(--accent-primary)" : "var(--ink-tertiary)";
            } else {
                el.innerText = originalValue || "";
            }
            el.classList.remove("editing");
        }
    };

    input.addEventListener("blur", () => {
        finishEdit(true);
    });

    input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            finishEdit(true);
        } else if (e.key === "Escape") {
            finishEdit(false);
        }
    });
}

// 渲染全局最新作品时间流总览
async function loadAllWorksTimeline() {
    const tbody = document.querySelector("#table-timeline-notes tbody");
    tbody.innerHTML = `<tr><td colspan="8" class="lead-text">查询全部作品时间流中...</td></tr>`;

    try {
        const res = await fetch(`${API_BASE}/api/notes/all?limit=50`);
        const data = await res.json();

        if (data.length === 0) {
            tbody.innerHTML = `<tr><td colspan="8" style="font-style: italic;" class="lead-text">暂无作品数据。请先录入账号并完成爬虫采集入库。</td></tr>`;
            return;
        }

        tbody.innerHTML = "";
        data.forEach(note => {
            const tr = document.createElement("tr");
            tr.setAttribute("id", `timeline-row-${note.id}`);
            const pubTime = note.published_at ? note.published_at.substring(5, 16) : "—";
            const hasSum = Boolean((note.summary || note.cleaned_summary || "").trim());
            const sumBadge = hasSum ? `<div class="note-title-badges"><span class="note-meta-badge">AI 摘要</span></div>` : "";

            tr.innerHTML = `
                <td><span style="font-size: 0.85rem; color: var(--ink-secondary); font-weight: 500;">${pubTime}</span></td>
                <td><strong style="color: var(--ink-primary);">${note.blogger_name}</strong></td>
                <td>
                    <div style="font-weight: 500; font-family: var(--font-serif);">${note.title}</div>
                    ${sumBadge}
                </td>
                <td><span style="font-size: 0.8rem; background-color: var(--bg-secondary); padding: 0.15rem 0.4rem;">${note.type === 'video' ? '视频' : '图文'}</span></td>
                <td style="color: var(--accent-primary); font-family: var(--font-serif);">${note.likes.toLocaleString()}</td>
                <td>${note.collects.toLocaleString()}</td>
                <td>${note.comments.toLocaleString()}</td>
                <td>
                    <button class="btn-text" style="color: var(--accent-primary); font-weight: 600;" onclick="toggleCommentsDrawer('${note.id}', 'timeline')">展开详情</button>
                </td>
            `;
            tbody.appendChild(tr);

            // 折叠内容与评论行
            const commentTr = document.createElement("tr");
            commentTr.className = "row-comments-drawer";
            commentTr.setAttribute("id", `comments-drawer-timeline-${note.id}`);
            commentTr.innerHTML = `
                <td colspan="8">
                    ${typeof renderNoteDrawerInnerHtml === "function" ? renderNoteDrawerInnerHtml(note, "timeline") : ""}
                </td>
            `;
            tbody.appendChild(commentTr);
        });

        // 动画
        if (canUseGsapMotion()) {
            gsap.from("#table-timeline-notes tbody tr", {
                opacity: 0,
                x: -10,
                duration: 0.4,
                stagger: 0.04,
                ease: "power2.out"
            });
        }
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="8" style="color: var(--accent-primary)">读取作品时间流失败</td></tr>`;
    }
}

// 修改主页链接 API 对接
// 删除博主 API 对接（使用自定义模态框取代系统 confirm 弹窗）
function deleteBloggerConfirm(bloggerId, name) {
    const modal = document.getElementById("delete-modal-overlay");
    const modalBody = document.getElementById("delete-modal-body");
    const confirmBtn = document.getElementById("btn-delete-confirm");
    const cancelBtn = document.getElementById("btn-delete-cancel");

    if (!modal || !modalBody || !confirmBtn || !cancelBtn) {
        // Fallback to system confirm
        if (confirm(`警告：您确定要删除对标博主“${name}”吗？此操作会同时级联删除该博主关联的全部笔记及分析数据，且不可恢复！`)) {
            executeDelete(bloggerId);
        }
        return;
    }

    modalBody.innerHTML = `警告：您确定要删除对标博主“<strong>${name}</strong>”吗？<br/><br/>此操作会同时级联删除该博主在 SQLite 中的<b>全部作品/笔记数据、作者评论以及 AI 蒸馏分析分析结果</b>，且完全不可恢复！`;
    modal.style.display = "flex";

    // 克隆按钮清除之前的事件绑定以防累积
    const newConfirmBtn = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirmBtn, confirmBtn);

    const newCancelBtn = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancelBtn, cancelBtn);

    newCancelBtn.addEventListener("click", () => {
        modal.style.display = "none";
    });

    newConfirmBtn.addEventListener("click", async () => {
        modal.style.display = "none";
        await executeDelete(bloggerId);
    });
}

async function executeDelete(bloggerId) {
    try {
        const res = await fetch(`${API_BASE}/api/bloggers/${bloggerId}`, {
            method: "DELETE"
        });

        if (res.ok) {
            showToast("博主已成功删除！", "success");
            fetchDashboardStats();
            loadBloggersList();
        } else {
            const err = await res.json();
            showToast(`删除失败: ${err.detail || "未知错误"}`, "error");
        }
    } catch (e) {
        showToast("网络连接失败，请确认后端服务状态。", "error");
    }
}

async function toggleBloggerTranscribe(bloggerId, currentVal) {
    const newVal = currentVal === 0 ? 1 : 0;
    try {
        const res = await fetch(`${API_BASE}/api/bloggers/${bloggerId}/is_transcribe`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ is_transcribe: newVal })
        });
        if (res.ok) {
            showToast(newVal === 1 ? "已切换为「自动转录」（新视频不等得到，直接进转录队列）" : "已切换为「等得到」（默认，等待得到同步文案）", "success");
            loadBloggersList();
        } else {
            const err = await res.json();
            showToast(`操作失败: ${err.detail || "未知错误"}`, "error");
        }
    } catch (e) {
        showToast("网络连接失败，请确认后端服务状态。", "error");
    }
}
window.toggleBloggerTranscribe = toggleBloggerTranscribe;

async function triggerSingleNoteTranscribe(noteId, btnEl) {
    if (!noteId) return;
    const orig = btnEl ? btnEl.textContent : "";
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = "⏳ 入队中...";
    }
    try {
        const res = await fetch(`${API_BASE}/api/notes/${encodeURIComponent(noteId)}/transcribe`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        showToast(data.message || "已加入单条转录队列", data.skipped ? "info" : "success");
        if (btnEl) btnEl.textContent = data.skipped ? "已有逐字稿" : "⏳ 已入队";
    } catch (e) {
        showToast(`触发转录失败: ${e.message}`, "error");
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.textContent = orig || "🎙️ 单条转录";
        }
    }
}
window.triggerSingleNoteTranscribe = triggerSingleNoteTranscribe;

function _syncTranscribeProviderUI() {
    const provider = (document.getElementById("setting-transcribe-provider")?.value || "local").trim();
    const localGrp = document.getElementById("setting-whisper-local-group");
    const kaggleGrp = document.getElementById("setting-whisper-kaggle-group");
    const sfGrp = document.getElementById("setting-whisper-siliconflow-group");
    if (localGrp) localGrp.style.display = provider === "local" ? "flex" : "none";
    if (kaggleGrp) kaggleGrp.style.display = provider === "kaggle" ? "flex" : "none";
    if (sfGrp) sfGrp.style.display = provider === "siliconflow" ? "flex" : "none";
}

function _syncKaggleBatchIntervalCustomUI() {
    const sel = document.getElementById("setting-kaggle-batch-interval-min");
    const wrap = document.getElementById("setting-kaggle-batch-interval-custom-wrap");
    if (wrap) wrap.style.display = sel && sel.value === "custom" ? "flex" : "none";
}

function _bindKaggleSettingsEvents() {
    const provSel = document.getElementById("setting-transcribe-provider");
    if (provSel && provSel.dataset.bound !== "1") {
        provSel.dataset.bound = "1";
        provSel.addEventListener("change", _syncTranscribeProviderUI);
    }
    const intervalSel = document.getElementById("setting-kaggle-batch-interval-min");
    if (intervalSel && intervalSel.dataset.bound !== "1") {
        intervalSel.dataset.bound = "1";
        intervalSel.addEventListener("change", _syncKaggleBatchIntervalCustomUI);
    }
    const testBtn = document.getElementById("btn-test-kaggle");
    if (testBtn && testBtn.dataset.bound !== "1") {
        testBtn.dataset.bound = "1";
        testBtn.addEventListener("click", async () => {
            const st = document.getElementById("kaggle-test-status");
            const payload = {
                kaggle_api_token: (document.getElementById("setting-kaggle-token")?.value || "").trim(),
                kaggle_username: (document.getElementById("setting-kaggle-username")?.value || "").trim(),
                whisper_model: document.getElementById("setting-whisper-model")?.value || "medium",
            };
            testBtn.disabled = true;
            if (st) st.textContent = "正在测试 Kaggle API 连通性...";
            try {
                const res = await fetch(`${API_BASE}/api/transcribe/kaggle/test`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
                const d = data.data || {};
                const unameEl = document.getElementById("setting-kaggle-username");
                if (unameEl && !unameEl.value.trim() && d.username) unameEl.value = d.username;
                const cacheMsg = d.cache_ready ? "模型缓存已就绪 ✅" : `模型缓存状态: ${d.cache_status}（建议点「预热模型缓存」一次）`;
                if (st) st.textContent = `连接成功：@${d.username} · 延迟 ${d.latency_ms}ms · ${cacheMsg}`;
                showToast(`Kaggle 连接成功：@${d.username}`, "success");
            } catch (e) {
                if (st) st.textContent = `连接失败：${e.message}`;
                showToast(`Kaggle 连接失败：${e.message}`, "error");
            } finally {
                testBtn.disabled = false;
            }
        });
    }
    const cacheBtn = document.getElementById("btn-init-kaggle-cache");
    if (cacheBtn && cacheBtn.dataset.bound !== "1") {
        cacheBtn.dataset.bound = "1";
        cacheBtn.addEventListener("click", async () => {
            const st = document.getElementById("kaggle-test-status");
            const payload = {
                kaggle_api_token: (document.getElementById("setting-kaggle-token")?.value || "").trim(),
                kaggle_username: (document.getElementById("setting-kaggle-username")?.value || "").trim(),
                whisper_model: document.getElementById("setting-whisper-model")?.value || "medium",
            };
            cacheBtn.disabled = true;
            if (st) st.textContent = "正在 Kaggle CPU 容器构建私有模型缓存（不耗 GPU 额度，约 1~2 分钟）...";
            try {
                const res = await fetch(`${API_BASE}/api/transcribe/kaggle/init-cache`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
                const d = data.data || {};
                const msg = d.cached ? `模型缓存已存在：${d.kernel_ref}` : `缓存构建完成：${d.kernel_ref}（耗时 ${d.build_sec}s）`;
                if (st) st.textContent = msg;
                showToast(msg, "success");
            } catch (e) {
                if (st) st.textContent = `预热失败：${e.message}`;
                showToast(`预热模型缓存失败：${e.message}`, "error");
            } finally {
                cacheBtn.disabled = false;
            }
        });
    }
    const sfTestBtn = document.getElementById("btn-test-siliconflow");
    if (sfTestBtn && sfTestBtn.dataset.bound !== "1") {
        sfTestBtn.dataset.bound = "1";
        sfTestBtn.addEventListener("click", async () => {
            const st = document.getElementById("sf-test-status");
            const payload = {
                siliconflow_api_key: (document.getElementById("setting-sf-api-key")?.value || "").trim(),
                siliconflow_base_url: (document.getElementById("setting-sf-base-url")?.value || "https://api.siliconflow.cn/v1").trim(),
                siliconflow_asr_model: (document.getElementById("setting-sf-asr-model")?.value || "FunAudioLLM/SenseVoiceSmall").trim(),
            };
            sfTestBtn.disabled = true;
            if (st) st.textContent = "正在测试云端 ASR 连通性...";
            try {
                const res = await fetch(`${API_BASE}/api/transcribe/siliconflow/test`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
                const d = data.data || {};
                if (st) st.textContent = `连接成功 ✅ 模型 ${d.model} · 延迟 ${d.latency_ms}ms`;
                showToast(`云端 ASR 连接成功（${d.latency_ms}ms）`, "success");
            } catch (e) {
                if (st) st.textContent = `连接失败：${e.message}`;
                showToast(`云端 ASR 连接失败：${e.message}`, "error");
            } finally {
                sfTestBtn.disabled = false;
            }
        });
    }
}


// 加载指定博主的深度蒸馏细节
async function loadBloggerDetail(bloggerName) {
    activeBloggerName = bloggerName;
    showBloggerSubview("detail");

    // 初始化更新数量为全局设置的值
    const globalMaxVideosInput = document.getElementById("setting-max-videos");
    const detailMaxVideosInput = document.getElementById("detail-max-videos");
    if (globalMaxVideosInput && detailMaxVideosInput) {
        detailMaxVideosInput.value = globalMaxVideosInput.value || 5;
    }

    switchBloggerDetailTab("overview");

    try {
        const res = await fetch(`${API_BASE}/api/bloggers/${encodeURIComponent(bloggerName)}/distill`);
        const data = await res.json();

        renderBloggerProfileHeader(data.blogger);
        renderBloggerOverviewTab(data);
        renderBloggerWritingTab(data.distilled);
        renderBloggerCognitiveTab(data.distilled);

        if (typeof loadBloggerAllWorks === "function") {
            loadBloggerAllWorks(bloggerName);
        }
        loadBloggerNotesList(bloggerName);

        // 异步读取物理蒸馏报告及创作指南
        loadBloggerPhysicalFiles(bloggerName);
    } catch (e) {
        console.error("Failed to load blogger detail data", e);
        alert("博主数据提取失败，请检查数据库记录。");
    }
}

// 从今日早报等外部入口一键跳到对应对标博主的「全部作品」抽屉并展开原文
window.openBenchmarkNoteOriginal = async function (bloggerName, noteId) {
    if (!bloggerName) return;
    switchTab("bloggers");
    await loadBloggerDetail(bloggerName);
    switchBloggerDetailTab("works");
    if (typeof loadBloggerAllWorks === "function") {
        await loadBloggerAllWorks(bloggerName);
    }
    if (noteId && typeof window.focusBloggerWorkNote === "function") {
        window.focusBloggerWorkNote(noteId);
    }
};

// 从数据库与规范归档目录加载并渲染博主创作指南 (SKILL.md)
async function loadMarkdownFile(bloggerName, fileType, mode) {
    if (fileType !== "skill") return;
    const contentDiv = document.getElementById("ai-skill-content");
    const emptyDiv = document.getElementById("ai-skill-empty");

    if (!contentDiv || !emptyDiv) return;

    contentDiv.innerHTML = "";
    contentDiv.style.display = "none";
    emptyDiv.style.display = "block";
    emptyDiv.querySelector("p").innerHTML = `未检测到博主「${bloggerName}」的创作指南 <code>SKILL.md</code>（请先执行 🧪 AI 智能蒸馏）。`;

    try {
        const url = `${API_BASE}/api/bloggers/${encodeURIComponent(bloggerName)}/skill_md?mode=${encodeURIComponent(mode)}&t=${Date.now()}`;
        const res = await fetch(url);
        if (res.ok) {
            const payload = await res.json();
            const text = payload.content || "";
            if (payload.exists && text) {
                contentDiv.innerHTML =
                    window.marked && typeof window.marked.parse === "function"
                        ? window.marked.parse(text)
                        : formatMarkdownFallback(text);
                contentDiv.dataset.rawMd = text;
                contentDiv.style.display = "block";
                emptyDiv.style.display = "none";
            }
        }
    } catch (err) {
        console.error("Failed to load SKILL.md", err);
    }
}

// 异步加载博主蒸馏产物状态并进行渲染
async function loadBloggerPhysicalFiles(bloggerName) {
    const reportBtn = document.getElementById("btn-open-ai-report");
    const diagnosisBtn = document.getElementById("btn-open-ai-diagnosis");

    if (reportBtn) {
        reportBtn.removeAttribute('data-report-url');
        reportBtn.style.opacity = '0.35';
    }
    if (diagnosisBtn) {
        diagnosisBtn.removeAttribute('data-report-url');
        diagnosisBtn.style.opacity = '0.35';
    }

    try {
        const resA = await fetch(`${API_BASE}/api/bloggers/${encodeURIComponent(bloggerName)}/files_status?mode=A&t=${Date.now()}`);
        const jsonA = await resA.json();
        if (jsonA.status === "success" && jsonA.data.report.exists) {
            if (reportBtn) {
                reportBtn.setAttribute('data-report-url', jsonA.data.report.url);
                reportBtn.style.opacity = '1';
            }
        }

        const resB = await fetch(`${API_BASE}/api/bloggers/${encodeURIComponent(bloggerName)}/files_status?mode=B&t=${Date.now()}`);
        const jsonB = await resB.json();
        if (jsonB.status === "success" && jsonB.data.report.exists) {
            if (diagnosisBtn) {
                diagnosisBtn.setAttribute('data-report-url', jsonB.data.report.url);
                diagnosisBtn.style.opacity = '1';
            }
        }

        const skillToggle = document.querySelector('.mode-toggle-bar[data-toggle-target="skill"] .btn-mode-toggle.active');
        const activeSkillMode = skillToggle ? skillToggle.getAttribute('data-mode-val') : "A";
        loadMarkdownFile(bloggerName, "skill", activeSkillMode);
    } catch (e) {
        console.error("Failed to load blogger physical files", e);
    }
}

// 降级 Markdown 解析器，以防 marked 库无法加载
function formatMarkdownFallback(text) {
    if (!text) return "";
    let html = text
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;");

    html = html.replace(/^# (.*$)/gim, '<h1>$1</h1>')
        .replace(/^## (.*$)/gim, '<h2>$1</h2>')
        .replace(/^### (.*$)/gim, '<h3>$1</h3>')
        .replace(/^#### (.*$)/gim, '<h4>$1</h4>');

    html = html.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/`(.*?)`/g, '<code>$1</code>');
    html = html.replace(/^\s*-\s+(.*$)/gim, '<li>$1</li>');
    html = html.replace(/\n/g, "<br>");

    return html;
}

function renderBloggerProfileHeader(b) {
    const container = document.getElementById("detail-profile-header");
    container.innerHTML = `
        <div class="profile-meta" style="flex: 1;">
            <span class="section-label">CREATOR INSIGHTS</span>
            <h2>对标账号：${b.name}</h2>
            <div style="margin-top: 0.5rem; display: flex; gap: 0.5rem;">
                <button class="btn-text" style="background: var(--accent-primary); color: #fff; border: none; padding: 0.35rem 0.85rem; font-size: 0.82rem; cursor: pointer; font-weight: 500;" onclick="triggerBloggerDistillAgentPrompt('${b.name}', 'A')">⚡ 启动 AI 对标蒸馏 (模式 A)</button>
                <button class="btn-text" style="background: transparent; color: var(--accent-primary); border: 1px solid var(--accent-primary); padding: 0.35rem 0.85rem; font-size: 0.82rem; cursor: pointer; font-weight: 500;" onclick="triggerBloggerDistillAgentPrompt('${b.name}', 'B')">🩺 启动 AI 创作诊断 (模式 B)</button>
            </div>
        </div>
        <div class="profile-stats">
            <div class="profile-stat-box">
                <span class="profile-stat-val">${b.total_notes}条</span>
                <span class="profile-stat-lbl">笔记数</span>
            </div>
            <div class="profile-stat-box">
                <span class="profile-stat-val" style="font-family: var(--font-serif);">${b.avg_likes.toLocaleString()}</span>
                <span class="profile-stat-lbl">均赞</span>
            </div>
            <div class="profile-stat-box">
                <span class="profile-stat-val">${b.avg_collects.toLocaleString()}</span>
                <span class="profile-stat-lbl">均收藏</span>
            </div>
            <div class="profile-stat-box">
                <span class="profile-stat-val">${b.avg_comments.toLocaleString()}</span>
                <span class="profile-stat-lbl">均评论</span>
            </div>
        </div>
    `;
}

// 唤醒智能体运行蒸馏/诊断
async function triggerBloggerDistillAgentPrompt(bloggerName, mode) {
    const modeName = mode === "A" ? "对标蒸馏 (模式 A)" : "创作诊断 (模式 B)";
    if (!confirm(`确定要在后台拉起智能体，对博主『${bloggerName}』运行【${modeName}】吗？`)) {
        return;
    }

    showToast(`正在拉起智能体进行【${modeName}】...`, "info");

    try {
        const res = await fetch(`${API_BASE}/api/blogger/distill/run`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ blogger: bloggerName, mode: mode })
        });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            showToast(json.message, "success");
            // 延迟 1 秒跳转至任务日志中心并聚焦本次蒸馏任务
            setTimeout(() => {
                switchTab("logs");
                if (typeof loadLogsPageData === "function") {
                    loadLogsPageData(json.task_id || null);
                }
            }, 1000);
        } else {
            showToast(`启动智能体失败: ${json.detail || json.message || "接口报错"}`, "error");
        }
    } catch (err) {
        showToast(`请求智能体接口出错: ${err.message}`, "error");
    }
}

function renderBloggerOverviewTab(data) {
    const b = data.blogger;
    const dist = data.distilled;
    const statsContainer = document.getElementById("detail-stats-list");

    let collectLikeRatio = "0.0%";
    if (b.total_likes > 0) {
        collectLikeRatio = `${(b.total_collects / b.total_likes * 100).toFixed(1)}%`;
    }

    const struct = dist.structure_info || {};
    const freq = dist.frequency_info || {};

    statsContainer.innerHTML = `
        <table class="magazine-table" style="margin-top: 0.5rem;">
            <tbody>
                <tr><td>视频占比</td><td><strong>${b.video_count} 条 (${b.total_notes > 0 ? (b.video_count / b.total_notes * 100).toFixed(0) : 0}%)</strong></td></tr>
                <tr><td>图文占比</td><td><strong>${b.normal_count} 条 (${b.total_notes > 0 ? (b.normal_count / b.total_notes * 100).toFixed(0) : 0}%)</strong></td></tr>
                <tr><td>总获赞数</td><td><strong>${b.total_likes.toLocaleString()}</strong></td></tr>
                <tr><td>总收藏数</td><td><strong>${b.total_collects.toLocaleString()}</strong></td></tr>
                <tr><td>总评论数</td><td><strong>${b.total_comments.toLocaleString()}</strong></td></tr>
                <tr><td>藏赞比 (互动深度)</td><td style="color: var(--accent-primary)"><strong>${collectLikeRatio}</strong></td></tr>
                <tr><td>平均正文长度</td><td><strong>${struct.avg_length || 0} 字</strong></td></tr>
                <tr><td>发布频率特征</td><td><strong>${freq.pattern || "暂无数据"}</strong></td></tr>
            </tbody>
        </table>
    `;

    renderCategoryChart(dist.category_stats);
}

function renderCategoryChart(catStats) {
    const canvasEl = document.getElementById("categoryChart");
    if (!canvasEl || typeof Chart === "undefined") return;
    const ctx = canvasEl.getContext("2d");

    if (categoryChartInstance) {
        categoryChartInstance.destroy();
    }

    const categories = Object.keys(catStats || {});
    const counts = categories.map(c => catStats[c].count);
    const avgLikes = categories.map(c => catStats[c].avg_likes);

    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const textThemeColor = isDark ? "#d9d8d6" : "#2b2a29";
    const accentThemeColor = isDark ? "#c0a068" : "#8a3c2c";
    const borderThemeColor = isDark ? "rgba(255, 255, 255, 0.1)" : "rgba(0, 0, 0, 0.08)";

    categoryChartInstance = new Chart(ctx, {
        type: "bar",
        data: {
            labels: categories,
            datasets: [
                {
                    label: "发布篇数",
                    data: counts,
                    backgroundColor: isDark ? "rgba(192, 160, 104, 0.3)" : "rgba(138, 60, 44, 0.2)",
                    borderColor: accentThemeColor,
                    borderWidth: 1,
                    yAxisID: "y-count"
                },
                {
                    label: "平均点赞",
                    data: avgLikes,
                    type: "line",
                    borderColor: isDark ? "#e6cfb3" : "#2b2a29",
                    borderWidth: 2,
                    pointBackgroundColor: accentThemeColor,
                    yAxisID: "y-likes"
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: {
                    labels: {
                        color: textThemeColor,
                        font: { family: "Outfit, sans-serif" }
                    }
                }
            },
            scales: {
                x: {
                    grid: { color: borderThemeColor },
                    ticks: { color: textThemeColor, font: { family: "Outfit, sans-serif" } }
                },
                "y-count": {
                    type: "linear",
                    position: "left",
                    grid: { color: borderThemeColor },
                    ticks: { color: textThemeColor, font: { family: "Outfit, sans-serif" } },
                    title: { display: true, text: "发布数量 (条)", color: textThemeColor }
                },
                "y-likes": {
                    type: "linear",
                    position: "right",
                    grid: { drawOnChartArea: false },
                    ticks: { color: textThemeColor, font: { family: "Outfit, sans-serif" } },
                    title: { display: true, text: "均赞表现", color: textThemeColor }
                }
            }
        }
    });

    const insightTextContainer = document.getElementById("category-insight-text");
    if (categories.length > 0) {
        let bestCat = categories[0];
        let mostCat = categories[0];
        categories.forEach(c => {
            if (catStats[c].avg_likes > catStats[bestCat].avg_likes) bestCat = c;
            if (catStats[c].count > catStats[mostCat].count) mostCat = c;
        });

        let insightHtml = `<strong>内容倾向与红利洞察</strong>：该博主产量最高的领域是「${mostCat}」，占了总发布量的 ${catStats[mostCat].pct}%。`;
        if (bestCat !== mostCat) {
            insightHtml += ` 然而，均赞效果最佳的却并非该领域，而是「${bestCat}」（均赞达 ${catStats[bestCat].avg_likes.toLocaleString()}）。这是一个高产出红利地带，适合逆向切入或重点投入。`;
        } else {
            insightHtml += ` 该领域在均赞表现上也极为突出，证明该内容心智定位极准，属于高护城河赛道。`;
        }
        insightTextContainer.innerHTML = insightHtml;
    } else {
        insightTextContainer.innerHTML = "尚未提取到合规的分类统计。";
    }
}

function refreshCategoryChartTheme() {
    if (activeBloggerName && categoryChartInstance) {
        const isDark = document.documentElement.getAttribute("data-theme") === "dark";
        const textThemeColor = isDark ? "#d9d8d6" : "#2b2a29";
        const borderThemeColor = isDark ? "rgba(255, 255, 255, 0.1)" : "rgba(0, 0, 0, 0.08)";
        const accentThemeColor = isDark ? "#c0a068" : "#8a3c2c";
        const bgBarColor = isDark ? "rgba(192, 160, 104, 0.3)" : "rgba(138, 60, 44, 0.2)";

        categoryChartInstance.options.plugins.legend.labels.color = textThemeColor;
        categoryChartInstance.options.scales.x.grid.color = borderThemeColor;
        categoryChartInstance.options.scales.x.ticks.color = textThemeColor;
        categoryChartInstance.options.scales["y-count"].grid.color = borderThemeColor;
        categoryChartInstance.options.scales["y-count"].ticks.color = textThemeColor;
        categoryChartInstance.options.scales["y-count"].title.color = textThemeColor;
        categoryChartInstance.options.scales["y-likes"].ticks.color = textThemeColor;
        categoryChartInstance.options.scales["y-likes"].title.color = textThemeColor;

        categoryChartInstance.data.datasets[0].backgroundColor = bgBarColor;
        categoryChartInstance.data.datasets[0].borderColor = accentThemeColor;
        categoryChartInstance.data.datasets[1].pointBackgroundColor = accentThemeColor;
        categoryChartInstance.data.datasets[1].borderColor = isDark ? "#e6cfb3" : "#2b2a29";

        categoryChartInstance.update();
    }
}

function renderBloggerWritingTab(dist) {
    const titleContainer = document.getElementById("detail-title-patterns");
    const patterns = dist.title_patterns || {};

    if (Object.keys(patterns).length === 0) {
        titleContainer.innerHTML = `<div class="lead-text" style="font-style: italic;">未识别出标题公式。</div>`;
    } else {
        titleContainer.innerHTML = "";
        Object.keys(patterns).forEach(pname => {
            const item = patterns[pname];
            const div = document.createElement("div");
            div.className = "pattern-detail-item";

            let examplesHtml = "";
            if (item.examples) {
                item.examples.forEach(ex => {
                    examplesHtml += `<div class="pattern-example-item">“${ex}”</div>`;
                });
            }

            div.innerHTML = `
                <div class="pattern-header">
                    <span class="pattern-name">${pname}标题</span>
                    <span class="pattern-pct">${item.pct}%</span>
                </div>
                ${examplesHtml}
            `;
            titleContainer.appendChild(div);
        });
    }

    const styleContainer = document.getElementById("detail-style-cta");
    const struct = dist.structure_info || {};
    const emoji = dist.emoji_info || {};
    const cta = dist.cta_info || {};

    let ctaRows = "";
    if (Object.keys(cta).length > 0) {
        Object.keys(cta).forEach(k => {
            ctaRows += `<tr><td>引导类型：${k}</td><td>已使用 ${cta[k].count} 次 (${cta[k].pct}%)</td></tr>`;
        });
    } else {
        ctaRows = `<tr><td colspan="2" style="font-style: italic; color: var(--ink-tertiary)">未检测到明显的行动号召 (CTA) 词汇</td></tr>`;
    }

    let emojiText = "不常使用";
    if (emoji.emoji_usage_pct > 60) {
        emojiText = `重度使用 (${emoji.emoji_usage_pct}%)`;
    } else if (emoji.emoji_usage_pct > 20) {
        emojiText = `适度点缀 (${emoji.emoji_usage_pct}%)`;
    }

    styleContainer.innerHTML = `
        <h4 class="aside-title" style="margin-bottom: 0.5rem; font-size: 1.1rem;">排版与字数特征</h4>
        <table class="magazine-table" style="margin-bottom: 2rem;">
            <tbody>
                <tr><td>短文倾向 (&lt;200字)</td><td>${struct.short_count || 0} 篇</td></tr>
                <tr><td>中等篇幅 (200-500字)</td><td>${struct.medium_count || 0} 篇</td></tr>
                <tr><td>长文深度分析 (&gt;500字)</td><td>${struct.long_count || 0} 篇</td></tr>
                <tr><td>使用了小标题/数字小标</td><td>${struct.has_number_heading || 0} 篇</td></tr>
                <tr><td>使用了列表分点符</td><td>${struct.has_list_count || 0} 篇</td></tr>
                <tr><td>Emoji 视觉表情使用率</td><td><strong>${emojiText}</strong></td></tr>
            </tbody>
        </table>
        
        <h4 class="aside-title" style="margin-bottom: 0.5rem; font-size: 1.1rem;">互动引导倾向</h4>
        <table class="magazine-table">
            <tbody>
                ${ctaRows}
            </tbody>
        </table>
    `;
}

// 加载 TOP10 笔记列表，并绑定行内评论展开交互
async function loadBloggerNotesList(bloggerName) {
    const tbody = document.querySelector("#table-top-notes tbody");
    tbody.innerHTML = `<tr><td colspan="8" class="lead-text">读取笔记中...</td></tr>`;

    try {
        const res = await fetch(`${API_BASE}/api/bloggers/${encodeURIComponent(bloggerName)}/notes?limit=10`);
        const data = await res.json();

        tbody.innerHTML = "";
        data.forEach((note, index) => {
            const tr = document.createElement("tr");
            tr.setAttribute("id", `note-row-${note.id}`);
            const hasSum = Boolean((note.summary || note.cleaned_summary || "").trim());
            const sumBadge = hasSum ? `<div class="note-title-badges"><span class="note-meta-badge">AI 摘要</span></div>` : "";

            const teardownBtnHtml = note.type === 'video'
                ? `<button class="btn-text" style="color: var(--accent-primary); font-weight: 600; margin-left: 0.5rem;" onclick="triggerVideoTeardown('${note.id}')">AI 拆解</button>`
                : "";

            tr.innerHTML = `
                <td><strong>${index + 1}</strong></td>
                <td>
                    <div style="font-weight: 500; font-family: var(--font-serif);">${note.title}</div>
                    ${sumBadge}
                </td>
                <td><span style="font-size: 0.8rem; background-color: var(--bg-secondary); padding: 0.15rem 0.4rem;">${note.type === 'video' ? '视频' : '图文'}</span></td>
                <td style="color: var(--accent-primary); font-family: var(--font-serif);">${note.likes.toLocaleString()}</td>
                <td>${note.collects.toLocaleString()}</td>
                <td>${note.comments.toLocaleString()}</td>
                <td><span class="k-card-niche" style="font-size: 0.7rem; border-color: var(--ink-tertiary); color: var(--ink-secondary);">${note.category}</span></td>
                <td>
                    <button class="btn-text" style="color: var(--ink-secondary); font-weight: 600;" onclick="toggleCommentsDrawer('${note.id}', 'top')">展开详情</button>
                    ${teardownBtnHtml}
                </td>
            `;
            tbody.appendChild(tr);

            // 脱敏热评与文案/摘要双 Tab 内嵌折叠行
            const commentTr = document.createElement("tr");
            commentTr.className = "row-comments-drawer";
            commentTr.setAttribute("id", `comments-drawer-top-${note.id}`);
            commentTr.innerHTML = `
                <td colspan="8">
                    ${typeof renderNoteDrawerInnerHtml === "function" ? renderNoteDrawerInnerHtml(note, "top") : ""}
                </td>
            `;
            tbody.appendChild(commentTr);
        });
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="8" style="color: var(--accent-primary)">笔记列表加载失败</td></tr>`;
    }
}

function renderBloggerCognitiveTab(dist) {
    const container = document.getElementById("detail-cognitive-list");
    const candidates = dist.opinion_candidates || [];

    if (candidates.length === 0) {
        container.innerHTML = `<div class="lead-text" style="font-style: italic;">该博主正文中未提取到明确的断言或核心认知观点句。</div>`;
        return;
    }

    container.innerHTML = "";
    candidates.forEach((c, index) => {
        const div = document.createElement("div");
        div.className = "cognitive-item";
        div.innerHTML = `
            <div class="cognitive-quote">“${c.sentence}”</div>
            <div class="cognitive-meta">
                <span class="cognitive-badge">${c.match_type}</span>
                来源笔记：《${c.source_title}》 | 互动：${parseInt(c.source_likes).toLocaleString()} 赞
            </div>
        `;
        container.appendChild(div);
    });

    if (canUseGsapMotion()) {
        gsap.from(".cognitive-item", {
            opacity: 0,
            x: -15,
            duration: 0.4,
            stagger: 0.05,
            ease: "power2.out"
        });
    }
}

function switchBloggerDetailTab(detailTabId) {
    document.querySelectorAll(".inner-tab").forEach(tab => tab.classList.remove("active"));
    document.querySelectorAll(".detail-tab-section").forEach(sec => sec.classList.remove("active"));

    document.querySelector(`.inner-tab[data-detail-tab="${detailTabId}"]`).classList.add("active");

    const targetSection = document.getElementById(`detail-tab-${detailTabId}`);
    targetSection.classList.add("active");

    if (canUseGsapMotion()) {
        gsap.fromTo(targetSection,
            { opacity: 0 },
            { opacity: 1, duration: 0.35, ease: "power2.out" }
        );
    } else {
        targetSection.style.opacity = "";
    }
}

// 10. 行业快讯逻辑 (Feed 3)
async function loadIndustryNewsData() {
    const container = document.getElementById("news-list-container");
    container.innerHTML = `<div class="lead-text">抓取最新资讯中...</div>`;

    try {
        const res = await fetch(`${API_BASE}/api/news`);
        const data = await res.json();

        if (data.length === 0) {
            container.innerHTML = `<div class="lead-text" style="font-style: italic;">暂无快讯缓存。</div>`;
            return;
        }

        container.innerHTML = "";
        data.forEach(item => {
            const pubDate = item.published_at ? item.published_at.substring(0, 16) : "";

            const card = document.createElement("div");
            card.className = "news-card";
            card.innerHTML = `
                <span class="news-time">${pubDate}</span>
                <h3 class="news-title">${item.title}</h3>
                <p class="news-body">${item.content}</p>
                <div class="news-footer">
                    <span>来源：<strong class="news-source">${item.source}</strong></span>
                    <a href="${item.url}" target="_blank" class="news-link">阅读快讯原文 →</a>
                </div>
            `;
            container.appendChild(card);
        });

        if (canUseGsapMotion()) {
            gsap.from(".news-card", {
                opacity: 0,
                x: -10,
                duration: 0.5,
                stagger: 0.08,
                ease: "power2.out"
            });
        }
    } catch (e) {
        container.innerHTML = `<div class="lead-text" style="color: var(--accent-primary);">无法连接行业资讯库。</div>`;
    }
}

// 11. 全网热搜逻辑 (Feed 4 - 支持分批按需懒加载 & 触底自动装载，杜绝卡顿与半透明)
// (全网热点近 3 天拉取、聚类与多维筛选逻辑已拆分至 web/frontend/modules/trending.js)

// ==================================================================
// 17. 系统设置与 CLI 默认模型同步逻辑（日志中心已拆分至 modules/task_logs.js）
// ==================================================================

function populateCliModelSelect(selectEl, customInputEl, modelsOrItems, currentVal, autoLabel = "跟随 CLI 内置默认") {
    if (!selectEl) return;
    const list = Array.isArray(modelsOrItems) ? modelsOrItems : [];
    const cur = String(currentVal || "").trim();

    selectEl.innerHTML = "";

    const autoOpt = document.createElement("option");
    autoOpt.value = "";
    autoOpt.textContent = autoLabel;
    selectEl.appendChild(autoOpt);

    const seen = new Set([""]);
    list.forEach((entry) => {
        const id = typeof entry === "string" ? entry : String(entry?.id || "").trim();
        const label = typeof entry === "string" ? entry : String(entry?.label || id).trim();
        if (!id || seen.has(id)) return;
        seen.add(id);
        const opt = document.createElement("option");
        opt.value = id;
        opt.textContent = label && label !== id ? `${label} (${id})` : id;
        selectEl.appendChild(opt);
    });

    const customOpt = document.createElement("option");
    customOpt.value = "custom";
    customOpt.textContent = "-- 自定义模型名称 --";
    selectEl.appendChild(customOpt);

    if (seen.has(cur)) {
        selectEl.value = cur;
        if (customInputEl) {
            customInputEl.value = "";
            customInputEl.style.display = "none";
        }
    } else if (cur) {
        selectEl.value = "custom";
        if (customInputEl) {
            customInputEl.value = cur;
            customInputEl.style.display = "inline-block";
        }
    } else {
        selectEl.value = "";
        if (customInputEl) {
            customInputEl.value = "";
            customInputEl.style.display = "none";
        }
    }
}

function updateOpenaiApiModelHint(models) {
    const hintEl = document.getElementById("setting-openai-model-hint");
    const selEl = document.getElementById("setting-openai-model");
    const custEl = document.getElementById("setting-openai-model-custom");
    if (!hintEl || !selEl) return;

    const list = Array.isArray(models) ? models : [];
    const curVal = selEl.value === "custom" ? (custEl?.value || "").trim() : (selEl.value || "").trim();
    if (!list.length) {
        hintEl.textContent = curVal ? `当前配置模型：${curVal}（点击右侧「拉取模型」自动同步上游列表与识图能力）` : "请先填写 API Key 与 Base URL，系统将自动拉取上游模型。";
        return;
    }

    const visionCount = list.filter((m) => m.supports_images === true).length;
    const found = list.find((m) => m.id === curVal);
    if (!found) {
        hintEl.style.color = "var(--accent-primary)";
        hintEl.textContent = `⚠️ 当前值 "${curVal || "未选"}" 不在上游 ${list.length} 个对话模型中，建议从上方下拉框直接改选真实上游模型（${visionCount} 个支持识图）。`;
        return;
    }

    hintEl.style.color = found.supports_images === false ? "var(--accent-primary)" : "var(--ink-secondary)";
    const parts = [];
    if (found.provider && found.provider !== "default") {
        parts.push(`服务商: ${found.provider}`);
    }
    parts.push(`ID: ${found.id}`);
    if (found.supports_images === true) {
        parts.push(found.supports_video ? "✓ 支持识图 + 视频" : "✓ 支持图片识别");
    } else if (found.supports_images === false) {
        parts.push("⚠️ 不支持图片识别（仅文本）");
    } else {
        parts.push("上游未标注识图字段");
    }
    if (found.max_input_tokens > 0) {
        parts.push(`上下文 ${Math.round(found.max_input_tokens / 1000)}K`);
    }
    if (found.credits) {
        parts.push(`消耗 ${found.credits}`);
    }
    hintEl.textContent = parts.join(" · ");
}

function populateOpenaiApiModelSelect(models, currentVal) {
    const selEl = document.getElementById("setting-openai-model");
    const custEl = document.getElementById("setting-openai-model-custom");
    if (!selEl) return;

    const list = Array.isArray(models) ? models : [];
    window._cachedOpenaiApiModels = list;
    const cur = String(currentVal || "").trim();

    selEl.innerHTML = "";
    const seen = new Set();
    const providerOrder = [];
    const byProvider = new Map();

    list.forEach((m) => {
        const id = String(m?.id || "").trim();
        if (!id || seen.has(id)) return;
        seen.add(id);
        const prov = String(m?.provider || "").trim() || "默认服务商";
        if (!byProvider.has(prov)) {
            byProvider.set(prov, []);
            providerOrder.push(prov);
        }
        byProvider.get(prov).push(m);
    });

    const useGroups = providerOrder.length > 1 || (providerOrder.length === 1 && providerOrder[0] !== "默认服务商");
    if (useGroups) {
        providerOrder.forEach((prov) => {
            const pModels = byProvider.get(prov) || [];
            const visCnt = pModels.filter((x) => x.supports_images === true).length;
            const grp = document.createElement("optgroup");
            grp.label = visCnt > 0 ? `${prov}（${pModels.length} 个 · ${visCnt} 识图）` : `${prov}（${pModels.length} 个）`;
            pModels.forEach((m) => {
                const opt = document.createElement("option");
                opt.value = String(m.id).trim();
                opt.textContent = String(m?.label || m.id).trim();
                grp.appendChild(opt);
            });
            selEl.appendChild(grp);
        });
    } else {
        list.forEach((m) => {
            const id = String(m?.id || "").trim();
            if (!id) return;
            const opt = document.createElement("option");
            opt.value = id;
            opt.textContent = String(m?.label || id).trim();
            selEl.appendChild(opt);
        });
    }

    if (!list.length) {
        const emptyOpt = document.createElement("option");
        emptyOpt.value = "";
        emptyOpt.textContent = "等待拉取上游模型...";
        selEl.appendChild(emptyOpt);
    }

    const customOpt = document.createElement("option");
    customOpt.value = "custom";
    customOpt.textContent = "-- 自定义模型 ID --";
    selEl.appendChild(customOpt);

    if (cur && seen.has(cur)) {
        selEl.value = cur;
        if (custEl) {
            custEl.value = "";
            custEl.style.display = "none";
        }
    } else if (cur && !list.length) {
        selEl.value = "custom";
        if (custEl) {
            custEl.value = cur;
            custEl.style.display = "inline-block";
        }
    } else if (cur) {
        selEl.value = "custom";
        if (custEl) {
            custEl.value = cur;
            custEl.style.display = "inline-block";
        }
    } else if (list.length) {
        const def = list.find((m) => m.is_default) || list.find((m) => m.supports_images === true) || list[0];
        selEl.value = def.id;
        if (custEl) {
            custEl.value = "";
            custEl.style.display = "none";
        }
    }

    updateOpenaiApiModelHint(list);
}

async function fetchOpenaiApiModelsForSettings(forceRefresh = true, silent = false) {
    const btn = document.getElementById("btn-settings-fetch-openai-api-models");
    const selEl = document.getElementById("setting-openai-model");
    const custEl = document.getElementById("setting-openai-model-custom");
    const keyEl = document.getElementById("setting-openai-key");
    const baseEl = document.getElementById("setting-openai-base");

    if (btn) {
        btn.disabled = true;
        btn.textContent = "拉取中...";
    }
    try {
        const curSelected = selEl
            ? (selEl.value === "custom" ? (custEl?.value || "").trim() : (selEl.value || "").trim())
            : "";
        const res = await fetch(`${API_BASE}/api/settings/openai-models`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                openai_api_key: (keyEl?.value || "").trim() || null,
                openai_base_url: (baseEl?.value || "").trim() || null,
                force_refresh: forceRefresh,
            }),
        });
        const data = await res.json();
        if (data.status === "success" && Array.isArray(data.models) && data.models.length > 0) {
            populateOpenaiApiModelSelect(data.models, curSelected || data.current_model || data.default_model || "");
            if (!silent) {
                const provCnt = Array.isArray(data.providers) ? data.providers.length : 0;
                const provTxt = provCnt > 0 ? `从 ${provCnt} 个服务商` : "从上游";
                const capMsg = data.has_capability_meta
                    ? `，其中 ${data.vision_count} 个支持识图${data.video_count ? `、${data.video_count} 个支持视频` : ""}`
                    : "（上游未标注识图字段）";
                showToast(`已${provTxt}拉取 ${data.total} 个可用对话模型${capMsg}`, "success");
            }
        } else if (!silent) {
            showToast(`拉取上游模型失败: ${data.message || "请检查 Base URL 与 API Key"}`, "error");
        }
    } catch (err) {
        if (!silent) {
            showToast(`拉取上游模型异常: ${err.message}`, "error");
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "拉取模型";
        }
    }
}

async function loadSettingsPageData() {
    // 加载参数配置
    try {
        const res = await fetch(`${API_BASE}/api/settings`);
        const settings = await res.json();

        document.getElementById("setting-whisper-url").value = settings.whisper_url || "";
        document.getElementById("setting-whisper-model").value = settings.whisper_model || "medium";
        const provEl = document.getElementById("setting-transcribe-provider");
        if (provEl) provEl.value = settings.transcribe_provider || "local";
        const kTokEl = document.getElementById("setting-kaggle-token");
        if (kTokEl) kTokEl.value = settings.kaggle_api_token || "";
        const kUserEl = document.getElementById("setting-kaggle-username");
        if (kUserEl) kUserEl.value = settings.kaggle_username || "";
        const sfKeyEl = document.getElementById("setting-sf-api-key");
        if (sfKeyEl) sfKeyEl.value = settings.siliconflow_api_key || "";
        const sfBaseEl = document.getElementById("setting-sf-base-url");
        if (sfBaseEl) sfBaseEl.value = settings.siliconflow_base_url || "https://api.siliconflow.cn/v1";
        const sfModelEl = document.getElementById("setting-sf-asr-model");
        if (sfModelEl) sfModelEl.value = settings.siliconflow_asr_model || "FunAudioLLM/SenseVoiceSmall";
        const kIntervalEl = document.getElementById("setting-kaggle-batch-interval-min");
        const kIntervalCustomEl = document.getElementById("setting-kaggle-batch-interval-custom");
        if (kIntervalEl) {
            const rawInt = settings.kaggle_batch_interval_min !== undefined ? Number(settings.kaggle_batch_interval_min) : 60;
            const presets = new Set(["0", "15", "30", "60", "180", "1440"]);
            if (presets.has(String(rawInt))) {
                kIntervalEl.value = String(rawInt);
            } else {
                kIntervalEl.value = "custom";
                if (kIntervalCustomEl) kIntervalCustomEl.value = String(rawInt);
            }
        }
        const kTimeoutEl = document.getElementById("setting-kaggle-timeout-min");
        if (kTimeoutEl) {
            const sec = Number(settings.kaggle_timeout_sec || 1200);
            kTimeoutEl.value = String(Math.max(2, Math.min(60, Math.round(sec / 60))));
        }
        const txRetriesEl = document.getElementById("setting-transcribe-max-retries");
        if (txRetriesEl) {
            txRetriesEl.value = String(settings.transcribe_max_retries !== undefined ? settings.transcribe_max_retries : 3);
        }
        _bindKaggleSettingsEvents();
        _syncTranscribeProviderUI();
        _syncKaggleBatchIntervalCustomUI();
        document.getElementById("setting-max-videos").value = settings.max_videos || 5;
        document.getElementById("setting-transcribe-interval").value = settings.transcribe_interval || 5;
        document.getElementById("setting-headless").value = settings.headless !== false ? "true" : "false";
        document.getElementById("setting-enable-transcribe").value = settings.enable_transcribe !== false ? "true" : "false";
        document.getElementById("setting-enable-auto-agent").value = settings.enable_auto_agent !== false ? "true" : "false";
        const autoBriefEl = document.getElementById("setting-enable-auto-briefing");
        if (autoBriefEl) autoBriefEl.value = settings.enable_auto_briefing !== false ? "true" : "false";
        const briefTimeEl = document.getElementById("setting-briefing-auto-time");
        if (briefTimeEl) briefTimeEl.value = settings.briefing_auto_time || "07:00";
        const briefCooldownEl = document.getElementById("setting-briefing-cooldown-days");
        if (briefCooldownEl) briefCooldownEl.value = String(settings.briefing_cooldown_days !== undefined ? settings.briefing_cooldown_days : 7);

        document.getElementById("setting-enable-auto-crawl").value = settings.enable_auto_crawl !== false ? "true" : "false";
        document.getElementById("setting-crawl-time").value = settings.crawl_time || "03:00";
        document.getElementById("setting-enable-feishu").value = settings.enable_feishu ? "true" : "false";
        document.getElementById("setting-feishu-chat-id").value = settings.feishu_chat_id || "";
        document.getElementById("setting-feishu-app-id").value = settings.feishu_app_id || "";
        document.getElementById("setting-feishu-app-secret").value = settings.feishu_app_secret || "";
        const hotspotsBaseEl = document.getElementById("setting-feishu-hotspots-base-token");
        if (hotspotsBaseEl) hotspotsBaseEl.value = settings.feishu_hotspots_base_token || "";
        const hotspotsDaysEl = document.getElementById("setting-feishu-hotspots-days");
        if (hotspotsDaysEl) hotspotsDaysEl.value = settings.feishu_hotspots_days !== undefined ? settings.feishu_hotspots_days : 3;
        const hotspotsHoursEl = document.getElementById("setting-feishu-hotspots-sync-hours");
        if (hotspotsHoursEl) hotspotsHoursEl.value = String(settings.feishu_hotspots_sync_hours !== undefined ? settings.feishu_hotspots_sync_hours : 2);

        document.getElementById("setting-openai-key").value = settings.openai_api_key || "";
        document.getElementById("setting-openai-base").value = settings.openai_base_url || "https://api.openai.com/v1";
        populateOpenaiApiModelSelect(settings.openai_api_models_meta || [], settings.openai_model_name || "");
        if (settings.openai_api_key && settings.openai_base_url) {
            fetchOpenaiApiModelsForSettings(false, true);
        }

        document.getElementById("setting-proxy-url").value = settings.proxy_url || "";
        document.getElementById("setting-google-login-cmd").value = settings.google_login_cmd || "antigravity login --no-browser";
        document.getElementById("setting-openai-login-cmd").value = settings.openai_login_cmd || "codex login --no-browser";

        // CLI 默认调度与模型配置同步
        const cliProvEl = document.getElementById("setting-cli-provider");
        if (cliProvEl) cliProvEl.value = settings.cli_provider || "auto";
        populateCliModelSelect(
            document.getElementById("setting-google-model"),
            document.getElementById("setting-google-model-custom"),
            settings.google_models_list || [],
            settings.google_model || "",
            "跟随 agy 内置默认 (自动校验)"
        );
        populateCliModelSelect(
            document.getElementById("setting-openai-cli-model"),
            document.getElementById("setting-openai-cli-model-custom"),
            settings.openai_models_list && settings.openai_models_list.length ? settings.openai_models_list : ["gpt-4o", "gpt-4o-mini", "o1-mini", "o3-mini"],
            settings.openai_model || "gpt-4o",
            "跟随 codex 内置默认"
        );

        const dyModeEl = document.getElementById("setting-douyin-crawl-mode");
        if (dyModeEl) dyModeEl.value = settings.douyin_crawl_mode || "protocol";
        const bijiModeEl = document.getElementById("setting-biji-sync-mode");
        if (bijiModeEl) bijiModeEl.value = settings.biji_sync_mode || "protocol";
        const dyCookieEl = document.getElementById("setting-douyin-cookie");
        if (dyCookieEl) dyCookieEl.value = settings.douyin_cookie || "";
        const dyMaxCommentsEl = document.getElementById("setting-douyin-max-comments");
        if (dyMaxCommentsEl) dyMaxCommentsEl.value = settings.douyin_max_comments !== undefined ? settings.douyin_max_comments : 20;
        const dySkipEl = document.getElementById("setting-douyin-skip-existing");
        if (dySkipEl) dySkipEl.value = settings.douyin_skip_existing !== false ? "true" : "false";

        // 初始化设置页分类导航与 GSAP 动效，并刷新抖音协议库版本状态
        if (typeof initSettingsCategoryNav === "function") {
            initSettingsCategoryNav();
        }
        loadDouyinSpiderStatus();

    } catch (e) {
        console.error("加载系统设置失败:", e);
        showToast("加载系统设置参数失败", "error");
    }
}

// 提交系统参数设置
async function handleSystemSettingsSubmit(e) {
    e.preventDefault();
    const whisper_url = document.getElementById("setting-whisper-url").value.trim();
    const whisper_model = document.getElementById("setting-whisper-model").value;
    const transcribe_provider = (document.getElementById("setting-transcribe-provider")?.value || "local").trim();
    const kaggle_api_token = (document.getElementById("setting-kaggle-token")?.value || "").trim();
    const kaggle_username = (document.getElementById("setting-kaggle-username")?.value || "").trim();
    const siliconflow_api_key = (document.getElementById("setting-sf-api-key")?.value || "").trim();
    const siliconflow_base_url = (document.getElementById("setting-sf-base-url")?.value || "https://api.siliconflow.cn/v1").trim();
    const siliconflow_asr_model = (document.getElementById("setting-sf-asr-model")?.value || "FunAudioLLM/SenseVoiceSmall").trim();
    const kIntervalRaw = document.getElementById("setting-kaggle-batch-interval-min")?.value ?? "60";
    const kaggle_batch_interval_min = kIntervalRaw === "custom"
        ? parseInt(document.getElementById("setting-kaggle-batch-interval-custom")?.value ?? "60", 10)
        : parseInt(kIntervalRaw, 10);
    const kTimeoutMin = parseInt(document.getElementById("setting-kaggle-timeout-min")?.value ?? "20", 10);
    const kaggle_timeout_sec = Math.max(2, Math.min(60, Number.isNaN(kTimeoutMin) ? 20 : kTimeoutMin)) * 60;
    const txRetriesRaw = parseInt(document.getElementById("setting-transcribe-max-retries")?.value ?? "3", 10);
    const transcribe_max_retries = Math.max(0, Math.min(10, Number.isNaN(txRetriesRaw) ? 3 : txRetriesRaw));
    const max_videos = parseInt(document.getElementById("setting-max-videos").value);
    const transcribe_interval = parseInt(document.getElementById("setting-transcribe-interval").value);
    const headless = document.getElementById("setting-headless").value === "true";
    const enable_transcribe = document.getElementById("setting-enable-transcribe").value === "true";
    const enable_auto_agent = document.getElementById("setting-enable-auto-agent").value === "true";
    const enable_auto_briefing = (document.getElementById("setting-enable-auto-briefing")?.value ?? "true") === "true";
    const briefing_auto_time = (document.getElementById("setting-briefing-auto-time")?.value || "07:00").trim();
    const briefing_cooldown_days = parseInt(document.getElementById("setting-briefing-cooldown-days")?.value ?? "7", 10);

    const enable_auto_crawl = document.getElementById("setting-enable-auto-crawl").value === "true";
    const crawl_time = document.getElementById("setting-crawl-time").value.trim();
    const enable_feishu = document.getElementById("setting-enable-feishu").value === "true";
    const feishu_chat_id = document.getElementById("setting-feishu-chat-id").value.trim();
    const feishu_app_id = document.getElementById("setting-feishu-app-id").value.trim();
    const feishu_app_secret = document.getElementById("setting-feishu-app-secret").value.trim();
    const feishu_hotspots_base_token = (document.getElementById("setting-feishu-hotspots-base-token")?.value || "").trim();
    const feishu_hotspots_days = parseInt(document.getElementById("setting-feishu-hotspots-days")?.value ?? "3", 10);
    const feishu_hotspots_sync_hours = parseInt(document.getElementById("setting-feishu-hotspots-sync-hours")?.value ?? "2", 10);

    const openai_api_key = document.getElementById("setting-openai-key").value.trim();
    const openai_base_url = document.getElementById("setting-openai-base").value.trim();
    const oApiSel = document.getElementById("setting-openai-model");
    const oApiCust = document.getElementById("setting-openai-model-custom");
    const openai_model_name = oApiSel
        ? (oApiSel.value === "custom" ? (oApiCust?.value || "").trim() : oApiSel.value.trim())
        : "";
    const proxy_url = document.getElementById("setting-proxy-url").value.trim();
    const google_login_cmd = document.getElementById("setting-google-login-cmd").value.trim();
    const openai_login_cmd = document.getElementById("setting-openai-login-cmd").value.trim();

    const cli_provider = (document.getElementById("setting-cli-provider")?.value || "auto").trim();
    const gSel = document.getElementById("setting-google-model");
    const gCust = document.getElementById("setting-google-model-custom");
    const google_model = gSel ? (gSel.value === "custom" ? (gCust?.value || "").trim() : gSel.value.trim()) : undefined;
    const oSel = document.getElementById("setting-openai-cli-model");
    const oCust = document.getElementById("setting-openai-cli-model-custom");
    const openai_model = oSel ? (oSel.value === "custom" ? (oCust?.value || "").trim() : oSel.value.trim()) : undefined;

    const douyin_crawl_mode = (document.getElementById("setting-douyin-crawl-mode")?.value || "protocol").trim();
    const biji_sync_mode = (document.getElementById("setting-biji-sync-mode")?.value || "protocol").trim();
    const douyin_cookie = (document.getElementById("setting-douyin-cookie")?.value || "").trim();
    const douyin_max_comments = parseInt(document.getElementById("setting-douyin-max-comments")?.value ?? "20", 10);
    const douyin_skip_existing = (document.getElementById("setting-douyin-skip-existing")?.value ?? "true") === "true";

    try {
        const payload = {
            whisper_url,
            whisper_model,
            transcribe_provider,
            kaggle_api_token,
            kaggle_username,
            siliconflow_api_key,
            siliconflow_base_url,
            siliconflow_asr_model,
            kaggle_batch_interval_min: Number.isNaN(kaggle_batch_interval_min) ? 60 : kaggle_batch_interval_min,
            kaggle_timeout_sec,
            transcribe_max_retries,
            max_videos,
            transcribe_interval,
            headless,
            enable_transcribe,
            enable_auto_agent,
            enable_auto_briefing,
            briefing_auto_time,
            briefing_cooldown_days: Number.isNaN(briefing_cooldown_days) ? 7 : briefing_cooldown_days,
            enable_auto_crawl,
            crawl_time,
            enable_feishu,
            feishu_chat_id,
            feishu_app_id,
            feishu_app_secret,
            feishu_hotspots_base_token,
            feishu_hotspots_days: Number.isNaN(feishu_hotspots_days) ? 3 : feishu_hotspots_days,
            feishu_hotspots_sync_hours: Number.isNaN(feishu_hotspots_sync_hours) ? 2 : feishu_hotspots_sync_hours,
            openai_api_key,
            openai_base_url,
            openai_model_name,
            proxy_url,
            google_login_cmd,
            openai_login_cmd,
            cli_provider,
            douyin_crawl_mode,
            biji_sync_mode,
            douyin_cookie,
            douyin_max_comments: Number.isNaN(douyin_max_comments) ? 20 : douyin_max_comments,
            douyin_skip_existing
        };
        if (google_model !== undefined) payload.google_model = google_model;
        if (openai_model !== undefined) payload.openai_model = openai_model;

        const res = await fetch(`${API_BASE}/api/settings`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });


        const json = await res.json();
        if (json.status === "success") {
            showToast("系统设置已成功保存！", "success");
        } else {
            showToast(`保存失败: ${json.detail || "未知错误"}`, "error");
        }
    } catch (err) {
        showToast(`请求后端出错: ${err.message}`, "error");
    }
}

// 测试飞书报警通知联通性
async function handleTestFeishuClick() {
    const feishu_chat_id = document.getElementById("setting-feishu-chat-id").value.trim();
    const feishu_app_id = document.getElementById("setting-feishu-app-id").value.trim();
    const feishu_app_secret = document.getElementById("setting-feishu-app-secret").value.trim();
    const feishu_hotspots_base_token = (document.getElementById("setting-feishu-hotspots-base-token")?.value || "").trim();
    const feishu_hotspots_days = parseInt(document.getElementById("setting-feishu-hotspots-days")?.value ?? "3", 10);
    const feishu_hotspots_sync_hours = parseInt(document.getElementById("setting-feishu-hotspots-sync-hours")?.value ?? "2", 10);

    if (!feishu_chat_id || !feishu_app_id || !feishu_app_secret) {
        showToast("请先填写会话 ID、应用 ID 和应用密钥后再进行测试！", "error");
        return;
    }

    showToast("正在发起飞书联通性测试，请稍候...", "info");

    try {
        const res = await fetch(`${API_BASE}/api/settings/test_feishu`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                feishu_chat_id,
                feishu_app_id,
                feishu_app_secret
            })
        });
        const json = await res.json();
        if (json.status === "success") {
            showToast("飞书连接成功！已向您的飞书会话发送测试卡片", "success");
        } else {
            showToast(`测试失败: ${json.message || "未知错误"}`, "error");
        }
    } catch (err) {
        showToast(`测试请求出错: ${err.message}`, "error");
    }
}

// 一键更新全部博主 (提交后跳转至日志中心)
function handleSyncAllClick() {
    showToast("已开始向队列提交全博主同步更新任务...", "info");
    fetch(`${API_BASE}/api/crawl/run?blogger=all`, { method: "POST" })
        .then(res => res.json())
        .then(json => {
            if (json.status === "success" && json.task_id) {
                showToast("全博主同步任务已成功加入队列！正在转至全链路任务中心...", "success");
                setTimeout(() => {
                    switchTab("logs");
                    if (typeof loadLogsPageData === "function") {
                        loadLogsPageData(json.task_id);
                    }
                }, 700);
            } else {
                throw new Error(json.message || "任务创建失败");
            }
        })
        .catch(err => {
            showToast(`同步失败: ${err.message}`, "error");
        });
}

// 立即触发后台数据库扫描转录任务
async function handleTranscribeNowClick() {
    showToast("已向后台发送立即扫描数据库转录指令...", "info");
    try {
        const res = await fetch(`${API_BASE}/api/transcribe/trigger`, { method: "POST" });
        const json = await res.json();
        if (json.status === "success") {
            const count = json.count || 0;
            if (count > 0) {
                showToast(`后台扫描完成！检测到 ${count} 个视频待转录，已启动处理流程，正在转至任务中心...`, "success");
                setTimeout(() => {
                    switchTab("logs");
                    if (typeof loadLogsPageData === "function") {
                        loadLogsPageData();
                    }
                }, 800);
            } else {
                showToast("后台扫描已完成：当前数据库中没有待转录视频直链（所有视频已转录完成或无视频数据）。", "info");
            }
        } else {
            showToast(`唤醒转录失败: ${json.message}`, "error");
        }
    } catch (e) {
        showToast(`请求后端出错: ${e.message}`, "error");
    }
}

// (AI 跨界视野扩展与抖音协议实搜逻辑已拆分至 web/frontend/modules/explore.js)

// 6. 点击“取消全部排队”中止全部排队任务事件
async function handleCancelAllQueuedClick() {
    if (confirm("确定要取消全部排队中的同步任务和视频转录任务吗？(进行中的任务不受影响)")) {
        showToast("正在批量取消排队任务...", "info");
        try {
            const res = await fetch(`${API_BASE}/api/task/cancel-all-queued`, { method: "POST" });
            const json = await res.json();
            if (res.ok) {
                showToast(`✓ 取消成功: ${json.message}`, "success");
                if (typeof loadLogsPageData === "function") loadLogsPageData();
            } else {
                showToast(`取消失败: ${json.detail || "未知异常"}`, "error");
            }
        } catch (err) {
            showToast(`网络请求异常: ${err.message}`, "error");
        }
    }
}

// =========================================================================
// 智能体授权 OAuth 与单视频 AI 拆解前端逻辑 (V2.0 新增)
// =========================================================================

// 1. 触发单视频智能体拆解
async function triggerVideoTeardown(noteId) {
    showToast("正在拉起智能体对该爆款视频进行深度拆解，请稍候...", "info");
    try {
        const res = await fetch(`${API_BASE}/api/hothook/teardown`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ note_id: noteId })
        });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            showToast(json.message, "success");
            setTimeout(() => {
                switchTab("logs");
                if (typeof loadLogsPageData === "function") {
                    loadLogsPageData(json.task_id || null);
                }
            }, 800);
        } else {
            showToast(`拆解失败: ${json.detail || json.message || "未知错误"}`, "error");
        }
    } catch (err) {
        showToast(`请求智能体接口出错: ${err.message}`, "error");
    }
}

// 2. 加载智能体 OAuth 绑定状态与运行模型设置
async function loadOAuthPageData() {
    try {
        runCLIDiagnostics();

        // 1) 读取绑定状态
        const resStatus = await fetch(`${API_BASE}/api/auth/status`);
        const data = await resStatus.json();

        // 2) 读取系统设置中配置的模型信息
        const resSettings = await fetch(`${API_BASE}/api/settings`);
        const settings = await resSettings.json();

        const selectGoogleModel = document.getElementById("select-google-model");
        const inputGoogleModelCustom = document.getElementById("input-google-model-custom");
        populateCliModelSelect(
            selectGoogleModel,
            inputGoogleModelCustom,
            settings.google_models_list || [],
            settings.google_model || "",
            "跟随 agy 内置默认 (自动校验)"
        );

        const selectOpenaiModel = document.getElementById("select-openai-model");
        const inputOpenaiModelCustom = document.getElementById("input-openai-model-custom");
        populateCliModelSelect(
            selectOpenaiModel,
            inputOpenaiModelCustom,
            settings.openai_models_list && settings.openai_models_list.length ? settings.openai_models_list : ["gpt-4o", "gpt-4o-mini", "o1-mini", "o3-mini"],
            settings.openai_model || "gpt-4o",
            "跟随 codex 内置默认"
        );

        // 更新 Google Card 状态
        const googleBadge = document.getElementById("google-status-badge");
        const googleTokenBox = document.getElementById("google-token-box");
        const googleMasked = document.getElementById("google-masked-token");
        const googleDisconnect = document.getElementById("btn-google-disconnect");

        if (data.google_connected) {
            googleBadge.textContent = "已绑定";
            googleBadge.className = "status-badge success";
            googleTokenBox.style.display = "block";
            googleMasked.textContent = data.google_token_masked;
            googleDisconnect.style.display = "block";
        } else {
            googleBadge.textContent = "未绑定";
            googleBadge.className = "status-badge failed";
            googleTokenBox.style.display = "none";
            googleDisconnect.style.display = "none";
        }

        // 更新 OpenAI Card 状态
        const openaiBadge = document.getElementById("openai-status-badge");
        const openaiTokenBox = document.getElementById("openai-token-box");
        const openaiMasked = document.getElementById("openai-masked-token");
        const openaiDisconnect = document.getElementById("btn-openai-disconnect");

        if (data.openai_connected) {
            openaiBadge.textContent = "已绑定";
            openaiBadge.className = "status-badge success";
            openaiTokenBox.style.display = "block";
            openaiMasked.textContent = data.openai_token_masked;
            openaiDisconnect.style.display = "block";
        } else {
            openaiBadge.textContent = "未绑定";
            openaiBadge.className = "status-badge failed";
            openaiTokenBox.style.display = "none";
            openaiDisconnect.style.display = "none";
        }
    } catch (e) {
        showToast("读取智能体绑定状态失败", "error");
    }
}

// 全局终端日志轮询定时器
let googleTerminalPollTimer = null;
let activeTerminals = {}; // provider -> { term, ws }

function extractCleanAuthUrl(streamText, provider) {
    if (!streamText) return null;

    // 1. 彻底清空所有 ANSI 色彩与控制字符
    let text = streamText.replace(/[\u001b\u009b][\[()#;?]*(?:[0-9]{1,4}(?:;[0-9]{0,4})*)?[0-9A-ORZcf-nqry=><]/g, '');
    text = text.replace(/\x1b[^\m]*m/g, '');

    // 2. 匹配 Google OAuth / OpenAI 授权网址的起始位置
    let startIdx = -1;
    if (provider === "google" || text.includes("accounts.google.com")) {
        startIdx = text.indexOf("https://accounts.google.com/o/oauth2/auth?");
    } else {
        startIdx = text.indexOf("https://");
    }

    if (startIdx === -1) return null;

    let sub = text.substring(startIdx);

    // 3. 截取到提示结束语或终端底栏位置
    const endKeywords = ["If you aren't", "authorization code", "If not:", "Shift+up", "shift+up", "paste the", "Enter code", "Navigate", "lines)", "of24lines", "(1–", "(1-"];
    let endIdx = sub.length;
    for (let kw of endKeywords) {
        let pos = sub.indexOf(kw);
        if (pos !== -1 && pos < endIdx) {
            endIdx = pos;
        }
    }
    sub = sub.substring(0, endIdx);

    // 4. 【核心精髓】彻底把这个 URL 中所有的 \r, \n, \t, 空格、双引号、单引号全部删除抹平！
    let cleanUrl = sub.replace(/[\r\n\t\s"'>]+/g, '');

    // 5. 【防御裁切】针对 Google OAuth 链接的 state= 参数精准裁剪（state 仅由 A-Za-z0-9_- 组成，剔除多余的终端底栏杂质）
    if (cleanUrl.includes("state=")) {
        const stateMatch = cleanUrl.match(/(https:\/\/accounts\.google\.com\/o\/oauth2\/auth\?.*?state=([A-Za-z0-9_\-]+))/);
        if (stateMatch) {
            cleanUrl = stateMatch[1];
        }
    }

    // 6. 校验：如果是 Google 链接，必须等到 state= 接收完整，避免捕获半截
    if (provider === "google" && !cleanUrl.includes("state=")) {
        return null;
    }

    return cleanUrl;
}

// 3. 开启网页交互式终端登录 (通过 xterm.js + PTY WebSocket 双向传输)
async function startTerminalAuth(provider) {
    const container = document.getElementById(`${provider}-terminal-container`);
    const killBtn = document.getElementById(`btn-${provider}-terminal-kill`);

    if (!container) return;
    container.style.display = "block";
    container.innerHTML = ""; // 清空之前的内容
    killBtn.style.display = "inline-block";

    const initialUrlBanner = document.getElementById(`${provider}-terminal-url-banner`);
    if (initialUrlBanner) initialUrlBanner.style.display = "none";

    // 初始化 xterm.js
    const term = new Terminal({
        cursorBlink: true,
        cursorStyle: "block",
        theme: {
            background: "#1a1a1a",
            foreground: "#f0f0f0",
            cursor: "#00ff00"
        }
    });

    // 载入 FitAddon 使得终端自适应宽度和高度，不被挤压
    const fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);

    term.open(container);

    // 延时进行适配以保证 DOM 彻底渲染完毕，并自动聚焦以接受键盘输入
    setTimeout(() => {
        try {
            fitAddon.fit();
            term.focus();
        } catch (e) {
            console.error("Fit terminal failed:", e);
        }
    }, 100);

    // 绑定点击事件：点击容器内任何地方都强制聚焦终端，以便随时输入
    container.addEventListener("click", () => {
        term.focus();
    });

    term.write("[System] 正在连接 PTY 伪终端...\r\n");

    // 建立 WebSocket 连接
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const host = window.location.host;
    const wsUrl = `${protocol}//${host}/api/auth/terminal/ws?provider=${provider}`;
    const ws = new WebSocket(wsUrl);

    activeTerminals[provider] = { term, ws };

    const codeRow = document.getElementById(`${provider}-terminal-code-row`);
    const codeInput = document.getElementById(`input-${provider}-terminal-code`);
    const codeBtn = document.getElementById(`btn-${provider}-submit-code`);

    if (codeRow) codeRow.style.display = "flex";
    if (codeInput) codeInput.value = "";

    const sendCodeToTerminal = () => {
        if (!codeInput) return;
        const code = codeInput.value.trim();
        if (!code) {
            showToast("请先粘贴或输入 Authorization Code", "warning");
            return;
        }
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(code + "\r");
            showToast("✅ 已成功回传 Authorization Code 到终端！", "success");
            codeInput.value = "";
        } else {
            showToast("终端会话已断开，无法发送", "error");
        }
    };

    if (codeBtn) {
        codeBtn.onclick = sendCodeToTerminal;
    }
    if (codeInput) {
        codeInput.onkeydown = (e) => {
            if (e.key === "Enter") {
                e.preventDefault();
                sendCodeToTerminal();
            }
        };
    }

    // 兜底粘贴逻辑：如果通过键盘 Ctrl+V 或右键向黑框容器粘贴，自动捕获并加上回车发送
    container.addEventListener("paste", (e) => {
        e.preventDefault();
        const clipboardData = e.clipboardData || window.clipboardData;
        const text = clipboardData ? clipboardData.getData("text") : "";
        if (text && ws.readyState === WebSocket.OPEN) {
            const cleanText = text.trim();
            ws.send(cleanText + "\r");
            showToast("已自动将剪贴板内容回传至终端", "info");
        }
    });

    let rawAccumulatedStream = "";
    const urlBanner = document.getElementById(`${provider}-terminal-url-banner`);
    const urlLink = document.getElementById(`${provider}-terminal-url-link`);

    ws.onmessage = (event) => {
        term.write(event.data);

        // 积累流式文本并去除 ANSI 转义序列
        rawAccumulatedStream += event.data;

        // 使用多行精确实时提取函数
        const cleanUrl = extractCleanAuthUrl(rawAccumulatedStream, provider);

        if (cleanUrl) {
            if (urlBanner && urlLink && urlLink.href !== cleanUrl) {
                urlLink.href = cleanUrl;
                urlBanner.style.display = "block";
                showToast("🔗 成功捕捉 100% 完整无损授权 URL！点击按钮直接跳转", "success");
            }
        }
    };

    term.onData((data) => {
        if (ws.readyState === WebSocket.OPEN) {
            ws.send(data);
        }
    });

    ws.onclose = () => {
        term.write("\r\n[System] 终端会话已断开连接。\r\n");
        killBtn.style.display = "none";
        if (codeRow) codeRow.style.display = "none";
        delete activeTerminals[provider];
        // 探测进程结束 2 秒后刷新绑定状态
        setTimeout(loadOAuthPageData, 2000);
    };

    ws.onerror = (err) => {
        term.write(`\r\n[System Error] 连接出现异常: ${err.message || "连接失败"}\r\n`);
    };
}

// 3.9. 强杀终端进程并断开连接
async function killTerminalAuth(provider) {
    const session = activeTerminals[provider];
    try {
        // 请求后端强杀
        await fetch(`${API_BASE}/api/auth/terminal/kill?provider=${provider}`, { method: "POST" });
        if (session && session.ws) {
            session.ws.close();
        }
        showToast("终端会话已成功中止", "info");
    } catch (e) {
        showToast("中止终端会话失败", "error");
    }
}


// 5. 通过直接输入 Token 绑定 (方案 B 备用)
async function bindOAuthToken(provider) {
    const tokenInput = document.getElementById(`input-${provider}-token`);
    const token = tokenInput.value.trim();
    if (!token) {
        showToast("请输入 Token 内容！", "error");
        return;
    }

    try {
        const res = await fetch(`${API_BASE}/api/auth/exchange`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ provider, token })
        });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            showToast(json.message, "success");
            tokenInput.value = "";
            loadOAuthPageData();
        } else {
            showToast(`保存 Token 失败: ${json.detail || "接口报错"}`, "error");
        }
    } catch (e) {
        showToast("保存接口连接失败", "error");
    }
}

// 6. 断开智能体账号绑定
async function disconnectOAuth(provider) {
    if (!confirm(`确定要断开与 ${provider === 'google' ? 'Google' : 'OpenAI'} 智能体的授权绑定吗？`)) {
        return;
    }
    try {
        const res = await fetch(`${API_BASE}/api/auth/disconnect`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ provider })
        });
        if (res.ok) {
            showToast(`已断开与 ${provider} 智能体的授权绑定`, "success");
            loadOAuthPageData();
        } else {
            showToast("解绑失败", "error");
        }
    } catch (e) {
        showToast("请求解绑接口失败", "error");
    }
}

// =========================================================================
// 7. 智能体 CLI 诊断与一键安装前端控制逻辑 (V2.1 新增)
// =========================================================================
let cliInstallPollTimer = null;

// 运行环境诊断自检
async function runCLIDiagnostics() {
    try {
        const res = await fetch(`${API_BASE}/api/auth/cli/status`);
        const data = await res.json();
        if (res.ok && data.status === "success") {
            // 渲染 Google CLI 状态
            const googleStatus = document.getElementById("google-diag-status");
            const googlePath = document.getElementById("google-diag-path");
            const googleVersion = document.getElementById("google-diag-version");
            const googleInstallBtn = document.getElementById("btn-google-cli-install");
            const googleUpgradeBtn = document.getElementById("btn-google-cli-upgrade");

            googlePath.textContent = data.google.path;
            googleVersion.textContent = data.google.version;
            if (data.google.installed) {
                googleStatus.textContent = "已就绪";
                googleStatus.className = "status-badge success";
                googleInstallBtn.style.display = "none";
                if (googleUpgradeBtn) googleUpgradeBtn.style.display = "inline-block";
            } else {
                googleStatus.textContent = "未安装";
                googleStatus.className = "status-badge failed";
                googleInstallBtn.style.display = "inline-block";
                if (googleUpgradeBtn) googleUpgradeBtn.style.display = "none";
            }

            // 渲染 OpenAI CLI 状态
            const openaiStatus = document.getElementById("openai-diag-status");
            const openaiPath = document.getElementById("openai-diag-path");
            const openaiVersion = document.getElementById("openai-diag-version");
            const openaiInstallBtn = document.getElementById("btn-openai-cli-install");
            const openaiUpgradeBtn = document.getElementById("btn-openai-cli-upgrade");

            openaiPath.textContent = data.openai.path;
            openaiVersion.textContent = data.openai.version;
            if (data.openai.installed) {
                openaiStatus.textContent = "已就绪";
                openaiStatus.className = "status-badge success";
                openaiInstallBtn.style.display = "none";
                if (openaiUpgradeBtn) openaiUpgradeBtn.style.display = "inline-block";
            } else {
                openaiStatus.textContent = "未安装";
                openaiStatus.className = "status-badge failed";
                openaiInstallBtn.style.display = "inline-block";
                if (openaiUpgradeBtn) openaiUpgradeBtn.style.display = "none";
            }
        }
    } catch (e) {
        console.error("执行 CLI 环境诊断失败:", e);
    }
}

// 检查 CLI 线上最新版本（仅检查，不触发下载）
async function checkCLIVersions() {
    const btn = document.getElementById("btn-cli-check-updates");
    const gLatestEl = document.getElementById("google-diag-latest");
    const oLatestEl = document.getElementById("openai-diag-latest");

    if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ 检查中...";
    }
    if (gLatestEl) { gLatestEl.textContent = "检测中..."; gLatestEl.style.color = "var(--ink-secondary)"; }
    if (oLatestEl) { oLatestEl.textContent = "检测中..."; oLatestEl.style.color = "var(--ink-secondary)"; }

    try {
        const res = await fetch(`${API_BASE}/api/auth/cli/check-updates`);
        const data = await res.json();
        if (!res.ok || data.status !== "success") {
            showToast(`版本检查失败: ${data.detail || "接口异常"}`, "error");
            return;
        }

        const renderLatest = (el, info) => {
            if (!el || !info) return;
            if (info.error && !info.latest) {
                el.textContent = `(检查失败: ${info.error})`;
                el.style.color = "var(--ink-tertiary)";
            } else if (!info.installed) {
                el.textContent = info.latest ? `(最新: ${info.latest})` : "";
                el.style.color = "var(--ink-secondary)";
            } else if (info.has_update) {
                el.textContent = `⬆ 有新版本: ${info.latest}`;
                el.style.color = "var(--accent-primary)";
                el.style.fontWeight = "bold";
            } else if (info.latest) {
                el.textContent = `✓ 已是最新 (${info.latest})`;
                el.style.color = "#4a8a5f";
                el.style.fontWeight = "normal";
            } else {
                el.textContent = "";
            }
        };

        renderLatest(gLatestEl, data.google);
        renderLatest(oLatestEl, data.openai);

        const updates = [];
        if (data.google?.has_update) updates.push(`Google CLI (${data.google.current} → ${data.google.latest})`);
        if (data.openai?.has_update) updates.push(`OpenAI Codex (${data.openai.current} → ${data.openai.latest})`);
        if (updates.length > 0) {
            showToast(`🔔 发现可更新版本：${updates.join("，")}`, "info");
        } else {
            showToast("✓ 当前已安装的 CLI 均为最新版本", "success");
        }
    } catch (e) {
        showToast(`检查版本异常: ${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "🔄 检查版本更新";
        }
    }
}

// 触发一键安装或更新升级
async function triggerCLIInstall(provider, mode = "install") {
    const providerName = provider === "google" ? "Google Antigravity" : "OpenAI Codex";
    const actionLabel = mode === "upgrade" ? "更新升级" : "自动化部署安装";
    const confirmMsg = mode === "upgrade"
        ? `确定要将 ${providerName} CLI 更新升级到最新版本吗？`
        : `确定要启动 ${providerName} CLI 客户端的自动化部署安装吗？\n\n如果在容器/Linux 环境中，这会自动下载并补全 Node.js、NPM 等运行基建，需要一定的时间。`;

    if (!confirm(confirmMsg)) {
        return;
    }

    const consoleBox = document.getElementById("cli-installer-console");
    const logBox = document.getElementById("cli-installer-logs-view");

    consoleBox.style.display = "block";
    logBox.textContent = `[System] 正在拉起后台${actionLabel}线程，请稍候...\n`;

    try {
        const res = await fetch(`${API_BASE}/api/auth/cli/install`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ provider, mode })
        });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            showToast(`后台${actionLabel}任务已拉起，正在实时监视进度！`, "info");
            if (cliInstallPollTimer) clearInterval(cliInstallPollTimer);
            cliInstallPollTimer = setInterval(pollCLIInstallLogs, 1000);
        } else {
            showToast(`拉起${actionLabel}任务失败: ${json.detail || "未知异常"}`, "error");
        }
    } catch (err) {
        showToast(`网络请求异常: ${err.message}`, "error");
    }
}

// 轮询安装日志
async function pollCLIInstallLogs() {
    const logBox = document.getElementById("cli-installer-logs-view");
    const spinner = document.getElementById("cli-installer-spinner");

    try {
        const res = await fetch(`${API_BASE}/api/auth/cli/install-logs`);
        const data = await res.json();
        if (res.ok && data.status === "success") {
            logBox.textContent = data.logs;
            logBox.scrollTop = logBox.scrollHeight;

            if (data.is_running) {
                spinner.style.display = "inline";
            } else {
                spinner.style.display = "none";
                clearInterval(cliInstallPollTimer);
                cliInstallPollTimer = null;
                showToast("智能体 CLI 安装部署阶段结束", "success");
                // 自动刷新诊断环境
                runCLIDiagnostics();
            }
        }
    } catch (e) {
        console.error("获取安装进度日志失败:", e);
    }
}

// 加载抖音协议库状态
function renderDouyinSpiderStatus(data) {
    const badge = document.getElementById("spider-update-badge");
    const meta = document.getElementById("spider-update-meta");
    if (!badge || !meta) return;

    if (!data.installed) {
        badge.textContent = "未安装";
        badge.className = "status-badge failed";
    } else if (data.has_update) {
        badge.textContent = "🔔 发现新版本";
        badge.className = "status-badge running";
    } else if (data.error) {
        badge.textContent = "检测异常";
        badge.className = "status-badge queued";
    } else {
        badge.textContent = "已是最新";
        badge.className = "status-badge success";
    }

    const errPart = data.error ? ` | ⚠️ ${data.error}` : "";
    meta.textContent = `本地版本：${data.local_short || "-"} (${data.local_date || "无提交时间"}) | 上游最新：${data.remote_short || "-"} | 上次检测：${data.last_checked_at || "尚未检测"}（每24小时自动检测）${errPart}`;
}

async function loadDouyinSpiderStatus() {
    try {
        const res = await fetch(`${API_BASE}/api/douyin/spider/status`);
        const data = await res.json();
        if (res.ok) renderDouyinSpiderStatus(data);
    } catch (e) {
        console.error("加载抖音协议库状态失败:", e);
    }
}

async function checkDouyinSpiderUpdate() {
    const btn = document.getElementById("btn-spider-check-update");
    if (btn) { btn.disabled = true; btn.textContent = "⏳ 检测中..."; }
    try {
        const res = await fetch(`${API_BASE}/api/douyin/spider/check`, { method: "POST" });
        const data = await res.json();
        renderDouyinSpiderStatus(data);
        if (data.error) {
            showToast(`检测失败: ${data.error}`, "error");
        } else if (data.has_update) {
            showToast(`🔔 发现 DouYin_Spider 新版本 (${data.remote_short})，可点击更新！`, "info");
        } else {
            showToast(`✓ 抖音协议库 (${data.local_short}) 已是最新版本`, "success");
        }
    } catch (e) {
        showToast(`检测异常: ${e.message}`, "error");
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = "🔍 立即检测更新"; }
    }
}

async function triggerDouyinSpiderUpdate() {
    if (!confirm("确定要从 GitHub 拉取最新的 DouYin_Spider 抖音协议库代码吗？")) return;
    const btn = document.getElementById("btn-spider-do-update");
    if (btn) { btn.disabled = true; btn.textContent = "⏳ 正在更新..."; }
    showToast("正在拉取上游最新抖音协议库，请稍候...", "info");
    try {
        const res = await fetch(`${API_BASE}/api/douyin/spider/update`, { method: "POST" });
        const json = await res.json();
        if (res.ok && json.status === "success") {
            if (json.data) renderDouyinSpiderStatus(json.data);
            showToast(`🎉 ${json.message || "抖音协议库更新成功！"}`, "success");
        } else {
            showToast(`更新失败: ${json.detail || "未知错误"}`, "error");
        }
    } catch (e) {
        showToast(`更新请求异常: ${e.message}`, "error");
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = "⬆ 更新抖音协议库"; }
    }
}

// 通用剪贴板复制工具函数 (同时兼容 HTTPS 极速 API 与 HTTP 非安全上下文)
function copyTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        return navigator.clipboard.writeText(text);
    } else {
        return new Promise((resolve, reject) => {
            try {
                const textArea = document.createElement("textarea");
                textArea.value = text;
                textArea.style.position = "fixed";
                textArea.style.left = "-999999px";
                textArea.style.top = "-999999px";
                document.body.appendChild(textArea);
                textArea.focus();
                textArea.select();
                const successful = document.execCommand('copy');
                document.body.removeChild(textArea);
                if (successful) {
                    resolve();
                } else {
                    reject(new Error("浏览器退化复制失败"));
                }
            } catch (err) {
                reject(err);
            }
        });
    }
}

// API 文档页面复制 Base URL 绑定
document.addEventListener("DOMContentLoaded", () => {
    const btnCopyApiBaseUrl = document.getElementById("btn-copy-api-base-url");
    if (btnCopyApiBaseUrl) {
        btnCopyApiBaseUrl.addEventListener("click", () => {
            const baseUrl = window.location.origin;
            copyTextToClipboard(baseUrl).then(() => {
                showToast(`已复制 Base URL: ${baseUrl}`, "success");
            }).catch(err => {
                showToast("复制失败: " + err, "error");
            });
        });
    }

    const btnReloadApiDocs = document.getElementById("btn-reload-api-docs");
    if (btnReloadApiDocs) {
        btnReloadApiDocs.addEventListener("click", () => {
            loadApiDocsPageData(true);
        });
    }
});

// ==========================================================
// API 文档页面渲染逻辑
// ==========================================================
let apiDocsLoaded = false;

async function loadApiDocsPageData(forceReload = false) {
    if (window.ApiDocsUI && typeof window.ApiDocsUI.initOrRefresh === "function") {
        await window.ApiDocsUI.initOrRefresh(forceReload);
        return;
    }
    const baseUrlEl = document.getElementById("api-docs-base-url");
    const contentEl = document.getElementById("api-docs-content");
    const tocEl = document.getElementById("api-docs-toc");
    if (!contentEl || !tocEl) return;

    const currentOrigin = window.location.origin;
    if (baseUrlEl) baseUrlEl.textContent = currentOrigin;

    if (apiDocsLoaded && !forceReload) {
        return;
    }

    contentEl.innerHTML = `<div class="api-docs-loading">正在加载 API 文档...</div>`;
    tocEl.innerHTML = `<div class="api-docs-loading">正在生成目录...</div>`;

    try {
        const res = await fetch(`${API_BASE}/api/docs/markdown`);
        if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
        }
        const data = await res.json();
        let mdText = data.content || "";

        // 将文档中的默认示例地址替换为当前实际访问地址
        mdText = mdText.replace(/http:\/\/192\.168\.110\.30:8899/g, currentOrigin);

        if (typeof marked !== "undefined" && typeof marked.parse === "function") {
            contentEl.innerHTML = marked.parse(mdText);
        } else {
            contentEl.textContent = mdText;
        }

        enhanceApiDocsContent(contentEl, tocEl);
        apiDocsLoaded = true;
        if (forceReload) {
            showToast("API 文档已刷新", "success");
        }
    } catch (err) {
        console.error("加载 API 文档失败:", err);
        contentEl.innerHTML = `<div class="api-docs-error">加载 API 文档失败：${err.message}</div>`;
        tocEl.innerHTML = `<div class="api-docs-loading">暂无目录</div>`;
    }
}

function enhanceApiDocsContent(contentEl, tocEl) {
    // 1. 高亮 HTTP 方法关键字 (GET / POST / PUT / DELETE)
    contentEl.querySelectorAll("li code, p code").forEach(codeEl => {
        const text = codeEl.textContent.trim();
        if (/^(GET|POST|PUT|DELETE|PATCH)$/.test(text)) {
            codeEl.classList.add("http-method-badge", `method-${text.toLowerCase()}`);
        }
    });

    // 2. 美化 GitHub 风格的 > [!TIP] / [!NOTE] / [!WARNING] 引用块
    contentEl.querySelectorAll("blockquote").forEach(bq => {
        const html = bq.innerHTML;
        const match = html.match(/\[!(TIP|NOTE|IMPORTANT|WARNING|CAUTION)\]/i);
        if (match) {
            const kind = match[1].toUpperCase();
            bq.classList.add("api-docs-callout", `callout-${kind.toLowerCase()}`);
            bq.innerHTML = html.replace(
                /\[!(TIP|NOTE|IMPORTANT|WARNING|CAUTION)\]\s*(<br\s*\/?>)?/i,
                `<span class="callout-badge">${kind}</span> `
            );
        }
    });

    // 3. 为代码块添加右上角「复制」按钮
    contentEl.querySelectorAll("pre").forEach(preEl => {
        const codeEl = preEl.querySelector("code");
        if (!codeEl) return;

        const wrapper = document.createElement("div");
        wrapper.className = "api-code-block-wrapper";
        preEl.parentNode.insertBefore(wrapper, preEl);
        wrapper.appendChild(preEl);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "api-code-copy-btn";
        copyBtn.textContent = "复制";
        copyBtn.addEventListener("click", () => {
            copyTextToClipboard(codeEl.textContent).then(() => {
                copyBtn.textContent = "已复制";
                setTimeout(() => { copyBtn.textContent = "复制"; }, 1500);
            }).catch(err => {
                showToast("复制失败: " + err, "error");
            });
        });
        wrapper.appendChild(copyBtn);
    });

    // 4. 提取 h2 / h3 生成左侧目录锚点
    const headings = contentEl.querySelectorAll("h2, h3");
    tocEl.innerHTML = "";
    if (headings.length === 0) {
        tocEl.innerHTML = `<div class="api-docs-loading">暂无目录</div>`;
        return;
    }

    headings.forEach((heading, index) => {
        const slug = `api-doc-sec-${index}`;
        heading.id = slug;

        const link = document.createElement("a");
        link.href = `#${slug}`;
        link.className = heading.tagName === "H2" ? "toc-item toc-h2" : "toc-item toc-h3";
        link.textContent = heading.textContent;
        link.addEventListener("click", (e) => {
            e.preventDefault();
            tocEl.querySelectorAll(".toc-item").forEach(item => item.classList.remove("active"));
            link.classList.add("active");
            heading.scrollIntoView({ behavior: "smooth", block: "start" });
        });
        tocEl.appendChild(link);
    });
}


