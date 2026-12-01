"""Marker persistence and session/game lookups."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from streammark.database.models import MarkerModel
from streammark.domain import GameSource, Marker


def _to_entity(model: MarkerModel) -> Marker:
    return Marker(
        id=model.id,
        stream_id=model.stream_id,
        game_id=model.game_id,
        obs_duration_ms=model.obs_duration_ms,
        created_at=model.created_at,
        obs_sampled_at=model.obs_sampled_at,
        twitch_position_seconds=model.twitch_position_seconds,
        game_source=GameSource(model.game_source),
        note=model.note,
        origin=model.origin,
    )


class MarkerRepository:
    """Persist markers without committing the unit of work."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, marker: Marker) -> None:
        """Stage a marker and flush database constraints without committing."""
        self._session.add(
            MarkerModel(
                id=marker.id,
                stream_id=marker.stream_id,
                game_id=marker.game_id,
                obs_duration_ms=marker.obs_duration_ms,
                created_at=marker.created_at,
                obs_sampled_at=marker.obs_sampled_at,
                twitch_position_seconds=marker.twitch_position_seconds,
                game_source=marker.game_source.value,
                note=marker.note,
                origin=marker.origin,
            )
        )
        self._session.flush()

    def get(self, marker_id: UUID) -> Marker | None:
        """Return a marker by its local identifier."""
        model = self._session.get(MarkerModel, marker_id)
        return _to_entity(model) if model is not None else None

    def edit(self, marker_id: UUID, note: str | None, game_id: UUID | None) -> bool:
        model = self._session.get(MarkerModel, marker_id)
        if model is None:
            return False
        model.note = note
        if model.game_id != game_id:
            model.game_id = game_id
            model.game_source = (GameSource.MANUAL if game_id else GameSource.UNKNOWN).value
        return True

    def delete(self, marker_id: UUID) -> bool:
        model = self._session.get(MarkerModel, marker_id)
        if model is None:
            return False
        self._session.delete(model)
        return True

    def list_by_stream(self, stream_id: UUID) -> list[Marker]:
        """Return session markers ordered by OBS duration."""
        models = self._session.scalars(
            select(MarkerModel)
            .where(MarkerModel.stream_id == stream_id)
            .order_by(MarkerModel.obs_duration_ms, MarkerModel.created_at)
        )
        return [_to_entity(model) for model in models]

    def list_by_game(self, game_id: UUID | None) -> list[Marker]:
        """Return game markers, using ``None`` for the virtual unknown collection."""
        condition: ColumnElement[bool]
        if game_id is None:
            condition = MarkerModel.game_id.is_(None)
        else:
            condition = MarkerModel.game_id == game_id
        models = self._session.scalars(
            select(MarkerModel)
            .where(condition)
            .order_by(MarkerModel.created_at, MarkerModel.obs_duration_ms)
        )
        return [_to_entity(model) for model in models]

    def unknown_summary(self) -> tuple[int, datetime | None]:
        count, latest = self._session.execute(
            select(func.count(MarkerModel.id), func.max(MarkerModel.created_at)).where(
                MarkerModel.game_id.is_(None)
            )
        ).one()
        return count, latest

    def recent_by_stream(self, stream_id: UUID) -> tuple[int, list[Marker]]:
        condition = MarkerModel.stream_id == stream_id
        count = self._session.scalar(select(func.count()).select_from(MarkerModel).where(condition))
        rows = self._session.scalars(
            select(MarkerModel)
            .where(condition)
            .order_by(MarkerModel.obs_duration_ms.desc(), MarkerModel.created_at.desc())
            .limit(8)
        )
        return count or 0, [_to_entity(row) for row in rows]

    def reassign_stream(self, source_stream_id: UUID, target_stream_id: UUID) -> None:
        """Move markers while reconciling two local rows for one Twitch stream."""
        self._session.execute(
            update(MarkerModel)
            .where(MarkerModel.stream_id == source_stream_id)
            .values(stream_id=target_stream_id)
        )
        self._session.flush()
