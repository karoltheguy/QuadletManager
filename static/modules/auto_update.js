/* global htmx */
/**
 * The auto-update window (#519, #630).
 *
 * podman contacts every registry, so an answer can take minutes. The window
 * therefore opens here in the page, and its body asks the server for the
 * results. Every answer lands in the body that asked for it: once the window
 * is closed, a late answer has nowhere to go.
 */
import { el } from '@qm/dom';
import { bindModalDismissal } from '@qm/modals';

const WINDOW_ID = 'auto-update-modal';
const BODY_ID = 'auto-update-body';

export function openAutoUpdate(btn) {
    // The overlay blocks the mouse, but Enter still reaches the focused icon.
    if (document.getElementById(WINDOW_ID)) return;

    const { serverId, scope } = btn.dataset;
    const modal = document.getElementById('auto-update-template').content.firstElementChild.cloneNode(true);
    modal.querySelector('.auto-update-scope').textContent = scope;
    modal.querySelector('#auto-update-body').setAttribute(
        'hx-get', '/api/auto-update/' + encodeURIComponent(serverId) + '/preview?scope=' + encodeURIComponent(scope)
    );
    modal.dataset.dismissalSetup = 'true';
    bindModalDismissal(modal);
    document.body.appendChild(modal);
    htmx.process(modal);
}

// An empty message ends the waiting.
function setWaiting(body, message) {
    const modal = body.closest('.modal-overlay');
    modal.classList.toggle('is-waiting', message !== '');
    modal.querySelector('[role="status"]').textContent = message;
}

/** Show a failed request in the window. Returns false when it came from elsewhere. */
export function showAutoUpdateError(target, message) {
    if (target?.id !== BODY_ID) return false;
    target.replaceChildren(
        el('p', { className: 'auto-update-error', role: 'alert' }, message),
        el('div', { className: 'flex justify-end space-x-2 mt-6' },
            el('button', { type: 'button', className: 'btn btn-secondary', 'data-action': 'dismiss-modal' }, 'Close'))
    );
    setWaiting(target, '');
    return true;
}

export function initAutoUpdate() {
    document.body.addEventListener('htmx:beforeRequest', function(evt) {
        const { target, requestConfig } = evt.detail;
        if (target?.id !== BODY_ID) return;
        setWaiting(target, requestConfig.verb === 'get' ? 'Checking for image updates…' : 'Updating…');
    });
    document.body.addEventListener('htmx:afterSwap', function(evt) {
        if (evt.detail.target?.id === BODY_ID) setWaiting(evt.detail.target, '');
    });
    document.body.addEventListener('htmx:sendError', function(evt) {
        showAutoUpdateError(evt.detail.target, 'Could not reach QuadletManager. Check your connection and try again.');
    });
}
