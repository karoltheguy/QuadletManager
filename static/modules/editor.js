/**
 * The editor pane: mounting, unsaved-change tracking, validation and save.
 *
 * Monaco itself runs in the /embed/editor frame (#601); this module reaches it
 * only through @qm/editor_bridge, so the dashboard never touches Monaco.
 */
import { editorThemeName } from '@qm/theme';
import {
    getEditorValue,
    initEditorBridge,
    mountEditorFrame,
    setEditorMarkers,
} from '@qm/editor_bridge';

// Tracks unsaved edits. main.js's beforeunload handler reads it through
// isEditorDirty(); it was `window._editorDirty` before #468.
let editorDirty = false;

export function isEditorDirty() {
    return editorDirty;
}

function markDirty() {
    editorDirty = true;
    const indicator = document.getElementById('unsaved-indicator');
    if (indicator) indicator.removeAttribute('hidden');
}

// Report a problem in the pane's results area, if the pane is still there.
function showResultError(form, message) {
    if (!form.isConnected) return;
    const resultsEl = document.getElementById('validation-results');
    if (!resultsEl) return;
    resultsEl.innerHTML = '';
    resultsEl.removeAttribute('hidden');
    const line = document.createElement('div');
    line.className = 'validation-issue validation-issue-error';
    line.textContent = message;
    resultsEl.appendChild(line);
}

// A pane swapped away mid-request must not receive the old file's results.
class PaneGoneError extends Error {}

function ensurePane(form) {
    if (!form.isConnected) throw new PaneGoneError('The editor pane was replaced.');
}


// Report a failed validation request in the results pane and throw. Split out
// of validateQuadlet so that function stays under the cognitive-complexity limit.
async function throwValidationRequestError(form, response) {
    let message = 'Validation request failed with status ' + response.status;
    // A non-JSON body is expected on some error paths, so fall back to the
    // status message rather than letting the parse rejection escape.
    const errorBody = await response.json().catch(function () { return null; });
    if (errorBody && typeof errorBody.error === 'string' && errorBody.error) {
        message = errorBody.error;
    }
    ensurePane(form);
    showResultError(form, message);
    throw new Error(message);
}

// Line markers for the issues that name a key, as the frame's protocol takes them.
function issueMarkers(issues, content) {
    const lines = content.split('\n');
    const markers = [];
    issues.forEach(function(issue) {
        if (!issue.key) return;
        for (let i = 0; i < lines.length; i++) {
            const trimmed = lines[i].replace(/^\s+/, '');
            const rest = trimmed.slice(issue.key.length).replace(/^\s+/, '');
            if (trimmed.indexOf(issue.key) === 0 && rest.charAt(0) === '=') {
                markers.push({
                    severity: issue.level === 'error' ? 'error' : 'warning',
                    message: issue.message,
                    startLineNumber: i + 1,
                    startColumn: 1,
                    endLineNumber: i + 1,
                    endColumn: lines[i].length + 1
                });
                break;
            }
        }
    });
    return markers;
}

// ── Editor Validation / Save ────────────────────────────────
export async function validateQuadlet() {
    const form = document.getElementById('save-form');
    const serverId = form.querySelector('[name="server_id"]').value;
    const filePath = form.querySelector('[name="file_path"]').value;
    const scope = form.querySelector('[name="scope"]').value;
    const content = await getEditorValue();
    ensurePane(form);

    const body = new FormData();
    body.append('file_path', filePath);
    body.append('scope', scope);
    body.append('content', content);

    const response = await fetch('/api/validate/' + encodeURIComponent(serverId), {
        method: 'POST',
        body: body
    });
    ensurePane(form);
    if (!response.ok) {
        await throwValidationRequestError(form, response);
    }
    const verdict = await response.json();
    ensurePane(form);
    const issues = verdict.issues || [];
    setEditorMarkers(issueMarkers(issues, content));

    const resultsEl = document.getElementById('validation-results');
    if (resultsEl) {
        resultsEl.innerHTML = '';
        if (verdict.valid && issues.length === 0) {
            resultsEl.setAttribute('hidden', '');
        } else {
            resultsEl.removeAttribute('hidden');
            issues.forEach(function(issue) {
                const line = document.createElement('div');
                line.className = 'validation-issue validation-issue-' + issue.level;
                line.textContent = issue.level + ': ' + issue.message;
                resultsEl.appendChild(line);
            });
            if (verdict.local_only) {
                const note = document.createElement('div');
                note.className = 'validation-note';
                note.textContent = 'local validation only';
                resultsEl.appendChild(note);
            }
        }
    }

    return verdict;
}

export async function saveQuadlet() {
    const form = document.getElementById('save-form');
    if (!form) return;
    try {
        const verdict = await validateQuadlet();
        if (!verdict.valid && !confirm('Validation found errors. Save anyway?')) {
            return;
        }
    } catch (error) {
        // A swapped-away pane is not saved; otherwise validation being
        // unavailable does not block saving.
        if (error instanceof PaneGoneError) return;
    }
    if (!form.isConnected) return;

    let content;
    try {
        content = await getEditorValue();
    } catch (error) {
        // Never submit without the editor's content: that would save an empty file.
        showResultError(form, 'Not saved: ' + error.message);
        return;
    }
    if (!form.isConnected) return;
    form.querySelector('#hidden-content').value = content;
    form.dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
}

export function mountEditorPane(targetContainer) {
    // The file name and content are read off the container synchronously,
    // before any frame loads, so a later swap cannot hand this frame its file.
    editorDirty = false;
    mountEditorFrame(targetContainer, {
        fileName: targetContainer.dataset.fileName || '',
        content: targetContainer.dataset.fileContent || '',
    });
}

export function initEditor() {
    // The frame lays itself out (automaticLayout), so no resize listener here.
    initEditorBridge({ getTheme: editorThemeName, onChange: markDirty });

    // Guard htmx swaps of the editor pane when there are unsaved changes.
    document.body.addEventListener('htmx:confirm', function(evt) {
        const target = evt.detail?.target;
        if (target?.id !== 'editor-pane' || !editorDirty) {
            return;
        }
        evt.preventDefault();
        if (confirm('You have unsaved changes in the editor. Discard them?')) {
            evt.detail.issueRequest();
        }
    });

    // The server sets HX-Trigger: quadlet-saved on a successful /api/save response.
    document.body.addEventListener('quadlet-saved', function() {
        editorDirty = false;
        const indicator = document.getElementById('unsaved-indicator');
        if (indicator) indicator.setAttribute('hidden', '');
    });

    // The pane arrives as an htmx swap, so mounting rides on afterSwap
    // rather than an inline script in the partial. Two guards matter: the
    // response also carries out-of-band swaps, so afterSwap fires several
    // times per response, and dashboard.html ships a placeholder
    // #editor-container with no file attributes that must never be mounted.
    document.body.addEventListener('htmx:afterSwap', function() {
        const container = document.getElementById('editor-container');
        if (container?.dataset.fileName === undefined) return;
        if (container.dataset.editorMounted) return;
        container.dataset.editorMounted = '1';
        mountEditorPane(container);
    });
}
