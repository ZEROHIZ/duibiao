/**
 * web/frontend/modules/settings_ui.js
 * 核心职责：系统参数配置页面的左侧分类导航与 GSAP 分组切换动效控制。
 * 主要功能：
 * 1. 按 5 大业务维度（抖音采集与协议 / AI 大模型与智能体 / 语音转录 / 飞书报警 / 网络与浏览器）切换配置面板。
 * 2. 使用 GSAP (autoAlpha + y + stagger + overwrite:"auto") 实现流畅且克制的入场动效。
 * 3. 通过 gsap.matchMedia() 完整尊重用户的 prefers-reduced-motion 无障碍偏好。
 */

let _settingsNavInitialized = false;
let _activeSettingsGroup = "crawler";

function animateSettingsPanel(panelEl) {
    if (!panelEl) return;
    if (typeof gsap === "undefined") return;

    const mm = gsap.matchMedia();
    mm.add("(prefers-reduced-motion: no-preference)", () => {
        const items = panelEl.querySelectorAll(".settings-field-item");
        gsap.fromTo(
            panelEl,
            { autoAlpha: 0, y: 8 },
            { autoAlpha: 1, y: 0, duration: 0.28, ease: "power3.out", overwrite: "auto", clearProps: "transform" }
        );
        if (items.length > 0) {
            gsap.fromTo(
                items,
                { autoAlpha: 0, y: 12 },
                {
                    autoAlpha: 1,
                    y: 0,
                    duration: 0.34,
                    stagger: 0.04,
                    ease: "power3.out",
                    overwrite: "auto",
                    clearProps: "transform"
                }
            );
        }
    });
    mm.add("(prefers-reduced-motion: reduce)", () => {
        gsap.set(panelEl, { autoAlpha: 1, y: 0 });
        gsap.set(panelEl.querySelectorAll(".settings-field-item"), { autoAlpha: 1, y: 0 });
    });
}

function switchSettingsGroup(groupId, animate = true) {
    _activeSettingsGroup = groupId;
    const navButtons = document.querySelectorAll("#settings-category-nav .settings-cat-btn");
    const panels = document.querySelectorAll("#system-settings-form .settings-group-panel");

    navButtons.forEach((btn) => {
        const isTarget = btn.getAttribute("data-settings-group") === groupId;
        btn.classList.toggle("active", isTarget);
    });

    let targetPanel = null;
    panels.forEach((panel) => {
        const isTarget = panel.getAttribute("data-settings-panel") === groupId;
        panel.classList.toggle("active", isTarget);
        if (isTarget) targetPanel = panel;
    });

    if (targetPanel && animate) {
        animateSettingsPanel(targetPanel);
    }
}

function initSettingsCategoryNav() {
    const nav = document.getElementById("settings-category-nav");
    if (!nav) return;

    if (!_settingsNavInitialized) {
        _settingsNavInitialized = true;
        nav.querySelectorAll(".settings-cat-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                const groupId = btn.getAttribute("data-settings-group");
                if (groupId && groupId !== _activeSettingsGroup) {
                    switchSettingsGroup(groupId, true);
                }
            });
        });
    }

    // 每次切到系统设置页时，对当前激活面板触发一次轻量入场动效
    switchSettingsGroup(_activeSettingsGroup, true);
}

