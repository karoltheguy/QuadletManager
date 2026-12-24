"""Terminals run in /embed/terminal iframes (#486).

xterm injects <style> elements with no nonce hook, so each terminal tab holds
a same-origin frame that owns xterm and its /ws/exec socket. The main page
keeps only the tabs, and never loads xterm itself.
"""
import pytest

from tests.e2e.console_errors import app_console_errors
from tests.e2e.terminal_frame import ExecSockets, terminal_frame, terminal_text, wait_until
from tests.e2e.test_terminal_connect import (
    _click_connect,
    _goto_or_skip,
    _inject_prerequisites,
    _open_terminal_pane,
)

MAXIMIZE = "#bottom-panel-maximize-btn"


def _connect(page, stem="myapp"):
    page.evaluate(
        "(stem) => { window._selectedContainerStem = stem;"
        " window.runningContainersBySid[1] = new Set([...(window.runningContainersBySid[1] || []), stem]); }",
        stem,
    )
    _click_connect(page)


def _setup(page):
    sockets = ExecSockets(page)
    _goto_or_skip(page)
    _inject_prerequisites(page)
    _open_terminal_pane(page)
    return sockets


@pytest.mark.e2e
def test_connect_mounts_a_terminal_frame_that_owns_the_socket(page):
    sockets = _setup(page)
    _connect(page)
    frame = terminal_frame(page)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/myapp"), message="first resize")
    first = sockets.resizes("/ws/exec/1/myapp")[0]
    assert first["cols"] > 2, first
    assert first["rows"] > 2, first

    frame.click("#terminal-root")
    page.keyboard.type("ls")
    wait_until(page, lambda: "".join(m for m in sockets.messages("/ws/exec/1/myapp")
                                     if isinstance(m, str) and not m.startswith("{")) == "ls",
               message="typed input on the socket")

    sockets.route_for("/ws/exec/1/myapp").send(b"hello from the pty\r\n")
    frame.wait_for_function(
        "() => document.querySelector('.xterm-rows').innerText.includes('hello from the pty')")

    assert page.evaluate("() => [typeof window.Terminal, typeof window.FitAddon]") == ["undefined", "undefined"]
    assert page.evaluate(
        "() => performance.getEntriesByType('resource').filter(e => /vendor\\/xterm/.test(e.name)).length"
    ) == 0
    assert not app_console_errors(page._console_logs)


@pytest.mark.e2e
def test_maximize_and_restore_resize_the_pty(page):
    sockets = _setup(page)
    _connect(page)
    terminal_frame(page)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/myapp"), message="first resize")
    initial = sockets.resizes("/ws/exec/1/myapp")[-1]["rows"]

    page.click(MAXIMIZE)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/myapp")[-1]["rows"] > initial, message="taller pty")
    page.click(MAXIMIZE)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/myapp")[-1]["rows"] < initial + 1, message="restored pty")


@pytest.mark.e2e
def test_a_hidden_tab_never_shrinks_its_pty(page):
    sockets = _setup(page)
    _connect(page, "alpha")
    terminal_frame(page, 0)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/alpha"), message="alpha resize")
    _connect(page, "beta")
    terminal_frame(page, 1)
    wait_until(page, lambda: sockets.resizes("/ws/exec/1/beta"), message="beta resize")
    page.wait_for_timeout(300)
    assert all(r["cols"] >= 10 and r["rows"] >= 5 for r in sockets.resizes("/ws/exec/1/alpha")), \
        sockets.resizes("/ws/exec/1/alpha")

    page.locator(".terminal-conn-tab").first.click()
    page.wait_for_timeout(300)
    assert all(r["cols"] >= 10 and r["rows"] >= 5 for r in sockets.resizes("/ws/exec/1/")), \
        sockets.resizes("/ws/exec/1/")


@pytest.mark.e2e
def test_a_4403_close_marks_the_tab_and_explains(page):
    sockets = _setup(page)
    _connect(page)
    frame = terminal_frame(page)
    wait_until(page, lambda: sockets.routes, message="socket")
    sockets.route_for("/ws/exec/1/myapp").close(code=4403, reason="forbidden")
    page.wait_for_selector(".terminal-conn-tab.is-disconnected", timeout=5_000)
    frame.wait_for_function(
        "() => document.querySelector('.xterm-rows').innerText.includes('requires the editor role')")
    assert "requires the editor role" in terminal_text(frame)


@pytest.mark.e2e
def test_closing_the_tab_removes_the_frame_and_closes_the_socket(page):
    sockets = _setup(page)
    _connect(page)
    terminal_frame(page)
    wait_until(page, lambda: sockets.routes, message="socket")
    page.locator(".terminal-conn-tab-close").click()
    page.wait_for_selector("iframe.terminal-frame", state="detached", timeout=5_000)
    wait_until(page, lambda: any("/ws/exec/1/myapp" in url for url in sockets.closed), message="socket closed")
