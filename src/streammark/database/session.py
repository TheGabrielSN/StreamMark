"""Engine and transaction lifecycle for SQLite persistence."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Self

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker


def _enable_sqlite_safety(dbapi_connection: object, connection_record: object) -> None:
    """Configure every SQLite connection used by the application."""
    del connection_record
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA busy_timeout = 5000")
    finally:
        cursor.close()


class Database:
    """Own an engine and create one SQLAlchemy session per unit of work."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        url = URL.create("sqlite+pysqlite", database=str(path.resolve()))
        self.engine: Engine = create_engine(url)
        event.listen(self.engine, "connect", _enable_sqlite_safety)
        self._session_factory = sessionmaker(
            bind=self.engine,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
        )

    def new_session(self) -> Session:
        """Return an independent session; the caller owns its lifecycle."""
        return self._session_factory()

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Commit an atomic unit of work or roll it back on failure."""
        session = self.new_session()
        try:
            with session.begin():
                yield session
        finally:
            session.close()

    def close(self) -> None:
        """Release pooled database connections."""
        self.engine.dispose()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc_value, traceback
        self.close()
