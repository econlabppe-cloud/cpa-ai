"""שכבת השירות: קליטה → מנוע כללים → בקרת איכות → הכנת דוח → אישור מייצג.

עיקרון: המערכת לעולם אינה משדרת לרשויות בעצמה. ייצוג מול רשות המסים מותר רק
לרואה חשבון, יועץ מס או עורך דין (חוק הסדרת העיסוק בייעוץ מס, התשס"ה-2005),
ולכן כל דוח עובר אישור של מייצג מורשה, שנחתם על hash של תוכן הדוח.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import extraction
from .db import AuditLog, Business, Document, Report, VendorRule, utcnow
from .reports import periodic, unified_file
from .rules import engine
from .rules.checks import validate_israeli_id
from .schemas import ApprovalIn, BusinessIn, ExtractedDocument, IncomeIn, ReviewIn


# ממצאים שהשלכתם כבר מגולמת בחישוב (המע"מ לא מנוכה) — הבודק רשאי לאשר את ההוצאה למרות קיומם
NON_BLOCKING_ON_REVIEW = {"ALLOCATION_MISSING", "ALLOCATION_MALFORMED"}


class NotFound(LookupError):
    pass


class Conflict(RuntimeError):
    pass


GENESIS = "GENESIS"


def _canonical_ts(ts: datetime) -> str:
    # SQLite מחזיר datetime ללא אזור זמן; מניחים UTC כך שהחישוב יחזור זהה אחרי קריאה מהמסד
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts.isoformat()


def _row_hash(row: AuditLog) -> str:
    payload = {
        "id": row.id, "ts": _canonical_ts(row.ts), "actor": row.actor, "action": row.action,
        "entity": row.entity, "entity_id": row.entity_id, "details": row.details, "prev": row.prev_hash,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def audit(s: Session, actor: str, action: str, entity: str, entity_id: int | None, **details) -> None:
    """רשומה מקושרת לקודמתה בשרשרת hash: שינוי או מחיקה של שורה שוברים את השרשרת (ראו verify_audit)."""
    prev = s.scalar(select(AuditLog.row_hash).order_by(AuditLog.id.desc()).limit(1)) or GENESIS
    row = AuditLog(actor=actor, action=action, entity=entity, entity_id=entity_id, details=details,
                   ts=datetime.now(timezone.utc), prev_hash=prev, row_hash="")
    s.add(row)
    s.flush()
    row.row_hash = _row_hash(row)


def verify_audit(s: Session) -> dict:
    prev = GENESIS
    count = 0
    for row in s.scalars(select(AuditLog).order_by(AuditLog.id)):
        count += 1
        if row.prev_hash != prev or _row_hash(row) != row.row_hash:
            return {"ok": False, "rows": count, "broken_at": row.id}
        prev = row.row_hash
    return {"ok": True, "rows": count, "broken_at": None}


def get(s: Session, model, id_: int):
    obj = s.get(model, id_)
    if obj is None:
        raise NotFound(f"{model.__tablename__}/{id_} לא נמצא")
    return obj


# --- עסקים -----------------------------------------------------------------
def create_business(s: Session, data: BusinessIn, actor: str) -> Business:
    if not validate_israeli_id(data.vat_id):
        raise ValueError(f"מספר עוסק {data.vat_id} אינו תקין (ספרת ביקורת)")
    biz = Business(**data.model_dump())
    biz.vat_id = biz.vat_id.zfill(9)
    s.add(biz)
    s.flush()
    audit(s, actor, "create", "business", biz.id, llm_consent=data.llm_consent)
    s.commit()
    return biz


def update_consent(s: Session, business_id: int, consent: bool, actor: str) -> Business:
    biz = get(s, Business, business_id)
    biz.llm_consent = consent
    audit(s, actor, "consent_change", "business", biz.id, llm_consent=consent)
    s.commit()
    return biz


# --- מסמכים ----------------------------------------------------------------
def vendor_category(s: Session, business_id: int, vendor_id: str | None) -> str | None:
    if not vendor_id:
        return None
    rule = s.scalar(select(VendorRule).where(VendorRule.business_id == business_id,
                                              VendorRule.vendor_id == vendor_id.zfill(9)))
    return rule.category if rule else None


def vendor_level(s: Session, business_id: int, vendor_id: str | None) -> str | None:
    if not vendor_id:
        return None
    rule = s.scalar(select(VendorRule).where(VendorRule.business_id == business_id,
                                              VendorRule.vendor_id == vendor_id.zfill(9)))
    return rule.level if rule else None


# ערוצים שכל מי שמחזיק בכתובת יכול לשלוח אליהם (מייל). WhatsApp מאומת לפי מספר הבעלים וחתימת Meta
UNTRUSTED_SOURCES = {"email"}
ANOMALY_MIN_HISTORY = 3
ANOMALY_FACTOR = 5.0


def party_id_of(extracted: dict) -> str | None:
    pid = extracted.get("vendor_id") or extracted.get("customer_id")
    pid = "".join(ch for ch in str(pid or "") if ch.isdigit())
    return pid.zfill(9) if pid and len(pid) <= 9 else None


def _history_checks(s: Session, biz_id: int, extracted: ExtractedDocument, source: str) -> list[dict]:
    """בדיקות מול היסטוריית הספק: ספק חדש בערוץ לא מאומת (חשבונית מזויפת) וסכום חריג (טעות חילוץ)."""
    pid = party_id_of({"vendor_id": extracted.vendor_id})
    if not pid or extracted.is_foreign_vendor:
        return []
    totals = [d.decision.get("total_amount") for d in s.scalars(select(Document).where(
        Document.business_id == biz_id, Document.direction == "expense", Document.status == "confirmed",
        Document.party_id == pid))]
    totals = sorted(t for t in totals if t)
    out = []
    if not totals and source in UNTRUSTED_SOURCES:
        out.append({"code": "NEW_VENDOR", "severity": "warning", "source": "",
                    "message": f"חשבונית ראשונה מ-{extracted.vendor_name or pid} שהגיעה במייל — לאשר שזה ספק אמיתי "
                               "שעובדים איתו (הגנה מפני חשבוניות מזויפות). מהחשבונית הבאה האישור אוטומטי"})
    total = extracted.total_amount
    if len(totals) >= ANOMALY_MIN_HISTORY and total:
        median = totals[len(totals) // 2] if len(totals) % 2 else (totals[len(totals) // 2 - 1] + totals[len(totals) // 2]) / 2
        if total > median * ANOMALY_FACTOR or total < median / ANOMALY_FACTOR:
            out.append({"code": "AMOUNT_ANOMALY", "severity": "warning", "source": "",
                        "message": f"הסכום {total:,.2f} ₪ חריג לעומת החשבוניות הקודמות מהספק (חציון {median:,.2f} ₪) — "
                                   "לוודא שהסכום חולץ נכון"})
    return out


def _store_expense(s: Session, biz: Business, extracted: ExtractedDocument, extractor: str,
                   raw_text: str | None, actor: str, *, meta: dict | None = None,
                   force_review: str | None = None) -> Document:
    """meta: source/source_ref/content_hash/dedupe_key/attachment_* (ראו ingest.py).
    force_review: טקסט ממצא שמכריח בדיקה אנושית (למשל תמונה שלא חולצה)."""
    period_date, locked = reporting_period(s, biz.id, extracted.doc_date)
    remembered = vendor_category(s, biz.id, extracted.vendor_id)
    vendor_review = vendor_level(s, biz.id, extracted.vendor_id) == "review"
    decision = engine.evaluate_expense(extracted, remembered, report_date=period_date)
    findings = list(decision.findings)
    if period_date:
        findings.append(_late_finding("LATE_DOCUMENT", extracted.doc_date, period_date, locked,
                                      "ההוצאה תדווח בתקופה הפתוחה; בדוח השנתי היא נשארת בשנת המסמך"))
        force_review = force_review or "מסמך שהגיע אחרי שתקופתו אושרה"
    annual = _annual_locked(s, biz.id, extracted.doc_date)
    if annual:
        findings.append(annual)
        force_review = force_review or "השנה של המסמך כבר נסגרה בהערכה שנתית מאושרת"
    if remembered:
        findings.append({"code": "VENDOR_MEMORY", "severity": "info",
                         "message": f"הסיווג נלקח מזיכרון הספק (קבעת בעבר: {remembered})", "source": ""})
    needs_review = decision.needs_human_review
    if vendor_review:
        findings.append({"code": "VENDOR_ALWAYS_REVIEW", "severity": "warning", "source": "",
                         "message": "הספק מוגדר 'בדיקה תמיד' — כל מסמך ממנו נבדק ידנית"})
        needs_review = True
    history = _history_checks(s, biz.id, extracted, (meta or {}).get("source", "manual"))
    if history:
        findings.extend(history)
        needs_review = True
    if force_review:
        findings.append({"code": "FORCED_REVIEW", "severity": "warning", "message": force_review, "source": ""})
        needs_review = True
    decision = decision.model_copy(update={"findings": findings, "needs_human_review": needs_review})
    doc = Document(
        business_id=biz.id, direction="expense",
        status="pending_review" if needs_review else "confirmed",
        extractor=extractor, doc_date=extracted.doc_date, period_date=period_date,
        party_id=party_id_of({"vendor_id": extracted.vendor_id}),
        extracted=extracted.model_dump(mode="json"), decision=decision.model_dump(mode="json"),
        raw_text=raw_text, **(meta or {}),
    )
    s.add(doc)
    s.flush()
    audit(s, actor, "ingest", "document", doc.id, extractor=extractor, status=doc.status,
          confidence=decision.confidence)
    s.commit()
    return doc


def process_text(s: Session, business_id: int, text: str, mode: str, actor: str) -> Document:
    biz = get(s, Business, business_id)
    extracted, extractor = extraction.extract_text(text, mode, biz.llm_consent)
    return _store_expense(s, biz, extracted, extractor, text, actor)


def add_income(s: Session, business_id: int, inc: IncomeIn, actor: str) -> Document:
    biz = get(s, Business, business_id)
    period_date, locked = reporting_period(s, biz.id, inc.doc_date)
    decision = engine.evaluate_income(inc.doc_date, inc.doc_type, inc.pre_vat_amount, inc.vat_amount,
                                      inc.customer_id, inc.allocation_number)
    if period_date:
        decision["findings"].append(_late_finding(
            "LATE_INCOME", inc.doc_date, period_date, locked,
            "מע\"מ עסקאות שייך לתקופת העסקה: ייתכן שנדרש דוח מתקן לתקופה המקורית (עם הפרשי הצמדה וריבית) "
            "במקום דיווח בתקופה הנוכחית — החלטת המייצג"))
        decision["needs_human_review"] = True
    annual = _annual_locked(s, biz.id, inc.doc_date)
    if annual:
        decision["findings"].append(annual)
        decision["needs_human_review"] = True
    doc = Document(
        business_id=biz.id, direction="income",
        status="pending_review" if decision["needs_human_review"] else "confirmed",
        extractor="manual", doc_date=inc.doc_date, period_date=period_date,
        party_id=party_id_of({"customer_id": inc.customer_id}), extracted=inc.model_dump(mode="json"), decision=decision,
    )
    s.add(doc)
    s.flush()
    audit(s, actor, "ingest", "document", doc.id, extractor="manual", direction="income", status=doc.status)
    s.commit()
    return doc


def list_documents(s: Session, business_id: int, status: str | None, limit: int = 100,
                   offset: int = 0, *, q: str | None = None, direction: str | None = None,
                   date_from: date | None = None, date_to: date | None = None) -> list[Document]:
    query = select(Document).where(Document.business_id == business_id)
    if status:
        query = query.where(Document.status == status)
    if direction:
        query = query.where(Document.direction == direction)
    if date_from:
        query = query.where(Document.doc_date >= date_from)
    if date_to:
        query = query.where(Document.doc_date <= date_to)
    query = query.order_by(Document.id.desc())
    if not q or not q.strip():
        return list(s.scalars(query.limit(limit).offset(offset)))
    # חיפוש חופשי בפייתון: JSON נשמר עם escape ליוניקוד, ולכן LIKE במסד לא מוצא עברית
    needle = q.strip().lower()
    digits = needle.replace(",", "").replace("₪", "")
    hits = [d for d in s.scalars(query.limit(5000)) if _matches(d, needle, digits)]
    return hits[offset:offset + limit]


def _matches(d: Document, needle: str, digits: str) -> bool:
    e, dec = d.extracted, d.decision
    hay = " ".join(str(x) for x in (
        e.get("vendor_name"), e.get("customer_name"), e.get("doc_number"), e.get("vendor_id"),
        e.get("customer_id"), e.get("allocation_number"), dec.get("category_label"), *(e.get("line_items") or []),
        d.attachment_name) if x).lower()
    if all(tok in hay for tok in needle.split()):
        return True
    try:
        amount = float(digits)
    except ValueError:
        return False
    return any(abs(float(v) - amount) < 0.01 for v in (dec.get("total_amount"), dec.get("pre_vat_amount"),
                                                       dec.get("vat_amount")) if v is not None)


def reopen_document(s: Session, doc_id: int, actor: str) -> Document:
    """החזרת מסמך מאושר לבדיקה (טעות באישור). אסור אם התקופה או השנה כבר אושרו."""
    doc = get(s, Document, doc_id)
    if doc.status != "confirmed":
        raise Conflict("אפשר להחזיר לבדיקה רק מסמך מאושר")
    _assert_period_open(s, doc.business_id, doc.period_date or doc.doc_date)
    if _annual_locked(s, doc.business_id, doc.doc_date):
        raise Conflict("המסמך נכלל בהערכה שנתית מאושרת — לא ניתן לשנותו")
    doc.status, doc.reviewed_by = "pending_review", None
    audit(s, actor, "reopen", "document", doc.id)
    s.commit()
    return doc


# דוחות שאישורם נועל תקופה לצורך שיוך מסמך מאוחר. הערכה שנתית אינה דוח מוגש ואינה מזיזה מסמכים
PERIOD_KINDS = ("vat_period", "income_tax_advance")


def reporting_period(s: Session, business_id: int, doc_date: date | None) -> tuple[date | None, list[int]]:
    """אם תאריך המסמך נופל בתקופה שדוחה אושר — מחזיר את תחילת התקופה הפתוחה הבאה ואת הדוחות הנועלים.
    אחרת (None, []): המסמך מדווח בתקופת תאריכו."""
    if doc_date is None:
        return None, []
    d, hit = doc_date, []
    while True:
        locked = s.scalars(select(Report).where(
            Report.business_id == business_id, Report.status == "approved", Report.kind.in_(PERIOD_KINDS),
            Report.period_start <= d, Report.period_end >= d).order_by(Report.period_end.desc())).first()
        if locked is None:
            break
        hit.append(locked.id)
        d = locked.period_end + timedelta(days=1)
    return (d, hit) if hit else (None, [])


def _late_finding(code: str, doc_date: date, period_date: date, locked: list[int], extra: str) -> dict:
    return {"code": code, "severity": "warning", "source": "",
            "message": f"המסמך מ-{doc_date:%d/%m/%Y} הגיע אחרי שהתקופה אושרה (דוח #{locked[0]}) — "
                       f"שויך לתקופה שמתחילה ב-{period_date:%d/%m/%Y}. {extra}"}


def _annual_locked(s: Session, business_id: int, doc_date: date | None) -> dict | None:
    if doc_date is None:
        return None
    rep = s.scalar(select(Report).where(
        Report.business_id == business_id, Report.status == "approved", Report.kind == "annual_estimate",
        Report.period_start <= doc_date, Report.period_end >= doc_date))
    if rep is None:
        return None
    return {"code": "ANNUAL_CLOSED", "severity": "warning", "source": "",
            "message": f"ההערכה השנתית ל-{doc_date.year} כבר אושרה (#{rep.id}) — המסמך משנה אותה; "
                       "ייתכן שנדרש דוח שנתי מתקן"}


def _assert_period_open(s: Session, business_id: int, doc_date: date | None) -> None:
    """אחרי אישור מייצג התקופה נעולה: הוספה או שינוי של מסמך בתוכה היה משנים דוח שכבר נחתם."""
    if doc_date is None:
        return
    locked = s.scalar(select(Report).where(
        Report.business_id == business_id, Report.status == "approved", Report.kind.in_(PERIOD_KINDS),
        Report.period_start <= doc_date, Report.period_end >= doc_date))
    if locked is not None:
        raise Conflict(f"התאריך בתקופה של דוח מאושר (#{locked.id}) — לא ניתן להוסיף או לשנות. יש לרשום בתקופה הבאה")


def _remember_vendor(s: Session, business_id: int, extracted: ExtractedDocument, category: str, who: str) -> None:
    vid = extracted.vendor_id.zfill(9)
    rule = s.scalar(select(VendorRule).where(VendorRule.business_id == business_id, VendorRule.vendor_id == vid))
    if rule:
        rule.category, rule.created_by = category, who
    else:
        s.add(VendorRule(business_id=business_id, vendor_id=vid, vendor_name=extracted.vendor_name,
                         category=category, created_by=who))


def review_document(s: Session, doc_id: int, rv: ReviewIn, actor: str) -> Document:
    doc = get(s, Document, doc_id)
    _assert_period_open(s, doc.business_id, doc.period_date or doc.doc_date)
    if doc.status == "confirmed" and _annual_locked(s, doc.business_id, doc.doc_date):
        raise Conflict("המסמך נכלל בהערכה שנתית מאושרת — לא ניתן לשנותו")
    if doc.status == "rejected" and rv.action == "confirm":
        raise Conflict("מסמך שנדחה אינו ניתן לאישור; יש להזין אותו מחדש")
    if rv.action == "reject":
        doc.status = "rejected"
    else:
        if doc.direction == "expense":
            extracted = rv.corrections or ExtractedDocument.model_validate(doc.extracted)
            period_date, _ = reporting_period(s, doc.business_id, extracted.doc_date)
            decision = engine.evaluate_expense(extracted, rv.category_override, report_date=period_date)
            blocking = [f for f in decision.findings
                        if f["severity"] == "error" and f["code"] not in NON_BLOCKING_ON_REVIEW]
            if blocking:
                raise Conflict("לא ניתן לאשר מסמך עם שגיאות חוסמות: " + "; ".join(f["message"] for f in blocking))
            doc.extracted = extracted.model_dump(mode="json")
            doc.decision = decision.model_dump(mode="json")
            doc.doc_date, doc.period_date = extracted.doc_date, period_date
            doc.party_id = party_id_of({"vendor_id": extracted.vendor_id})
            if rv.category_override and extracted.vendor_id and decision.vendor_id_valid:
                _remember_vendor(s, doc.business_id, extracted, rv.category_override, rv.reviewer)
        elif any(f["severity"] == "error" for f in doc.decision["findings"]):
            raise Conflict("מסמך הכנסה עם שגיאות — יש להזין אותו מחדש עם נתונים מתוקנים")
        doc.status = "confirmed"
    doc.reviewed_by = rv.reviewer
    audit(s, actor, f"review_{rv.action}", "document", doc.id, reviewer=rv.reviewer,
          category_override=rv.category_override, corrected=rv.corrections is not None, note=rv.note)
    s.commit()
    return doc


def mark_paid(s: Session, doc_id: int, paid_on: date | None, unpaid: bool, actor: str) -> Document:
    """סימון תשלום שלא עבר בבנק (מזומן/צ'ק). לא משנה את רשומת המס ולכן מותר גם בתקופה נעולה."""
    doc = get(s, Document, doc_id)
    if doc.status != "confirmed":
        raise Conflict("אפשר לסמן תשלום רק למסמך מאושר")
    doc.paid_on = None if unpaid else (paid_on or date.today())
    audit(s, actor, "mark_paid", "document", doc.id, paid_on=doc.paid_on.isoformat() if doc.paid_on else None)
    s.commit()
    return doc


# --- דוחות -----------------------------------------------------------------
def _build(s: Session, biz: Business, kind: str, start: date, end: date, inputs: dict) -> dict:
    if kind == "vat_period":
        return periodic.build_vat_period(s, biz, start, end)
    if kind == "income_tax_advance":
        return periodic.build_income_tax_advance(s, biz, start, end)
    if kind == "annual_estimate":
        return periodic.build_annual_estimate(s, biz, start.year, inputs.get("credit_points", 2.25),
                                              inputs.get("donations", 0.0), inputs.get("carried_loss", 0.0))
    raise ValueError(f"סוג דוח לא מוכר: {kind}")


def prepare_report(s: Session, business_id: int, kind: str, year: int, month: int | None,
                   credit_points: float, actor: str, donations: float = 0.0, carried_loss: float = 0.0) -> Report:
    biz = get(s, Business, business_id)
    if kind == "annual_estimate":
        start, end = date(year, 1, 1), date(year, 12, 31)
    else:
        if month is None:
            raise ValueError("נדרש חודש לדוח תקופתי")
        start, end = periodic.vat_period_bounds(year, month, biz.vat_frequency)
    inputs = {"credit_points": credit_points, "donations": donations, "carried_loss": carried_loss}
    payload = _build(s, biz, kind, start, end, inputs)
    payload["report_inputs"] = inputs   # לא "inputs": בדוח מע"מ המפתח הזה כבר מציין מע"מ תשומות

    for old in s.scalars(select(Report).where(
            Report.business_id == biz.id, Report.kind == kind, Report.period_start == start,
            Report.status == "prepared")):
        old.status = "superseded"
    rep = Report(business_id=biz.id, kind=kind, period_start=start, period_end=end,
                 payload=payload, content_hash=periodic.content_hash(payload), status="prepared")
    s.add(rep)
    s.flush()
    audit(s, actor, "prepare", "report", rep.id, kind=kind, hash=rep.content_hash)
    s.commit()
    return rep


def approve_report(s: Session, report_id: int, ap: ApprovalIn, actor: str) -> Report:
    rep = get(s, Report, report_id)
    if rep.status != "prepared":
        raise Conflict(f"דוח בסטטוס '{rep.status}' אינו ניתן לאישור")
    if not ap.attest:
        raise Conflict("נדרש אישור מפורש שהדוח נבדק ושהמאשר נושא באחריות המקצועית")
    if rep.payload.get("pending_document_ids"):
        raise Conflict("יש מסמכים בתקופה שממתינים לבדיקה — יש לטפל בהם ולהכין את הדוח מחדש")
    biz = get(s, Business, rep.business_id)
    inputs = rep.payload.get("report_inputs", {})
    fresh = _build(s, biz, rep.kind, rep.period_start, rep.period_end, inputs)
    fresh["report_inputs"] = inputs
    if periodic.content_hash(fresh) != rep.content_hash:
        rep.status = "superseded"
        audit(s, actor, "approve_rejected_stale", "report", rep.id)
        s.commit()
        raise Conflict("הנתונים השתנו מאז הכנת הדוח — הדוח סומן כמיושן; יש להכין אותו מחדש")
    rep.status = "approved"
    rep.approved_by = ap.approver_name
    rep.approver_license_type = ap.license_type
    rep.approver_license_number = ap.license_number
    rep.approved_at = utcnow()
    audit(s, actor, "approve", "report", rep.id, approver=ap.approver_name, license_type=ap.license_type,
          license_number=ap.license_number, hash=rep.content_hash)
    s.commit()
    return rep


def transmit_report(s: Session, report_id: int, actor: str) -> None:
    rep = get(s, Report, report_id)
    audit(s, actor, "transmit_attempt", "report", rep.id, status=rep.status)
    s.commit()
    if rep.status != "approved":
        raise Conflict("שידור אפשרי רק לדוח שאושר על ידי מייצג מורשה")
    raise NotImplementedError(
        "שידור ישיר לרשות המסים אינו ממומש: הוא מחייב הרשאת מייצג, הזדהות חזקה ומבנה שידור מאומת. "
        "יש להוריד את הדוח המאושר ולהגישו דרך המייצג."
    )


def unified_file_zip(s: Session, business_id: int, year: int, actor: str) -> bytes:
    biz = get(s, Business, business_id)
    docs = [d for d in periodic._docs(s, biz.id, date(year, 1, 1), date(year, 12, 31)) if d.status == "confirmed"]
    rows = []
    for d in docs:
        e, dec = d.extracted, d.decision
        rows.append({
            "direction": d.direction, "doc_type": e.get("doc_type"), "doc_number": e.get("doc_number"),
            "doc_date": d.doc_date,
            "party_name": e.get("vendor_name") or e.get("customer_name"),
            "party_vat_id": e.get("vendor_id") or e.get("customer_id"),
            "pre_vat": dec.get("pre_vat_amount"), "vat": dec.get("vat_amount"), "total": dec.get("total_amount"),
        })
    audit(s, actor, "export_unified_file", "business", biz.id, year=year, documents=len(rows))
    s.commit()
    return unified_file.build(biz.vat_id, biz.name, rows)


# --- פרטיות (תיקון 13 לחוק הגנת הפרטיות) --------------------------------------
def privacy_export(s: Session, business_id: int, actor: str) -> dict:
    biz = get(s, Business, business_id)
    docs = list_documents(s, biz.id, None)
    reps = list(s.scalars(select(Report).where(Report.business_id == biz.id)))
    logs = list(s.scalars(select(AuditLog).where(AuditLog.entity == "business", AuditLog.entity_id == biz.id)))
    audit(s, actor, "privacy_export", "business", biz.id)
    s.commit()
    return {
        "business": {c.name: getattr(biz, c.name) for c in Business.__table__.columns},
        "documents": [{c.name: getattr(d, c.name) for c in Document.__table__.columns} for d in docs],
        "reports": [{c.name: getattr(r, c.name) for c in Report.__table__.columns} for r in reps],
        "business_audit": [{c.name: getattr(a, c.name) for c in AuditLog.__table__.columns} for a in logs],
    }


def privacy_purge_raw(s: Session, business_id: int, actor: str) -> int:
    """מוחק טקסט גולמי של מסמכים (צמצום מידע). רשומות החשבונאות עצמן נשמרות
    כנדרש בהוראות ניהול פנקסי חשבונות (חובת שמירה) ואינן נמחקות כאן."""
    biz = get(s, Business, business_id)
    n = 0
    for d in list_documents(s, biz.id, None):
        if d.raw_text is not None:
            d.raw_text = None
            n += 1
    audit(s, actor, "privacy_purge_raw", "business", biz.id, purged=n)
    s.commit()
    return n


def bulk_confirm(s: Session, business_id: int, reviewer: str, include_unverified: bool = False) -> dict:
    """אישור מרוכז של מסמכים ממתינים שאין בהם שגיאה ולא דורשים עין אנושית (ראו home.bulk_ready)."""
    from .home import bulk_ready
    confirmed, skipped = [], []
    for doc in list_documents(s, business_id, "pending_review", limit=500):
        ok, why = bulk_ready(doc, include_unverified)
        if not ok:
            skipped.append({"id": doc.id, "reason": why})
            continue
        try:
            review_document(s, doc.id, ReviewIn(action="confirm", reviewer=reviewer), reviewer)
            confirmed.append(doc.id)
        except Conflict as e:  # תקופה נעולה וכד'
            skipped.append({"id": doc.id, "reason": str(e)})
    audit(s, reviewer, "bulk_confirm", "business", business_id, confirmed=len(confirmed), skipped=len(skipped),
          include_unverified=include_unverified)
    s.commit()
    return {"confirmed": confirmed, "skipped": skipped}


def mark_submitted(s: Session, report_id: int, reference: str, actor: str) -> Report:
    """המייצג הגיש בפועל (מחוץ למערכת) — רושמים את מספר האישור שקיבל. זה סוגר את המשימה במסך הבית."""
    rep = get(s, Report, report_id)
    if rep.status != "approved":
        raise Conflict("אפשר לסמן כהוגש רק דוח שאושר על ידי מייצג")
    if rep.submitted_at is not None:
        raise Conflict("הדוח כבר סומן כהוגש")
    rep.submitted_at, rep.submission_ref = utcnow(), reference.strip()[:100]
    audit(s, actor, "mark_submitted", "report", rep.id, reference=rep.submission_ref)
    s.commit()
    return rep
