import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

import httpx
from sqlmodel import Session, select

from models.webhook import Webhook

if TYPE_CHECKING:
    from models.document import Document

MAX_RETRIES = 3
BACKOFF_SECONDS = [1, 3, 9]


async def _send_with_retry(client: httpx.AsyncClient, url: str, payload: dict) -> bool:
    for attempt in range(MAX_RETRIES):
        try:
            response = await client.post(url, json=payload, timeout=5.0)
            if response.status_code < 300:
                return True
        except Exception as e:
            print(f"Webhook attempt {attempt + 1} to {url} failed: {e}")

        if attempt < MAX_RETRIES - 1:
            await asyncio.sleep(BACKOFF_SECONDS[attempt])

    print(f"Webhook to {url} failed after {MAX_RETRIES} attempts")
    return False


async def dispatch_webhooks(event_type: str, document: "Document", session: Session):
    """Fire all active webhooks subscribed to this event type. Non-fatal on failure."""
    webhooks = session.exec(
        select(Webhook)
        .where(Webhook.event_type == event_type)
        .where(Webhook.is_active == True)  # noqa: E712
    ).all()

    if not webhooks:
        return

    payload = {
        "event": event_type,
        "document_id": document.id,
        "status": document.status,
        "city": document.city,
        "timestamp": datetime.utcnow().isoformat(),
    }

    async with httpx.AsyncClient() as client:
        await asyncio.gather(
            *[_send_with_retry(client, wh.webhook_url, payload) for wh in webhooks]
        )