"""Native Qt window that hosts the HTML StreamMark interface locally."""

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock, Thread
from typing import TYPE_CHECKING, override
from urllib.parse import urlparse
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QIcon
from PySide6.QtWebEngineCore import (
    QWebEngineDownloadRequest,
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineUrlRequestInfo,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMenu, QSystemTrayIcon

from streammark.core.config import DEFAULT_TXT_TEMPLATE
from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.integrations.steam.login import SteamLogin
from streammark.ui.server import CaptureHandler, DesktopAction, StreamMarkWebServer
from streammark.ui.viewmodels import JsonObject, WebUiViewModel

if TYPE_CHECKING:
    from streammark.ui.desktop_runtime import DesktopRuntime

CAPTURE_MESSAGES = {
    "steam_achievement_saved": "Conquista Steam registrada.",
    "saved": "Momento salvo.",
    "obs_unavailable": "OBS indisponível.",
    "not_streaming": "Nenhuma transmissão ativa.",
    "obs_reconnecting": "OBS em reconexão.",
    "persistence_failed": "Falha ao salvar o momento.",
    "internal_error": "Falha na captura.",
    "hotkey_error": "Não foi possível registrar o atalho global.",
    "queue_full": "Fila de captura cheia.",
    "stopped": "Captura indisponível.",
}


class AuthorizationBrowser(QObject):
    """Open authorization URLs and exported files on the Qt thread."""

    requested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.requested.connect(self._open, Qt.ConnectionType.QueuedConnection)

    def _open(self, address: str) -> None:
        QDesktopServices.openUrl(QUrl(address))


class LocalUiHost:
    """Own the loopback HTTP transport used only by the embedded window."""

    def __init__(
        self,
        view_model: WebUiViewModel,
        *,
        port: int = 0,
        capture_handler: CaptureHandler | None = None,
        desktop_action: DesktopAction | None = None,
        steam_callback: Callable[[str], bool] | None = None,
        private: bool = False,
    ) -> None:
        self._server = StreamMarkWebServer(
            ("127.0.0.1", port),
            view_model,
            capture_handler=capture_handler,
            desktop_action=desktop_action,
            steam_callback=steam_callback,
            private=private,
        )
        self._thread: Thread | None = None
        self._lock = RLock()

    @property
    def url(self) -> str:
        raw_host, port = self._server.server_address[:2]
        host = raw_host.decode() if isinstance(raw_host, bytes) else raw_host
        return f"http://{host}:{port}/"

    @property
    def session_key(self) -> str | None:
        return self._server.session_key

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = Thread(
                target=self._server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="streammark-local-ui",
                daemon=False,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
        if thread is None:
            return
        self._server.shutdown()
        self._server.server_close()
        thread.join(timeout=2)
        if thread.is_alive():
            raise RuntimeError("Local UI server did not stop in time")
        with self._lock:
            if self._thread is thread:
                self._thread = None


class LocalSessionHeader(QWebEngineUrlRequestInterceptor):
    """Attach the ephemeral credential exclusively to the desktop origin."""

    def __init__(self, local_url: str, key: str, profile: QWebEngineProfile) -> None:
        super().__init__(profile)
        self._origin = QUrl(local_url)
        self._key = key.encode()

    @override
    def interceptRequest(self, info: QWebEngineUrlRequestInfo, /) -> None:
        url = info.requestUrl()
        if (
            url.scheme() == self._origin.scheme()
            and url.host() == self._origin.host()
            and url.port() == self._origin.port()
        ):
            info.setHttpHeader(b"X-StreamMark-Session", self._key)


class LocalNavigationPage(QWebEnginePage):
    """Keep top-level navigation inside the private StreamMark origin."""

    def __init__(self, local_url: str, profile: QWebEngineProfile, parent: QWebEngineView) -> None:
        super().__init__(profile, parent)
        parsed = urlparse(local_url)
        self._allowed_host = parsed.hostname
        self._allowed_port = parsed.port
        self.setBackgroundColor(QColor("#09090b"))

    @override
    def acceptNavigationRequest(
        self,
        url: QUrl | str,
        navigation_type: QWebEnginePage.NavigationType,
        is_main_frame: bool,
    ) -> bool:
        if not is_main_frame:
            return True
        requested_url = QUrl(url)
        if (
            navigation_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked
            and requested_url.scheme() == "https"
            and (
                (requested_url.authority(), requested_url.path())
                in {("www.twitch.tv", "/activate"), ("dev.twitch.tv", "/console/apps")}
            )
        ):
            QDesktopServices.openUrl(requested_url)
            return False
        return (
            requested_url.scheme() == "http"
            and requested_url.host() == self._allowed_host
            and requested_url.port() == self._allowed_port
        )


class StreamMarkWindow(QMainWindow):
    """Native application shell with the cross-platform HTML presentation."""

    def __init__(
        self,
        local_url: str,
        runtime: "DesktopRuntime | None" = None,
        *,
        session_key: str | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("StreamMark")
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("web") / "streammark.svg")))
        self.setMinimumSize(900, 640)
        self.resize(1280, 720)

        browser = QWebEngineView(self)
        browser.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        profile = QWebEngineProfile(self)
        if session_key is not None:
            interceptor = LocalSessionHeader(local_url, session_key, profile)
            profile.setUrlRequestInterceptor(interceptor)
            self._session_header = interceptor
        browser.setPage(LocalNavigationPage(local_url, profile, browser))
        browser.load(QUrl(local_url))
        self.setCentralWidget(browser)
        self._browser = browser
        self._runtime = runtime
        self._quitting = False
        self._last_notice: float | None = None
        browser.page().profile().downloadRequested.connect(self._download)
        self._tray = QSystemTrayIcon(self)
        if runtime is not None and QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.setIcon(self.windowIcon())
            self._tray.setToolTip("StreamMark")
            menu = QMenu(self)
            menu.addAction("Abrir StreamMark", self._restore)
            menu.addAction("Marcar momento", lambda: runtime.submit_capture())
            menu.addAction("Configurações", self._open_settings)
            menu.addSeparator()
            menu.addAction("Sair", self._quit)
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._tray_activated)
            self._tray.show()
        if runtime is not None:
            self._feedback_timer = QTimer(self)
            self._feedback_timer.timeout.connect(self._feedback)
            self._feedback_timer.start(200)

    def show_centered(self) -> None:
        """Open the window centered in the primary screen's usable area."""
        screen = QApplication.primaryScreen()
        self.setScreen(screen)
        available = screen.availableGeometry()
        self.resize(min(self.width(), available.width()), min(self.height(), available.height()))
        self.show()
        frame = self.frameGeometry()
        self.move(
            max(available.left(), available.x() + (available.width() - frame.width()) // 2),
            max(available.top(), available.y() + (available.height() - frame.height()) // 2),
        )

    @override
    def closeEvent(self, event: QCloseEvent, /) -> None:
        if (
            not self._quitting
            and self._runtime
            and self._runtime.saved_settings.close_to_tray
            and self._tray.isVisible()
        ):
            self.hide()
            event.ignore()
            return
        self._tray.hide()
        super().closeEvent(event)

    def _restore(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _open_settings(self) -> None:
        self._restore()
        self._browser.page().runJavaScript("window.location.hash = 'configuracoes'")

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._restore()

    def _quit(self) -> None:
        self._quitting = True
        self.close()
        QApplication.quit()

    def _feedback(self) -> None:
        if self._runtime is None or (notice := self._runtime.notice) is None:
            return
        if notice["id"] == self._last_notice:
            return
        self._last_notice = notice["id"]
        status = notice["status"]
        if status == "saved" and self._runtime.saved_settings.sound:
            QApplication.beep()
        message = CAPTURE_MESSAGES.get(status)
        if message and self._tray.isVisible() and (self.isHidden() or self.isMinimized()):
            self._tray.showMessage("StreamMark", message)

    def _download(self, request: QWebEngineDownloadRequest) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Exportar momentos", request.suggestedFileName(), "Arquivos CSV (*.csv)"
        )
        if path:
            destination = Path(path)
            request.setDownloadDirectory(str(destination.parent))
            request.setDownloadFileName(destination.name)
            request.accept()
        else:
            request.cancel()


def run_desktop_application(
    view_model: WebUiViewModel,
    *,
    port: int = 0,
    capture_handler: CaptureHandler | None = None,
    runtime: "DesktopRuntime | None" = None,
) -> int:
    """Run the native window and release its local server on every exit path."""
    application = QApplication.instance()
    if application is None:
        application = QApplication(["StreamMark"])
    if not isinstance(application, QApplication):
        raise RuntimeError("A non-GUI Qt application is already running")
    application.setApplicationName("StreamMark")
    application.setApplicationDisplayName("StreamMark")
    application.setOrganizationName("StreamMark")

    browser = AuthorizationBrowser()
    steam_login = SteamLogin(on_verified=runtime.connect_steam if runtime else None)

    def desktop_action(action: str, payload: JsonObject) -> JsonObject:
        if action == "open-moments-txt":
            marker_ids = payload.get("marker_ids")
            if marker_ids is not None and (
                not isinstance(marker_ids, list) or not all(isinstance(i, str) for i in marker_ids)
            ):
                raise ValueError("Seleção inválida.")
            content = view_model.moments_text(
                str(payload.get("group")),
                str(payload.get("id")),
                marker_ids,
                runtime.saved_settings.txt_template if runtime else DEFAULT_TXT_TEMPLATE,
            )
            path = Path(export_directory) / f"streammark-momentos-{uuid4().hex[:8]}.txt"
            path.write_text(content, encoding="utf-8-sig")
            browser.requested.emit(QUrl.fromLocalFile(str(path)).toString())
            return {}
        if runtime is None:
            raise LookupError("Ação indisponível.")
        if action == "steam-login-start":
            browser.requested.emit(steam_login.begin(host.url))
            return {"status": "pending"}
        if action == "steam-login-status":
            return {"status": steam_login.status()["status"]}
        result = runtime.action(action, payload)
        if action == "twitch-start" and result.get("configured"):
            browser.requested.emit(result["url"])
        return result

    host = LocalUiHost(
        view_model,
        port=port,
        capture_handler=capture_handler,
        desktop_action=desktop_action,
        steam_callback=steam_login.complete if runtime else None,
        private=True,
    )
    with TemporaryDirectory(prefix="streammark-exports-") as export_directory:
        host.start()
        try:
            window = StreamMarkWindow(host.url, runtime, session_key=host.session_key)
            window.show_centered()
            return application.exec()
        finally:
            host.stop()


def smoke_test() -> int:
    """Validate packaged migrations, Qt WebEngine and the local UI in isolation."""
    app = QApplication(["StreamMark"])
    with TemporaryDirectory(prefix="streammark-smoke-") as directory:
        with Database(Path(directory) / "streammark.db") as database:
            upgrade_database(database)
            host = LocalUiHost(WebUiViewModel(database), private=True)
            host.start()
            try:
                window = StreamMarkWindow(host.url, session_key=host.session_key)
                page = window._browser.page()

                def inspect(value: object) -> None:
                    if isinstance(value, str) and value.startswith("StreamMark "):
                        app.exit(0)

                timer = QTimer(window)
                timer.timeout.connect(
                    lambda: page.runJavaScript(
                        "document.getElementById('app-version')?.textContent", inspect
                    )
                )
                timer.start(100)
                timeout = QTimer(window)
                timeout.setSingleShot(True)
                timeout.timeout.connect(lambda: app.exit(1))
                timeout.start(15000)
                try:
                    return app.exec()
                finally:
                    timer.stop()
                    timeout.stop()
                    window.close()
            finally:
                host.stop()
