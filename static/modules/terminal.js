/**
 * Terminal tabs. Each tab holds an /embed/terminal frame that owns xterm and
 * its /ws/exec socket (#486); this module only manages the tabs and talks to
 * the frames over postMessage ({qm: 'terminal', v: 1}).
 */

import { state, _terminalTabs, runningContainersBySid,
         lastStatsPerServer } from '@qm/state';
import { openBottomPanel, switchBottomTab,
         refreshSessionsStripVisibility } from '@qm/panel';
import { tailLogsFromPanel } from '@qm/logs';

const PROTOCOL = 'terminal';
const VERSION = 1;

function post(session, type, fields) {
    session.frame.contentWindow.postMessage(
        Object.assign({ qm: PROTOCOL, v: VERSION, type: type }, fields), location.origin);
}

function isLive(session) {
    return Boolean(session.frame?.isConnected && session.frame.contentWindow !== null);
}

// Move keyboard focus into the shown frame, once it can take it.
function focusSession(session) {
    if (!session.ready || !isLive(session)) return;
    session.frame.focus();
    post(session, 'focus', {});
}

function onFrameReady(key, session) {
    if (session.ready) return;
    session.ready = true;
    post(session, 'connect', {
        serverId: Number(session.serverId),
        containerName: session.containerName,
        scope: session.scope,
        cmd: session.cmd,
    });
    if (key === state._activeTerminalTabKey) focusSession(session);
}

function onFrameMessage(event) {
    if (event.origin !== location.origin) return;
    const msg = event.data;
    if (msg === null || typeof msg !== 'object' || msg.qm !== PROTOCOL || msg.v !== VERSION) return;
    _terminalTabs.forEach(function(session, key) {
        // A detached frame's contentWindow is null: never match a null source.
        if (!isLive(session) || event.source !== session.frame.contentWindow) return;
        if (msg.type === 'ready') onFrameReady(key, session);
        else if (msg.type === 'closed') session.tabEl.classList.add('is-disconnected');
    });
}

export function showTerminalMessage(msg) {
    const hint = document.getElementById('terminal-empty-hint');
    if (hint) {
        hint.textContent = msg;
        hint.classList.remove('hidden');
        setTimeout(function() {
            if (hint.textContent === msg) {
                hint.textContent = 'Select a running container and click Connect';
            }
        }, 3000);
    }
}

export function findActualRunningContainerName(running, stem) {
    let actualName = null;
    running.forEach(function(name) {
        if (name.includes(stem) || stem.includes(name)) {
            actualName = name;
        }
    });
    return actualName;
}

export function getTerminalShellCommand() {
    const shellSelect = document.getElementById('terminal-shell-select');
    const shell = shellSelect ? shellSelect.value : 'bash';
    if (shell === 'custom') {
        const customInput = document.getElementById('terminal-custom-cmd-input');
        return (customInput ? customInput.value.trim() : '') || 'bash';
    }
    return shell;
}

export function connectTerminal() {
    const stem = state._selectedContainerStem;
    const serverId = state._selectedContainerServerId;
    const scope = state._selectedContainerScope || 'global';
    if (!stem || !serverId) {
        showTerminalMessage('Select a container from the sidebar first.');
        return;
    }

    const running = Reflect.get(runningContainersBySid, serverId) || new Set();
    const actualContainerName = findActualRunningContainerName(running, stem);

    if (!actualContainerName) {
        showTerminalMessage('Container must be running to open a terminal.');
        return;
    }

    const tabKey = serverId + ':' + actualContainerName;

    // Already open → just switch to it
    if (_terminalTabs.has(tabKey)) {
        openBottomPanel('terminal');
        switchTerminalTab(tabKey);
        return;
    }

    const cmd = getTerminalShellCommand();
    if (!cmd) {
        showTerminalMessage('Enter a command first.');
        return;
    }

    openBottomPanel('terminal');
    createTerminalTab(tabKey, serverId, actualContainerName, cmd, scope);
}

