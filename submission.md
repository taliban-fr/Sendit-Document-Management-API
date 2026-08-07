# Lab 9 Submission — SendIt Document Management API (File Uploads & External APIs)

**Name:** Mike Kioko
**Date:** 29th July 2026

---

## 1. Swagger UI Screenshots

<!-- Paste your screenshots below. Save the image files in the same folder as this document. -->

![Swagger UI - All Endpoints](swagger_endpoints.png)

<!-- Add more if you have them, e.g.:
![Document upload with weather enrichment](swagger-upload.png)
![Document search with filters](swagger-search.png)
![Document versioning](swagger-versions.png)
![Webhook registration](swagger-webhook-register.png)
![Webhook delivery (webhook.site)](webhook-site-delivery.png)
-->

---

# Lab 9 — Exercise Submission (SendIt Document Management API)

**Name:** Mike Kioko
**Date:** 29th July 2026

## Exercise Questions

### Exercise 1 — Document Search with Filters

**Endpoint:** `GET /documents/search?q=&city=&status=&date_from=&date_to=`

```python
@app.get("/documents/search")
@limiter.limit("20/minute")
def search_documents(
    request: Request,
    q: Optional[str] = None,
    city: Optional[str] = None,
    status: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Exercise 1: search documents with multiple filters."""
    query = select(Document)

    if current_user.role not in ["admin", "manager"]:
        query = query.where(Document.uploader_id == current_user.id)

    if q:
        query = query.where(
            Document.original_filename.ilike(f"%{q}%")
            | Document.description.ilike(f"%{q}%")
        )
    if city:
        query = query.where(Document.city == city)
    if status:
        query = query.where(Document.status == status)
    if date_from:
        query = query.where(Document.uploaded_at >= date_from)
    if date_to:
        query = query.where(Document.uploaded_at <= date_to)

    return session.exec(query).all()
```

**Q1. How would you make this search efficient with a large number of documents?**
`city` is already an indexed column on the `Document` model (`index=True`); `status`
should get the same treatment since it's filtered often too. The free-text `q`
search uses `ilike`, which does a linear scan and doesn't scale well past a few
thousand rows — for real scale I'd add a Postgres full-text index
(`tsvector`/GIN) on the searchable fields, or hand off to a dedicated search
engine like Meilisearch or Elasticsearch. I'd also add pagination
(`limit`/`offset` or keyset pagination) so a broad search never returns every
matching row in one response.

**Q2. Should managers see all documents while staff see only their own? (Hint: Check the list endpoint)**
Yes — I matched the same visibility rule already used in `/documents`: staff
only see documents they uploaded, while managers and admins see everything.
Keeping this consistent across every read endpoint (list, search, get) avoids a
situation where a staff member can find a document through search that they
couldn't otherwise access through the list.

---

### Exercise 2 — Document Versioning

**New fields on `Document` (`models/document.py`):**
```python
    file_path: str

    # Versioning: incremented when a document with the same
    # original_filename (for the same uploader) is re-uploaded.
    version: int = Field(default=1)
    previous_version_id: Optional[int] = Field(default=None, foreign_key="document.id")
```

**Versioning check at the start of `upload_document` (`main.py`), before the record is created:**
```python
    # 4b. Exercise 2 — versioning: if this uploader already has a document
    # with the same original filename, this upload is a new version of it.
    previous = session.exec(
        select(Document)
        .where(Document.uploader_id == current_user.id)
        .where(Document.original_filename == file.filename)
        .order_by(Document.version.desc())
    ).first()
```

**Passing the computed version into the new `Document` row:**
```python

    # 5. Create DB record
    document = Document(
        filename=safe_filename,
        original_filename=file.filename,
        file_size=file_size,
        file_type=file.content_type or "application/octet-stream",
        city=city,
        country=country,
        description=description,
        uploader_id=current_user.id,
        file_path=file_path,
        status="processing",
        version=next_version,
        previous_version_id=previous.id if previous else None,
    )
    session.add(document)
```

**New endpoint — walks the version chain:**
```python
@app.get("/documents/{document_id}/versions")
def get_document_versions(
    document_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Exercise 2: walk the previous_version_id chain to list version history."""
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")
    if (
        current_user.role not in ["admin", "manager"]
        and document.uploader_id != current_user.id
    ):
        raise HTTPException(403, "Access denied")

    history = [document]
    current = document
    while current.previous_version_id:
        current = session.get(Document, current.previous_version_id)
        if not current:
            break
        history.append(current)
    return history
```

**Q1. How would you track changes between versions?**
Not implemented in this exercise, but the natural next step is a diff on the
metadata fields (`description`, `city`, `status`) between consecutive versions,
written to a small change-log table. For document types where content can be
extracted (e.g. PDF text), a text diff between versions would be even more
useful for showing what actually changed inside the document, not just its
metadata.

