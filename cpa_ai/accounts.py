"""משתמשים, כניסה בסיסמה, אסימוני כניסה והזמנות.

עקרונות:
- סיסמה נשמרת כ-scrypt עם מלח אקראי; אסימון כניסה והזמנה נשמרים כגיבוב SHA-256 בלבד.
- מנהל ראשון נוצר רק עם קוד הקמה (CPA_AI_SETUP_CODE), כדי שמי שמגיע ראשון לכתובת חדשה לא ישתלט עליה.
- רו"ח שאינו מנהל ולקוח רואים רק את העסקים שברשימה שלהם. מנהל רואה הכל.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Business, Invite, User, UserSession, utcnow
from .security import Principal

SESSION_DAYS = 30
INVITE_DAYS = 14
MIN_PASSWORD = 8
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_N, _R, _P = 2 ** 14, 8, 1


class AuthError(Exception):
    """כישלון זיהוי או הרשאה בפעולת חשבון. ההודעה מוצגת למשתמש."""


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AuthError(f"סיסמה צריכה לפחות {MIN_PASSWORD} תווים")


def _norm_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL.match(email):
        raise AuthError("כתובת מייל לא תקינה")
    return email


def has_users(s: Session) -> bool:
    return (s.scalar(select(func.count(User.id))) or 0) > 0


def principal_of(user: User) -> Principal:
    biz = None if user.role == "admin" else frozenset(int(x) for x in (user.businesses or []))
    return Principal(user.name, user.role, biz, user.id)


def create_user(s: Session, *, email: str, name: str, password: str, role: str,
                businesses: list[int] | None = None, license_type: str | None = None,
                license_number: str | None = None) -> User:
    _check_password(password)
    email = _norm_email(email)
    if role not in ("admin", "accountant", "client"):
        raise AuthError("תפקיד לא מוכר")
    if not (name or "").strip():
        raise AuthError("חסר שם")
    if s.scalar(select(User).where(User.email == email)):
        raise AuthError("כבר יש משתמש עם המייל הזה")
    u = User(email=email, name=name.strip()[:200], role=role, password_hash=hash_password(password),
             businesses=sorted(set(businesses or [])), license_type=license_type, license_number=license_number)
    s.add(u)
    s.flush()
    return u


def setup_first_admin(s: Session, code: str, **kw) -> User:
    expected = os.getenv("CPA_AI_SETUP_CODE", "")
    if has_users(s):
        raise AuthError("המערכת כבר הוקמה. היכנסו עם המשתמש הקיים")
    if not expected or not hmac.compare_digest(code or "", expected):
        raise AuthError("קוד ההקמה שגוי")
    return create_user(s, role="admin", **kw)


def login(s: Session, email: str, password: str) -> tuple[User, str]:
    user = s.scalar(select(User).where(User.email == (email or "").strip().lower()))
    # גם כשאין משתמש מחשבים גיבוב, כדי שזמן התגובה לא יגלה אילו כתובות רשומות
    ok = verify_password(password or "", user.password_hash if user else hash_password("x" * 12))
    if not user or not ok or not user.active:
        raise AuthError("מייל או סיסמה שגויים")
    user.last_login_at = utcnow()
    return user, new_session(s, user)


def new_session(s: Session, user: User) -> str:
    token = secrets.token_urlsafe(32)
    s.add(UserSession(token_hash=_digest(token), user_id=user.id,
                      expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    s.flush()
    return token


def user_for_token(s: Session, token: str) -> User | None:
    if not token:
        return None
    row = s.scalar(select(UserSession).where(UserSession.token_hash == _digest(token)))
    if row is None or _aware(row.expires_at) < utcnow():
        return None
    user = s.get(User, row.user_id)
    return user if user and user.active else None


def logout(s: Session, token: str) -> None:
    row = s.scalar(select(UserSession).where(UserSession.token_hash == _digest(token or "")))
    if row is not None:
        s.delete(row)


def end_all_sessions(s: Session, user_id: int) -> None:
    for row in s.scalars(select(UserSession).where(UserSession.user_id == user_id)):
        s.delete(row)


def grant(s: Session, user_id: int | None, business_id: int) -> None:
    """עסק חדש שרו"ח פתח נכנס לרשימה שלו (מנהל רואה הכל ממילא)."""
    if not user_id:
        return
    u = s.get(User, user_id)
    if u is not None and u.role != "admin" and business_id not in (u.businesses or []):
        u.businesses = sorted({*(u.businesses or []), business_id})


def create_invite(s: Session, p: Principal, *, role: str, business_id: int | None, name: str | None,
                  email: str | None) -> tuple[Invite, str]:
    if role == "accountant":
        if not p.is_admin:
            raise AuthError("רק מנהל המשרד מזמין אנשי צוות")
        business_id = None
    elif role == "client":
        if business_id is None or s.get(Business, business_id) is None:
            raise AuthError("חסר עסק להזמנה")
        if not p.can_access(business_id) or p.role == "client":
            raise AuthError("אין הרשאה להזמין לעסק הזה")
    else:
        raise AuthError("תפקיד לא מוכר")
    token = secrets.token_urlsafe(24)
    inv = Invite(token_hash=_digest(token), role=role, business_id=business_id, name=(name or None),
                 email=_norm_email(email) if email else None, created_by=p.name or "anonymous",
                 expires_at=utcnow() + timedelta(days=INVITE_DAYS))
    s.add(inv)
    s.flush()
    return inv, token


def find_invite(s: Session, token: str) -> Invite:
    inv = s.scalar(select(Invite).where(Invite.token_hash == _digest(token or "")))
    if inv is None or inv.used_at is not None or _aware(inv.expires_at) < utcnow():
        raise AuthError("ההזמנה לא בתוקף. בקשו קישור חדש")
    return inv


def accept_invite(s: Session, token: str, *, name: str, email: str, password: str) -> tuple[User, str]:
    inv = find_invite(s, token)
    if inv.email and _norm_email(email) != inv.email:
        raise AuthError("ההזמנה נשלחה לכתובת מייל אחרת")
    user = create_user(s, email=email, name=name or inv.name or "", password=password, role=inv.role,
                       businesses=[inv.business_id] if inv.business_id else [])
    inv.used_at = utcnow()
    return user, new_session(s, user)


def user_out(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "businesses": u.businesses or [],
            "active": u.active, "license_type": u.license_type, "license_number": u.license_number,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None}
