/* global htmx */
/**
 * The "Transfer to..." window (#532). The server renders its contents; this
 * opens it, says what is being waited for, and keeps it open during a copy.
 */
import { isEditorDirty } from '@qm/editor';

const WINDOW_ID = 'transfer-modal';

function hasUnsavedEdits(serverId, path) {
    const form = document.getElementById('save-form');
    return isEditorDirty()
        && form?.elements.server_id?.value === String(serverId)
        && form?.elements.file_path?.value === path;
}

export async function openTransfer(serverId, path, scope) {
    if (document.getElementById(WINDOW_ID)) return;
    await htmx.ajax('GET', '/api/modal/transfer?server_id=' + encodeURIComponent(serverId)
        + '&path=' + encodeURIComponent(path) + '&scope=' + encodeURIComponent(scope),
        { target: 'body', swap: 'beforeend' });
    if (hasUnsavedEdits(serverId, path)) {
        document.getElementById('transfer-unsaved')?.classList.remove('hidden');
    }
    document.getElementById('transfer-dest')?.focus();
}

function setWaiting(modal, message, busy) {
    const status = modal.querySelector('.transfer-waiting');
    if (status) status.textContent = message;
    // Read by bindModalDismissal: closing mid-copy would lose the result.
    if (busy) modal.dataset.busy = 'true';
    else delete modal.dataset.busy;
}

export function initTransfer() {
    document.body.addEventListener('htmx:beforeRequest', function(evt) {
        const modal = evt.detail.elt.closest?.('#' + WINDOW_ID);
        if (!modal) return;
        const copying = evt.detail.requestConfig.verb === 'post';
        setWaiting(modal, copying ? 'Copying…' : 'Checking the destination…', copying);
    });
    document.body.addEventListener('htmx:afterRequest', function(evt) {
        const modal = document.getElementById(WINDOW_ID);
        if (!modal || !evt.detail.requestConfig.path.startsWith('/api/transfer')) return;
        const failed = !evt.detail.successful;
        const checking = evt.detail.requestConfig.verb === 'get';
        // The plan on screen belongs to the server chosen before this one.
        if (failed && checking) modal.querySelector('button[type=submit]')?.setAttribute('disabled', '');
        const retry = checking ? 'Could not check that server. Choose another, or reopen this window.'
            : 'The transfer request failed. Check the destination before trying again.';
        setWaiting(modal, failed ? retry : '', false);
    });
}
