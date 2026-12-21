import hmac
import time
from collections import defaultdict

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import require_role
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.order import Order
from app.models.payment import Payment
from app.models.user import User
from app.schemas.payment import MockCompleteRequest, PaymentCreate, WebhookPayload
from app.services.payment_service import (
    apply_webhook_event,
    create_payment,
)
from app.utils.enums import Role

router = APIRouter(prefix="/api/payments", tags=["payments"])

# Simple in-memory webhook rate limiting (10/minute per IP)
_webhook_attempts: dict[str, list[float]] = defaultdict(list)


def _check_webhook_rate_limit(identifier: str) -> None:
    now = time.time()
    if len(_webhook_attempts) > 5000:
        cutoff = now - 60
        for k in [k for k, ts in _webhook_attempts.items() if not ts or ts[-1] < cutoff]:
            _webhook_attempts.pop(k, None)
    attempts = [t for t in _webhook_attempts[identifier] if now - t < 60]
    _webhook_attempts[identifier] = attempts
    if len(attempts) >= 10:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Webhook rate limit exceeded")
    _webhook_attempts[identifier].append(now)


@router.post("/create", status_code=201)
def create(
    body: PaymentCreate,
    db: Session = Depends(get_db),
    student: User = Depends(require_role(Role.STUDENT)),
):
    order = db.get(Order, body.order_id)
    if order is None or order.student_id != student.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    payment = create_payment(db, order)
    return {
        "payment_id": payment.id,
        "provider_transaction_id": payment.provider_transaction_id,
        "amount_taka": payment.amount_taka,
        "status": payment.status.value,
        "demo_notice": "MOCK PAYMENT - no real money moves in this prototype",
    }


