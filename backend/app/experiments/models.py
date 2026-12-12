from datetime import datetime, timezone

from sqlalchemy import Index, DateTime, Float, Integer, JSON, String
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from ..models import new_id


def now():
    return datetime.now(timezone.utc)


class ExperimentPermission(Base):
    __tablename__ = 'experiment_permissions'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    role_ids: Mapped[list] = mapped_column(JSON, default=list)
    user_ids: Mapped[list] = mapped_column(JSON, default=list)


class Allocation(Base):
    __tablename__ = 'experiment_allocations'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document: Mapped[dict] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    __mapper_args__ = {'version_id_col': version}


class ExperimentEntity(Base):
    __tablename__ = 'experiment_entities'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(String(2000), default='')
    version: Mapped[int] = mapped_column(Integer, default=1)


class ExperimentSource(Base):
    """A dataset used by experiments. kind 'assignment': who saw which variant of which experiment when (exposure log);
    kind 'fact': events / values joined to exposed units for metrics. mapping names the dataset fields."""
    __tablename__ = 'experiment_sources'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(20))
    dataset_id: Mapped[str] = mapped_column(String(36), index=True)
    mapping: Mapped[dict] = mapped_column(JSON, default=dict)
    description: Mapped[str] = mapped_column(String(2000), default='')
    version: Mapped[int] = mapped_column(Integer, default=1)


class MetricDefinition(Base):
    """Metric library entry: one definition reused by every experiment (status draft / certified / deprecated)."""
    __tablename__ = 'experiment_metrics'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(String(2000), default='')
    status: Mapped[str] = mapped_column(String(20), default='draft')
    owner: Mapped[str] = mapped_column(String(255), default='')
    definition: Mapped[dict] = mapped_column(JSON, default=dict)
    # Earlier definitions of a certified metric: [{version, definition, changed_at, actor}].
    history: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=now)


class Experiment(Base):
    __tablename__ = 'experiments'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    key: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default='draft')
    owner: Mapped[str] = mapped_column(String(255), default='')
    document: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=now)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    latest_result_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    @hybrid_property
    def computing(self):
        return bool(self.lease_token and self.lease_until and self.lease_until.replace(tzinfo=timezone.utc) > now())

    @computing.expression
    def computing(cls):
        return cls.lease_token.is_not(None) & cls.lease_until.is_not(None) & (cls.lease_until > now())


class ExperimentResult(Base):
    """Immutable result snapshot: the raw sufficient statistics (so settings can be re-analysed without querying
    again), the analysis computed from them, health checks and the inputs (design + embedded metric definitions)."""
    __tablename__ = 'experiment_results'
    __table_args__ = (Index('ix_experiment_result_time', 'experiment_id', 'created_at'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    experiment_id: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default='manual')
    engine: Mapped[str] = mapped_column(String(20), default='local')
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    analysis: Mapped[dict] = mapped_column(JSON, default=dict)
    health: Mapped[list] = mapped_column(JSON, default=list)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)


class ExperimentEvent(Base):
    """Audit log: creation, design changes (with the reason once running), status changes and decisions."""
    __tablename__ = 'experiment_events'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    experiment_id: Mapped[str] = mapped_column(String(36), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    actor: Mapped[str] = mapped_column(String(255), default='')
    kind: Mapped[str] = mapped_column(String(30))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
