/* global htmx */
import { lastStatsPerServer, runningContainersBySid, manualStops,
         pendingStarts, _terminalTabs, _logTabs, state } from '@qm/state';
import { el, sendNotification } from '@qm/dom';
import { toggleTheme, toggleDensity, initDensityRadio, toggleEditorTheme,
         initEditorThemeRadio, applyThemePreview, clearThemePreview,
         setEditorMode, applyChartTheme,
         applyEditorTheme, paintThemeSwatches } from '@qm/theme';
import { showToast } from '@qm/toast';
import { layoutEditor } from '@qm/editor_bridge';
import { initModalDismissal, dismissModal } from '@qm/modals';
import { openAutoUpdate, showAutoUpdateError, initAutoUpdate } from '@qm/auto_update';
import { initTransfer } from '@qm/transfer';
import { toggleServerEdit, initServerReorder, initServerListRetry } from '@qm/settings';
import { openBottomPanel, toggleBottomPanel, toggleBottomPanelExpand, toggleBottomPanelMaximize,
         switchBottomTab, initResizableHandles, initPanel } from '@qm/panel';
import { stemFromUnitName } from '@qm/units';
import { tailLogsFromPanel, createLogTab, initLogs } from '@qm/logs';
import { connectTerminal, createTerminalTab,
         sessionAddNew, initTerminal } from '@qm/terminal';
import { toggleChartSelection, loadMonitorCharts,
         initCpuChart, initMemChart } from '@qm/charts';
import { validateQuadlet, saveQuadlet, initEditor, isEditorDirty } from '@qm/editor';
import { renderContainerStatsTable } from '@qm/stats';
import { selectMonitoringServer, applyContainerFilter,
         restoreMonitoringServerSelection,
         handleMonitorTabActivation } from '@qm/monitor';
import { updateInspectorStatsCard, updateInspectorActivityLog,
         syncInspectorToggleBtn, toggleInspectorExpand } from '@qm/inspector';
import { toggleServerCollapse, restoreServerCollapseStates,
         setSelectedQuadletBtn, reapplyQuadletSelection,
         restoreQuadletSelection, selectContainerStem, setActiveServer,
         applyStatusDots, showFileContextMenu, confirmDeleteFile,
         executeDeleteFile, initTree } from '@qm/tree';
import { connectSSE, fetchPollHealthSnapshot, applyPollHealthBadges,
         handleStatsUpdate, handleStatsError,
         startStatsWaitTimeout } from '@qm/sse';

// ── Profile Menu ─────────────────────────────────────────
function toggleProfileMenu() {
    const menu = document.getElementById('profile-menu');
    menu.hidden = !menu.hidden;
}

// Both this listener and the delegated dispatch below are registered on
// document, so stopPropagation in a button handler cannot stop this one;
// listener registration order does not help either. Excluding clicks that
// land on #profile-btn is what lets the click that opens the menu survive
// instead of being immediately undone by this listener.
document.addEventListener('click', function(e) {
    if (e.target.closest('#profile-btn')) return;
    const menu = document.getElementById('profile-menu');
    if (menu) menu.hidden = true;
});


// ── Hex ⇄ Color-picker sync (event delegation on #themes-root) ───────────────
document.addEventListener('change', function(e) {
    if (e.target.type === 'color' && e.target.dataset.hexId) {
        const txt = document.getElementById(e.target.dataset.hexId);
        if (txt) txt.value = e.target.value;
    }
});
function handleGlobalInput(e) {
    if (!e.target.classList.contains('hex-input')) return;
    const val = e.target.value;
    if (/^#[0-9a-fA-F]{6}$/.test(val)) {
        e.target.style.outline = '';
        const picker = document.querySelector('input[type="color"][data-hex-id="' + CSS.escape(String(e.target.id)) + '"]');
        if (picker) picker.value = val;
    } else {
        e.target.style.outline = '2px solid red';
    }
}
document.addEventListener('input', handleGlobalInput);

// ── Theme-updated HTMX trigger ────────────────────────────────────────────────
document.body.addEventListener('theme-updated', function() {
    clearThemePreview();
    applyChartTheme();
    applyEditorTheme();
});


// The tree's context menu asks for the Containers tab through this event
// rather than importing switchTab, which would make tree.js import main.js.
document.body.addEventListener('qm:switch-tab', function (e) {
    switchTab(e.detail.tabId);
});

