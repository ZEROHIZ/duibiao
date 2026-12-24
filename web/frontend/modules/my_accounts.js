/**
 * web/frontend/modules/my_accounts.js
 * 核心职责：管理极简「中央选题与多号成稿库」全流程交互界面：
 * 1. 左栏按内容模式/分类切换选题池，顶部仅保留「库名、平台、分类、模式、1行方向/红线补充、绑定对标源」。
 * 2. 中间选题池支持 pending / saved / viral / all / ignored 筛选，一键结合 70%对标 + 30%热点生成选题，
 *    卡片清晰呈现策略/成稿/素材语义标签、给谁看/痛点/解决速览、前3秒钩子与热点/对标引用来源。
 * 3. 右侧工坊整合：6维选题立项详情 + 效果反馈 (正常/🔥已爆/❄️扑街) + 🌱爆款延伸裂变 + 1选题→N账号多版本成稿，
 *    支持下拉选择已蒸馏对标博主 (含 SKILL.md + 逐字稿) 作说话口吻，并叠加 1 行防克隆身份覆盖。
 */

let _myAccControlsBound = false;
let _myAccountsList = [];
let _allBenchmarkBloggers = [];
let _allXLists = [];
let _accountModesList = [];
let _voiceBloggersList = [];
let _activeAccountId = null;
let _activeCategoryFilter = "all";
let _activeTopicStatus = "pending"; // pending | saved | viral | all | ignored
let _isCreatingNewAccount = false;
let _hasUnsavedChanges = false;
let _currentPromptPackText = "";
let _currentPromptPackFilename = "prompt-pack.md";
let _currentTopicsMap = new Map();
let _selectedTopicId = null;
let _selectedScriptId = null;
let _isComposingNewScript = false;
let _activeStageTab = "script"; // script | notes
let _currentScriptExportMarkdown = "";
let _currentScriptExportFilename = "ready-script.md";

function _accEsc(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function _renderMd(mdText) {
    const raw = String(mdText || "");
    if (typeof marked !== "undefined" && typeof marked.parse === "function") {
        return marked.parse(raw);
    }
    return _accEsc(raw).replace(/\n/g, "<br>");
}

function _strategyClass(strategy) {
    if (!strategy) return "";
    if (strategy.includes("延伸")) return "is-viral";
    if (strategy.includes("故事")) return "is-story";
    if (strategy.includes("热点")) return "is-hotspot";
    if (strategy.includes("评论")) return "is-comment";
    return "";
}

function _getSelectedEngine() {
    const el = document.getElementById("my-acc-engine-select");
    return el && el.value === "api" ? "api" : "cli";
}

function _setDirty(isDirty) {
    _hasUnsavedChanges = !!isDirty;
    const dot = document.getElementById("my-acc-dirty-dot");
    if (dot) dot.style.display = _hasUnsavedChanges ? "inline-block" : "none";
}

function _getActiveAccount() {
    return _myAccountsList.find((a) => Number(a.id) === Number(_activeAccountId)) || null;
}

function _renderAccountModeSelect(selectedModeId) {
    const sel = document.getElementById("my-acc-input-mode");
    if (!sel) return;
    if (!_accountModesList.length) {
        sel.innerHTML = '<option value="knowledge_private">工具测评 / 实操攻略</option>';
        return;
    }
    sel.innerHTML = _accountModesList
        .map((m) => `<option value="${_accEsc(m.id)}">${_accEsc(m.label || m.id)}</option>`)
        .join("");
    const targetId = _accountModesList.some((m) => m.id === selectedModeId)
        ? selectedModeId
        : _accountModesList[0].id;
    sel.value = targetId;
}

function _populateVoiceBloggerSelect(selectEl, preferredId = null) {
    if (!selectEl) return;
    const currentVal = preferredId !== null ? Number(preferredId) : Number(selectEl.value || 0);
    const options = ['<option value="0">自然真人母稿（不套用对标口吻）</option>'];
    (_voiceBloggersList || []).forEach((b) => {
        const skillTag = b.has_skill_md ? "含SKILL.md" : "待蒸馏";
        const trTag = Number(b.valid_transcript_count || 0) > 0
            ? `${b.valid_transcript_count}篇逐字稿`
            : "无逐字稿";
        const catTag = b.category ? ` · ${b.category}` : "";
        options.push(
            `<option value="${Number(b.id)}">${_accEsc(b.name)}${_accEsc(catTag)} (${skillTag} · ${trTag})</option>`
        );
    });
    selectEl.innerHTML = options.join("");
    const exists = _voiceBloggersList.some((b) => Number(b.id) === currentVal);
    selectEl.value = currentVal > 0 && exists ? String(currentVal) : "0";
}

function _refreshAllVoiceBloggerSelects() {
    _populateVoiceBloggerSelect(document.getElementById("stage-new-voice-blogger"));
    _populateVoiceBloggerSelect(document.getElementById("stage-revise-voice-blogger"));
}

function _updateStatusTabsUI() {
    document.querySelectorAll("#my-acc-status-tabs [data-acc-status]").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-acc-status") === _activeTopicStatus);
    });
}

function _updateStageTabUI() {
    document.querySelectorAll("#stage-tab-bar [data-stage-tab]").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-stage-tab") === _activeStageTab);
    });
    document.querySelectorAll("#stage-script-ready [data-stage-pane]").forEach((pane) => {
        pane.style.display = pane.getAttribute("data-stage-pane") === _activeStageTab ? "block" : "none";
    });
}

