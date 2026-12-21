"""Regression tests for additional security vulnerabilities fixed in review.

Covers:
- Vendor IDOR on GET /api/payments/{payment_id}
- Cross-student order disclosure via shared idempotency_key
- Vendor PATCH status=SUSPENDED bypassing order rejection/refund
- Suspension leaving refunded orders stuck in REJECTED state
- Students/other vendors reading hidden menu items via include_unavailable
- CSV/spreadsheet formula injection in admin export
- Mock payment confirmation endpoints enabled in production
- Logout not revoking refresh tokens
- Protocol-relative / backslash menu image URLs
- Payment retry after a failed payment (state machine gap)
- Production TrustedHostMiddleware using full origin URLs as hostnames
"""

import csv
import io
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import settings
from app.main import create_app
from app.models.order import Order
from app.models.payment import Refund
from app.services.report_service import CSV_COLUMNS, _csv_encode_row, stream_transactions_csv
from tests.conftest import (
    WEBHOOK_HEADERS,
    admin_client,
    make_menu_item,
    make_user,
    make_vendor,
    pay_order,
    place_order,
    student_client,
    vendor_pair,
)


def _paid_order(client, db, suffix="1"):
    vendor, add_item, vh = vendor_pair(db, client, "Vendor", suffix)
    item = add_item()
    sh, _ = student_client(db, client, suffix)
    order = place_order(client, sh, vendor.id, [{"menu_item_id": item.id, "quantity": 1}])
    payment = pay_order(client, sh, order["id"])
    r = client.post(
        "/api/payments/mock/complete",
        json={"payment_id": payment["payment_id"]},
        headers=sh,
    )
    assert r.status_code == 200, r.text
    return vendor, item, vh, sh, order, payment


# ─── 1. Payment IDOR ──────────────────────────────────────────────────────────


def test_vendor_cannot_read_other_vendors_payment(client, db):
    v1, add1, vh1 = vendor_pair(db, client, "V1", "a")
    _, add2, vh2 = vendor_pair(db, client, "V2", "b")
    item = add1()
    sh, _ = student_client(db, client, "1")
    order = place_order(client, sh, v1.id, [{"menu_item_id": item.id, "quantity": 1}])
    payment = pay_order(client, sh, order["id"])
    pid = payment["payment_id"]

    # Owner student and the order's own vendor can read it.
    assert client.get(f"/api/payments/{pid}", headers=sh).status_code == 200
    assert client.get(f"/api/payments/{pid}", headers=vh1).status_code == 200

    # A different vendor cannot.
    r = client.get(f"/api/payments/{pid}", headers=vh2)
    assert r.status_code == 403

    # Admin can.
    ah, _ = admin_client(db, client, "z")
    assert client.get(f"/api/payments/{pid}", headers=ah).status_code == 200


# ─── 2. Idempotency key scoping ───────────────────────────────────────────────


def test_idempotency_key_cannot_leak_order_to_another_student(client, db):
    vendor, add_item, _ = vendor_pair(db, client, "V", "a")
    item = add_item()
    h1, _ = student_client(db, client, "1")
    h2, _ = student_client(db, client, "2")

    body = {
        "vendor_id": vendor.id,
        "items": [{"menu_item_id": item.id, "quantity": 1}],
        "idempotency_key": uuid.uuid4().hex,
    }
    r1 = client.post("/api/orders", json=body, headers=h1)
    assert r1.status_code == 201

    # Another student replaying the same key must not receive the order.
    r2 = client.post("/api/orders", json=body, headers=h2)
    assert r2.status_code == 409
    assert "order_number" not in r2.json()

    # Owner retry still resolves to the same order.
    r3 = client.post("/api/orders", json=body, headers=h1)
    assert r3.status_code == 201
    assert r3.json()["id"] == r1.json()["id"]

    count = db.scalar(select(func.count(Order.id)))
    assert count == 1


# ─── 3. Vendor suspension via PATCH must refund ───────────────────────────────


