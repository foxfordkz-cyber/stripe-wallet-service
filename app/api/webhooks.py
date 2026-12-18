import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import Svc
from app.payments.stripe_gateway import InvalidSignature, verify_webhook

router = APIRouter(tags=["webhooks"])
log = logging.getLogger("wallet.webhooks")


@router.post("/webhooks/stripe", status_code=204)
async def stripe_webhook(request: Request, svc: Svc) -> Response:
    payload = await request.body()  # the signature covers the exact received bytes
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
