from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from retcom.config import get_settings
from retcom.migration_meta import include_name, target_metadata

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Autogenerate only (upgrade/downgrade run the revision files): all backend models, only the
# backend's schemas. Before Milestone B this was Base.metadata alone (1 of 22 tables).
TARGET = target_metadata()


def get_url() -> str:
    # Tests pass an explicit URL; otherwise use DATABASE_URL from settings.
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=TARGET,
        include_schemas=True,
        include_name=include_name,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(get_url())
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=TARGET,
            include_schemas=True,
            include_name=include_name,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
