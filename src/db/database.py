from typing import Generator
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import Session, sessionmaker, declarative_base
from src.settings.db_settings import settings

Base = declarative_base()

engine = create_engine(
    settings.SYNC_DATABASE_URL,
    poolclass=NullPool,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


