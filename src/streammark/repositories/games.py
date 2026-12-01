"""Game persistence and library aggregate queries."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from streammark.database.models import GameModel, MarkerModel
from streammark.domain import Game, GameSummary


def _to_entity(model: GameModel) -> Game:
    return Game(
        id=model.id,
        twitch_game_id=model.twitch_game_id,
        name=model.name,
        cover_url=model.cover_url,
        created_at=model.created_at,
    )


class GameRepository:
    """Persist games without owning the surrounding transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, game: Game) -> None:
        """Stage a game and flush database constraints without committing."""
        self._session.add(
            GameModel(
                id=game.id,
                twitch_game_id=game.twitch_game_id,
                name=game.name,
                cover_url=game.cover_url,
                created_at=game.created_at,
            )
        )
        self._session.flush()

    def get(self, game_id: UUID) -> Game | None:
        """Return a game by its local identifier."""
        model = self._session.get(GameModel, game_id)
        return _to_entity(model) if model is not None else None

    def get_by_twitch_id(self, twitch_game_id: str) -> Game | None:
        """Return a game reconciled with a Twitch category identifier."""
        model = self._session.scalar(
            select(GameModel).where(GameModel.twitch_game_id == twitch_game_id)
        )
        return _to_entity(model) if model is not None else None

    def update(self, game: Game) -> None:
        """Update a game without changing marker relationships."""
        model = self._session.get(GameModel, game.id)
        if model is None:
            raise GameNotFoundError(game.id)
        model.twitch_game_id = game.twitch_game_id
        model.name = game.name
        model.cover_url = game.cover_url
        model.created_at = game.created_at
        self._session.flush()

    def list_summaries(self, search: str | None = None) -> list[GameSummary]:
        """Return game cards with marker count and most recent marker time."""
        marker_count = func.count(MarkerModel.id)
        last_marker_at = func.max(MarkerModel.created_at)
        statement = (
            select(GameModel, marker_count, last_marker_at)
            .outerjoin(MarkerModel, MarkerModel.game_id == GameModel.id)
            .group_by(GameModel.id)
            .order_by(last_marker_at.desc(), GameModel.name.asc())
        )
        if search is not None and (term := search.strip()):
            statement = statement.where(GameModel.name.ilike(f"%{term}%"))

        summaries: list[GameSummary] = []
        for model, count, last_created_at in self._session.execute(statement):
            summaries.append(
                GameSummary(
                    game_id=model.id,
                    name=model.name,
                    cover_url=model.cover_url,
                    marker_count=count,
                    last_marker_at=_as_datetime(last_created_at),
                )
            )
        return summaries


def _as_datetime(value: datetime | None) -> datetime | None:
    return value


class GameNotFoundError(LookupError):
    def __init__(self, game_id: UUID) -> None:
        self.game_id = game_id
        super().__init__(f"Game {game_id} was not found")
