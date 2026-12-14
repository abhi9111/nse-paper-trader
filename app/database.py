"""Database engine and session helpers (SQLite locally, PostgreSQL on Render)."""

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.models import Base


def build_engine(settings: Settings | None = None):
    cfg = settings or get_settings()
    connect_args = {"check_same_thread": False} if cfg.database_url.startswith("sqlite") else {}
    return create_engine(
        cfg.database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        future=True,
    )


def init_db(engine) -> None:
    Base.metadata.create_all(bind=engine)


class Database:
    """Thin wrapper around SQLAlchemy engine and session factory."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.engine = build_engine(self.settings)
        init_db(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

    @contextmanager
    def session(self) -> Iterator[Session]:
        db = self.SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
