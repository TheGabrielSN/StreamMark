"""Command-line entry point for the local StreamMark desktop application."""

import argparse
from collections.abc import Sequence

from streammark import __version__
from streammark.core.paths import AppPaths
from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.ui.viewmodels import WebUiViewModel


def main(argv: Sequence[str] | None = None) -> int:
    """Start the native HTML-powered window or print version information."""
    parser = argparse.ArgumentParser(prog="streammark")
    parser.add_argument("--version", action="store_true", help="show the StreamMark version")
    parser.add_argument("--self-test", action="store_true", help="check the bundled desktop UI")
    parser.add_argument("--port", type=int, default=0, help="internal loopback port")
    args = parser.parse_args(argv)
    if args.version:
        print(f"StreamMark {__version__}")
        return 0
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    from streammark.ui.desktop_runtime import DesktopRuntime

    if args.self_test:
        from streammark.ui.desktop import smoke_test

        return smoke_test()

    paths = AppPaths.for_current_user()
    with Database(paths.database_path) as database:
        upgrade_database(database)
        from streammark.ui.desktop import run_desktop_application

        runtime = DesktopRuntime(database, paths.config_dir / "settings.json", paths.cache_dir)
        try:
            runtime.start()
            return run_desktop_application(
                WebUiViewModel(database, runtime_state=runtime.state),
                port=args.port,
                capture_handler=runtime.submit_capture,
                runtime=runtime,
            )
        finally:
            runtime.stop()


if __name__ == "__main__":  # pragma: no cover - exercised by the entrypoint smoke test
    raise SystemExit(main())
