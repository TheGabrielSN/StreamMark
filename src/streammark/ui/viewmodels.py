"""Serializable view models for the local HTML interface."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from streammark import __version__
from streammark.core.config import DEFAULT_TXT_TEMPLATE
from streammark.database import Database
from streammark.database.models import (
    GameModel,
    SteamAchievementEvent,
    SteamGameMapping,
    SteamSyncState,
)
from streammark.domain import Game, Marker, Stream
from streammark.repositories import GameRepository, MarkerRepository, StreamRepository

JsonObject = dict[str, Any]


class UiResourceNotFoundError(LookupError):
    """A game requested by the interface does not exist."""


@dataclass(frozen=True, slots=True)
class UiRuntimeState:
    """Volatile integration state supplied without making network calls."""

    obs_status: str = "disconnected"
    twitch_status: str = "disconnected"
    steam_status: str = "disconnected"
    current_stream_id: UUID | None = None
    current_duration_ms: int = 0
    hotkey: str = "F9"
    can_capture: bool = False
    current_game_id: UUID | None = None
    notification: JsonObject | None = None
    hotkey_registered: bool = False
    steam_automatic: bool = False
    steam_account_id: str | None = None


class WebUiViewModel:
    """Build browser-safe snapshots from short-lived SQLAlchemy sessions."""

    def __init__(
        self,
        database: Database,
        *,
        runtime_state: Callable[[], UiRuntimeState] = UiRuntimeState,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._database = database
        self._runtime_state = runtime_state
        self._utc_clock = utc_clock

    def snapshot(self, search: str | None = None) -> JsonObject:
        """Return the transmission summary and searchable game library."""
        state = self._runtime_state()
        with self._database.new_session() as session:
            games = GameRepository(session)
            markers = MarkerRepository(session)
            streams = StreamRepository(session)
            summaries = games.list_summaries(search)
            broadcasts = [
                {
                    "id": str(stream.id),
                    "started_at": _iso(stream.started_at),
                    "status": stream.status.value,
                    "marker_count": count,
                }
                for stream, count in streams.list_with_markers()
            ]
            steam_apps = {
                mapping.game_id: mapping.app_id
                for mapping in session.scalars(
                    select(SteamGameMapping).where(
                        SteamGameMapping.game_id.in_(
                            [summary.game_id for summary in summaries if summary.marker_count]
                        )
                    )
                )
            }
            cards = [
                {
                    "id": str(summary.game_id),
                    "name": summary.name,
                    "cover_url": summary.cover_url,
                    "steam_app_id": steam_apps.get(summary.game_id),
                    "marker_count": summary.marker_count,
                    "last_marker_at": _iso(summary.last_marker_at),
                    "is_unknown": False,
                }
                for summary in summaries
                if summary.marker_count > 0
            ]
            unknown_count, unknown_latest = (
                markers.unknown_summary() if _matches_unknown_search(search) else (0, None)
            )
            if unknown_count:
                cards.append(
                    {
                        "id": "unknown",
                        "name": "Jogo desconhecido",
                        "cover_url": None,
                        "marker_count": unknown_count,
                        "last_marker_at": _iso(unknown_latest),
                        "is_unknown": True,
                    }
                )
            cards.sort(key=lambda item: item["last_marker_at"] or "", reverse=True)

            current_stream = self._resolve_current_stream(streams, state)
            current_count, current_markers = (
                markers.recent_by_stream(current_stream.id) if current_stream else (0, [])
            )
            current_game = games.get(state.current_game_id) if state.current_game_id else None
            mapping = session.get(SteamGameMapping, current_game.id) if current_game else None
            events = _achievement_payloads(session, current_markers)
            game_ids = {marker.game_id for marker in current_markers if marker.game_id is not None}
            game_names = {
                game.id: game.name
                for game in session.scalars(select(GameModel).where(GameModel.id.in_(game_ids)))
            }
            steam_tracking = None
            if state.steam_automatic and state.steam_account_id and mapping:
                sync = session.get(SteamSyncState, (state.steam_account_id, mapping.app_id))
                last_saved = session.scalar(
                    select(SteamAchievementEvent)
                    .where(
                        SteamAchievementEvent.steam_id == state.steam_account_id,
                        SteamAchievementEvent.app_id == mapping.app_id,
                        SteamAchievementEvent.game_id == mapping.game_id,
                        SteamAchievementEvent.status == "associated",
                        SteamAchievementEvent.marker_id.is_not(None),
                    )
                    .order_by(SteamAchievementEvent.detected_at.desc())
                    .limit(1)
                )
                steam_tracking = {
                    "checked_at": _iso(sync.checked_at if sync else None),
                    "last_detected_at": _iso(last_saved.detected_at if last_saved else None),
                    "last_duration_ms": last_saved.estimated_ms if last_saved else None,
                }

        return {
            "app": {"name": "StreamMark", "version": __version__},
            "connections": {
                "obs": state.obs_status,
                "twitch": state.twitch_status,
                "steam": state.steam_status,
            },
            "stream": {
                "active": state.can_capture,
                "duration_ms": state.current_duration_ms,
                "hotkey": state.hotkey,
                "hotkey_registered": state.hotkey_registered,
                "can_capture": state.can_capture,
                "session_id": str(current_stream.id) if current_stream is not None else None,
                "started_at": _iso(current_stream.started_at) if current_stream else None,
                "game": _game_payload(current_game),
                "steam_automatic": state.steam_automatic,
                "steam_app_id": mapping.app_id if mapping else None,
                "steam_tracking": steam_tracking,
                "moments": [
                    {
                        **_marker_payload(marker, events),
                        "game_name": game_names.get(marker.game_id) if marker.game_id else None,
                    }
                    for marker in current_markers
                ],
                "moment_count": current_count,
            },
            "library": {"games": cards, "total_games": len(cards), "lives": broadcasts},
            "game_options": [{"id": str(game.game_id), "name": game.name} for game in summaries],
            "notification": state.notification,
            "updated_at": _iso(self._utc_clock()),
        }

    def mutate_marker(self, action: str, payload: JsonObject) -> JsonObject:
        marker_id = UUID(str(payload.get("id")))
        with self._database.transaction() as session:
            markers = MarkerRepository(session)
            if action == "delete-marker":
                found = markers.delete(marker_id)
            else:
                note = payload.get("note")
                if not isinstance(note, str) or len(note) > 4000:
                    raise ValueError("Anotação inválida (máximo de 4000 caracteres).")
                game_id = UUID(str(payload["game_id"])) if payload.get("game_id") else None
                if game_id and GameRepository(session).get(game_id) is None:
                    raise UiResourceNotFoundError("Jogo não encontrado.")
                found = markers.edit(marker_id, note.strip() or None, game_id)
            if not found:
                raise UiResourceNotFoundError("Momento não encontrado.")
        return {}

    def delete_markers(self, payload: JsonObject) -> JsonObject:
        """Delete all selected moments in one transaction."""
        values = payload.get("ids")
        if (
            not isinstance(values, list)
            or not values
            or not all(isinstance(value, str) for value in values)
        ):
            raise ValueError("Selecione os momentos que deseja excluir.")
        marker_ids = dict.fromkeys(UUID(value) for value in values)
        with self._database.transaction() as session:
            markers = MarkerRepository(session)
            for marker_id in marker_ids:
                if not markers.delete(marker_id):
                    raise UiResourceNotFoundError("Momento não encontrado.")
        return {"deleted": len(marker_ids)}

    def game_detail(self, identifier: str) -> JsonObject:
        """Return markers grouped by session rather than calendar date."""
        game_id = _parse_game_identifier(identifier)
        with self._database.new_session() as session:
            games = GameRepository(session)
            marker_repository = MarkerRepository(session)
            stream_repository = StreamRepository(session)
            game = games.get(game_id) if game_id is not None else None
            if game_id is not None and game is None:
                raise UiResourceNotFoundError(f"Game {identifier} was not found")
            markers = marker_repository.list_by_game(game_id)
            mapping = session.get(SteamGameMapping, game_id) if game_id else None
            pending_steam = session.scalar(
                select(func.count())
                .select_from(SteamAchievementEvent)
                .where(
                    SteamAchievementEvent.game_id == game_id,
                    SteamAchievementEvent.status == "pending",
                )
            )
            events = _achievement_payloads(session, markers)
            if game_id is None and not markers:
                raise UiResourceNotFoundError("Unknown-game collection is empty")

            grouped: dict[UUID, tuple[Stream, list[Marker]]] = {}
            for marker in markers:
                if marker.stream_id not in grouped:
                    stream = stream_repository.get(marker.stream_id)
                    if stream is None:
                        continue
                    grouped[marker.stream_id] = (stream, [])
                grouped[marker.stream_id][1].append(marker)

        sessions: list[JsonObject] = [
            {
                "id": str(stream.id),
                "started_at": _iso(stream.started_at),
                "ended_at": _iso(stream.ended_at),
                "status": stream.status.value,
                "moments": [_marker_payload(marker, events) for marker in session_markers],
            }
            for stream, session_markers in grouped.values()
        ]
        sessions.sort(key=lambda item: str(item["started_at"]), reverse=True)
        return {
            "game": _game_payload(game)
            if game is not None
            else {
                "id": "unknown",
                "name": "Jogo desconhecido",
                "cover_url": None,
                "is_unknown": True,
            },
            "marker_count": len(markers),
            "steam_app_id": mapping.app_id if mapping else None,
            "pending_steam": pending_steam or 0,
            "sessions": sessions,
        }

    def live_detail(self, identifier: str) -> JsonObject:
        """Group a broadcast in marker order, starting a group at each game change."""
        stream_id = _parse_game_identifier(identifier)
        with self._database.new_session() as session:
            stream = StreamRepository(session).get(stream_id) if stream_id else None
            if stream is None:
                raise UiResourceNotFoundError(f"Broadcast {identifier} was not found")
            moments = MarkerRepository(session).list_by_stream(stream.id)
            games = GameRepository(session)
            events = _achievement_payloads(session, moments)
            groups = []
            for game_id, markers in groupby(moments, key=lambda marker: marker.game_id):
                game = games.get(game_id) if game_id else None
                groups.append(
                    {
                        "game_name": game.name if game else "Jogo desconhecido",
                        "moments": [_marker_payload(marker, events) for marker in markers],
                    }
                )
        return {
            "id": str(stream.id),
            "started_at": _iso(stream.started_at),
            "status": stream.status.value,
            "marker_count": len(moments),
            "groups": groups,
        }

    def moments_text(
        self,
        group: str,
        identifier: str,
        marker_ids: Collection[str] | None,
        template: str = DEFAULT_TXT_TEMPLATE,
    ) -> str:
        """Format selected moments, or the entire requested detail when no IDs were supplied."""
        if group == "live":
            groups = [
                (entry["game_name"], entry["moments"])
                for entry in self.live_detail(identifier)["groups"]
            ]
        elif group == "game":
            detail = self.game_detail(identifier)
            groups = [(detail["game"]["name"], entry["moments"]) for entry in detail["sessions"]]
        else:
            raise ValueError("Selecione um jogo ou uma live.")
        selected = set(marker_ids or ())
        lines = []
        matched = set()
        for game_name, moments in groups:
            for moment in moments:
                if selected and moment["id"] not in selected:
                    continue
                matched.add(moment["id"])
                seconds = moment["obs_duration_ms"] // 1000
                hours, remainder = divmod(seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                for event in moment["steam_achievements"] or [{}]:
                    saved_at = datetime.fromisoformat(
                        event.get("detected_at") or moment["created_at"]
                    ).astimezone()
                    unlocked_at = datetime.fromisoformat(
                        event.get("unlocked_at") or moment["created_at"]
                    ).astimezone()
                    lines.append(
                        template.format(
                            nome=" ".join(game_name.splitlines()),
                            timestemp=f"{hours:02}:{minutes:02}:{seconds:02}",
                            data=f"{saved_at:%d/%m/%Y}",
                            hora=f"{unlocked_at:%H:%M:%S}",
                            conquista=" ".join(
                                (
                                    event.get("display_name") or event.get("api_name") or ""
                                ).splitlines()
                            ),
                        )
                    )
        if not lines or selected - matched:
            raise UiResourceNotFoundError("Nenhum momento para exportar.")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _resolve_current_stream(
        streams: StreamRepository,
        state: UiRuntimeState,
    ) -> Stream | None:
        if state.current_stream_id is not None:
            return streams.get(state.current_stream_id)
        active = streams.list_active()
        return active[-1] if active else None


def _matches_unknown_search(search: str | None) -> bool:
    if search is None or not search.strip():
        return True
    return search.strip().casefold() in "jogo desconhecido"


def _parse_game_identifier(identifier: str) -> UUID | None:
    if identifier == "unknown":
        return None
    try:
        return UUID(identifier)
    except ValueError as error:
        raise UiResourceNotFoundError(f"Invalid game identifier: {identifier}") from error


def _game_payload(game: Game | None) -> JsonObject | None:
    if game is None:
        return None
    return {
        "id": str(game.id),
        "name": game.name,
        "cover_url": game.cover_url,
        "is_unknown": False,
    }


def _achievement_payloads(session: Session, markers: list[Marker]) -> dict[UUID, list[JsonObject]]:
    if not markers:
        return {}
    payloads: dict[UUID, list[JsonObject]] = {}
    events = session.scalars(
        select(SteamAchievementEvent)
        .where(SteamAchievementEvent.marker_id.in_([marker.id for marker in markers]))
        .order_by(SteamAchievementEvent.unlocked_at, SteamAchievementEvent.api_name)
    )
    for event in events:
        if event.marker_id is not None:
            payloads.setdefault(event.marker_id, []).append(
                {
                    "app_id": event.app_id,
                    "api_name": event.api_name,
                    "display_name": event.display_name,
                    "unlocked_at": _iso(event.unlocked_at),
                    "detected_at": _iso(event.detected_at),
                    "estimated_ms": event.estimated_ms,
                }
            )
    return payloads


def _marker_payload(marker: Marker, events: dict[UUID, list[JsonObject]]) -> JsonObject:
    return {
        "id": str(marker.id),
        "stream_id": str(marker.stream_id),
        "game_id": str(marker.game_id) if marker.game_id is not None else None,
        "obs_duration_ms": marker.obs_duration_ms,
        "created_at": _iso(marker.created_at),
        "game_source": marker.game_source.value,
        "note": marker.note,
        "origin": marker.origin,
        "steam_achievements": events.get(marker.id, []),
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
