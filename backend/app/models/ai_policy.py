"""Installation limits are independent of Google project quotas and key budgets."""
from datetime import date
import uuid
from sqlalchemy import Boolean, Date, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class AIPolicy(Base):
    __tablename__ = 'ai_policy'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    daily_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=200, server_default='200')
    usage_day: Mapped[date] = mapped_column(Date, nullable=False)
    requests_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')


class AIUserPolicy(Base):
    __tablename__ = 'ai_user_policy'
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default='true')
    allow_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default='false')
    daily_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=20, server_default='20')
    usage_day: Mapped[date] = mapped_column(Date, nullable=False)
    requests_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