def test_patch_vendor_to_suspended_rejects_and_refunds_live_orders(client, db):
    vendor, _item, _vh, sh, order, _payment = _paid_order(client, db, "a")
    ah, _ = admin_client(db, client, "z")

    r = client.patch(f"/api/vendors/{vendor.id}", json={"status": "SUSPENDED"}, headers=ah)
    assert r.status_code == 200
    assert r.json()["status"] == "SUSPENDED"

    final = client.get(f"/api/orders/{order['id']}", headers=sh).json()
    assert final["status"] == "REFUNDED"
    assert len(db.scalars(select(Refund)).all()) == 1


def test_suspend_endpoint_marks_order_refunded(client, db):
    vendor, _item, _vh, sh, order, _payment = _paid_order(client, db, "b")
    ah, _ = admin_client(db, client, "z")

    r = client.post(f"/api/vendors/{vendor.id}/suspend", headers=ah)
    assert r.status_code == 200
    final = client.get(f"/api/orders/{order['id']}", headers=sh).json()
    assert final["status"] == "REFUNDED"
    assert len(db.scalars(select(Refund)).all()) == 1


# ─── 4. Hidden menu items ─────────────────────────────────────────────────────


def test_include_unavailable_restricted_to_owner_vendor_and_admin(client, db):
    v1, _, vh1 = vendor_pair(db, client, "V1", "a")
    _, _, vh2 = vendor_pair(db, client, "V2", "b")
    hidden = make_menu_item(db, v1.id, "Hidden", 10)
    hidden.is_available = False
    db.commit()

    sh, _ = student_client(db, client, "1")
    ah, _ = admin_client(db, client, "z")
    url = f"/api/vendors/{v1.id}/menu?include_unavailable=true"

    assert client.get(url, headers=sh).status_code == 403
    assert client.get(url, headers=vh2).status_code == 403
    assert client.get(url, headers=vh1).status_code == 200
    assert client.get(url, headers=ah).status_code == 200


# ─── 5. CSV formula injection ─────────────────────────────────────────────────


def test_csv_encode_row_neutralises_formula_cells():
    line = _csv_encode_row(["=1+1", "+cmd", "-2", "@x", "\tfoo", "safe", 5])
    row = next(csv.reader(io.StringIO(line)))
    assert row == ["'=1+1", "'+cmd", "'-2", "'@x", "'\tfoo", "safe", "5"]


def test_csv_export_neutralises_malicious_vendor_name(client, db):
    vendor = make_vendor(db, name="=EVIL()")
    item = make_menu_item(db, vendor.id, "Dish", 50)
    sh, _ = student_client(db, client, "1")
    order = place_order(client, sh, vendor.id, [{"menu_item_id": item.id, "quantity": 1}])
    pay_order(client, sh, order["id"])

    rows = "".join(stream_transactions_csv(db))
    parsed = list(csv.reader(io.StringIO(rows)))
    vendor_col = CSV_COLUMNS.index("vendor_name")
    assert parsed[1][vendor_col] == "'=EVIL()"


# ─── 6. Mock endpoints disabled in production ─────────────────────────────────


def test_mock_payment_endpoints_disabled_in_prod(client, db, monkeypatch):
    vendor, add_item, _ = vendor_pair(db, client, "V", "a")
    item = add_item()
    sh, _ = student_client(db, client, "1")
    order = place_order(client, sh, vendor.id, [{"menu_item_id": item.id, "quantity": 1}])
    payment = pay_order(client, sh, order["id"])

    monkeypatch.setattr(settings, "ENV", "prod")
    for path in ("/api/payments/mock/complete", "/api/payments/mock/fail"):
        r = client.post(path, json={"payment_id": payment["payment_id"]}, headers=sh)
        assert r.status_code == 403, r.text


# ─── 7. Logout revokes refresh tokens ─────────────────────────────────────────


def test_logout_with_refresh_token_revokes_it(client, db):
    make_user(db, "refresh-logout@test.bd")
    r = client.post(
        "/api/auth/login",
        json={"email": "refresh-logout@test.bd", "password": "Passw0rd!Test"},
    )
    assert r.status_code == 200
    data = r.json()
    headers = {"Authorization": f"Bearer {data['access_token']}"}

    r_out = client.post(
        "/api/auth/logout", headers=headers, json={"refresh_token": data["refresh_token"]}
    )
    assert r_out.status_code == 200
    r_refresh = client.post("/api/auth/refresh", json={"refresh_token": data["refresh_token"]})
    assert r_refresh.status_code == 401


