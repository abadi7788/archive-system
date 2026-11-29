"""Atomic UTC attempt budgets across users, keys, API workers and retries.

Failed provider attempts count, cache hits do not. Locks are held only during
reservation, never during a network request. No raw keys or document text stored.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.db import SessionLocal
from app.models.ai_policy import AIPolicy, AIUserPolicy
from app.models.user import User, UserRole

_actor = ContextVar('gemini_actor', default=None)


class AIUsageBlocked(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@contextmanager
def actor_scope(user_id):
    marker = _actor.set(user_id)
    try:
        yield
    finally:
        _actor.reset(marker)


def current_actor():
    return _actor.get()


def today():
    return datetime.now(timezone.utc).date()


async def locked_policies(db, user):
    day = today()
    # Same lock order for all reservations and policy edits: installation, user.
    await db.execute(insert(AIPolicy).values(id=1, usage_day=day).on_conflict_do_nothing())
    global_policy = await db.scalar(select(AIPolicy).where(AIPolicy.id == 1).with_for_update())
    await db.execute(insert(AIUserPolicy).values(user_id=user.id, usage_day=day,
        allow_system=user.role == UserRole.ADMIN).on_conflict_do_nothing())
    policy = await db.scalar(select(AIUserPolicy).where(AIUserPolicy.user_id == user.id).with_for_update())
    for row in (global_policy, policy):
        if row.usage_day != day:
            row.usage_day, row.requests_used = day, 0
    return global_policy, policy


def check(global_policy, policy, user, *, use_system=False):
    if not user or not user.is_active or not policy.enabled:
        raise AIUsageBlocked('ai_disabled')
    if policy.requests_used >= policy.daily_limit:
        raise AIUsageBlocked('ai_user_limit')
    if global_policy.requests_used >= global_policy.daily_limit:
        raise AIUsageBlocked('ai_system_limit')
    if use_system and not policy.allow_system:
        raise AIUsageBlocked('ai_system_denied')


async def route_policy(user_id):
    async with SessionLocal() as db:
        user = await db.get(User, user_id)
        if not user or not user.is_active:
            raise AIUsageBlocked('ai_disabled')
        installation, policy = await locked_policies(db, user)
        check(installation, policy, user)
        allowed = policy.allow_system
        await db.commit()
        return allowed


async def reserve_actor_attempt(*, use_system=False):
    user_id = current_actor()
    if user_id is None:  # Administrative probes retain their separate per-key budget.
        return
    async with SessionLocal() as db:
        user = await db.get(User, user_id)
        if not user or not user.is_active:
            raise AIUsageBlocked('ai_disabled')
        installation, policy = await locked_policies(db, user)
        check(installation, policy, user, use_system=use_system)
        installation.requests_used += 1
        policy.requests_used += 1
        await db.commit()


def snapshot(row, *, default_limit):
    used = row.requests_used if row and row.usage_day == today() else 0
    limit = row.daily_limit if row else default_limit
    return {'daily_limit': limit, 'requests_today': used, 'remaining': max(0, limit - used)}


async def user_snapshot(db, user):
    policy = await db.get(AIUserPolicy, user.id)
    installation = await db.get(AIPolicy, 1)
    next_day = datetime.combine(today() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return {**snapshot(policy, default_limit=20), 'enabled': policy.enabled if policy else True,
            'allow_system': policy.allow_system if policy else user.role == UserRole.ADMIN,
            'system': snapshot(installation, default_limit=200), 'reset_at': next_day.isoformat(),
            'reset_timezone': 'UTC'}
