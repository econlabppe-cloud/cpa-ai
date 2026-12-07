"""משתמשים וכניסה, הזמנות, לוח המשרד, תור משותף, רמות ספקים, תשובות לקוח לחיובים ומשימה יומית."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from cpa_ai import accounts
from cpa_ai.api import create_app

H = {"X-Requested-With": "cpa"}
TEXT = """חשבונית מס מס' {n}
אופיס דיפו בע"מ ח.פ 513456780
תאריך: 15/07/2026
סה"כ לפני מע"מ: 1,000.00
מע"מ 18%: 180.00
סה"כ לתשלום: 1,180.00"""


@pytest.fixture
def app(monkeypatch, tmp_path):
    for k in ("CPA_AI_API_KEY", "CPA_AI_USERS", "CPA_AI_ALLOW_INSECURE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CPA_AI_SETUP_CODE", "open-sesame-123")
    monkeypatch.setenv("CPA_AI_DATA_DIR", str(tmp_path / "d"))
    return create_app("sqlite://", rate_limits={"authfail": (50, 300)})


def admin_client(app) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/v1/auth/setup", json={"code": "open-sesame-123", "name": "מיכל", "email": "M@x.co",
                                           "password": "longpassword1", "license_type": "cpa",
                                           "license_number": "12345"})
    assert r.status_code == 200, r.text
    return c


def test_password_hash_roundtrip_and_salt():
    h1, h2 = accounts.hash_password("secret-pass"), accounts.hash_password("secret-pass")
    assert h1 != h2 and accounts.verify_password("secret-pass", h1) and not accounts.verify_password("x", h1)
    assert not accounts.verify_password("secret-pass", "garbage")


def test_setup_needs_code_once_and_then_login_works(app):
    c = TestClient(app)
    st = c.get("/api/v1/auth/state").json()
    assert st["setup_needed"] is True and st["user"] is None
    bad = c.post("/api/v1/auth/setup", json={"code": "wrong", "name": "x", "email": "a@b.co", "password": "longpassword1"})
    assert bad.status_code == 400
    c = admin_client(app)
    assert c.get("/api/v1/auth/state").json()["user"]["email"] == "m@x.co"
    again = TestClient(app).post("/api/v1/auth/setup", json={"code": "open-sesame-123", "name": "y",
                                                             "email": "y@b.co", "password": "longpassword1"})
    assert again.status_code == 400  # רק פעם אחת
    fresh = TestClient(app)
    assert fresh.post("/api/v1/auth/login", json={"email": "m@x.co", "password": "nope-nope"}).status_code == 400
    assert fresh.post("/api/v1/auth/login", json={"email": "M@X.CO", "password": "longpassword1"}).status_code == 200
    assert fresh.get("/api/v1/me").json()["user"]["role"] == "admin"
    fresh.post("/api/v1/auth/logout", headers=H)
    assert fresh.get("/api/v1/me").status_code == 401


