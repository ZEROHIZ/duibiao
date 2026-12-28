/**
 * web/frontend/modules/story_studio.js
 * 核心职责：「爆款框架与母题素材工坊」前端交互模块。
 * 主要功能：
 * 1. 插拔式领域分类注册表（loadDomains & 分类插件管理器）：动态驱动故事剧情、商业财经、知识干货、观点锐评及自定义大类。
 * 2. 01 · 作品信息：支持指定大类或自动识别拉片拆解，生成法证报告与变量槽骨架。
 * 3. 02 · 爆款框架：一级大类 × 二级驱动 × 场景标签联动筛选、详情查看、编辑与转存。
 * 4. 03 · 母题与素材库：拆分为「母题模具(motif) / 细节零件(detail) / 完整种子(seed)」，支持一料拆母题+细节、母题挂载关联及按大类切换 5 维字段语义。
 * 5. 04 · 融合改编工坊：框架 × 母题 × 细节多角色组装，支持输出 AI 漫剧分镜、纯对白故事剧本或口播干货逐字稿。
 */

(function () {
    const ASSET_KIND_LABELS = {
        motif: "母题模具",
        detail: "细节零件",
        seed: "完整种子",
    };

    const MATERIAL_TYPE_LABELS = {
        story_seed: "完整种子",
        full_story: "完整内容",
        snippet: "细节片段",
        story_prototype: "完整故事",
        character_setup: "片段·主体",
        prop_symbol: "片段·物件/数据",
        conflict_beat: "片段·冲突",
        golden_line: "片段·金句",
    };

    const DEFAULT_ELEMENT_META = [
        { key: "characters", label: "👤 人物关系", placeholder: "每行一条" },
        { key: "settings", label: "🌆 场景氛围", placeholder: "每行一条" },
        { key: "props", label: "🔑 3秒可视物件", placeholder: "每行一条" },
        { key: "conflicts", label: "⚡ 冲突与时间差", placeholder: "每行一条" },
        { key: "quotes", label: "💬 原声金句", placeholder: "每行一条" },
    ];

    const ROLE_ORDER = ["auto_blend", "motif_engine", "main_story", "characters", "props", "conflicts", "quotes"];
    const DEFAULT_ROLE_LABELS = {
        auto_blend: "自由混融（全部要素）",
        motif_engine: "核心母题模具（借冲突引擎换壳）",
        main_story: "主底本（核心脉络）",
        characters: "只取主体/人物",
        props: "只取物件/硬数据",
        conflicts: "只取冲突/隐藏机制",
        quotes: "只取金句/神类比",
    };

    const state = {
        initialized: false,
        activeSubTab: "works", // works | frameworks | materials | fusion
        domains: [], // enabled domains
        allDomains: [], // including disabled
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
        selectedFwDomain: "all",
        selectedFwDrive: "all",
        selectedFwTag: "all",
        fwSort: "win_rate",
        fwOnlyPending: false,
        fwSearch: "",
        activeFrameworkId: null,
        activeFrameworkVariants: [],
        selectedMatDomain: "all",
        selectedMatDrive: "all",
        selectedMatKind: "all",
        selectedMatMotifId: 0,
        selectedMatOrigin: "all",
        selectedMatTag: "all",
        matSearch: "",
        activeMaterialId: null,
        activeMotifDetails: {},
        materialDetailEditing: false,
        selectedMaterialIds: new Set(),
        materialRoles: {},
        selectedFusionDomain: "all",
        selectedFusionMatKind: "all",
        activeFusion: null,
        scriptEditMode: false,
        editingFrameworkId: null,
        editingDomainId: null,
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

    function getDomainPack(domainId) {
        const id = String(domainId || "").trim().toLowerCase();
        return (
            state.domains.find((d) => d.id === id) ||
            state.allDomains.find((d) => d.id === id) ||
            state.domains[0] ||
            state.allDomains[0] ||
            null
        );
    }

    function getDomainName(domainId) {
        const pack = getDomainPack(domainId);
        return pack ? pack.name : (domainId || "故事剧情");
    }

    function getElementMeta(domainId) {
        const pack = getDomainPack(domainId);
        if (pack && Array.isArray(pack.element_schema) && pack.element_schema.length) {
            return pack.element_schema;
        }
        return DEFAULT_ELEMENT_META;
    }

    function getMotifSchema(domainId) {
        const pack = getDomainPack(domainId);
        const ms = (pack && pack.motif_schema) || {};
        return {
            side_a_label: ms.side_a_label || "起手状态",
            side_b_label: ms.side_b_label || "关键变化",
            engine_label: ms.engine_label || "情绪落点",
        };
    }

    function getRoleOptions(domainId) {
        const pack = getDomainPack(domainId);
        const labels = (pack && pack.role_labels) || {};
        return ROLE_ORDER.map((val) => ({
            value: val,
            label: labels[val] || DEFAULT_ROLE_LABELS[val] || val,
        }));
    }

    function _syncDriveSelect(selectId, domainId, emptyLabel = "不指定 / 自动") {
        const sel = document.getElementById(selectId);
        if (!sel) return;
        const cur = sel.value;
        const pack = getDomainPack(domainId);
        const tags = (pack && pack.drive_tags) || [];
        sel.innerHTML =
            `<option value="">${_esc(emptyLabel)}</option>` +
            tags.map((t) => `<option value="${_esc(t)}">${_esc(t)}</option>`).join("");
        if (cur && tags.includes(cur)) sel.value = cur;
    }

    function _syncManualFormKindUI() {
        const kind = document.getElementById("ss-mat-form-kind")?.value || "seed";
        const domId = document.getElementById("ss-mat-form-domain")?.value || "story";
        const motifWrap = document.getElementById("ss-mat-form-motif-wrap");
        const metaBox = document.getElementById("ss-mat-form-motif-meta");
        if (motifWrap) motifWrap.style.display = kind === "motif" ? "none" : "flex";
        if (metaBox) metaBox.style.display = kind === "motif" ? "block" : "none";

        const ms = getMotifSchema(domId);
        const lA = document.getElementById("ss-mat-form-side-a-label");
        const lB = document.getElementById("ss-mat-form-side-b-label");
        const lE = document.getElementById("ss-mat-form-engine-label");
        if (lA) lA.textContent = ms.side_a_label;
        if (lB) lB.textContent = ms.side_b_label;
        if (lE) lE.textContent = ms.engine_label;
    }

    function _syncMotifSelectOptions(selectId, domainId, excludeId = 0) {
        const sel = document.getElementById(selectId);
        if (!sel) return;
        const cur = sel.value;
        const motifs = state.materials.filter(
            (m) => m.asset_kind === "motif" && m.id !== Number(excludeId || 0) && (!domainId || domainId === "all" || m.domain === domainId)
        );
        sel.innerHTML =
            `<option value="0">独立素材（不挂载母题）</option>` +
            motifs.map((m) => `<option value="${m.id}">[母题] ${_esc(m.title)}</option>`).join("");
        if (cur && motifs.some((m) => String(m.id) === cur)) {
            sel.value = cur;
        }
    }

    function populateAllDomainSelects() {
        const doms = state.domains || [];
        const domOpts = doms.map((d) => `<option value="${_esc(d.id)}">${_esc(d.name)}</option>`).join("");

        const exSel = document.getElementById("ss-extract-domain");
        if (exSel) {
            const cur = exSel.value;
            exSel.innerHTML = `<option value="auto">自动识别大类</option>` + domOpts;
            if (cur === "auto" || doms.some((d) => d.id === cur)) exSel.value = cur;
        }

        const fusDom = document.getElementById("ss-fusion-domain-filter");
        if (fusDom) {
            const cur = fusDom.value || state.selectedFusionDomain || "all";
            fusDom.innerHTML = `<option value="all">全部大类（跨领域混搭）</option>` + domOpts;
            fusDom.value = cur === "all" || doms.some((d) => d.id === cur) ? cur : "all";
        }

        ["ss-mat-ai-domain", "ss-mat-form-domain", "ss-fw-edit-domain", "ss-scan-domain"].forEach((id) => {
            const sel = document.getElementById(id);
            if (!sel) return;
            const cur = sel.value;
            sel.innerHTML = domOpts || `<option value="story">故事剧情</option>`;
            if (cur && doms.some((d) => d.id === cur)) sel.value = cur;
            else if (doms.length) sel.value = doms[0].id;
        });

        _syncDriveSelect("ss-mat-form-drive", document.getElementById("ss-mat-form-domain")?.value, "自动 / 不指定");
        _syncDriveSelect("ss-fw-edit-drive", document.getElementById("ss-fw-edit-domain")?.value, "不指定");
        _syncMotifSelectOptions("ss-mat-form-motif", document.getElementById("ss-mat-form-domain")?.value);
        _syncManualFormKindUI();
    }

    async function loadDomains(includeDisabled = false) {
        try {
            const resp = await _api(`/api/story-studio/domains?include_disabled=${includeDisabled ? "true" : "false"}`);
            const list = resp.data || [];
            if (includeDisabled) {
                state.allDomains = list;
                state.domains = list.filter((d) => d.enabled);
            } else {
                state.domains = list;
                if (!state.allDomains.length) state.allDomains = list;
            }
            populateAllDomainSelects();
        } catch (e) {
            console.error("[StoryStudio] loadDomains error:", e);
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
        const matAiEng = document.getElementById("ss-mat-ai-engine");
        if (matAiEng) {
            matAiEng.addEventListener("change", () => syncModelSelect("ss-mat-ai-engine", "ss-mat-ai-model"));
        }
        const btnRefreshEng = document.getElementById("ss-btn-refresh-engines");
        if (btnRefreshEng) {
            btnRefreshEng.addEventListener("click", () => loadEngines(true));
        }

        // 手工新建框架、母本排序/待确认过滤、批量扫描对标归档母本 & 返回框架列表
        const btnManualFw = document.getElementById("ss-btn-new-manual-fw");
        if (btnManualFw) {
            btnManualFw.addEventListener("click", () => openFrameworkEditModal(null));
        }
        const btnToggleScan = document.getElementById("ss-btn-toggle-scan-masters");
        if (btnToggleScan) {
            btnToggleScan.addEventListener("click", () => {
                const panel = document.getElementById("ss-scan-masters-panel");
                if (panel) panel.style.display = panel.style.display === "none" ? "block" : "none";
            });
        }
        const btnStartScan = document.getElementById("ss-btn-start-scan-masters");
        if (btnStartScan) {
            btnStartScan.addEventListener("click", handleStartScanMasters);
        }
        const fwSortSel = document.getElementById("ss-fw-sort");
        if (fwSortSel) {
            fwSortSel.addEventListener("change", () => {
                state.fwSort = fwSortSel.value || "win_rate";
                loadFrameworks();
            });
        }
        const fwOnlyPend = document.getElementById("ss-fw-only-pending");
        if (fwOnlyPend) {
            fwOnlyPend.addEventListener("change", () => {
                state.fwOnlyPending = Boolean(fwOnlyPend.checked);
                loadFrameworks();
            });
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

        // 素材搜索防抖与筛选联动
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

        const matOriginSel = document.getElementById("ss-mat-origin-select");
        if (matOriginSel) {
            matOriginSel.addEventListener("change", () => {
                state.selectedMatOrigin = matOriginSel.value || "all";
                loadMaterials();
            });
        }

        document.querySelectorAll("[data-ss-mat-kind]").forEach((btn) => {
            btn.addEventListener("click", () => {
                document.querySelectorAll("[data-ss-mat-kind]").forEach((b) => b.classList.remove("active"));
                btn.classList.add("active");
                state.selectedMatKind = btn.getAttribute("data-ss-mat-kind") || "all";
                loadMaterials();
            });
        });

        // 大类下拉联动二级驱动与母题选项
        document.getElementById("ss-mat-form-domain")?.addEventListener("change", (e) => {
            _syncDriveSelect("ss-mat-form-drive", e.target.value, "自动 / 不指定");
            _syncMotifSelectOptions("ss-mat-form-motif", e.target.value);
            _syncManualFormKindUI();
        });
        document.getElementById("ss-mat-form-kind")?.addEventListener("change", _syncManualFormKindUI);
        document.getElementById("ss-fw-edit-domain")?.addEventListener("change", (e) => {
            _syncDriveSelect("ss-fw-edit-drive", e.target.value, "不指定");
        });
        document.getElementById("ss-fusion-domain-filter")?.addEventListener("change", (e) => {
            state.selectedFusionDomain = e.target.value || "all";
            renderFusionConfigPanel();
        });
        document.querySelectorAll("[data-fus-kind]").forEach((btn) => {
            btn.addEventListener("click", () => {
                document.querySelectorAll("[data-fus-kind]").forEach((b) => b.classList.remove("active"));
                btn.classList.add("active");
                state.selectedFusionMatKind = btn.getAttribute("data-fus-kind") || "all";
                renderFusionConfigPanel();
            });
        });

        // 分类插件管理器弹窗
        document.getElementById("ss-btn-open-domain-manager")?.addEventListener("click", openDomainManagerModal);
        document.getElementById("ss-domain-modal-close")?.addEventListener("click", closeDomainManagerModal);
        document.getElementById("ss-btn-new-domain")?.addEventListener("click", () => selectDomainInManager(null));
        document.getElementById("ss-btn-reset-domains")?.addEventListener("click", handleResetBuiltinDomains);
        document.getElementById("ss-btn-del-domain")?.addEventListener("click", handleDeleteCustomDomain);
        document.getElementById("ss-domain-mgr-form")?.addEventListener("submit", handleSaveDomainPlugin);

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
        document.getElementById("ss-btn-motif-rules")?.addEventListener("click", () => openMotifRulesModal());
        document.getElementById("ss-mr-btn-close")?.addEventListener("click", closeMotifRulesModal);
        document.getElementById("ss-mr-btn-cancel")?.addEventListener("click", closeMotifRulesModal);
        document.getElementById("ss-mr-btn-add")?.addEventListener("click", () => appendMotifRuleCriterionRow("", true));
        document.getElementById("ss-mr-btn-save")?.addEventListener("click", handleSaveMotifRules);
        document.getElementById("ss-mr-btn-reset")?.addEventListener("click", handleResetMotifRules);
        const mrBackdrop = document.getElementById("ss-motif-rules-modal");
        if (mrBackdrop) {
            mrBackdrop.addEventListener("click", (e) => {
                if (e.target === mrBackdrop) closeMotifRulesModal();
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

        const btnBatchDelMats = document.getElementById("ss-btn-batch-delete-mats");
        if (btnBatchDelMats) {
            btnBatchDelMats.addEventListener("click", handleBatchDeleteMaterials);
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
            Promise.all([loadMaterials(), loadFrameworks(false), loadAccounts()]);
        } else if (state.activeSubTab === "fusion") {
            Promise.all([loadFrameworks(false), loadMaterials(false), loadFusions(), loadAccounts()]).then(() => {
                renderFusionConfigPanel();
                renderFusionWorkspace();
            });
        }
    }

    async function initOrRefresh() {
        bindEventsOnce();
        await loadDomains(true);
        await Promise.all([
            loadSummary(),
            loadEngines(false),
            loadBenchmarkWorks(),
            loadFrameworks(),
            loadMaterials(),
            loadFusions(),
            loadAccounts(),
        ]);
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
            if (Array.isArray(d.domains) && d.domains.length) {
                state.domains = d.domains;
                populateAllDomainSelects();
            }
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
        const domEl = document.getElementById("ss-extract-domain");
        const engEl = document.getElementById("ss-extract-engine");
        const modEl = document.getElementById("ss-extract-model");
        const autoSplitEl = document.getElementById("ss-extract-auto-split");
        const statusBox = document.getElementById("ss-extract-progress");
        const resultBox = document.getElementById("ss-extract-preview");
        const domain = (domEl && domEl.value) || "auto";
        const engine = (engEl && engEl.value) || "auto";
        const model = (modEl && modEl.value) || "";
        const auto_split_materials = autoSplitEl ? Boolean(autoSplitEl.checked) : true;

        const allBtns = document.querySelectorAll(".ss-btn-extract-note");
        allBtns.forEach((b) => (b.disabled = true));
        if (btnEl) btnEl.textContent = "拉片拆解中...";

        if (statusBox) {
            statusBox.style.display = "block";
            statusBox.innerHTML = `<div class="ss-progress-line">正在提交对标作品拉片任务（大类：${_esc(domain === "auto" ? "自动识别" : getDomainName(domain))} · 引擎：${_esc(engine)}${model ? " / " + _esc(model) : ""}）...</div>`;
        }
        if (resultBox) resultBox.style.display = "none";

        try {
            const startResp = await _api("/api/story-studio/extract-note", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ note_id: noteId, domain, engine, model, auto_save: true, auto_split_materials }),
            });

            const job = await _pollJob(startResp.job_id, (j) => {
                if (statusBox) {
                    const sheets = j.sheets || [];
                    const sheetsPreview = sheets.length
                        ? `<div class="ss-sheet-grid" style="margin-top:0.65rem;">${sheets
                            .map(
                                (s) => `<figure class="ss-sheet-card" data-zoom-src="${_esc(s.web_url || "")}">
                                      <img src="${_esc(s.web_url || "")}" alt="${_esc(s.filename || "")}">
                                      <figcaption>${s.start_sec !== null && s.start_sec !== undefined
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
            await Promise.all([loadSummary(), loadBenchmarkWorks(), loadFrameworks(false), loadMaterials(false)]);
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
        const savedMotif = resData.saved_motif || null;
        const savedDetailsCnt = Number(resData.saved_details_count || 0);

        const fwDetailBtn = savedFw
            ? `<button type="button" id="ss-preview-goto-fw" class="btn-primary" style="width:auto; padding:0.24rem 0.7rem; font-size:0.78rem; margin-left:0.65rem;">查看完整框架详情 →</button>`
            : "";
        const motifBtn = savedMotif
            ? `<button type="button" id="ss-preview-goto-motif" class="btn-text" style="border:1px solid var(--ink-primary); padding:0.24rem 0.65rem; font-size:0.78rem; margin-left:0.45rem;">查看拆出的母题+细节 (${savedDetailsCnt}) →</button>`
            : "";
        const forensicBtn = savedFw && savedFw.forensic_data && Object.keys(savedFw.forensic_data).length
            ? `<button type="button" id="ss-preview-open-forensic" class="btn-text" style="border:1px solid var(--accent-primary); color:var(--accent-primary); padding:0.24rem 0.65rem; font-size:0.78rem; margin-left:0.45rem;">🔍 查看拉片报告</button>`
            : "";
        const closeBtn = `<button type="button" id="ss-preview-close" class="btn-text" style="margin-left:auto; padding:0.2rem 0.5rem; font-size:0.76rem; color:var(--ink-secondary);">× 收起</button>`;
        const motifTip = savedMotif
            ? ` · 同步拆出母题《${_esc(savedMotif.title)}》及 ${savedDetailsCnt} 条画面细节`
            : "";

        box.style.display = "block";
        box.innerHTML = `
            <div class="ss-preview-banner" style="display:flex; flex-wrap:wrap; align-items:center; gap:0.35rem; margin-bottom:0;">
                <span>✅ 拉片拆解完成，已入库至「02 · 爆款框架」：<strong>${_esc(ex.title || "未命名框架")}</strong>${motifTip}</span>
                ${fwDetailBtn}${motifBtn}${forensicBtn}${closeBtn}
            </div>
        `;

        const btnGoto = document.getElementById("ss-preview-goto-fw");
        if (btnGoto && savedFw) {
            btnGoto.addEventListener("click", () => jumpToFrameworkDetail(savedFw.id));
        }

        const btnGotoMotif = document.getElementById("ss-preview-goto-motif");
        if (btnGotoMotif && savedMotif) {
            btnGotoMotif.addEventListener("click", () => jumpToMaterialDetail(savedMotif.id));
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
        if (state.selectedFwDomain && state.selectedFwDomain !== "all") {
            params.set("domain", state.selectedFwDomain);
        }
        if (state.selectedFwDrive && state.selectedFwDrive !== "all") {
            params.set("drive_tag", state.selectedFwDrive);
        }
        if (state.selectedFwTag && state.selectedFwTag !== "all") {
            params.set("tag", state.selectedFwTag);
        }
        if (state.fwSearch.trim()) {
            params.set("q", state.fwSearch.trim());
        }
        if (state.fwSort) {
            params.set("sort", state.fwSort);
        }
        if (state.fwOnlyPending) {
            params.set("only_pending", "true");
        }
        try {
            const qs = params.toString() ? `?${params.toString()}` : "";
            state.frameworks = await _api(`/api/story-studio/frameworks${qs}`);
            if (renderNow) {
                renderFrameworkTaxonomyFilters();
                renderFrameworkTagFilters();
                renderFrameworksGrid();
                if (state.activeFrameworkId) {
                    const active = state.frameworks.find((x) => x.id === state.activeFrameworkId);
                    if (active) {
                        openFrameworkDetail(active.id);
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

    function renderFrameworkTaxonomyFilters() {
        const domWrap = document.getElementById("ss-fw-domain-filters");
        const driveRow = document.getElementById("ss-fw-drive-row");
        const driveLabelEl = document.getElementById("ss-fw-drive-label");
        const driveWrap = document.getElementById("ss-fw-drive-filters");

        if (domWrap) {
            const doms = state.domains || [];
            let html = `<button type="button" class="filter-tag ${state.selectedFwDomain === "all" ? "active" : ""}" data-fw-domain="all">全部大类</button>`;
            doms.forEach((d) => {
                const active = state.selectedFwDomain === d.id ? "active" : "";
                html += `<button type="button" class="filter-tag ${active}" data-fw-domain="${_esc(d.id)}">${_esc(d.name)}</button>`;
            });
            domWrap.innerHTML = html;
            domWrap.querySelectorAll("[data-fw-domain]").forEach((btn) => {
                btn.addEventListener("click", () => {
                    state.selectedFwDomain = btn.getAttribute("data-fw-domain") || "all";
                    state.selectedFwDrive = "all";
                    loadFrameworks();
                });
            });
        }

        if (driveRow && driveWrap) {
            if (state.selectedFwDomain === "all") {
                driveRow.style.display = "none";
                driveWrap.innerHTML = "";
            } else {
                const pack = getDomainPack(state.selectedFwDomain);
                const tags = (pack && pack.drive_tags) || [];
                if (driveLabelEl) driveLabelEl.textContent = (pack && pack.drive_label) || "二级驱动";
                driveRow.style.display = tags.length ? "flex" : "none";
                let html = `<button type="button" class="filter-tag ${state.selectedFwDrive === "all" ? "active" : ""}" data-fw-drive="all">全部</button>`;
                tags.forEach((t) => {
                    const active = state.selectedFwDrive === t ? "active" : "";
                    html += `<button type="button" class="filter-tag ${active}" data-fw-drive="${_esc(t)}">${_esc(t)}</button>`;
                });
                driveWrap.innerHTML = html;
                driveWrap.querySelectorAll("[data-fw-drive]").forEach((btn) => {
                    btn.addEventListener("click", () => {
                        state.selectedFwDrive = btn.getAttribute("data-fw-drive") || "all";
                        loadFrameworks();
                    });
                });
            }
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
                const domBadge = `<span class="ss-domain-pill">${_esc(getDomainName(fw.domain))}</span>`;
                const driveBadge = fw.drive_tag ? `<span class="ss-drive-pill">${_esc(fw.drive_tag)}</span>` : "";
                const tagsHtml = (fw.use_case_tags || [])
                    .map((t) => `<span class="ss-tag-pill">${_esc(t)}</span>`)
                    .join("");
                const slotCount = (fw.slots || []).length;
                const hasForensic = Boolean(fw.has_forensic || (fw.forensic_data && Object.keys(fw.forensic_data).length > 0));
                const forensicTag = hasForensic ? `<span class="ss-tx-pill is-ok">含拉片报告</span>` : "";
                const hookObj = fw.hook_3s || {};
                const ipObj = fw.ip_memes || {};
                const hookBadge = hookObj.hook_type ? `<span class="ss-tag-pill">⚡ ${_esc(hookObj.hook_type)}</span>` : "";
                const ipPills = [...(ipObj.ips || []), ...(ipObj.memes || [])]
                    .slice(0, 2)
                    .map((x) => `<span class="ss-tag-pill">🎭 ${_esc(x)}</span>`)
                    .join("");
                const st = fw.stats || {};
                const acctCnt = Number(st.account_count || 0);
                const varCnt = Number(st.variant_count || 0);
                const pendCnt = Number(st.pending_count || 0);
                const winRate = Number(st.win_rate || 0);
                const winCnt = Number(st.win_count || 0);
                const avgMult = Number(st.avg_viral_multiple || 0);
                const winStrip = `
                    <div class="ss-fw-win-strip">
                        <span><strong>${acctCnt}</strong> 个账号拍过</span>
                        <span>·</span>
                        <span>胜率 <strong>${winRate}%</strong> (${winCnt}/${varCnt} ≥1.5x)</span>
                        <span>·</span>
                        <span>均倍 <strong>${avgMult.toFixed(1)}x</strong></span>
                        ${pendCnt > 0 ? `<span class="ss-var-badge is-pending">待核 ${pendCnt}</span>` : ""}
                    </div>
                `;

                return `
                    <article class="ss-fw-summary-card" data-fw-card-id="${fw.id}">
                        <div class="ss-fw-summary-top">
                            <span><strong class="ss-fw-id">#FW-${fw.id}</strong> · ${slotCount} 槽位 · 已复用 ${fw.usage_count || 0} 次</span>
                            ${forensicTag}
                        </div>
                        ${winStrip}
                        <h3 class="ss-fw-summary-title">${_esc(fw.title)}</h3>
                        <div class="ss-tag-row" style="margin-bottom:0.2rem;">${domBadge}${driveBadge}${hookBadge}${ipPills}${tagsHtml}</div>
                        ${fw.core_engine
                        ? `<div class="ss-fw-summary-engine">${_esc(fw.core_engine)}</div>`
                        : ""
                    }
                        ${fw.emotion_arc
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

    async function openFrameworkDetail(fwId) {
        const fwLocal = state.frameworks.find((x) => x.id === fwId);
        if (!fwLocal) {
            _toast(`未找到框架 #FW-${fwId}`, "error");
            return;
        }
        state.activeFrameworkId = fwId;
        state.activeFrameworkVariants = [];
        const gridView = document.getElementById("ss-fw-grid-view");
        const detailView = document.getElementById("ss-fw-detail-view");
        if (gridView) gridView.style.display = "none";
        if (detailView) detailView.style.display = "block";
        renderFrameworkDetail(fwLocal);

        try {
            const resp = await _api(`/api/story-studio/frameworks/${fwId}`);
            if (state.activeFrameworkId === fwId && resp?.data) {
                state.activeFrameworkVariants = Array.isArray(resp.data.variants) ? resp.data.variants : [];
                renderFrameworkDetail(resp.data);
            }
        } catch (err) {
            console.warn("[StoryStudio] fetch framework detail variants failed:", err);
        }
    }

    async function handleStartScanMasters() {
        const btn = document.getElementById("ss-btn-start-scan-masters");
        const progBox = document.getElementById("ss-scan-progress-box");
        const progTxt = document.getElementById("ss-scan-progress-text");
        const domain = document.getElementById("ss-scan-domain")?.value || "story";
        const days = Number(document.getElementById("ss-scan-days")?.value || 30);
        const minMult = Number(document.getElementById("ss-scan-min-mult")?.value || 1.2);
        const limit = Number(document.getElementById("ss-scan-limit")?.value || 20);
        const engine = document.getElementById("ss-extract-engine")?.value || "auto";
        const model = document.getElementById("ss-extract-model")?.value || "";

        if (btn) btn.disabled = true;
        if (progBox) progBox.style.display = "block";
        if (progTxt) progTxt.textContent = "正在派发纯文本批量扫描任务...";
        try {
            const resp = await _api("/api/story-studio/frameworks/scan-notes", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    domain,
                    days,
                    min_viral_multiple: minMult,
                    limit,
                    engine,
                    model,
                }),
            });
            const jobId = resp.job_id;
            const poll = async () => {
                try {
                    const st = await _api(`/api/story-studio/jobs/${jobId}`);
                    const j = st.data || {};
                    if (progTxt) progTxt.textContent = `${j.step || "扫描中..."} (${j.progress || 0}%)`;
                    if (j.status === "success") {
                        const r = j.result || {};
                        _toast(
                            `扫描完成（${r.scanned || 0} 条）：新建母本 ${r.created_masters || 0} / 高置信归并 ${r.merged_confirmed || 0} / 疑似待核 ${r.attached_pending || 0}`,
                            "success"
                        );
                        if (btn) btn.disabled = false;
                        await loadFrameworks();
                        return;
                    }
                    if (j.status === "failed") {
                        _toast(`批量扫描失败: ${j.error || j.step}`, "error");
                        if (btn) btn.disabled = false;
                        return;
                    }
                    setTimeout(poll, 1800);
                } catch (err) {
                    if (btn) btn.disabled = false;
                    if (progTxt) progTxt.textContent = `进度轮询失败: ${err.message}`;
                }
            };
            setTimeout(poll, 1500);
        } catch (err) {
            _toast(`启动扫描失败: ${err.message}`, "error");
            if (btn) btn.disabled = false;
        }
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
                                <figcaption>${s.start_sec !== null && s.start_sec !== undefined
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

        const mergeTargets = (state.frameworks || []).filter((x) => x.id !== fw.id);
        const mergeCtrlHtml = mergeTargets.length
            ? `<div class="ss-merge-bar" id="ss-merge-bar-${fw.id}" style="display:none;">
                <span>把当前母本合并进：</span>
                <select id="ss-merge-target-${fw.id}">
                    ${mergeTargets.map((t) => `<option value="${t.id}">#FW-${t.id} · ${_esc(t.title)}</option>`).join("")}
                </select>
                <button type="button" class="btn-primary ss-btn-confirm-merge" data-fw-id="${fw.id}" style="width:auto; padding:0.24rem 0.65rem; font-size:0.76rem;">确认合并</button>
            </div>`
            : "";

        const st = fw.stats || {};
        const variantsList = Array.isArray(fw.variants) ? fw.variants : (state.activeFrameworkVariants || []);
        const variantsTableHtml = `
            <div class="ss-variants-section">
                <div class="ss-variants-head">
                    <div>
                        <span class="k-label" style="margin-bottom:0.15rem;">同款脚本 · 各账号二创改法对照表</span>
                        <div class="ss-fw-win-strip" style="margin-top:0;">
                            <span>已确认 <strong>${Number(st.account_count || 0)}</strong> 个不同账号拍过 (${Number(st.variant_count || 0)} 条作品)</span>
                            <span>·</span>
                            <span>胜率 <strong>${Number(st.win_rate || 0)}%</strong> (${Number(st.win_count || 0)}/${Number(st.variant_count || 0)} 达到 ≥1.5x)</span>
                            <span>·</span>
                            <span>均倍 <strong>${Number(st.avg_viral_multiple || 0).toFixed(2)}x</strong></span>
                            ${Number(st.pending_count || 0) > 0 ? `<span class="ss-var-badge is-pending">待确认 ${st.pending_count} 条</span>` : ""}
                        </div>
                    </div>
                </div>
                ${variantsList.length
                ? `<div class="table-container ss-slots-table-wrap">
                            <table class="ss-variants-table">
                                <thead>
                                    <tr>
                                        <th>账号 &amp; 作品</th>
                                        <th>点赞 / 倍数</th>
                                        <th>二创改法（换了啥角色 / IP / 钩子）</th>
                                        <th>状态</th>
                                        <th>操作</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    ${variantsList
                    .map((v) => {
                        const isWin = Number(v.viral_multiple || 0) >= 1.5;
                        const isPending = v.match_status === "pending";
                        const modeTxt = v.source_mode === "forensic" ? "已拉片" : v.source_mode === "text_scan" ? "文本归档" : "手动";
                        return `
                                                <tr data-variant-id="${v.id}">
                                                    <td>
                                                        <div class="ss-var-blogger">${_esc(v.blogger_name)}</div>
                                                        <div class="ss-var-title">${v.source_url ? `<a href="${_esc(v.source_url)}" target="_blank">${_esc(v.note_title)} ↗</a>` : _esc(v.note_title)}</div>
                                                    </td>
                                                    <td style="white-space:nowrap; font-family:var(--font-mono);">
                                                        <div>${Number(v.likes || 0).toLocaleString()}</div>
                                                        <div class="${isWin ? "ss-var-win-mult" : "ss-var-norm-mult"}">${Number(v.viral_multiple || 0).toFixed(2)}x ${isWin ? "🏆" : ""}</div>
                                                    </td>
                                                    <td>
                                                        <div class="ss-var-diff">${_esc(v.adaptation_diff || "—")}</div>
                                                        ${v.hook_3s_summary ? `<div class="ss-var-sub">⚡ ${_esc(v.hook_3s_summary)}</div>` : ""}
                                                        ${v.ip_used ? `<div class="ss-var-sub">🎭 ${_esc(v.ip_used)}</div>` : ""}
                                                    </td>
                                                    <td style="white-space:nowrap;">
                                                        <span class="ss-var-badge ${isPending ? "is-pending" : "is-ok"}">${isPending ? `待核 · ${v.match_confidence}%` : `已确认 · ${modeTxt}`}</span>
                                                    </td>
                                                    <td style="white-space:nowrap;">
                                                        <div class="ss-var-ops">
                                                            ${isPending ? `<button type="button" class="btn-primary ss-btn-var-act" data-var-id="${v.id}" data-var-act="confirm" style="width:auto; padding:0.18rem 0.48rem; font-size:0.72rem;">✓ 确认同本</button>` : ""}
                                                            ${isPending ? `<button type="button" class="btn-text ss-btn-var-act" data-var-id="${v.id}" data-var-act="split_new" style="border:1px solid var(--border-primary); padding:0.18rem 0.48rem; font-size:0.72rem;">✕ 拆成新母本</button>` : ""}
                                                            ${v.note_id && !v.has_forensic ? `<button type="button" class="btn-text ss-btn-var-extract" data-note-id="${_esc(v.note_id)}" style="border:1px solid var(--accent-primary); color:var(--accent-primary); padding:0.18rem 0.48rem; font-size:0.72rem;">🎬 去拉片</button>` : ""}
                                                            <button type="button" class="btn-text ss-btn-var-act" data-var-id="${v.id}" data-var-act="remove" style="border:1px solid var(--border-primary); padding:0.18rem 0.42rem; font-size:0.72rem;">移出</button>
                                                        </div>
                                                    </td>
                                                </tr>
                                            `;
                    })
                    .join("")}
                                </tbody>
                            </table>
                        </div>`
                : `<div class="ss-empty-hint">暂无变体记录。点击顶部「⚡ 批量扫描对标归档母本」即可自动汇总多账号同款改法。</div>`
            }
            </div>
        `;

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
                        ${mergeTargets.length ? `<button type="button" class="btn-text ss-btn-toggle-merge" data-fw-id="${fw.id}">⇄ 合并母本</button>` : ""}
                        <button type="button" class="btn-text ss-btn-fw-to-seed" data-fw-id="${fw.id}" title="把原片案例转为故事种子（不消耗Token）">🌱 转存为种子</button>
                        <button type="button" class="btn-text ss-btn-edit-fw" data-fw-id="${fw.id}">编辑</button>
                        <button type="button" class="btn-text ss-btn-del-fw" data-fw-id="${fw.id}">删除</button>
                    </div>
                </div>
                ${mergeCtrlHtml}

                <div class="ss-tag-row">
                    <span class="ss-domain-pill">${_esc(getDomainName(fw.domain))}</span>
                    ${fw.drive_tag ? `<span class="ss-drive-pill">${_esc(fw.drive_tag)}</span>` : ""}
                    ${tagsHtml}
                </div>

                ${fw.core_engine ? `<div class="ss-engine-line"><strong>核心情节套路：</strong>${_esc(fw.core_engine)}</div>` : ""}
                ${fw.emotion_arc ? `<div class="ss-arc-line"><strong>情绪节奏曲线（管心跳起伏，非母题）：</strong>${_esc(fw.emotion_arc)}</div>` : ""}
                ${(() => {
                const hk = fw.hook_3s || {};
                const ipm = fw.ip_memes || {};
                const hasHook = Boolean(hk.hook_type || hk.conflict_or_curiosity || hk.visual_hook || hk.opening_line);
                const ips = Array.isArray(ipm.ips) ? ipm.ips : [];
                const memes = Array.isArray(ipm.memes) ? ipm.memes : [];
                return `
                        <div class="ss-struct-grid">
                            <div class="ss-struct-box">
                                <div class="ss-struct-head">
                                    <span>⚡ 前 3 秒钩子</span>
                                    ${hk.hook_type ? `<span class="ss-drive-pill">${_esc(hk.hook_type)}</span>` : ""}
                                </div>
                                ${hasHook
                        ? `
                                    ${hk.conflict_or_curiosity ? `<div class="ss-struct-line"><strong>冲突/猎奇点：</strong>${_esc(hk.conflict_or_curiosity)}</div>` : ""}
                                    ${hk.visual_hook ? `<div class="ss-struct-line"><strong>画面抓手：</strong>${_esc(hk.visual_hook)}</div>` : ""}
                                    ${hk.opening_line ? `<div class="ss-struct-line"><strong>开头原话：</strong>${_esc(hk.opening_line)}</div>` : ""}
                                `
                        : `<div class="ss-struct-empty">暂未单独拆出前 3 秒钩子（新拉片将自动提取）</div>`
                    }
                            </div>
                            <div class="ss-struct-box">
                                <div class="ss-struct-head">
                                    <span>🎭 用到的 IP / 梗</span>
                                </div>
                                ${ips.length || memes.length || ipm.adaptation_way
                        ? `
                                    ${ips.length ? `<div class="ss-ip-row">${ips.map((x) => `<span class="ss-ip-pill">IP · ${_esc(x)}</span>`).join("")}</div>` : ""}
                                    ${memes.length ? `<div class="ss-ip-row">${memes.map((x) => `<span class="ss-ip-pill is-meme">梗 · ${_esc(x)}</span>`).join("")}</div>` : ""}
                                    ${ipm.adaptation_way ? `<div class="ss-struct-line"><strong>借壳/改法：</strong>${_esc(ipm.adaptation_way)}</div>` : ""}
                                `
                        : `<div class="ss-struct-empty">纯原创剧情，未借壳外部 IP / 热梗</div>`
                    }
                            </div>
                        </div>
                    `;
            })()}

                ${renderSlotsTableHtml(fw.slots, false)}
                ${variantsTableHtml}
                ${variantsHtml}
                ${sheetsHtml}
            </article>
        `;

        container.querySelector(".ss-btn-use-fw")?.addEventListener("click", () => useFrameworkInFusion(fw.id));
        container.querySelector(".ss-btn-view-forensic")?.addEventListener("click", () => openForensicModal(fw));
        container.querySelector(".ss-btn-toggle-merge")?.addEventListener("click", () => {
            const bar = document.getElementById(`ss-merge-bar-${fw.id}`);
            if (bar) bar.style.display = bar.style.display === "none" ? "flex" : "none";
        });
        container.querySelector(".ss-btn-confirm-merge")?.addEventListener("click", async () => {
            const targetId = Number(document.getElementById(`ss-merge-target-${fw.id}`)?.value || 0);
            if (!targetId) return;
            if (!confirm(`确定把当前母本 #FW-${fw.id} 合并进 #FW-${targetId} 吗？所有账号变体与缺失拉片分镜都会一并迁移。`)) return;
            try {
                await _api("/api/story-studio/frameworks/merge", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ source_fw_id: fw.id, target_fw_id: targetId }),
                });
                _toast(`已合并到母本 #FW-${targetId}`, "success");
                state.activeFrameworkId = targetId;
                await loadFrameworks();
            } catch (err) {
                _toast(`合并失败: ${err.message}`, "error");
            }
        });
        container.querySelectorAll(".ss-btn-var-act").forEach((b) => {
            b.addEventListener("click", async () => {
                const vid = Number(b.getAttribute("data-var-id"));
                const act = b.getAttribute("data-var-act");
                if (act === "remove" && !confirm("确定将该变体从当前母本移出吗？")) return;
                b.disabled = true;
                try {
                    const resp = await _api(`/api/story-studio/framework-variants/${vid}`, {
                        method: "PATCH",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ action: act }),
                    });
                    const d = resp.data || {};
                    if (act === "confirm") _toast("已确认为同一母本变体", "success");
                    else if (act === "split_new") _toast(`已拆出为独立新母本 #FW-${d.new_framework_id || ""}`, "success");
                    else _toast("已移出该变体", "info");
                    await loadFrameworks();
                } catch (err) {
                    _toast(`操作失败: ${err.message}`, "error");
                    b.disabled = false;
                }
            });
        });
        container.querySelectorAll(".ss-btn-var-extract").forEach((b) => {
            b.addEventListener("click", () => {
                const nid = b.getAttribute("data-note-id");
                if (nid) handleExtractBenchmarkNote(nid, b);
            });
        });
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
                        ${Object.keys(audience).length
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
                        ${(narrative["视频结构"] || []).length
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
                        ${shotsOpt.length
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
                        ${globalSug.length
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
                        ${nodes.length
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
                    ${tl.length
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
                                              ${dialogues.length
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
                ${nodes.length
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
                        ${nodes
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
                        ${edges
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
        const domSel = document.getElementById("ss-fw-edit-domain");
        const driveSel = document.getElementById("ss-fw-edit-drive");
        const domVal = (fw && fw.domain) || (state.domains[0] && state.domains[0].id) || "story";
        if (domSel) domSel.value = domVal;
        _syncDriveSelect("ss-fw-edit-drive", domVal, "不指定");
        if (driveSel && fw && fw.drive_tag) driveSel.value = fw.drive_tag;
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
        const domain = document.getElementById("ss-fw-edit-domain")?.value || "story";
        const drive_tag = document.getElementById("ss-fw-edit-drive")?.value || "";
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
            domain,
            drive_tag,
            use_case_tags,
            core_engine,
            emotion_arc,
            hook_3s: existing ? existing.hook_3s || null : null,
            ip_memes: existing ? existing.ip_memes || null : null,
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
    // 03 · 母题与素材库（母题模具 / 细节零件 / 完整种子 + 动态 5 维要素）
    // ----------------------------------------------------------

    function addMaterialToRecipe(matId, role = "") {
        const id = Number(matId);
        if (!id) return;
        state.selectedMaterialIds.add(id);
        if (!state.materialRoles[id]) {
            const mat = state.materials.find((x) => Number(x.id) === id);
            const fallbackRole = mat && mat.asset_kind === "motif" ? "motif_engine" : "auto_blend";
            state.materialRoles[id] = role || fallbackRole;
        }
    }

    function removeMaterialFromRecipe(matId) {
        const id = Number(matId);
        state.selectedMaterialIds.delete(id);
        delete state.materialRoles[id];
    }

    function _formatMatSourceShort(rawSource) {
        return String(rawSource || "手工录入")
            .replace(/\s*\|\s*https?:\/\/\S+/gi, "")
            .replace(/\s*·\s*(母题拆解|细节拆解)\s*$/g, "")
            .trim() || "手工录入";
    }

    function _renderMatSourceHtml(mat, compact = false) {
        const label = _esc(_formatMatSourceShort(mat?.source_info));
        const srcUrl = String(mat?.source_url || "").trim();
        const linkLabel = _esc(mat?.source_link_label || "原文 ↗");
        const fwId = Number(mat?.source_framework_id || 0);
        const parts = [`<span>${label}</span>`];
        if (srcUrl) {
            parts.push(
                `<a href="${_esc(srcUrl)}" target="_blank" rel="noopener noreferrer" class="ss-source-jump-link" onclick="event.stopPropagation()" style="margin-left:${compact ? "0.3rem" : "0.45rem"};color:var(--accent-primary);text-decoration:underline;font-weight:600;white-space:nowrap;">${linkLabel}</a>`
            );
        }
        if (fwId > 0) {
            parts.push(
                `<button type="button" class="btn-text ss-btn-jump-fw-inline" data-jump-fw-id="${fwId}" onclick="event.stopPropagation()" style="margin-left:${compact ? "0.3rem" : "0.4rem"};padding:0;font-size:${compact ? "0.74rem" : "0.8rem"};color:var(--accent-primary);white-space:nowrap;">${compact ? `#FW-${fwId}` : `🎬 拉片报告 #FW-${fwId}`}</button>`
            );
        }
        return parts.join("");
    }

    function _formatMatTimeShort(rawTs) {
        const s = String(rawTs || "").trim();
        if (!s) return "—";
        const m = s.match(/(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})/);
        if (m) return `${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
        return s.slice(0, 16);
    }

    function renderMaterialTaxonomyFilters() {
        const domWrap = document.getElementById("ss-mat-domain-filters");
        const driveRow = document.getElementById("ss-mat-drive-row");
        const driveLabelEl = document.getElementById("ss-mat-drive-label");
        const driveWrap = document.getElementById("ss-mat-drive-filters");
        const motifPill = document.getElementById("ss-mat-motif-filter-pill");

        if (domWrap) {
            const doms = state.domains || [];
            let html = `<button type="button" class="filter-tag ${state.selectedMatDomain === "all" ? "active" : ""}" data-mat-domain="all">全部大类</button>`;
            doms.forEach((d) => {
                const active = state.selectedMatDomain === d.id ? "active" : "";
                html += `<button type="button" class="filter-tag ${active}" data-mat-domain="${_esc(d.id)}">${_esc(d.name)}</button>`;
            });
            domWrap.innerHTML = html;
            domWrap.querySelectorAll("[data-mat-domain]").forEach((btn) => {
                btn.addEventListener("click", () => {
                    state.selectedMatDomain = btn.getAttribute("data-mat-domain") || "all";
                    state.selectedMatDrive = "all";
                    loadMaterials();
                });
            });
        }

        if (driveRow && driveWrap) {
            if (state.selectedMatDomain === "all") {
                driveRow.style.display = "none";
                driveWrap.innerHTML = "";
            } else {
                const pack = getDomainPack(state.selectedMatDomain);
                const tags = (pack && pack.drive_tags) || [];
                if (driveLabelEl) driveLabelEl.textContent = (pack && pack.drive_label) || "二级驱动";
                driveRow.style.display = tags.length ? "flex" : "none";
                let html = `<button type="button" class="filter-tag ${state.selectedMatDrive === "all" ? "active" : ""}" data-mat-drive="all">全部</button>`;
                tags.forEach((t) => {
                    const active = state.selectedMatDrive === t ? "active" : "";
                    html += `<button type="button" class="filter-tag ${active}" data-mat-drive="${_esc(t)}">${_esc(t)}</button>`;
                });
                driveWrap.innerHTML = html;
                driveWrap.querySelectorAll("[data-mat-drive]").forEach((btn) => {
                    btn.addEventListener("click", () => {
                        state.selectedMatDrive = btn.getAttribute("data-mat-drive") || "all";
                        loadMaterials();
                    });
                });
            }
        }

        if (motifPill) {
            if (state.selectedMatMotifId > 0) {
                const m = state.materials.find((x) => x.id === state.selectedMatMotifId);
                const mName = m ? m.title : `#${state.selectedMatMotifId}`;
                motifPill.style.display = "inline-flex";
                motifPill.innerHTML = `<span>正在看母题「${_esc(mName)}」及其细节</span><button type="button" id="ss-btn-clear-motif-filter" class="btn-text" style="padding:0 0.25rem;">✕</button>`;
                document.getElementById("ss-btn-clear-motif-filter")?.addEventListener("click", () => {
                    state.selectedMatMotifId = 0;
                    loadMaterials();
                });
            } else {
                motifPill.style.display = "none";
                motifPill.innerHTML = "";
            }
        }
    }

    async function loadMaterials(renderNow = true) {
        const params = new URLSearchParams();
        if (state.selectedMatDomain && state.selectedMatDomain !== "all") {
            params.set("domain", state.selectedMatDomain);
        }
        if (state.selectedMatDrive && state.selectedMatDrive !== "all") {
            params.set("drive_tag", state.selectedMatDrive);
        }
        if (state.selectedMatKind && state.selectedMatKind !== "all") {
            params.set("asset_kind", state.selectedMatKind);
        }
        if (state.selectedMatMotifId && state.selectedMatMotifId > 0) {
            params.set("motif_id", String(state.selectedMatMotifId));
        }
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
            _syncMotifSelectOptions("ss-mat-form-motif", document.getElementById("ss-mat-form-domain")?.value);
            if (renderNow) {
                renderMaterialTaxonomyFilters();
                renderMaterialsList();
                if (state.activeMaterialId) {
                    const found = state.materials.find((x) => x.id === state.activeMaterialId);
                    if (found) renderMaterialDetail(found);
                }
            }
        } catch (e) {
            const box = document.getElementById("ss-materials-list");
            if (box) box.innerHTML = `<div class="lead-text" style="color:var(--accent-primary);">加载母题与素材库失败: ${_esc(e.message)}</div>`;
        }
    }

    function _selectMotifWithDetails(motifId) {
        const id = Number(motifId);
        if (!id) return;
        addMaterialToRecipe(id, "motif_engine");
        state.materials
            .filter((x) => Number(x.motif_id) === id)
            .forEach((det) => addMaterialToRecipe(det.id, "auto_blend"));
    }

    function _formatMotifNicheBadges(mat) {
        if (!mat || (mat.asset_kind || "seed") !== "motif") return "";
        const raw = Array.isArray(mat.applicable_niches)
            ? mat.applicable_niches
            : (Array.isArray(mat.motif_meta?.applicable_niches) ? mat.motif_meta.applicable_niches : []);
        const niches = raw.map((x) => String(x || "").trim()).filter(Boolean);
        if (!niches.length) return "";
        return niches
            .map(
                (n) => `<span class="ss-niche-pill" title="适用垂直领域（未标垂直标签的母题表示大部分赛道都适合）">🎯 ${_esc(n)}</span>`
            )
            .join("");
    }

    function _formatMotifLifecycleBadge(mat) {
        if (!mat || (mat.asset_kind || "seed") !== "motif") return "";
        if (mat.lifecycle === "short_term") {
            const left = mat.days_left !== null && mat.days_left !== undefined ? Number(mat.days_left) : null;
            const label = left !== null ? `⏳ 短期·剩${left}天` : `⏳ 短期·${Number(mat.ttl_days || 14)}天`;
            const tip = mat.expires_at ? `到期自动删除：${mat.expires_at}` : "短期热点母题，到期自动删除";
            return `<span class="ss-lifecycle-pill is-short" title="${_esc(tip)}">${_esc(label)}</span>`;
        }
        return `<span class="ss-lifecycle-pill is-evergreen" title="长青树母题，长期保留可反复拍">🌲 长青</span>`;
    }

    function renderMaterialsList() {
        const container = document.getElementById("ss-materials-list");
        const selBar = document.getElementById("ss-mat-selection-bar");
        const selCount = document.getElementById("ss-mat-selected-count");
        if (selCount) selCount.textContent = String(state.selectedMaterialIds.size);
        if (selBar) selBar.style.display = state.selectedMaterialIds.size > 0 ? "flex" : "none";

        if (!container) return;
        if (!state.materials.length) {
            container.innerHTML = `<div class="aside-box"><p class="lead-text">暂无符合条件的母题或素材。点击上方「+ 投喂语料拆母题 / 手工录入」，或在仪表盘点击一键拆母题/视频拉片自动入库。</p></div>`;
            return;
        }

        const kindShortLabels = { motif: "母题", detail: "细节", seed: "种子" };
        const rowsHtml = state.materials
            .map((m) => {
                const checked = state.selectedMaterialIds.has(m.id) ? "checked" : "";
                const kind = m.asset_kind || "seed";
                const kindLabel = kindShortLabels[kind] || "种子";
                const domName = getDomainName(m.domain);
                const driveSub = m.drive_tag ? `${domName} · ${m.drive_tag}` : domName;

                const coreTheme = kind === "motif" ? String((m.motif_meta && m.motif_meta.core_theme) || m.core_theme || "").trim() : "";
                let coreLine = String(m.summary || "").trim();
                if (!coreLine && kind === "motif") {
                    const mm = m.motif_meta || {};
                    if (mm.engine) coreLine = mm.engine;
                }
                if (!coreLine) {
                    coreLine = String(m.content || "").replace(/\s+/g, " ").trim().slice(0, 72);
                }

                let relHtml = `<span class="ss-mat-muted">—</span>`;
                if (kind === "motif") {
                    const cnt = Number(m.linked_details_count || 0);
                    relHtml = `<button type="button" class="btn-text ss-btn-filter-motif ss-mat-rel-btn" data-motif-id="${m.id}">细节 (${cnt})</button>`;
                } else if (m.motif_id > 0 && m.motif_title) {
                    relHtml = `<button type="button" class="btn-text ss-btn-jump-motif ss-mat-rel-btn" data-motif-id="${m.motif_id}" title="${_esc(m.motif_title)}">→ ${_esc(m.motif_title.slice(0, 14))}${m.motif_title.length > 14 ? "…" : ""}</button>`;
                }

                const srcShort = _formatMatSourceShort(m.source_info);
                const timeShort = _formatMatTimeShort(m.created_at);

                return `
                    <tr class="ss-mat-row is-kind-${_esc(kind)} ${checked ? "is-selected" : ""}" data-open-mat-id="${m.id}">
                        <td class="ss-mat-col-chk" onclick="event.stopPropagation()">
                            <input type="checkbox" class="ss-mat-checkbox" data-mat-id="${m.id}" ${checked} aria-label="勾选 ${_esc(m.title)}">
                        </td>
                        <td class="ss-mat-col-kind">
                            <span class="ss-mat-type-badge is-kind-${_esc(kind)}">${_esc(kindLabel)}</span>
                            <div class="ss-mat-domain-sub">${_esc(driveSub)}</div>
                        </td>
                        <td class="ss-mat-col-main">
                            <div class="ss-mat-row-title">${_esc(m.title)} ${_formatMotifLifecycleBadge(m)}${_formatMotifNicheBadges(m)}</div>
                            ${coreTheme ? `<div class="ss-mat-row-sub" style="color:var(--accent-primary); font-weight:600;">主题：${_esc(coreTheme)}</div>` : ""}
                            ${coreLine ? `<div class="ss-mat-row-sub">${_esc(coreLine)}</div>` : ""}
                        </td>
                        <td class="ss-mat-col-rel" onclick="event.stopPropagation()">${relHtml}</td>
                        <td class="ss-mat-col-src" onclick="event.stopPropagation()">${_renderMatSourceHtml(m, true)}</td>
                        <td class="ss-mat-col-time" title="${_esc(m.created_at || "")}">${_esc(timeShort)}</td>
                        <td class="ss-mat-col-ops" onclick="event.stopPropagation()">
                            <button type="button" class="btn-text ss-btn-go-fusion-row" data-mat-id="${m.id}" data-kind="${_esc(kind)}">去融合</button>
                            <button type="button" class="btn-text ss-btn-del-mat" data-mat-id="${m.id}">删</button>
                        </td>
                    </tr>
                `;
            })
            .join("");

        container.innerHTML = `
            <table class="magazine-table ss-mat-table">
                <thead>
                    <tr>
                        <th class="ss-mat-col-chk">选</th>
                        <th class="ss-mat-col-kind">类型 / 赛道</th>
                        <th class="ss-mat-col-main">名称与核心一句话</th>
                        <th class="ss-mat-col-rel">关联</th>
                        <th class="ss-mat-col-src">来源</th>
                        <th class="ss-mat-col-time">写入时间</th>
                        <th class="ss-mat-col-ops">操作</th>
                    </tr>
                </thead>
                <tbody>${rowsHtml}</tbody>
            </table>
        `;

        container.querySelectorAll("tr[data-open-mat-id]").forEach((row) => {
            row.addEventListener("click", () => {
                const id = Number(row.getAttribute("data-open-mat-id"));
                openMaterialDetail(id);
            });
        });

        container.querySelectorAll(".ss-btn-jump-fw-inline").forEach((btn) => {
            btn.addEventListener("click", (e) => {
                e.stopPropagation();
                const fwId = Number(btn.getAttribute("data-jump-fw-id") || 0);
                if (fwId > 0) jumpToFrameworkDetail(fwId);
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

        container.querySelectorAll(".ss-btn-go-fusion-row").forEach((btn) => {
            btn.addEventListener("click", () => {
                const mid = Number(btn.getAttribute("data-mat-id"));
                const k = btn.getAttribute("data-kind");
                if (k === "motif") {
                    _selectMotifWithDetails(mid);
                } else {
                    addMaterialToRecipe(mid, "auto_blend");
                }
                renderMaterialsList();
                renderFusionConfigPanel();
                switchSubTab("fusion");
            });
        });

        container.querySelectorAll(".ss-btn-del-mat").forEach((btn) => {
            btn.addEventListener("click", async (e) => {
                e.stopPropagation();
                const id = Number(btn.getAttribute("data-mat-id"));
                await deleteMaterialById(id);
            });
        });

        container.querySelectorAll(".ss-btn-filter-motif").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.selectedMatMotifId = Number(btn.getAttribute("data-motif-id")) || 0;
                state.selectedMatKind = "all";
                document.querySelectorAll("[data-ss-mat-kind]").forEach((b) => {
                    b.classList.toggle("active", b.getAttribute("data-ss-mat-kind") === "all");
                });
                loadMaterials();
            });
        });

        container.querySelectorAll(".ss-btn-jump-motif").forEach((btn) => {
            btn.addEventListener("click", () => {
                const mid = Number(btn.getAttribute("data-motif-id"));
                openMaterialDetail(mid);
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

        // 若该母题记录有挂载细节，但当前筛选列表中未包含全部子细节，自动补拉真实挂载细节避免误显 0 条
        const expectedCnt = Number(found.linked_details_count || 0);
        const localCnt = state.materials.filter((x) => Number(x.motif_id) === found.id).length;
        if (found.asset_kind === "motif" && expectedCnt > 0 && localCnt < expectedCnt) {
            _api(`/api/story-studio/materials?motif_id=${found.id}`)
                .then((items) => {
                    if (!Array.isArray(items)) return;
                    state.activeMotifDetails[found.id] = items.filter((x) => Number(x.motif_id) === found.id);
                    if (state.activeMaterialId === found.id && !state.materialDetailEditing) {
                        renderMaterialDetail(found);
                    }
                })
                .catch(() => { });
        }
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
        const domId = mat.domain || "story";
        const kind = mat.asset_kind || "seed";
        const kindLabel = ASSET_KIND_LABELS[kind] || "完整种子";
        const elemMetaList = getElementMeta(domId);
        const ms = getMotifSchema(domId);
        const mm = mat.motif_meta || {};
        const tags = Array.isArray(mat.tags) ? mat.tags.filter(Boolean) : [];

        if (state.materialDetailEditing) {
            const elemInputsHtml = elemMetaList
                .map((meta) => {
                    const items = elems[meta.key] || [];
                    return `
                        <div class="form-group">
                            <label>${_esc(meta.label)}（每行一条）</label>
                            <textarea class="ss-mat-elem-input" data-elem-key="${_esc(meta.key)}" rows="2" placeholder="${_esc(meta.placeholder)}">${_esc(items.join("\n"))}</textarea>
                        </div>
                    `;
                })
                .join("");

            const domOpts = (state.domains || [])
                .map((d) => `<option value="${_esc(d.id)}" ${d.id === domId ? "selected" : ""}>${_esc(d.name)}</option>`)
                .join("");

            container.innerHTML = `
                <div class="ss-seed-edit-panel">
                    <div class="ss-seed-header">
                        <h3 class="ss-seed-title" style="font-size:1.15rem;">正在编辑${_esc(kindLabel)}</h3>
                        <button type="button" id="ss-btn-cancel-mat-edit" class="btn-text ss-seed-edit-btn">取消</button>
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-title">标题</label>
                        <input type="text" id="ss-mat-edit-title" value="${_esc(mat.title)}">
                    </div>
                    <div class="ss-seed-edit-grid">
                        <div class="form-group">
                            <label for="ss-mat-edit-domain">所属大类</label>
                            <select id="ss-mat-edit-domain">${domOpts}</select>
                        </div>
                        <div class="form-group">
                            <label for="ss-mat-edit-drive">二级驱动</label>
                            <select id="ss-mat-edit-drive"></select>
                        </div>
                    </div>
                    <div class="ss-seed-edit-grid">
                        <div class="form-group">
                            <label for="ss-mat-edit-kind">资产形态</label>
                            <select id="ss-mat-edit-kind">
                                <option value="seed" ${kind === "seed" ? "selected" : ""}>完整种子</option>
                                <option value="motif" ${kind === "motif" ? "selected" : ""}>母题模具</option>
                                <option value="detail" ${kind === "detail" ? "selected" : ""}>细节零件</option>
                            </select>
                        </div>
                        <div class="form-group" id="ss-mat-edit-motif-wrap" style="display:${kind === "motif" ? "none" : "flex"};">
                            <label for="ss-mat-edit-motif">挂载母题</label>
                            <select id="ss-mat-edit-motif"></select>
                        </div>
                    </div>
                    <div class="ss-seed-edit-grid">
                        <div class="form-group">
                            <label for="ss-mat-edit-tone">情绪 / 表达基调</label>
                            <input type="text" id="ss-mat-edit-tone" value="${_esc(mat.emotion_tone || "")}">
                        </div>
                        <div class="form-group">
                            <label for="ss-mat-edit-tags">自由标签（逗号或顿号分隔）</label>
                            <input type="text" id="ss-mat-edit-tags" value="${_esc(tags.join("、"))}">
                        </div>
                    </div>
                    <div id="ss-mat-edit-motif-meta" style="display:${kind === "motif" ? "block" : "none"};">
                        <div class="form-group">
                            <label for="ss-mat-edit-core-theme">核心主题（脱离原片道具/台词的 1 句道理，可演化多种拍法）</label>
                            <input type="text" id="ss-mat-edit-core-theme" value="${_esc(mm.core_theme || mat.core_theme || "")}" placeholder="如：为什么总是在等，而不是享受当下">
                        </div>
                        <div class="form-group">
                            <label for="ss-mat-edit-niches">适用垂直领域（逗号分隔，留空表示大部分赛道都适合）</label>
                            <input type="text" id="ss-mat-edit-niches" value="${_esc((Array.isArray(mat.applicable_niches) ? mat.applicable_niches : (mm.applicable_niches || [])).join("，"))}" placeholder="如：AI工具/教程，职场管理（大部分通用则留空）">
                        </div>
                        <div class="ss-seed-edit-grid">
                            <div class="form-group">
                                <label for="ss-mat-edit-side-a" id="ss-mat-edit-side-a-label">${_esc(ms.side_a_label)}</label>
                                <input type="text" id="ss-mat-edit-side-a" value="${_esc(mm.side_a || "")}">
                            </div>
                            <div class="form-group">
                                <label for="ss-mat-edit-side-b" id="ss-mat-edit-side-b-label">${_esc(ms.side_b_label)}</label>
                                <input type="text" id="ss-mat-edit-side-b" value="${_esc(mm.side_b || "")}">
                            </div>
                        </div>
                        <div class="ss-seed-edit-grid">
                            <div class="form-group">
                                <label for="ss-mat-edit-engine" id="ss-mat-edit-engine-label">${_esc(ms.engine_label)}</label>
                                <input type="text" id="ss-mat-edit-engine" value="${_esc(mm.engine || "")}">
                            </div>
                            <div class="form-group">
                                <label for="ss-mat-edit-ttl">母题有效期（短期到期自动删除）</label>
                                <select id="ss-mat-edit-ttl">
                                    <option value="0" ${mat.lifecycle !== "short_term" ? "selected" : ""}>🌲 长青树（永久保留）</option>
                                    <option value="7" ${mat.lifecycle === "short_term" && Number(mat.ttl_days) === 7 ? "selected" : ""}>⏳ 短期 · 7 天后自动删除</option>
                                    <option value="14" ${mat.lifecycle === "short_term" && Number(mat.ttl_days) === 14 ? "selected" : ""}>⏳ 短期 · 14 天后自动删除</option>
                                    <option value="30" ${mat.lifecycle === "short_term" && Number(mat.ttl_days) === 30 ? "selected" : ""}>⏳ 短期 · 30 天后自动删除</option>
                                </select>
                            </div>
                        </div>
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-summary">一句话钩子 / 核心作用</label>
                        <input type="text" id="ss-mat-edit-summary" value="${_esc(mat.summary || "")}">
                    </div>
                    <div class="form-group">
                        <label for="ss-mat-edit-content">正文 / 细节还原</label>
                        <textarea id="ss-mat-edit-content" rows="8">${_esc(mat.content || "")}</textarea>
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

            _syncDriveSelect("ss-mat-edit-drive", domId, "自动 / 不指定");
            if (mat.drive_tag) document.getElementById("ss-mat-edit-drive").value = mat.drive_tag;
            _syncMotifSelectOptions("ss-mat-edit-motif", domId, mat.id);
            if (mat.motif_id) document.getElementById("ss-mat-edit-motif").value = String(mat.motif_id);

            document.getElementById("ss-mat-edit-domain")?.addEventListener("change", (e) => {
                const nd = e.target.value;
                _syncDriveSelect("ss-mat-edit-drive", nd, "自动 / 不指定");
                _syncMotifSelectOptions("ss-mat-edit-motif", nd, mat.id);
                const nms = getMotifSchema(nd);
                document.getElementById("ss-mat-edit-side-a-label").textContent = nms.side_a_label;
                document.getElementById("ss-mat-edit-side-b-label").textContent = nms.side_b_label;
                document.getElementById("ss-mat-edit-engine-label").textContent = nms.engine_label;
            });
            document.getElementById("ss-mat-edit-kind")?.addEventListener("change", (e) => {
                const nk = e.target.value;
                document.getElementById("ss-mat-edit-motif-wrap").style.display = nk === "motif" ? "none" : "flex";
                document.getElementById("ss-mat-edit-motif-meta").style.display = nk === "motif" ? "block" : "none";
            });

            const cancelFn = () => {
                state.materialDetailEditing = false;
                renderMaterialDetail(mat);
            };
            document.getElementById("ss-btn-cancel-mat-edit")?.addEventListener("click", cancelFn);
            document.getElementById("ss-btn-cancel-mat-edit-bottom")?.addEventListener("click", cancelFn);
            document.getElementById("ss-btn-save-mat-detail")?.addEventListener("click", () =>
                handleSaveMaterialDetail(mat.id, mat.source_info || "", mat.material_type || "story_seed")
            );
            return;
        }

        const nonEmptyElemRows = elemMetaList
            .map((meta) => {
                const items = elems[meta.key] || [];
                if (!items.length) return "";
                const valHtml =
                    items.length === 1
                        ? `<span>${_esc(items[0])}</span>`
                        : `<ul class="ss-seed-elem-ul">${items.map((x) => `<li>${_esc(x)}</li>`).join("")}</ul>`;
                return `
                    <div class="ss-seed-elem-row">
                        <div class="ss-seed-elem-label">${_esc(meta.label)}</div>
                        <div class="ss-seed-elem-val">${valHtml}</div>
                    </div>
                `;
            })
            .filter(Boolean)
            .join("");

        const localLinkedDetails = kind === "motif" ? state.materials.filter((x) => Number(x.motif_id) === mat.id) : [];
        const cachedLinkedDetails = kind === "motif" && Array.isArray(state.activeMotifDetails[mat.id]) ? state.activeMotifDetails[mat.id] : [];
        const linkedDetails = cachedLinkedDetails.length > localLinkedDetails.length ? cachedLinkedDetails : localLinkedDetails;
        const coreThemeVal = String(mm.core_theme || mat.core_theme || "").trim();
        const hasMotifMeta = mm.side_a || mm.side_b || mm.engine;
        const coreThemeHtml = coreThemeVal
            ? `<div style="border-left:3px solid var(--accent-primary); background:var(--bg-primary); padding:0.48rem 0.72rem; margin-bottom:0.75rem;">
                    <span class="ss-mm-k">核心主题（可脱离原片骨架自由演化多种拍法）</span>
                    <div class="ss-mm-v" style="font-weight:700; margin-top:0.15rem;">${_esc(coreThemeVal)}</div>
               </div>`
            : "";
        const linkedSectionHtml =
            kind === "motif"
                ? `<section class="ss-seed-elems" style="margin-top:1rem;">
                    <div class="ss-seed-elems-head">
                        <span class="ss-seed-section-label">套路结构 &amp; 关联细节</span>
                        <button type="button" id="ss-btn-detail-pack-motif" class="btn-text ss-seed-ai-btn">⚡ 打包母题+细节去融合</button>
                    </div>
                    ${coreThemeHtml}
                    ${hasMotifMeta
                    ? `<div class="ss-motif-meta-grid" style="margin-bottom:0.85rem;">
                                <div><span class="ss-mm-k">${_esc(ms.side_a_label)}</span><div class="ss-mm-v">${_esc(mm.side_a || "—")}</div></div>
                                <div><span class="ss-mm-k">${_esc(ms.side_b_label)}</span><div class="ss-mm-v">${_esc(mm.side_b || "—")}</div></div>
                                <div><span class="ss-mm-k">${_esc(ms.engine_label)}</span><div class="ss-mm-v">${_esc(mm.engine || "—")}</div></div>
                            </div>`
                    : ""
                }
                    <div class="ss-seed-section-label" style="margin-bottom:0.45rem;">挂载的具体细节（${linkedDetails.length} 条）</div>
                    ${linkedDetails.length
                    ? `<table class="magazine-table ss-detail-subtable">
                                <thead>
                                    <tr>
                                        <th style="width:26%;">细节名称</th>
                                        <th>具体事实 / 原话 / 硬数字</th>
                                        <th style="width:110px;">写入时间</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    ${linkedDetails
                        .map(
                            (d) => `<tr data-jump-mat-id="${d.id}" style="cursor:pointer;">
                                                <td><strong>${_esc(d.title)}</strong>${d.source_url ? ` <a href="${_esc(d.source_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()" style="margin-left:0.35rem;font-size:0.75rem;color:var(--accent-primary);white-space:nowrap;">${_esc(d.source_link_label || "原文 ↗")}</a>` : ""}</td>
                                                <td>${_esc(d.content || d.summary || "—")}</td>
                                                <td class="ss-mat-col-time" title="${_esc(d.created_at || "")}">${_esc(_formatMatTimeShort(d.created_at))}</td>
                                            </tr>`
                        )
                        .join("")}
                                </tbody>
                            </table>`
                    : `<div class="ss-seed-empty">暂无挂载细节，可在「投喂语料拆母题」或「手工录入」时关联到此母题。</div>`
                }
                </section>`
                : mat.motif_id > 0 && mat.motif_title
                    ? `<div class="ss-linked-motif-line" style="margin-bottom:0.85rem;">所属母题：<button type="button" id="ss-btn-detail-jump-motif" class="btn-text">${_esc(mat.motif_title)} →</button></div>`
                    : "";

        const elemsSectionHtml =
            kind !== "motif" || nonEmptyElemRows
                ? `<section class="ss-seed-elems">
                    <div class="ss-seed-elems-head">
                        <span class="ss-seed-section-label">关键要素（只列有内容的项）</span>
                        <div class="ss-seed-elems-tools">
                            <select id="ss-mat-detail-engine" class="ss-seed-engine-select">
                                ${_buildEngineSelectOptions()}
                            </select>
                            <button type="button" id="ss-btn-ai-extract-elems" class="btn-text ss-seed-ai-btn">✨ AI 提炼要素</button>
                        </div>
                    </div>
                    <div class="ss-seed-elem-list">
                        ${nonEmptyElemRows || `<div class="ss-seed-empty">当前未单独拆要素，可直接查看上方正文或点击右侧「AI 提炼要素」。</div>`}
                    </div>
                </section>`
                : "";

        container.innerHTML = `
            <article class="ss-seed-reader">
                <header class="ss-seed-header">
                    <h2 class="ss-seed-title">${_esc(mat.title)}</h2>
                    <div class="ss-seed-header-actions">
                        <span class="ss-seed-source">${_renderMatSourceHtml(mat, false)}</span>
                        ${mat.created_at ? `<span class="ss-seed-time" title="${_esc(mat.created_at)}">写入于 ${_esc(_formatMatTimeShort(mat.created_at))}</span>` : ""}
                        <button type="button" id="ss-btn-toggle-mat-edit" class="btn-text ss-seed-edit-btn">✎ 编辑</button>
                    </div>
                </header>

                <div class="ss-seed-meta-row">
                    <span class="ss-domain-pill">${_esc(getDomainName(domId))}</span>
                    <span class="ss-seed-type-tag">${_esc(kindLabel)}</span>
                    ${_formatMotifLifecycleBadge(mat)}${_formatMotifNicheBadges(mat)}
                    ${mat.drive_tag ? `<span class="ss-drive-pill">${_esc(mat.drive_tag)}</span>` : ""}
                    ${tags.slice(0, 3).map((t) => `<span class="ss-seed-tag-inline">#${_esc(t)}</span>`).join("")}
                </div>

                ${linkedSectionHtml}

                ${mat.summary
                ? `<div class="ss-seed-hook"><span class="ss-seed-kicker">核心一句话</span><p>${_esc(mat.summary)}</p></div>`
                : ""
            }

                ${mat.content
                ? `<section class="ss-seed-body">
                            <div class="ss-seed-section-label">${kind === "motif" ? "怎么套用" : "具体内容 / 原文细节"}</div>
                            <div class="ss-seed-prose">${_esc(mat.content)}</div>
                        </section>`
                : ""
            }

                ${elemsSectionHtml}
            </article>
        `;

        document.getElementById("ss-btn-toggle-mat-edit")?.addEventListener("click", () => {
            state.materialDetailEditing = true;
            renderMaterialDetail(mat);
        });
        document.getElementById("ss-btn-detail-pack-motif")?.addEventListener("click", () => {
            _selectMotifWithDetails(mat.id);
            renderMaterialsList();
            renderFusionConfigPanel();
            switchSubTab("fusion");
        });
        document.getElementById("ss-btn-detail-jump-motif")?.addEventListener("click", () => openMaterialDetail(mat.motif_id));
        container.querySelectorAll("[data-jump-mat-id]").forEach((el) => {
            el.addEventListener("click", () => openMaterialDetail(Number(el.getAttribute("data-jump-mat-id"))));
        });
        container.querySelectorAll(".ss-btn-jump-fw-inline").forEach((btn) => {
            btn.addEventListener("click", (e) => {
                e.stopPropagation();
                const fwId = Number(btn.getAttribute("data-jump-fw-id") || 0);
                if (fwId > 0) jumpToFrameworkDetail(fwId);
            });
        });
        const btnExtract = document.getElementById("ss-btn-ai-extract-elems");
        if (btnExtract) {
            btnExtract.addEventListener("click", () => handleExtractMaterialElements(mat.id, btnExtract));
        }
    }

    async function handleSaveMaterialDetail(matId, origSourceInfo, origMaterialType = "story_seed") {
        const title = (document.getElementById("ss-mat-edit-title")?.value || "").trim();
        if (!title) {
            _toast("素材标题不能为空", "error");
            return;
        }
        const domain = document.getElementById("ss-mat-edit-domain")?.value || "story";
        const drive_tag = document.getElementById("ss-mat-edit-drive")?.value || "";
        const asset_kind = document.getElementById("ss-mat-edit-kind")?.value || "seed";
        const motif_id = asset_kind === "motif" ? 0 : Number(document.getElementById("ss-mat-edit-motif")?.value || 0);
        const rawNiches = asset_kind === "motif" ? (document.getElementById("ss-mat-edit-niches")?.value || "").trim() : "";
        const applicable_niches = rawNiches
            ? rawNiches.split(/[,，、;\s]+/).map((x) => x.trim()).filter(Boolean).slice(0, 3)
            : [];
        const motif_meta =
            asset_kind === "motif"
                ? {
                    core_theme: (document.getElementById("ss-mat-edit-core-theme")?.value || "").trim(),
                    side_a: (document.getElementById("ss-mat-edit-side-a")?.value || "").trim(),
                    side_b: (document.getElementById("ss-mat-edit-side-b")?.value || "").trim(),
                    engine: (document.getElementById("ss-mat-edit-engine")?.value || "").trim(),
                    applicable_niches,
                }
                : {};
        const ttl_days = asset_kind === "motif" ? Number(document.getElementById("ss-mat-edit-ttl")?.value || 0) : 0;
        const lifecycle = asset_kind === "motif" && ttl_days > 0 ? "short_term" : "evergreen";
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
                    domain,
                    drive_tag,
                    asset_kind,
                    motif_id,
                    motif_meta,
                    lifecycle,
                    ttl_days,
                    material_type: asset_kind === "detail" ? "snippet" : origMaterialType,
                    tags,
                    summary,
                    content,
                    elements,
                    emotion_tone,
                    source_info: origSourceInfo,
                }),
            });
            _toast("已保存修改", "success");
            state.materialDetailEditing = false;
            await loadMaterials(false);
            if (resp.data) {
                const updated = state.materials.find((x) => x.id === resp.data.id) || resp.data;
                renderMaterialDetail(updated);
            }
            renderMaterialTaxonomyFilters();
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
            if (resp.data) {
                const updated = state.materials.find((x) => x.id === resp.data.id) || resp.data;
                renderMaterialDetail(updated);
            }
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

    async function handleBatchDeleteMaterials() {
        const ids = Array.from(state.selectedMaterialIds)
            .map((x) => Number(x))
            .filter((x) => x > 0);
        if (!ids.length) {
            _toast("请先勾选要删除的资产", "info");
            return;
        }
        if (!confirm(`确认永久删除已勾选的 ${ids.length} 条资产？（已挂载的具体细节将自动解绑保留，若也勾选则一并删除）`)) {
            return;
        }
        const btn = document.getElementById("ss-btn-batch-delete-mats");
        if (btn) btn.disabled = true;
        try {
            const res = await _api("/api/story-studio/materials/batch-delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ids, delete_children: false }),
            });
            const deletedCnt = Number(res.deleted || ids.length);
            ids.forEach((id) => {
                state.selectedMaterialIds.delete(id);
                delete state.materialRoles[id];
            });
            if (state.activeMaterialId && ids.includes(Number(state.activeMaterialId))) {
                closeMaterialDetail();
            }
            _toast(`已批量删除 ${deletedCnt} 条资产`, "success");
            await loadMaterials();
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`批量删除失败：${err.message}`, "error");
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function handleManualMaterialSubmit(e) {
        e.preventDefault();
        const title = document.getElementById("ss-mat-form-title").value.trim();
        const domain = document.getElementById("ss-mat-form-domain")?.value || "story";
        const drive_tag = document.getElementById("ss-mat-form-drive")?.value || "";
        const asset_kind = document.getElementById("ss-mat-form-kind")?.value || "seed";
        const motif_id = asset_kind === "motif" ? 0 : Number(document.getElementById("ss-mat-form-motif")?.value || 0);
        const motif_meta =
            asset_kind === "motif"
                ? {
                    core_theme: (document.getElementById("ss-mat-form-core-theme")?.value || "").trim(),
                    side_a: (document.getElementById("ss-mat-form-side-a")?.value || "").trim(),
                    side_b: (document.getElementById("ss-mat-form-side-b")?.value || "").trim(),
                    engine: (document.getElementById("ss-mat-form-engine")?.value || "").trim(),
                }
                : {};
        const ttl_days = asset_kind === "motif" ? Number(document.getElementById("ss-mat-form-ttl")?.value || 0) : 0;
        const lifecycle = asset_kind === "motif" && ttl_days > 0 ? "short_term" : "evergreen";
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
                    domain,
                    drive_tag,
                    asset_kind,
                    motif_id,
                    motif_meta,
                    lifecycle,
                    ttl_days,
                    material_type: asset_kind === "detail" ? "snippet" : "story_seed",
                    tags,
                    emotion_tone,
                    summary: content.slice(0, 80),
                    content,
                    elements: {},
                    source_info: "手工录入",
                }),
            });
            e.target.reset();
            populateAllDomainSelects();
            _toast(`${ASSET_KIND_LABELS[asset_kind] || "素材"}《${title}》已入库`, "success");
            await Promise.all([loadSummary(), loadMaterials()]);
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`保存失败: ${err.message}`, "error");
        }
    }

    async function handleAiOrganizeMaterial() {
        const rawEl = document.getElementById("ss-mat-ai-raw");
        const domEl = document.getElementById("ss-mat-ai-domain");
        const modeEl = document.getElementById("ss-mat-ai-mode");
        const engEl = document.getElementById("ss-mat-ai-engine");
        const modEl = document.getElementById("ss-mat-ai-model");
        const btn = document.getElementById("ss-btn-ai-organize-mat");
        const raw_text = (rawEl && rawEl.value || "").trim();
        if (!raw_text) {
            _toast("请先粘贴一段外部语料", "error");
            return;
        }
        const domain = (domEl && domEl.value) || "story";
        const mode = (modeEl && modeEl.value) || "split_motif_details";
        if (btn) {
            btn.disabled = true;
            btn.textContent = mode === "split_motif_details" ? "正在拆解母题与细节..." : "正在浓缩提炼...";
        }
        try {
            const resp = await _api("/api/story-studio/materials/ai-organize", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    raw_text,
                    domain,
                    mode,
                    engine: (engEl && engEl.value) || "auto",
                    model: (modEl && modEl.value) || "",
                    auto_save: true,
                }),
            });
            if (rawEl) rawEl.value = "";
            if (resp.mode === "split_motif_details") {
                const dec = resp.decision || "new_motif";
                const m = resp.motif || resp.data || {};
                const detCnt = (resp.details || []).length;
                if (dec === "skip") {
                    _toast(`已守门过滤（未入库）：${resp.skip_reason || "该语料缺少可用套路与具体细节"}`, "info");
                } else if (dec === "detail_only") {
                    _toast(`✅ 已收入 ${detCnt} 条独立细节（未硬凑新建母题）`, "success");
                } else if (dec === "attach_existing") {
                    _toast(`✅ 已将 ${detCnt} 条新细节挂入已有母题《${m.title || "已有母题"}》`, "success");
                } else {
                    _toast(`已拆解入库母题《${m.title || "新母题"}》并挂载 ${detCnt} 条细节！`, "success");
                }
            } else {
                const saved = resp.data || resp.organized || {};
                _toast(`已浓缩为完整种子并入库《${saved.title || "新种子"}》`, "success");
            }
            await Promise.all([loadSummary(), loadMaterials()]);
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`提炼失败: ${err.message}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = "✨ AI 提炼并入库";
            }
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
                const curRole = state.materialRoles[id] || (mat.asset_kind === "motif" ? "motif_engine" : "auto_blend");
                const kindLabel = ASSET_KIND_LABELS[mat.asset_kind || "seed"] || "完整种子";
                const roleOptsHtml = getRoleOptions(mat.domain)
                    .map((opt) => `<option value="${_esc(opt.value)}" ${curRole === opt.value ? "selected" : ""}>${_esc(opt.label)}</option>`)
                    .join("");
                const hasUnpickedDetails =
                    mat.asset_kind === "motif" &&
                    state.materials.some((x) => Number(x.motif_id) === mat.id && !state.selectedMaterialIds.has(x.id));
                const packDetailsBtn = hasUnpickedDetails
                    ? `<button type="button" class="btn-text ss-recipe-pack-det-btn" data-mat-id="${mat.id}" style="font-size:0.74rem;">+ 带入挂载细节</button>`
                    : "";
                return `
                    <div class="ss-recipe-row" data-recipe-mat-id="${mat.id}">
                        <div class="ss-recipe-row-head">
                            <div>
                                <span class="ss-mat-type-badge is-kind-${_esc(mat.asset_kind || "seed")}">${_esc(kindLabel)}</span>
                                <span class="ss-recipe-title">${_esc(mat.title)}</span>
                            </div>
                            <div style="display:flex; gap:0.35rem; align-items:center;">
                                ${packDetailsBtn}
                                <button type="button" class="btn-text ss-recipe-del-btn" data-mat-id="${mat.id}" style="font-size:0.74rem;">移除</button>
                            </div>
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

        box.querySelectorAll(".ss-recipe-pack-det-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                const id = Number(btn.getAttribute("data-mat-id"));
                _selectMotifWithDetails(id);
                renderMaterialsList();
                renderFusionConfigPanel();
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
        const domFilter = state.selectedFusionDomain || "all";
        const kindFilter = state.selectedFusionMatKind || "all";
        const filteredFws =
            domFilter === "all" ? state.frameworks : state.frameworks.filter((fw) => (fw.domain || "story") === domFilter);
        const filteredMats = state.materials.filter((m) => {
            if (domFilter !== "all" && (m.domain || "story") !== domFilter) return false;
            if (kindFilter !== "all" && (m.asset_kind || "seed") !== kindFilter) return false;
            return true;
        });

        const fwSel = document.getElementById("ss-fusion-fw-select");
        if (fwSel) {
            const curVal = fwSel.value;
            const freeOpt = `<option value="0">自由重组（不套固定框架 · AI 自主设计节奏）</option>`;
            const fwOpts = filteredFws
                .map((fw) => `<option value="${fw.id}">[${_esc(getDomainName(fw.domain))}] ${_esc(fw.title)} (${(fw.slots || []).length}槽)</option>`)
                .join("");
            fwSel.innerHTML = freeOpt + fwOpts;
            if (curVal === "0" || (curVal && filteredFws.some((x) => String(x.id) === curVal))) {
                fwSel.value = curVal;
            } else if (filteredFws.length) {
                fwSel.value = String(filteredFws[0].id);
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
            if (!filteredMats.length) {
                matBox.innerHTML = `<span class="ss-empty-hint">当前筛选下暂无母题或素材，可切换上方大类/形态或直接填写新选题</span>`;
            } else {
                matBox.innerHTML = filteredMats
                    .map((m) => {
                        const checked = state.selectedMaterialIds.has(m.id) ? "checked" : "";
                        const kind = m.asset_kind || "seed";
                        const label = ASSET_KIND_LABELS[kind] || "完整种子";
                        return `
                            <label class="ss-fusion-mat-item">
                                <input type="checkbox" class="ss-fusion-mat-cb" data-mat-id="${m.id}" ${checked}>
                                <span class="ss-mat-type-badge is-kind-${_esc(kind)}">${_esc(label)}</span>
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
                const fmtBadge = f.output_format === "dialogue" ? "对白稿" : f.output_format === "talking_head" ? "口播干货" : "漫剧分镜";
                const stBadge = f.status === "scripted" ? "已成稿" : "仅大纲";
                return `
                    <div class="ss-fusion-hist-item ${active}" data-fusion-id="${f.id}">
                        <div class="ss-fusion-hist-title">${_esc(f.title)}</div>
                        <div class="ss-fusion-hist-meta">${_esc(getDomainName(f.domain))} · ${_esc(fmtBadge)} · ${_esc(stBadge)}</div>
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
        document.getElementById("ss-active-fusion-meta").textContent = `大类：${getDomainName(f.domain)} ｜ 框架：${f.framework_title || "自由重组"} ｜ 视角：${f.pov_variant || "原版视角"} ｜ 状态：${f.status === "scripted" ? "已生成剧本" : "槽位大纲阶段"}`;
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
            const domFilterVal = document.getElementById("ss-fusion-domain-filter")?.value || "all";
            const startResp = await _api("/api/story-studio/fusions/outline", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    framework_id,
                    domain: domFilterVal === "all" ? "" : domFilterVal,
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

    // ----------------------------------------------------------
    // 插拔式分类插件管理器（Domain Registry CRUD）
    // ----------------------------------------------------------

    async function openDomainManagerModal() {
        const modal = document.getElementById("ss-domain-manager-modal");
        if (!modal) return;
        await loadDomains(true);
        renderDomainManagerList();
        const first = state.allDomains[0] || null;
        selectDomainInManager(first ? first.id : null);
        modal.style.display = "flex";
    }

    function closeDomainManagerModal() {
        const modal = document.getElementById("ss-domain-manager-modal");
        if (modal) modal.style.display = "none";
    }

    function renderDomainManagerList() {
        const listEl = document.getElementById("ss-domain-mgr-list");
        if (!listEl) return;
        listEl.innerHTML = (state.allDomains || [])
            .map((d) => {
                const active = state.editingDomainId === d.id ? "active" : "";
                const offTag = d.enabled ? "" : `<span class="ss-dom-off-tag">已停用</span>`;
                const builtinTag = d.is_builtin ? `<span class="ss-tag-pill">内置</span>` : `<span class="ss-tag-pill">自定义</span>`;
                return `
                    <div class="ss-domain-mgr-item ${active}" data-mgr-dom-id="${_esc(d.id)}">
                        <div class="ss-domain-mgr-item-top">
                            <strong>${_esc(d.name)}</strong>
                            <div>${offTag}${builtinTag}</div>
                        </div>
                        <div class="ss-domain-mgr-item-sub">${_esc(d.id)} · ${_esc(d.drive_label)} (${(d.drive_tags || []).length})</div>
                    </div>
                `;
            })
            .join("");

        listEl.querySelectorAll("[data-mgr-dom-id]").forEach((el) => {
            el.addEventListener("click", () => selectDomainInManager(el.getAttribute("data-mgr-dom-id")));
        });
    }

    function selectDomainInManager(domainId) {
        state.editingDomainId = domainId || null;
        renderDomainManagerList();
        const dom = domainId ? state.allDomains.find((d) => d.id === domainId) : null;

        const idEl = document.getElementById("ss-dom-id");
        const nameEl = document.getElementById("ss-dom-name");
        const sortEl = document.getElementById("ss-dom-sort");
        const enabledEl = document.getElementById("ss-dom-enabled");
        const descEl = document.getElementById("ss-dom-desc");
        const driveLabelEl = document.getElementById("ss-dom-drive-label");
        const driveTagsEl = document.getElementById("ss-dom-drive-tags");
        const motifAEl = document.getElementById("ss-dom-motif-a");
        const motifBEl = document.getElementById("ss-dom-motif-b");
        const motifEngEl = document.getElementById("ss-dom-motif-eng");
        const guideEl = document.getElementById("ss-dom-guidelines");
        const delBtn = document.getElementById("ss-btn-del-domain");
        const schemaListEl = document.getElementById("ss-dom-elem-schema-list");

        if (idEl) {
            idEl.value = dom ? dom.id : "";
            idEl.readOnly = Boolean(dom);
        }
        if (nameEl) nameEl.value = dom ? dom.name : "";
        if (sortEl) sortEl.value = dom ? String(dom.sort_order ?? 100) : "100";
        if (enabledEl) enabledEl.checked = dom ? Boolean(dom.enabled) : true;
        if (descEl) descEl.value = dom ? dom.description || "" : "";
        if (driveLabelEl) driveLabelEl.value = dom ? dom.drive_label || "驱动标签" : "核心驱动";
        if (driveTagsEl) driveTagsEl.value = dom ? (dom.drive_tags || []).join("、") : "";

        const ms = (dom && dom.motif_schema) || {};
        if (motifAEl) motifAEl.value = ms.side_a_label || "A方立场";
        if (motifBEl) motifBEl.value = ms.side_b_label || "B方立场";
        if (motifEngEl) motifEngEl.value = ms.engine_label || "反转 / 认知引擎";
        if (guideEl) guideEl.value = dom ? dom.ai_guidelines || "" : "";
        if (delBtn) delBtn.style.display = dom && !dom.is_builtin ? "inline-flex" : "none";

        if (schemaListEl) {
            const schema = (dom && dom.element_schema) || DEFAULT_ELEMENT_META;
            schemaListEl.innerHTML = schema
                .map(
                    (item) => `
                    <div class="ss-dom-elem-row" data-schema-key="${_esc(item.key)}">
                        <span class="ss-dom-elem-key">${_esc(item.key)}</span>
                        <input type="text" class="ss-dom-elem-label" value="${_esc(item.label)}" placeholder="显示名称">
                        <input type="text" class="ss-dom-elem-ph" value="${_esc(item.placeholder || "")}" placeholder="填写示例提示">
                    </div>
                `
                )
                .join("");
        }
    }

    async function handleSaveDomainPlugin(e) {
        e.preventDefault();
        const id = (document.getElementById("ss-dom-id")?.value || "").trim().toLowerCase();
        const name = (document.getElementById("ss-dom-name")?.value || "").trim();
        const sort_order = Number(document.getElementById("ss-dom-sort")?.value || 100);
        const enabled = Boolean(document.getElementById("ss-dom-enabled")?.checked);
        const description = (document.getElementById("ss-dom-desc")?.value || "").trim();
        const drive_label = (document.getElementById("ss-dom-drive-label")?.value || "驱动标签").trim();
        const drive_tags = (document.getElementById("ss-dom-drive-tags")?.value || "")
            .split(/[,，、/\s]+/)
            .map((x) => x.trim())
            .filter(Boolean);
        const motif_schema = {
            side_a_label: (document.getElementById("ss-dom-motif-a")?.value || "A方立场").trim(),
            side_b_label: (document.getElementById("ss-dom-motif-b")?.value || "B方立场").trim(),
            engine_label: (document.getElementById("ss-dom-motif-eng")?.value || "反转引擎").trim(),
        };
        const ai_guidelines = (document.getElementById("ss-dom-guidelines")?.value || "").trim();

        const element_schema = [];
        document.querySelectorAll("#ss-dom-elem-schema-list .ss-dom-elem-row").forEach((row) => {
            const key = row.getAttribute("data-schema-key");
            const label = row.querySelector(".ss-dom-elem-label")?.value.trim() || key;
            const placeholder = row.querySelector(".ss-dom-elem-ph")?.value.trim() || "";
            if (key) element_schema.push({ key, label, placeholder });
        });

        try {
            const isEdit = Boolean(state.editingDomainId);
            const url = isEdit
                ? `/api/story-studio/domains/${encodeURIComponent(state.editingDomainId)}`
                : "/api/story-studio/domains";
            const resp = await _api(url, {
                method: isEdit ? "PUT" : "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    id,
                    name,
                    description,
                    sort_order,
                    enabled,
                    drive_label,
                    drive_tags,
                    element_schema,
                    motif_schema,
                    ai_guidelines,
                }),
            });
            _toast(`大类插件「${name}」已保存并即时生效`, "success");
            await loadDomains(true);
            state.editingDomainId = (resp.data && resp.data.id) || id;
            renderDomainManagerList();
            selectDomainInManager(state.editingDomainId);
            renderFrameworkTaxonomyFilters();
            renderMaterialTaxonomyFilters();
            renderFrameworksGrid();
            renderMaterialsList();
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`保存插件失败: ${err.message}`, "error");
        }
    }

    async function handleDeleteCustomDomain() {
        if (!state.editingDomainId) return;
        if (!confirm(`确认删除自定义大类插件「${state.editingDomainId}」吗？（已有素材不会丢失）`)) return;
        try {
            await _api(`/api/story-studio/domains/${encodeURIComponent(state.editingDomainId)}`, { method: "DELETE" });
            _toast("自定义大类已删除", "success");
            await loadDomains(true);
            const first = state.allDomains[0] || null;
            selectDomainInManager(first ? first.id : null);
            renderFrameworkTaxonomyFilters();
            renderMaterialTaxonomyFilters();
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`删除失败: ${err.message}`, "error");
        }
    }

    async function handleResetBuiltinDomains() {
        if (!confirm("确认恢复 4 个内置大类（故事剧情/商业财经/知识干货/观点锐评）的默认配置吗？自定义大类将保留。")) return;
        try {
            await _api("/api/story-studio/domains/reset-builtins", { method: "POST" });
            _toast("已恢复内置大类默认预设", "success");
            await loadDomains(true);
            selectDomainInManager(state.editingDomainId || (state.allDomains[0] && state.allDomains[0].id));
            renderFrameworkTaxonomyFilters();
            renderMaterialTaxonomyFilters();
            renderFusionConfigPanel();
        } catch (err) {
            _toast(`恢复失败: ${err.message}`, "error");
        }
    }

    function appendMotifRuleCriterionRow(text = "", focusNew = false) {
        const list = document.getElementById("ss-mr-criteria-list");
        if (!list) return;
        const row = document.createElement("div");
        row.style.cssText = "display:flex; gap:0.45rem; align-items:center;";
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "ss-mr-criterion-input";
        inp.value = String(text || "");
        inp.placeholder = "例如：去年就已经反复火过（不是今年刚冒出的冷门工具）";
        inp.style.cssText = "flex:1;";
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn-text";
        delBtn.textContent = "删";
        delBtn.style.cssText = "padding:0.25rem 0.45rem; color:var(--accent-primary); flex-shrink:0;";
        delBtn.addEventListener("click", () => row.remove());
        row.appendChild(inp);
        row.appendChild(delBtn);
        list.appendChild(row);
        if (focusNew) inp.focus();
    }

    function _renderMotifRulesModalData(rules) {
        const data = rules || {};
        const list = document.getElementById("ss-mr-criteria-list");
        if (list) {
            list.innerHTML = "";
            const criteria = Array.isArray(data.evergreen_criteria) ? data.evergreen_criteria : [];
            criteria.forEach((line) => appendMotifRuleCriterionRow(line, false));
        }

        const domWrap = document.getElementById("ss-mr-detail-only-domains");
        if (domWrap) {
            const selected = new Set(
                (Array.isArray(data.auto_detail_only_x_domains) ? data.auto_detail_only_x_domains : [])
                    .map((x) => String(x || "").trim().toLowerCase())
            );
            const doms = state.domains && state.domains.length ? state.domains : [];
            domWrap.innerHTML = doms
                .map((d) => {
                    const checked = selected.has(String(d.id || "").toLowerCase()) ? "checked" : "";
                    return `<label style="display:inline-flex; align-items:center; gap:0.35rem; font-size:0.84rem; cursor:pointer;">
                        <input type="checkbox" class="ss-mr-domain-cb" value="${_esc(d.id)}" ${checked}>
                        <span>${_esc(d.name || d.id)}</span>
                    </label>`;
                })
                .join("");
        }

        const bmEl = document.getElementById("ss-mr-x-bookmarks");
        const lkEl = document.getElementById("ss-mr-x-likes");
        const bvEl = document.getElementById("ss-mr-bench-viral");
        const blEl = document.getElementById("ss-mr-bench-likes");
        if (bmEl) bmEl.value = String(data.auto_x_motif_min_bookmarks ?? 300);
        if (lkEl) lkEl.value = String(data.auto_x_motif_min_likes ?? 1500);
        if (bvEl) bvEl.value = String(data.auto_bench_motif_min_viral ?? 1.5);
        if (blEl) blEl.value = String(data.auto_bench_motif_min_likes ?? 50000);
    }

    async function openMotifRulesModal() {
        const modal = document.getElementById("ss-motif-rules-modal");
        if (!modal) return;
        try {
            const resp = await _api("/api/story-studio/motif-rules");
            _renderMotifRulesModalData(resp.data || {});
            modal.style.display = "flex";
        } catch (err) {
            _toast(`读取母题标准失败: ${err.message}`, "error");
        }
    }

    function closeMotifRulesModal() {
        const modal = document.getElementById("ss-motif-rules-modal");
        if (modal) modal.style.display = "none";
    }

    async function handleSaveMotifRules() {
        const criteria = Array.from(document.querySelectorAll(".ss-mr-criterion-input"))
            .map((inp) => String(inp.value || "").trim())
            .filter(Boolean);
        const detailOnlyDoms = Array.from(document.querySelectorAll(".ss-mr-domain-cb:checked"))
            .map((cb) => String(cb.value || "").trim().toLowerCase())
            .filter(Boolean);
        const payload = {
            evergreen_criteria: criteria,
            auto_detail_only_x_domains: detailOnlyDoms,
            auto_x_motif_min_bookmarks: Number(document.getElementById("ss-mr-x-bookmarks")?.value || 0),
            auto_x_motif_min_likes: Number(document.getElementById("ss-mr-x-likes")?.value || 0),
            auto_bench_motif_min_viral: Number(document.getElementById("ss-mr-bench-viral")?.value || 0),
            auto_bench_motif_min_likes: Number(document.getElementById("ss-mr-bench-likes")?.value || 0),
        };
        try {
            await _api("/api/story-studio/motif-rules", {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            _toast("母题标准已保存，下次拆解立即生效", "success");
            closeMotifRulesModal();
        } catch (err) {
            _toast(`保存母题标准失败: ${err.message}`, "error");
        }
    }

    async function handleResetMotifRules() {
        if (!confirm("确认将长青母题标准与自动入库门槛恢复为默认值吗？")) return;
        try {
            const resp = await _api("/api/story-studio/motif-rules/reset", { method: "POST" });
            _renderMotifRulesModalData(resp.data || {});
            _toast("已恢复默认母题标准", "success");
        } catch (err) {
            _toast(`恢复默认失败: ${err.message}`, "error");
        }
    }

    async function openPrefilledFusion({ frameworkId = 0, materialIds = [], domain = "", customIdea = "" } = {}) {
        if (typeof switchTab === "function") {
            switchTab("story-studio");
        }
        await initOrRefresh();
        if (domain) {
            state.selectedFusionDomain = domain;
            const fusDom = document.getElementById("ss-fusion-domain-filter");
            if (fusDom) fusDom.value = domain;
        }
        (materialIds || []).forEach((mid) => {
            const m = state.materials.find((x) => Number(x.id) === Number(mid));
            if (m && m.asset_kind === "motif") {
                _selectMotifWithDetails(m.id);
            } else if (mid) {
                addMaterialToRecipe(mid);
            }
        });
        switchSubTab("fusion");
        setTimeout(() => {
            renderFusionConfigPanel();
            const fwSel = document.getElementById("ss-fusion-fw-select");
            if (fwSel && frameworkId > 0) {
                fwSel.value = String(frameworkId);
                onFusionFrameworkChanged();
            }
            const ideaEl = document.getElementById("ss-fusion-custom-idea");
            if (ideaEl && customIdea) {
                ideaEl.value = customIdea;
            }
        }, 90);
    }

    window.StoryStudio = {
        initOrRefresh,
        loadSummary,
        loadDomains,
        loadEngines,
        loadBenchmarkWorks,
        loadMaterials,
        switchSubTab,
        jumpToFrameworkDetail,
        jumpToMaterialDetail,
        openPrefilledFusion,
    };
})();