@router.get("/{payment_id}")
def get_payment(
    payment_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.STUDENT, Role.VENDOR, Role.ADMIN)),
):
    p = db.get(Payment, payment_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    if user.role == Role.STUDENT:
        order = db.get(Order, p.order_id)
        if order is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        if order.student_id != user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your payment")
    elif user.role == Role.VENDOR:
        order = db.get(Order, p.order_id)
        if order is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        if user.vendor_id is None or order.vendor_id != user.vendor_id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your vendor's payment")
    return {
        "id": p.id,
        "order_id": p.order_id,
        "provider": p.provider,
        "provider_transaction_id": p.provider_transaction_id,
        "amount_taka": p.amount_taka,
        "status": p.status.value,
        "failure_reason": p.failure_reason,
        "verified_at": p.verified_at.isoformat() if p.verified_at else None,
    }


@router.post("/mock/complete")
async def mock_complete(
    body: MockCompleteRequest,
    db: Session = Depends(get_db),
    student: User = Depends(require_role(Role.STUDENT)),
):
    """DEMO ONLY: acts as the mock provider's checkout confirmation page.

    It simulates the provider server by firing the webhook handler internally,
    exactly like a real provider would call POST /api/payments/webhook."""
    if settings.is_prod():
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Mock payment endpoints are disabled in production"
        )
    payment = db.get(Payment, body.payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    order = db.get(Order, payment.order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    if order.student_id != student.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your payment")

    from app.services.payment_service import simulate_provider_latency_async

    await simulate_provider_latency_async(body.delay_seconds)
    result = apply_webhook_event(
        db,
        payment=payment,
        event="payment.succeeded",
        amount_taka=payment.amount_taka,
        failure_reason=None,
    )
    return {"payment_id": payment.id, **result}


@router.post("/mock/fail")
async def mock_fail(
    body: MockCompleteRequest,
    db: Session = Depends(get_db),
    student: User = Depends(require_role(Role.STUDENT)),
):
    """DEMO ONLY: simulates a declined payment at the provider."""
    if settings.is_prod():
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Mock payment endpoints are disabled in production"
        )
    payment = db.get(Payment, body.payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    order = db.get(Order, payment.order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    if order.student_id != student.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your payment")

    from app.services.payment_service import simulate_provider_latency_async

    await simulate_provider_latency_async(body.delay_seconds)
    result = apply_webhook_event(
        db,
        payment=payment,
        event="payment.failed",
        amount_taka=payment.amount_taka,
        failure_reason=failure_reason_for(body.delay_seconds),
    )
    return {"payment_id": payment.id, **result}


def failure_reason_for(code: int) -> str:
    reasons = {0: "MOCK_INSUFFICIENT_BALANCE", 1: "MOCK_CARD_DECLINED"}
    return reasons.get(code, "MOCK_PROVIDER_ERROR")


_bearer = HTTPBearer(auto_error=False)


def _authorize_order_stream_access(db: Session, user: User, order: Order) -> None:
    """Stream is restricted to the owning student, the vendor's staff, or an admin."""
    if user.role == Role.ADMIN:
        return
    if user.role == Role.STUDENT:
        if order.student_id != user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your order")
        return
    if user.role == Role.VENDOR:
        if user.vendor_id is None or order.vendor_id != user.vendor_id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your vendor order")
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Not permitted")


@router.get("/{order_id}/stream")
async def order_stream(
    order_id: str,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    token: str | None = Query(default=None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    """SSE endpoint for real-time order tracking. Requires authentication.

    JWT is read from the Authorization header (standard for this API) and also
    accepted via `?token=` query param for EventSource clients that cannot set
    custom headers. Fallback to polling if SSE unsupported."""
    import asyncio as _asyncio
    import json as _json

    from fastapi.responses import StreamingResponse
    from sqlalchemy.orm import Session as _Session
    from sqlalchemy.orm import sessionmaker as _sessionmaker

    # The generator outlives the request-scoped session, so open fresh sessions
    # bound to the same engine (respects the test override / any custom bind).
    session_factory = _sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)

    # --- authentication -----------------------------------------------------
    token = (
        credentials.credentials
        if credentials is not None
        else token  # ?token= fallback for EventSource clients
    )
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    try:
        payload = decode_access_token(token)
    except Exception as err:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token") from err

    # Resolve the user from a short-lived session; the streaming generator opens
    # its own sessions per tick, so we do not depend on the request-scoped one.
    user = db.get(User, payload.get("sub"))
    if user is None or user.status != "ACTIVE":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User no longer exists")

    # Validate the order exists and the user may see it before streaming.
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    _authorize_order_stream_access(db, user, order)

    async def event_gen():
        for _ in range(120):  # up to 10 minutes
            db: _Session = session_factory()
            try:
                order = db.get(Order, order_id)
                if order is None:
                    yield f"data: {_json.dumps({'error': 'not found'})}\n\n"
                    break
                payload = _json.dumps(
                    {
                        "id": order.id,
                        "status": (
                            order.status.value
                            if hasattr(order.status, "value")
                            else str(order.status)
                        ),
                        "pickup_code": order.pickup_code,
                        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
                    }
                )
                yield f"data: {payload}\n\n"
                if order.status.value in ("COLLECTED", "CANCELLED", "REFUNDED", "REJECTED"):
                    break
            finally:
                db.close()
            await _asyncio.sleep(2)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/webhook")
def webhook(
    payload: WebhookPayload,
    request: Request,
    x_webhook_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Provider webhook endpoint. Protected by shared-secret header.

    Idempotent: repeated callbacks for the same transaction are safe."""
    client_id = request.client.host if request.client else "unknown"
    _check_webhook_rate_limit(client_id)
    if x_webhook_token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing webhook token")
    if not hmac.compare_digest(x_webhook_token, settings.MOCK_PAYMENT_WEBHOOK_TOKEN):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook token")

    payment = db.get(Payment, payload.payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown payment")
    if payment.provider_transaction_id != payload.provider_transaction_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Transaction id mismatch")

    result = apply_webhook_event(
        db,
        payment=payment,
        event=payload.event,
        amount_taka=payload.amount_taka,
        failure_reason=payload.failure_reason,
    )
    return {"payment_id": payment.id, **result}
