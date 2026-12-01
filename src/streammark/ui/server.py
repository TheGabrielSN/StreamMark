"""Loopback-only HTTP server for the StreamMark HTML interface."""

import json
import secrets
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from streammark.domain import (
    ObsProtocolError,
    ObsUnavailableError,
    SecureStorageUnavailableError,
    TwitchAuthenticationRequiredError,
    TwitchError,
)
from streammark.integrations.steam.artwork import store_cover_url
from streammark.integrations.steam.login import CALLBACK_PATH
from streammark.ui.viewmodels import UiResourceNotFoundError, WebUiViewModel

CaptureHandler = Callable[[], dict[str, Any]]
DesktopAction = Callable[[str, dict[str, Any]], dict[str, Any]]


class StreamMarkWebServer(ThreadingHTTPServer):
    """Serve static assets and read-only snapshots on the loopback interface."""

    daemon_threads = False

    def __init__(
        self,
        address: tuple[str, int],
        view_model: WebUiViewModel,
        *,
        capture_handler: CaptureHandler | None = None,
        desktop_action: DesktopAction | None = None,
        steam_callback: Callable[[str], bool] | None = None,
        private: bool = False,
    ) -> None:
        if address[0] not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("StreamMark UI must bind to a loopback address")
        self.view_model = view_model
        self.capture_handler = capture_handler
        self.desktop_action = desktop_action
        self.steam_callback = steam_callback
        self.session_key = secrets.token_hex(32) if private else None
        self._slots = BoundedSemaphore(12)
        super().__init__(address, StreamMarkRequestHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class StreamMarkRequestHandler(BaseHTTPRequestHandler):
    """Small HTTP adapter with no access to SQLAlchemy sessions of its own."""

    server: StreamMarkWebServer
    timeout = 10
    _STATIC_ROOT = Path(__file__).with_name("web")
    _STATIC_FILES = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/index.html": ("index.html", "text/html; charset=utf-8"),
        "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/assets/streammark.svg": ("streammark.svg", "image/svg+xml"),
    }

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        callback = self.server.steam_callback
        if parsed.path == CALLBACK_PATH and callback is not None:
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Endereço local inválido."})
                return
            success = callback(parsed.query)
            message = (
                "Conta Steam confirmada. Volte ao StreamMark."
                if success
                else "Login Steam não confirmado. Volte ao StreamMark para tentar novamente."
            )
            self._send_bytes(
                HTTPStatus.OK if success else HTTPStatus.BAD_REQUEST,
                message.encode("utf-8"),
                "text/plain; charset=utf-8",
            )
            return
        if not self._local_host():
            return
        if parsed.path == "/api/snapshot":
            search = parse_qs(parsed.query).get("search", [None])[0]
            self._read_api(lambda: self.server.view_model.snapshot(search))
            return
        if parsed.path.startswith("/api/steam-cover/"):
            app_id = parsed.path.removeprefix("/api/steam-cover/")
            if app_id.isascii() and app_id.isdecimal() and len(app_id) <= 10:
                try:
                    self._send_json(HTTPStatus.OK, {"url": store_cover_url(int(app_id))})
                except (httpx.HTTPError, ValueError, AttributeError) as error:
                    logger.debug("Steam cover lookup failed ({})", type(error).__name__)
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"url": None})
                return
        if parsed.path.startswith("/api/games/"):
            identifier = unquote(parsed.path.removeprefix("/api/games/"))
            self._read_api(lambda: self.server.view_model.game_detail(identifier))
            return
        if parsed.path.startswith("/api/lives/"):
            identifier = unquote(parsed.path.removeprefix("/api/lives/"))
            self._read_api(lambda: self.server.view_model.live_detail(identifier))
            return
        static = self._STATIC_FILES.get(parsed.path)
        if static is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Resource not found"})
            return
        filename, content_type = static
        self._send_bytes(
            HTTPStatus.OK,
            (self._STATIC_ROOT / filename).read_bytes(),
            content_type,
        )

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if not self._local_host():
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers['Host']}":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origem inválida."})
            return
        if self.path.startswith("/api/actions/"):
            self._handle_action()
            return
        if self.path != "/api/capture":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Resource not found"})
            return
        if self.headers.get("X-StreamMark-Request") != "capture":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid local request"})
            return
        if self.server.capture_handler is None:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "A captura não está conectada ao runtime nesta execução."},
            )
            return
        self._send_json(HTTPStatus.ACCEPTED, self.server.capture_handler())

    def _local_host(self) -> bool:
        session_key = self.server.session_key
        supplied = self.headers.get("X-StreamMark-Session", "").encode("utf-8")
        if self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}" and (
            session_key is None or secrets.compare_digest(supplied, session_key.encode())
        ):
            return True
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Endereço local inválido."})
        return False

    def _read_api(self, load: Callable[[], dict[str, Any]]) -> None:
        try:
            payload = load()
        except UiResourceNotFoundError as error:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(error)})
        except SQLAlchemyError as error:
            logger.warning("Local database read failed ({})", type(error).__name__)
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Banco local indisponível. Tente novamente."},
            )
        else:
            self._send_json(HTTPStatus.OK, payload)

    def _handle_action(self) -> None:
        if self.headers.get("X-StreamMark-Request") != "desktop":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Solicitação inválida."})
            return
        action = self.path.removeprefix("/api/actions/")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            max_size = 1048576 if action in {"open-moments-txt", "delete-markers"} else 32768
            if not 0 < size <= max_size:
                raise ValueError("Solicitação inválida.")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("Solicitação inválida.")
            if action in {"edit-marker", "delete-marker"}:
                result = self.server.view_model.mutate_marker(action, payload)
            elif action == "delete-markers":
                result = self.server.view_model.delete_markers(payload)
            elif self.server.desktop_action is not None:
                result = self.server.desktop_action(action, payload)
            else:
                raise LookupError("Ação indisponível.")
        except LookupError:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Registro ou ação indisponível."})
        except TwitchError as error:
            logger.warning("Twitch desktop action {} failed ({})", action, type(error).__name__)
            message = str(error)
            if isinstance(error, SecureStorageUnavailableError):
                message = "O StreamMark não conseguiu acessar o cofre de credenciais do sistema."
            elif isinstance(error, TwitchAuthenticationRequiredError):
                message = "A conta Twitch não pôde ser validada. Autorize novamente no navegador."
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": message})
        except (
            ValueError,
            OSError,
            SQLAlchemyError,
            ObsUnavailableError,
            ObsProtocolError,
        ) as error:
            logger.warning("Desktop action failed ({})", type(error).__name__)
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"error": "Ação falhou. Confira os dados e a conexão."}
            )
        else:
            self._send_json(HTTPStatus.OK, result)

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https: data:; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