**Q2. Should you store the old version or delete it?**
Store it. SendIt's documents (waybills, invoices, customs forms) need an audit
trail — deleting history removes accountability, which was explicitly one of
the original problems the client wanted solved ("no way to know if a document
was uploaded correctly" / no tracking). The storage cost of keeping old file
versions on disk is small compared to the compliance risk of losing a version
of a customs form.

---

### Exercise 3 — Webhook Notification

**Model (`models/webhook.py`):**
```python
from sqlmodel import SQLModel, Field
from datetime import datetime
from typing import Optional


class Webhook(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    webhook_url: str
    event_type: str  # "document.enriched", "document.uploaded"
    is_active: bool = Field(default=True)
    created_by: int = Field(foreign_key="user.id")
    created_at: datetime = Field(default_factory=datetime.utcnow)


class WebhookCreate(SQLModel):
    webhook_url: str
    event_type: str
```

**Dispatch service with retry/backoff (`services/webhooks.py`):**
```python
import asyncio
import json
from datetime import datetime
from typing import TYPE_CHECKING

import httpx
from sqlmodel import Session, select

from models.webhook import Webhook

if TYPE_CHECKING:
    from models.document import Document

MAX_RETRIES = 3
BACKOFF_SECONDS = [1, 3, 9]  # exponential backoff between attempts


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
    """Fire all active webhooks subscribed to this event type. Non-fatal."""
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
```

**Endpoints (`main.py`):**
```python
@app.post("/webhooks/register", status_code=201)
def register_webhook(
    webhook_in: WebhookCreate,
    current_user: User = Depends(get_current_admin),
    session: Session = Depends(get_session),
):
    """Register a webhook for document events (admin only)."""
    if webhook_in.event_type not in ["document.enriched", "document.uploaded"]:
        raise HTTPException(400, "Invalid event_type")

    webhook = Webhook(
        webhook_url=webhook_in.webhook_url,
        event_type=webhook_in.event_type,
        created_by=current_user.id,
    )
    session.add(webhook)
    session.commit()
    session.refresh(webhook)
    return webhook


@app.get("/webhooks")
def list_webhooks(
    current_user: User = Depends(get_current_admin),
    session: Session = Depends(get_session),
):
    return session.exec(select(Webhook)).all()


@app.delete("/webhooks/{webhook_id}")
def delete_webhook(
    webhook_id: int,
    current_user: User = Depends(get_current_admin),
    session: Session = Depends(get_session),
):
    webhook = session.get(Webhook, webhook_id)
    if not webhook:
        raise HTTPException(404, "Webhook not found")
    session.delete(webhook)
    session.commit()
    return {"message": "Webhook deleted"}
```

**Wired into the upload flow — fires after enrichment, right before the response is returned:**
```python
    await dispatch_webhooks(
        "document.enriched" if document.status == "enriched" else "document.uploaded",
        document,
        session,
    )
```

**Also wired into manual enrichment:**
```python
@app.post("/documents/{document_id}/enrich")
@limiter.limit("5/minute")
async def enrich_document(
    request: Request,
    document_id: int,
    current_user: User = Depends(get_current_manager),
    session: Session = Depends(get_session),
):
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if document.status == "enriched":
        return {"message": "Document already enriched"}

    weather_data = await get_weather(document.city, document.country)
    if weather_data and "error" not in weather_data:
        document.weather_data = json.dumps(weather_data)
        document.weather_fetched_at = datetime.utcnow()
        document.status = "enriched"
        session.commit()
        await dispatch_webhooks("document.enriched", document, session)
        return {"message": "Document enriched successfully", "weather": weather_data}
    else:
        document.status = "failed"
        session.commit()
        raise HTTPException(500, "Failed to enrich document with weather data")
```

**Q1. How would you handle retries if the webhook fails?**
Implemented: each webhook POST retries up to 3 times with exponential backoff
(1s, then 3s, then 9s) before giving up. A failure is logged, not raised — a
broken or slow webhook subscriber should never block or fail the actual
document upload/enrichment flow. For a production system I'd move this off the
request path entirely into a background task queue (e.g. Celery or RQ) with a
dead-letter queue for webhooks that exhaust their retries, so failures can be
inspected and manually replayed later.

**Q2. What security measures would you put in place?**
- Sign each payload with a per-webhook HMAC secret (the way Stripe and GitHub
  do it) so the receiving endpoint can verify the request actually came from
  SendIt and wasn't spoofed.
- Only allow HTTPS URLs at registration time — reject plain HTTP.
- Restrict registration/management to admins only (already enforced).
- Validate that the URL doesn't point at an internal/private IP range before
  saving it, to prevent the webhook feature being used for SSRF against
  SendIt's own internal network.

---

## Known Limitations
- No pagination yet on `/documents` or `/documents/search`.
- Webhook retries currently run in-process rather than via a background queue.
- Webhook payloads are not yet HMAC-signed.
-