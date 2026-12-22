"""
Enterprise Document Streaming and Inline Viewing API Router.
Provides direct inline PDF/DOCX delivery for Chatwoot mobile and web viewers,
preventing mobile redirect failures and 302 download aborts.
"""

import os
import io
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends, Query, Response, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.db.models import SessionLocal, AcknowledgementForm
from app.services.chatwoot import fetch_chatwoot_attachment, rewrite_chatwoot_attachment_url

logger = logging.getLogger(__name__)

import urllib.parse
from fastapi.security import HTTPAuthorizationCredentials
from app.core.auth import security_scheme, user_from_optional_credentials
from app.core.security import verify_link_token
from app.services.chatwoot import _configured_chatwoot_base, public_chatwoot_hosts

DOC_VIEW_SCOPE = "doc_view"
DOC_PROXY_SCOPE = "doc_proxy"
_ACTIVE_STORAGE_PREFIX = "/rails/active_storage/"


def _unauthorized():
    return HTTPException(
        status_code=401,
        detail="Authentication credentials required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authorize_link(
    credentials: Optional[HTTPAuthorizationCredentials],
    db: Session,
    scope: str,
    subject: str,
    token: Optional[str],
) -> None:
    """Allow a logged-in dashboard user, or a signed ?token= bound to this exact subject."""
    if user_from_optional_credentials(credentials, db) is not None:
        return
    if verify_link_token(scope, subject, token):
        return
    raise _unauthorized()


def _host_from_allow_item(item: str) -> str:
    """Normalize a host or absolute URL from DOCUMENT_PROXY_ALLOWED_HOSTS."""
    item = (item or "").strip().lower()
    if not item:
        return ""
    if "://" in item:
        return (urllib.parse.urlsplit(item).hostname or "").lower()
    host = item.split("/")[0]
    if host.startswith("["):
        end = host.find("]")
        return host[1:end].lower() if end != -1 else ""
    return host.split(":")[0]


def _allowed_proxy_hosts() -> set:
    hosts = set(public_chatwoot_hosts())
    internal = urllib.parse.urlsplit(_configured_chatwoot_base() or "")
    if internal.hostname:
        hosts.add(internal.hostname.lower())
    for item in os.getenv("DOCUMENT_PROXY_ALLOWED_HOSTS", "").split(","):
        host = _host_from_allow_item(item)
        if host:
            hosts.add(host)
    return hosts


def _normalized_proxy_path(path: str) -> str:
    """Fully unquote the path so a double-encoded '..' cannot skip the traversal check."""
    current = path or ""
    seen = None
    while current != seen:
        seen = current
        current = urllib.parse.unquote(current)
    return current


def check_proxy_target(url: str) -> None:
    """SSRF guard: only http(s) Chatwoot Active Storage URLs on allowlisted hosts."""
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port  # raises ValueError on an illegal port
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid document URL.")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Invalid document URL scheme.")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid document URL.")
    if parsed.hostname.lower() not in _allowed_proxy_hosts():
        raise HTTPException(status_code=400, detail="Document host is not allowed.")
    path = _normalized_proxy_path(parsed.path or "")
    if "\\" in path or not path.startswith(_ACTIVE_STORAGE_PREFIX) or ".." in path.split("/"):
        raise HTTPException(status_code=400, detail="Only Chatwoot attachment URLs can be proxied.")