function _bindMyAccountsControlsOnce() {
    if (_myAccControlsBound) return;
    _myAccControlsBound = true;

    document.getElementById("btn-my-acc-new")?.addEventListener("click", () => {
        _enterNewAccountMode(false);
    });

    document.getElementById("btn-my-acc-save")?.addEventListener("click", _handleSaveAccountForm);
    document.getElementById("btn-my-acc-delete")?.addEventListener("click", _handleDeleteActiveAccount);
    document.getElementById("btn-my-acc-generate")?.addEventListener("click", _handleGenerateTopics);

    document.getElementById("btn-my-acc-toggle-bloggers")?.addEventListener("click", () => {
        const drawer = document.getElementById("my-acc-blogger-drawer");
        if (!drawer) return;
        const willShow = drawer.style.display === "none";
        drawer.style.display = willShow ? "block" : "none";
        if (willShow) {
            document.getElementById("my-acc-blogger-search")?.focus();
        }
    });

    document.getElementById("my-acc-blogger-search")?.addEventListener("input", () => {
        _renderBloggerCheckboxList(_getCheckedBloggerIds());
    });

    [
        "my-acc-input-name",
        "my-acc-input-platform",
        "my-acc-input-category",
        "my-acc-input-mode",
        "my-acc-input-direction",
        "my-acc-input-auto",
        "my-acc-input-auto-draft-top",
    ].forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        const evt = el.tagName === "SELECT" || el.type === "checkbox" ? "change" : "input";
        el.addEventListener(evt, () => _setDirty(true));
    });

    // 状态过滤按钮组 (待领 / 已领用 / 已爆 / 全部 / 已忽略)
    document.getElementById("my-acc-status-tabs")?.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-acc-status]");
        if (!btn) return;
        _activeTopicStatus = btn.getAttribute("data-acc-status") || "pending";
        _updateStatusTabsUI();
        if (_activeAccountId) {
            _loadAccountTopics(_activeAccountId);
        }
    });

    // 成稿 / 注意事项 Tab 切换
    document.getElementById("stage-tab-bar")?.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-stage-tab]");
        if (!btn) return;
        _activeStageTab = btn.getAttribute("data-stage-tab") || "script";
        _updateStageTabUI();
    });

    // 发后效果反馈切换按钮
    document.getElementById("stage-feedback-bar")?.addEventListener("click", (e) => {
        const perfBtn = e.target.closest("[data-perf-status]");
        if (perfBtn && _selectedTopicId) {
            const perf = perfBtn.getAttribute("data-perf-status") || "normal";
            const notes = (document.getElementById("stage-feedback-notes")?.value || "").trim();
            _saveTopicFeedback(_selectedTopicId, perf, notes);
        }
    });

    document.getElementById("btn-stage-save-feedback")?.addEventListener("click", () => {
        if (!_selectedTopicId) return;
        const activeBtn = document.querySelector("#stage-feedback-bar [data-perf-status].active");
        const perf = activeBtn ? activeBtn.getAttribute("data-perf-status") : "normal";
        const notes = (document.getElementById("stage-feedback-notes")?.value || "").trim();
        _saveTopicFeedback(_selectedTopicId, perf, notes);
    });

    document.getElementById("btn-stage-extend-viral")?.addEventListener("click", () => {
        const drawer = document.getElementById("stage-extend-drawer");
        if (!drawer) return;
        const willOpen = drawer.style.display === "none";
        drawer.style.display = willOpen ? "block" : "none";
        if (willOpen) {
            document.getElementById("stage-extend-hint")?.focus();
        }
    });

    document.getElementById("btn-stage-confirm-extend")?.addEventListener("click", () => {
        if (_selectedTopicId) {
            _handleExtendViralTopic(_selectedTopicId);
        }
    });

    // 切换成稿版本芯片
    document.getElementById("stage-version-chips")?.addEventListener("click", (e) => {
        const chip = e.target.closest("[data-script-id]");
        if (!chip || !_selectedTopicId) return;
        _selectedScriptId = Number(chip.getAttribute("data-script-id"));
        _isComposingNewScript = false;
        const topic = _currentTopicsMap.get(Number(_selectedTopicId));
        if (topic) _renderScriptStage(topic);
    });

    document.getElementById("btn-stage-open-new-script")?.addEventListener("click", () => {
        if (!_selectedTopicId) return;
        _isComposingNewScript = true;
        const topic = _currentTopicsMap.get(Number(_selectedTopicId));
        if (topic) _renderScriptStage(topic);
    });

    document.getElementById("btn-stage-cancel-new")?.addEventListener("click", () => {
        _isComposingNewScript = false;
        const topic = _currentTopicsMap.get(Number(_selectedTopicId));
        if (topic) _renderScriptStage(topic);
    });

    // 新建一版成稿提交
    document.getElementById("btn-stage-produce-new")?.addEventListener("click", () => {
        if (!_selectedTopicId) return;
        const claimerName = (document.getElementById("stage-new-claimer")?.value || "").trim();
        const angleHint = (document.getElementById("stage-new-angle")?.value || "").trim();
        const voiceBloggerId = Number(document.getElementById("stage-new-voice-blogger")?.value || 0);
        const personaOverride = (document.getElementById("stage-new-persona-override")?.value || "").trim();
        const adProductHint = (document.getElementById("stage-new-ad-hint")?.value || "").trim();
        const btn = document.getElementById("btn-stage-produce-new");
        _handleProduceTopicScript(_selectedTopicId, btn, {
            scriptId: null,
            claimerName,
            angleHint,
            voiceBloggerId,
            personaOverride,
            adProductHint,
            revisionFeedback: "",
        });
    });

    // 修订当前成稿版本
    document.getElementById("btn-stage-revise")?.addEventListener("click", () => {
        if (!_selectedTopicId) return;
        const voiceBloggerId = Number(document.getElementById("stage-revise-voice-blogger")?.value || 0);
        const angleHint = (document.getElementById("stage-revise-angle")?.value || "").trim();
        const personaOverride = (document.getElementById("stage-revise-persona-override")?.value || "").trim();
        const adProductHint = (document.getElementById("stage-ad-product-hint")?.value || "").trim();
        const revisionFeedback = (document.getElementById("stage-revision-feedback")?.value || "").trim();
        const btn = document.getElementById("btn-stage-revise");
        _handleProduceTopicScript(_selectedTopicId, btn, {
            scriptId: _selectedScriptId || null,
            angleHint,
            voiceBloggerId,
            personaOverride,
            adProductHint,
            revisionFeedback,
        });
    });

    document.getElementById("btn-stage-delete-script")?.addEventListener("click", () => {
        if (_selectedScriptId) {
            _handleDeleteScriptVersion(_selectedScriptId);
        }
    });

    document.getElementById("btn-stage-prompt-pack")?.addEventListener("click", () => {
        if (_selectedTopicId) _openPromptPackModal(_selectedTopicId, false);
    });

    document.getElementById("btn-stage-copy-script")?.addEventListener("click", () => {
        if (!_currentScriptExportMarkdown) return;
        navigator.clipboard.writeText(_currentScriptExportMarkdown).then(() => {
            showToast("完整终稿与制作注意事项已复制", "success");
        });
    });

    document.getElementById("btn-stage-download-script")?.addEventListener("click", () => {
        if (!_currentScriptExportMarkdown) return;
        const blob = new Blob([_currentScriptExportMarkdown], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = _currentScriptExportFilename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
    });

    // Prompt Pack Modal
    document.getElementById("btn-close-prompt-pack")?.addEventListener("click", _closePromptPackModal);
    document.getElementById("modal-prompt-pack")?.addEventListener("click", (e) => {
        if (e.target.id === "modal-prompt-pack") _closePromptPackModal();
    });
    document.getElementById("btn-copy-prompt-pack")?.addEventListener("click", () => {
        if (!_currentPromptPackText) return;
        navigator.clipboard.writeText(_currentPromptPackText).then(() => {
            showToast("完整创作提示词包已复制到剪贴板", "success");
        });
    });
    document.getElementById("btn-download-prompt-pack")?.addEventListener("click", () => {
        if (!_currentPromptPackText) return;
        const blob = new Blob([_currentPromptPackText], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = _currentPromptPackFilename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
    });
}

async function loadMyAccountsPageData() {
    _bindMyAccountsControlsOnce();
    try {
        const [accRes, blogRes, modeRes, voiceBlogRes, xListRes] = await Promise.all([
            fetch(`${API_BASE}/api/my-accounts?t=${Date.now()}`),
            fetch(`${API_BASE}/api/bloggers?t=${Date.now()}`),
            fetch(`${API_BASE}/api/my-accounts/modes?t=${Date.now()}`),
            fetch(`${API_BASE}/api/my-accounts/voice-bloggers?t=${Date.now()}`),
            fetch(`${API_BASE}/api/x-lists?t=${Date.now()}`).catch(() => ({ ok: false })),
        ]);
        const accData = await accRes.json();
        const blogData = await blogRes.json();
        const modeData = modeRes.ok ? await modeRes.json() : { modes: [] };
        const voiceBlogData = voiceBlogRes.ok ? await voiceBlogRes.json() : { bloggers: [] };
        const xListData = xListRes && xListRes.ok ? await xListRes.json() : { lists: [] };

        _myAccountsList = Array.isArray(accData.accounts) ? accData.accounts : [];
        _allBenchmarkBloggers = Array.isArray(blogData) ? blogData : (blogData.bloggers || []);
        _allXLists = Array.isArray(xListData.lists) ? xListData.lists : [];
        _accountModesList = Array.isArray(modeData.modes) ? modeData.modes : [];
        _voiceBloggersList = Array.isArray(voiceBlogData.bloggers) ? voiceBlogData.bloggers : [];

        _refreshAllVoiceBloggerSelects();
        _renderCategoryFilterBar();
        _renderSessionSidebar();

        if (_myAccountsList.length > 0 && !_isCreatingNewAccount) {
            const target = _myAccountsList.find((a) => Number(a.id) === Number(_activeAccountId)) || _myAccountsList[0];
            await _selectAccountPool(target.id);
        } else if (!_myAccountsList.length) {
            _enterNewAccountMode(true);
        }
    } catch (e) {
        console.error("加载中央选题库失败:", e);
        showToast("加载中央选题库数据失败", "error");
    }
}

async function _selectAccountPool(accountId) {
    const acc = _myAccountsList.find((a) => Number(a.id) === Number(accountId));
    if (!acc) return;
    _isCreatingNewAccount = false;
    _activeAccountId = acc.id;
    _selectedTopicId = null;
    _selectedScriptId = null;
    _isComposingNewScript = false;

    _renderSessionSidebar();
    _populatePoolForm(acc);
    await _loadAccountTopics(acc.id);
}

function _enterNewAccountMode(isFirstSetup = false) {
    _isCreatingNewAccount = true;
    _activeAccountId = null;
    _selectedTopicId = null;
    _selectedScriptId = null;
    _isComposingNewScript = false;
    _currentTopicsMap.clear();
    _renderSessionSidebar();

    const editIdEl = document.getElementById("my-acc-edit-id");
    if (editIdEl) editIdEl.value = "";
    const nameEl = document.getElementById("my-acc-input-name");
    if (nameEl) nameEl.value = isFirstSetup ? "我的 AI 干货母库" : "";
    const platEl = document.getElementById("my-acc-input-platform");
    if (platEl) platEl.value = "抖音";
    const catEl = document.getElementById("my-acc-input-category");
    if (catEl) catEl.value = "";
    _renderAccountModeSelect("knowledge_private");

    const dirEl = document.getElementById("my-acc-input-direction");
    if (dirEl) dirEl.value = "";
    _renderProfileFields({});
    _showProfileFeedback("");
    _bindProfileModeUI();
    _setProfileViewMode("simple");
    const autoEl = document.getElementById("my-acc-input-auto");
    if (autoEl) autoEl.checked = false;
    const autoDraftEl = document.getElementById("my-acc-input-auto-draft-top");
    if (autoDraftEl) autoDraftEl.value = "0";
    const delBtn = document.getElementById("btn-my-acc-delete");
    if (delBtn) delBtn.style.display = "none";

    _renderBloggerCheckboxList([]);
    _renderBoundBloggerChips();
    const drawer = document.getElementById("my-acc-blogger-drawer");
    if (drawer) drawer.style.display = "block";
    _setDirty(false);

    _updateTopicTabCounts({ pending: 0, saved: 0, viral: 0, ignored: 0 });
    const listEl = document.getElementById("my-acc-topics-list");
    if (listEl) {
        listEl.innerHTML = '<div style="padding: 1.5rem 1rem; text-align: center; color: var(--ink-tertiary); font-size: 0.84rem;">请先勾选 1~4 位对标博主并点击右上角「💾 保存」，即可开始生成选题并写多账号终稿。</div>';
    }
    _renderScriptStage(null);
    nameEl?.focus();
}

function _getNormalizedCategory(acc) {
    return (acc?.category || "").trim() || "未分类";
}

function _renderCategoryFilterBar() {
    const bar = document.getElementById("my-acc-cat-filter");
    if (!bar) return;
    const counts = new Map();
    _myAccountsList.forEach((a) => {
        const cat = _getNormalizedCategory(a);
        counts.set(cat, (counts.get(cat) || 0) + 1);
    });
    const pills = [
        `<button type="button" class="my-acc-cat-pill ${_activeCategoryFilter === "all" ? "active" : ""}" data-cat-filter="all">全部 (${_myAccountsList.length})</button>`,
    ];
    Array.from(counts.entries()).forEach(([cat, cnt]) => {
        const active = _activeCategoryFilter === cat ? "active" : "";
        pills.push(
            `<button type="button" class="my-acc-cat-pill ${active}" data-cat-filter="${_accEsc(cat)}">${_accEsc(cat)} (${cnt})</button>`
        );
    });
    bar.innerHTML = pills.join("");
    bar.onclick = (e) => {
        const btn = e.target.closest("[data-cat-filter]");
        if (!btn) return;
        _activeCategoryFilter = btn.getAttribute("data-cat-filter") || "all";
        _renderCategoryFilterBar();
        _renderSessionSidebar();
    };
}

function _renderSessionSidebar() {
    const listEl = document.getElementById("my-acc-session-list");
    if (!listEl) return;
    const filtered = _myAccountsList.filter((a) =>
        _activeCategoryFilter === "all" ? true : _getNormalizedCategory(a) === _activeCategoryFilter
    );
    if (!filtered.length) {
        listEl.innerHTML = '<div style="padding: 1rem; color: var(--ink-tertiary); font-size: 0.8rem; text-align: center;">暂无选题库，点击上方「+ 新建选题库」。</div>';
        return;
    }

    listEl.innerHTML = filtered
        .map((acc) => {
            const isActive = !_isCreatingNewAccount && Number(acc.id) === Number(_activeAccountId);
            const cnt = acc.topic_counts || {};
            const modeTag = acc.account_mode === "drama_ad" ? "剧情" : acc.account_mode === "general" ? "通用" : "干货";
            return `
            <div class="my-acc-session-item ${isActive ? "active" : ""}" data-acc-id="${acc.id}">
                <div class="my-acc-session-title">${_accEsc(acc.name)}</div>
                <div class="my-acc-session-meta">
                    <span>${_accEsc(acc.platform)} · ${_accEsc(modeTag)}</span>
                    <span>待${cnt.pending || 0} / 爆${cnt.viral || 0}</span>
                </div>
            </div>`;
        })
        .join("");

    listEl.onclick = (e) => {
        const item = e.target.closest("[data-acc-id]");
        if (!item) return;
        const aid = Number(item.getAttribute("data-acc-id"));
        if (aid) _selectAccountPool(aid);
    };
}

const PROFILE_SCHEMA_GROUPS_UI = [
    {
        key: "positioning",
        title: "核心定位与变现（7 项）",
        fields: [
            ["seed_idea", "原始灵感构想"],
            ["niche_positioning", "核心赛道与一句话定位"],
            ["target_audience", "核心目标人群画像"],
            ["audience_pain_points", "人群深层痛点与情绪缺口"],
            ["persona_identity", "出镜人设与信任背书"],
            ["monetization_path", "核心变现路径与钩子产品"],
            ["content_redlines", "不可触碰红线与避雷禁区"],
        ],
    },
    {
        key: "visual",
        title: "视觉锤与听觉锤（7 项）",
        fields: [
            ["content_carrier", "核心内容载体与出镜形式"],
            ["visual_tone", "画面基调与光影配色"],
            ["camera_framing", "景别构图与镜头运动"],
            ["subtitle_style", "字幕与花字包装规范"],
            ["cover_design", "封面构图与点击率公式"],
            ["visual_hammer", "视觉锤（超级视觉符号）"],
            ["audio_hammer", "听觉锤（BGM节奏与专属口头禅）"],
        ],
    },
    {
        key: "voice",
        title: "语言人格与节奏（5 项）",
        fields: [
            ["language_style", "语言人格与说话颗粒度"],
            ["opening_hook_formula", "前3秒黄金开头套路"],
            ["narrative_rhythm", "正文叙事结构与剪辑节奏"],
            ["differentiation_moat", "对标差异化切口"],
            ["cta_interaction_design", "结尾收口与评论区互动设计"],
        ],
    },
];

let _profileViewMode = "simple"; // simple | full
let _currentProfileSchema = {};

function _countFilledProfileFields(schema) {
    if (!schema || typeof schema !== "object") return 0;
    let cnt = 0;
    PROFILE_SCHEMA_GROUPS_UI.forEach((g) => {
        g.fields.forEach(([fk]) => {
            if (String(schema[fk] || "").trim()) cnt += 1;
        });
    });
    return cnt;
}

function _hasExtendedProfileFields(schema) {
    if (!schema || typeof schema !== "object") return false;
    return PROFILE_SCHEMA_GROUPS_UI.some((g) =>
        g.fields.some(([fk]) => fk !== "niche_positioning" && String(schema[fk] || "").trim())
    );
}

function _setProfileViewMode(mode) {
    _profileViewMode = mode === "full" ? "full" : "simple";
    document.querySelectorAll(".my-acc-mode-tab[data-profile-mode]").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-profile-mode") === _profileViewMode);
    });
    const panel = document.getElementById("my-acc-profile-panel");
    if (panel) panel.style.display = _profileViewMode === "full" ? "flex" : "none";
}