document.body.addEventListener('htmx:afterSwap', function (e) {
    // Fire on any swap that could have replaced a tree button. Cheap — a
    // single querySelector with no match is negligible.
    if (e.target?.querySelector?.('.quadlet-tree-btn')) {
        reapplyQuadletSelection();
        restoreQuadletSelection();
    }
    // Restore collapse states when the server list is (re)loaded via HTMX.
    if (e.target?.querySelector?.('li[data-server-id]')) {
        restoreServerCollapseStates();
    }
    // Sync expand button tooltip after editor pane swaps
    syncInspectorToggleBtn();
    // Re-apply poll-health warning badges after the server tree reloads
    applyPollHealthBadges();
    // The Monitor's server dropdown is swapped whole on reload-servers, which
    // drops the user's selection along with the old options.
    if (e.target?.id === 'monitoring-server-select') {
        restoreMonitoringServerSelection(e.target);
    }
    if (e.target?.querySelector?.('[data-swatch-color]')) {
        paintThemeSwatches(e.target);
    }
});


// ── Notifications Configuration ──────────────────────────
if ('Notification' in window && Notification.permission !== 'granted' && Notification.permission !== 'denied') {
    void Notification.requestPermission();
}


const TRANSITIONAL_STATES = new Set(['activating', 'deactivating', 'reloading']);

function scheduleStartupCheck(watchId, start) {
    Reflect.set(pendingStarts, watchId, start);
    start.timer = setTimeout(function() {
        void checkQuadletStartup(watchId, start);
    }, 5000);
}

function cancelStartupCheck(watchId) {
    const pending = Reflect.get(pendingStarts, watchId);
    if (pending) clearTimeout(pending.timer);
    Reflect.deleteProperty(pendingStarts, watchId);
}

// The line of a `systemctl status` answer that says what went wrong.
function startupError(html) {
    const doc = new window.DOMParser().parseFromString(html, 'text/html');
    const lines = doc.body.textContent.split('\n').map(function(line) { return line.trim(); });
    return lines.find(function(line) {
        return line.includes('Failed') || line.includes('failed with') || line.includes('error');
    }) || 'Unknown error';
}

// Notify how a start ended. While systemd is still at it, for example
// downloading the image, look again later instead (#651).
async function checkQuadletStartup(watchId, start) {
    const statusUrl = '/api/systemctl/status/' + start.serverId + '?unit=' + encodeURIComponent(start.unit) + '&scope=' + encodeURIComponent(start.scope);
    let state = null;
    let error = '';
    try {
        const response = await fetch(statusUrl);
        state = response.headers.get('X-Unit-State');
        error = ' with error ' + startupError(await response.text());
    } catch {
        error = ' to start';
    }
    // Stopped, or started again, while the answer was on its way.
    if (Reflect.get(pendingStarts, watchId) !== start) return;

    if (TRANSITIONAL_STATES.has(state)) {
        scheduleStartupCheck(watchId, start);
        return;
    }
    Reflect.deleteProperty(pendingStarts, watchId);
    if (state === 'active') {
        sendNotification('Success', 'Quadlet ' + start.stem + ' started successfully');
    } else {
        sendNotification('Error', 'Quadlet ' + start.stem + ' failed' + error);
    }
}

// Watch a start only once the server has accepted it: a refused save or a start
// that failed at once has already shown its own message (#652). This listens on
// the request, because htmx's own afterRequest event is lost when another file
// is opened meanwhile and the button leaves the page.
function watchAcceptedStart(xhr, action, start) {
    const watchId = start.serverId + ':' + start.stem;
    xhr.addEventListener('load', function() {
        if (xhr.status < 200 || xhr.status >= 300) return;
        if (action === 'save') {
            // /api/save answers 200 for a refused save too, but without a trigger.
            if (!xhr.getResponseHeader('HX-Trigger')) return;
            manualStops.delete(watchId);
        }
        // Stopped while the start was still waiting for its answer.
        if (manualStops.has(watchId)) return;
        cancelStartupCheck(watchId);
        scheduleStartupCheck(watchId, start);
    });
}

