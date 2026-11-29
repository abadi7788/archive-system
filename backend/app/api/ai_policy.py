"""Administrator-only policy edits; users see only their own allowance."""
import uuid
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import current_user, admin_user
from app.db import get_db
from app.models.user import User
from app.models.audit_log import AuditLog
from app.services.ai_budget import locked_policies, user_snapshot

router = APIRouter()


class InstallationUpdate(BaseModel):
    daily_limit: int = Field(ge=0, le=1000000)


class UserPolicyUpdate(BaseModel):
    daily_limit: int | None = Field(default=None, ge=0, le=1000000)
    enabled: bool | None = None
    allow_system: bool | None = None


@router.get('/ai/usage')
async def my_usage(user: Annotated[User, Depends(current_user)], db: Annotated[AsyncSession, Depends(get_db)]):
    return await user_snapshot(db, user)


@router.get('/admin/ai-policy')
async def policies(_: Annotated[User, Depends(admin_user)], db: Annotated[AsyncSession, Depends(get_db)]):
    users = (await db.scalars(select(User).order_by(User.username))).all()
    rows = []
    for user in users:
        rows.append({'id': str(user.id), 'username': user.username, 'full_name': user.full_name,
                     'has_personal_key': bool(user.gemini_key_encrypted), **await user_snapshot(db, user)})
    return {'users': rows, 'system': rows[0]['system'] if rows else {'daily_limit': 200, 'requests_today': 0, 'remaining': 200},
            'reset_timezone': 'UTC'}


@router.patch('/admin/ai-policy')
async def update_installation(payload: InstallationUpdate, actor: Annotated[User, Depends(admin_user)], db: Annotated[AsyncSession, Depends(get_db)]):
    installation, _ = await locked_policies(db, actor)
    installation.daily_limit = payload.daily_limit
    db.add(AuditLog(actor_id=actor.id, action='ai_policy.updated', resource_type='ai_policy', detail={'daily_limit': payload.daily_limit}))
    await db.commit()
    return {'ok': True}


@router.patch('/admin/ai-policy/{user_id}')
async def update_policy(user_id: uuid.UUID, payload: UserPolicyUpdate, actor: Annotated[User, Depends(admin_user)], db: Annotated[AsyncSession, Depends(get_db)]):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(404, 'User not found')
    _, policy = await locked_policies(db, user)
    changes = payload.model_dump(exclude_none=True)
    for name, value in changes.items():
        setattr(policy, name, value)
    db.add(AuditLog(actor_id=actor.id, action='ai_user_policy.updated', resource_type='user', resource_id=str(user.id), detail=changes))
    await db.commit()
    return await user_snapshot(db, user)