function _renderProfileFields(schema) {
    _currentProfileSchema = schema && typeof schema === "object" ? { ...schema } : {};
    const wrap = document.getElementById("my-acc-profile-fields");
    const cntEl = document.getElementById("my-acc-profile-count");
    if (cntEl) cntEl.textContent = `已填 ${_countFilledProfileFields(_currentProfileSchema)}/19`;
    if (!wrap) return;

    wrap.innerHTML = PROFILE_SCHEMA_GROUPS_UI.map(
        (g) => `
        <div class="my-acc-profile-group">
            <div class="my-acc-profile-group-title">${_accEsc(g.title)}</div>
            <div class="my-acc-profile-grid">
                ${g.fields
                .map(
                    ([fk, label]) => `
                    <label class="my-acc-profile-field">
                        <span>${_accEsc(label)}</span>
                        <input type="text" data-profile-key="${_accEsc(fk)}" value="${_accEsc(_currentProfileSchema[fk] || "")}" placeholder="点击上方「AI 反推定位」自动生成或手填" />
                    </label>`
                )
                .join("")}
            </div>
        </div>`
    ).join("");

    wrap.querySelectorAll("[data-profile-key]").forEach((inp) => {
        inp.addEventListener("input", () => {
            const k = inp.getAttribute("data-profile-key");
            if (!k) return;
            _currentProfileSchema[k] = inp.value;
            if (k === "niche_positioning") {
                const dirEl = document.getElementById("my-acc-input-direction");
                if (dirEl && !dirEl.value.trim()) dirEl.value = inp.value;
            }
            if (cntEl) cntEl.textContent = `已填 ${_countFilledProfileFields(_currentProfileSchema)}/19`;
            _setDirty(true);
        });
    });
}

function _collectProfileSchemaForSave(direction) {
    const schema = { ..._currentProfileSchema };
    document.querySelectorAll("#my-acc-profile-fields [data-profile-key]").forEach((inp) => {
        const k = inp.getAttribute("data-profile-key");
        if (k) schema[k] = inp.value.trim();
    });
    if (direction) {
        schema.niche_positioning = schema.niche_positioning || direction;
    }
    const cleaned = {};
    Object.keys(schema).forEach((k) => {
        const v = String(schema[k] || "").trim();
        if (v) cleaned[k] = v;
    });
    return cleaned;
}

function _showProfileFeedback(html, isWarn = false) {
    const fb = document.getElementById("my-acc-profile-feedback");
    if (!fb) return;
    if (!html) {
        fb.style.display = "none";
        fb.innerHTML = "";
        return;
    }
    fb.className = `my-acc-profile-feedback ${isWarn ? "is-warn" : ""}`;
    fb.innerHTML = html;
    fb.style.display = "block";
}

async function _handleAIDraftProfile() {
    const btn = document.getElementById("btn-my-acc-ai-draft");
    const ref_bloggers = _getCheckedBloggerIds();
    const seed_idea = (document.getElementById("my-acc-input-direction")?.value || "").trim();
    const name = (document.getElementById("my-acc-input-name")?.value || "").trim();
    const platform = (document.getElementById("my-acc-input-platform")?.value || "抖音").trim();
    const category = (document.getElementById("my-acc-input-category")?.value || "").trim();
    const account_mode = (document.getElementById("my-acc-input-mode")?.value || "knowledge_private").trim();

    if (!ref_bloggers.length && !seed_idea && !name) {
        showToast("请先勾选至少 1 位对标博主，或先填一行「方向/红线」", "warning");
        return;
    }

    const engVal = (document.getElementById("my-acc-engine-select")?.value || "cli").trim().toLowerCase();
    const engine = engVal === "api" ? "api" : "cli";
    const origText = btn ? btn.textContent : "✨ AI 反推定位";
    if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ 正在反推...";
    }
    _showProfileFeedback("正在依据当前内容模式、对标作品与方向构想生成 19 维定位档案...");

    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/ai-draft-profile`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                name,
                platform,
                category,
                account_mode,
                seed_idea,
                ref_bloggers,
                existing_profile: _collectProfileSchemaForSave(seed_idea),
                target_group: "all",
                draft_mode: "auto",
                engine,
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);

        const nextSchema = data.profile_schema || {};
        _renderProfileFields(nextSchema);
        _setProfileViewMode("full");
        const dirEl = document.getElementById("my-acc-input-direction");
        if (dirEl && !dirEl.value.trim() && nextSchema.niche_positioning) {
            dirEl.value = nextSchema.niche_positioning;
        }
        const warnList = Array.isArray(data.dossier_warnings) ? data.dossier_warnings : [];
        const notes = [];
        if (data.ai_critique_notes) notes.push(`<strong>总编锐评：</strong>${_accEsc(data.ai_critique_notes)}`);
        if (warnList.length) notes.push(`<strong>提醒：</strong>${warnList.map(_accEsc).join("；")}`);
        notes.push("<span>（草稿已回填到下方表单，请检查后点上方「保存」入库）</span>");
        _showProfileFeedback(notes.join("<br>"), warnList.length > 0);
        _setDirty(true);
        showToast(`已生成 ${(data.updated_keys || []).length} 项定位档案草稿，请核对后保存`, "success");
    } catch (e) {
        _showProfileFeedback(`反推失败：${_accEsc(e.message)}`, true);
        showToast(`AI 反推失败：${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = origText;
        }
    }
}

