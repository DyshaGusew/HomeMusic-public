"""Login with Navidrome credentials (FR-1), cookie sessions, per-user Navidrome clients."""

from __future__ import annotations

from datetime import timedelta
from time import monotonic

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.library.navidrome import AuthError, NavidromeClient
from app.models import Session, User, utcnow
from app.security import decrypt, encrypt, hash_token, new_token

COOKIE = "hm_session"
SEEN_EVERY = timedelta(minutes=5)  # how often a request refreshes User.last_seen_at (admin's user list)


# Navidrome also counts Subsonic failures from the Hub against signed-in library requests.
# Reserve fewer attempts than Navidrome's default budget (5 in 20 seconds).
_PASSWORD_WINDOW_S = 30
_PASSWORD_USER_LIMIT = 3
_PASSWORD_TOTAL_LIMIT = 120
_password_attempts: dict[object, tuple[str, float | None]] = {}


async def password_login(s: AsyncSession, username: str, password: str) -> tuple[User, str]:
    now = monotonic()
    name = username.lower()
    for key, (_, until) in list(_password_attempts.items()):
        if until is not None and until <= now:
            del _password_attempts[key]
    if (len(_password_attempts) >= _PASSWORD_TOTAL_LIMIT
            or sum(account == name for account, _ in _password_attempts.values()) >= _PASSWORD_USER_LIMIT):
        raise HTTPException(429, "Слишком много попыток входа. Попробуйте через 30 секунд.",
                            headers={"Retry-After": str(_PASSWORD_WINDOW_S)})

    attempt = object()
    _password_attempts[attempt] = name, None
    try:
        return await login(s, username, password)
    except HTTPException as exc:
        if exc.status_code == 401:
            _password_attempts[attempt] = name, monotonic() + _PASSWORD_WINDOW_S
        raise
    finally:
        if _password_attempts[attempt][1] is None:
            del _password_attempts[attempt]


async def login(s: AsyncSession, username: str, password: str) -> tuple[User, str]:
    """Check the credentials against Navidrome (ping), upsert the user, create a session. Returns (user, token)."""
    nd = NavidromeClient(username, password)
    try:
        await nd.ping()
        info = await nd.get_user()
    except AuthError as e:
        raise HTTPException(401, "Неверный логин или пароль") from e
    finally:
        await nd.aclose()

    # Preserve the spelling returned for the authenticated user, including when signing in by email.
    canonical_name = info.get("username")
    upsert = insert(User).values(nd_username=canonical_name or username, nd_password_enc=encrypt(password),
                                is_admin=bool(info.get("adminRole")), last_seen_at=utcnow())
    user = (await s.scalars(upsert.on_conflict_do_update(
        index_elements=[User.nd_username.collate("NOCASE")],
        set_={"nd_username": canonical_name or User.nd_username, "nd_password_enc": upsert.excluded.nd_password_enc,
              "is_admin": upsert.excluded.is_admin, "last_seen_at": upsert.excluded.last_seen_at},
    ).returning(User), execution_options={"populate_existing": True})).one()

    # Keep Hub login-by-email in sync with the email stored on the Navidrome profile.
    nd_email = (info.get("email") or "").strip().lower()
    if nd_email and "@" in nd_email and not user.email:
        taken = (await s.execute(select(User.id).where(User.email == nd_email, User.id != user.id))).first()
        if taken is None:
            user.email = nd_email

    token, token_hash = new_token()
    s.add(Session(id=token_hash, user_id=user.id, expires_at=utcnow() + timedelta(days=get_settings().session_days)))
    await s.execute(delete(Session).where(Session.expires_at < utcnow()))
    return user, token


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=get_settings().session_days * 86400,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )


async def logout(s: AsyncSession, request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        await s.execute(delete(Session).where(Session.id == hash_token(token)))
    response.delete_cookie(COOKIE, path="/")


async def current_user(request: Request, s: AsyncSession = Depends(get_session, scope="function")) -> User:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Требуется вход")
    sess = await s.get(Session, hash_token(token))
    if sess is None or sess.expires_at < utcnow():
        raise HTTPException(401, "Сессия истекла, войдите снова")
    user = await s.get(User, sess.user_id)
    if user is None:
        raise HTTPException(401, "Требуется вход")
    now = utcnow()
    if user.last_seen_at is None or now - user.last_seen_at > SEEN_EVERY:
        user.last_seen_at = now
    # Provider resolution may take minutes and itself needs DB connections. Release the
    # authentication transaction before entering the endpoint, retaining the loaded user
    # in the shared session (expire_on_commit=False) for subsequent account updates.
    await s.commit()
    return user


async def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "Только для администратора")
    return user


def user_navidrome(user: User) -> NavidromeClient:
    """Navidrome client acting as this user (their playlists and stars)."""
    return NavidromeClient(user.nd_username, decrypt(user.nd_password_enc))
