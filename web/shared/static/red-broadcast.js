/* ==========================================================================
   Red Broadcast Shared Shell Interactions
   ========================================================================== */

(function () {
  "use strict";

  const STORAGE_KEY = "vik2doist_sidebar_collapsed";
  const I18N = window.RB_I18N || {};

  function t(key, fallback) {
    return I18N[key] || fallback || key;
  }

  window.rbT = t;

  function showToast(message, variant) {
    const container = document.getElementById("rb-toast-container");
    if (!container) return;
    const toast = document.createElement("div");
    toast.className = "rb-toast" + (variant ? " is-" + variant : "");
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = "0";
      toast.style.transition = "opacity 0.2s ease";
      setTimeout(() => toast.remove(), 220);
    }, 3600);
  }

  window.rbToast = showToast;

  function formatInterval(seconds) {
    const s = Number(seconds) || 0;
    const secLbl = t("js_sec", "sec");
    const minLbl = t("js_min", "min");
    if (s < 60) return s + " " + secLbl;
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    if (rem === 0) return mins + " " + minLbl;
    return mins + " " + minLbl + " " + rem + " " + secLbl;
  }

  window.rbFormatInterval = formatInterval;

  document.addEventListener("DOMContentLoaded", () => {
    // 1. Sticky topbar Level 1 elevation on scroll
    const topbar = document.getElementById("rb-topbar");
    const updateScrollShadow = () => {
      if (!topbar) return;
      topbar.classList.toggle("is-scrolled", window.scrollY > 4);
    };
    window.addEventListener("scroll", updateScrollShadow, { passive: true });
    updateScrollShadow();

    // 2. Collapsible sidebar (240px <-> 72px rail)
    const toggleBtn = document.getElementById("rb-sidebar-toggle");
    if (localStorage.getItem(STORAGE_KEY) === "1") {
      document.body.classList.add("sidebar-collapsed");
    }
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        const collapsed = document.body.classList.toggle("sidebar-collapsed");
        localStorage.setItem(STORAGE_KEY, collapsed ? "1" : "0");
      });
    }

    // 3. Language switcher (DE / EN)
    document.querySelectorAll("[data-set-lang]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const newLang = btn.getAttribute("data-set-lang");
        if (!newLang || newLang === window.RB_LANG) return;
        try {
          const resp = await fetch("/api/language", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ language: newLang }),
          });
          if (resp.ok) {
            window.location.reload();
          }
        } catch (_err) {
          showToast(t("js_conn_error", "Connection error."), "error");
        }
      });
    });

    // 4. Chip bar section filtering
    const chips = document.querySelectorAll("[data-filter-chip]");
    const sections = document.querySelectorAll("[data-section-group]");
    const applyFilter = (group, query) => {
      const q = (query || "").trim().toLowerCase();
      sections.forEach((sec) => {
        const secGroup = sec.getAttribute("data-section-group");
        const groupMatch = !group || group === "all" || secGroup === group;
        const textMatch = !q || sec.textContent.toLowerCase().includes(q);
        sec.classList.toggle("is-hidden", !(groupMatch && textMatch));
      });
    };

    let activeGroup = "all";
    chips.forEach((chip) => {
      chip.addEventListener("click", () => {
        activeGroup = chip.getAttribute("data-filter-chip") || "all";
        chips.forEach((c) => c.classList.toggle("is-selected", c === chip));
        const searchInput = document.getElementById("rb-search-input");
        applyFilter(activeGroup, searchInput ? searchInput.value : "");
      });
    });

    // 5. Top bar search filter
    const searchInput = document.getElementById("rb-search-input");
    const searchForm = document.getElementById("rb-search-form");
    if (searchInput) {
      searchInput.addEventListener("input", () => {
        applyFilter(activeGroup, searchInput.value);
      });
    }
    if (searchForm) {
      searchForm.addEventListener("submit", (e) => {
        e.preventDefault();
        applyFilter(activeGroup, searchInput ? searchInput.value : "");
      });
    }

    // 6. Trigger immediate sync from topbar icon button
    const syncNowBtn = document.getElementById("rb-sync-now-btn");
    if (syncNowBtn) {
      syncNowBtn.addEventListener("click", async () => {
        syncNowBtn.disabled = true;
        try {
          const resp = await fetch("/api/sync-now", { method: "POST" });
          const data = await resp.json();
          if (resp.ok && data.ok) {
            showToast(t("js_sync_requested"), "success");
            refreshHeaderStatus();
          } else {
            showToast(t("js_sync_failed"), "error");
          }
        } catch (_err) {
          showToast(t("js_conn_error"), "error");
        } finally {
          syncNowBtn.disabled = false;
        }
      });
    }

    // 7. Poll live status badge in header for authenticated users
    const badge = document.getElementById("rb-live-badge");
    const badgeText = document.getElementById("rb-live-badge-text");
    const sidebarInterval = document.getElementById("rb-sidebar-interval");

    async function refreshHeaderStatus() {
      if (!window.RB_AUTHED || !badge || !badgeText) return;
      try {
        const resp = await fetch("/api/status");
        if (!resp.ok) return;
        const data = await resp.json();
        const st = (data.status && data.status.state) || "idle";
        badge.classList.remove("is-ok", "is-running", "is-error", "is-warning");
        if (st === "ok") {
          badge.classList.add("is-ok");
          badgeText.textContent = t("state_ok", "SYNC ACTIVE");
        } else if (st === "running") {
          badge.classList.add("is-running");
          badgeText.textContent = t("state_running", "LIVE SYNC");
        } else if (st === "error") {
          badge.classList.add("is-error");
          badgeText.textContent = t("state_error", "ERROR");
        } else if (st === "unconfigured") {
          badge.classList.add("is-warning");
          badgeText.textContent = t("state_unconfigured", "NEEDS SETUP");
        } else if (st === "pending_approval") {
          badge.classList.add("is-warning");
          badgeText.textContent = t("state_pending_approval", "APPROVAL NEEDED");
        } else if (st === "blocked") {
          badge.classList.add("is-warning");
          badgeText.textContent = t("state_blocked", "BLOCKED");
        } else {
          badgeText.textContent = t("state_idle", "READY");
        }
        if (sidebarInterval && data.sync_interval_label) {
          sidebarInterval.textContent = data.sync_interval_label;
        }
      } catch (_err) {
        // Silent background poll failure
      }
    }

    if (window.RB_AUTHED) {
      refreshHeaderStatus();
      setInterval(refreshHeaderStatus, 10000);
    }
  });
})();
