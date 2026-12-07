"""נקודות קצה של המוצר: כניסה, צוות והזמנות, לוח המשרד, תור חריגים משותף, תשובות לקוח לחיובים ומשימה יומית.

נרשמות מתוך create_app כדי להשתמש באותם שערי הרשאה (session, principal) ובאותו צינור קליטה.
"""
from __future__ import annotations

import os
import secrets
from datetime import date, timedelta
from typing import Literal, Optional

from fastapi import Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from . import accounts, collab, services
from .db import BankTransaction, Business, Document, Thread, User, VendorRule
from .security import Principal

COOKIE = "cpa_session"
STAGE_LABEL = {"collecting": "איסוף", "review": "בבדיקה", "ready": "מוכן", "submitted": "דווח"}


class SetupIn(BaseModel):
    code: str = Field(max_length=200)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)
    license_type: Optional[Literal["cpa", "tax_advisor", "lawyer"]] = None
    license_number: Optional[str] = Field(None, max_length=64)


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class AcceptIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


class InviteIn(BaseModel):
    role: Literal["accountant", "client"]
    business_id: Optional[int] = None
    name: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=200)


class UserPatch(BaseModel):
    active: Optional[bool] = None
    businesses: Optional[list[int]] = None
    license_type: Optional[Literal["cpa", "tax_advisor", "lawyer"]] = None
    license_number: Optional[str] = Field(None, max_length=64)


class LevelIn(BaseModel):
    level: Literal["auto", "review"]


class AnswerIn(BaseModel):
    answer: Literal["private", "no_invoice"]


