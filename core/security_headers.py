"""Content-Security-Policy (CSP) header construction and nonce generation.

Issue #472: provides per-request script nonces and strict CSP directives
to mitigate cross-site scripting without breaking runtime theme overrides
or Monaco web workers.
"""

import secrets


def generate_nonce() -> str:
    """Return a cryptographically secure, fresh CSP nonce for a request."""
    return secrets.token_urlsafe(16)


# Directive order is part of the header's bytes, which tests pin.
_DEFAULT_DIRECTIVES = (
    ("default-src", "'self'"),
    ("script-src", "'self' 'nonce-{nonce}'"),
    ("style-src", "'self' 'nonce-{nonce}' https://fonts.googleapis.com"),
    ("font-src", "'self' https://fonts.gstatic.com"),
    ("img-src", "'self' data:"),
    ("connect-src", "'self'"),
    ("worker-src", "'self'"),
    ("object-src", "'none'"),
    ("base-uri", "'self'"),
    ("form-action", "'self'"),
    ("frame-ancestors", "'none'"),
)

# Documents under /embed/ run Monaco (#485) and xterm (#486) in same-origin
# iframes. Both inject <style> elements with no nonce hook, so these frames
# keep style-src 'unsafe-inline' while the main document drops it (#487).
# Their allowances are spelled out here rather than inherited, so tightening
# the default policy never changes them by accident.
EMBED_PATH_PREFIX = "/embed/"
_EMBED_OVERRIDES = {
    "style-src": "'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src": "'self' data: https://fonts.gstatic.com",
    "worker-src": "'self' blob:",
    "form-action": "'none'",
    "frame-ancestors": "'self'",
}


def is_embed_path(path: str) -> bool:
    """True for paths served as framed /embed/ documents (#599)."""
    return path.startswith(EMBED_PATH_PREFIX)


def build_csp(nonce: str, *, embed: bool = False) -> str:
    """Return the full Content-Security-Policy header value for the given nonce.

    Non-obvious allowances:
      - style-src has no 'unsafe-inline' (#487): the app's own <style>
        elements carry the request nonce (#483), no template uses a style=
        attribute (#481), and Monaco and xterm, which inject <style> elements
        no nonce can reach, run in /embed/ frames (#485, #486). Setting
        element.style from JavaScript goes through the CSSOM, which the
        policy does not block.
      - Only the /embed/ policy allows blob: workers (Monaco wraps its web
        workers in a blob URL when its base URL is cross-origin) and data:
        fonts (Monaco's codicon icon font is a base64 data URL in
        vendor/monaco/vs/vs/editor/editor.main.css). Monaco runs in the
        /embed/editor frame, so the main document needs neither (#602).

    With ``embed`` the policy is the one for /embed/ documents: the app may
    frame them, they submit no forms, and their style, font and worker
    allowances are pinned in ``_EMBED_OVERRIDES``.
    """
    directives = dict(_DEFAULT_DIRECTIVES)
    if embed:
        directives.update(_EMBED_OVERRIDES)
    return "; ".join(
        f"{name} {value.format(nonce=nonce)}" for name, value in directives.items()
    )