function _bindProfileModeUI() {
    document.querySelectorAll(".my-acc-mode-tab[data-profile-mode]").forEach((btn) => {
        if (btn.dataset.bound === "1") return;
        btn.dataset.bound = "1";
        btn.addEventListener("click", () => {
            _setProfileViewMode(btn.getAttribute("data-profile-mode") || "simple");
        });
    });
    const draftBtn = document.getElementById("btn-my-acc-ai-draft");
    if (draftBtn && draftBtn.dataset.bound !== "1") {
        draftBtn.dataset.bound = "1";
        draftBtn.addEventListener("click", _handleAIDraftProfile);
    }
    const clearBtn = document.getElementById("btn-my-acc-clear-profile");
    if (clearBtn && clearBtn.dataset.bound !== "1") {
        clearBtn.dataset.bound = "1";
        clearBtn.addEventListener("click", () => {
            if (!confirm("确定清空当前 19 维定位档案草稿？（点保存后生效）")) return;
            _renderProfileFields({});
            _showProfileFeedback("");
            _setDirty(true);
        });
    }
}

function _populatePoolForm(acc) {
    document.getElementById("my-acc-edit-id").value = String(acc.id || "");
    document.getElementById("my-acc-input-name").value = acc.name || "";
    document.getElementById("my-acc-input-platform").value = acc.platform || "抖音";
    document.getElementById("my-acc-input-category").value = acc.category || "";
    _renderAccountModeSelect(acc.account_mode || "knowledge_private");

    const dir = (acc.positioning || acc.profile_schema?.niche_positioning || "").trim();
    const dirEl = document.getElementById("my-acc-input-direction");
    if (dirEl) dirEl.value = dir;

    const schema = acc.profile_schema && typeof acc.profile_schema === "object" ? acc.profile_schema : {};
    _renderProfileFields(schema);
    _showProfileFeedback("");
    _bindProfileModeUI();
    _setProfileViewMode(_hasExtendedProfileFields(schema) ? "full" : "simple");

    const autoEl = document.getElementById("my-acc-input-auto");
    if (autoEl) autoEl.checked = !!acc.auto_generate;
    const autoDraftEl = document.getElementById("my-acc-input-auto-draft-top");
    if (autoDraftEl) autoDraftEl.value = String(acc.auto_draft_top_n ?? 0);

    const delBtn = document.getElementById("btn-my-acc-delete");
    if (delBtn) delBtn.style.display = "inline-block";

    _renderBloggerCheckboxList(acc.ref_bloggers || []);
    _renderXListCheckboxList(acc.ref_x_lists || []);
    _renderBoundBloggerChips();
    const drawer = document.getElementById("my-acc-blogger-drawer");
    if (drawer) drawer.style.display = ((acc.ref_bloggers || []).length || (acc.ref_x_lists || []).length) ? "none" : "block";
    _setDirty(false);
}

function _getCheckedBloggerIds() {
    const ids = [];
    document.querySelectorAll("#my-acc-blogger-checkboxes input[type='checkbox']:checked").forEach((cb) => {
        const val = Number(cb.value);
        if (val > 0) ids.push(val);
    });
    return ids;
}

function _getCheckedXListIds() {
    const ids = [];
    document.querySelectorAll("#my-acc-xlist-checkboxes input[type='checkbox']:checked").forEach((cb) => {
        const val = String(cb.value || "").trim();
        if (val) ids.push(val);
    });
    return ids;
}

function _renderXListCheckboxList(selectedIds) {
    const wrap = document.getElementById("my-acc-xlist-checkboxes");
    if (!wrap) return;
    const selSet = new Set((selectedIds || []).map((x) => String(x)));
    const source = _allXLists || [];
    if (!source.length) {
        wrap.innerHTML = '<div style="font-size: 0.76rem; color: var(--ink-tertiary); padding: 0.3rem;">暂无 X List，可先到「X 海外情报」页添加</div>';
        return;
    }
    wrap.innerHTML = source
        .map((xl) => {
            const lid = String(xl.list_id || "");
            const checked = selSet.has(lid) ? "checked" : "";
            return `
            <label class="my-acc-blogger-option ${checked ? "is-checked" : ""}">
                <input type="checkbox" value="${_accEsc(lid)}" ${checked} />
                <span>🌐 ${_accEsc(xl.name || lid)} <small style="color:var(--ink-tertiary);">(${xl.tweet_count || 0}推文 · ${xl.signal_count || 0}高信号)</small></span>
            </label>`;
        })
        .join("");
    wrap.onchange = () => {
        _renderXListCheckboxList(_getCheckedXListIds());
        _renderBoundBloggerChips();
        _setDirty(true);
    };
}

function _renderBoundBloggerChips() {
    const box = document.getElementById("my-acc-bound-chips");
    if (!box) return;
    const checkedIds = _getCheckedBloggerIds();
    const checkedXIds = _getCheckedXListIds();
    if (!checkedIds.length && !checkedXIds.length) {
        box.innerHTML = '<span style="font-size: 0.76rem; color: var(--accent-primary);">⚠️ 尚未绑定对标源，请点击右侧「🎯 管理对标博主」勾选博主或 X List</span>';
        return;
    }

    const activeAcc = _getActiveAccount();
    const detailMap = new Map();
    if (activeAcc && Array.isArray(activeAcc.ref_bloggers_detail)) {
        activeAcc.ref_bloggers_detail.forEach((b) => detailMap.set(Number(b.id), b));
    }
    const vbMap = new Map(_voiceBloggersList.map((b) => [Number(b.id), b]));
    const xlMap = new Map(_allXLists.map((xl) => [String(xl.list_id), xl]));

    const bloggerHtml = checkedIds
        .map((bid) => {
            const b = detailMap.get(bid) || vbMap.get(bid) || _allBenchmarkBloggers.find((x) => Number(x.id) === bid);
            const name = b ? b.name : `#${bid}`;
            const vb = vbMap.get(bid);
            const hasSkill = vb ? vb.has_skill_md : !!(b && b.has_skill_md);
            const skillBadge = hasSkill ? " · SKILL✓" : " · 仅笔记";
            return `
            <span class="my-acc-bound-chip">
                <span>${_accEsc(name)}${skillBadge}</span>
                <button type="button" data-remove-blogger="${bid}" title="移除该对标">×</button>
            </span>`;
        })
        .join("");

    const xListHtml = checkedXIds
        .map((xid) => {
            const xl = xlMap.get(xid);
            const name = xl ? xl.name : xid;
            return `
            <span class="my-acc-bound-chip" style="border-color: var(--border-accent); color: var(--accent-primary);">
                <span>🌐 X · ${_accEsc(name)}</span>
                <button type="button" data-remove-xlist="${_accEsc(xid)}" title="移除该 X List">×</button>
            </span>`;
        })
        .join("");

    box.innerHTML = bloggerHtml + xListHtml;

    box.onclick = (e) => {
        const btnX = e.target.closest("[data-remove-xlist]");
        if (btnX) {
            const rxid = String(btnX.getAttribute("data-remove-xlist") || "");
            const nextX = _getCheckedXListIds().filter((id) => id !== rxid);
            _renderXListCheckboxList(nextX);
            _renderBoundBloggerChips();
            _setDirty(true);
            return;
        }
        const btn = e.target.closest("[data-remove-blogger]");
        if (!btn) return;
        const rid = Number(btn.getAttribute("data-remove-blogger"));
        const nextIds = _getCheckedBloggerIds().filter((id) => id !== rid);
        _renderBloggerCheckboxList(nextIds);
        _renderBoundBloggerChips();
        _setDirty(true);
    };
}

function _renderBloggerCheckboxList(selectedIds) {
    const wrap = document.getElementById("my-acc-blogger-checkboxes");
    if (!wrap) return;
    const kw = (document.getElementById("my-acc-blogger-search")?.value || "").trim().toLowerCase();
    const selSet = new Set((selectedIds || []).map((x) => Number(x)));
    const source = _allBenchmarkBloggers || [];

    const filtered = source.filter((b) => {
        if (!kw) return true;
        return (
            String(b.name || "").toLowerCase().includes(kw) ||
            String(b.category || "").toLowerCase().includes(kw) ||
            String(b.platform || "").toLowerCase().includes(kw)
        );
    });

    if (!filtered.length) {
        wrap.innerHTML = '<div style="font-size: 0.78rem; color: var(--ink-tertiary); padding: 0.4rem;">未找到匹配的对标博主</div>';
        return;
    }

    wrap.innerHTML = filtered
        .map((b) => {
            const bid = Number(b.id);
            const checked = selSet.has(bid) ? "checked" : "";
            return `
            <label class="my-acc-blogger-option ${checked ? "is-checked" : ""}">
                <input type="checkbox" value="${bid}" ${checked} />
                <span>${_accEsc(b.name)} <small style="color:var(--ink-tertiary);">(${_accEsc(b.platform || "")}${b.category ? " · " + _accEsc(b.category) : ""})</small></span>
            </label>`;
        })
        .join("");

    wrap.onchange = () => {
        _renderBloggerCheckboxList(_getCheckedBloggerIds());
        _renderBoundBloggerChips();
        _setDirty(true);
    };
}