document.body.addEventListener('htmx:beforeRequest', function(evt) {
    const path = evt.detail.pathInfo.requestPath;
    const params = evt.detail.requestConfig.parameters || {};
    let unitName = '';
    let serverId = null;
    let scope = '';
    let action = '';
    let quadletType = '';

    if (path.includes('/api/systemctl/')) {
        const urlParts = path.split('?');
        serverId = Number.parseInt(urlParts[0].split('/').pop(), 10);
        const searchParams = new URLSearchParams(urlParts[1] || window.location.search);
        unitName = params.unit || searchParams.get('unit') || '';
        scope = params.scope || searchParams.get('scope') || '';
        action = params.action || searchParams.get('action') || '';
        quadletType = params.quadlet_type || searchParams.get('quadlet_type') || '';
    } else if (path.includes('/api/save')) {
        unitName = params.unit_name || '';
        serverId = Number.parseInt(params.server_id, 10);
        scope = params.scope || '';
        action = 'save';
        quadletType = params.quadlet_type || '';
    }

    if (unitName && serverId) {
        const stem = stemFromUnitName(unitName, quadletType).toLowerCase();
        const watchId = serverId + ':' + stem;
        
        if (action === 'stop') {
            manualStops.add(watchId);
            cancelStartupCheck(watchId);
        } else if (action === 'start' || action === 'restart') {
            manualStops.delete(watchId);
            cancelStartupCheck(watchId);
        }
        // Not every request here starts something: the status polls pass through too.
        if (['start', 'restart', 'save'].includes(action)) {
            watchAcceptedStart(evt.detail.xhr, action, { stem, unit: unitName, serverId, scope });
        }
    }
});

document.body.addEventListener('htmx:responseError', function(evt) {
    const xhr = evt.detail.xhr;

    let message = '';
    const responseText = xhr.responseText || '';
    try {
        const parsed = JSON.parse(responseText);
        if (parsed?.detail !== undefined) {
            message = parsed.detail;
        } else {
            message = responseText;
        }
    } catch {
        // Not JSON -- fall back to the raw body as the toast message.
        message = responseText;
    }
    if (!message) {
        message = 'Request failed (HTTP ' + xhr.status + ')';
    }

    if (showAutoUpdateError(evt.detail.target, message)) return;
    showToast(message, 'danger');
});

document.body.addEventListener('user-updated', function(evt) {
    const message = evt.detail?.message || 'User updated';
    showToast(message, 'success');
});


// ── Initialize on DOM Ready ──────────────────────────────
function handleContainersTabActivation() {
  if (localStorage.getItem('qm-inspector-expanded') === 'true') {
    document.body.classList.add('inspector-expanded');
  }
  const panelOpen = localStorage.getItem('qm-bottom-panel-open');
  if (panelOpen !== '0') {
    openBottomPanel();
  }
  const panel = document.getElementById('bottom-panel');
  if (panel?.classList.contains('is-expanded')) {
    document.body.classList.add('bottom-panel-expanded');
  }
  if (panel?.classList.contains('is-maximized')) {
    document.body.classList.add('bottom-panel-maximized');
  }
  layoutEditor();
}

function updateNavItemActive(tabId) {
  document.querySelectorAll('.nav-item').forEach(function(btn) {
    if (btn.dataset.tab === tabId) {
      btn.classList.add('active');
    } else {
      btn.classList.remove('active');
    }
  });
}

function switchTab(tabId) {
  localStorage.setItem('qm-active-tab', tabId);
  document.body.className = 'view-' + tabId;
  syncInspectorToggleBtn();
  updateNavItemActive(tabId);

  if (tabId === 'settings') {
    refreshSshKeyDropdown();
  } else if (tabId === 'containers') {
    // Restores bottom-panel-expanded body class if panel is expanded
    handleContainersTabActivation();
  } else if (tabId === 'monitor') {
    handleMonitorTabActivation();
  }
}

// ── SSH Key Dropdown Refresh ──────────────────────────────
// The hx-trigger="load" on the select fires once at DOMContentLoaded when the
// settings pane is display:none, making HTMX event-timing unreliable. Refresh
// explicitly whenever the dropdown becomes visible instead (issue #86).
function refreshSshKeyDropdown() {
  const sel = document.querySelector('select[name="ssh_key_id"]');
  if (sel) htmx.ajax('GET', '/api/keys/options', {target: sel, swap: 'innerHTML'});
}

// ── Settings Section Switcher ─────────────────────────────
function showSettingsSection(name) {
  document.querySelectorAll('.settings-group').forEach(function(g) {
    g.classList.toggle('hidden', g.dataset.group !== name);
  });
  document.querySelectorAll('.settings-sidenav-item').forEach(function(btn) {
    const isActive = btn.dataset.section === name;
    btn.classList.toggle('active', isActive);
    if (isActive) {
      btn.setAttribute('aria-current', 'true');
    } else {
      btn.removeAttribute('aria-current');
    }
  });
  if (name === 'servers') refreshSshKeyDropdown();
  if (name !== 'themes') clearThemePreview();
  if (name === 'themes') initDensityRadio();
  if (name === 'themes') initEditorThemeRadio();
}

