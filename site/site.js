/* Minimal interactive helpers for Mayinsa marketing site:
 * 1. Accessible keyboard-navigable tablists (supports multiple independent tablists).
 * 2. Clipboard copy with fallback, sighted error feedback, and polite live announcements.
 */
(function () {
  "use strict";

  var liveStatus = document.getElementById("live-status");
  var announceTimer = null;

  function announce(message) {
    if (!liveStatus) return;
    if (announceTimer) {
      window.clearTimeout(announceTimer);
    }
    liveStatus.textContent = "";
    announceTimer = window.setTimeout(function () {
      liveStatus.textContent = message;
      announceTimer = null;
    }, 20);
  }

  var tablists = document.querySelectorAll('[role="tablist"]');
  tablists.forEach(function (tablist) {
    var tabs = Array.prototype.slice.call(tablist.querySelectorAll('[role="tab"]'));

    function activateTab(nextTab, moveFocus) {
      tabs.forEach(function (tab) {
        var selected = tab === nextTab;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
        var panelId = tab.getAttribute("aria-controls");
        var panel = panelId ? document.getElementById(panelId) : null;
        if (panel) {
          panel.hidden = !selected;
        }
      });
      if (moveFocus) {
        nextTab.focus();
      }
    }

    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function () {
        activateTab(tab, false);
      });

      tab.addEventListener("keydown", function (event) {
        var targetIndex = null;
        if (event.key === "ArrowRight") {
          targetIndex = (index + 1) % tabs.length;
        } else if (event.key === "ArrowLeft") {
          targetIndex = (index - 1 + tabs.length) % tabs.length;
        } else if (event.key === "Home") {
          targetIndex = 0;
        } else if (event.key === "End") {
          targetIndex = tabs.length - 1;
        }
        if (targetIndex !== null) {
          event.preventDefault();
          activateTab(tabs[targetIndex], true);
        }
      });
    });
  });

  function copyFallback(text) {
    var prev = document.activeElement;
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.left = "-1000px";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(area);
    if (prev && prev !== document.body && prev.isConnected && typeof prev.focus === "function") {
      prev.focus({preventScroll: true});
    }
    return ok;
  }

  function getCopyText(target) {
    if (target === "active-quick") {
      var active = document.querySelector('#quickstart [role="tabpanel"]:not([hidden]) pre');
      return active ? active.textContent.trim() : "";
    }
    var el = document.getElementById(target);
    return el ? el.textContent.trim() : "";
  }

  var copyButtons = document.querySelectorAll("[data-copy-target]");
  copyButtons.forEach(function (btn) {
    var labelEl = btn.querySelector("[data-copy-label]") || btn;
    var defaultLabel = labelEl.textContent;
    var timer = null;

    function flash(label, announcement) {
      labelEl.textContent = label;
      announce(announcement);
      if (timer) window.clearTimeout(timer);
      timer = window.setTimeout(function () {
        labelEl.textContent = defaultLabel;
        timer = null;
      }, 1800);
    }

    btn.addEventListener("click", function () {
      var text = getCopyText(btn.getAttribute("data-copy-target"));
      if (!text) {
        flash("Empty", "Nothing to copy.");
        return;
      }
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(text).then(function () {
          flash("Copied", "Copied to clipboard.");
        }).catch(function () {
          if (copyFallback(text)) {
            flash("Copied", "Copied to clipboard.");
          } else {
            flash("Failed", "Could not copy to clipboard.");
          }
        });
        return;
      }
      if (copyFallback(text)) {
        flash("Copied", "Copied to clipboard.");
      } else {
        flash("Failed", "Could not copy to clipboard.");
      }
    });
  });
})();
