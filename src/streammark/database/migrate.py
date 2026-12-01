"""Programmatic Alembic migration entrypoint."""

from pathlib import Path

from alembic import command
from alembic.config import Config

from streammark.database.session import Database


def migration_config() -> Config:
    """Build an Alembic configuration independent of the current directory."""
    migrations_dir = Path(__file__).with_name("migrations")
    config = Config()
    config.set_main_option("script_location", str(migrations_dir))
    return config


def upgrade_database(database: Database) -> None:
    """Upgrade the supplied database to the latest packaged revision."""
    config = migration_config()
    with database.engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
