"""Streaming session persistence."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from streammark.database.models import MarkerModel, StreamModel
from streammark.domain import Stream, StreamStatus


def _to_entity(model: StreamModel) -> Stream:
    return Stream(
        id=model.id,
        twitch_stream_id=model.twitch_stream_id,
        started_at=model.started_at,
        ended_at=model.ended_at,
        vod_id=model.vod_id,
        status=StreamStatus(model.status),
    )


class StreamRepository:
    """Persist streaming sessions without committing the unit of work."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, stream: Stream) -> None:
        """Stage a stream and flush database constraints without committing."""
        self._session.add(
            StreamModel(
                id=stream.id,
                twitch_stream_id=stream.twitch_stream_id,
                started_at=stream.started_at,
                ended_at=stream.ended_at,
                vod_id=stream.vod_id,
                status=stream.status.value,
            )
        )
        self._session.flush()

    def get(self, stream_id: UUID) -> Stream | None:
        """Return a stream by its local identifier."""
        model = self._session.get(StreamModel, stream_id)
        return _to_entity(model) if model is not None else None

    def get_by_twitch_id(self, twitch_stream_id: str) -> Stream | None:
        """Return a stream reconciled with a Twitch stream identifier."""
        model = self._session.scalar(
            select(StreamModel).where(StreamModel.twitch_stream_id == twitch_stream_id)
        )
        return _to_entity(model) if model is not None else None

    def list_active(self) -> list[Stream]:
        """Return all sessions still marked active, oldest first."""
        models = self._session.scalars(
            select(StreamModel)
            .where(StreamModel.status == StreamStatus.ACTIVE.value)
            .order_by(StreamModel.started_at)
        )
        return [_to_entity(model) for model in models]

    def list_with_markers(self) -> list[tuple[Stream, int]]:
        """Return recorded broadcasts and their moment counts, newest first."""
        counts = (
            select(MarkerModel.stream_id, func.count().label("total"))
            .group_by(MarkerModel.stream_id)
            .subquery()
        )
        rows = self._session.execute(
            select(StreamModel, counts.c.total)
            .join(counts, counts.c.stream_id == StreamModel.id)
            .order_by(StreamModel.started_at.desc(), StreamModel.id)
        )
        return [(_to_entity(model), total) for model, total in rows]

    def update(self, stream: Stream) -> None:
        """Update an existing stream and flush without committing."""
        model = self._session.get(StreamModel, stream.id)
        if model is None:
            raise StreamNotFoundError(stream.id)
        model.twitch_stream_id = stream.twitch_stream_id
        model.started_at = stream.started_at
        model.ended_at = stream.ended_at
        model.vod_id = stream.vod_id
        model.status = stream.status.value
        self._session.flush()

    def delete(self, stream_id: UUID) -> None:
        """Delete an empty local stream row after reliable reconciliation."""
        model = self._session.get(StreamModel, stream_id)
        if model is None:
            raise StreamNotFoundError(stream_id)
        self._session.delete(model)
        self._session.flush()


class StreamNotFoundError(LookupError):
    """A stream selected for update no longer exists."""

    def __init__(self, stream_id: UUID) -> None:
        self.stream_id = stream_id
        super().__init__(f"Stream {stream_id} was not found")
