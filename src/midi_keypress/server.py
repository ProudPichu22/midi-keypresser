"""Local web UI: `midi-keypress-ui` starts a small server on 127.0.0.1 and opens it in your browser.

The server can press keys on your computer, so it is locked down:
  * it only listens on the loopback interface,
  * every API call needs a random token that is only embedded in the page we serve,
  * requests whose Host or Origin header isn't this server are refused (stops other websites,
    including DNS-rebinding tricks, from driving it).
"""

from __future__ import annotations

import argparse
import hmac
import json
import secrets
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, unquote, urlparse

from .engine import Controller

MAX_MIDI_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 1024 * 1024
DEFAULT_PORT = 8765


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second program share the port, so don't ask for it there.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, address, controller: Controller):
        super().__init__(address, Handler)
        self.controller = controller
        self.token = secrets.token_urlsafe(24)
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MidiKeypress"
    sys_version = ""

    def log_message(self, *args) -> None:  # keep the console quiet
        pass

    # ---- responses -------------------------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, close: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, status: int = 200) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8",
                   close=status >= 400)

    def _fail(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    # ---- request checks --------------------------------------------------------------------
    def _guard(self, need_token: bool) -> bool:
        server: Server = self.server  # type: ignore[assignment]
        if (self.headers.get("Host") or "").lower() not in server.allowed_hosts:
            self._fail(403, "Unexpected Host header.")
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in server.allowed_origins:
            self._fail(403, "Cross-origin requests are not allowed.")
            return False
        if need_token and not hmac.compare_digest(self.headers.get("X-Token", ""), server.token):
            self._fail(403, "Missing or wrong token - reload the page.")
            return False
        return True

    def _read_body(self, limit: int) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ValueError(f"That upload is too large (limit {limit // (1024 * 1024)} MB).")
        return self.rfile.read(length) if length else b""

    def _read_json(self) -> dict:
        raw = self._read_body(MAX_JSON_BYTES)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ValueError("Request body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")
        return data

    # ---- routing ---------------------------------------------------------------------------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            if not self._guard(need_token=False):
                return
            page = resources.files("midi_keypress").joinpath("web", "index.html").read_text("utf-8")
            page = page.replace("__TOKEN__", self.server.token)  # type: ignore[attr-defined]
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        elif url.path.startswith("/api/"):
            if self._guard(need_token=True):
                self._api(url.path[5:], parse_qs(url.query), post=False)
        else:
            self._fail(404, "Not found.")

    def do_POST(self) -> None:
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            self._fail(404, "Not found.")
        elif self._guard(need_token=True):
            self._api(url.path[5:], parse_qs(url.query), post=True)

    def _api(self, route: str, query: dict, post: bool) -> None:
        c: Controller = self.server.controller  # type: ignore[attr-defined]
        try:
            if not post:
                if route == "config":
                    return self._json(c.config())
                if route == "state":
                    return self._json(c.snapshot(int(query.get("since", ["0"])[0])))
                if route == "layout":
                    return self._json(c.describe_layout(query.get("id", [""])[0]))
                return self._fail(404, "Unknown endpoint.")

            if route == "midi":
                name = unquote(self.headers.get("X-Filename", "song.mid"))
                return self._json(c.load_midi_bytes(name, self._read_body(MAX_MIDI_BYTES)))
            if route == "layouts":
                name = unquote(self.headers.get("X-Filename", "layout.toml"))
                try:
                    text = self._read_body(MAX_JSON_BYTES).decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError("Layout files must be UTF-8 text.") from None
                new_id = c.save_user_layout(name, text)
                return self._json({"id": new_id, "layouts": c.layout_choices()})
            if route == "quit":
                self._read_body(MAX_JSON_BYTES)  # drain the request so the connection stays well-formed
                self._json({"ok": True})
                c.shutdown()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            data = self._read_json()
            if route == "analyze":
                return self._json(c.analyze(data))
            if route == "play":
                c.play(data)
                return self._json({"ok": True})
            if route == "toggle":
                c.toggle()
                return self._json({"ok": True})
            if route == "stop":
                c.stop()
                return self._json({"ok": True})
            if route == "octave":
                c.set_octave(value=data.get("value"), delta=data.get("delta"))
                return self._json({"ok": True})
            if route == "hotkeys":
                if data.get("reset"):
                    return self._json({"hotkeys": c.reset_hotkeys()})
                return self._json({"hotkeys": c.set_hotkeys(data)})
            if route == "settings":
                c.save_settings(data)
                return self._json({"ok": True})
            return self._fail(404, "Unknown endpoint.")
        except (ValueError, FileNotFoundError, RuntimeError) as exc:
            self._fail(400, str(exc))
        except Exception as exc:  # a bug - tell the browser and show the trace on the console
            traceback.print_exc()
            self._fail(500, f"Internal error: {exc}")


def make_server(controller: Controller, port: int = DEFAULT_PORT) -> Server:
    try:
        return Server(("127.0.0.1", port), controller)
    except OSError:
        return Server(("127.0.0.1", 0), controller)  # preferred port busy: let the OS choose


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="midi-keypress-ui",
        description="Open the MIDI Keypress user interface in your web browser.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    args = parser.parse_args(argv)

    controller = Controller()
    server = make_server(controller, args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"MIDI Keypress is running at {url}")
    print("Press Ctrl+C here (or use Quit in the page) to stop.")
    if not args.no_browser:
        threading.Timer(0.4, webbrowser.open, [url]).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        controller.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
