"""Database models and session helpers."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=10, max_overflow=20)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Base(DeclarativeBase):
    pass


class Scan(Base):
    __tablename__ = "scans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    target_url: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(Text)
    repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    max_pages: Mapped[int] = mapped_column(Integer, default=50)
    # queued -> crawling -> done | failed
    status: Mapped[str] = mapped_column(String(16), default="queued")
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    pages: Mapped[list[Page]] = relationship(back_populates="scan", cascade="all, delete-orphan")


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (UniqueConstraint("scan_id", "url", name="uq_page_scan_url"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(Text)
    depth: Mapped[int] = mapped_column(Integer, default=0)
    # queued -> running -> done | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    worker: Mapped[str | None] = mapped_column(String(128), nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    violation_count: Mapped[int] = mapped_column(Integer, default=0)
    interactions: Mapped[list | None] = mapped_column(JSON, nullable=True)

    scan: Mapped[Scan] = relationship(back_populates="pages")


class Finding(Base):
    """One axe-core result node: a single element failing (or needing review for) one rule."""

    __tablename__ = "findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"), index=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("pages.id", ondelete="CASCADE"), index=True)
    rule_id: Mapped[str] = mapped_column(String(64), index=True)
    # violation = automatically detected failure; review = axe "incomplete", needs a human
    kind: Mapped[str] = mapped_column(String(16), default="violation")
    # initial = present on load; interaction = only after opening a menu/dialog/etc.
    state: Mapped[str] = mapped_column(String(32), default="initial")
    impact: Mapped[str | None] = mapped_column(String(16), nullable=True)
    help: Mapped[str] = mapped_column(Text)
    help_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    target: Mapped[list] = mapped_column(JSON, default=list)
    html: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Owner(Base):
    """Which visitor started a scan or a fix run, on the public demo.

    A separate table, because create_all adds tables to an existing database but not columns.
    """

    __tablename__ = "owners"

    item_id: Mapped[str] = mapped_column(String(32), primary_key=True)  # scan or run id
    visitor: Mapped[str] = mapped_column(String(64))  # SHA-256 of the browser's random visitor id


class RemediationRun(Base):
    """One pass of the agent loop over a finished scan."""

    __tablename__ = "remediation_runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    scan_id: Mapped[str] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"), index=True)
    repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # queued -> preparing -> baseline -> analysing -> clustering -> remediating -> verifying -> done | failed
    stage: Mapped[str] = mapped_column(String(16), default="queued")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list] = mapped_column(JSON, default=list)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    root_causes: Mapped[list[RootCause]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="RootCause.id"
    )


class RootCause(Base):
    """A group of findings with one underlying cause in the source, and its fix."""

    __tablename__ = "root_causes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("remediation_runs.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(Text)
    family: Mapped[str] = mapped_column(String(32))
    rules: Mapped[list] = mapped_column(JSON, default=list)
    title: Mapped[str] = mapped_column(Text)
    file: Mapped[str | None] = mapped_column(Text, nullable=True)
    locations: Mapped[list] = mapped_column(JSON, default=list)
    finding_count: Mapped[int] = mapped_column(Integer, default=0)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    # safe = apply automatically, approve = patch waits for a person, human = explain only
    tier: Mapped[str] = mapped_column(String(16), default="human")
    strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    edits: Mapped[list] = mapped_column(JSON, default=list)
    diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    # pending -> proposed -> verified | partial | rejected | no_patch ; decision separate
    status: Mapped[str] = mapped_column(String(16), default="pending")
    decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    verification: Mapped[dict] = mapped_column(JSON, default=dict)
    model: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    run: Mapped[RemediationRun] = relationship(back_populates="root_causes")


def init_db() -> None:
    from . import llm  # noqa: F401  (registers the llm_cache table)

    Base.metadata.create_all(engine)


@contextmanager
def session_scope():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
