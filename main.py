from fastapi import FastAPI, File, UploadFile, HTTPException, Depends, status, Request, Form
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlmodel import Session, select
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from datetime import datetime
import os
import shutil
import aiofiles
import json
from typing import Optional

from database.session import get_session
from models.user import User, UserCreate, UserResponse
from models.document import Document, DocumentCreate, DocumentUpdate
from models.webhook import Webhook, WebhookCreate
from services.webhooks import dispatch_webhooks
from auth import (
    hash_password, verify_password, create_access_token,
    get_current_user, get_current_admin, get_current_manager
)
from services.weather import get_weather

app = FastAPI(title="SendIt API", version="1.0.0")

# ============================================================
# CONFIGURATION
# ============================================================
UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

MAX_FILE_SIZE = int(os.getenv("MAX_UPLOAD_SIZE", 5 * 1024 * 1024))  # 5 MB
ALLOWED_EXTENSIONS = [".pdf", ".jpg", ".jpeg", ".png", ".docx"]

# ============================================================
# RATE LIMITING
# ============================================================
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ============================================================
# AUTHENTICATION ENDPOINTS (Reuse from Lab 8)
# ============================================================
# ... (register, login endpoints from previous lab)

# ============================================================
# FILE UPLOAD ENDPOINTS
# ============================================================
def validate_file(file: UploadFile) -> tuple:
    """Validate file size and type. Returns (is_valid, error_message)"""
    file_extension = os.path.splitext(file.filename)[1].lower()
    if file_extension not in ALLOWED_EXTENSIONS:
        return False, f"File type not allowed. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}"
    return True, ""

@app.post("/documents/upload")
@limiter.limit("10/hour")
async def upload_document(
    request: Request,
    file: UploadFile = File(...),
    city: str = Form(...),
    description: Optional[str] = Form(None),
    country: str = Form("Kenya"),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    """
    Upload a document with validation.
    Enriches with weather data for the specified city.
    """
    # 1. Validate file extension
    file_extension = os.path.splitext(file.filename)[1].lower()
    if file_extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"File type not allowed. Allowed: {', '.join(ALLOWED_EXTENSIONS)}")

    # 2. Read and validate file size
    contents = await file.read()
    file_size = len(contents)
    if file_size > MAX_FILE_SIZE:
        raise HTTPException(400, f"File too large. Max size: {MAX_FILE_SIZE // (1024*1024)} MB")

    # 3. Generate safe filename
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_filename = f"{timestamp}_{current_user.id}_{file.filename.replace(' ', '_')}"
    file_path = os.path.join(UPLOAD_DIR, safe_filename)

    # 4. Save file asynchronously
    async with aiofiles.open(file_path, 'wb') as out_file:
        await out_file.write(contents)
    # Versioning: check if this user already uploaded a doc with this filename
    previous = session.exec(
        select(Document)
        .where(Document.uploader_id == current_user.id)
        .where(Document.original_filename == file.filename)
        .order_by(Document.version.desc())
    ).first()
    next_version = previous.version + 1 if previous else 1

    # 5. Create document record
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
    session.commit()
    session.refresh(document)

    # 6. Enrich with weather data (external API call)
    try:
        weather_data = await get_weather(city, country)
        if weather_data:
            document.weather_data = json.dumps(weather_data)
            document.weather_fetched_at = datetime.utcnow()
            document.status = "enriched"
            session.commit()
    except Exception as e:
        print(f"Weather API error: {e}")
        document.status = "uploaded"
        session.commit()

    await dispatch_webhooks(
        "document.enriched" if document.status == "enriched" else "document.uploaded",
        document,
        session,
    )

    return {
        "message": "Document uploaded successfully",
        "document_id": document.id,
        "filename": document.original_filename,
        "status": document.status,
        "version": document.version,
    }

@app.get("/documents")
@limiter.limit("30/minute")
def list_documents(
    request: Request,
    status: Optional[str] = None,
    city: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    """List all documents with optional filters."""
    query = select(Document)

    if current_user.role not in ["admin", "manager"]:
        query = query.where(Document.uploader_id == current_user.id)

    if status:
        query = query.where(Document.status == status)
    if city:
        query = query.where(Document.city == city)

    return session.exec(query).all()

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
    """Search documents with multiple filters."""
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

@app.get("/documents/{document_id}")
@limiter.limit("30/minute")
def get_document(
    request: Request,
    document_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    """Get a specific document."""
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if current_user.role not in ["admin", "manager"] and document.uploader_id != current_user.id:
        raise HTTPException(403, "Access denied")

    return document

@app.get("/documents/{document_id}/versions")
def get_document_versions(
    document_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Walk the previous_version_id chain to list version history."""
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

@app.delete("/documents/{document_id}")
def delete_document(
    document_id: int,
    current_user: User = Depends(get_current_manager),
    session: Session = Depends(get_session)
):
    """Delete a document (managers and admins only)."""
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if os.path.exists(document.file_path):
        os.remove(document.file_path)

    session.delete(document)
    session.commit()
    return {"message": "Document deleted successfully"}

# ============================================================
# ENRICHMENT ENDPOINTS
# ============================================================
@app.post("/documents/{document_id}/enrich")
@limiter.limit("5/minute")
async def enrich_document(
    request: Request,
    document_id: int,
    current_user: User = Depends(get_current_manager),
    session: Session = Depends(get_session)
):
    """
    Manually trigger weather enrichment for a document.
    Useful for documents that failed initial enrichment.
    """
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if document.status == "enriched":
        return {"message": "Document already enriched"}

    weather_data = await get_weather(document.city, document.country)
    if weather_data:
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

@app.get("/documents/{document_id}/weather")
@limiter.limit("10/minute")
def get_document_weather(
    request: Request,
    document_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    """Get the weather data associated with a document."""
    document = session.get(Document, document_id)
    if not document:
        raise HTTPException(404, "Document not found")

    if current_user.role not in ["admin", "manager"] and document.uploader_id != current_user.id:
        raise HTTPException(403, "Access denied")

    if not document.weather_data:
        raise HTTPException(404, "No weather data available for this document")

    return {
        "document_id": document.id,
        "city": document.city,
        "country": document.country,
        "weather": json.loads(document.weather_data)
    }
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