async function _handleSaveAccountForm() {
    const name = (document.getElementById("my-acc-input-name")?.value || "").trim();
    const platform = (document.getElementById("my-acc-input-platform")?.value || "抖音").trim();
    const category = (document.getElementById("my-acc-input-category")?.value || "").trim();
    const account_mode = (document.getElementById("my-acc-input-mode")?.value || "knowledge_private").trim();
    const direction = (document.getElementById("my-acc-input-direction")?.value || "").trim();
    const ref_bloggers = _getCheckedBloggerIds();
    const ref_x_lists = _getCheckedXListIds();
    const auto_generate = !!document.getElementById("my-acc-input-auto")?.checked;
    const auto_draft_top_n = Number(document.getElementById("my-acc-input-auto-draft-top")?.value || 0);

    if (!name) {
        showToast("请先输入选题库名称", "warning");
        document.getElementById("my-acc-input-name")?.focus();
        return;
    }

    const editId = (document.getElementById("my-acc-edit-id")?.value || "").trim();
    const isEdit = !!editId;
    const url = isEdit ? `${API_BASE}/api/my-accounts/${editId}` : `${API_BASE}/api/my-accounts`;
    const method = isEdit ? "PUT" : "POST";

    const profile_schema = _collectProfileSchemaForSave(direction);
    const payload = {
        name,
        platform,
        category,
        account_mode,
        default_voice_preset_id: 0,
        positioning: direction || profile_schema.niche_positioning || "",
        visual_memory: "",
        profile_schema,
        ref_bloggers,
        ref_x_lists,
        personal_ammo: "",
        auto_generate,
        auto_draft_top_n,
    };

    try {
        const res = await fetch(url, {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "保存失败");
        _activeAccountId = data.account.id;
        _isCreatingNewAccount = false;
        _setDirty(false);
        showToast(isEdit ? "选题库设置已更新" : "新选题库已创建", "success");
        await loadMyAccountsPageData();
    } catch (e) {
        showToast(`保存失败: ${e.message}`, "error");
    }
}

async function _handleDeleteActiveAccount() {
    if (!_activeAccountId) return;
    const acc = _getActiveAccount();
    if (!confirm(`确认删除选题库「${acc ? acc.name : _activeAccountId}」及其全部选题和多版本成稿？此操作不可恢复。`)) return;
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/${_activeAccountId}`, { method: "DELETE" });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "删除失败");
        _activeAccountId = null;
        _selectedTopicId = null;
        _selectedScriptId = null;
        showToast("选题库已删除", "success");
        await loadMyAccountsPageData();
    } catch (e) {
        showToast(`删除失败: ${e.message}`, "error");
    }
}

function _updateTopicTabCounts(cnt) {
    const map = {
        "my-acc-cnt-pending": cnt?.pending || 0,
        "my-acc-cnt-saved": cnt?.saved || 0,
        "my-acc-cnt-viral": cnt?.viral || 0,
        "my-acc-cnt-ignored": cnt?.ignored || 0,
    };
    Object.entries(map).forEach(([id, val]) => {
        const el = document.getElementById(id);
        if (el) el.textContent = String(val);
    });
}

async function _loadAccountTopics(accountId) {
    const listEl = document.getElementById("my-acc-topics-list");
    if (listEl) {
        listEl.innerHTML = '<div style="padding: 1.5rem; text-align: center; color: var(--ink-tertiary); font-size: 0.84rem;">加载选题池中...</div>';
    }
    try {
        const res = await fetch(
            `${API_BASE}/api/my-accounts/${accountId}/topics?status=${encodeURIComponent(_activeTopicStatus)}&t=${Date.now()}`
        );
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "加载选题失败");

        if (data.account) {
            const idx = _myAccountsList.findIndex((a) => Number(a.id) === Number(data.account.id));
            if (idx >= 0) _myAccountsList[idx] = data.account;
            _updateTopicTabCounts(data.account.topic_counts);
            _renderSessionSidebar();
        }

        const topics = Array.isArray(data.topics) ? data.topics : [];
        _currentTopicsMap.clear();
        topics.forEach((t) => _currentTopicsMap.set(Number(t.id), t));

        if (!topics.length) {
            _selectedTopicId = null;
            _selectedScriptId = null;
        } else if (!_selectedTopicId || !_currentTopicsMap.has(Number(_selectedTopicId))) {
            _selectedTopicId = Number(topics[0].id);
            _selectedScriptId = null;
            _isComposingNewScript = false;
        }

        _renderTopicCards(topics);
        _renderScriptStage(_selectedTopicId ? _currentTopicsMap.get(Number(_selectedTopicId)) : null);
    } catch (e) {
        if (listEl) {
            listEl.innerHTML = `<div style="padding: 1rem; color: var(--accent-primary);">加载失败: ${_accEsc(e.message)}</div>`;
        }
    }
}

async function _handleGenerateTopics() {
    if (!_activeAccountId) {
        showToast("请先保存创建选题库后再生成选题", "warning");
        return;
    }
    if (_hasUnsavedChanges) {
        showToast("当前配置尚未保存，请先点顶部「💾 保存」", "warning");
        return;
    }

    const btn = document.getElementById("btn-my-acc-generate");
    const count = Number(document.getElementById("my-acc-gen-count")?.value || 4);
    const days = Number(document.getElementById("my-acc-gen-days")?.value ?? 7);
    const use_hotspots = !!document.getElementById("my-acc-gen-use-hotspots")?.checked;
    const focus_hint = (document.getElementById("my-acc-gen-focus")?.value || "").trim();
    const engine = _getSelectedEngine();

    if (btn) {
        btn.disabled = true;
        btn.textContent = engine === "cli" ? "⚡ CLI 生成中..." : "⏳ 生成中...";
    }
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/${_activeAccountId}/topics/generate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ count, days, use_hotspots, focus_hint, engine }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "生成选题失败");
        showToast(`已生成 ${data.generated_count || 0} 条对标选题`, "success");
        _activeTopicStatus = "pending";
        _updateStatusTabsUI();
        if (Array.isArray(data.topics) && data.topics.length) {
            _selectedTopicId = Number(data.topics[0].id);
        }
        await _loadAccountTopics(_activeAccountId);
    } catch (e) {
        showToast(`生成选题失败: ${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "✨ 结合对标生成选题";
        }
    }
}

const _EDITORIAL_BRIEF_FIELDS = [
    ["target_audience", "给谁看"],
    ["pain_point", "核心痛点"],
    ["solution_value", "解决什么"],
    ["why_this_topic", "为什么做"],
    ["interaction_trigger", "互动抓手"],
    ["fresh_angle", "差异切口"],
];

function _renderTopicRefsHTML(topic, detailed = false) {
    const hotspotTitle = String((topic && topic.ref_hotspot_title) || "").trim();
    const refs = Array.isArray(topic && topic.ref_notes) ? topic.ref_notes : [];
    const parentId = topic && topic.parent_topic_id;
    const parentTitle = String((topic && topic.parent_topic_title) || "").trim();

    if (!detailed) {
        const rows = [];
        if (hotspotTitle) {
            rows.push(`
                <div class="my-acc-ref-row" title="${_accEsc(`借壳热点：${hotspotTitle}`)}">
                    <span class="my-acc-ref-kind is-hotspot">热点</span>
                    <span class="my-acc-ref-text">${_accEsc(hotspotTitle)}</span>
                </div>`);
        }
        refs.forEach((r) => {
            if (!r) return;
            const bname = String(r.blogger_name || "").trim();
            const rtitle = String(r.title || "").trim();
            const nid = String(r.note_id || "").trim();
            const ratio = Number(r.viral_ratio || 0);
            const likes = Number(r.likes || 0);
            const role = String(r.role || "").trim();
            const displayLabel = [
                bname,
                rtitle ? `《${rtitle}》` : (nid || "对标作品"),
            ].filter(Boolean).join(" · ");
            const tipParts = [
                bname ? `博主：${bname}` : "",
                rtitle ? `作品：《${rtitle}》` : "",
                likes > 0 ? `${likes}赞` : "",
                ratio > 0 ? `${ratio}x爆款` : "",
                role ? `参考角色：${role}` : "",
            ].filter(Boolean);
            const ratioBadge = ratio >= 1.5
                ? `<span class="my-acc-ref-ratio">${_accEsc(ratio)}x</span>`
                : "";
            rows.push(`
                <div class="my-acc-ref-row" title="${_accEsc(tipParts.join(" | "))}">
                    <span class="my-acc-ref-kind is-note">对标</span>
                    <span class="my-acc-ref-text">${_accEsc(displayLabel)}</span>
                    ${ratioBadge}
                </div>`);
        });
        if (!rows.length && (parentId || parentTitle)) {
            const pText = parentTitle ? `《${parentTitle}》` : `#${parentId}`;
            rows.push(`
                <div class="my-acc-ref-row" title="${_accEsc(`延伸自母选题：${pText}`)}">
                    <span class="my-acc-ref-kind">母题</span>
                    <span class="my-acc-ref-text">${_accEsc(pText)}</span>
                </div>`);
        }
        if (!rows.length) return "";
        return `<div class="my-acc-topic-refs">${rows.join("")}</div>`;
    }

    const detailRows = [];
    if (hotspotTitle) {
        detailRows.push(`
            <div class="my-acc-ref-detail-item">
                <span class="my-acc-ref-kind is-hotspot">借壳热点</span>
                <span class="my-acc-ref-detail-text">${_accEsc(hotspotTitle)}</span>
            </div>`);
    }
    refs.forEach((r) => {
        if (!r) return;
        const bname = String(r.blogger_name || "未知博主").trim();
        const rtitle = String(r.title || r.note_id || "未命名作品").trim();
        const likes = Number(r.likes || 0);
        const ratio = Number(r.viral_ratio || 0);
        const role = String(r.role || "").trim();
        const metrics = [
            likes > 0 ? `${likes}赞` : "",
            ratio > 0 ? `${ratio}x爆款` : "",
        ].filter(Boolean).join(" · ");
        detailRows.push(`
            <div class="my-acc-ref-detail-item">
                <span class="my-acc-ref-kind is-note">对标原片</span>
                <div class="my-acc-ref-detail-body">
                    <div><strong>${_accEsc(bname)}</strong> · 《${_accEsc(rtitle)}》${metrics ? ` <span class="my-acc-ref-meta">(${_accEsc(metrics)})</span>` : ""}</div>
                    ${role ? `<div class="my-acc-ref-role">承担角色：${_accEsc(role)}</div>` : ""}
                </div>
            </div>`);
    });
    if (!detailRows.length) return "";
    return `
        <div class="my-acc-preview-section">
            <div class="my-acc-preview-sec-title">引用来源</div>
            <div class="my-acc-preview-refs">${detailRows.join("")}</div>
        </div>`;
}

