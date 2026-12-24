import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import Svc
from app.payments.stripe_gateway import InvalidSignature, verify_webhook

router = APIRouter(tags=["webhooks"])
log = logging.getLogger("wallet.webhooks")

# The largest part of an event handled here is the evidence of a dispute. Stripe limits it to 150,000
# characters, at most 900 KB when each one is escaped as \uXXXX.
MAX_BODY_BYTES = 1024 * 1024


async def read_limited(request: Request) -> bytes | None:
    """The exact received bytes, or None if there are too many. Counted while reading, because the route
    is public and Content-Length can be missing or false."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            return None
        body += chunk
    return bytes(body)


@router.post("/webhooks/stripe", status_code=204)
async def stripe_webhook(request: Request, svc: Svc) -> Response:
    payload = await read_limited(request)  # the signature covers the exact received bytes
    if payload is None:
        # The rest is not read, so the connection cannot be used again.
        return JSONResponse(
            status_code=413,
            headers={"Connection": "close"},
            content={"error": {"code": "payload_too_large", "message": f"more than {MAX_BODY_BYTES} bytes"}},
        )
    try:
        event = verify_webhook(
            payload, request.headers.get("Stripe-Signature"), svc.settings.stripe_webhook_secret.get_secret_value()
        )
    except InvalidSignature:
        return JSONResponse(status_code=400, content={"error": {"code": "invalid_signature", "message": "invalid signature"}})
    # Applied synchronously: 204 means the result is committed. A database error propagates as
    # 5xx so that Stripe redelivers the same event.
    outcome = await svc.topups.handle_event(event)
    log.info("stripe event event_id=%s type=%s outcome=%s", event.get("id"), event.get("type"), outcome)
    return Response(status_code=204)