def register(app, *, session, principal, actor, require_admin, ingest_files, notify, limiter, limits, client_ip,
             demo: bool):

    def set_cookie(resp: JSONResponse, request: Request, token: str) -> JSONResponse:
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie(COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=secure, path="/")
        return resp

    def throttle(request: Request) -> str:
        key = f"authfail:{client_ip(request)}"
        wait = limiter.peek(key, *limits["authfail"])
        if wait is not None:
            raise HTTPException(429, "יותר מדי ניסיונות. נסו שוב בעוד כמה דקות", headers={"Retry-After": str(int(wait) + 1)})
        return key

    def fail(key: str, e: Exception):
        limiter.hit(key, *limits["authfail"])
        raise HTTPException(400, str(e))

    def no_demo():
        if demo:
            raise HTTPException(403, "זהו מצב הדגמה — אין כניסה למשתמשים")

    # --- כניסה -------------------------------------------------------------------------------
    @app.get("/api/v1/auth/state")
    def auth_state(request: Request, s=Depends(session)):
        user = None if demo else accounts.user_for_token(s, request.cookies.get(COOKIE, ""))
        return {"demo": demo, "setup_needed": (not demo) and not accounts.has_users(s),
                "setup_code_configured": bool(os.getenv("CPA_AI_SETUP_CODE")),
                "user": accounts.user_out(user) if user else None}

    @app.post("/api/v1/auth/setup")
    def auth_setup(body: SetupIn, request: Request, s=Depends(session)):
        no_demo()
        key = throttle(request)
        try:
            user = accounts.setup_first_admin(s, body.code, email=body.email, name=body.name, password=body.password,
                                              license_type=body.license_type, license_number=body.license_number)
        except accounts.AuthError as e:
            s.rollback()
            fail(key, e)
        token = accounts.new_session(s, user)
        services.audit(s, user.name, "setup_admin", "user", user.id)
        s.commit()
        return set_cookie(JSONResponse({"user": accounts.user_out(user)}), request, token)

    @app.post("/api/v1/auth/login")
    def auth_login(body: LoginIn, request: Request, s=Depends(session)):
        no_demo()
        key = throttle(request)
        try:
            user, token = accounts.login(s, body.email, body.password)
        except accounts.AuthError as e:
            s.rollback()
            fail(key, e)
        services.audit(s, user.name, "login", "user", user.id)
        s.commit()
        return set_cookie(JSONResponse({"user": accounts.user_out(user)}), request, token)

    @app.post("/api/v1/auth/logout")
    def auth_logout(request: Request, s=Depends(session)):
        accounts.logout(s, request.cookies.get(COOKIE, ""))
        s.commit()
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/api/v1/auth/invite/{token}")
    def invite_info(token: str, s=Depends(session)):
        try:
            inv = accounts.find_invite(s, token)
        except accounts.AuthError as e:
            raise HTTPException(404, str(e))
        biz = s.get(Business, inv.business_id) if inv.business_id else None
        return {"role": inv.role, "name": inv.name, "email": inv.email, "business_name": biz.name if biz else None}

    @app.post("/api/v1/auth/invite/{token}")
    def invite_accept(token: str, body: AcceptIn, request: Request, s=Depends(session)):
        no_demo()
        key = throttle(request)
        try:
            user, session_token = accounts.accept_invite(s, token, name=body.name, email=body.email,
                                                         password=body.password)
        except accounts.AuthError as e:
            s.rollback()
            fail(key, e)
        services.audit(s, user.name, "invite_accepted", "user", user.id, role=user.role)
        s.commit()
        return set_cookie(JSONResponse({"user": accounts.user_out(user)}), request, session_token)

    @app.post("/api/v1/auth/password")
    def change_password(body: PasswordIn, request: Request, s=Depends(session), p: Principal = Depends(principal)):
        user = s.get(User, p.user_id) if p.user_id else None
        if user is None:
            raise HTTPException(400, "רק משתמש עם סיסמה יכול לשנות סיסמה")
        if not accounts.verify_password(body.current, user.password_hash):
            raise HTTPException(400, "הסיסמה הנוכחית שגויה")
        try:
            accounts._check_password(body.new)
        except accounts.AuthError as e:
            raise HTTPException(400, str(e))
        user.password_hash = accounts.hash_password(body.new)
        accounts.end_all_sessions(s, user.id)
        token = accounts.new_session(s, user)
        services.audit(s, user.name, "password_changed", "user", user.id)
        s.commit()
        return set_cookie(JSONResponse({"ok": True}), request, token)

    # --- צוות והזמנות ----------------------------------------------------------------------
    @app.get("/api/v1/users")
    def list_users(s=Depends(session), _a=Depends(require_admin)):
        return [accounts.user_out(u) for u in s.scalars(select(User).order_by(User.id))]

    @app.patch("/api/v1/users/{uid}")
    def patch_user(uid: int, body: UserPatch, s=Depends(session), p: Principal = Depends(principal),
                   _a=Depends(require_admin)):
        u = services.get(s, User, uid)
        if body.active is False and u.id == p.user_id:
            raise HTTPException(400, "אי אפשר להשבית את המשתמש שלך")
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(u, k, sorted(set(v)) if k == "businesses" else v)
        if body.active is False:
            accounts.end_all_sessions(s, u.id)
        services.audit(s, p.name or "admin", "user_update", "user", u.id, **body.model_dump(exclude_none=True))
        s.commit()
        return accounts.user_out(u)

    @app.patch("/api/v1/me/license")
    def my_license(body: UserPatch, s=Depends(session), p: Principal = Depends(principal)):
        u = s.get(User, p.user_id) if p.user_id else None
        if u is None or u.role == "client":
            raise HTTPException(400, "פרטי רישיון שמורים לרו\"ח")
        u.license_type, u.license_number = body.license_type, body.license_number
        s.commit()
        return accounts.user_out(u)

    @app.post("/api/v1/invites", status_code=201)
    def invite(body: InviteIn, s=Depends(session), p: Principal = Depends(principal)):
        try:
            inv, token = accounts.create_invite(s, p, role=body.role, business_id=body.business_id, name=body.name,
                                                email=body.email)
        except accounts.AuthError as e:
            raise HTTPException(403, str(e))
        services.audit(s, p.name or "anonymous", "invite_created", "invite", inv.id, role=inv.role,
                       business_id=inv.business_id)
        s.commit()
        return {"path": f"/#invite={token}", "expires_at": inv.expires_at.isoformat(), "role": inv.role}

    @app.get("/api/v1/businesses/{bid}/members")
    def members(bid: int, s=Depends(session), p: Principal = Depends(principal)):
        services.get(s, Business, bid)
        users = [u for u in s.scalars(select(User).where(User.role != "admin")) if bid in (u.businesses or [])]
        return [{"id": u.id, "name": u.name, "email": u.email, "role": u.role, "active": u.active,
                 "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None} for u in users]

    # --- לוח המשרד ותור החריגים ---------------------------------------------------------------
    def period_estimate(s, biz: Business, today: date) -> dict:
        from .home import period_label
        from .reports.periodic import build_vat_period, vat_period_bounds
        start, end = vat_period_bounds(today.year, today.month, biz.vat_frequency)
        pay = build_vat_period(s, biz, start, end)
        return {"period_start": start.isoformat(), "period_end": end.isoformat(),
                "period_label": period_label(start, end), "vat_payable": pay["vat_payable"],
                "sales": pay["sales"], "inputs": pay["inputs"], "pending": len(pay["pending_document_ids"]),
                "counted": len(pay["included_document_ids"]), "days_to_end": (end - today).days}

    @app.get("/api/v1/businesses/{bid}/period-estimate")
    def biz_period_estimate(bid: int, s=Depends(session), who=Depends(actor)):
        return period_estimate(s, services.get(s, Business, bid), date.today())

    @app.get("/api/v1/workspace/board")
    def board(s=Depends(session), p: Principal = Depends(principal)):
        from .home import build_home
        today = date.today()
        out = []
        for b in s.scalars(select(Business).order_by(Business.name)):
            if not p.can_access(b.id):
                continue
            h = build_home(s, b, today)
            dl = h["deadlines"][0]
            counts, th = h["counts"], h["threads"]
            if dl["status"] == "submitted":
                stage = "submitted"
            elif counts["bank_open"] or th["waiting_on_client"]:
                stage = "collecting"
            elif counts["pending"] or th["waiting_on_accountant"]:
                stage = "review"
            else:
                stage = "ready"
            docs = list(s.scalars(select(Document).where(Document.business_id == b.id, Document.direction == "expense",
                                                         Document.status != "rejected")))
            auto = sum(1 for d in docs if d.status == "confirmed" and not d.reviewed_by)
            last = max([d.created_at for d in docs] + [t.updated_at for t in s.scalars(
                select(Thread).where(Thread.business_id == b.id))] + [b.created_at])
            est = period_estimate(s, b, today)
            out.append({"id": b.id, "name": b.name, "owner_name": b.owner_name, "tags": b.tags, "stage": stage,
                        "stage_label": STAGE_LABEL[stage], "pending": counts["pending"],
                        "bulk_ready": counts["bulk_ready"], "bank_open": counts["bank_open"], "threads": th,
                        "documents": counts["documents"], "auto_rate": round(auto / len(docs), 3) if docs else None,
                        "deadline": dl, "estimate": est, "last_activity": last.isoformat() if last else None})
        stages = {k: sum(1 for x in out if x["stage"] == k) for k in STAGE_LABEL}
        return {"businesses": out, "stages": stages,
                "summary": {"businesses": len(out), "pending": sum(x["pending"] for x in out),
                            "bank_open": sum(x["bank_open"] for x in out),
                            "waiting_on_accountant": sum(x["threads"]["waiting_on_accountant"] for x in out),
                            "ready": stages["ready"] + stages["submitted"]}}

    @app.get("/api/v1/workspace/queue")
    def queue(limit: int = Query(200, ge=1, le=500), s=Depends(session), p: Principal = Depends(principal)):
        names = {b.id: b.name for b in s.scalars(select(Business)) if p.can_access(b.id)}
        if not names:
            return []
        docs = list(s.scalars(select(Document).where(Document.status == "pending_review",
                                                     Document.business_id.in_(list(names)))
                              .order_by(Document.doc_date.desc().nullslast(), Document.id.desc()).limit(limit)))

        def severity(d):
            sev = {f.get("severity") for f in d.decision.get("findings", [])}
            return 0 if "error" in sev else 1 if "warning" in sev else 2

        docs.sort(key=severity)
        from .home import bulk_ready
        return [{"id": d.id, "business_id": d.business_id, "business_name": names[d.business_id],
                 "direction": d.direction, "status": d.status, "source": d.source, "extracted": d.extracted,
                 "decision": d.decision, "attachment_name": d.attachment_name, "attachment_mime": d.attachment_mime,
                 "created_at": d.created_at.isoformat(), "severity": ("error", "warning", "info")[severity(d)],
                 "bulk_ready": bulk_ready(d)[0]} for d in docs]

    # --- כללי ספקים ---------------------------------------------------------------------------
    @app.patch("/api/v1/vendor-rules/{rid}")
    def vendor_level(rid: int, body: LevelIn, s=Depends(session), who=Depends(actor)):
        r = services.get(s, VendorRule, rid)
        r.level = body.level
        services.audit(s, who, "vendor_rule_level", "vendor_rule", r.id, level=body.level)
        s.commit()
        return {"id": r.id, "level": r.level}

    # --- תשובות הלקוח לחיובים ---------------------------------------------------------------
    def _close_answered_requests(s, biz_id: int, who: str, role: str) -> None:
        """בקשת קבלות שכל חיוביה טופלו (הותאמו, סומנו פרטיים או נענו) נסגרת לבד."""
        txs = {t.id: t for t in s.scalars(select(BankTransaction).where(BankTransaction.business_id == biz_id))}
        for th in collab.list_threads(s, [biz_id], status="open"):
            ids = th.refs.get("bank_tx_ids") or []
            if ids and all(i not in txs or txs[i].status != "open" or txs[i].client_answer for i in ids):
                collab.set_status(s, th.id, "closed", who, role)

    @app.post("/api/v1/bank/{tx_id}/answer")
    def bank_answer(tx_id: int, body: AnswerIn, s=Depends(session), p: Principal = Depends(principal)):
        tx = services.get(s, BankTransaction, tx_id)
        if tx.status == "matched":
            raise services.Conflict("לחיוב הזה כבר יש מסמך")
        tx.client_answer = body.answer
        if body.answer == "private":
            tx.status = "ignored"
        services.audit(s, p.name or "anonymous", "bank_answer", "bank_transaction", tx.id, answer=body.answer,
                       business_id=tx.business_id)
        _close_answered_requests(s, tx.business_id, p.name or "anonymous", p.role)
        s.commit()
        return {"id": tx.id, "status": tx.status, "client_answer": tx.client_answer}

    @app.post("/api/v1/bank/{tx_id}/undo-answer")
    def bank_undo_answer(tx_id: int, s=Depends(session), p: Principal = Depends(principal)):
        tx = services.get(s, BankTransaction, tx_id)
        if tx.status == "ignored" or tx.client_answer:
            tx.status, tx.client_answer = "open", None
            services.audit(s, p.name or "anonymous", "bank_answer_undo", "bank_transaction", tx.id)
            s.commit()
        return {"id": tx.id, "status": tx.status}

    @app.post("/api/v1/bank/{tx_id}/upload", status_code=202)
    async def bank_upload(tx_id: int, files: list[UploadFile] = File(...), s=Depends(session),
                          p: Principal = Depends(principal)):
        """קבלה לחיוב מסוים: נקלטת בצינור הרגיל ומותאמת לחיוב אם נוצר ממנה מסמך אחד."""
        tx = services.get(s, BankTransaction, tx_id)
        biz = services.get(s, Business, tx.business_id)
        out = await ingest_files(s, biz, files, p.name or "anonymous")
        # קבלה שכבר נקלטה (למשל מהמייל) — מתאימים לחיוב את המסמך הקיים
        target = out["documents"][0] if len(out["documents"]) == 1 else \
            out["duplicates"][0]["of"] if not out["documents"] and len(out["duplicates"]) == 1 else None
        if target and tx.status == "open":
            tx.matched_document_id, tx.status, tx.client_answer = target, "matched", None
            services.audit(s, p.name or "anonymous", "bank_match", "bank_transaction", tx.id,
                           document_id=target, via="charge_upload")
            _close_answered_requests(s, tx.business_id, p.name or "anonymous", p.role)
            s.commit()
            out["matched"] = True
        return out

    # --- משימה יומית (Vercel Cron) ----------------------------------------------------------
    @app.get("/api/v1/cron/daily")
    def cron_daily(request: Request, s=Depends(session)):
        secret = os.getenv("CRON_SECRET", "")
        got = request.headers.get("authorization", "")
        if not secret or not secrets.compare_digest(got, f"Bearer {secret}"):
            raise HTTPException(401, "לא מורשה")
        cutoff = date.today() - timedelta(days=2)
        system = Principal("קבלה (אוטומטי)", "accountant", None)
        created = []
        for b in s.scalars(select(Business)):
            th = collab.request_receipts(s, b.id, system.name, "accountant", older_than=cutoff)
            if th is not None:
                notify(s, th, system, th.title)
                created.append(b.id)
        s.commit()
        return {"requests_created": created}

    @app.get("/api/v1/workspace/counts")
    def counts(s=Depends(session), p: Principal = Depends(principal)):
        ids = [b.id for b in s.scalars(select(Business)) if p.can_access(b.id)]
        pending = s.scalar(select(func.count(Document.id)).where(Document.status == "pending_review",
                                                                 Document.business_id.in_(ids))) if ids else 0
        th = [collab.counts(s, i) for i in ids]
        return {"queue": pending or 0, "waiting_on_accountant": sum(x["waiting_on_accountant"] for x in th),
                "waiting_on_client": sum(x["waiting_on_client"] for x in th)}
