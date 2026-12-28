"""Drive the editor, which runs in the /embed/editor iframe (#601).

The dashboard holds no Monaco: the frame does. These helpers find the frame
for a given file and evaluate inside it, where `monaco` is defined and the
current model is the only one (the frame disposes the previous model on load).
"""
FRAME_SELECTOR = "#editor-container iframe.editor-frame"
# The model the frame is showing; the frame keeps exactly one.
MODEL = "monaco.editor.getModels()[0]"


def frame_selector(file_name=None):
    if file_name is None:
        return FRAME_SELECTOR
    return f'#editor-container[data-file-name="{file_name}"] iframe.editor-frame'


def wait_for_editor(page, file_name=None, timeout=15_000):
    """The frame showing `file_name` (or any file), once its model is loaded.

    Waiting on the file name matters after a swap: the previous pane's frame
    stays attached, with a loaded model, until htmx replaces it.

    `window.monaco` alone does not mean Monaco is ready: it appears one script
    before the last services are registered, and calling it then starts Monaco
    without them (#641). The frame creates `.monaco-editor` only once every
    script has run, so look for that before touching `monaco`.
    """
    handle = page.wait_for_selector(frame_selector(file_name), state="attached", timeout=timeout)
    frame = handle.content_frame()
    frame.wait_for_function(
        "(name) => document.querySelector('.monaco-editor') !== null && monaco.editor.getModels().some("
        "m => name === null || m.uri.path.endsWith('/' + name))",
        arg=file_name,
        timeout=timeout,
    )
    return frame


def editor_value(frame):
    return frame.evaluate(f"() => {MODEL}.getValue()")


def type_in_editor(frame, text, line=1, column=1):
    """Insert text as an edit, which fires the frame's change event."""
    frame.evaluate(
        "(a) => monaco.editor.getModels()[0].applyEdits([{"
        "range: new monaco.Range(a.line, a.column, a.line, a.column), text: a.text}])",
        {"line": line, "column": column, "text": text},
    )


def editor_markers(frame, owner):
    return frame.evaluate(
        "(owner) => monaco.editor.getModelMarkers({ owner }).map(m => "
        "({ code: (m.code && m.code.value) || m.code, message: m.message, "
        "severity: m.severity, line: m.startLineNumber }))",
        owner,
    )


def editor_theme(frame):
    """'vs' or 'vs-dark', read off the Monaco DOM inside the frame."""
    return frame.evaluate(
        "() => { const el = document.querySelector('.monaco-editor');"
        " if (!el) return null;"
        " return el.classList.contains('vs-dark') ? 'vs-dark' : (el.classList.contains('vs') ? 'vs' : null); }"
    )