function _renderMiniBriefHTML(topic) {
    const brief = (topic && typeof topic.editorial_brief === "object" && topic.editorial_brief) || {};
    const rows = [
        ["给谁看", brief.target_audience],
        ["痛点", brief.pain_point],
        ["解决", brief.solution_value],
    ]
        .map(([k, v]) => [k, String(v || "").trim()])
        .filter(([, v]) => Boolean(v));

    if (!rows.length) {
        const whyFallback = String(brief.why_this_topic || (topic && topic.why_it_works) || "").trim();
        if (!whyFallback) return "";
        rows.push(["立项", whyFallback]);
    }

    return `
        <div class="my-acc-brief-mini">
            ${rows
            .map(
                ([k, v]) => `
                    <div class="my-acc-brief-row">
                        <span class="my-acc-brief-k">${_accEsc(k)}</span>
                        <span class="my-acc-brief-v" title="${_accEsc(v)}">${_accEsc(v)}</span>
                    </div>`
            )
            .join("")}
        </div>`;
}

function _renderTopicCards(topics) {
    const listEl = document.getElementById("my-acc-topics-list");
    if (!listEl) return;
    if (!topics.length) {
        listEl.innerHTML = `<div style="padding: 1.5rem 1rem; text-align: center; color: var(--ink-tertiary); font-size: 0.84rem;">当前「${_accEsc(_activeTopicStatus)}」分类下暂无选题。点击右上角「✨ 结合对标生成选题」立即生成。</div>`;
        return;
    }

    listEl.innerHTML = topics
        .map((t) => {
            const tid = Number(t.id);
            const selected = tid === Number(_selectedTopicId) ? "is-selected" : "";
            const mc = t.material_checks || {};
            const ready = !!mc.has_all_core_materials;
            const coreMissing = Array.isArray(mc.missing_items) ? mc.missing_items : [];
            const aiMissing = Array.isArray(mc.ai_missing_materials) ? mc.ai_missing_materials : [];
            const allMissing = [...coreMissing, ...aiMissing].map((m) => String(m || "").trim()).filter(Boolean);
            const coreMissLen = coreMissing.length;
            const scriptCnt = Number(t.script_count || (t.scripts || []).length || 0);
            const perf = t.performance_status || "normal";

            const perfBadge = perf === "viral"
                ? '<span class="my-acc-mat-pill is-viral">🔥 已爆款</span>'
                : perf === "flop"
                    ? '<span class="my-acc-mat-pill is-warn">❄️ 扑街</span>'
                    : "";

            const scriptBadge = scriptCnt > 0
                ? `<span class="my-acc-mat-pill is-ready">成稿：${scriptCnt}版 ✓</span>`
                : '<span class="my-acc-mat-pill is-muted">成稿：待写</span>';

            const matLabel = ready
                ? "素材：齐备 ✓"
                : (coreMissLen > 0 ? `素材：缺${coreMissLen}项` : "素材：待补");
            const matTooltip = allMissing.length
                ? `待补提示：${allMissing.join("；")}`
                : "核心逐字稿、热评与创作指南均已就位";

            const parentLine = t.parent_topic_id
                ? `<div class="my-acc-parent-tag">🌱 延伸自《${_accEsc((t.parent_topic_title || `#${t.parent_topic_id}`).slice(0, 22))}》</div>`
                : "";

            const nextSaveLabel = t.status === "saved" ? "取消领用" : "⭐ 标为已领用";
            const nextSaveVal = t.status === "saved" ? "pending" : "saved";
            const ignoreLabel = t.status === "ignored" ? "恢复待领" : "忽略";
            const ignoreVal = t.status === "ignored" ? "pending" : "ignored";

            return `
            <article class="my-acc-topic-card ${selected}" data-topic-card="${tid}">
                ${parentLine}
                <div class="my-acc-topic-head">
                    <span class="my-acc-strategy-tag ${_strategyClass(t.strategy_type)}"><span class="my-acc-tag-k">策略</span><span>${_accEsc(t.strategy_type || "拆解")}</span></span>
                    <div class="my-acc-topic-badges">
                        ${perfBadge}
                        ${scriptBadge}
                        <span class="my-acc-mat-pill ${ready ? "is-ready" : "is-warn"}" title="${_accEsc(matTooltip)}">${matLabel}</span>
                    </div>
                </div>
                <h4 class="my-acc-topic-title">${_accEsc(t.title)}</h4>
                ${_renderMiniBriefHTML(t)}
                ${t.hook ? `
                <div class="my-acc-topic-hook" title="${_accEsc(t.hook)}">
                    <span class="my-acc-hook-label">前3秒钩子</span>
                    <div class="my-acc-hook-text">${_accEsc(t.hook)}</div>
                </div>` : ""}
                ${_renderTopicRefsHTML(t, false)}
                <div class="my-acc-topic-actions">
                    <button type="button" class="btn-text my-acc-mini-action" data-topic-status="${tid}:${nextSaveVal}">${nextSaveLabel}</button>
                    <button type="button" class="btn-text my-acc-mini-action" data-topic-pack="${tid}">📋 提示词</button>
                    <button type="button" class="btn-text my-acc-mini-action my-acc-mini-action-end" data-topic-status="${tid}:${ignoreVal}">${ignoreLabel}</button>
                </div>
            </article>`;
        })
        .join("");

    listEl.onclick = (e) => {
        const statusBtn = e.target.closest("[data-topic-status]");
        if (statusBtn) {
            e.stopPropagation();
            const [tidStr, nextStatus] = statusBtn.getAttribute("data-topic-status").split(":");
            _updateTopicStatus(Number(tidStr), nextStatus);
            return;
        }
        const packBtn = e.target.closest("[data-topic-pack]");
        if (packBtn) {
            e.stopPropagation();
            _openPromptPackModal(Number(packBtn.getAttribute("data-topic-pack")), false);
            return;
        }
        const card = e.target.closest("[data-topic-card]");
        if (card) {
            _selectedTopicId = Number(card.getAttribute("data-topic-card"));
            _selectedScriptId = null;
            _isComposingNewScript = false;
            _renderTopicCards(Array.from(_currentTopicsMap.values()));
            _renderScriptStage(_currentTopicsMap.get(_selectedTopicId));
        }
    };
}

function _buildExportScriptMarkdown(topic, scriptObj) {
    if (!topic) return "";
    const sc = scriptObj || {};
    const notes = sc.production_notes || topic.production_notes || {};
    const content = sc.script_content || topic.script_content || "";
    const altTitles = Array.isArray(notes.alt_titles) ? notes.alt_titles : [];
    const checklist = Array.isArray(notes.pre_shoot_checklist) ? notes.pre_shoot_checklist : [];
    const editing = Array.isArray(notes.delivery_and_editing) ? notes.delivery_and_editing : [];
    const slots = Array.isArray(notes.fill_in_slots) ? notes.fill_in_slots : [];
    const redlines = Array.isArray(notes.compliance_redlines) ? notes.compliance_redlines : [];

    const lines = [
        `# ${topic.title}`,
        "",
        `- **领用版本**：${sc.claimer_name || "默认版本"}（第 ${sc.script_revision || 1} 轮）`,
        sc.angle_hint ? `- **切入角度**：${sc.angle_hint}` : "",
        sc.voice_blogger_name ? `- **口吻参考对标**：${sc.voice_blogger_name}` : "",
        sc.persona_override ? `- **身份与收口覆盖**：${sc.persona_override}` : "",
        "",
    ];
    if (altTitles.length) {
        lines.push("## 备选标题", ...altTitles.map((x) => `- ${x}`), "");
    }
    if (notes.cover_copy) {
        lines.push("## 封面文案", notes.cover_copy, "");
    }
    lines.push("## 完整可开拍成稿", content, "");
    if (checklist.length) lines.push("## 拍前物料与机位核对", ...checklist.map((x) => `- ${x}`), "");
    if (editing.length) lines.push("## 剪辑节奏与表现细节", ...editing.map((x) => `- ${x}`), "");
    if (slots.length) lines.push("## 待补个人真实弹药槽位", ...slots.map((x) => `- ${x}`), "");
    if (redlines.length) lines.push("## 平台合规防翻车提醒", ...redlines.map((x) => `- ${x}`), "");

    return lines.filter((l, i, arr) => !(l === "" && arr[i - 1] === "")).join("\n");
}

