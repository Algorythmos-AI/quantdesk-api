"""Alembic environment: always driven from code with a connection (`migrate.upgrade`); there is no offline mode."""

from __future__ import annotations

from alembic import context

from quantdesk_api import models  # noqa: F401 — registers the tables on the metadata
from quantdesk_api.db import Base

config = context.config
target_metadata = Base.metadata


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("migrations are run through quantdesk_api.migrate.upgrade(engine)")
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


run_migrations_online()
