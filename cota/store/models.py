"""Shared SQLAlchemy metadata for every SQLStore dialect."""
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase

from .delivery import make_delivery_table


class Base(DeclarativeBase):
    pass


class SQLSession(Base):
    __tablename__ = 'sessions'
    session_id = sa.Column(sa.String(255), primary_key=True)
    user_id = sa.Column(sa.String(255), index=True)
    revision = sa.Column(sa.Integer, nullable=False)
    last_sequence = sa.Column(sa.Integer, nullable=False)
    events_hash = sa.Column(sa.String(64), nullable=False)
    updated_at = sa.Column(sa.Double, nullable=False)


class SQLEvent(Base):
    __tablename__ = 'events'
    session_id = sa.Column(sa.String(255), sa.ForeignKey('sessions.session_id'), primary_key=True)
    sequence = sa.Column(sa.Integer, primary_key=True)
    event_id = sa.Column(sa.String(255), nullable=False)
    run_id = sa.Column(sa.String(255))
    type = sa.Column(sa.String(64), nullable=False)
    source = sa.Column(sa.String(64), nullable=False)
    timestamp = sa.Column(sa.Double, nullable=False)
    schema_version = sa.Column(sa.Integer, nullable=False)
    payload = sa.Column(sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
    __table_args__ = (
        sa.UniqueConstraint('session_id', 'event_id'),
        sa.Index('ix_events_session_run_sequence', 'session_id', 'run_id', 'sequence'),
        sa.Index('ix_events_session_type_sequence', 'session_id', 'type', 'sequence'),
    )


class SQLDelivery(Base):
    __table__ = make_delivery_table(Base.metadata)


class SQLSnapshot(Base):
    __tablename__ = 'session_snapshots'
    session_id = sa.Column(sa.String(255), sa.ForeignKey('sessions.session_id'), primary_key=True)
    last_sequence = sa.Column(sa.Integer, nullable=False)
    data = sa.Column(sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)


class SQLModelDebug(Base):
    __tablename__ = 'model_debug'
    session_id = sa.Column(sa.String(255), primary_key=True)
    request_id = sa.Column(sa.String(255), primary_key=True)
    run_id = sa.Column(sa.String(255))
    purpose = sa.Column(sa.String(64), nullable=False)
    status = sa.Column(sa.String(32), nullable=False)
    started_at = sa.Column(sa.Double, nullable=False)
    data = sa.Column(sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
    __table_args__ = (sa.Index('ix_model_debug_session_time', 'session_id', 'started_at'),)


class SQLRunMetadata(Base):
    __tablename__ = 'run_metadata'
    session_id = sa.Column(sa.String(255), sa.ForeignKey('sessions.session_id'), primary_key=True)
    run_id = sa.Column(sa.String(255), primary_key=True)
    data = sa.Column(sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)


class SQLModelDebugBody(Base):
    """Large diagnostics are independent of frequently changing status."""
    __tablename__ = 'model_debug_bodies'
    session_id = sa.Column(sa.String(255), primary_key=True)
    request_id = sa.Column(sa.String(255), primary_key=True)
    field = sa.Column(sa.String(32), primary_key=True)
    stage = sa.Column(sa.String(32), nullable=False)
    data = sa.Column(sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
