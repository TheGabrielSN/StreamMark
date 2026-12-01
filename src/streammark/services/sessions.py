"""Resolve local streaming sessions from consecutive OBS status samples."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from threading import RLock
from typing import TypeVar
from uuid import UUID, uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from streammark.database import Database
from streammark.database.models import SteamAchievementEvent, TimelineSample
from streammark.domain import ObsStreamSnapshot, Stream, StreamStatus
from streammark.repositories import MarkerRepository, StreamRepository

T = TypeVar("T")


class SessionAction(StrEnum):
    """Result of applying one OBS sample to local session state."""

    INACTIVE = "inactive"
    STARTED = "started"
    CONTINUED = "continued"
    RECONNECTING = "reconnecting"
    ENDED = "ended"
    RESTARTED = "restarted"


@dataclass(frozen=True, slots=True)
class SessionObservation:
    """Session state produced by one OBS observation."""

    action: SessionAction
    stream: Stream | None
    ended_stream_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class _SessionPlan:
    observation: SessionObservation
    current: Stream | None
    last_duration_ms: int | None


class StreamSessionService:
    """Maintain a local session without merging streams solely by date.

    A process restart loses the in-memory OBS continuity evidence. If OBS is
    already active, any stale local active row is ended and a new local session
    is created. A later Twitch stream ID can reconcile that ambiguity.
    """

    def __init__(
        self,
        database: Database,
        *,
        uuid_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        self._database = database
        self._uuid_factory = uuid_factory
        self._current: Stream | None = None
        self._last_duration_ms: int | None = None
        self._lock = RLock()

    @property
    def current_stream(self) -> Stream | None:
        """Return the session currently linked to this process's OBS continuity."""
        with self._lock:
            return self._current

    def observe(self, snapshot: ObsStreamSnapshot) -> SessionObservation:
        """Apply and commit one stream-status sample without extra persistence."""
        observation, _ = self.transact(snapshot, lambda observation, session: None)
        return observation

    def transact(
        self,
        snapshot: ObsStreamSnapshot,
        operation: Callable[[SessionObservation, Session], T],
    ) -> tuple[SessionObservation, T]:
        """Persist a session transition and a caller operation in one transaction.

        In-memory continuity advances only after the database commit succeeds.
        This allows marker creation and related session changes to be atomic.
        """
        with self._lock:
            with self._database.transaction() as session:
                plan = self._plan(snapshot, StreamRepository(session))
                result = operation(plan.observation, session)
            self._current = plan.current
            self._last_duration_ms = plan.last_duration_ms
            return plan.observation, result

    def reconcile_twitch_session(
        self,
        twitch_stream_id: str,
        twitch_started_at: datetime,
    ) -> Stream | None:
        """Attach or merge the current local session using a reliable Twitch ID."""
        with self._lock:
            if self._current is None:
                return None
            current = self._current
            with self._database.transaction() as session:
                streams = StreamRepository(session)
                existing = streams.get_by_twitch_id(twitch_stream_id)
                if existing is None or existing.id == current.id:
                    reconciled = Stream(
                        id=current.id,
                        twitch_stream_id=twitch_stream_id,
                        started_at=twitch_started_at,
                        ended_at=None,
                        vod_id=current.vod_id,
                        status=StreamStatus.ACTIVE,
                    )
                    streams.update(reconciled)
                else:
                    MarkerRepository(session).reassign_stream(current.id, existing.id)
                    for model in (TimelineSample, SteamAchievementEvent):
                        session.execute(
                            update(model)
                            .where(model.stream_id == current.id)
                            .values(stream_id=existing.id)
                        )
                    streams.delete(current.id)
                    reconciled = Stream(
                        id=existing.id,
                        twitch_stream_id=twitch_stream_id,
                        started_at=twitch_started_at,
                        ended_at=None,
                        vod_id=existing.vod_id,
                        status=StreamStatus.ACTIVE,
                    )
                    streams.update(reconciled)
            self._current = reconciled
            return reconciled

    def _plan(self, snapshot: ObsStreamSnapshot, repository: StreamRepository) -> _SessionPlan:
        if snapshot.output_reconnecting:
            return _SessionPlan(
                SessionObservation(SessionAction.RECONNECTING, self._current),
                self._current,
                self._last_duration_ms,
            )
        if not snapshot.output_active:
            return self._plan_inactive(snapshot, repository)
        if self._current is None:
            return self._plan_start_after_unknown_gap(snapshot, repository)
        if (
            self._last_duration_ms is not None
            and snapshot.output_duration_ms < self._last_duration_ms
        ):
            return self._plan_restart_after_duration_reset(snapshot, repository)

        return _SessionPlan(
            SessionObservation(SessionAction.CONTINUED, self._current),
            self._current,
            snapshot.output_duration_ms,
        )

    def _plan_inactive(
        self,
        snapshot: ObsStreamSnapshot,
        repository: StreamRepository,
    ) -> _SessionPlan:
        if self._current is None:
            stale_streams = repository.list_active()
            for stale_stream in stale_streams:
                repository.update(self._ended_copy(stale_stream, snapshot))
            ended_ids = tuple(stream.id for stream in stale_streams)
            action = SessionAction.ENDED if ended_ids else SessionAction.INACTIVE
            return _SessionPlan(
                SessionObservation(action, None, ended_ids),
                None,
                None,
            )

        ended_stream = self._ended_copy(self._current, snapshot)
        repository.update(ended_stream)
        return _SessionPlan(
            SessionObservation(SessionAction.ENDED, None, (ended_stream.id,)),
            None,
            None,
        )

    def _plan_start_after_unknown_gap(
        self,
        snapshot: ObsStreamSnapshot,
        repository: StreamRepository,
    ) -> _SessionPlan:
        stream = self._new_stream(snapshot)
        stale_streams = repository.list_active()
        for stale_stream in stale_streams:
            repository.update(self._ended_copy(stale_stream, snapshot))
        repository.add(stream)
        return _SessionPlan(
            SessionObservation(
                SessionAction.STARTED,
                stream,
                tuple(stale.id for stale in stale_streams),
            ),
            stream,
            snapshot.output_duration_ms,
        )

    def _plan_restart_after_duration_reset(
        self,
        snapshot: ObsStreamSnapshot,
        repository: StreamRepository,
    ) -> _SessionPlan:
        assert self._current is not None
        ended_stream = self._ended_copy(self._current, snapshot)
        new_stream = self._new_stream(snapshot)
        repository.update(ended_stream)
        repository.add(new_stream)
        return _SessionPlan(
            SessionObservation(
                SessionAction.RESTARTED,
                new_stream,
                (ended_stream.id,),
            ),
            new_stream,
            snapshot.output_duration_ms,
        )

    def _new_stream(self, snapshot: ObsStreamSnapshot) -> Stream:
        started_at = snapshot.sampled_at - timedelta(milliseconds=snapshot.output_duration_ms)
        return Stream(
            id=self._uuid_factory(),
            started_at=started_at,
            status=StreamStatus.ACTIVE,
        )

    @staticmethod
    def _ended_copy(stream: Stream, snapshot: ObsStreamSnapshot) -> Stream:
        return Stream(
            id=stream.id,
            twitch_stream_id=stream.twitch_stream_id,
            started_at=stream.started_at,
            ended_at=max(stream.started_at, snapshot.sampled_at),
            vod_id=stream.vod_id,
            status=StreamStatus.ENDED,
        )