// ── Delegated Action Dispatch ─────────────────────────────
// Delegated click dispatch replacing inline handlers (issue #392).
const delegatedActions = {
  'switch-tab': function(btn) {
    switchTab(btn.dataset.tab);
  },
  'show-settings-section': function(btn) {
    showSettingsSection(btn.dataset.section);
  },
  'switch-bottom-tab': function(btn) {
    switchBottomTab(btn.dataset.pane);
  },
  'connect-terminal': function() {
    connectTerminal();
  },
  'tail-logs': function() {
    tailLogsFromPanel();
  },
  'toggle-bottom-panel-expand': function() {
    toggleBottomPanelExpand();
  },
  'toggle-bottom-panel-maximize': function() {
    toggleBottomPanelMaximize();
  },
  'toggle-bottom-panel': function() {
    toggleBottomPanel();
  },
  'session-add-new': function() {
    sessionAddNew();
  },
  'load-monitor-charts': function(btn) {
    loadMonitorCharts(Number(btn.dataset.minutes), btn);
  },
  // .catch( is a no-op because the error message has already been rendered into #validation-results by the time the promise rejects
  'validate-quadlet': function() {
    validateQuadlet().catch(function() {});
  },
  'save-quadlet': function() {
    saveQuadlet();
  },
  'toggle-inspector-expand': function() {
    toggleInspectorExpand();
  },
  'toggle-theme': function() {
    toggleTheme();
  },
  'toggle-profile-menu': function() {
    toggleProfileMenu();
  },
  'soft-refresh': function() {
    softRefresh();
  },
  'apply-theme-preview': function(btn) {
    applyThemePreview(btn.closest('form'));
  },
  'clear-theme-preview': function() {
    clearThemePreview();
  },
  'set-editor-mode': function(btn) {
    setEditorMode(btn.closest('.color-editor'), btn.dataset.mode);
  },
  'toggle-server-collapse': function(btn) {
    toggleServerCollapse(btn.dataset.serverId);
  },
  'select-quadlet': function(btn) {
    setSelectedQuadletBtn(btn);
    setActiveServer(btn.dataset.serverId);
    selectContainerStem(btn.dataset.stem, btn.dataset.serverId,
                        btn.dataset.scope, btn.dataset.type);
  },
  'toggle-server-edit': function(btn) {
    toggleServerEdit(btn.dataset.serverId);
  },
  'open-auto-update': function(btn) {
    openAutoUpdate(btn);
  },
  'dismiss-modal': function(btn) {
    dismissModal(btn);
  },
  'retry-servers-list': function() {
    const list = document.getElementById('servers-list');
    if (list) list.dispatchEvent(new CustomEvent('refresh-servers'));
  },
};

document.addEventListener('click', function(e) {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  const action = btn.dataset.action;
  if (!Object.hasOwn(delegatedActions, action)) return;
  Reflect.get(delegatedActions, action)(btn);
});

const delegatedChangeActions = {
  'select-monitoring-server': function(elt) {
    selectMonitoringServer(elt.value);
  },
  'toggle-density': function(elt) {
    toggleDensity(elt.value);
  },
  'toggle-editor-theme': function(elt) {
    toggleEditorTheme(elt.value);
  },
};

document.addEventListener('change', function(e) {
  const elt = e.target.closest('[data-action]');
  if (!elt) return;
  const action = elt.dataset.action;
  if (!Object.hasOwn(delegatedChangeActions, action)) return;
  Reflect.get(delegatedChangeActions, action)(elt);
});

const delegatedInputActions = {
  'filter-monitor-containers': function(elt) {
    applyContainerFilter(elt.value);
  },
};

document.addEventListener('input', function(e) {
  const elt = e.target.closest('[data-action]');
  if (!elt) return;
  const action = elt.dataset.action;
  if (!Object.hasOwn(delegatedInputActions, action)) return;
  Reflect.get(delegatedInputActions, action)(elt);
});

