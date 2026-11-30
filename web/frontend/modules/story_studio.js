/**
 * web/frontend/modules/story_studio.js
 * 核心职责：「故事框架与素材工坊」前端交互模块（替代旧版“思维模型”页）。
 * 主要功能：
 * 1. 01 · 作品信息：对标爆款选片直拆台（按对标账号 / 全部账号、天数、最低点赞、视频时长、排序筛选），支持显式选择执行引擎（本地 agy/codex CLI 或 OpenAI API）及指定模型，点击作品直接「先拉片 → 再抽离骨架」。
 * 2. 02 · 爆款框架：默认展示精简概览卡片网格，点击卡片进入图 2 同款完整 4 列槽位详情页（并支持拉片报告 4 视图弹窗、编辑、删除及一键去融合）。
 * 3. 03 · 故事素材库：「一卡双层」设计（完整故事/情节片段保留可读原文 + 5维 AI 可提取要素），支持列表概览、点击进入双栏详情编辑与 AI 要素提炼、多选带入融合工坊。
 * 4. 04 · 融合改编工坊：可选固定框架或「自由重组」× 多条素材自由分配取材角色（主底本/人物/道具/冲突/金句/混融）× 视角变体 → 生成槽位大纲 → 扩写完整剧本。
 */

(function () {
    const MATERIAL_TYPE_LABELS = {
        story_seed: "故事种子",
        full_story: "完整故事",
        snippet: "情节片段",
        story_prototype: "完整故事",
        character_setup: "片段·人设",
        prop_symbol: "片段·道具",
        conflict_beat: "片段·冲突",
        golden_line: "片段·金句",
    };

    const ELEMENT_META = [
        { key: "characters", label: "👤 人物关系", placeholder: "每行一条，如：保洁父亲（隐忍怕给孩子丢脸）" },
        { key: "settings", label: "🌆 场景氛围", placeholder: "每行一条，如：雨夜大厂写字楼门口" },
        { key: "props", label: "🔑 信物道具", placeholder: "每行一条，如：5块钱热烤红薯 / 防滑劳保鞋" },
        { key: "conflicts", label: "⚡ 冲突转折", placeholder: "每行一条，如：父亲假装加班实则躲在保洁间" },
        { key: "quotes", label: "💬 高光金句", placeholder: "每行一条，如：你是我站在这栋楼里最大的底气" },
    ];

    const MATERIAL_ROLE_OPTIONS = [
        { value: "auto_blend", label: "自由混融（全部要素）" },
        { value: "main_story", label: "主故事底本（情节主线）" },
        { value: "characters", label: "只取人物与关系" },
        { value: "props", label: "只取信物道具" },
        { value: "conflicts", label: "只取冲突桥段" },
        { value: "quotes", label: "只取高光金句" },
    ];

    const state = {
        initialized: false,
        activeSubTab: "works", // works | frameworks | materials | fusion
        frameworks: [],
        materials: [],
        fusions: [],
        accounts: [],
        benchmarkBloggers: [],
        benchmarkWorks: [],
        benchOffset: 0,
        benchLimit: 20,
        benchTotal: 0,
        benchHasMore: false,
        benchLoading: false,
        benchRequestSeq: 0,
        benchObserver: null,
        enginesMeta: null,
        summary: null,
        selectedFwTag: "all",
        fwSearch: "",
        activeFrameworkId: null,
        selectedMatOrigin: "all",
        selectedMatTag: "all",
        matSearch: "",
        activeMaterialId: null,
        materialDetailEditing: false,
        selectedMaterialIds: new Set(),
        materialRoles: {},
        brainstormSeeds: [],
        activeFusion: null,
        scriptEditMode: false,
        editingFrameworkId: null,
        activeForensicFw: null,
        activeForensicTab: "report",
    };

    function _esc(str) {
        return String(str ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    function _toast(msg, type = "info") {
        if (typeof showToast === "function") {
            showToast(msg, type);
        } else {
            console.log(`[StoryStudio:${type}] ${msg}`);
        }
    }

    function _renderMd(md) {
        const text = String(md || "");
        if (typeof marked !== "undefined" && typeof marked.parse === "function") {
            return marked.parse(text);
        }
        return `<pre style="white-space:pre-wrap;font-family:var(--font-sans);">${_esc(text)}</pre>`;
    }

    function _highlightVars(text) {
        const escaped = _esc(text || "");
        return escaped.replace(/\{([^{}]+)\}/g, '<span class="ss-var-token">{$1}</span>');
    }

    function _formatDuration(sec) {
        const s = Number(sec || 0);
        if (!s || s <= 0) return "—";
        const m = Math.floor(s / 60);
        const r = Math.floor(s % 60);
        return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
    }

    async function _api(url, opts = {}) {
        const res = await fetch(url, opts);
        let data = null;
        try {
            data = await res.json();
        } catch (e) {
            data = null;
        }
        if (!res.ok) {
            const detail = (data && (data.detail || data.message)) || `HTTP ${res.status}`;
            throw new Error(detail);
        }
        return data;
    }

    async function _pollJob(jobId, onProgress) {
        while (true) {
            const resp = await _api(`/api/story-studio/jobs/${encodeURIComponent(jobId)}`);
            const job = resp.data || {};
            if (typeof onProgress === "function") {
                onProgress(job);
            }
            if (job.status === "success") {
                return job;
            }
            if (job.status === "failed") {
                throw new Error(job.error || job.step || "任务执行失败");
            }
            await new Promise((r) => setTimeout(r, 1500));
        }
    }

    // ----------------------------------------------------------
    // 初始化与事件绑定
    // ----------------------------------------------------------

    function bindEventsOnce() {
        if (state.initialized) return;
        state.initialized = true;

        document.querySelectorAll("[data-ss-subtab]").forEach((btn) => {
            btn.addEventListener("click", () => {
                switchSubTab(btn.getAttribute("data-ss-subtab"));
            });
        });

        // 引擎与模型联动
        const exEng = document.getElementById("ss-extract-engine");
        if (exEng) {
            exEng.addEventListener("change", () => syncModelSelect("ss-extract-engine", "ss-extract-model", "ss-extract-engine-hint"));
        }
        const exMod = document.getElementById("ss-extract-model");
        if (exMod) {
            exMod.addEventListener("change", () => syncModelSelect("ss-extract-engine", "ss-extract-model", "ss-extract-engine-hint"));
        }
        const fusEng = document.getElementById("ss-fusion-engine");
        if (fusEng) {
            fusEng.addEventListener("change", () => syncModelSelect("ss-fusion-engine", "ss-fusion-model"));
        }
        const bsEng = document.getElementById("ss-bs-engine");
        if (bsEng) {
            bsEng.addEventListener("change", () => syncModelSelect("ss-bs-engine", "ss-bs-model"));
        }
        const matAiEng = document.getElementById("ss-mat-ai-engine");
        if (matAiEng) {
            matAiEng.addEventListener("change", () => syncModelSelect("ss-mat-ai-engine", "ss-mat-ai-model"));
        }
        const btnRefreshEng = document.getElementById("ss-btn-refresh-engines");
        if (btnRefreshEng) {
            btnRefreshEng.addEventListener("click", () => loadEngines(true));
        }

        // 手工新建框架 & 返回框架列表
        const btnManualFw = document.getElementById("ss-btn-new-manual-fw");
        if (btnManualFw) {
            btnManualFw.addEventListener("click", () => openFrameworkEditModal(null));
        }
        const btnBackFw = document.getElementById("ss-btn-back-fw-grid");
        if (btnBackFw) {
            btnBackFw.addEventListener("click", () => closeFrameworkDetail());
        }

        // 对标选片筛选条监听
        ["ss-bench-blogger", "ss-bench-days", "ss-bench-min-likes", "ss-bench-duration", "ss-bench-sort"].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.addEventListener("change", () => loadBenchmarkWorks(true));
        });

        let benchSearchTimer = null;
        const benchSearch = document.getElementById("ss-bench-search");
        if (benchSearch) {
            benchSearch.addEventListener("input", () => {
                clearTimeout(benchSearchTimer);
                benchSearchTimer = setTimeout(() => loadBenchmarkWorks(true), 280);
            });
        }

        initBenchmarkLazyObserver();

        const btnRefreshBench = document.getElementById("ss-btn-refresh-bench");
        if (btnRefreshBench) {
            btnRefreshBench.addEventListener("click", () => loadBenchmarkWorks());
        }

        // 框架库搜索防抖
        let fwTimer = null;
        const fwSearch = document.getElementById("ss-fw-search");
        if (fwSearch) {
            fwSearch.addEventListener("input", (e) => {
                clearTimeout(fwTimer);
                fwTimer = setTimeout(() => {
                    state.fwSearch = e.target.value || "";
                    loadFrameworks();
                }, 280);
            });
        }

        // 素材搜索防抖
        let matTimer = null;
        const matSearch = document.getElementById("ss-mat-search");
        if (matSearch) {
            matSearch.addEventListener("input", (e) => {
                clearTimeout(matTimer);
                matTimer = setTimeout(() => {
                    state.matSearch = e.target.value || "";
                    loadMaterials();
                }, 280);
            });
        }

        document.querySelectorAll("[data-ss-mat-origin]").forEach((btn) => {
            btn.addEventListener("click", () => {
                document.querySelectorAll("[data-ss-mat-origin]").forEach((b) => b.classList.remove("active"));
                btn.classList.add("active");
                state.selectedMatOrigin = btn.getAttribute("data-ss-mat-origin") || "all";
                loadMaterials();
            });
        });

        const btnToggleBrainstorm = document.getElementById("ss-btn-toggle-brainstorm");
        if (btnToggleBrainstorm) {
            btnToggleBrainstorm.addEventListener("click", () => {
                const box = document.getElementById("ss-seed-brainstorm-panel");
                if (box) {
                    const willShow = box.style.display === "none";
                    box.style.display = willShow ? "block" : "none";
                    if (willShow) renderBrainstormSelectors();
                }
            });
        }

        const btnRunBrainstorm = document.getElementById("ss-btn-run-brainstorm");
        if (btnRunBrainstorm) {
            btnRunBrainstorm.addEventListener("click", handleBrainstormSeeds);
        }

        const btnBackMatGrid = document.getElementById("ss-btn-back-mat-grid");
        if (btnBackMatGrid) {
            btnBackMatGrid.addEventListener("click", () => closeMaterialDetail());
        }

        const btnMatDetailFusion = document.getElementById("ss-btn-mat-detail-to-fusion");
        if (btnMatDetailFusion) {
            btnMatDetailFusion.addEventListener("click", () => {
                if (state.activeMaterialId) {
                    addMaterialToRecipe(state.activeMaterialId);
                    switchSubTab("fusion");
                }
            });
        }

        const btnDelMatDetail = document.getElementById("ss-btn-del-mat-detail");
        if (btnDelMatDetail) {
            btnDelMatDetail.addEventListener("click", () => {
                if (state.activeMaterialId) deleteMaterialById(state.activeMaterialId);
            });
        }

        const btnToggleMatForm = document.getElementById("ss-btn-toggle-mat-form");
        if (btnToggleMatForm) {
            btnToggleMatForm.addEventListener("click", () => {
                const box = document.getElementById("ss-mat-create-panel");
                if (box) box.style.display = box.style.display === "none" ? "block" : "none";
            });
        }

        const btnAiOrgMat = document.getElementById("ss-btn-ai-organize-mat");
        if (btnAiOrgMat) btnAiOrgMat.addEventListener("click", handleAiOrganizeMaterial);

        const matManualForm = document.getElementById("ss-mat-manual-form");
        if (matManualForm) matManualForm.addEventListener("submit", handleManualMaterialSubmit);

        const btnSendToFusion = document.getElementById("ss-btn-go-fusion-with-mats");
        if (btnSendToFusion) btnSendToFusion.addEventListener("click", () => switchSubTab("fusion"));

        const btnClearSelMats = document.getElementById("ss-btn-clear-selected-mats");
        if (btnClearSelMats) {
            btnClearSelMats.addEventListener("click", () => {
                state.selectedMaterialIds.clear();
                state.materialRoles = {};
                renderMaterialsList();
                renderFusionConfigPanel();
            });
        }

        // 融合工坊控件
        const fwSelect = document.getElementById("ss-fusion-fw-select");
        if (fwSelect) fwSelect.addEventListener("change", onFusionFrameworkChanged);

        const btnGenOutline = document.getElementById("ss-btn-generate-outline");
        if (btnGenOutline) btnGenOutline.addEventListener("click", handleGenerateFusionOutline);

        const btnGenScript = document.getElementById("ss-btn-generate-script");
        if (btnGenScript) btnGenScript.addEventListener("click", handleGenerateFusionScript);

        const btnCopyScript = document.getElementById("ss-btn-copy-script");
        if (btnCopyScript) btnCopyScript.addEventListener("click", handleCopyFusionScript);

        const btnToggleEditScript = document.getElementById("ss-btn-toggle-edit-script");
        if (btnToggleEditScript) btnToggleEditScript.addEventListener("click", toggleScriptEditMode);

        const btnSaveScript = document.getElementById("ss-btn-save-script");
        if (btnSaveScript) btnSaveScript.addEventListener("click", handleSaveFusionEdits);

        // 框架编辑弹窗
        const fwModalClose = document.getElementById("ss-fw-modal-close");
        if (fwModalClose) fwModalClose.addEventListener("click", closeFrameworkEditModal);

        const fwModalAddSlot = document.getElementById("ss-fw-modal-add-slot");
        if (fwModalAddSlot) fwModalAddSlot.addEventListener("click", () => appendFrameworkEditSlotRow({}));

        const fwModalForm = document.getElementById("ss-fw-edit-form");
        if (fwModalForm) fwModalForm.addEventListener("submit", handleSaveFrameworkModal);

        // 拉片报告弹窗
        const forensicClose = document.getElementById("ss-forensic-modal-close");
        if (forensicClose) forensicClose.addEventListener("click", closeForensicModal);

        document.querySelectorAll("[data-forensic-tab]").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.activeForensicTab = btn.getAttribute("data-forensic-tab") || "report";
                document.querySelectorAll("[data-forensic-tab]").forEach((b) => {
                    b.classList.toggle("active", b.getAttribute("data-forensic-tab") === state.activeForensicTab);
                });
                renderForensicTabBody();
            });
        });

        const lightbox = document.getElementById("ss-image-lightbox");
        if (lightbox) {
            lightbox.addEventListener("click", () => {
                lightbox.style.display = "none";
            });
        }
    }

    function switchSubTab(subTab) {
        state.activeSubTab = subTab || "works";
        document.querySelectorAll("[data-ss-subtab]").forEach((btn) => {
            btn.classList.toggle("active", btn.getAttribute("data-ss-subtab") === state.activeSubTab);
        });
        document.querySelectorAll(".ss-subview").forEach((sec) => {
            sec.classList.toggle("active", sec.id === `ss-subview-${state.activeSubTab}`);
        });

        if (state.activeSubTab === "works") {
            loadBenchmarkWorks();
        } else if (state.activeSubTab === "frameworks") {
            loadFrameworks();
        } else if (state.activeSubTab === "materials") {
            Promise.all([loadMaterials(), loadFrameworks(false), loadAccounts()]).then(() => {
                renderBrainstormSelectors();
            });
        } else if (state.activeSubTab === "fusion") {
            Promise.all([loadFrameworks(false), loadMaterials(false), loadFusions(), loadAccounts()]).then(() => {
                renderFusionConfigPanel();
                renderFusionWorkspace();
            });
        }
    }

    async function initOrRefresh() {
        bindEventsOnce();
        await Promise.all([
            loadSummary(),
            loadEngines(false),
            loadBenchmarkWorks(),
            loadFrameworks(),
            loadMaterials(),
            loadFusions(),
            loadAccounts(),
        ]);
        renderBrainstormSelectors();
        renderFusionConfigPanel();
        renderFusionWorkspace();
    }

    // ----------------------------------------------------------
    // 可用执行引擎与模型下拉同步
    // ----------------------------------------------------------

    async function loadEngines(forceRefresh = false) {
        try {
            const resp = await _api(`/api/story-studio/engines${forceRefresh ? "?refresh=true" : ""}`);
            state.enginesMeta = resp.data || null;
            populateEngineSelectors();
            if (forceRefresh) {
                _toast("已刷新可用 CLI 与模型列表", "success");
            }
        } catch (e) {
            const hint = document.getElementById("ss-extract-engine-hint");
            if (hint) hint.textContent = `引擎列表加载失败: ${e.message}`;
        }
    }

    function populateEngineSelectors() {
        const meta = state.enginesMeta;
        if (!meta || !Array.isArray(meta.engines)) return;

        const targets = [
            { engId: "ss-extract-engine", modId: "ss-extract-model", hintId: "ss-extract-engine-hint" },
            { engId: "ss-fusion-engine", modId: "ss-fusion-model", hintId: null },
            { engId: "ss-bs-engine", modId: "ss-bs-model", hintId: null },
            { engId: "ss-mat-ai-engine", modId: "ss-mat-ai-model", hintId: null },
        ];

        targets.forEach(({ engId, modId, hintId }) => {
            const engSel = document.getElementById(engId);
            if (!engSel) return;
            const prevVal = engSel.value;
            engSel.innerHTML = meta.engines
                .map((eng) => `<option value="${_esc(eng.id)}">${_esc(eng.label)}</option>`)
                .join("");

            if (prevVal && meta.engines.some((x) => x.id === prevVal)) {
                engSel.value = prevVal;
            } else if (meta.default_engine) {
                engSel.value = meta.default_engine;
            }
            if (modId) {
                syncModelSelect(engId, modId, hintId);
            }
        });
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

    function syncModelSelect(engSelectId, modelSelectId, hintId = null) {
        const meta = state.enginesMeta;
        const engSel = document.getElementById(engSelectId);
        const modSel = document.getElementById(modelSelectId);
        const hintEl = hintId ? document.getElementById(hintId) : null;
        if (!meta || !engSel || !modSel) return;

        const eng = (meta.engines || []).find((x) => x.id === engSel.value);
        if (!eng) return;

        const models = eng.models || [];
        const prevModel = modSel.value;
        modSel.innerHTML = _buildGroupedModelOptionsHtml(models);

        if (prevModel && models.some((m) => m.id === prevModel)) {
            modSel.value = prevModel;
        } else if (eng.default_model && models.some((m) => m.id === eng.default_model)) {
            modSel.value = eng.default_model;
        }

        if (hintEl) {
            if (!eng.available) {
                hintEl.textContent = `⚠️ 当前引擎未就绪${eng.note ? " · " + eng.note : ""}`;
            } else if (eng.id === "agy" || eng.id === "codex") {
                hintEl.textContent = `✓ 将调用本地 ${eng.id} CLI（模型：${modSel.value || "系统默认"}）`;
            } else {
                const curModObj = models.find((m) => m.id === modSel.value);
                const provTag = curModObj && curModObj.provider ? `[${curModObj.provider}] ` : "";
                if (curModObj && curModObj.supports_images === false) {
                    hintEl.textContent = `⚠️ OpenAI 模型 ${provTag}${modSel.value} 上游标注不支持图片识别，拉片将仅分析文本`;
                } else if (curModObj && curModObj.supports_images === true) {
                    const cap = curModObj.supports_video ? "支持识图+视频" : "支持识图";
                    const cred = curModObj.credits ? ` · ${curModObj.credits}` : "";
                    hintEl.textContent = `✓ 将调用 OpenAI 兼容 API（${provTag}${modSel.value} · ${cap}${cred}）`;
                } else {
                    hintEl.textContent = `✓ 将调用 OpenAI 兼容 API（${provTag}${modSel.value || "系统默认"} · 上游未标注识图字段）`;
                }
            }
        }
    }

    async function loadSummary() {
        try {
            const resp = await _api("/api/story-studio/summary");
            state.summary = resp.data || null;
            const d = state.summary || {};
            const elFw = document.getElementById("ss-stat-fw");
            const elMat = document.getElementById("ss-stat-mat");
            const elFus = document.getElementById("ss-stat-fus");
            if (elFw) elFw.textContent = d.frameworks_count ?? 0;
            if (elMat) elMat.textContent = d.materials_count ?? 0;
            if (elFus) elFus.textContent = d.fusions_count ?? 0;
        } catch (e) {
            console.error("[StoryStudio] loadSummary error:", e);
        }
    }

    async function loadAccounts() {
        try {
            const data = await _api("/api/my-accounts");
            state.accounts = Array.isArray(data) ? data : (data.data || []);
        } catch (e) {
            state.accounts = [];
        }
    }

    // ----------------------------------------------------------
    // 01 · 作品信息（对标爆款选片直拆台 · 开放列表 + 下拉懒加载）
    // ----------------------------------------------------------

    function _buildBenchmarkWorkRowHtml(w) {
        const pubShort = (w.published_at || "—").slice(0, 10);
        const durText = _formatDuration(w.duration_sec);
        const txPill = w.has_transcript
            ? `<span class="ss-tx-pill is-ok">已有逐字稿</span>`
            : `<span class="ss-tx-pill">将实时抓视频</span>`;
        const doneBadge = w.extracted_framework_id
            ? `<span class="ss-tx-pill is-ok">已入库 #FW-${w.extracted_framework_id}</span>`
            : "";
        const actionLabel = w.extracted_framework_id ? "重新拉片拆解" : "🎬 先拉片再拆解";
        const jumpBtn = w.extracted_framework_id
            ? `<button type="button" class="btn-text ss-btn-jump-fw" data-fw-id="${w.extracted_framework_id}" style="border:1px solid var(--border-primary); padding:0.22rem 0.5rem; font-size:0.76rem; margin-left:0.35rem;">查看框架</button>`
            : "";

        return `
            <tr data-bench-note-id="${_esc(w.id)}">
                <td style="white-space:nowrap; font-family:var(--font-mono); font-size:0.78rem;">${_esc(pubShort)}</td>
                <td style="white-space:nowrap; font-weight:600;">${_esc(w.blogger_name)}</td>
                <td class="ss-bench-title-cell">
                    <div class="ss-bench-title-text">${txPill}${doneBadge}${_esc(w.title)}</div>
                    ${w.transcript_preview ? `<div class="ss-bench-tx-preview">${_esc(w.transcript_preview)}</div>` : ""}
                </td>
                <td style="white-space:nowrap; font-family:var(--font-mono); font-size:0.78rem; color:var(--ink-secondary);">${_esc(durText)}</td>
                <td style="white-space:nowrap; font-family:var(--font-mono); font-weight:700; color:var(--accent-primary);">${Number(w.likes || 0).toLocaleString()}</td>
                <td style="white-space:nowrap; font-family:var(--font-mono); font-size:0.78rem;">${Number(w.collects || 0).toLocaleString()} / ${Number(w.comments || 0).toLocaleString()}</td>
                <td style="white-space:nowrap;">
                    <button type="button" class="btn-primary ss-btn-extract-note" data-note-id="${_esc(w.id)}" style="width:auto; padding:0.26rem 0.65rem; font-size:0.78rem;">${actionLabel}</button>
                    ${jumpBtn}
                </td>
            </tr>
        `;
    }

    function _bindBenchmarkWorkRowEvents(scopeEl) {
        if (!scopeEl) return;
        scopeEl.querySelectorAll(".ss-btn-extract-note").forEach((btn) => {
            btn.addEventListener("click", () => handleExtractBenchmarkNote(btn.getAttribute("data-note-id"), btn));
        });
        scopeEl.querySelectorAll(".ss-btn-jump-fw").forEach((btn) => {
            btn.addEventListener("click", () => {
                const fwId = Number(btn.getAttribute("data-fw-id"));
                jumpToFrameworkDetail(fwId);
            });
        });
    }

    function renderBenchLoadMoreBar() {
        const bar = document.getElementById("ss-bench-load-more");
        if (!bar) return;
        const loaded = state.benchmarkWorks.length;
        const total = state.benchTotal || loaded;

        if (!total && !state.benchLoading) {
            bar.innerHTML = "";
            return;
        }
        if (state.benchLoading) {
            bar.innerHTML = `<span>正在加载更多对标作品 (${loaded} / ${total || "?"})...</span>`;
            return;
        }
        if (state.benchHasMore) {
            bar.innerHTML = `
                <span>已加载 ${loaded} / ${total} 条 · 下拉自动加载更多</span>
                <button type="button" id="ss-btn-bench-load-more" class="btn-text" style="border:1px solid var(--border-primary); padding:0.2rem 0.65rem; font-size:0.76rem;">立即加载下一批</button>
            `;
            const btn = document.getElementById("ss-btn-bench-load-more");
            if (btn) btn.addEventListener("click", () => loadBenchmarkWorks(false));
        } else {
            bar.innerHTML = `<span>已全部加载完毕（共 ${total} 条对标作品）</span>`;
        }
    }

    function initBenchmarkLazyObserver() {
        const sentinel = document.getElementById("ss-bench-load-more");
        if (!sentinel || typeof IntersectionObserver === "undefined") return;
        if (state.benchObserver) {
            state.benchObserver.disconnect();
        }
        state.benchObserver = new IntersectionObserver(
            (entries) => {
                const hit = entries.some((e) => e.isIntersecting);
                if (hit && state.activeSubTab === "works" && state.benchHasMore && !state.benchLoading) {
                    loadBenchmarkWorks(false);
                }
            },
            { root: null, rootMargin: "240px 0px", threshold: 0 }
        );
        state.benchObserver.observe(sentinel);
    }

    async function loadBenchmarkWorks(reset = true) {
        if (!reset && (state.benchLoading || !state.benchHasMore)) {
            return;
        }

        const bloggerEl = document.getElementById("ss-bench-blogger");
        const daysEl = document.getElementById("ss-bench-days");
        const minLikesEl = document.getElementById("ss-bench-min-likes");
        const durationEl = document.getElementById("ss-bench-duration");
        const sortEl = document.getElementById("ss-bench-sort");
        const searchEl = document.getElementById("ss-bench-search");
        const tbody = document.querySelector("#ss-benchmark-works-table tbody");

        const reqSeq = reset ? ++state.benchRequestSeq : state.benchRequestSeq;
        if (reset) {
            state.benchOffset = 0;
            state.benchTotal = 0;
            state.benchHasMore = false;
            state.benchmarkWorks = [];
            if (tbody) {
                tbody.innerHTML = `<tr><td colspan="7" class="ss-empty-hint">加载对标作品中...</td></tr>`;
            }
        }

        state.benchLoading = true;
        renderBenchLoadMoreBar();

        const params = new URLSearchParams();
        if (bloggerEl && bloggerEl.value) params.set("blogger_id", bloggerEl.value);
        if (daysEl && daysEl.value !== "") params.set("days", daysEl.value);
        if (minLikesEl && minLikesEl.value) params.set("min_likes", minLikesEl.value);
        if (durationEl && durationEl.value) params.set("duration_range", durationEl.value);
        if (sortEl && sortEl.value) params.set("sort", sortEl.value);
        if (searchEl && searchEl.value.trim()) params.set("q", searchEl.value.trim());
        params.set("offset", String(reset ? 0 : state.benchOffset));
        params.set("limit", String(state.benchLimit));

        try {
            const resp = await _api(`/api/story-studio/benchmark-works?${params.toString()}`);
            if (reqSeq !== state.benchRequestSeq) {
                return;
            }

            state.benchmarkBloggers = resp.bloggers || [];
            const pageWorks = resp.works || [];
            state.benchTotal = Number(resp.total ?? pageWorks.length);
            state.benchHasMore = Boolean(resp.has_more);

            if (reset && bloggerEl) {
                const cur = bloggerEl.value || "0";
                bloggerEl.innerHTML =
                    `<option value="0">全部对标账号 (${state.benchmarkBloggers.length})</option>` +
                    state.benchmarkBloggers
                        .map(
                            (b) =>
                                `<option value="${b.id}">${_esc(b.name)} · 均赞 ${Number(b.avg_likes || 0).toLocaleString()}</option>`
                        )
                        .join("");
                if (Array.from(bloggerEl.options).some((o) => o.value === cur)) {
                    bloggerEl.value = cur;
                }
            }

            if (reset) {
                state.benchmarkWorks = pageWorks;
                state.benchOffset = pageWorks.length;
                renderBenchmarkWorksTable();
            } else {
                state.benchmarkWorks.push(...pageWorks);
                state.benchOffset += pageWorks.length;
                if (tbody && pageWorks.length) {
                    const tpl = document.createElement("tbody");
                    tpl.innerHTML = pageWorks.map((w) => _buildBenchmarkWorkRowHtml(w)).join("");
                    const newRows = Array.from(tpl.children);
                    newRows.forEach((tr) => {
                        _bindBenchmarkWorkRowEvents(tr);
                        tbody.appendChild(tr);
                    });
                }
            }
        } catch (err) {
            if (reqSeq === state.benchRequestSeq && tbody && reset) {
                tbody.innerHTML = `<tr><td colspan="7" style="color:var(--accent-primary);">加载对标作品失败: ${_esc(err.message)}</td></tr>`;
            } else if (reqSeq === state.benchRequestSeq) {
                _toast(`加载更多失败: ${err.message}`, "error");
            }
        } finally {
            if (reqSeq === state.benchRequestSeq) {
                state.benchLoading = false;
                renderBenchLoadMoreBar();
            }
        }
    }

    function renderBenchmarkWorksTable() {
        const tbody = document.querySelector("#ss-benchmark-works-table tbody");
        if (!tbody) return;

        if (!state.benchmarkWorks.length) {
            tbody.innerHTML = `<tr><td colspan="7" class="ss-empty-hint">当前筛选条件下暂无对标作品，可放宽天数、时长或最低点赞重试。</td></tr>`;
            return;
        }

        tbody.innerHTML = state.benchmarkWorks.map((w) => _buildBenchmarkWorkRowHtml(w)).join("");
        _bindBenchmarkWorkRowEvents(tbody);
    }

    async function jumpToFrameworkDetail(fwId) {
        switchSubTab("frameworks");
        await loadFrameworks(false);
        openFrameworkDetail(fwId);
    }

    async function jumpToMaterialDetail(matId) {
        switchSubTab("materials");
        await loadMaterials(false);
        openMaterialDetail(matId);
    }

    async function handleExtractBenchmarkNote(noteId, btnEl) {
        if (!noteId) return;
        const engEl = document.getElementById("ss-extract-engine");
        const modEl = document.getElementById("ss-extract-model");
        const statusBox = document.getElementById("ss-extract-progress");
        const resultBox = document.getElementById("ss-extract-preview");
        const engine = (engEl && engEl.value) || "auto";
        const model = (modEl && modEl.value) || "";

        const allBtns = document.querySelectorAll(".ss-btn-extract-note");
        allBtns.forEach((b) => (b.disabled = true));
        if (btnEl) btnEl.textContent = "拉片拆解中...";

        if (statusBox) {
            statusBox.style.display = "block";
            statusBox.innerHTML = `<div class="ss-progress-line">正在提交对标作品拉片任务（引擎：${_esc(engine)}${model ? " / " + _esc(model) : ""}）...</div>`;
        }
        if (resultBox) resultBox.style.display = "none";

        try {
            const startResp = await _api("/api/story-studio/extract-note", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ note_id: noteId, engine, model, auto_save: true }),
            });

            const job = await _pollJob(startResp.job_id, (j) => {
                if (statusBox) {
                    const sheets = j.sheets || [];
                    const sheetsPreview = sheets.length
                        ? `<div class="ss-sheet-grid" style="margin-top:0.65rem;">${sheets
                              .map(
                                  (s) => `<figure class="ss-sheet-card" data-zoom-src="${_esc(s.web_url || "")}">
                                      <img src="${_esc(s.web_url || "")}" alt="${_esc(s.filename || "")}">
                                      <figcaption>${
                                          s.start_sec !== null && s.start_sec !== undefined
                                              ? `${s.start_sec}s–${s.end_sec}s`
                                              : _esc(s.filename || "")
                                      }</figcaption>
                                  </figure>`
                              )
                              .join("")}</div>`
                        : "";
                    statusBox.innerHTML = `
                        <div class="ss-progress-line"><strong>[${j.progress || 0}%]</strong> ${_esc(j.step || "处理中...")}</div>
                        <div class="ss-progress-track"><div class="ss-progress-fill" style="width:${j.progress || 0}%;"></div></div>
                        ${sheetsPreview}
                    `;
                    statusBox.querySelectorAll(".ss-sheet-card[data-zoom-src]").forEach((el) => {
                        el.addEventListener("click", () => openImageLightbox(el.getAttribute("data-zoom-src")));
                    });
                }
            });

            const resData = job.result || {};
            if (statusBox) {
                statusBox.style.display = "none";
            }
            renderExtractPreview(resData);
            _toast("拉片拆解完成并已入库！", "success");
            await Promise.all([loadSummary(), loadBenchmarkWorks(), loadFrameworks(false)]);
            renderBrainstormSelectors();
            renderFusionConfigPanel();
        } catch (e) {
            if (statusBox) {
                statusBox.innerHTML = `<div class="ss-progress-line" style="color:var(--accent-primary);">拆解失败：${_esc(e.message)}</div>`;
            }
            _toast(`拆解失败: ${e.message}`, "error");
        } finally {
            allBtns.forEach((b) => (b.disabled = false));
            renderBenchmarkWorksTable();
        }
    }

    function renderExtractPreview(resData) {
        const box = document.getElementById("ss-extract-preview");
        if (!box) return;
        const ex = resData.extracted || {};
        const savedFw = resData.saved_framework || null;

        const fwDetailBtn = savedFw
            ? `<button type="button" id="ss-preview-goto-fw" class="btn-primary" style="width:auto; padding:0.24rem 0.7rem; font-size:0.78rem; margin-left:0.65rem;">查看完整框架详情 →</button>`
            : "";
        const forensicBtn = savedFw && savedFw.forensic_data && Object.keys(savedFw.forensic_data).length
            ? `<button type="button" id="ss-preview-open-forensic" class="btn-text" style="border:1px solid var(--accent-primary); color:var(--accent-primary); padding:0.24rem 0.65rem; font-size:0.78rem; margin-left:0.45rem;">🔍 查看拉片报告</button>`
            : "";
        const closeBtn = `<button type="button" id="ss-preview-close" class="btn-text" style="margin-left:auto; padding:0.2rem 0.5rem; font-size:0.76rem; color:var(--ink-secondary);">× 收起</button>`;

        box.style.display = "block";
        box.innerHTML = `
            <div class="ss-preview-banner" style="display:flex; flex-wrap:wrap; align-items:center; gap:0.35rem; margin-bottom:0;">
                <span>✅ 拉片拆解完成，已入库至「02 · 爆款框架」：<strong>${_esc(ex.title || "未命名框架")}</strong></span>
                ${fwDetailBtn}${forensicBtn}${closeBtn}
            </div>
        `;

        const btnGoto = document.getElementById("ss-preview-goto-fw");
        if (btnGoto && savedFw) {
            btnGoto.addEventListener("click", () => jumpToFrameworkDetail(savedFw.id));
        }

        const btnOpenForensic = document.getElementById("ss-preview-open-forensic");
        if (btnOpenForensic && savedFw) {
            btnOpenForensic.addEventListener("click", () => openForensicModal(savedFw));
        }

        const btnClose = document.getElementById("ss-preview-close");
        if (btnClose) {
            btnClose.addEventListener("click", () => {
                box.style.display = "none";
            });
        }
    }

    // ----------------------------------------------------------
    // 02 · 爆款框架（卡片概览网格 → 点击进入图 2 完整详情）
    // ----------------------------------------------------------

    async function loadFrameworks(renderNow = true) {
        const params = new URLSearchParams();
        if (state.selectedFwTag && state.selectedFwTag !== "all") {
            params.set("tag", state.selectedFwTag);
        }
        if (state.fwSearch.trim()) {
            params.set("q", state.fwSearch.trim());
        }
        try {
            const qs = params.toString() ? `?${params.toString()}` : "";
            state.frameworks = await _api(`/api/story-studio/frameworks${qs}`);
            if (renderNow) {
                renderFrameworkTagFilters();
                renderFrameworksGrid();
                if (state.activeFrameworkId) {
                    const active = state.frameworks.find((x) => x.id === state.activeFrameworkId);
                    if (active) {
                        renderFrameworkDetail(active);
                    } else {
                        closeFrameworkDetail();
                    }
                }
            }
        } catch (e) {
            const gridEl = document.getElementById("ss-frameworks-grid");
            if (gridEl) gridEl.innerHTML = `<div class="lead-text" style="color:var(--accent-primary);">加载框架库失败: ${_esc(e.message)}</div>`;
        }
    }

    function renderFrameworkTagFilters() {
        const wrap = document.getElementById("ss-fw-tag-filters");
        if (!wrap) return;
        const tags = new Set();
        if (state.summary && state.summary.tag_counts) {
            Object.keys(state.summary.tag_counts).forEach((t) => tags.add(t));
        }
        state.frameworks.forEach((fw) => (fw.use_case_tags || []).forEach((t) => tags.add(t)));

        let html = `<button type="button" class="filter-tag ${state.selectedFwTag === "all" ? "active" : ""}" data-fw-tag="all">全部场景</button>`;
        tags.forEach((tag) => {
            const active = state.selectedFwTag === tag ? "active" : "";
            html += `<button type="button" class="filter-tag ${active}" data-fw-tag="${_esc(tag)}">${_esc(tag)}</button>`;
        });
        wrap.innerHTML = html;
        wrap.querySelectorAll("[data-fw-tag]").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.selectedFwTag = btn.getAttribute("data-fw-tag") || "all";
                loadFrameworks();
            });
        });
    }

    function renderFrameworksGrid() {
        const gridEl = document.getElementById("ss-frameworks-grid");
        if (!gridEl) return;

        if (!state.frameworks.length) {
            gridEl.innerHTML = `<div class="aside-box"><p class="lead-text">暂无符合条件的爆款框架。请切换到「01 · 作品信息」点击任意对标作品进行拉片拆解，或点击上方手工录入。</p></div>`;
            return;
        }

        gridEl.innerHTML = state.frameworks
            .map((fw) => {
                const tagsHtml = (fw.use_case_tags || [])
                    .map((t) => `<span class="ss-tag-pill">${_esc(t)}</span>`)
                    .join("");
                const slotCount = (fw.slots || []).length;
                const hasForensic = fw.forensic_data && Object.keys(fw.forensic_data).length > 0;
                const forensicTag = hasForensic ? `<span class="ss-tx-pill is-ok">含拉片报告</span>` : "";

                return `
                    <article class="ss-fw-summary-card" data-fw-card-id="${fw.id}">
                        <div class="ss-fw-summary-top">
                            <span><strong class="ss-fw-id">#FW-${fw.id}</strong> · ${slotCount} 槽位 · 已复用 ${fw.usage_count || 0} 次</span>
                            ${forensicTag}
                        </div>
                        <h3 class="ss-fw-summary-title">${_esc(fw.title)}</h3>
                        <div class="ss-tag-row" style="margin-bottom:0.2rem;">${tagsHtml}</div>
                        ${
                            fw.core_engine
                                ? `<div class="ss-fw-summary-engine">${_esc(fw.core_engine)}</div>`
                                : ""
                        }
                        ${
                            fw.emotion_arc
                                ? `<div class="ss-fw-summary-arc">${_esc(fw.emotion_arc)}</div>`
                                : ""
                        }
                        <div class="ss-fw-summary-footer">
                            <button type="button" class="btn-text ss-btn-open-fw" data-fw-id="${fw.id}" style="border:1px solid var(--ink-primary); padding:0.28rem 0.65rem; font-size:0.78rem;">查看完整槽位详情 →</button>
                            <button type="button" class="btn-primary ss-btn-use-fw-card" data-fw-id="${fw.id}" style="width:auto; padding:0.3rem 0.7rem; font-size:0.78rem;">⚡ 去融合</button>
                        </div>
                    </article>
                `;
            })
            .join("");

        gridEl.querySelectorAll(".ss-fw-summary-card").forEach((card) => {
            card.addEventListener("click", (e) => {
                if (e.target.closest("button")) return;
                const fwId = Number(card.getAttribute("data-fw-card-id"));
                openFrameworkDetail(fwId);
            });
        });

        gridEl.querySelectorAll(".ss-btn-open-fw").forEach((btn) => {
            btn.addEventListener("click", () => {
                openFrameworkDetail(Number(btn.getAttribute("data-fw-id")));
            });
        });

        gridEl.querySelectorAll(".ss-btn-use-fw-card").forEach((btn) => {
            btn.addEventListener("click", () => {
                const fwId = Number(btn.getAttribute("data-fw-id"));
                useFrameworkInFusion(fwId);
            });
        });
    }

    function useFrameworkInFusion(fwId) {
        switchSubTab("fusion");
        setTimeout(() => {
            const sel = document.getElementById("ss-fusion-fw-select");
            if (sel) {
                sel.value = String(fwId);
                onFusionFrameworkChanged();
            }
        }, 60);
    }

    function openFrameworkDetail(fwId) {
        const fw = state.frameworks.find((x) => x.id === fwId);
        if (!fw) {
            _toast(`未找到框架 #FW-${fwId}`, "error");
            return;
        }
        state.activeFrameworkId = fwId;
        const gridView = document.getElementById("ss-fw-grid-view");
        const detailView = document.getElementById("ss-fw-detail-view");
        if (gridView) gridView.style.display = "none";
        if (detailView) detailView.style.display = "block";
        renderFrameworkDetail(fw);
    }

    function closeFrameworkDetail() {
        state.activeFrameworkId = null;
        const gridView = document.getElementById("ss-fw-grid-view");
        const detailView = document.getElementById("ss-fw-detail-view");
        if (detailView) detailView.style.display = "none";
        if (gridView) gridView.style.display = "block";
    }

    function renderSlotsTableHtml(slots, isFusion = false) {
        if (!Array.isArray(slots) || slots.length === 0) {
            return `<div class="ss-empty-hint">暂无槽位明细</div>`;
        }
        const col3Title = isFusion ? "新故事填入元素（原创替换）" : "原片填入的元素（可替换）";
        const col4Title = isFusion ? "AI 漫剧画面要点" : "画面 / AI漫剧要点";
        const rows = slots
            .map((s) => {
                const col3 = isFusion ? (s.new_element || "") : (s.original_example || "");
                return `
                    <tr>
                        <td class="ss-slot-name">${_esc(s.slot_name || "")}</td>
                        <td class="ss-slot-abstract">${_highlightVars(s.abstract_structure || "")}</td>
                        <td class="ss-slot-example">${_esc(col3)}</td>
                        <td class="ss-slot-visual">${_esc(s.visual_notes || "")}</td>
                    </tr>
                `;
            })
            .join("");

        return `
            <div class="table-container ss-slots-table-wrap">
                <table class="ss-slots-table">
                    <thead>
                        <tr>
                            <th>槽位</th>
                            <th>抽象结构（不可动）</th>
                            <th>${col3Title}</th>
                            <th>${col4Title}</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        `;
    }

    function renderFrameworkDetail(fw) {
        const container = document.getElementById("ss-framework-detail-container");
        if (!container || !fw) return;

        const tagsHtml = (fw.use_case_tags || []).map((t) => `<span class="ss-tag-pill">${_esc(t)}</span>`).join("");
        const hasForensic = fw.forensic_data && Object.keys(fw.forensic_data).length > 0;
        const forensicBtn = hasForensic
            ? `<button type="button" class="btn-text ss-btn-view-forensic" data-fw-id="${fw.id}">🔍 拉片报告</button>`
            : "";

        const variantsHtml = (fw.pov_variants || []).length
            ? `<div class="ss-variants-box">
                <span class="k-label">一鱼多吃视角变体</span>
                <div class="ss-variants-list">
                    ${(fw.pov_variants || [])
                        .map(
                            (v) => `<div class="ss-variant-item">
                                <strong>${_esc(v.name)}</strong>：${_esc(v.hook_idea || "")}
                                ${v.curve ? `<span class="ss-variant-curve">｜${_esc(v.curve)}</span>` : ""}
                            </div>`
                        )
                        .join("")}
                </div>
            </div>`
            : "";

        const sheetsHtml = (fw.contact_sheets || []).length
            ? `<details class="ss-fw-details" open>
                <summary>查看关联画面拼图 (${fw.contact_sheets.length} 张 · 每张6帧) / 原文底稿</summary>
                <div class="ss-sheet-grid">
                    ${fw.contact_sheets
                        .map(
                            (s) => `<figure class="ss-sheet-card" data-zoom-src="${_esc(s.web_url || "")}">
                                <img src="${_esc(s.web_url || "")}" alt="${_esc(s.filename || "")}" loading="lazy">
                                <figcaption>${
                                    s.start_sec !== null && s.start_sec !== undefined
                                        ? `${s.start_sec}s – ${s.end_sec}s`
                                        : _esc(s.filename || "")
                                }</figcaption>
                            </figure>`
                        )
                        .join("")}
                </div>
                ${fw.source_transcript ? `<pre class="ss-transcript-pre">${_esc(fw.source_transcript)}</pre>` : ""}
            </details>`
            : fw.source_transcript
            ? `<details class="ss-fw-details">
                <summary>查看清理后原文底稿</summary>
                <pre class="ss-transcript-pre">${_esc(fw.source_transcript)}</pre>
            </details>`
            : "";

        container.innerHTML = `
            <article class="ss-framework-card" data-fw-id="${fw.id}">
                <div class="ss-fw-head">
                    <div>
                        <div class="ss-fw-meta-line">
                            <span class="ss-fw-id">#FW-${fw.id}</span>
                            ${fw.source_url ? `<a href="${_esc(fw.source_url)}" target="_blank" class="ss-source-link">原视频 ↗</a>` : ""}
                            <span class="ss-fw-usage">已复用 ${fw.usage_count || 0} 次</span>
                        </div>
                        <h3 class="ss-fw-title">${_esc(fw.title)}</h3>
                    </div>
                    <div class="ss-fw-actions">
                        <button type="button" class="btn-primary ss-btn-use-fw" data-fw-id="${fw.id}">⚡ 用此框架融合</button>
                        ${forensicBtn}
                        <button type="button" class="btn-text ss-btn-fw-to-seed" data-fw-id="${fw.id}" title="把原片案例转为故事种子（不消耗Token）">🌱 转存为种子</button>
                        <button type="button" class="btn-text ss-btn-edit-fw" data-fw-id="${fw.id}">编辑</button>
                        <button type="button" class="btn-text ss-btn-del-fw" data-fw-id="${fw.id}">删除</button>
                    </div>
                </div>

                <div class="ss-tag-row">${tagsHtml}</div>

                ${fw.core_engine ? `<div class="ss-engine-line"><strong>底层情绪引擎：</strong>${_esc(fw.core_engine)}</div>` : ""}
                ${fw.emotion_arc ? `<div class="ss-arc-line"><strong>情绪曲线：</strong>${_esc(fw.emotion_arc)}</div>` : ""}

                ${renderSlotsTableHtml(fw.slots, false)}
                ${variantsHtml}
                ${sheetsHtml}
            </article>
        `;

        container.querySelector(".ss-btn-use-fw")?.addEventListener("click", () => useFrameworkInFusion(fw.id));
        container.querySelector(".ss-btn-view-forensic")?.addEventListener("click", () => openForensicModal(fw));
        container.querySelector(".ss-btn-fw-to-seed")?.addEventListener("click", async (e) => {
            const b = e.currentTarget;
            b.disabled = true;
            try {
                const resp = await _api(`/api/story-studio/frameworks/${fw.id}/to-seed`, { method: "POST" });
                const mat = resp.data || {};
                _toast(`已将原片案例转存为故事种子：《${mat.title || fw.title}》`, "success");
                await Promise.all([loadSummary(), loadMaterials(false)]);
                renderFusionConfigPanel();
            } catch (err) {
                _toast(`转存失败: ${err.message}`, "error");
            } finally {
                b.disabled = false;
            }
        });
        container.querySelector(".ss-btn-edit-fw")?.addEventListener("click", () => openFrameworkEditModal(fw));
        container.querySelector(".ss-btn-del-fw")?.addEventListener("click", async () => {
            if (!confirm("确认删除这条爆款框架吗？")) return;
            try {
                await _api(`/api/story-studio/frameworks/${fw.id}`, { method: "DELETE" });
                _toast("框架已删除", "success");
                closeFrameworkDetail();
                await Promise.all([loadSummary(), loadBenchmarkWorks(), loadFrameworks()]);
            } catch (e) {
                _toast(`删除失败: ${e.message}`, "error");
            }
        });
        container.querySelectorAll(".ss-sheet-card[data-zoom-src]").forEach((el) => {
            el.addEventListener("click", () => openImageLightbox(el.getAttribute("data-zoom-src")));
        });
    }

    // ----------------------------------------------------------
    // 拉片报告 4 视图弹窗（含逐秒时间线拼图左图右文对比）
    // ----------------------------------------------------------

    function _extractTimecodeSecs(tc) {
        const raw = String(tc || "").trim();
        if (!raw) return [];
        const secs = [];
        // 先匹配所有 HH:MM:SS(.ms) 并从工作串中剔除，避免被后续 MM:SS 正则重复匹配尾部
        const stripped = raw.replace(/\b(\d{1,2}):(\d{1,2}):(\d{1,2})(?:\.\d+)?\b/g, (_, h, m, s) => {
            secs.push(Number(h) * 3600 + Number(m) * 60 + Number(s));
            return " ";
        });
        stripped.replace(/\b(\d{1,2}):(\d{1,2})(?:\.\d+)?\b/g, (_, m, s) => {
            secs.push(Number(m) * 60 + Number(s));
            return " ";
        });
        // 仅当未出现任何冒号时间戳时，才兜底提取纯数字秒数
        if (!secs.length) {
            const nums = raw.match(/\d+(?:\.\d+)?/g);
            if (nums) {
                nums.forEach((n) => secs.push(Math.floor(Number(n))));
            }
        }
        return secs.filter((v) => !Number.isNaN(v) && v >= 0);
    }

    function _matchSheetsForShot(shot, sheets, shotIdx, totalShots) {
        if (!Array.isArray(sheets) || !sheets.length) return [];
        const secs = [];
        (shot["逐帧拆分"] || []).forEach((f) => {
            _extractTimecodeSecs(f && f["时间戳"]).forEach((v) => secs.push(v));
        });
        (shot["对话内容"] || []).forEach((d) => {
            _extractTimecodeSecs(d && d["时间"]).forEach((v) => secs.push(v));
        });

        const timedSheets = sheets.filter((s) => s.start_sec !== null && s.start_sec !== undefined && s.end_sec !== null && s.end_sec !== undefined);
        if (secs.length && timedSheets.length) {
            const minSec = Math.min(...secs);
            const maxSec = Math.max(...secs);
            const matched = timedSheets.filter((s) => Number(s.end_sec) >= minSec && Number(s.start_sec) <= maxSec);
            if (matched.length) return matched.slice(0, 4);

            // 若超出边界，选取最邻近的一张拼图
            const mid = (minSec + maxSec) / 2;
            let best = timedSheets[0];
            let bestDist = Infinity;
            timedSheets.forEach((s) => {
                const center = (Number(s.start_sec) + Number(s.end_sec)) / 2;
                const dist = Math.abs(center - mid);
                if (dist < bestDist) {
                    bestDist = dist;
                    best = s;
                }
            });
            return best ? [best] : [];
        }

        // 无时间戳信息时按分镜比例映射到对应拼图
        const idx = Math.min(sheets.length - 1, Math.floor((shotIdx / Math.max(1, totalShots)) * sheets.length));
        return [sheets[idx]];
    }

    function openForensicModal(fw) {
        const modal = document.getElementById("ss-forensic-modal");
        if (!modal) return;
        state.activeForensicFw = fw;
        state.activeForensicTab = "report";
        document.getElementById("ss-forensic-modal-title").textContent = `拉片报告 · ${fw.title || ""}`;
        document.querySelectorAll("[data-forensic-tab]").forEach((b) => {
            b.classList.toggle("active", b.getAttribute("data-forensic-tab") === "report");
        });
        renderForensicTabBody();
        modal.style.display = "flex";
    }

    function closeForensicModal() {
        const modal = document.getElementById("ss-forensic-modal");
        if (modal) modal.style.display = "none";
        state.activeForensicFw = null;
    }

    function renderForensicTabBody() {
        const body = document.getElementById("ss-forensic-tab-body");
        if (!body || !state.activeForensicFw) return;
        const fd = state.activeForensicFw.forensic_data || {};
        const tab = state.activeForensicTab;

        if (tab === "report") {
            const report = fd["报告"] || {};
            const summary = report["综合摘要"] || {};
            const narrative = report["叙事分析"] || {};
            const audience = report["观众画像"] || {};
            const shotsOpt = report["镜头级优化"] || [];
            const globalSug = report["全局问题与建议"] || [];

            body.innerHTML = `
                <div class="ss-forensic-grid">
                    <div class="ss-forensic-box">
                        <div style="display:flex; justify-content:space-between; align-items:center;">
                            <h4 class="aside-title" style="margin:0;">综合摘要与故事还原</h4>
                            <span class="ss-forensic-score">⭐ ${summary["综合评分"] ?? "--"} / 10</span>
                        </div>
                        <div>
                            <div class="k-label">核心视频卖点</div>
                            <ul style="padding-left:1.1rem; font-size:0.86rem; line-height:1.6;">
                                ${(summary["视频卖点"] || []).map((x) => `<li>${_esc(x)}</li>`).join("") || "<li>—</li>"}
                            </ul>
                        </div>
                        <div>
                            <div class="k-label">关键改进方向</div>
                            <ul style="padding-left:1.1rem; font-size:0.86rem; line-height:1.6;">
                                ${(summary["改进方向"] || []).map((x) => `<li>${_esc(x)}</li>`).join("") || "<li>—</li>"}
                            </ul>
                        </div>
                        <div>
                            <div class="k-label">视觉事实故事还原</div>
                            <div class="ss-forensic-story-box">${_esc(fd["故事还原"] || "暂无故事还原数据")}</div>
                        </div>
                        ${
                            Object.keys(audience).length
                                ? `<div>
                                    <div class="k-label">观众画像</div>
                                    <div class="ss-forensic-story-box" style="font-size:0.82rem;">
                                        人群：${_esc(audience["年龄段"] || "—")} / ${_esc(audience["性别分布"] || "—")} ｜ 场景：${_esc(audience["观看场景"] || "—")} ｜ 动机：${_esc(audience["观看动机"] || "—")}
                                    </div>
                                </div>`
                                : ""
                        }
                    </div>

                    <div class="ss-forensic-box">
                        <h4 class="aside-title" style="margin:0;">叙事结构与镜头级优化</h4>
                        ${narrative["选题分析"] ? `<div class="ss-forensic-story-box">${_esc(narrative["选题分析"])}</div>` : ""}
                        ${
                            (narrative["视频结构"] || []).length
                                ? `<div>
                                    <div class="k-label">视频结构阶段</div>
                                    ${(narrative["视频结构"] || [])
                                        .map(
                                            (st) => `<div class="ss-forensic-frame-line"><strong>[${_esc(st["阶段"] || "")}]</strong> ${_esc(st["描述"] || "")}</div>`
                                        )
                                        .join("")}
                                </div>`
                                : ""
                        }
                        ${
                            shotsOpt.length
                                ? `<div>
                                    <div class="k-label">镜头级优化路径</div>
                                    <div style="display:flex; flex-direction:column; gap:0.45rem;">
                                        ${shotsOpt
                                            .map(
                                                (sh) => `<div class="ss-forensic-shot-card">
                                                    <div style="display:flex; justify-content:space-between; font-weight:700;">
                                                        <span>🎬 ${_esc(sh["镜头号"] || "")}</span>
                                                        <span style="color:var(--accent-primary);">评分：${sh["评分"] ?? "--"} / 5.0</span>
                                                    </div>
                                                    <div style="margin-top:0.2rem; color:var(--ink-secondary);">问题：${_esc(sh["主要问题"] || "")}</div>
                                                    <div style="margin-top:0.15rem;">优化：${_esc(sh["优化路径"] || "")}</div>
                                                </div>`
                                            )
                                            .join("")}
                                    </div>
                                </div>`
                                : ""
                        }
                        ${
                            globalSug.length
                                ? `<div>
                                    <div class="k-label">全局修改建议</div>
                                    ${globalSug
                                        .map(
                                            (g) => `<div class="ss-forensic-frame-line"><strong>${_esc(g["问题"] || "")}</strong> → ${_esc(g["建议"] || "")}（效果:${_esc(g["预估效果"] || "-")} / 难度:${_esc(g["修改难度"] || "-")}）</div>`
                                        )
                                        .join("")}
                                </div>`
                                : ""
                        }
                    </div>
                </div>
            `;
            return;
        }

        if (tab === "formula") {
            const formula = (fd["视频分析"] || {})["脚本公式提炼"] || {};
            const nodes = formula["结构拆解"] || [];
            body.innerHTML = `
                <div class="ss-forensic-box">
                    <h4 class="aside-title" style="margin:0;">🧪 提炼公式：${_esc(formula["公式命名"] || "未命名公式")}</h4>
                    <div class="ss-forensic-formula-grid">
                        ${
                            nodes.length
                                ? nodes
                                      .map(
                                          (n, idx) => `<div class="ss-forensic-shot-card">
                                              <div style="display:flex; justify-content:space-between; margin-bottom:0.4rem;">
                                                  <span class="ss-mat-type-badge">节点 #${idx + 1}</span>
                                                  <strong>${_esc(n["转折点名称"] || "")}</strong>
                                              </div>
                                              <div style="margin-bottom:0.3rem;"><strong>驱动事件：</strong>${_esc(n["驱动事件"] || "")}</div>
                                              <div style="margin-bottom:0.3rem;"><strong>叙事功能：</strong>${_esc(n["功能"] || "")}</div>
                                              <div style="padding:0.4rem; border:1px dashed var(--accent-primary); background:var(--accent-light);">💡 替换举例：${_esc(n["元素替换举例"] || "")}</div>
                                          </div>`
                                      )
                                      .join("")
                                : `<div class="ss-empty-hint">暂无结构拆解节点</div>`
                        }
                    </div>
                </div>
            `;
            return;
        }

        if (tab === "timeline") {
            const tl = fd["时间线"] || [];
            const sheets = state.activeForensicFw.contact_sheets || [];
            const missingSheetsNotice = !sheets.length
                ? `<div class="ss-tl-no-media-banner">⚠️ 本条拉片报告缺少视频关键帧拼图（为无画面文案推演结果），建议回「01 · 作品信息」重新拉片获取真实画面对比。</div>`
                : "";

            body.innerHTML = `
                ${missingSheetsNotice}
                <div class="ss-forensic-timeline-list">
                    ${
                        tl.length
                            ? tl
                                  .map((item, idx) => {
                                      const shot = item["分镜"] || item || {};
                                      const dialogues = shot["对话内容"] || [];
                                      const frames = shot["逐帧拆分"] || [];
                                      const matchedSheets = _matchSheetsForShot(shot, sheets, idx, tl.length);
                                      const detailHtml = `
                                          <div>
                                              <div class="ss-tag-row" style="margin-bottom:0.4rem;">
                                                  <span class="ss-mat-type-badge">分镜 #${idx + 1}</span>
                                                  ${shot["场景"] ? `<span class="ss-tag-pill">场景: ${_esc(shot["场景"])}</span>` : ""}
                                                  ${shot["景别"] ? `<span class="ss-tag-pill">景别: ${_esc(shot["景别"])}</span>` : ""}
                                                  ${shot["视角"] ? `<span class="ss-tag-pill">视角: ${_esc(shot["视角"])}</span>` : ""}
                                                  ${shot["滤镜/色调"] ? `<span class="ss-tone-badge">色调: ${_esc(shot["滤镜/色调"])}</span>` : ""}
                                              </div>
                                              ${shot["空间关系"] ? `<div style="font-size:0.82rem; color:var(--ink-secondary); margin-bottom:0.35rem;">空间关系：${_esc(shot["空间关系"])}</div>` : ""}
                                              ${
                                                  dialogues.length
                                                      ? `<div style="font-size:0.82rem; margin-bottom:0.35rem;">${dialogues
                                                            .map((d) => `<div><strong>${_esc(d["角色"] || "")}</strong> [${_esc(d["时间"] || "")}]：${_esc(d["台词"] || "")}</div>`)
                                                            .join("")}</div>`
                                                      : ""
                                              }
                                              ${frames
                                                  .map(
                                                      (f) => `<div class="ss-forensic-frame-line"><code>[${_esc(f["时间戳"] || "")}]</code> ${_esc(f["描述"] || "")}</div>`
                                                  )
                                                  .join("")}
                                          </div>
                                      `;

                                      if (!matchedSheets.length) {
                                          return `<div class="ss-forensic-shot-card">${detailHtml}</div>`;
                                      }

                                      const mediaHtml = `<div class="ss-tl-media-col">${matchedSheets
                                          .map((s) => {
                                              const rangeTxt =
                                                  s.start_sec !== null && s.start_sec !== undefined
                                                      ? `${s.start_sec}s–${s.end_sec}s`
                                                      : _esc(s.filename || "拼图");
                                              return `<div class="ss-tl-sheet-thumb" data-zoom-src="${_esc(s.web_url || "")}" title="点击全屏放大 6 合 1 关键帧拼图">
                                                  <img src="${_esc(s.web_url || "")}" alt="${_esc(rangeTxt)}" loading="lazy">
                                                  <div class="ss-tl-sheet-cap"><span>${_esc(rangeTxt)}</span><span>🔍 点击放大</span></div>
                                              </div>`;
                                          })
                                          .join("")}</div>`;

                                      return `<div class="ss-forensic-shot-card"><div class="ss-tl-shot-grid">${mediaHtml}${detailHtml}</div></div>`;
                                  })
                                  .join("")
                            : `<div class="ss-empty-hint">暂无逐秒时间线记录</div>`
                    }
                </div>
            `;
            body.querySelectorAll(".ss-tl-sheet-thumb[data-zoom-src]").forEach((el) => {
                el.addEventListener("click", () => openImageLightbox(el.getAttribute("data-zoom-src")));
            });
            return;
        }

        if (tab === "graph") {
            const g = fd["关系图谱"] || {};
            const nodes = g["节点"] || [];
            const edges = g["关系"] || [];

            const roleNodes = nodes.filter((n) => (n.type || "").includes("角色"));
            const otherNodes = nodes.filter((n) => !(n.type || "").includes("角色"));
            const colLeft = roleNodes.length ? roleNodes : nodes.slice(0, Math.ceil(nodes.length / 2));
            const colRight = roleNodes.length ? otherNodes : nodes.slice(Math.ceil(nodes.length / 2));

            const posMap = {};
            const boxW = 210;
            const boxH = 54;
            const gapY = 26;
            colLeft.forEach((n, i) => {
                posMap[n.id] = { x: 40, y: 30 + i * (boxH + gapY), node: n };
            });
            colRight.forEach((n, i) => {
                posMap[n.id] = { x: 460, y: 30 + i * (boxH + gapY), node: n };
            });
            const maxRows = Math.max(colLeft.length, colRight.length, 1);
            const svgH = Math.max(220, 40 + maxRows * (boxH + gapY));

            const edgeSvg = edges
                .map((e) => {
                    const s = posMap[e.source];
                    const t = posMap[e.target];
                    if (!s || !t) return "";
                    const x1 = s.x + (s.x < t.x ? boxW : 0);
                    const y1 = s.y + boxH / 2;
                    const x2 = t.x + (s.x < t.x ? 0 : boxW);
                    const y2 = t.y + boxH / 2;
                    const mx = (x1 + x2) / 2;
                    const my = (y1 + y2) / 2 - 6;
                    return `
                        <line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="var(--accent-primary)" stroke-width="1.5" />
                        <text x="${mx}" y="${my}" text-anchor="middle" fill="var(--ink-primary)" font-size="11" font-family="var(--font-mono)">${_esc(e.label || "")}</text>
                    `;
                })
                .join("");

            const nodeSvg = Object.values(posMap)
                .map(({ x, y, node }) => {
                    const isRole = (node.type || "").includes("角色");
                    return `
                        <g>
                            <rect x="${x}" y="${y}" width="${boxW}" height="${boxH}" fill="var(--bg-secondary)" stroke="${isRole ? "var(--accent-primary)" : "var(--ink-primary)"}" stroke-width="1.5" />
                            <text x="${x + 10}" y="${y + 22}" fill="var(--accent-primary)" font-size="11" font-family="var(--font-mono)" font-weight="bold">[${_esc(node.type || "实体")}]</text>
                            <text x="${x + 10}" y="${y + 40}" fill="var(--ink-primary)" font-size="13" font-weight="bold">${_esc((node.label || node.id || "").slice(0, 16))}</text>
                        </g>
                    `;
                })
                .join("");

            body.innerHTML = `
                ${
                    nodes.length
                        ? `<div class="ss-graph-svg-wrap">
                            <svg width="720" height="${svgH}" viewBox="0 0 720 ${svgH}" style="display:block; margin:0 auto;">
                                ${edgeSvg}
                                ${nodeSvg}
                            </svg>
                        </div>`
                        : ""
                }
                <div class="ss-forensic-grid">
                    <div class="ss-forensic-box">
                        <div class="k-label">实体属性明细</div>
                        ${
                            nodes
                                .map((n) => {
                                    const attrs = Object.entries(n.attributes || {})
                                        .map(([k, v]) => `${_esc(k)}: ${_esc(v)}`)
                                        .join(" ｜ ");
                                    return `<div class="ss-forensic-frame-line"><strong>[${_esc(n.type || "")}] ${_esc(n.label || "")}</strong>${attrs ? `<div style="color:var(--ink-secondary);">${attrs}</div>` : ""}</div>`;
                                })
                                .join("") || `<div class="ss-empty-hint">无节点</div>`
                        }
                    </div>
                    <div class="ss-forensic-box">
                        <div class="k-label">因果关系链</div>
                        ${
                            edges
                                .map(
                                    (e) => `<div class="ss-forensic-frame-line"><strong>${_esc(e.source)} → ${_esc(e.target)}</strong> [${_esc(e.label || "")}]：${_esc(e.description || "")}</div>`
                                )
                                .join("") || `<div class="ss-empty-hint">无关系记录</div>`
                        }
                    </div>
                </div>
            `;
        }
    }

    function openImageLightbox(src) {
        if (!src) return;
        const lb = document.getElementById("ss-image-lightbox");
        const img = document.getElementById("ss-image-lightbox-img");
        if (!lb || !img) return;
        img.src = src;
        lb.style.display = "flex";
    }

    // ----------------------------------------------------------
    // 框架手工新建 / 编辑弹窗
    // ----------------------------------------------------------

    function openFrameworkEditModal(fw) {
        const modal = document.getElementById("ss-fw-edit-modal");
        if (!modal) return;
        state.editingFrameworkId = fw ? fw.id : null;
        document.getElementById("ss-fw-modal-heading").textContent = fw ? `编辑框架 #${fw.id}` : "手工新建爆款框架";
        document.getElementById("ss-fw-edit-title").value = fw ? fw.title || "" : "";
        document.getElementById("ss-fw-edit-tags").value = fw ? (fw.use_case_tags || []).join("、") : "情感故事、AI漫剧";
        document.getElementById("ss-fw-edit-engine").value = fw ? fw.core_engine || "" : "";
        document.getElementById("ss-fw-edit-arc").value = fw ? fw.emotion_arc || "" : "";

        const slotsWrap = document.getElementById("ss-fw-edit-slots-list");
        slotsWrap.innerHTML = "";
        const slots = fw && Array.isArray(fw.slots) && fw.slots.length ? fw.slots : [
            { slot_name: "槽1：开头钩子", abstract_structure: "{主角} 在 {场景} 遇到 {反差事件}", original_example: "", visual_notes: "" },
        ];
        slots.forEach((s) => appendFrameworkEditSlotRow(s));
        modal.style.display = "flex";
    }

    function closeFrameworkEditModal() {
        const modal = document.getElementById("ss-fw-edit-modal");
        if (modal) modal.style.display = "none";
        state.editingFrameworkId = null;
    }

    function appendFrameworkEditSlotRow(slot) {
        const wrap = document.getElementById("ss-fw-edit-slots-list");
        if (!wrap) return;
        const row = document.createElement("div");
        row.className = "ss-fw-edit-slot-row";
        row.innerHTML = `
            <input type="text" class="ss-edit-slot-name" placeholder="槽位名（如：槽1：高阶旁观钩子）" value="${_esc(slot.slot_name || "")}">
            <input type="text" class="ss-edit-slot-abs" placeholder="抽象结构（可用 {变量}）" value="${_esc(slot.abstract_structure || "")}">
            <input type="text" class="ss-edit-slot-ex" placeholder="原片填入元素" value="${_esc(slot.original_example || "")}">
            <input type="text" class="ss-edit-slot-vis" placeholder="画面/漫剧要点" value="${_esc(slot.visual_notes || "")}">
            <button type="button" class="btn-text ss-edit-slot-del" title="删除此槽">✕</button>
        `;
        row.querySelector(".ss-edit-slot-del").addEventListener("click", () => row.remove());
        wrap.appendChild(row);
    }

    async function handleSaveFrameworkModal(e) {
        e.preventDefault();
        const title = document.getElementById("ss-fw-edit-title").value.trim();
        const tagsRaw = document.getElementById("ss-fw-edit-tags").value.trim();
        const core_engine = document.getElementById("ss-fw-edit-engine").value.trim();
        const emotion_arc = document.getElementById("ss-fw-edit-arc").value.trim();
        const use_case_tags = tagsRaw.split(/[,，、/\s]+/).map((x) => x.trim()).filter(Boolean);

        const slots = [];
        document.querySelectorAll("#ss-fw-edit-slots-list .ss-fw-edit-slot-row").forEach((r) => {
            const slot_name = r.querySelector(".ss-edit-slot-name").value.trim();
            const abstract_structure = r.querySelector(".ss-edit-slot-abs").value.trim();
            const original_example = r.querySelector(".ss-edit-slot-ex").value.trim();
            const visual_notes = r.querySelector(".ss-edit-slot-vis").value.trim();
            if (slot_name || abstract_structure) {
                slots.push({ slot_name, abstract_structure, original_example, visual_notes });
            }
        });

        if (!title) {
            _toast("请填写框架标题", "error");
            return;
        }

        const existing = state.editingFrameworkId
            ? state.frameworks.find((x) => x.id === state.editingFrameworkId)
            : null;
        const payload = {
            title,
            use_case_tags,
            core_engine,
            emotion_arc,
            slots,
            pov_variants: existing ? existing.pov_variants || [] : [],
            source_type: existing ? existing.source_type || "manual" : "manual",
            source_url: existing ? existing.source_url || "" : "",
            source_note_id: existing ? existing.source_note_id || "" : "",
            source_transcript: existing ? existing.source_transcript || "" : "",
            contact_sheets: existing ? existing.contact_sheets || [] : [],
            forensic_data: existing ? existing.forensic_data || {} : {},
        };

        try {
            if (state.editingFrameworkId) {
                await _api(`/api/story-studio/frameworks/${state.editingFrameworkId}`, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                _toast("框架已更新", "success");
            } else {
                await _api("/api/story-studio/frameworks", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                _toast("框架已新建保存", "success");
            }
            closeFrameworkEditModal();
            await Promise.all([loadSummary(), loadFrameworks()]);
        } catch (err) {
            _toast(`保存失败: ${err.message}`, "error");
        }
    }

    // ----------------------------------------------------------
    // 03 · 故事素材库（一卡双层：完整原文 + 5维 AI 可提取要素）
    // ----------------------------------------------------------

    function addMaterialToRecipe(matId, role = "auto_blend") {
        const id = Number(matId);
        if (!id) return;
        state.selectedMaterialIds.add(id);
        if (!state.materialRoles[id]) {
            state.materialRoles[id] = role;
        }
    }

    function removeMaterialFromRecipe(matId) {
        const id = Number(matId);
        state.selectedMaterialIds.delete(id);
        delete state.materialRoles[id];
    }

    function _renderMatElementsMiniPreview(elements) {
        const elems = elements || {};
        return ELEMENT_META.map((meta) => {
            const count = (elems[meta.key] || []).length;
            return `<span class="ss-elem-mini-chip ${count > 0 ? "has-items" : ""}">${_esc(meta.label)} ×${count}</span>`;
        }).join("");
    }

    async function loadMaterials(renderNow = true) {
        const params = new URLSearchParams();
        if (state.selectedMatOrigin && state.selectedMatOrigin !== "all") {
            params.set("origin", state.selectedMatOrigin);
        }
        if (state.selectedMatTag && state.selectedMatTag !== "all") {
            params.set("tag", state.selectedMatTag);
        }
        if (state.matSearch.trim()) {
            params.set("q", state.matSearch.trim());
        }
        try {
            const qs = params.toString() ? `?${params.toString()}` : "";
            state.materials = await _api(`/api/story-studio/materials${qs}`);
            if (renderNow) {
                renderMaterialsList();
                if (state.activeMaterialId) {
                    const found = state.materials.find((x) => x.id === state.activeMaterialId);
                    if (found) renderMaterialDetail(found);
                }
            }
        } catch (e) {
            const box = document.getElementById("ss-materials-list");
            if (box) box.innerHTML = `<div class="lead-text" style="color:var(--accent-primary);">加载种子库失败: ${_esc(e.message)}</div>`;
        }
    }

    function renderMaterialsList() {
        const container = document.getElementById("ss-materials-list");
        const selBar = document.getElementById("ss-mat-selection-bar");
        const selCount = document.getElementById("ss-mat-selected-count");
        if (selCount) selCount.textContent = String(state.selectedMaterialIds.size);
        if (selBar) selBar.style.display = state.selectedMaterialIds.size > 0 ? "flex" : "none";

        if (!container) return;
        if (!state.materials.length) {
            container.innerHTML = `<div class="aside-box"><p class="lead-text">暂无符合条件的故事种子。点击上方「✨ AI 批量出故事种子」一键生成原创灵感，或点击「+ 投喂外部语料 / 手工录入」将新闻、热评浓缩成 200 字因果种子。</p></div>`;
            return;
        }

        container.innerHTML = state.materials
            .map((m) => {
                const checked = state.selectedMaterialIds.has(m.id) ? "checked" : "";
                const typeLabel = MATERIAL_TYPE_LABELS[m.material_type] || "故事种子";
                const tagsHtml = (m.tags || []).map((t) => `<span class="ss-tag-pill">${_esc(t)}</span>`).join("");
                return `
                    <article class="ss-material-card is-clickable ${checked ? "is-selected" : ""}" data-open-mat-id="${m.id}">
                        <div class="ss-mat-card-head">
                            <label class="ss-mat-check-label" onclick="event.stopPropagation()">
                                <input type="checkbox" class="ss-mat-checkbox" data-mat-id="${m.id}" ${checked}>
                                <span class="ss-mat-type-badge">${_esc(typeLabel)}</span>
                                <h4 class="ss-mat-title">${_esc(m.title)}</h4>
                            </label>
                            <button type="button" class="btn-text ss-btn-del-mat" data-mat-id="${m.id}">删除</button>
                        </div>
                        <div class="ss-tag-row">
                            ${tagsHtml}
                            ${m.emotion_tone ? `<span class="ss-tone-badge">${_esc(m.emotion_tone)}</span>` : ""}
                            ${m.source_info ? `<span class="ss-tag-pill">${_esc(m.source_info)}</span>` : ""}
                        </div>
                        ${m.summary ? `<div class="ss-mat-summary">${_esc(m.summary)}</div>` : ""}
                        ${m.content ? `<div class="ss-mat-content ss-line-clamp-3">${_esc(m.content)}</div>` : ""}
                        <div class="ss-mat-elem-preview">${_renderMatElementsMiniPreview(m.elements)}</div>
                    </article>
                `;
            })
            .join("");

        container.querySelectorAll("[data-open-mat-id]").forEach((card) => {
            card.addEventListener("click", () => {
                const id = Number(card.getAttribute("data-open-mat-id"));
                openMaterialDetail(id);
            });
        });

        container.querySelectorAll(".ss-mat-checkbox").forEach((cb) => {
            cb.addEventListener("change", (e) => {
                e.stopPropagation();
                const id = Number(cb.getAttribute("data-mat-id"));
                if (cb.checked) addMaterialToRecipe(id);
                else removeMaterialFromRecipe(id);
                renderMaterialsList();
                renderFusionConfigPanel();
            });
        });

        container.querySelectorAll(".ss-btn-del-mat").forEach((btn) => {
            btn.addEventListener("click", async (e) => {
                e.stopPropagation();
                const id = Number(btn.getAttribute("data-mat-id"));
                await deleteMaterialById(id);
            });
        });
    }

    async function deleteMaterialById(id) {
        if (!confirm("确认删除这条素材吗？")) return;
        try {
            await _api(`/api/story-studio/materials/${id}`, { method: "DELETE" });
            removeMaterialFromRecipe(id);
            if (state.activeMaterialId === id) {
                closeMaterialDetail();
            }
            _toast("素材已删除", "success");
            await Promise.all([loadSummary(), loadMaterials()]);
            renderFusionConfigPanel();
        } catch (e) {
            _toast(`删除失败: ${e.message}`, "error");
        }
    }

    function openMaterialDetail(matId) {
        const found = state.materials.find((x) => x.id === Number(matId));
        if (!found) return;
        state.activeMaterialId = found.id;
        state.materialDetailEditing = false;
        const gridView = document.getElementById("ss-mat-grid-view");
        const detailView = document.getElementById("ss-mat-detail-view");
        if (gridView) gridView.style.display = "none";
        if (detailView) detailView.style.display = "block";
        renderMaterialDetail(found);
    }

    function closeMaterialDetail() {
        state.activeMaterialId = null;
        state.materialDetailEditing = false;
        const gridView = document.getElementById("ss-mat-grid-view");
        const detailView = document.getElementById("ss-mat-detail-view");
        if (detailView) detailView.style.display = "none";
        if (gridView) gridView.style.display = "block";
    }

    function _buildEngineSelectOptions() {
        const engines = (state.enginesMeta && state.enginesMeta.engines) || [];
        if (!engines.length) {
            return `<option value="auto">自动选择</option><option value="openai">OpenAI 接口</option><option value="cli">本地 CLI</option>`;
        }
        const optAuto = `<option value="auto">自动选择</option>`;
        return (
            optAuto +
            engines
                .map((e) => `<option value="${_esc(e.id)}" ${e.available ? "" : "disabled"}>${_esc(e.label)}${e.available ? "" : "（未配置）"}</option>`)
                .join("")
        );
    }

    function renderMaterialDetail(mat) {
        const container = document.getElementById("ss-mat-detail-body");
        if (!container || !mat) return;
        const elems = mat.elements || {};
        const typeKey = mat.material_type || mat.granularity || "story_seed";
        const typeLabel = MATERIAL_TYPE_LABELS[typeKey] || "故事种子";
        const tags = Array.isArray(mat.tags) ? mat.tags.filter(Boolean) : [];

        if (state.materialDetailEditing) {
            const elemInputsHtml = ELEMENT_META.map((meta) => {
                const items = elems[meta.key] || [];
                return `
                    <div class="form-group">
                        <label>${_esc(meta.label)}（每行一条）</label>
                        <textarea class="ss-mat-elem-input" data-elem-key="${_esc(meta.key)}" rows="2" placeholder="${_esc(meta.placeholder)}">${_esc(items.join("\n"))}</textarea>
                    </div>
                `;
            }).join("");

            container.innerHTML = `
                <div class="ss-seed-edit-panel">
                    <div class="ss-seed-header">
                        <h3 class="ss-seed-title" style="font-size:1.15rem;">正在编辑故事种子</h3>
                        <button type="button" id="ss-btn-cancel-mat-edit" class="btn-text ss-seed-edit-btn">取消</button>
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-title">素材标题</label>
                        <input type="text" id="ss-mat-edit-title" value="${_esc(mat.title)}">
                    </div>
                    <div class="ss-seed-edit-grid">
                        <div class="form-group">
                            <label for="ss-mat-edit-type">类型</label>
                            <select id="ss-mat-edit-type">
                                <option value="story_seed" ${typeKey === "story_seed" ? "selected" : ""}>故事种子（150~300字因果卡）</option>
                                <option value="full_story" ${typeKey === "full_story" ? "selected" : ""}>完整故事</option>
                                <option value="snippet" ${typeKey === "snippet" ? "selected" : ""}>局部片段</option>
                            </select>
                        </div>
                        <div class="form-group">
                            <label for="ss-mat-edit-tone">情绪基调</label>
                            <input type="text" id="ss-mat-edit-tone" value="${_esc(mat.emotion_tone || "")}" placeholder="如：先抑后扬・痛点反转">
                        </div>
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-tags">适用标签（逗号或顿号分隔）</label>
                        <input type="text" id="ss-mat-edit-tags" value="${_esc(tags.join("、"))}">
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-summary">一句话钩子</label>
                        <input type="text" id="ss-mat-edit-summary" value="${_esc(mat.summary || "")}">
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-content">因果正文 / 完整故事</label>
                        <textarea id="ss-mat-edit-content" rows="9">${_esc(mat.content || "")}</textarea>
                    </div>
                    <div class="ss-seed-edit-elems">
                        <div class="ss-seed-section-label" style="margin-bottom:0.55rem;">5 维可拼装要素</div>
                        ${elemInputsHtml}
                    </div>
                    <div class="ss-seed-edit-actions">
                        <button type="button" id="ss-btn-save-mat-detail" class="btn-primary" style="width:auto; padding:0.45rem 1.25rem;">保存修改</button>
                        <button type="button" id="ss-btn-cancel-mat-edit-bottom" class="btn-text ss-seed-edit-btn">取消编辑</button>
                    </div>
                </div>
            `;

            const cancelFn = () => {
                state.materialDetailEditing = false;
                renderMaterialDetail(mat);
            };
            document.getElementById("ss-btn-cancel-mat-edit")?.addEventListener("click", cancelFn);
            document.getElementById("ss-btn-cancel-mat-edit-bottom")?.addEventListener("click", cancelFn);
            document.getElementById("ss-btn-save-mat-detail")?.addEventListener("click", () =>
                handleSaveMaterialDetail(mat.id, mat.source_info || "")
            );
            return;
        }

        const elemRowsHtml = ELEMENT_META.map((meta) => {
            const items = elems[meta.key] || [];
            let valHtml = `<span class="ss-seed-empty">暂无</span>`;
            if (items.length === 1) {
                valHtml = `<span>${_esc(items[0])}</span>`;
            } else if (items.length > 1) {
                const totalLen = items.reduce((acc, s) => acc + String(s || "").length, 0);
                if (items.length <= 4 && totalLen <= 95 && !items.some((s) => String(s).length > 36)) {
                    valHtml = items.map((x) => _esc(x)).join(`<span class="ss-seed-sep"> · </span>`);
                } else {
                    valHtml = `<ul class="ss-seed-elem-ul">${items.map((x) => `<li>${_esc(x)}</li>`).join("")}</ul>`;
                }
            }
            return `
                <div class="ss-seed-elem-row">
                    <div class="ss-seed-elem-label">${_esc(meta.label)}${items.length ? `<span class="ss-seed-elem-cnt">${items.length}</span>` : ""}</div>
                    <div class="ss-seed-elem-val">${valHtml}</div>
                </div>
            `;
        }).join("");

        container.innerHTML = `
            <article class="ss-seed-reader">
                <header class="ss-seed-header">
                    <h2 class="ss-seed-title">${_esc(mat.title)}</h2>
                    <div class="ss-seed-header-actions">
                        <span class="ss-seed-source">${_esc(mat.source_info || "素材库")}</span>
                        <button type="button" id="ss-btn-toggle-mat-edit" class="btn-text ss-seed-edit-btn">✎ 编辑</button>
                    </div>
                </header>

                <div class="ss-seed-meta-row">
                    <span class="ss-seed-type-tag">${_esc(typeLabel)}</span>
                    ${mat.emotion_tone ? `<span class="ss-seed-tone-text">情绪：${_esc(mat.emotion_tone)}</span>` : ""}
                    ${tags.map((t) => `<span class="ss-seed-tag-inline">#${_esc(t)}</span>`).join("")}
                </div>

                ${
                    mat.summary
                        ? `<div class="ss-seed-hook"><span class="ss-seed-kicker">一句话钩子</span><p>${_esc(mat.summary)}</p></div>`
                        : ""
                }

                <section class="ss-seed-body">
                    <div class="ss-seed-section-label">因果正文</div>
                    <div class="ss-seed-prose">${_esc(mat.content || "（暂无正文）")}</div>
                </section>

                <section class="ss-seed-elems">
                    <div class="ss-seed-elems-head">
                        <span class="ss-seed-section-label">附带 5 维要素</span>
                        <div class="ss-seed-elems-tools">
                            <select id="ss-mat-detail-engine" class="ss-seed-engine-select">
                                ${_buildEngineSelectOptions()}
                            </select>
                            <button type="button" id="ss-btn-ai-extract-elems" class="btn-text ss-seed-ai-btn">✨ AI 提炼 / 刷新要素</button>
                        </div>
                    </div>
                    <div class="ss-seed-elem-list">
                        ${elemRowsHtml}
                    </div>
                </section>
            </article>
        `;

        document.getElementById("ss-btn-toggle-mat-edit")?.addEventListener("click", () => {
            state.materialDetailEditing = true;
            renderMaterialDetail(mat);
        });
        const btnExtract = document.getElementById("ss-btn-ai-extract-elems");
        if (btnExtract) {
            btnExtract.addEventListener("click", () => handleExtractMaterialElements(mat.id, btnExtract));
        }
    }

    async function handleSaveMaterialDetail(matId, origSourceInfo) {
        const title = (document.getElementById("ss-mat-edit-title")?.value || "").trim();
        if (!title) {
            _toast("素材标题不能为空", "error");
            return;
        }
        const material_type = document.getElementById("ss-mat-edit-type")?.value || "story_seed";
        const emotion_tone = (document.getElementById("ss-mat-edit-tone")?.value || "").trim();
        const tagsRaw = (document.getElementById("ss-mat-edit-tags")?.value || "").trim();
        const summary = (document.getElementById("ss-mat-edit-summary")?.value || "").trim();
        const content = (document.getElementById("ss-mat-edit-content")?.value || "").trim();
        const tags = tagsRaw.split(/[,，、/\s]+/).map((x) => x.trim()).filter(Boolean);

        const elements = {};
        document.querySelectorAll(".ss-mat-elem-input").forEach((ta) => {
            const key = ta.getAttribute("data-elem-key");
            if (key) {
                elements[key] = (ta.value || "")
                    .split(/\r?\n/)
                    .map((x) => x.trim())
                    .filter(Boolean);
            }
        });

        try {
            const resp = await _api(`/api/story-studio/materials/${matId}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    title,
                    material_type,
                    tags,
                    summary,
                    content,
                    elements,
                    emotion_tone,
                    source_info: origSourceInfo,
                }),
            });
            _toast("素材与 5 维要素已保存", "success");
            state.materialDetailEditing = false;
            await loadMaterials(false);
            if (resp.data) renderMaterialDetail(resp.data);
            renderMaterialsList();
            renderFusionConfigPanel();
        } catch (e) {
            _toast(`保存失败: ${e.message}`, "error");
        }
    }

    async function handleExtractMaterialElements(matId, btnEl) {
        const engine = document.getElementById("ss-mat-detail-engine")?.value || "auto";
        const origText = btnEl ? btnEl.textContent : "✨ AI 提炼 / 刷新要素";
        if (btnEl) {
            btnEl.disabled = true;
            btnEl.textContent = "提炼中...";
        }
        try {
            const resp = await _api(`/api/story-studio/materials/${matId}/extract-elements`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ engine, model: "" }),
            });
            _toast("AI 5 维要素提炼完成！", "success");
            await loadMaterials(false);
            if (resp.data) renderMaterialDetail(resp.data);
            renderMaterialsList();
            renderFusionConfigPanel();
        } catch (e) {
            _toast(`提炼失败: ${e.message}`, "error");
        } finally {
            if (btnEl) {
                btnEl.disabled = false;
                btnEl.textContent = origText;
            }
        }
    }

    async function handleManualMaterialSubmit(e) {
        e.preventDefault();
        const title = document.getElementById("ss-mat-form-title").value.trim();
        const material_type = document.getElementById("ss-mat-form-type").value;
        const tagsRaw = document.getElementById("ss-mat-form-tags").value.trim();
        const emotion_tone = document.getElementById("ss-mat-form-tone").value.trim();
        const content = document.getElementById("ss-mat-form-content").value.trim();
        const tags = tagsRaw.split(/[,，、/\s]+/).map((x) => x.trim()).filter(Boolean);

        try {
            await _api("/api/story-studio/materials", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    title,
                    material_type,
                    tags,
                    emotion_tone,
                    summary: content.slice(0, 80),
                    content,
                    elements: {},
                    source_info: "手工录入",
                }),
            });
            e.target.reset();
            _toast(`素材《${title}》已入库`, "success");
            await Promise.all([loadSummary(), loadMaterials()]);
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`保存失败: ${err.message}`, "error");
        }
    }

    async function handleAiOrganizeMaterial() {
        const rawEl = document.getElementById("ss-mat-ai-raw");
        const engEl = document.getElementById("ss-mat-ai-engine");
        const modEl = document.getElementById("ss-mat-ai-model");
        const btn = document.getElementById("ss-btn-ai-organize-mat");
        const raw_text = (rawEl && rawEl.value || "").trim();
        if (!raw_text) {
            _toast("请先粘贴一段外部语料（新闻/热评/故事原文）", "error");
            return;
        }
        if (btn) {
            btn.disabled = true;
            btn.textContent = "正在浓缩提炼...";
        }
        try {
            const resp = await _api("/api/story-studio/materials/ai-organize", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    raw_text,
                    engine: (engEl && engEl.value) || "auto",
                    model: (modEl && modEl.value) || "",
                    auto_save: true,
                }),
            });
            if (rawEl) rawEl.value = "";
            const saved = resp.data || resp.organized || {};
            _toast(`已浓缩为 200 字因果种子并入库《${saved.title || "新种子"}》`, "success");
            await Promise.all([loadSummary(), loadMaterials()]);
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`提炼失败: ${err.message}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = "✨ 浓缩提炼并入种子库";
            }
        }
    }

    function renderBrainstormSelectors() {
        const fwSel = document.getElementById("ss-bs-fw-select");
        if (fwSel) {
            const cur = fwSel.value;
            fwSel.innerHTML =
                `<option value="0">不限定框架（自由反差构思）</option>` +
                state.frameworks
                    .map((fw) => `<option value="${fw.id}">${_esc(fw.title)} (${(fw.slots || []).length}槽)</option>`)
                    .join("");
            if (cur && (cur === "0" || state.frameworks.some((x) => String(x.id) === cur))) {
                fwSel.value = cur;
            }
        }
        const accSel = document.getElementById("ss-bs-account-select");
        if (accSel) {
            const curAcc = accSel.value;
            accSel.innerHTML =
                `<option value="0">不限定账号</option>` +
                state.accounts
                    .map((a) => `<option value="${a.id}">${_esc(a.name)} · ${_esc(a.platform || "")}</option>`)
                    .join("");
            if (curAcc) accSel.value = curAcc;
        }
    }

    async function handleBrainstormSeeds() {
        const fwSel = document.getElementById("ss-bs-fw-select");
        const accSel = document.getElementById("ss-bs-account-select");
        const hotCb = document.getElementById("ss-bs-use-hotspots");
        const cntSel = document.getElementById("ss-bs-count");
        const engSel = document.getElementById("ss-bs-engine");
        const modSel = document.getElementById("ss-bs-model");
        const dirEl = document.getElementById("ss-bs-direction");
        const btn = document.getElementById("ss-btn-run-brainstorm");
        const resBox = document.getElementById("ss-brainstorm-results");

        if (btn) {
            btn.disabled = true;
            btn.textContent = "正在发散构思...";
        }
        if (resBox) {
            resBox.innerHTML = `<div class="ss-progress-line">正在结合结构曲线与定位批量生成原创故事种子...</div>`;
        }
        try {
            const resp = await _api("/api/story-studio/materials/brainstorm", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    framework_id: Number((fwSel && fwSel.value) || 0),
                    account_id: Number((accSel && accSel.value) || 0),
                    use_hotspots: Boolean(hotCb && hotCb.checked),
                    direction: (dirEl && dirEl.value || "").trim(),
                    count: Number((cntSel && cntSel.value) || 5),
                    engine: (engSel && engSel.value) || "auto",
                    model: (modSel && modSel.value) || "",
                }),
            });
            state.brainstormSeeds = resp.seeds || [];
            renderBrainstormResults();
            _toast(
                `已生成 ${state.brainstormSeeds.length} 个候选故事种子${resp.hotspots_used ? `（参考了 ${resp.hotspots_used} 条全网热点）` : ""}`,
                "success"
            );
        } catch (err) {
            if (resBox) {
                resBox.innerHTML = `<div class="ss-progress-line" style="color:var(--accent-primary);">生成失败: ${_esc(err.message)}</div>`;
            }
            _toast(`生成种子失败: ${err.message}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = "⚡ 生成候选种子";
            }
        }
    }

    function renderBrainstormResults() {
        const resBox = document.getElementById("ss-brainstorm-results");
        if (!resBox) return;
        const seeds = state.brainstormSeeds || [];
        if (!seeds.length) {
            resBox.innerHTML = `<div class="ss-empty-hint">未生成有效故事种子，请调整方向或模型重试。</div>`;
            return;
        }
        resBox.innerHTML = `<div class="ss-brainstorm-grid">${seeds
            .map((s, idx) => {
                const tagsHtml = (s.tags || []).map((t) => `<span class="ss-tag-pill">${_esc(t)}</span>`).join("");
                return `
                    <article class="ss-brainstorm-card" data-bs-idx="${idx}">
                        <div class="ss-brainstorm-head">
                            <h5 class="ss-brainstorm-title">${_esc(s.title)}</h5>
                            ${s.emotion_tone ? `<span class="ss-tone-badge">${_esc(s.emotion_tone)}</span>` : ""}
                        </div>
                        <div class="ss-tag-row">${tagsHtml}</div>
                        ${s.summary ? `<div class="ss-mat-summary">${_esc(s.summary)}</div>` : ""}
                        <div class="ss-mat-content" style="white-space:pre-wrap;">${_esc(s.content)}</div>
                        <div class="ss-mat-elem-preview">${_renderMatElementsMiniPreview(s.elements)}</div>
                        <div class="ss-brainstorm-actions">
                            <button type="button" class="btn-text ss-btn-bs-save" data-bs-idx="${idx}" style="border:1px solid var(--ink-primary); padding:0.28rem 0.7rem; font-size:0.78rem;">+ 收入种子库</button>
                            <button type="button" class="btn-primary ss-btn-bs-fuse" data-bs-idx="${idx}" style="width:auto; padding:0.28rem 0.75rem; font-size:0.78rem;">⚡ 入库并直接去融合</button>
                        </div>
                    </article>
                `;
            })
            .join("")}</div>`;

        resBox.querySelectorAll(".ss-btn-bs-save").forEach((btn) => {
            btn.addEventListener("click", () => _saveBrainstormCandidate(Number(btn.getAttribute("data-bs-idx")), false, btn));
        });
        resBox.querySelectorAll(".ss-btn-bs-fuse").forEach((btn) => {
            btn.addEventListener("click", () => _saveBrainstormCandidate(Number(btn.getAttribute("data-bs-idx")), true, btn));
        });
    }

    async function _saveBrainstormCandidate(idx, goFusion, btnEl) {
        const seed = (state.brainstormSeeds || [])[idx];
        if (!seed) return;
        if (btnEl) btnEl.disabled = true;
        try {
            const resp = await _api("/api/story-studio/materials", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    title: seed.title,
                    material_type: "story_seed",
                    tags: seed.tags || [],
                    summary: seed.summary || "",
                    content: seed.content || "",
                    elements: seed.elements || {},
                    emotion_tone: seed.emotion_tone || "",
                    source_info: "AI 灵感种子",
                }),
            });
            const saved = resp.data;
            if (btnEl) btnEl.textContent = "✓ 已入库";
            _toast(`已收入种子库：《${seed.title}》`, "success");
            await Promise.all([loadSummary(), loadMaterials()]);
            if (goFusion && saved) {
                addMaterialToRecipe(saved.id, "main_story");
                const fwSel = document.getElementById("ss-bs-fw-select");
                const chosenFw = Number((fwSel && fwSel.value) || 0);
                renderFusionConfigPanel();
                switchSubTab("fusion");
                setTimeout(() => {
                    const fusFw = document.getElementById("ss-fusion-fw-select");
                    if (fusFw && chosenFw >= 0) {
                        fusFw.value = String(chosenFw);
                        onFusionFrameworkChanged();
                    }
                }, 80);
            } else {
                renderFusionConfigPanel();
            }
        } catch (err) {
            if (btnEl) btnEl.disabled = false;
            _toast(`保存种子失败: ${err.message}`, "error");
        }
    }

    // ----------------------------------------------------------
    // 04 · 融合改编工坊（可组合角色 × 可选框架/自由重组）
    // ----------------------------------------------------------

    async function loadFusions() {
        try {
            state.fusions = await _api("/api/story-studio/fusions");
            if (!state.activeFusion && state.fusions.length > 0) {
                state.activeFusion = state.fusions[0];
            }
        } catch (e) {
            state.fusions = [];
        }
    }

    function renderFusionRecipeList() {
        const box = document.getElementById("ss-fusion-recipe-list");
        if (!box) return;
        const selectedIds = Array.from(state.selectedMaterialIds);
        if (!selectedIds.length) {
            box.innerHTML = `<span class="ss-empty-hint">尚未勾选素材（可在下方勾选，或直接填写下方新选题构想）</span>`;
            return;
        }

        box.innerHTML = selectedIds
            .map((id) => {
                const mat = state.materials.find((x) => Number(x.id) === Number(id));
                if (!mat) return "";
                const curRole = state.materialRoles[id] || "auto_blend";
                const granLabel = MATERIAL_TYPE_LABELS[mat.material_type] || (mat.granularity === "snippet" ? "片段" : "完整故事");
                const roleOptsHtml = MATERIAL_ROLE_OPTIONS.map(
                    (opt) => `<option value="${_esc(opt.value)}" ${curRole === opt.value ? "selected" : ""}>${_esc(opt.label)}</option>`
                ).join("");
                return `
                    <div class="ss-recipe-row" data-recipe-mat-id="${mat.id}">
                        <div class="ss-recipe-row-head">
                            <div>
                                <span class="ss-mat-type-badge">${_esc(granLabel)}</span>
                                <span class="ss-recipe-title">${_esc(mat.title)}</span>
                            </div>
                            <button type="button" class="btn-text ss-recipe-del-btn" data-mat-id="${mat.id}" style="font-size:0.74rem;">移除</button>
                        </div>
                        <div class="ss-recipe-role-row">
                            <span class="ss-recipe-role-label">取材角色</span>
                            <select class="ss-recipe-role-select" data-mat-id="${mat.id}">${roleOptsHtml}</select>
                        </div>
                    </div>
                `;
            })
            .filter(Boolean)
            .join("");

        box.querySelectorAll(".ss-recipe-role-select").forEach((sel) => {
            sel.addEventListener("change", () => {
                const id = Number(sel.getAttribute("data-mat-id"));
                state.materialRoles[id] = sel.value || "auto_blend";
            });
        });

        box.querySelectorAll(".ss-recipe-del-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                const id = Number(btn.getAttribute("data-mat-id"));
                removeMaterialFromRecipe(id);
                renderMaterialsList();
                renderFusionConfigPanel();
            });
        });
    }

    function renderFusionConfigPanel() {
        const fwSel = document.getElementById("ss-fusion-fw-select");
        if (fwSel) {
            const curVal = fwSel.value;
            const freeOpt = `<option value="0">自由重组（不套固定框架 · AI 自主设计节奏）</option>`;
            const fwOpts = state.frameworks
                .map((fw) => `<option value="${fw.id}">${_esc(fw.title)} (${(fw.slots || []).length}槽)</option>`)
                .join("");
            fwSel.innerHTML = freeOpt + fwOpts;
            if (curVal === "0" || (curVal && state.frameworks.some((x) => String(x.id) === curVal))) {
                fwSel.value = curVal;
            } else if (state.frameworks.length) {
                fwSel.value = String(state.frameworks[0].id);
            } else {
                fwSel.value = "0";
            }
            onFusionFrameworkChanged();
        }

        const accSel = document.getElementById("ss-fusion-account-select");
        if (accSel) {
            const curAcc = accSel.value;
            accSel.innerHTML =
                `<option value="0">不绑定账号（通用输出）</option>` +
                state.accounts
                    .map((a) => `<option value="${a.id}">${_esc(a.name)} · ${_esc(a.platform || "")}</option>`)
                    .join("");
            if (curAcc) accSel.value = curAcc;
        }

        renderFusionRecipeList();

        const matBox = document.getElementById("ss-fusion-mats-picker");
        if (matBox) {
            if (!state.materials.length) {
                matBox.innerHTML = `<span class="ss-empty-hint">暂无已存素材，可直接在下方输入新选题构想</span>`;
            } else {
                matBox.innerHTML = state.materials
                    .map((m) => {
                        const checked = state.selectedMaterialIds.has(m.id) ? "checked" : "";
                        const label = MATERIAL_TYPE_LABELS[m.material_type] || (m.granularity === "snippet" ? "情节片段" : "完整故事");
                        return `
                            <label class="ss-fusion-mat-item">
                                <input type="checkbox" class="ss-fusion-mat-cb" data-mat-id="${m.id}" ${checked}>
                                <span class="ss-mat-type-badge">${_esc(label)}</span>
                                <span>${_esc(m.title)}</span>
                            </label>
                        `;
                    })
                    .join("");
                matBox.querySelectorAll(".ss-fusion-mat-cb").forEach((cb) => {
                    cb.addEventListener("change", () => {
                        const id = Number(cb.getAttribute("data-mat-id"));
                        if (cb.checked) addMaterialToRecipe(id);
                        else removeMaterialFromRecipe(id);
                        renderFusionRecipeList();
                        renderMaterialsList();
                    });
                });
            }
        }

        renderFusionHistoryList();
    }

    function onFusionFrameworkChanged() {
        const fwSel = document.getElementById("ss-fusion-fw-select");
        const povSel = document.getElementById("ss-fusion-pov-select");
        const hintBox = document.getElementById("ss-fusion-fw-hint");
        if (!fwSel || !povSel) return;

        if (String(fwSel.value) === "0") {
            povSel.innerHTML = [
                "自由视角（AI 自动选最有张力的视角）",
                "旁观者反差视角",
                "第一人称沉浸视角",
                "悬疑倒叙反转视角",
            ]
                .map((p) => `<option value="${_esc(p)}">${_esc(p)}</option>`)
                .join("");
            if (hintBox) {
                hintBox.innerHTML = `<div><strong>自由重组模式：</strong>不锁定固定槽位，AI 将严格按每条素材指定的取材角色自主设计 5~7 个爆款节奏槽位。</div>`;
            }
            return;
        }

        const fw = state.frameworks.find((x) => String(x.id) === String(fwSel.value));
        if (!fw) {
            povSel.innerHTML = `<option value="原版视角">原版视角</option>`;
            if (hintBox) hintBox.innerHTML = "";
            return;
        }

        const variants = fw.pov_variants || [];
        povSel.innerHTML = variants.length
            ? variants.map((v) => `<option value="${_esc(v.name)}">${_esc(v.name)}</option>`).join("")
            : `<option value="原版视角">原版视角</option>`;

        if (hintBox) {
            hintBox.innerHTML = `
                <div><strong>情绪曲线：</strong>${_esc(fw.emotion_arc || "—")}</div>
                <div><strong>标签：</strong>${(fw.use_case_tags || []).map((t) => _esc(t)).join(" / ")}</div>
            `;
        }
    }

    function renderFusionHistoryList() {
        const wrap = document.getElementById("ss-fusion-history-list");
        if (!wrap) return;
        if (!state.fusions.length) {
            wrap.innerHTML = `<span class="ss-empty-hint">暂无历史融合记录</span>`;
            return;
        }
        wrap.innerHTML = state.fusions
            .map((f) => {
                const active = state.activeFusion && state.activeFusion.id === f.id ? "active" : "";
                const fmtBadge = f.output_format === "dialogue" ? "对白稿" : "漫剧分镜";
                const stBadge = f.status === "scripted" ? "已成稿" : "仅大纲";
                return `
                    <div class="ss-fusion-hist-item ${active}" data-fusion-id="${f.id}">
                        <div class="ss-fusion-hist-title">${_esc(f.title)}</div>
                        <div class="ss-fusion-hist-meta">${_esc(fmtBadge)} · ${_esc(stBadge)} · ${_esc(f.framework_title || "自由重组")}</div>
                    </div>
                `;
            })
            .join("");

        wrap.querySelectorAll("[data-fusion-id]").forEach((el) => {
            el.addEventListener("click", () => {
                const fid = Number(el.getAttribute("data-fusion-id"));
                const found = state.fusions.find((x) => x.id === fid);
                if (found) {
                    state.activeFusion = found;
                    state.scriptEditMode = false;
                    renderFusionHistoryList();
                    renderFusionWorkspace();
                }
            });
        });
    }

    function renderFusionWorkspace() {
        const emptyEl = document.getElementById("ss-fusion-empty");
        const activeEl = document.getElementById("ss-fusion-active");
        const f = state.activeFusion;
        if (!f) {
            if (emptyEl) emptyEl.style.display = "block";
            if (activeEl) activeEl.style.display = "none";
            return;
        }
        if (emptyEl) emptyEl.style.display = "none";
        if (activeEl) activeEl.style.display = "block";

        document.getElementById("ss-active-fusion-title").textContent = f.title || "未命名融合剧本";
        document.getElementById("ss-active-fusion-meta").textContent = `框架：${f.framework_title || "自由重组"} ｜ 视角：${f.pov_variant || "原版视角"} ｜ 状态：${f.status === "scripted" ? "已生成剧本" : "槽位大纲阶段"}`;
        document.getElementById("ss-active-fusion-summary").textContent = f.outline_summary || "";
        document.getElementById("ss-fusion-slots-preview").innerHTML = renderSlotsTableHtml(f.filled_slots || [], true);

        const fmtSel = document.getElementById("ss-fusion-format-select");
        if (fmtSel && f.output_format) {
            fmtSel.value = f.output_format;
        }

        const scriptArea = document.getElementById("ss-fusion-script-preview");
        const editorEl = document.getElementById("ss-fusion-script-editor");
        const saveBtn = document.getElementById("ss-btn-save-script");
        const toggleBtn = document.getElementById("ss-btn-toggle-edit-script");

        if (state.scriptEditMode) {
            if (scriptArea) scriptArea.style.display = "none";
            if (editorEl) {
                editorEl.style.display = "block";
                editorEl.value = f.script_content || "";
            }
            if (saveBtn) saveBtn.style.display = "inline-flex";
            if (toggleBtn) toggleBtn.textContent = "退出编辑预览";
        } else {
            if (editorEl) editorEl.style.display = "none";
            if (saveBtn) saveBtn.style.display = "none";
            if (toggleBtn) toggleBtn.textContent = "编辑文本";
            if (scriptArea) {
                scriptArea.style.display = "block";
                scriptArea.innerHTML = f.script_content
                    ? _renderMd(f.script_content)
                    : `<div class="ss-empty-hint" style="padding:1rem 0;">大纲已就绪！点击上方「🎬 扩写完整剧本」即可生成纯对白剧本或 AI 漫剧分镜。</div>`;
            }
        }
    }

    async function handleGenerateFusionOutline() {
        const fwSel = document.getElementById("ss-fusion-fw-select");
        const povSel = document.getElementById("ss-fusion-pov-select");
        const accSel = document.getElementById("ss-fusion-account-select");
        const fmtSel = document.getElementById("ss-fusion-format-select");
        const engSel = document.getElementById("ss-fusion-engine");
        const modSel = document.getElementById("ss-fusion-model");
        const ideaEl = document.getElementById("ss-fusion-custom-idea");
        const progEl = document.getElementById("ss-fusion-progress");
        const btn = document.getElementById("ss-btn-generate-outline");

        const framework_id = Number((fwSel && fwSel.value) || 0);
        const material_ids = Array.from(state.selectedMaterialIds);
        const material_roles = {};
        material_ids.forEach((mid) => {
            material_roles[String(mid)] = state.materialRoles[mid] || "auto_blend";
        });
        const custom_idea = (ideaEl && ideaEl.value || "").trim();
        if (!material_ids.length && !custom_idea) {
            _toast("请至少勾选 1 条故事素材，或填写一段新选题构想", "error");
            return;
        }

        if (btn) btn.disabled = true;
        if (progEl) {
            progEl.style.display = "block";
            progEl.textContent =
                framework_id === 0
                    ? "正在按素材取材角色自由重组大纲..."
                    : "正在将素材填入框架槽位，生成改编大纲...";
        }

        try {
            const startResp = await _api("/api/story-studio/fusions/outline", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    framework_id,
                    material_ids,
                    material_roles,
                    custom_idea,
                    pov_variant: (povSel && povSel.value) || (framework_id === 0 ? "自由视角" : "原版视角"),
                    account_id: Number((accSel && accSel.value) || 0),
                    output_format: (fmtSel && fmtSel.value) || "comic_storyboard",
                    engine: (engSel && engSel.value) || "auto",
                    model: (modSel && modSel.value) || "",
                }),
            });
            const job = await _pollJob(startResp.job_id, (j) => {
                if (progEl) progEl.textContent = j.step || "生成中...";
            });
            const newFusion = job.result && job.result.fusion;
            if (newFusion) {
                state.activeFusion = newFusion;
                state.scriptEditMode = false;
            }
            _toast("槽位大纲生成完成！", "success");
            await Promise.all([loadSummary(), loadFrameworks(false), loadFusions()]);
            renderFusionHistoryList();
            renderFusionWorkspace();
        } catch (err) {
            _toast(`大纲生成失败: ${err.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
            if (progEl) progEl.style.display = "none";
        }
    }

    async function handleGenerateFusionScript() {
        if (!state.activeFusion) {
            _toast("请先生成或选择一条融合大纲", "error");
            return;
        }
        const fmtSel = document.getElementById("ss-fusion-format-select");
        const engSel = document.getElementById("ss-fusion-engine");
        const modSel = document.getElementById("ss-fusion-model");
        const extraEl = document.getElementById("ss-fusion-script-extra");
        const progEl = document.getElementById("ss-fusion-progress");
        const btn = document.getElementById("ss-btn-generate-script");

        if (btn) btn.disabled = true;
        if (progEl) {
            progEl.style.display = "block";
            progEl.textContent = "正在扩写完整剧本...";
        }

        try {
            const startResp = await _api(`/api/story-studio/fusions/${state.activeFusion.id}/script`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    output_format: (fmtSel && fmtSel.value) || "comic_storyboard",
                    extra_instruction: (extraEl && extraEl.value || "").trim(),
                    engine: (engSel && engSel.value) || "auto",
                    model: (modSel && modSel.value) || "",
                }),
            });
            const job = await _pollJob(startResp.job_id, (j) => {
                if (progEl) progEl.textContent = j.step || "扩写中...";
            });
            const updated = job.result && job.result.fusion;
            if (updated) {
                state.activeFusion = updated;
                state.scriptEditMode = false;
            }
            _toast("剧本生成完成！", "success");
            await loadFusions();
            renderFusionHistoryList();
            renderFusionWorkspace();
        } catch (err) {
            _toast(`剧本生成失败: ${err.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
            if (progEl) progEl.style.display = "none";
        }
    }

    function toggleScriptEditMode() {
        if (!state.activeFusion) return;
        state.scriptEditMode = !state.scriptEditMode;
        renderFusionWorkspace();
    }

    async function handleSaveFusionEdits() {
        if (!state.activeFusion) return;
        const editorEl = document.getElementById("ss-fusion-script-editor");
        const fmtSel = document.getElementById("ss-fusion-format-select");
        const script_content = editorEl ? editorEl.value : state.activeFusion.script_content;
        try {
            const resp = await _api(`/api/story-studio/fusions/${state.activeFusion.id}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    script_content,
                    output_format: (fmtSel && fmtSel.value) || state.activeFusion.output_format,
                }),
            });
            state.activeFusion = resp.data;
            state.scriptEditMode = false;
            _toast("剧本修改已保存", "success");
            await loadFusions();
            renderFusionHistoryList();
            renderFusionWorkspace();
        } catch (err) {
            _toast(`保存失败: ${err.message}`, "error");
        }
    }

    async function handleCopyFusionScript() {
        if (!state.activeFusion || !state.activeFusion.script_content) {
            _toast("当前尚无剧本可复制", "error");
            return;
        }
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(state.activeFusion.script_content);
            } else {
                const ta = document.createElement("textarea");
                ta.value = state.activeFusion.script_content;
                ta.style.position = "fixed";
                ta.style.opacity = "0";
                document.body.appendChild(ta);
                ta.select();
                document.execCommand("copy");
                document.body.removeChild(ta);
            }
            _toast("已复制完整剧本到剪贴板", "success");
        } catch (e) {
            _toast(`复制失败: ${e.message}`, "error");
        }
    }

    window.StoryStudio = {
        initOrRefresh,
        loadSummary,
        loadEngines,
        loadBenchmarkWorks,
        loadMaterials,
        switchSubTab,
    };
})();
