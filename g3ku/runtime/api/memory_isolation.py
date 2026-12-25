"""Shared authorization for changing memory isolation and creating isolated sessions."""

import asyncio

from fastapi import HTTPException


async def require_memory_isolation_password(body: dict) -> None:
    from g3ku.security.bootstrap import verify_unlock_password

    password = str(body.get("unlock_password") or body.get("unlockPassword") or "")
    if not password:
        raise HTTPException(
            status_code=400,
            detail={"code": "unlock_password_required", "message": "切换记忆隔离需要项目解锁口令"},
        )
    if not await asyncio.to_thread(verify_unlock_password, password):
        raise HTTPException(
            status_code=403,
            detail={"code": "unlock_password_invalid", "message": "口令不正确"},
        )