// Right-click actions read `data-context-action` rather than `data-action`,
// because the quadlet tree button carries both and one attribute cannot hold
// two. The dispatch passes the event through: showFileContextMenu needs it for
// preventDefault() and the pointer coordinates.
const delegatedContextMenuActions = {
  'show-file-context-menu': function(elt, e) {
    showFileContextMenu(e, elt.dataset.serverId, elt.dataset.path, elt.dataset.scope,
                        elt.dataset.canEdit === '1');
  },
};

document.addEventListener('contextmenu', function(e) {
  const elt = e.target.closest('[data-context-action]');
  if (!elt) return;
  const action = elt.dataset.contextAction;
  if (!Object.hasOwn(delegatedContextMenuActions, action)) return;
  Reflect.get(delegatedContextMenuActions, action)(elt, e);
});

// Clear theme preview after color editor form submissions. Replaces hx-on::after-request
// attributes because htmx hx-on bodies are evaluated against globals (depending on the
// window bridge just like inline handlers) while the inline-handler test cannot see them.
document.addEventListener('htmx:afterRequest', function (e) {
  if (e.target.closest?.('.color-editor-form')) {
    clearThemePreview();
  }
});

const delegatedAfterRequestActions = {
  'reset-form': function(elt, e) {
    if (e.detail?.successful) elt.reset();
  },
  'dismiss-modal': function(elt) {
    dismissModal(elt);
  },
};

document.body.addEventListener('htmx:afterRequest', function (e) {
  const elt = e.target.closest?.('[data-after-request]');
  if (!elt) return;
  const action = elt.dataset.afterRequest;
  if (!Object.hasOwn(delegatedAfterRequestActions, action)) return;
  Reflect.get(delegatedAfterRequestActions, action)(elt, e);
});

initPanel();


document.addEventListener('DOMContentLoaded', function() {
// Restore persisted panel widths before first paint
(function restorePanelWidths() {
  const saved = {
    sidebar: localStorage.getItem('qm-sidebar-width'),
    inspector: localStorage.getItem('qm-inspector-width'),
    settingsSidenav: localStorage.getItem('qm-settings-sidenav-width'),
    bottomPanel: localStorage.getItem('qm-bottom-panel-height'),
  };
  if (saved.sidebar) document.documentElement.style.setProperty('--sidebar-width', saved.sidebar);
  if (saved.inspector) document.documentElement.style.setProperty('--inspector-width', saved.inspector);
  if (saved.settingsSidenav) document.documentElement.style.setProperty('--settings-sidenav-width', saved.settingsSidenav);
  if (saved.bottomPanel) document.documentElement.style.setProperty('--bottom-panel-height', saved.bottomPanel);
  if (localStorage.getItem('qm-bottom-panel-expanded') === '1') {
    const panel = document.getElementById('bottom-panel');
    if (panel) panel.classList.add('is-expanded');
    document.body.classList.add('bottom-panel-expanded');
  }
  if (localStorage.getItem('qm-bottom-panel-maximized') === '1') {
    toggleBottomPanelMaximize(true);
  }
})();

switchTab(localStorage.getItem('qm-active-tab') || 'overview');
switchBottomTab(localStorage.getItem('qm-bottom-tab') || 'terminal');
initCpuChart();
initMemChart();
initTerminal();
initLogs();
initTree();
initTransfer();
paintThemeSwatches();
try {
    const storedLogSince = localStorage.getItem('qm-log-since-range');
    const logSinceSelect = document.getElementById('log-since-select');
    if (storedLogSince && logSinceSelect) logSinceSelect.value = storedLogSince;
} catch {
    // Ignore localStorage restrictions
}
connectSSE();
fetchPollHealthSnapshot();
setInterval(function() {
  const pane = document.getElementById('monitoring-pane');
  if (pane && pane.offsetParent !== null) {
    fetchPollHealthSnapshot();
  }
}, 30000);
initResizableHandles();

// ── Reconnect Banner ──────────────────────────────────────
(function() {
    let pending = null;
    try {
        pending = JSON.parse(localStorage.getItem('qm-pending-reconnect'));
    } catch {
        // Ignore localStorage restrictions or parsing errors
    }
    if (!pending || (pending.terminals.length === 0 && (!pending.logTails || pending.logTails.length === 0))) return;
    localStorage.removeItem('qm-pending-reconnect');

    const parts = [];
    if (pending.terminals.length > 0) parts.push(pending.terminals.length + ' terminal' + (pending.terminals.length > 1 ? 's' : ''));
    if (pending.logTails && pending.logTails.length > 0) parts.push(pending.logTails.length + ' log tail' + (pending.logTails.length > 1 ? 's' : ''));

    const banner = el('div', { id: 'reconnect-banner', className: 'reconnect-banner' }, [
        el('span', { className: 'reconnect-banner-msg' }, 'You had ' + parts.join(' and ') + ' open before the last reload.'),
        el('button', { className: 'btn btn-sm btn-primary', id: 'reconnect-yes-btn' }, 'Reconnect'),
        el('button', { className: 'btn btn-sm btn-secondary', id: 'reconnect-no-btn' }, 'Dismiss')
    ]);

    const nav = document.querySelector('.top-nav');
    if (nav) nav.parentNode.insertBefore(banner, nav.nextSibling);

    document.getElementById('reconnect-no-btn').addEventListener('click', function() {
        banner.remove();
    });

    document.getElementById('reconnect-yes-btn').addEventListener('click', function() {
        banner.remove();
        if (pending.logTails && pending.logTails.length > 0) {
            openBottomPanel('logs');
            pending.logTails.forEach(function(l) {
                if (!window._logTabs.has(l.tabKey)) {
                    createLogTab(l.tabKey, l.serverId, l.unitName, l.scope);
                }
            });
        }
        if (pending.terminals.length > 0) {
            openBottomPanel('terminal');
            pending.terminals.forEach(function(t) {
                if (!window._terminalTabs.has(t.tabKey)) {
                    createTerminalTab(t.tabKey, t.serverId, t.containerName, t.cmd, t.scope);
                }
            });
        }
    });
})();

startStatsWaitTimeout();
    document.documentElement.dataset.appReady = '1';
});


