"""Drive terminals, which run in /embed/terminal iframes (#486).

Each terminal tab holds an `iframe.terminal-frame` that owns xterm and the
/ws/exec WebSocket. `ExecSockets` stands in for the server end of those
sockets with Playwright's route_web_socket, which sees sockets opened inside
frames too, so tests can read what a frame sent and push output to it.
"""
import json
import time


class ExecSockets:
    """Mock server end of every /ws/exec socket the page opens."""

    def __init__(self, page):
        self.routes = []      # WebSocketRoute, in the order sockets opened
        self.sent = {}        # url -> list of messages the browser sent
        self.closed = set()   # urls whose browser side closed
        page.route_web_socket("**/ws/exec/**", self._accept)

    def _accept(self, ws):
        self.routes.append(ws)
        self.sent.setdefault(ws.url, [])
        ws.on_message(lambda message: self.sent[ws.url].append(message))
        ws.on_close(lambda *_: self.closed.add(ws.url))

    def route_for(self, url_part):
        return next(ws for ws in self.routes if url_part in ws.url)

    def messages(self, url_part):
        return [m for url, msgs in self.sent.items() if url_part in url for m in msgs]

    def resizes(self, url_part):
        found = []
        for message in self.messages(url_part):
            if isinstance(message, str) and message.startswith("{"):
                data = json.loads(message)
                if data.get("type") == "resize":
                    found.append(data)
        return found


def wait_until(page, predicate, timeout=5.0, message="condition"):
    """Poll a Python-side condition while letting Playwright pump events."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"timed out waiting for {message}")


def terminal_frame(page, index=0):
    """The Frame of the index-th terminal tab, once it has loaded xterm."""
    handle = page.locator("iframe.terminal-frame").nth(index).element_handle(timeout=10_000)
    frame = handle.content_frame()
    frame.wait_for_function("() => document.querySelector('#terminal-root .xterm') !== null", timeout=10_000)
    return frame


def terminal_text(frame):
    return frame.evaluate("() => document.querySelector('.xterm-rows').innerText")
