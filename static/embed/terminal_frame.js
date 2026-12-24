/* global Terminal, FitAddon */
/**
 * xterm and its /ws/exec socket in their own frame, driven by the dashboard
 * over postMessage (#486).
 *
 * xterm injects <style> elements with no nonce hook, so it runs here under
 * the /embed/ policy (#599) and the main document never loads it.
 * Protocol, version 1. Every message is {qm: 'terminal', v: 1, type, ...}.
 *   frame -> parent: ready, closed {code}
 *   parent -> frame: connect {serverId, containerName, scope, cmd}, focus
 * Only messages from the parent window, on this origin, are accepted, and
 * replies go to this origin only. The connection details arrive by message,
 * not in the URL, so a custom command never lands in a request log.
 */
const PROTOCOL = 'terminal';
const VERSION = 1;
const SCOPES = new Set(['user', 'global']);
// Podman's container-name rule, as api/sockets.py enforces it for /ws/exec.
const CONTAINER_NAME = /^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/;

let term = null;
let fitAddon = null;
let ws = null;
let observer = null;
let frameRequest = 0;
let lastSentCols = 0;
let lastSentRows = 0;

function post(type, fields) {
    window.parent.postMessage({ qm: PROTOCOL, v: VERSION, type: type, ...fields }, location.origin);
}

function showError(text) {
    const root = document.getElementById('terminal-root');
    const line = document.createElement('div');
    line.className = 'terminal-frame-error';
    line.textContent = text;
    root.replaceChildren(line);
}

// Fit to the frame and tell the PTY, but only with a real size: a hidden pane
// measures 0x0, which the fit addon would turn into a 2x1 PTY.
function fitAndSend() {
    const root = document.getElementById('terminal-root');
    if (!term || root.clientWidth === 0 || root.clientHeight === 0) return;
    fitAddon.fit();
    const dims = fitAddon.proposeDimensions?.();
    if (!dims || !ws || ws.readyState !== WebSocket.OPEN) return;
    if (dims.cols === lastSentCols && dims.rows === lastSentRows) return;
    ws.send(JSON.stringify({ type: 'resize', cols: dims.cols, rows: dims.rows }));
    lastSentCols = dims.cols;
    lastSentRows = dims.rows;
}

function scheduleFit() {
    if (frameRequest) return;
    frameRequest = requestAnimationFrame(function () {
        frameRequest = 0;
        fitAndSend();
    });
}

function validConnect(msg) {
    return Number.isInteger(msg.serverId) && msg.serverId > 0
        && typeof msg.containerName === 'string' && CONTAINER_NAME.test(msg.containerName)
        && (msg.scope === undefined || SCOPES.has(msg.scope))
        && (msg.cmd === undefined || (typeof msg.cmd === 'string' && msg.cmd !== ''));
}

function socketUrl(msg) {
    // The socket always goes to this origin. The server id is re-derived as a
    // number rather than copied from the message, the container name is the
    // part of it that matches Podman's naming rule (no '/', '?', '#' or '%'
    // can pass), and the query is encoded by URLSearchParams, so no message
    // value can change the target (#486).
    const serverId = Number.parseInt(String(msg.serverId), 10);
    const name = CONTAINER_NAME.exec(msg.containerName);
    if (name === null) throw new Error('invalid container name');
    const url = new URL('/ws/exec/' + serverId + '/' + name[0], location.origin);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    url.searchParams.set('scope', msg.scope || 'user');
    url.searchParams.set('cmd', msg.cmd || 'bash');
    return url.toString();
}

function connect(msg) {
    if (term) return;
    if (!validConnect(msg)) {
        showError('This terminal could not start: invalid connection details.');
        return;
    }
    const root = document.getElementById('terminal-root');
    term = new Terminal({ rows: 24, cols: 80, cursorBlink: true });
    fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(root);

    ws = new WebSocket(socketUrl(msg));
    ws.binaryType = 'arraybuffer';
    ws.onopen = function () {
        // A hidden tab sends nothing here; the observer sends once it is shown.
        fitAndSend();
        term.onData(function (data) {
            if (ws.readyState === WebSocket.OPEN) ws.send(data);
        });
    };
    ws.onmessage = function (e) {
        term.write(e.data instanceof ArrayBuffer ? new Uint8Array(e.data) : e.data);
    };
    ws.onerror = function () {
        term.write('\r\n\u001b[31mConnection error\u001b[0m\r\n');
    };
    ws.onclose = function (evt) {
        if (evt.code === 4403) {
            term.write('\r\n\u001b[31m[terminal access requires the editor role]\u001b[0m\r\n');
        } else {
            term.write('\r\n\u001b[2m[session closed]\u001b[0m\r\n');
        }
        post('closed', { code: evt.code });
    };

    observer = new ResizeObserver(scheduleFit);
    observer.observe(root);
}

function handle(msg) {
    switch (msg.type) {
    case 'connect':
        connect(msg);
        break;
    case 'focus':
        window.focus();
        if (term) term.focus();
        break;
    default:
        break;
    }
}

function onMessage(event) {
    if (event.origin !== location.origin) return;
    if (event.source !== window.parent) return;
    const msg = event.data;
    if (msg === null || typeof msg !== 'object' || msg.qm !== PROTOCOL || msg.v !== VERSION) return;
    handle(msg);
}

function teardown() {
    if (observer) observer.disconnect();
    if (frameRequest) cancelAnimationFrame(frameRequest);
    if (ws && ws.readyState !== WebSocket.CLOSED) ws.close();
    if (term) term.dispose();
}

// Opened directly rather than framed, there is no one to talk to.
if (window.parent !== window) {
    window.addEventListener('message', onMessage);
    window.addEventListener('pagehide', teardown);
    post('ready', {});
}