function _renderOutlinePreviewHTML(topic) {
    const outline = Array.isArray(topic.outline) ? topic.outline : [];
    const mc = topic.material_checks || {};
    const missing = [...(mc.missing_items || []), ...(mc.ai_missing_materials || [])]
        .map((m) => String(m || "").trim())
        .filter(Boolean);

    const brief = (topic && typeof topic.editorial_brief === "object" && topic.editorial_brief) || {};
    const briefCells = _EDITORIAL_BRIEF_FIELDS
        .map(([key, label]) => {
            const rawVal = key === "why_this_topic"
                ? (brief.why_this_topic || topic.why_it_works || "")
                : (brief[key] || "");
            return [key, label, String(rawVal || "").trim()];
        })
        .filter(([, , val]) => Boolean(val));

    const briefHTML = briefCells.length
        ? `
        <div class="my-acc-preview-section">
            <div class="my-acc-preview-sec-title">选题立项卡</div>
            <div class="my-acc-brief-grid ${briefCells.length === 1 ? "is-single" : ""}">
                ${briefCells
            .map(
                ([key, label, val]) => `
                        <div class="my-acc-brief-cell ${key === "why_this_topic" && briefCells.length % 2 === 1 ? "is-wide" : ""}">
                            <div class="my-acc-brief-cell-k">${_accEsc(label)}</div>
                            <div class="my-acc-brief-cell-v">${_accEsc(val)}</div>
                        </div>`
            )
            .join("")}
            </div>
        </div>`
        : "";

    return `
    <div class="my-acc-preview-box">
        ${briefHTML}
        <div class="my-acc-preview-section">
            <div class="my-acc-preview-sec-title">前 3 秒钩子</div>
            <div class="my-acc-preview-hook">${_accEsc(topic.hook || "暂无钩子")}</div>
        </div>
        ${outline.length ? `
        <div class="my-acc-preview-section">
            <div class="my-acc-preview-sec-title">结构大纲</div>
            <ul class="my-acc-preview-outline">${outline.map((ln) => `<li>${_accEsc(ln)}</li>`).join("")}</ul>
        </div>` : ""}
        ${_renderTopicRefsHTML(topic, true)}
        ${missing.length ? `
        <div class="my-acc-preview-section">
            <div class="my-acc-preview-sec-title is-warn">待补物料提醒</div>
            <div class="my-acc-preview-warn">${missing.map((m) => _accEsc(m)).join("；")}</div>
        </div>` : ""}
    </div>`;
}

function _renderScriptStage(topic) {
    const titleEl = document.getElementById("stage-script-title");
    const metaEl = document.getElementById("stage-script-meta");
    const headerActs = document.getElementById("stage-header-actions");
    const copyBtn = document.getElementById("btn-stage-copy-script");
    const dlBtn = document.getElementById("btn-stage-download-script");
    const feedbackBar = document.getElementById("stage-feedback-bar");
    const versionsBar = document.getElementById("stage-versions-bar");
    const newPanel = document.getElementById("stage-new-script-panel");
    const emptyBox = document.getElementById("stage-script-empty");
    const emptyPreview = document.getElementById("stage-empty-topic-preview");
    const readyBox = document.getElementById("stage-script-ready");

    if (!topic) {
        if (titleEl) titleEl.textContent = "🎬 拿来即拍成稿工坊";
        if (metaEl) metaEl.textContent = "请从左侧点击一条选题开始领用写稿，或标记已拍效果进行爆款延伸";
        if (headerActs) headerActs.style.display = "none";
        if (feedbackBar) feedbackBar.style.display = "none";
        if (versionsBar) versionsBar.style.display = "none";
        if (newPanel) newPanel.style.display = "none";
        if (readyBox) readyBox.style.display = "none";
        if (emptyBox) emptyBox.style.display = "block";
        if (emptyPreview) {
            emptyPreview.innerHTML = '<div style="color: var(--ink-tertiary); font-size: 0.85rem; padding: 2rem 1rem; text-align: center;">左侧暂无选中选题。生成或选择任意一条选题后，可在右侧挑选已蒸馏博主的真实语感口吻直接写出多账号版本成稿。</div>';
        }
        _currentScriptExportMarkdown = "";
        return;
    }

    if (titleEl) titleEl.textContent = topic.title || "未命名选题";
    const scripts = Array.isArray(topic.scripts) ? topic.scripts : [];
    const perf = topic.performance_status || "normal";
    if (metaEl) {
        const parts = [`策略 · ${topic.strategy_type || "选题"}`, `${scripts.length} 个成稿版本`];
        if (perf === "viral") parts.push("🔥 已爆款");
        if (topic.parent_topic_id) parts.push(`🌱 延伸自#${topic.parent_topic_id}`);
        metaEl.textContent = parts.join(" · ");
    }

    if (headerActs) headerActs.style.display = "flex";
    if (feedbackBar) {
        feedbackBar.style.display = "flex";
        feedbackBar.querySelectorAll("[data-perf-status]").forEach((btn) => {
            btn.classList.toggle("active", btn.getAttribute("data-perf-status") === perf);
        });
        const notesInput = document.getElementById("stage-feedback-notes");
        if (notesInput) notesInput.value = topic.performance_notes || "";
    }

    // 多版本芯片栏
    if (versionsBar) {
        versionsBar.style.display = "flex";
        const chipsBox = document.getElementById("stage-version-chips");
        if (chipsBox) {
            if (!scripts.length) {
                chipsBox.innerHTML = '<span style="font-size: 0.74rem; color: var(--ink-tertiary);">尚无成稿版本 — 在下方填写第一版领用账号与说话口吻：</span>';
            } else {
                const activeSid = Number(_selectedScriptId || scripts[0].id);
                _selectedScriptId = activeSid;
                chipsBox.innerHTML = scripts
                    .map((s) => {
                        const isAct = !_isComposingNewScript && Number(s.id) === activeSid;
                        const label = `${s.claimer_name || "默认"} · ${s.voice_blogger_name || "自然口吻"} · v${s.script_revision || 1}`;
                        return `<button type="button" class="my-acc-version-chip ${isAct ? "active" : ""}" data-script-id="${s.id}" title="${_accEsc(s.angle_hint || "")}">${_accEsc(label)}</button>`;
                    })
                    .join("");
            }
        }
    }

    const showComposer = _isComposingNewScript || !scripts.length;
    if (newPanel) newPanel.style.display = showComposer ? "flex" : "none";
    const cancelNewBtn = document.getElementById("btn-stage-cancel-new");
    if (cancelNewBtn) cancelNewBtn.style.display = scripts.length > 0 ? "inline-block" : "none";

    // 默认预选当前池绑定的第一顺位有 SKILL.md 博主作新稿口吻建议
    if (showComposer) {
        const newVoiceSel = document.getElementById("stage-new-voice-blogger");
        if (newVoiceSel && Number(newVoiceSel.value || 0) === 0) {
            const activeAcc = _getActiveAccount();
            const boundIds = activeAcc?.ref_bloggers || [];
            const preferred = boundIds.find((bid) => _voiceBloggersList.some((v) => Number(v.id) === Number(bid) && v.has_skill_md))
                || boundIds[0]
                || (_voiceBloggersList.find((v) => v.has_skill_md)?.id || 0);
            if (preferred) _populateVoiceBloggerSelect(newVoiceSel, preferred);
        }
    }

    if (showComposer) {
        if (copyBtn) copyBtn.style.display = "none";
        if (dlBtn) dlBtn.style.display = "none";
        if (readyBox) readyBox.style.display = "none";
        if (emptyBox) emptyBox.style.display = "block";
        if (emptyPreview) emptyPreview.innerHTML = _renderOutlinePreviewHTML(topic);
        _currentScriptExportMarkdown = "";
        return;
    }

    // 展示选中成稿版本
    const activeScript = scripts.find((s) => Number(s.id) === Number(_selectedScriptId)) || scripts[0];
    _selectedScriptId = Number(activeScript.id);

    if (emptyBox) emptyBox.style.display = "none";
    if (readyBox) readyBox.style.display = "flex";
    if (copyBtn) copyBtn.style.display = "inline-block";
    if (dlBtn) dlBtn.style.display = "inline-block";

    const banner = document.getElementById("stage-active-version-banner");
    if (banner) {
        const bParts = [
            `领用账号：${activeScript.claimer_name || "默认"}`,
            `口吻锚点：${activeScript.voice_blogger_name || "自然真人口吻"}`,
            `轮次：第 ${activeScript.script_revision || 1} 轮`,
        ];
        if (activeScript.angle_hint) bParts.push(`角度：${activeScript.angle_hint}`);
        if (activeScript.persona_override) bParts.push(`身份覆盖：${activeScript.persona_override}`);
        banner.textContent = bParts.join("  |  ");
    }

    const notes = activeScript.production_notes || {};
    const altEl = document.getElementById("stage-alt-titles");
    if (altEl) {
        const alts = Array.isArray(notes.alt_titles) ? notes.alt_titles : [];
        altEl.innerHTML = alts.length
            ? alts.map((t, i) => `<span class="my-acc-alt-title-chip">标题${i + 1}：${_accEsc(t)}</span>`).join("")
            : "";
    }

    const coverEl = document.getElementById("stage-cover-copy");
    if (coverEl) {
        if (notes.cover_copy) {
            coverEl.style.display = "block";
            coverEl.innerHTML = `<strong>封面文字建议：</strong>${_accEsc(notes.cover_copy)}`;
        } else {
            coverEl.style.display = "none";
        }
    }

    const bodyEl = document.getElementById("stage-script-body");
    if (bodyEl) bodyEl.innerHTML = _renderMd(activeScript.script_content || "");

    const notesEl = document.getElementById("stage-notes-cards");
    if (notesEl) {
        const sections = [
            { title: "🎥 拍前物料与机位检查", items: notes.pre_shoot_checklist },
            { title: "✂️ 剪辑节奏与表现提醒", items: notes.delivery_and_editing },
            { title: "🧩 个人真实弹药插槽", items: notes.fill_in_slots },
            { title: "🛡️ 平台合规红线自检", items: notes.compliance_redlines },
            { title: "📝 多轮修订日志", items: notes.revision_log },
        ];
        notesEl.innerHTML = sections
            .filter((s) => Array.isArray(s.items) && s.items.length > 0)
            .map((s) => `
            <div class="my-acc-notes-card">
                <h5>${_accEsc(s.title)}</h5>
                <ul>${s.items.map((it) => `<li>${_accEsc(it)}</li>`).join("")}</ul>
            </div>`)
            .join("") || '<div style="color:var(--ink-tertiary); font-size:0.82rem;">暂无附加注意事项记录。</div>';
    }

    // 同步底部修订表单默认回显当前版本属性
    _populateVoiceBloggerSelect(document.getElementById("stage-revise-voice-blogger"), activeScript.voice_blogger_id || 0);
    const revAngle = document.getElementById("stage-revise-angle");
    if (revAngle) revAngle.value = activeScript.angle_hint || "";
    const revPersona = document.getElementById("stage-revise-persona-override");
    if (revPersona) revPersona.value = activeScript.persona_override || "";
    const revAd = document.getElementById("stage-ad-product-hint");
    if (revAd) revAd.value = notes.ad_product_hint || "";

    _currentScriptExportMarkdown = _buildExportScriptMarkdown(topic, activeScript);
    const safeTitle = String(topic.title || "script").replace(/[\\/:*?"<>|]/g, "_").slice(0, 28);
    const safeClaimer = String(activeScript.claimer_name || "v" + (activeScript.script_revision || 1)).replace(/[\\/:*?"<>|]/g, "_");
    _currentScriptExportFilename = `${safeTitle}-${safeClaimer}.md`;
    _updateStageTabUI();
}

async function _handleProduceTopicScript(topicId, triggerBtn, opts = {}) {
    const engine = _getSelectedEngine();
    const oldText = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
        triggerBtn.disabled = true;
        triggerBtn.textContent = engine === "cli" ? "⚡ CLI 多轮精写中(约2分钟)..." : "⏳ 生成终稿中...";
    }
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/topics/${topicId}/produce-script`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                engine,
                script_id: opts.scriptId ?? null,
                claimer_name: opts.claimerName !== undefined ? opts.claimerName : null,
                angle_hint: opts.angleHint !== undefined ? opts.angleHint : null,
                voice_blogger_id: opts.voiceBloggerId !== undefined ? Number(opts.voiceBloggerId) : null,
                persona_override: opts.personaOverride !== undefined ? opts.personaOverride : null,
                revision_feedback: opts.revisionFeedback || "",
                ad_product_hint: opts.adProductHint || "",
            }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "成稿生成失败");

        if (data.topic) {
            _currentTopicsMap.set(Number(data.topic.id), data.topic);
        }
        _selectedTopicId = Number(topicId);
        _selectedScriptId = Number(data.script_id || (data.script && data.script.id) || 0) || null;
        _isComposingNewScript = false;

        const fbEl = document.getElementById("stage-revision-feedback");
        if (fbEl) fbEl.value = "";
        showToast(
            `已生成第 ${data.script_revision || 1} 轮完整成稿${data.voice_blogger_name ? "（口吻：" + data.voice_blogger_name + "）" : ""}`,
            "success"
        );
        _renderTopicCards(Array.from(_currentTopicsMap.values()));
        _renderScriptStage(_currentTopicsMap.get(Number(topicId)));
    } catch (e) {
        showToast(`成稿失败: ${e.message}`, "error");
    } finally {
        if (triggerBtn) {
            triggerBtn.disabled = false;
            triggerBtn.textContent = oldText;
        }
    }
}

async function _handleDeleteScriptVersion(scriptId) {
    if (!confirm("确认删除当前这个成稿版本？同一选题下的其他版本会保留。")) return;
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/scripts/${scriptId}`, { method: "DELETE" });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "删除失败");
        if (data.topic) {
            _currentTopicsMap.set(Number(data.topic.id), data.topic);
            const nextScripts = data.topic.scripts || [];
            _selectedScriptId = nextScripts.length ? Number(nextScripts[0].id) : null;
        } else {
            _selectedScriptId = null;
        }
        _isComposingNewScript = false;
        showToast("已删除该成稿版本", "success");
        _renderTopicCards(Array.from(_currentTopicsMap.values()));
        _renderScriptStage(_currentTopicsMap.get(Number(_selectedTopicId)));
    } catch (e) {
        showToast(`删除失败: ${e.message}`, "error");
    }
}

