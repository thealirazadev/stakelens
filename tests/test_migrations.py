"""The migrations build exactly the schema the models describe, and can be rolled back."""

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.db import Base
from tests.conftest import SERVER_URL


def test_migrations_match_the_models(engine: Engine) -> None:
    # A column or index added to a model without a migration would exist in tests that build
    # tables from the models, and be missing in every database built by `alembic upgrade`.
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert differences == []


def test_every_migration_downgrades_and_upgrades_again() -> None:
    url = f"{SERVER_URL}/stakelens_migrations_test"
    admin = create_engine(f"{SERVER_URL}/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text("DROP DATABASE IF EXISTS stakelens_migrations_test WITH (FORCE)"))
        connection.execute(text("CREATE DATABASE stakelens_migrations_test"))
    try:
        config = Config("alembic.ini")
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        command.upgrade(config, "head")
        command.downgrade(config, "base")
        command.upgrade(config, "head")
    finally:
        with admin.connect() as connection:
            connection.execute(
                text("DROP DATABASE IF EXISTS stakelens_migrations_test WITH (FORCE)")
            )
        admin.dispose()
