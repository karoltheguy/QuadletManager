/**
 * The dashboard's side of the /embed/editor frame (#601).
 *
 * Monaco runs in a same-origin iframe (static/embed/editor_frame.js, #600) so
 * the main document need not allow inline styles. This module is the only
 * owner of that frame: it mounts it, waits for its `ready`, sends `load`, and
 * turns the protocol (version 1, `{qm: 'editor', v: 1, type, ...}`) into
 * plain calls. It imports nothing, so any module may import it.
 *
 * A message is accepted only from the current frame, while it is still in the
 * document, on this origin. Once a frame is detached its contentWindow is
 * null, and `event.source === null` would otherwise match any closed frame.
 */
const PROTOCOL = 'editor';
const VERSION = 1;
const VALUE_TIMEOUT_MS = 5000;
const NO_EDITOR = 'No editor is open.';

let getTheme = function () { return 'vs-dark'; };
let onChange = function () {};
let current = null;
let nextRequestId = 1;
const pending = new Map();

function post(state, type, fields) {
    state.iframe.contentWindow.postMessage(
        Object.assign({ qm: PROTOCOL, v: VERSION, type: type }, fields), location.origin);
}

function isLive(state) {
    return state !== null && state === current && state.iframe.isConnected && state.iframe.contentWindow !== null;
}

function retire(state, reason) {
    if (!state) return;
    state.rejectLoaded(new Error(reason));
    pending.forEach(function (request, id) {
        if (request.state === state) {
            clearTimeout(request.timer);
            pending.delete(id);
            request.reject(new Error(reason));
        }
    });
    if (state === current) current = null;
}

function dropDetached() {
    if (current && !isLive(current)) retire(current, 'The editor was closed.');
}

function onReady(state) {
    post(state, 'load', {
        fileName: state.fileName,
        content: state.content,
        language: 'ini',
        theme: state.pendingTheme === null ? getTheme() : state.pendingTheme,
    });
    state.isLoaded = true;
    state.resolveLoaded();
}

function onValue(msg) {
    const request = pending.get(msg.id);
    if (!request) return;
    pending.delete(msg.id);
    clearTimeout(request.timer);
    request.resolve(typeof msg.content === 'string' ? msg.content : '');
}

function onMessage(event) {
    dropDetached();
    if (!isLive(current)) return;
    if (event.origin !== location.origin || event.source !== current.iframe.contentWindow) return;
    const msg = event.data;
    if (msg === null || typeof msg !== 'object' || msg.qm !== PROTOCOL || msg.v !== VERSION) return;
    switch (msg.type) {
    case 'ready':
        if (!current.isLoaded) onReady(current);
        break;
    case 'change':
        onChange();
        break;
    case 'value':
        onValue(msg);
        break;
    default:
        break;
    }
}

export function initEditorBridge(options) {
    if (options && typeof options.getTheme === 'function') getTheme = options.getTheme;
    if (options && typeof options.onChange === 'function') onChange = options.onChange;
    window.addEventListener('message', onMessage);
}

export function mountEditorFrame(container, file) {
    retire(current, 'The editor was replaced.');
    const iframe = document.createElement('iframe');
    iframe.className = 'editor-frame';
    iframe.title = 'Quadlet editor';
    iframe.src = '/embed/editor';
    const state = {
        iframe: iframe,
        fileName: file.fileName,
        content: file.content,
        pendingTheme: null,
        isLoaded: false,
    };
    state.loaded = new Promise(function (resolve, reject) {
        state.resolveLoaded = resolve;
        state.rejectLoaded = reject;
    });
    // Nobody may be waiting when a frame is replaced before it is ready.
    state.loaded.catch(function () {});
    current = state;
    container.replaceChildren(iframe);
}

export function getEditorValue() {
    dropDetached();
    const state = current;
    if (!isLive(state)) return Promise.reject(new Error(NO_EDITOR));
    return new Promise(function (resolve, reject) {
        const id = nextRequestId++;
        const timer = setTimeout(function () {
            pending.delete(id);
            reject(new Error('The editor did not answer.'));
        }, VALUE_TIMEOUT_MS);
        pending.set(id, { state: state, resolve: resolve, reject: reject, timer: timer });
        state.loaded.then(function () {
            // Timed out while the frame was loading: nobody waits for an answer.
            if (!pending.has(id)) return;
            if (!isLive(state)) {
                retire(state, 'The editor was closed.');
                return;
            }
            post(state, 'getValue', { id: id });
        }, function () {});
    });
}

export function setEditorMarkers(markers) {
    dropDetached();
    if (!isLive(current) || !current.isLoaded) return;
    post(current, 'setMarkers', { owner: 'quadlet', markers: markers });
}

export function setEditorTheme(theme) {
    dropDetached();
    if (!isLive(current)) return;
    if (current.isLoaded) {
        post(current, 'setTheme', { theme: theme });
    } else {
        current.pendingTheme = theme;
    }
}

export function layoutEditor() {
    dropDetached();
    if (isLive(current) && current.isLoaded) post(current, 'layout', {});
}