router = APIRouter(prefix="/api/v1/documents", tags=["Document Services"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.get("/view/{document_identifier}")
def view_document_inline(
    document_identifier: str,
    token: Optional[str] = Query(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
):
    """
    Streams the requested document inline (Content-Disposition: inline) so that mobile
    Chatwoot in-app WebViews and mobile browsers render the PDF directly without redirect errors.
    Supports lookup by document_hash, form_no, or primary key.
    Requires a logged-in user or a signed ?token= for this identifier.
    """
    _authorize_link(credentials, db, DOC_VIEW_SCOPE, document_identifier, token)
    form = None
    if document_identifier.isdigit():
        form = db.query(AcknowledgementForm).filter(AcknowledgementForm.id == int(document_identifier)).first()
    if not form:
        form = db.query(AcknowledgementForm).filter(
            (AcknowledgementForm.document_hash == document_identifier) | 
            (AcknowledgementForm.form_no == document_identifier)
        ).first()

    file_path = None
    if form and form.file_path and os.path.exists(form.file_path):
        file_path = form.file_path
    else:
        # Check standard output directories
        possible_dirs = [
            "/app/data/output/acknowledgements",
            "data/output/acknowledgements",
            "/app/data/output/reports",
            "data/output/reports"
        ]
        for pdir in possible_dirs:
            if not os.path.exists(pdir):
                continue
            for f in os.listdir(pdir):
                if document_identifier in f:
                    candidate = os.path.join(pdir, f)
                    if os.path.isfile(candidate):
                        file_path = candidate
                        break
            if file_path:
                break

    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=f"Document '{document_identifier}' not found on server.")

    filename = os.path.basename(file_path)
    media_type = "application/pdf" if filename.lower().endswith(".pdf") else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    
    headers = {
        "Content-Disposition": f'inline; filename="{filename}"',
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "public, max-age=86400"
    }

    return FileResponse(
        path=file_path,
        media_type=media_type,
        filename=filename,
        headers=headers
    )


@router.get("/proxy")
@router.get("/proxy/{filename:path}")
def proxy_document_inline(
    request: Request,
    url: str = Query(..., description="Target document URL to stream inline"),
    filename: Optional[str] = None,
    token: Optional[str] = Query(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
):
    """
    Proxies an external or Chatwoot attachment URL and serves it with inline headers.
    Solves mobile app PDF viewer 302 redirect incompatibilities by translating redirect URLs
    to permanent ActiveStorage proxy URLs and supporting HTTP Range byte-streaming.
    """
    _authorize_link(credentials, db, DOC_PROXY_SCOPE, url, token)
    check_proxy_target(url)

    # Translate expiring redirect route to permanent proxy route if applicable,
    # then fetch via the internal Chatwoot base so the API container does not
    # dial the public inbox host.
    translated_url = url
    if "/rails/active_storage/blobs/redirect/" in translated_url:
        translated_url = translated_url.replace(
            "/rails/active_storage/blobs/redirect/",
            "/rails/active_storage/blobs/proxy/",
        )
    target_url = rewrite_chatwoot_attachment_url(translated_url)

    # Forward client Range headers for mobile PDF page-by-page streaming
    client_headers = {}
    range_header = request.headers.get("range") or request.headers.get("Range")
    if range_header:
        client_headers["Range"] = range_header

    try:
        resp = fetch_chatwoot_attachment(
            target_url,
            headers=client_headers,
            stream=True,
            timeout=30,
            raise_for_status=False,
        )

        # Fallback to the original redirect URL if the proxy route returned 404.
        if resp.status_code == 404 and translated_url != url:
            try:
                resp.close()
            except Exception:
                pass
            resp = fetch_chatwoot_attachment(
                url,
                headers=client_headers,
                stream=True,
                timeout=30,
                raise_for_status=False,
            )

        resp.raise_for_status()

        content_type = resp.headers.get("Content-Type", "application/pdf")
        out_filename = filename or "document.pdf"
        if "filename=" in resp.headers.get("Content-Disposition", ""):
            out_filename = resp.headers["Content-Disposition"].split("filename=")[-1].strip('"\' ')
        elif not filename and url.split("?")[0].split("/")[-1]:
            out_filename = url.split("?")[0].split("/")[-1]

        headers = {
            "Content-Disposition": f'inline; filename="{out_filename}"',
            "Access-Control-Allow-Origin": "*",
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=3600"
        }
        if "Content-Range" in resp.headers:
            headers["Content-Range"] = resp.headers["Content-Range"]
        if "Content-Length" in resp.headers:
            headers["Content-Length"] = resp.headers["Content-Length"]

        return StreamingResponse(
            resp.iter_content(chunk_size=65536),
            status_code=resp.status_code,
            media_type=content_type,
            headers=headers
        )
    except Exception as e:
        logger.error(f"Failed to proxy document from {url}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to fetch document: {str(e)}")