// ── Session Save / Reload / Reconnect ────────────────────
function saveActiveSessionsToStorage() {
    const sessions = { terminals: [], logTails: [] };
    window._terminalTabs.forEach(function(session, tabKey) {
        if (session.serverId && session.containerName) {
            sessions.terminals.push({
                tabKey: tabKey,
                serverId: session.serverId,
                containerName: session.containerName,
                scope: session.scope || 'user',
                cmd: session.cmd || 'bash'
            });
        }
    });
    window._logTabs.forEach(function(session, tabKey) {
        sessions.logTails.push({
            tabKey: tabKey,
            serverId: session.serverId,
            unitName: session.unitName,
            scope: session.scope || 'global'
        });
    });
    if (sessions.terminals.length > 0 || sessions.logTails.length > 0) {
        try {
            localStorage.setItem('qm-pending-reconnect', JSON.stringify(sessions));
        } catch {
            // Ignore localStorage restrictions
        }
    } else {
        try {
            localStorage.removeItem('qm-pending-reconnect');
        } catch {
            // Ignore localStorage restrictions
        }
    }
}

function _beforeunloadHandler(e) {
    if (window._terminalTabs.size > 0 || window._logTabs.size > 0 || isEditorDirty()) {
        e.preventDefault();
        e.returnValue = '';
    }
}
window.addEventListener('beforeunload', _beforeunloadHandler);

function safeReload() {
    saveActiveSessionsToStorage();
    window.removeEventListener('beforeunload', _beforeunloadHandler);
    window.location.reload();
}

function softRefresh() {
    htmx.trigger(document.body, 'reload-servers');
}

initModalDismissal();
initAutoUpdate();
initServerReorder();
initServerListRetry();
initEditor();

// ── Window Bridge ──────────────────────────────────────────
// Expose functions and state on `window` for the two consumers still reading
// global names: main.js's own window reads, and tests/e2e/ via page.evaluate.
// No inline handler in templates/ reaches the bridge any more, so a name is
// held here only by one of those two, and an entry neither of them names is
// dead weight.
Object.assign(window, {
  _logTabs,
  _terminalTabs,
  applyStatusDots,
  confirmDeleteFile,
  executeDeleteFile,
  handleStatsError,
  handleStatsUpdate,
  lastStatsPerServer,
  openBottomPanel,
  renderContainerStatsTable,
  runningContainersBySid,
  selectContainerStem,
  setActiveServer,
  toggleChartSelection,
  updateInspectorActivityLog,
  updateInspectorStatsCard,
});

// Scalars live on `state`. Expose them as accessors rather than copying
// them onto window, so the two can never hold divergent values.
Object.defineProperties(window, Object.fromEntries(
    Object.keys(state).map(function (key) {
        return [key, {
            get: function () { return state[key]; },
            set: function (value) { state[key] = value; },
            configurable: true,
            enumerable: true,
        }];
    })
));