def test_cookie_writes_need_the_interface_header(app):
    c = admin_client(app)
    body = {"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}
    assert c.post("/api/v1/businesses", json=body).status_code == 403  # בלי כותרת: חסום (CSRF)
    assert c.post("/api/v1/businesses", json=body, headers=H).status_code == 201


def test_invites_scope_clients_to_their_business(app):
    c = admin_client(app)
    b1 = c.post("/api/v1/businesses", headers=H, json={"name": "א", "vat_id": "037544129", "owner_name": "א"}).json()
    c.post("/api/v1/businesses", headers=H, json={"name": "ב", "vat_id": "123456782", "owner_name": "ב"})
    inv = c.post("/api/v1/invites", headers=H, json={"role": "client", "business_id": b1["id"]}).json()
    token = inv["path"].split("=", 1)[1]
    client = TestClient(app)
    assert client.get(f"/api/v1/auth/invite/{token}").json()["business_name"] == "א"
    r = client.post(f"/api/v1/auth/invite/{token}", json={"name": "דנה", "email": "d@x.co", "password": "longpassword2"})
    assert r.status_code == 200
    assert [b["id"] for b in client.get("/api/v1/businesses").json()] == [b1["id"]]
    assert client.get("/api/v1/businesses/2/documents").status_code == 404
    assert client.post("/api/v1/invites", headers=H, json={"role": "client", "business_id": b1["id"]}).status_code == 403
    # ההזמנה חד-פעמית
    assert TestClient(app).post(f"/api/v1/auth/invite/{token}", json={"name": "x", "email": "e@x.co",
                                                                     "password": "longpassword3"}).status_code == 400


def test_accountant_invited_by_admin_sees_only_clients_they_open(app):
    c = admin_client(app)
    c.post("/api/v1/businesses", headers=H, json={"name": "של המנהל", "vat_id": "037544129", "owner_name": "א"})
    tok = c.post("/api/v1/invites", headers=H, json={"role": "accountant"}).json()["path"].split("=", 1)[1]
    acc = TestClient(app)
    acc.post(f"/api/v1/auth/invite/{tok}", json={"name": "רון", "email": "r@x.co", "password": "longpassword4"})
    assert acc.get("/api/v1/businesses").json() == []
    mine = acc.post("/api/v1/businesses", headers=H, json={"name": "שלי", "vat_id": "123456782", "owner_name": "ב"})
    assert mine.status_code == 201
    assert [b["name"] for b in acc.get("/api/v1/businesses").json()] == ["שלי"]
    assert acc.get("/api/v1/users").status_code == 403
    users = c.get("/api/v1/users").json()
    assert {u["email"] for u in users} == {"m@x.co", "r@x.co"}


def test_disabled_user_loses_sessions(app):
    c = admin_client(app)
    tok = c.post("/api/v1/invites", headers=H, json={"role": "accountant"}).json()["path"].split("=", 1)[1]
    acc = TestClient(app)
    uid = acc.post(f"/api/v1/auth/invite/{tok}", json={"name": "רון", "email": "r@x.co",
                                                      "password": "longpassword4"}).json()["user"]["id"]
    assert c.patch(f"/api/v1/users/{uid}", headers=H, json={"active": False}).status_code == 200
    assert acc.get("/api/v1/me").status_code == 401


def _biz_with_docs(c):
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    c.post(f"/api/v1/businesses/{b['id']}/documents/text", headers=H, json={"text": TEXT.format(n=1)})
    c.post(f"/api/v1/businesses/{b['id']}/documents/text", headers=H,
           json={"text": "קבלה\nקפה\nסה\"כ 50"})  # לא קריא — לבדיקה
    return b


def test_board_and_queue(app):
    c = admin_client(app)
    b = _biz_with_docs(c)
    board = c.get("/api/v1/workspace/board").json()
    row = board["businesses"][0]
    assert row["id"] == b["id"] and row["stage"] in ("review", "collecting") and row["pending"] >= 1
    assert "vat_payable" in row["estimate"] and sum(board["stages"].values()) == 1
    q = c.get("/api/v1/workspace/queue").json()
    assert q and all(d["status"] == "pending_review" and d["business_name"] == "סטודיו" for d in q)
    assert c.get("/api/v1/workspace/counts").json()["queue"] == len(q)


def test_vendor_rule_review_level_forces_review(app):
    c = admin_client(app)
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    d = c.post(f"/api/v1/businesses/{b['id']}/documents/text", headers=H, json={"text": TEXT.format(n=1)}).json()
    r = c.post(f"/api/v1/documents/{d['id']}/review", headers=H,
               json={"action": "confirm", "reviewer": "מיכל", "category_override": "office_supplies"})
    assert r.status_code == 200, r.text
    rule = c.get(f"/api/v1/businesses/{b['id']}/vendor-rules").json()[0]
    assert rule.get("level", "auto") == "auto"
    assert c.patch(f"/api/v1/vendor-rules/{rule['id']}", headers=H, json={"level": "review"}).json()["level"] == "review"
    d2 = c.post(f"/api/v1/businesses/{b['id']}/documents/text", headers=H, json={"text": TEXT.format(n=2)}).json()
    assert d2["status"] == "pending_review"
    assert any("בדיקה תמיד" in f["message"] for f in d2["decision"]["findings"])


def _bank(c, bid, days_ago=5, amount=-240.0, desc="סונול"):
    day = (date.today() - timedelta(days=days_ago)).isoformat()
    r = c.post(f"/api/v1/businesses/{bid}/bank/transactions", headers=H,
               json={"transactions": [{"date": day, "description": desc, "amount": amount, "external_id": desc + day}]})
    assert r.status_code in (200, 201), r.text
    return c.get(f"/api/v1/businesses/{bid}/bank/unmatched").json()["transactions_without_document"]


def test_client_answers_close_the_receipt_request(app):
    c = admin_client(app)
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    txs = _bank(c, b["id"])
    th = c.post(f"/api/v1/businesses/{b['id']}/threads/request-receipts", headers=H).json()
    assert th["status"] == "open"
    r = c.post(f"/api/v1/bank/{txs[0]['id']}/answer", headers=H, json={"answer": "private"})
    assert r.json()["status"] == "ignored"
    assert c.get(f"/api/v1/threads/{th['id']}").json()["status"] == "closed"
    assert c.get(f"/api/v1/businesses/{b['id']}/bank/unmatched").json()["transactions_without_document"] == []
    c.post(f"/api/v1/bank/{txs[0]['id']}/undo-answer", headers=H)
    assert len(c.get(f"/api/v1/businesses/{b['id']}/bank/unmatched").json()["transactions_without_document"]) == 1


def test_upload_for_a_charge_matches_it(app):
    c = admin_client(app)
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    tx = _bank(c, b["id"], amount=-1180.0, desc="אופיס דיפו")[0]
    r = c.post(f"/api/v1/bank/{tx['id']}/upload", headers=H,
               files={"files": ("inv.txt", TEXT.format(n=9).encode(), "text/plain")})
    assert r.status_code == 202 and r.json().get("matched") is True
    assert c.get(f"/api/v1/businesses/{b['id']}/bank/unmatched").json()["transactions_without_document"] == []


def test_daily_cron_requests_only_old_charges_and_needs_the_secret(app, monkeypatch):
    c = admin_client(app)
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    _bank(c, b["id"], days_ago=0, desc="חדש")
    assert TestClient(app).get("/api/v1/cron/daily").status_code == 401
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    auth = {"Authorization": "Bearer s3cret"}
    assert TestClient(app).get("/api/v1/cron/daily", headers=auth).json()["requests_created"] == []
    _bank(c, b["id"], days_ago=4, desc="ישן")
    assert TestClient(app).get("/api/v1/cron/daily", headers=auth).json()["requests_created"] == [b["id"]]
    assert TestClient(app).get("/api/v1/cron/daily", headers=auth).json()["requests_created"] == []  # לא כפול
    th = c.get(f"/api/v1/businesses/{b['id']}/threads").json()[0]
    assert "ישן" in c.get(f"/api/v1/threads/{th['id']}").json()["messages"][0]["body"]


def test_upload_of_an_already_received_receipt_matches_the_existing_document(app):
    c = admin_client(app)
    b = c.post("/api/v1/businesses", headers=H, json={"name": "סטודיו", "vat_id": "037544129", "owner_name": "דנה"}).json()
    files = {"files": ("inv.txt", TEXT.format(n=9).encode(), "text/plain")}
    first = c.post(f"/api/v1/businesses/{b['id']}/documents/upload", headers=H, files=files).json()
    tx = _bank(c, b["id"], amount=-50.0, desc="חיוב אחר")[0]  # סכום שונה: לא הותאם אוטומטית בייבוא
    r = c.post(f"/api/v1/bank/{tx['id']}/upload", headers=H, files=files).json()
    assert r["documents"] == [] and r.get("matched") is True
    m = [t for t in c.get(f"/api/v1/businesses/{b['id']}/bank/unmatched").json()["transactions_without_document"]]
    assert m == [] and first["documents"]


def test_claude_client_uses_vercel_gateway_when_only_a_gateway_key_is_set(monkeypatch):
    from cpa_ai.extraction import claude_llm
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CPA_AI_CLAUDE_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)
    assert claude_llm.available() is False
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gw-key")
    c = claude_llm._client()
    assert str(c.base_url).startswith("https://ai-gateway.vercel.sh") and claude_llm._model().startswith("anthropic/")
