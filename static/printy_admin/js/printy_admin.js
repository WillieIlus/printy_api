/* Printy Backend Admin — progressive enhancement only.
   Django admin's own JS continues to handle actions, inlines, widgets,
   autocomplete, tabs, sorting and form submissions. */
(function () {
    "use strict";

    function escapeRegExp(value) {
        return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    }

    /* ------------------------------------------------------------------
       Header account menu
       ------------------------------------------------------------------ */
    function initUserMenu() {
        var menu = document.querySelector("[data-user-menu]");
        if (!menu) return;
        var trigger = menu.querySelector("[data-user-menu-trigger]");
        if (!trigger) return;

        function close() {
            menu.classList.remove("is-open");
            trigger.setAttribute("aria-expanded", "false");
        }

        trigger.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
            var open = menu.classList.toggle("is-open");
            trigger.setAttribute("aria-expanded", open ? "true" : "false");
        });

        document.addEventListener("click", function (event) {
            if (!menu.contains(event.target)) close();
        });
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape") close();
        });
    }

    /* ------------------------------------------------------------------
       Sidebar: collapsible app groups + quick filter
       ------------------------------------------------------------------ */
    var NAV_STORAGE_KEY = "printy.admin.navAppsOpen";

    function readNavState() {
        try {
            return JSON.parse(localStorage.getItem(NAV_STORAGE_KEY) || "{}") || {};
        } catch (error) {
            return {};
        }
    }

    function writeNavState(state) {
        try {
            localStorage.setItem(NAV_STORAGE_KEY, JSON.stringify(state));
        } catch (error) {
            /* storage unavailable — ignore */
        }
    }

    function initSidebarNav() {
        var sidebar = document.getElementById("nav-sidebar");
        if (!sidebar) return;

        // On tablets/phones start with the navigation drawer closed so the
        // content is immediately readable. The fixed toggle opens it.
        var main = document.getElementById("main");
        if (main && window.matchMedia && window.matchMedia("(max-width: 900px)").matches) {
            main.classList.remove("shifted");
            sidebar.setAttribute("aria-expanded", "false");
        }

        var state = readNavState();
        var groups = Array.prototype.slice.call(sidebar.querySelectorAll(".pi-nav-app"));

        groups.forEach(function (group) {
            var key = group.getAttribute("data-nav-app") || "";
            if (!group.classList.contains("is-current") && Object.prototype.hasOwnProperty.call(state, key)) {
                group.open = !!state[key];
            }
            group.addEventListener("toggle", function () {
                var current = readNavState();
                current[key] = group.open;
                writeNavState(current);
            });
        });

        var filter = document.getElementById("nav-filter");
        if (!filter) return;

        function applyFilter(raw) {
            var value = String(raw || "").trim().toLowerCase();
            var matches = 0;
            groups.forEach(function (group) {
                var links = Array.prototype.slice.call(group.querySelectorAll(".pi-nav-link"));
                var groupName = (group.querySelector(".pi-nav-app-name") || {}).textContent || "";
                var groupMatches = !value || groupName.toLowerCase().indexOf(value) !== -1;
                var visibleLinks = 0;

                links.forEach(function (link) {
                    var text = (link.getAttribute("data-nav-link") || link.textContent || "").toLowerCase();
                    var show = !value || groupMatches || text.indexOf(value) !== -1;
                    link.classList.toggle("is-hidden", !show);
                    var item = link.closest("li");
                    if (item) item.style.display = show ? "" : "none";
                    if (show) visibleLinks += 1;
                });

                var groupVisible = groupMatches || visibleLinks > 0;
                group.classList.toggle("is-hidden", !groupVisible);
                if (value) {
                    group.open = groupVisible;
                }
                if (groupVisible) matches += 1;
            });
            filter.classList.toggle("no-results", !!value && matches === 0);
        }

        filter.addEventListener("input", function () { applyFilter(filter.value); });
        filter.addEventListener("keyup", function (event) {
            if (event.key === "Escape") {
                filter.value = "";
                applyFilter("");
            } else {
                applyFilter(filter.value);
            }
        });
        if (filter.value) applyFilter(filter.value);
    }

    /* ------------------------------------------------------------------
       Changelist: add labels so rows can render as cards on phones
       ------------------------------------------------------------------ */
    function initResponsiveTables() {
        var table = document.getElementById("result_list");
        if (!table) return;
        var headerCells = Array.prototype.slice.call(table.querySelectorAll("thead th"));
        var labels = headerCells.map(function (th) {
            var textNode = th.querySelector(".text");
            var text = (textNode ? textNode.textContent : th.textContent) || "";
            return text.replace(/\s+/g, " ").trim();
        });
        Array.prototype.slice.call(table.querySelectorAll("tbody tr.pi-row")).forEach(function (row) {
            var cells = Array.prototype.slice.call(row.children);
            cells.forEach(function (cell, index) {
                if (cell.tagName !== "TD") return;
                var label = labels[index] || "";
                if (cell.classList.contains("action-checkbox")) label = "Select";
                if (label) cell.setAttribute("data-label", label);
            });
        });
    }

    /* ------------------------------------------------------------------
       Nested inlines (QuoteRequest -> QuoteItem -> QuoteItemFinishing)
       ------------------------------------------------------------------ */
    function nestedParts(container) {
        var totalInput = container.querySelector('input[name$="-TOTAL_FORMS"]');
        if (!totalInput) return null;
        var prefix = totalInput.name.slice(0, -"-TOTAL_FORMS".length);
        var tbody = container.querySelector("[data-nested-rows]");
        var template = container.querySelector("template.pi-nested-empty");
        return { totalInput: totalInput, prefix: prefix, tbody: tbody, template: template };
    }

    function updateAttr(el, attrName, regex, replacement) {
        var value = el.getAttribute(attrName);
        if (!value) return;
        el.setAttribute(attrName, value.replace(regex, replacement));
    }

    function renumberNestedRows(container, prefix) {
        var parts = nestedParts(container);
        if (!parts || !parts.tbody) return;
        var rows = Array.prototype.slice.call(parts.tbody.querySelectorAll("tr[data-nested-row]"));
        rows.forEach(function (row, index) {
            var regex = new RegExp(escapeRegExp(prefix) + "-\\d+");
            var replacement = prefix + "-" + index;
            [row].concat(Array.prototype.slice.call(row.querySelectorAll("*"))).forEach(function (el) {
                updateAttr(el, "name", regex, replacement);
                updateAttr(el, "id", regex, replacement);
                updateAttr(el, "for", regex, replacement);
            });
        });
        parts.totalInput.value = rows.length;
    }

    function updateNestedEmptyNote(container) {
        var note = container.querySelector(".pi-nested-empty-note");
        if (!note) return;
        var rows = Array.prototype.slice.call(container.querySelectorAll("tr[data-nested-row]"));
        var visible = rows.filter(function (row) {
            return !row.classList.contains("pi-nested-row-removed");
        });
        note.hidden = visible.length > 0;
    }

    function addNestedRow(container) {
        var parts = nestedParts(container);
        if (!parts || !parts.tbody || !parts.template) return;
        var index = parseInt(parts.totalInput.value, 10) || 0;
        var group = container.closest(".inline-group");
        var outerPrefix = group && group.id ? group.id.replace(/-group$/, "") : "";
        var html = parts.template.innerHTML;

        if (outerPrefix) {
            var prefixPattern = new RegExp(
                escapeRegExp(outerPrefix) + "-(?:__prefix__|\\d+)-finishings-__prefix__",
                "g"
            );
            html = html.replace(prefixPattern, parts.prefix + "-" + index);
        }
        // Whatever remains (e.g. the nested form prefix placeholder) is the
        // new nested form index.
        html = html.replace(/__prefix__/g, String(index));

        parts.tbody.insertAdjacentHTML("beforeend", html);
        parts.totalInput.value = index + 1;
        var rows = parts.tbody.querySelectorAll("tr[data-nested-row]");
        var newRow = rows[rows.length - 1];
        if (newRow) {
            var focusable = newRow.querySelector("select, input:not([type=hidden]), textarea");
            if (focusable) focusable.focus();
        }
        updateNestedEmptyNote(container);
    }

    function removeNestedRow(button) {
        var row = button.closest("tr[data-nested-row]");
        var container = button.closest(".pi-nested");
        if (!row || !container) return;
        var parts = nestedParts(container);
        if (!parts) return;
        var idInput = row.querySelector('input[name$="-id"]');
        var existing = !!(idInput && idInput.value);

        if (existing) {
            var deleteInput = row.querySelector('input[type="checkbox"][name$="-DELETE"]');
            if (deleteInput) deleteInput.checked = true;
            row.classList.add("pi-nested-row-removed");
        } else {
            row.parentNode.removeChild(row);
            renumberNestedRows(container, parts.prefix);
        }
        updateNestedEmptyNote(container);
    }

    function initNestedInlines() {
        document.addEventListener("click", function (event) {
            var addButton = event.target.closest("[data-nested-add]");
            if (addButton) {
                event.preventDefault();
                var container = addButton.closest(".pi-nested");
                if (container) addNestedRow(container);
                return;
            }
            var removeButton = event.target.closest("[data-nested-remove]");
            if (removeButton) {
                event.preventDefault();
                removeNestedRow(removeButton);
            }
        });

        document.addEventListener("formset:added", function (event) {
            if (!event.target || !event.target.classList || !event.target.classList.contains("pi-item-card")) {
                return;
            }
            var group = event.target.closest(".pi-items-group");
            if (!group) return;
            var cards = group.querySelectorAll(".pi-item-card:not(.empty-form)");
            cards.forEach(function (card, index) {
                var badge = card.querySelector(".pi-item-badge");
                if (badge) badge.textContent = "#" + (index + 1);
            });
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        initUserMenu();
        initSidebarNav();
        initResponsiveTables();
        initNestedInlines();
    });
})();