async function _updateTopicStatus(topicId, nextStatus) {
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/topics/${topicId}/status`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: nextStatus }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "更新状态失败");
        showToast(nextStatus === "saved" ? "已标为领用" : nextStatus === "ignored" ? "已移入忽略" : "已恢复待领", "success");
        if (_activeAccountId) {
            await _loadAccountTopics(_activeAccountId);
        }
    } catch (e) {
        showToast(`操作失败: ${e.message}`, "error");
    }
}

async function _saveTopicFeedback(topicId, perfStatus, notes) {
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/topics/${topicId}/feedback`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                performance_status: perfStatus,
                performance_notes: notes,
            }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "保存反馈失败");
        if (data.topic) {
            _currentTopicsMap.set(Number(data.topic.id), data.topic);
        }
        showToast(perfStatus === "viral" ? "已标记为 🔥 已爆款" : "反馈状态已更新", "success");
        if (_activeAccountId) {
            await _loadAccountTopics(_activeAccountId);
        }
    } catch (e) {
        showToast(`反馈保存失败: ${e.message}`, "error");
    }
}

async function _handleExtendViralTopic(topicId) {
    const btn = document.getElementById("btn-stage-confirm-extend");
    const count = Number(document.getElementById("stage-extend-count")?.value || 3);
    const extension_hint = (document.getElementById("stage-extend-hint")?.value || "").trim();
    const engine = _getSelectedEngine();
    if (btn) {
        btn.disabled = true;
        btn.textContent = "⚡ 爆款裂变中...";
    }
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/topics/${topicId}/extend`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ count, extension_hint, engine }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "爆款延伸失败");
        showToast(`已成功衍生 ${data.generated_count || 0} 条爆款延伸选题`, "success");
        const drawer = document.getElementById("stage-extend-drawer");
        if (drawer) drawer.style.display = "none";
        const hintEl = document.getElementById("stage-extend-hint");
        if (hintEl) hintEl.value = "";
        _activeTopicStatus = "pending";
        _updateStatusTabsUI();
        if (Array.isArray(data.topics) && data.topics.length) {
            _selectedTopicId = Number(data.topics[0].id);
            _selectedScriptId = null;
            _isComposingNewScript = false;
        }
        if (_activeAccountId) {
            await _loadAccountTopics(_activeAccountId);
        }
    } catch (e) {
        showToast(`爆款延伸失败: ${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "🚀 立即裂变生成";
        }
    }
}

async function _openPromptPackModal(topicId, copyOnly = false) {
    try {
        const res = await fetch(`${API_BASE}/api/my-accounts/topics/${topicId}/prompt-pack?t=${Date.now()}`);
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "生成提示词包失败");

        _currentPromptPackText = data.markdown || "";
        const safeTitle = String(data.title || "topic").replace(/[\\/:*?"<>|]/g, "_").slice(0, 32);
        _currentPromptPackFilename = `创作提示词包-${safeTitle}.md`;

        if (copyOnly) {
            await navigator.clipboard.writeText(_currentPromptPackText);
            showToast("已组装并复制完整创作提示词包", "success");
            return;
        }

        const modal = document.getElementById("modal-prompt-pack");
        const titleEl = document.getElementById("prompt-pack-modal-title");
        const countEl = document.getElementById("prompt-pack-modal-charcount");
        const warnEl = document.getElementById("prompt-pack-modal-warnings");
        const bodyEl = document.getElementById("prompt-pack-modal-content");

        if (titleEl) titleEl.textContent = `📦 AI 创作提示词包：${data.title || ""}`;
        if (countEl) countEl.textContent = `总计 ${data.char_count || 0} 字 · 包含完整逐字稿/热评/SKILL.md`;
        if (bodyEl) bodyEl.textContent = _currentPromptPackText;

        const missing = (data.material_checks?.missing_items || []).concat(
            data.material_checks?.ai_missing_materials || []
        );
        if (warnEl) {
            if (missing.length) {
                warnEl.style.display = "block";
                warnEl.innerHTML = `<strong>素材缺口提醒：</strong>${missing.map((x) => _accEsc(x)).join("；")}`;
            } else {
                warnEl.style.display = "none";
            }
        }
        if (modal) modal.style.display = "flex";
    } catch (e) {
        showToast(`获取提示词包失败: ${e.message}`, "error");
    }
}

function _closePromptPackModal() {
    const modal = document.getElementById("modal-prompt-pack");
    if (modal) modal.style.display = "none";
}

window.openMyAccountTopic = async function (accountId, topicId) {
    const navBtn = document.querySelector('.nav-tab[data-tab="my-accounts"]');
    if (navBtn) navBtn.click();
    if (typeof _activeTopicStatus !== "undefined") {
        _activeTopicStatus = "pending";
        document.querySelectorAll("[data-my-acc-topic-status]").forEach((btn) => {
            btn.classList.toggle("active", btn.getAttribute("data-my-acc-topic-status") === "pending");
        });
    }
    await loadMyAccountsPageData();
    if (accountId) {
        await _selectAccountPool(Number(accountId));
    }
    if (topicId && _currentTopicsMap.has(Number(topicId))) {
        _selectedTopicId = Number(topicId);
        _selectedScriptId = null;
        _isComposingNewScript = false;
        _renderTopicCards(Array.from(_currentTopicsMap.values()));
        const topic = _currentTopicsMap.get(Number(topicId));
        _renderScriptStage(topic);
        document.getElementById("my-acc-script-stage")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
};