export function createTerminalTab(tabKey, serverId, containerName, cmd, scope) {
    const cached = Reflect.get(lastStatsPerServer, serverId);
    const serverName = cached?.server_name
        || ('srv-' + serverId);
    const label = serverName + ':' + containerName;

    // ── Tab button ──────────────────────────────────────
    const tabEl = document.createElement('button');
    tabEl.className = 'terminal-conn-tab';
    tabEl.dataset.key = tabKey;
    tabEl.setAttribute('title', label);

    const labelSpan = document.createElement('span');
    labelSpan.className = 'terminal-conn-tab-label';
    labelSpan.textContent = label;

    const closeBtn = document.createElement('button');
    closeBtn.className = 'terminal-conn-tab-close';
    closeBtn.setAttribute('aria-label', 'Close ' + label);
    closeBtn.textContent = '×';
    closeBtn.addEventListener('click', function(e) {
        e.preventDefault();
        e.stopPropagation();
        closeTerminalTab(tabKey);
    });

    tabEl.appendChild(labelSpan);
    tabEl.appendChild(closeBtn);
    tabEl.addEventListener('click', function() { switchTerminalTab(tabKey); });

    const tabsEl = document.getElementById('terminal-conn-tabs');
    if (tabsEl) {
        tabsEl.appendChild(tabEl);
        tabsEl.classList.add('has-tabs');
    }

    // ── Terminal frame ─────────────────────────────────────
    const paneEl = document.createElement('div');
    paneEl.className = 'terminal-tab-pane hidden';
    paneEl.dataset.key = tabKey;

    const frame = document.createElement('iframe');
    frame.className = 'terminal-frame';
    frame.title = 'Terminal: ' + label;
    frame.src = '/embed/terminal';
    paneEl.appendChild(frame);

    const bodyEl = document.getElementById('terminal-tabs-body');
    if (bodyEl) bodyEl.appendChild(paneEl);

    // Hide empty hint
    const hint = document.getElementById('terminal-empty-hint');
    if (hint) hint.classList.add('hidden');

    // The frame asks for its connection with `ready`; see onFrameReady.
    _terminalTabs.set(tabKey, { frame: frame, ready: false, tabEl: tabEl, paneEl: paneEl, serverId: serverId, containerName: containerName, scope: scope, cmd: cmd });
    switchTerminalTab(tabKey);
}

export function switchTerminalTab(key) {
    state._activeTerminalTabKey = key;

    document.querySelectorAll('.terminal-conn-tab, .log-conn-tab').forEach(function(el) {
        el.classList.remove('is-active');
    });
    document.querySelectorAll('.terminal-conn-tab').forEach(function(el) {
        el.classList.toggle('is-active', el.dataset.key === key);
    });
    document.querySelectorAll('.terminal-tab-pane').forEach(function(el) {
        el.classList.toggle('hidden', el.dataset.key !== key);
    });

    switchBottomTab('terminal');

    // The frame fits itself when it is shown; it only needs the focus.
    const session = _terminalTabs.get(key);
    if (session) focusSession(session);
}

export function removeTerminalDOM(session) {
    session.tabEl?.remove();
    session.paneEl?.remove();
}

export function handleClosedTabFallback(key) {
    if (_terminalTabs.size === 0) {
        const hint = document.getElementById('terminal-empty-hint');
        if (hint) hint.classList.remove('hidden');
        state._activeTerminalTabKey = null;
    } else if (state._activeTerminalTabKey === key) {
        switchTerminalTab(_terminalTabs.keys().next().value);
    }
    refreshSessionsStripVisibility();
}

export function closeTerminalTab(key) {
    const session = _terminalTabs.get(key);
    if (!session) return;

    // Removing the frame unloads it, and its pagehide closes the socket.
    removeTerminalDOM(session);

    _terminalTabs.delete(key);
    handleClosedTabFallback(key);
}

export function sessionAddNew() {
    const activeTab = document.querySelector('.bottom-tab.is-active');
    const pane = activeTab ? activeTab.dataset.pane : 'terminal';
    if (pane === 'logs') {
        tailLogsFromPanel();
    } else {
        connectTerminal();
    }
}

export function initTerminal() {
    const shellSelect = document.getElementById('terminal-shell-select');
    if (shellSelect) {
        shellSelect.addEventListener('change', function() {
            const customRow = document.getElementById('terminal-custom-cmd-row');
            if (this.value === 'custom' && customRow) {
                customRow.classList.remove('hidden');
            } else if (customRow) {
                customRow.classList.add('hidden');
            }
        });
    }

    // One listener for every terminal frame's messages.
    window.addEventListener('message', onFrameMessage);
}