def test_logout_cannot_revoke_another_users_refresh_token(client, db):
    make_user(db, "u1@test.bd")
    make_user(db, "u2@test.bd")
    r1 = client.post("/api/auth/login", json={"email": "u1@test.bd", "password": "Passw0rd!Test"})
    r2 = client.post("/api/auth/login", json={"email": "u2@test.bd", "password": "Passw0rd!Test"})
    u1_h = {"Authorization": f"Bearer {r1.json()['access_token']}"}

    r_out = client.post(
        "/api/auth/logout", headers=u1_h, json={"refresh_token": r2.json()["refresh_token"]}
    )
    assert r_out.status_code == 200
    # u2's refresh token must remain valid.
    r_refresh = client.post("/api/auth/refresh", json={"refresh_token": r2.json()["refresh_token"]})
    assert r_refresh.status_code == 200


# ─── 8. Menu image_url hardening ──────────────────────────────────────────────


def test_protocol_relative_and_backslash_image_urls_rejected(client, db):
    v, _, vh = vendor_pair(db, client, "V", "a")
    for i, bad in enumerate(["//evil.example/x.png", "\\\\evil.example\\x.png"]):
        r = client.post(
            f"/api/vendors/{v.id}/menu-items",
            headers=vh,
            json={
                "name": f"Bad Dish {i}",
                "price_taka": 100,
                "category": "MEAL",
                "image_url": bad,
            },
        )
        assert r.status_code == 422, bad


# ─── 9. Payment retry after failure ───────────────────────────────────────────


def test_payment_can_be_retried_after_failure(client, db):
    vendor, add_item, _ = vendor_pair(db, client, "V", "a")
    item = add_item()
    sh, _ = student_client(db, client, "1")
    order = place_order(client, sh, vendor.id, [{"menu_item_id": item.id, "quantity": 1}])
    payment = pay_order(client, sh, order["id"])

    r = client.post(
        "/api/payments/mock/fail", json={"payment_id": payment["payment_id"]}, headers=sh
    )
    assert r.status_code == 200

    r2 = client.post("/api/payments/create", json={"order_id": order["id"]}, headers=sh)
    assert r2.status_code == 201, r2.text
    assert r2.json()["payment_id"] != payment["payment_id"]


# ─── 10. Prod TrustedHost uses hostnames, bounded payloads ────────────────────


def test_prod_trusted_host_derives_hostnames(monkeypatch):
    monkeypatch.setattr(settings, "ENV", "prod")
    monkeypatch.setattr(
        settings, "SECRET_KEY", "prod-super-secret-key-that-is-at-least-32-chars-long"
    )
    monkeypatch.setattr(
        settings, "MOCK_PAYMENT_WEBHOOK_TOKEN", "prod-mock-token-secret-that-is-at-least-32-chars"
    )
    monkeypatch.setattr(
        settings, "CORS_ORIGINS", "https://app.example.com:8443,http://localhost:3000"
    )
    monkeypatch.setattr(settings, "ALLOW_TEST_REGISTRATION", False)

    app = create_app()
    ok = TestClient(app, base_url="https://app.example.com").get("/health")
    assert ok.status_code == 200
    bad = TestClient(app, base_url="https://evil.example.net").get("/health")
    assert bad.status_code == 400


def test_webhook_failure_reason_length_bounded(client, db):
    vendor, add_item, _ = vendor_pair(db, client, "V", "a")
    item = add_item()
    sh, _ = student_client(db, client, "1")
    order = place_order(client, sh, vendor.id, [{"menu_item_id": item.id, "quantity": 1}])
    payment = pay_order(client, sh, order["id"])
    r = client.post(
        "/api/payments/webhook",
        headers=WEBHOOK_HEADERS,
        json={
            "event": "payment.failed",
            "payment_id": payment["payment_id"],
            "provider_transaction_id": payment["provider_transaction_id"],
            "amount_taka": payment["amount_taka"],
            "failure_reason": "x" * 300,
        },
    )
    assert r.status_code == 422
