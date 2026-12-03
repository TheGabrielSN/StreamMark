"""Track Steam unlocks independently of the manual capture pipeline."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from random import uniform
from threading import Event, Lock, Thread
from time import monotonic
from unicodedata import normalize
from uuid import UUID, uuid4

import httpx
from loguru import logger
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from streammark.database import Database
from streammark.database.models import (
    GameModel,
    MarkerModel,
    SteamAchievementEvent,
    SteamGameMapping,
    SteamSyncState,
    StreamModel,
    TimelineSample,
)
from streammark.domain import GameContext, GameSource, Marker, ObsStreamSnapshot
from streammark.integrations.steam import SteamClient, SteamError
from streammark.integrations.steam.client import SteamAchievement
from streammark.repositories import MarkerRepository
from streammark.services.achievement_overlay import AchievementOverlay

_MAX_GAP = timedelta(seconds=6)
_MATCH_WINDOW = timedelta(seconds=30)
_RECONCILE = timedelta(minutes=5)
_POLL_INTERVAL_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class TrackingTarget:
    steam_id: str
    app_id: int
    game_id: UUID
    stream_id: UUID
    segment: UUID
    source: GameSource
    language: str


@dataclass(frozen=True, slots=True)
class UnmappedGame:
    steam_id: str
    game_id: UUID
    stream_id: UUID


def _normalized_title(title: str) -> str:
    return " ".join(normalize("NFC", title).casefold().split())


def estimate_duration(at: datetime, before: TimelineSample, after: TimelineSample) -> int | None:
    """Interpolate inside one verified interval. Refuse clock and OBS jumps."""
    elapsed = (after.sampled_at - before.sampled_at).total_seconds() * 1000
    clock_delta = after.monotonic_ms - before.monotonic_ms
    duration_delta = after.duration_ms - before.duration_ms
    if (
        before.segment != after.segment
        or before.stream_id != after.stream_id
        or before.game_id != after.game_id
        or not before.sampled_at <= at <= after.sampled_at
        or not 0 < elapsed <= _MAX_GAP.total_seconds() * 1000
        or clock_delta <= 0
        or duration_delta <= 0
        or abs(elapsed - clock_delta) > 1000
        or abs(elapsed - duration_delta) > 1000
    ):
        return None
    fraction = (at - before.sampled_at).total_seconds() * 1000 / elapsed
    return round(before.duration_ms + duration_delta * fraction)


class AchievementTracker:
    """Persist baselines and markers atomically; run Steam I/O on a dedicated worker."""

    def __init__(
        self,
        database: Database,
        load_key: Callable[[str], str | None],
        on_saved: Callable[[], None],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        recovery_account: Callable[[], str | None] = lambda: None,
        overlay: AchievementOverlay | None = None,
    ) -> None:
        self._database = database
        self._load_key = load_key
        self._on_saved = on_saved
        self._clock = clock
        self._recovery_account = recovery_account
        self._overlay = overlay
        self._overlay_catalogs: dict[int, frozenset[str]] = {}
        self._stop = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._target: TrackingTarget | None = None
        self._unmapped: UnmappedGame | None = None
        self._last_sample: TimelineSample | None = None
        self._recent: dict[TrackingTarget, datetime] = {}
        self._confirmed: set[TrackingTarget] = set()

    def start(self) -> None:
        self._thread = Thread(target=self._run, name="streammark-steam-achievements")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        if self._overlay is not None:
            self._overlay.select(None)

    def observe(
        self,
        sample: ObsStreamSnapshot | None,
        stream_id: UUID | None,
        game: GameContext,
        steam_id: str,
        language: str,
        *,
        reliable_game: bool = True,
    ) -> None:
        """Record only active, mapped game footage without performing Steam I/O."""
        if (
            sample is None
            or not sample.output_active
            or sample.output_reconnecting
            or stream_id is None
            or game.game_id is None
            or not steam_id
        ):
            self._clear_target()
            return

        with self._database.transaction() as session:
            mapping = session.get(SteamGameMapping, game.game_id)
            if mapping is None:
                candidate = (
                    UnmappedGame(steam_id, game.game_id, stream_id) if reliable_game else None
                )
                self._clear_target(candidate)
                return
            game_row = session.get(GameModel, game.game_id) if self._overlay is not None else None
            game_name = game_row.name if game_row is not None else ""
            with self._lock:
                previous = self._last_sample
                target = TrackingTarget(
                    steam_id,
                    mapping.app_id,
                    game.game_id,
                    stream_id,
                    self._target.segment if self._target else uuid4(),
                    game.source,
                    language,
                )
                point = TimelineSample(
                    stream_id=stream_id,
                    game_id=game.game_id,
                    segment=target.segment,
                    sampled_at=sample.sampled_at,
                    duration_ms=sample.output_duration_ms,
                    monotonic_ms=round(monotonic() * 1000),
                    steam_id=steam_id,
                    steam_app_id=mapping.app_id,
                )
                if (
                    self._target != target
                    or previous is None
                    or estimate_duration(point.sampled_at, previous, point) is None
                ):
                    target = replace(target, segment=uuid4())
                    point.segment = target.segment
                session.add(point)
            session.flush()
        with self._lock:
            self._unmapped = None
            self._target = target
            self._last_sample = point
            self._recent[target] = self._clock() + _RECONCILE
            if self._overlay is not None:
                self._overlay.select((target.steam_id, target.app_id), game_name)

    def _clear_target(self, candidate: UnmappedGame | None = None) -> None:
        with self._lock:
            self._unmapped = candidate
            self._target = None
            self._last_sample = None
            if self._overlay is not None:
                self._overlay.select(None)

    def suspend(self) -> None:
        with self._lock:
            self._unmapped = None
            self._target = None
            self._last_sample = None
            self._recent.clear()
            self._confirmed.clear()

    def _run(self) -> None:
        failures = 0
        with httpx.Client() as http:
            while not self._stop.is_set():
                try:
                    account = self._recovery_account()
                    if account and self.recover_pending(account):
                        self._on_saved()
                    self._poll_targets(http)
                    failures = 0
                    delay = _POLL_INTERVAL_SECONDS
                except (SteamError, SQLAlchemyError, RuntimeError) as error:
                    failures += 1
                    delay = min(300.0, 30 * (2 ** min(failures, 4))) + uniform(0, 5)
                    if isinstance(error, SteamError):
                        delay = max(delay, error.retry_after_seconds or 0)
                        logger.warning(
                            "Steam achievement poll failed: code={} operation={} app_id={} "
                            "http_status={} transport_error={} retry_in_seconds={:.1f} reason={}",
                            error.code,
                            error.operation or "-",
                            error.app_id or "-",
                            error.http_status or "-",
                            error.transport_error or "-",
                            delay,
                            error,
                        )
                    else:
                        logger.warning(
                            "Steam achievement poll failed: error_type={} retry_in_seconds={:.1f}",
                            type(error).__name__,
                            delay,
                        )
                self._stop.wait(delay)

    def _poll_targets(self, http: httpx.Client) -> None:
        now = self._clock()
        with self._lock:
            self._recent = {target: until for target, until in self._recent.items() if until > now}
            self._confirmed.intersection_update(self._recent)
            active = self._target
            targets = list(self._recent)
            unmapped = self._unmapped
        if unmapped is not None:
            self._try_auto_mapping(http, unmapped)
        if not targets:
            return
        # Fetch each account/AppID once. Try its timeline segments separately below.
        groups: dict[tuple[str, int], list[TrackingTarget]] = {}
        if active is not None:
            groups[(active.steam_id, active.app_id)] = []
        for target in targets:
            groups.setdefault((target.steam_id, target.app_id), []).append(target)
        for (steam_id, app_id), segments in groups.items():
            if self._stop.is_set():
                return
            key = self._load_key(steam_id)
            if not key:
                continue
            steam = SteamClient(http, key)
            if active is not None and active in segments:
                profile = steam.profile(steam_id)
                if profile.gameid != str(app_id):
                    # Presence is corroboration, never an implicit assignment.
                    continue
                with self._lock:
                    if active in self._recent:
                        self._confirmed.add(active)
            with self._lock:
                segments = [target for target in segments if target in self._confirmed]
            if not segments:
                continue
            current = segments[-1]
            achievements = steam.achievements(steam_id, app_id, current.language)
            publish_overlay = active in segments
            with self._lock:
                segments = [target for target in segments if target in self._recent]
                saved = (
                    self.apply_snapshot(current, achievements, segments=segments) if segments else 0
                )
            if saved:
                self._on_saved()
            if publish_overlay and self._overlay is not None:
                self._publish_overlay(steam, current, achievements)

    def _publish_overlay(
        self, steam: SteamClient, target: TrackingTarget, achievements: list[SteamAchievement]
    ) -> None:
        overlay = self._overlay
        if overlay is None:
            return
        catalog = self._overlay_catalogs.get(target.app_id)
        if catalog is None:
            try:
                catalog = frozenset(item.name for item in steam.schema(target.app_id, "english"))
            except SteamError as error:
                logger.debug(
                    "Steam overlay catalog unavailable: app_id={} code={}",
                    target.app_id,
                    error.code,
                )
                return
            self._overlay_catalogs[target.app_id] = catalog
        obtained = {item.apiname for item in achievements if item.achieved}
        with self._lock:
            current = self._target
            if current is not None and (current.steam_id, current.app_id) == (
                target.steam_id,
                target.app_id,
            ):
                overlay.update(len(obtained & catalog), len(catalog))

    def _try_auto_mapping(self, http: httpx.Client, candidate: UnmappedGame) -> None:
        if self._stop.is_set():
            return
        key = self._load_key(candidate.steam_id)
        if not key:
            return
        profile = SteamClient(http, key).profile(candidate.steam_id)
        raw_id = profile.gameid or ""
        title = _normalized_title(profile.gameextrainfo or "")
        if not title or not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 10:
            return
        app_id = int(raw_id)
        if not 0 < app_id < 2**32:
            return
        with self._lock:
            if self._unmapped != candidate or self._stop.is_set():
                return
            with self._database.transaction() as session:
                stream = session.get(StreamModel, candidate.stream_id)
                if stream is None or stream.status != "active":
                    return
                matching_games = [
                    game_id
                    for game_id, name in session.execute(select(GameModel.id, GameModel.name))
                    if _normalized_title(name) == title
                ]
                if matching_games != [candidate.game_id]:
                    return
                conflicting = session.scalar(
                    select(SteamGameMapping.game_id)
                    .where(SteamGameMapping.app_id == app_id)
                    .limit(1)
                )
                if conflicting is not None:
                    return
                # Preserve a mapping the user confirmed while the network request was in flight.
                session.execute(
                    insert(SteamGameMapping)
                    .values(game_id=candidate.game_id, app_id=app_id)
                    .on_conflict_do_nothing(index_elements=["game_id"])
                )
            self._unmapped = None

    def apply_snapshot(
        self,
        target: TrackingTarget,
        achievements: list[SteamAchievement],
        *,
        segments: list[TrackingTarget] | None = None,
    ) -> int:
        """Apply a complete snapshot and return saved/linked markers after commit."""
        now = self._clock()
        incoming = {item.apiname: item.achieved for item in achievements}
        if len(incoming) != len(achievements):
            return 0
        saved = 0
        with self._database.transaction() as session:
            key = (target.steam_id, target.app_id)
            checkpoint = session.get(SteamSyncState, key)
            first_poll = checkpoint is None
            if checkpoint is None:
                checkpoint = SteamSyncState(
                    steam_id=target.steam_id,
                    app_id=target.app_id,
                    snapshot="{}",
                    checked_at=now,
                )
                session.add(checkpoint)
            previous: dict[str, int] = json.loads(checkpoint.snapshot)
            if not previous.keys() <= incoming.keys():
                return 0
            for achievement in achievements:
                if achievement.achieved != 1 or previous.get(achievement.apiname) == 1:
                    continue
                if session.get(SteamAchievementEvent, (*key, achievement.apiname)) is not None:
                    continue
                unlocked_at = _unlock_time(achievement.unlocktime, now)
                if achievement.apiname not in previous and unlocked_at is None:
                    continue
                event = SteamAchievementEvent(
                    steam_id=target.steam_id,
                    app_id=target.app_id,
                    api_name=achievement.apiname,
                    display_name=achievement.name,
                    unlocked_at=unlocked_at,
                    detected_at=now,
                    game_id=target.game_id,
                    status="pending",
                )
                if first_poll:
                    if unlocked_at is None:
                        continue
                    if now - unlocked_at > _RECONCILE:
                        matches = self._persisted_correlations(session, event, segments or [target])
                    else:
                        matches = self._correlations(session, unlocked_at, segments or [target])
                    if len(matches) != 1:
                        continue
                session.add(event)
            checkpoint.snapshot = json.dumps(incoming)
            checkpoint.checked_at = now
            session.flush()
            for event in session.scalars(
                select(SteamAchievementEvent).where(
                    SteamAchievementEvent.steam_id == target.steam_id,
                    SteamAchievementEvent.app_id == target.app_id,
                    SteamAchievementEvent.status == "pending",
                    SteamAchievementEvent.unlocked_at.is_not(None),
                )
            ):
                saved += self._associate(session, event, segments or [target])
        return saved

    def _associate(
        self,
        session: Session,
        event: SteamAchievementEvent,
        segments: list[TrackingTarget],
    ) -> int:
        unlocked_at = event.unlocked_at
        if unlocked_at is None:
            return 0
        matches = (
            self._correlations(session, unlocked_at, segments)
            if event.detected_at - unlocked_at <= _RECONCILE
            else []
        )
        existing_pairs = {(before.id, after.id) for _, before, after, _ in matches}
        matches.extend(
            item
            for item in self._persisted_correlations(session, event, segments)
            if (item[1].id, item[2].id) not in existing_pairs
        )
        if len(matches) != 1:
            return 0
        source, before, after, duration = matches[0]
        event.stream_id, event.game_id = before.stream_id, before.game_id
        event.before_id, event.after_id, event.estimated_ms = before.id, after.id, duration
        manual = list(
            session.scalars(
                select(MarkerModel)
                .where(
                    MarkerModel.stream_id == before.stream_id,
                    MarkerModel.game_id == before.game_id,
                    MarkerModel.origin == "manual",
                    MarkerModel.created_at.between(
                        unlocked_at - _MATCH_WINDOW, unlocked_at + _MATCH_WINDOW
                    ),
                )
                .limit(2)
            )
        )
        if len(manual) > 1:
            return 0
        if manual:
            event.marker_id = manual[0].id
        else:
            marker_id = uuid4()
            MarkerRepository(session).add(
                Marker(
                    id=marker_id,
                    stream_id=before.stream_id,
                    game_id=before.game_id,
                    origin="steam_achievement",
                    game_source=source,
                    obs_duration_ms=duration,
                    created_at=unlocked_at,
                    obs_sampled_at=after.sampled_at,
                )
            )
            event.marker_id = marker_id
        event.status = "associated"
        return 1

    def recover_pending(self, steam_id: str) -> int:
        """Reconcile known unlocks from disk even when another game is open."""
        with self._database.transaction() as session:
            pending = list(
                session.scalars(
                    select(SteamAchievementEvent).where(
                        SteamAchievementEvent.steam_id == steam_id,
                        SteamAchievementEvent.status == "pending",
                        SteamAchievementEvent.unlocked_at.is_not(None),
                    )
                )
            )
            return sum(self._associate(session, event, []) for event in pending)

    def _persisted_correlations(
        self, session: Session, event: SteamAchievementEvent, segments: list[TrackingTarget]
    ) -> list[tuple[GameSource, TimelineSample, TimelineSample, int]]:
        at = event.unlocked_at
        if at is None:
            return []
        context = next(
            (target for target in segments if target.game_id == event.game_id),
            None,
        )
        if context is None and segments:
            return []

        # Legacy samples lacked identity. Use them only with the same confirmed mapping,
        # and when there is no evidence another account monitored this app in this database.
        mapping = session.get(SteamGameMapping, event.game_id)
        other_account = session.scalar(
            select(SteamSyncState.steam_id)
            .where(
                SteamSyncState.app_id == event.app_id,
                SteamSyncState.steam_id != event.steam_id,
            )
            .limit(1)
        )
        allow_legacy = (
            event.detected_at - at <= _RECONCILE
            and mapping is not None
            and mapping.app_id == event.app_id
            and not other_account
        )
        points = session.scalars(
            select(TimelineSample)
            .where(
                TimelineSample.game_id == event.game_id,
                TimelineSample.sampled_at.between(at - _MAX_GAP, at + _MAX_GAP),
            )
            .order_by(TimelineSample.sampled_at, TimelineSample.id)
        )
        grouped: dict[UUID, list[TimelineSample]] = {}
        for point in points:
            grouped.setdefault(point.segment, []).append(point)
        matches = []
        for candidates in grouped.values():
            for before, after in zip(candidates, candidates[1:], strict=False):
                if not before.sampled_at <= at < after.sampled_at:
                    continue
                identity = (before.steam_id, before.steam_app_id)
                if identity != (after.steam_id, after.steam_app_id):
                    continue
                if identity != (event.steam_id, event.app_id) and (
                    identity != (None, None) or not allow_legacy
                ):
                    continue
                duration = estimate_duration(at, before, after)
                if duration is not None:
                    source = context.source if context else GameSource.MANUAL
                    matches.append((source, before, after, duration))
        return matches

    def _correlations(
        self, session: Session, unlocked_at: datetime, segments: list[TrackingTarget]
    ) -> list[tuple[GameSource, TimelineSample, TimelineSample, int]]:
        matches = []
        for target in segments:
            before = self._boundary(session, target, unlocked_at, before=True)
            after = self._boundary(session, target, unlocked_at, before=False)
            if before is None or after is None:
                continue
            duration = estimate_duration(unlocked_at, before, after)
            if duration is not None:
                matches.append((target.source, before, after, duration))
        return matches

    @staticmethod
    def _boundary(
        session: Session,
        target: TrackingTarget,
        at: datetime,
        *,
        before: bool,
    ) -> TimelineSample | None:
        column = TimelineSample.sampled_at
        condition = column <= at if before else column > at
        order = column.desc() if before else column.asc()
        return session.scalar(
            select(TimelineSample)
            .where(TimelineSample.segment == target.segment, condition)
            .order_by(order)
            .limit(1)
        )


def _unlock_time(value: int | None, now: datetime) -> datetime | None:
    if value is None or value <= 0:
        return None
    try:
        result = datetime.fromtimestamp(value, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return result if result <= now else None
