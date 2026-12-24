/* global monaco, require */
/**
 * Monaco in its own frame, driven by the dashboard over postMessage (#600).
 *
 * Monaco injects <style> elements with no nonce hook, so it runs here under
 * the /embed/ policy (#599) and the main document can drop 'unsafe-inline'.
 * Protocol, version 1. Every message is {qm: 'editor', v: 1, type, ...}.
 *   frame -> parent: ready, change, value {id, content}
 *   parent -> frame: load {fileName, content, language, theme},
 *                    getValue {id}, setMarkers {owner, markers}, setTheme {theme}, layout
 * Only messages from the parent window, on this origin, are accepted, and
 * replies go to this origin only.
 */
import { attachQuadletLint, registerQuadletLintProviders } from '@qm/quadlet_lint';

const PROTOCOL = 'editor';
const VERSION = 1;
// The parent's server-validate markers. 'quadlet-lint' belongs to this frame.
const PARENT_MARKER_OWNER = 'quadlet';

let editor = null;
let model = null;
let detachLint = null;
let currentTheme = 'vs-dark';

function post(type, fields) {
    window.parent.postMessage(Object.assign({ qm: PROTOCOL, v: VERSION, type: type }, fields), location.origin);
}

function applyTheme(theme) {
    if (theme !== 'vs' && theme !== 'vs-dark') return;
    currentTheme = theme;
    document.documentElement.dataset.theme = theme === 'vs' ? 'light' : 'dark';
    monaco.editor.setTheme(theme);
}

function dropModel() {
    if (detachLint) {
        detachLint();
        detachLint = null;
    }
    // Detach before disposing: a model still shown by an editor must not be disposed.
    if (editor) editor.setModel(null);
    if (model) model.dispose();
    model = null;
}

function load(msg) {
    if (typeof msg.fileName !== 'string' || typeof msg.content !== 'string') return;
    const language = typeof msg.language === 'string' ? msg.language : 'ini';
    dropModel();
    // quadlet-lint picks its rules from the file name in the URI (e.g. QL050).
    const uri = monaco.Uri.file(msg.fileName);
    const stale = monaco.editor.getModel(uri);
    if (stale) stale.dispose();
    model = monaco.editor.createModel(msg.content, language, uri);
    if (editor) {
        editor.setModel(model);
    } else {
        editor = monaco.editor.create(document.getElementById('editor-root'), {
            model: model,
            theme: currentTheme,
            automaticLayout: true,
        });
        // Registered once: the editor outlives every model loaded into it.
        editor.onDidChangeModelContent(function () { post('change', {}); });
    }
    applyTheme(msg.theme === undefined ? currentTheme : msg.theme);
    detachLint = attachQuadletLint(monaco, model);
}

function toMarker(item) {
    return {
        severity: item.severity === 'error' ? monaco.MarkerSeverity.Error : monaco.MarkerSeverity.Warning,
        message: String(item.message),
        startLineNumber: Number(item.startLineNumber),
        startColumn: Number(item.startColumn),
        endLineNumber: Number(item.endLineNumber),
        endColumn: Number(item.endColumn),
    };
}

function setMarkers(msg) {
    if (!model || msg.owner !== PARENT_MARKER_OWNER || !Array.isArray(msg.markers)) return;
    const markers = msg.markers.filter(function (item) { return item !== null && typeof item === 'object'; });
    monaco.editor.setModelMarkers(model, PARENT_MARKER_OWNER, markers.map(toMarker));
}

function handle(msg) {
    switch (msg.type) {
    case 'load':
        load(msg);
        break;
    case 'getValue':
        post('value', { id: msg.id, content: model ? model.getValue() : '' });
        break;
    case 'setMarkers':
        setMarkers(msg);
        break;
    case 'setTheme':
        applyTheme(msg.theme);
        break;
    case 'layout':
        if (editor) editor.layout();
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

// Opened directly rather than framed, there is no one to talk to.
if (window.parent !== window) {
    require.config({ paths: { vs: '/static/vendor/monaco/vs' } });
    require(['vs/editor/editor.main'], function () {
        registerQuadletLintProviders(monaco, 'ini');
        // Listen only once Monaco is there, so no message meets an undefined global.
        window.addEventListener('message', onMessage);
        post('ready', {});
    });
}
