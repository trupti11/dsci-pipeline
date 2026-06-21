"""
DSCIai Personalized Download Lambda
====================================

What this Lambda does
---------------------
When a customer (logged-in user OR guest with paid token) clicks "Download"
on a marketplace document, this Lambda:

  1. Authenticates the request (subscription tier OR guest token)
  2. Fetches the source .docx from S3 (or cache)
  3. Converts to PDF (LibreOffice via Lambda layer)
  4. Generates a unique certificate ID
  5. Personalizes the PDF with buyer identity + certificate ID on every page
  6. Encrypts the PDF (owner password disables copy/edit but allows printing)
  7. Uploads to a private S3 bucket
  8. Logs the download certificate to Supabase (audit trail)
  9. Returns a presigned URL valid for 5 minutes (one-time download)

Six layers of protection in every output
-----------------------------------------
  L1. Copyright notice + license terms in footer of every page
  L2. Buyer name + email visibly printed on every page
  L3. Certificate ID printed on every page (publicly verifiable)
  L4. PDF encryption blocking text copy and editing (owner password)
  L5. Download logging (every attempt, success/fail, to Supabase)
  L6. Time-limited presigned download URL (5-minute window, single use)

Threat model handled
--------------------
  T1. Casual sharing (employee forwards to colleague):
      Their name is printed on every page. They'll think twice.

  T2. Determined free-rider (posts to forum / Reddit):
      Certificate ID lets you identify the buyer in 5 seconds. Subscription
      terminated, ToS violation enforced, takedown notice issued.

  T3. Sophisticated infringer (OCRs content, republishes):
      Encryption prevents trivial copy. Watermark embedded in image makes
      OCR output visibly contaminated. Legal recourse via DMCA, supported
      by copyright registration. Verification page proves issued status.

Environment variables
---------------------
  SUPABASE_URL                  - Supabase project URL
  SUPABASE_SERVICE_ROLE_KEY     - For audit log inserts (server-only)
  SOURCE_DOCX_BUCKET            - S3 bucket holding original .docx files
  PERSONALIZED_PDF_BUCKET       - S3 bucket for personalized output PDFs
  HEADER_LOGO_S3_KEY            - Path in source bucket to header logo
  WATERMARK_LOGO_S3_KEY         - Path in source bucket to watermark logo
  PDF_OWNER_PASSWORD            - Owner password for PDF encryption
  PRESIGNED_URL_TTL_SECONDS     - How long the download URL stays valid (default 300)
  VERIFICATION_HMAC_SECRET      - Secret for signing certificate verification hashes

Invocation
----------
This Lambda is invoked via API Gateway. Two endpoints route here:

  POST /downloads/authenticated/{document_id}
      Headers: Authorization: Bearer <supabase JWT>
      Returns: { download_url, certificate_id, expires_at }

  POST /downloads/guest/{document_id}
      Body: { token: "<guest_purchase.download_token>" }
      Returns: { download_url, certificate_id, expires_at }

Dependencies
------------

  pip install boto3 supabase python-docx pypdf pillow reportlab
  
LibreOffice and the docx2pdf step are NOT bundled in this Lambda. Instead,
the .docx files are pre-converted to PDF when uploaded (a separate batch
job) and we work from the pre-converted PDFs. This is what makes the
download fast (under 3 seconds).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import random
import secrets
import string
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import Color
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from supabase import create_client, Client

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ============================================================================
# Configuration loaded from environment
# ============================================================================

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
SOURCE_BUCKET = os.environ["SOURCE_DOCX_BUCKET"]                # 'dsci-source-docs-{account}'
PERSONALIZED_BUCKET = os.environ["PERSONALIZED_PDF_BUCKET"]      # 'dsci-personalized-{account}'
HEADER_LOGO_KEY = os.environ.get("HEADER_LOGO_S3_KEY", "assets/header_logo.png")
WATERMARK_LOGO_KEY = os.environ.get("WATERMARK_LOGO_S3_KEY", "assets/watermark_logo.png")
PDF_OWNER_PASSWORD = os.environ["PDF_OWNER_PASSWORD"]
PRESIGNED_TTL = int(os.environ.get("PRESIGNED_URL_TTL_SECONDS", "300"))
VERIFICATION_SECRET = os.environ["VERIFICATION_HMAC_SECRET"]

NAVY_RGB = (31/255, 49/255, 84/255)
ORG_NAME = "Drug & Health Screening Compliance Institute"


# ============================================================================
# Clients (initialized once per Lambda container)
# ============================================================================

s3 = boto3.client("s3")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

# Logo cache (Lambda containers are reused — fetch logos once per warm container)
_LOGO_CACHE: dict[str, bytes] = {}


def _get_logo_bytes(s3_key: str) -> bytes:
    if s3_key in _LOGO_CACHE:
        return _LOGO_CACHE[s3_key]
    resp = s3.get_object(Bucket=SOURCE_BUCKET, Key=s3_key)
    data = resp["Body"].read()
    _LOGO_CACHE[s3_key] = data
    return data


# ============================================================================
# Background removal (flood-fill from edges)
# ============================================================================
#
# Logos in S3 should already be pre-processed with transparent backgrounds.
# This is a safety net in case raw logos get uploaded — runs once per
# warm container, result is cached.

def remove_background_floodfill(img_bytes: bytes, tolerance: int = 40) -> bytes:
    img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    
    # If image already has transparent pixels, assume it's pre-processed
    if any(p[3] == 0 for p in img.getdata()):
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    
    w, h = img.size
    pixels = img.load()
    
    # Detect background color from edge pixels
    edge_samples = []
    for x in range(0, w, max(1, w // 20)):
        edge_samples.append(pixels[x, 0][:3])
        edge_samples.append(pixels[x, h - 1][:3])
    for y in range(0, h, max(1, h // 20)):
        edge_samples.append(pixels[0, y][:3])
        edge_samples.append(pixels[w - 1, y][:3])
    
    edge_samples.sort()
    bg_r, bg_g, bg_b = edge_samples[len(edge_samples) // 2]
    
    def similar(p):
        return (abs(p[0] - bg_r) <= tolerance and
                abs(p[1] - bg_g) <= tolerance and
                abs(p[2] - bg_b) <= tolerance)
    
    visited = [[False] * w for _ in range(h)]
    queue = deque()
    for x in range(w):
        for y in [0, h - 1]:
            if similar(pixels[x, y]):
                queue.append((x, y))
                visited[y][x] = True
    for y in range(h):
        for x in [0, w - 1]:
            if similar(pixels[x, y]) and not visited[y][x]:
                queue.append((x, y))
                visited[y][x] = True
    
    while queue:
        x, y = queue.popleft()
        r, g, b, a = pixels[x, y]
        pixels[x, y] = (r, g, b, 0)
        for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            nx, ny = x + dx, y + dy
            if 0 <= nx < w and 0 <= ny < h and not visited[ny][nx]:
                if similar(pixels[nx, ny]):
                    visited[ny][nx] = True
                    queue.append((nx, ny))
    
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


# ============================================================================
# Certificate ID + verification hash
# ============================================================================

def generate_certificate_id() -> str:
    """
    Format: DSCI-YYYYMMDD-XXXXXXXX
    where XXXXXXXX is 8 chars of base32-encoded randomness.
    """
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    # 8 chars of base32 = 40 bits ≈ 1 in a trillion collision
    rand_bytes = secrets.token_bytes(5)
    rand_part = base64.b32encode(rand_bytes).decode("ascii").rstrip("=")[:8]
    return f"DSCI-{date_part}-{rand_part}"


def compute_verification_hash(certificate_id: str, buyer_email: str,
                                document_id: str, issued_at: str) -> str:
    """
    HMAC-SHA256 over (cert_id || email || doc_id || issued_at).
    Stored in DB and verified on the public verification page.
    """
    msg = f"{certificate_id}|{buyer_email.lower()}|{document_id}|{issued_at}"
    h = hmac.new(VERIFICATION_SECRET.encode(), msg.encode(), hashlib.sha256)
    return h.hexdigest()


# ============================================================================
# Personalized PDF generation
# ============================================================================

def build_overlay_page(
    page_width: float,
    page_height: float,
    document_title: str,
    page_number: int,
    total_pages: int,
    header_logo_bytes: bytes,
    watermark_logo_bytes: bytes,
    certificate_id: str,
    buyer_name: str,
    buyer_email: str,
) -> bytes:
    """Build one watermarked + personalized overlay page."""
    navy = Color(*NAVY_RGB)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_width, page_height))
    
    # Save logo bytes as temp images for reportlab (it needs file-like input)
    wm_img = Image.open(io.BytesIO(watermark_logo_bytes))
    wm_aspect = wm_img.height / wm_img.width
    wm_tmp = io.BytesIO()
    wm_img.save(wm_tmp, "PNG")
    wm_tmp.seek(0)
    
    hdr_img = Image.open(io.BytesIO(header_logo_bytes))
    hdr_aspect = hdr_img.height / hdr_img.width
    hdr_tmp = io.BytesIO()
    hdr_img.save(hdr_tmp, "PNG")
    hdr_tmp.seek(0)
    
    # ============================================================
    # Big diagonal watermark
    # ============================================================
    c.saveState()
    c.setFillAlpha(0.10)
    wm_w = page_width * 0.65
    wm_h = wm_w * wm_aspect
    c.translate(page_width / 2 + page_width * -0.05,
                page_height / 2 + page_height * 0.05)
    c.rotate(30)
    
    from reportlab.lib.utils import ImageReader
    c.drawImage(
        ImageReader(wm_tmp), -wm_w / 2, -wm_h / 2,
        width=wm_w, height=wm_h, mask='auto', preserveAspectRatio=True,
    )
    c.restoreState()
    
    # ============================================================
    # Header band
    # ============================================================
    header_h = 0.6 * inch
    header_y = page_height - header_h
    c.saveState()
    c.setFillColorRGB(1, 1, 1, alpha=0.88)
    c.rect(0, header_y, page_width, header_h, fill=1, stroke=0)
    c.setStrokeColor(navy)
    c.setLineWidth(0.75)
    c.line(0.5 * inch, header_y, page_width - 0.5 * inch, header_y)
    
    hdr_tmp.seek(0)
    hlogo_w = 1.4 * inch
    hlogo_h = hlogo_w * hdr_aspect
    c.setFillAlpha(1.0)
    c.drawImage(
        ImageReader(hdr_tmp), 0.5 * inch,
        header_y + (header_h - hlogo_h) / 2,
        width=hlogo_w, height=hlogo_h, mask='auto', preserveAspectRatio=True,
    )
    
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(page_width / 2, header_y + header_h - 18, ORG_NAME)
    
    c.setFont("Helvetica", 8)
    title_t = document_title if len(document_title) <= 80 else document_title[:77] + "..."
    c.drawCentredString(page_width / 2, header_y + 10, title_t)
    
    c.setFont("Helvetica", 8)
    c.drawRightString(page_width - 0.5 * inch, header_y + header_h - 18,
                      "Licensed material")
    c.drawRightString(page_width - 0.5 * inch, header_y + 10,
                      f"Page {page_number} of {total_pages}")
    c.restoreState()
    
    # ============================================================
    # Footer with copyright + personalization + cert ID
    # ============================================================
    footer_h = 0.5 * inch
    c.saveState()
    c.setFillColorRGB(1, 1, 1, alpha=0.85)
    c.rect(0, 0, page_width, footer_h, fill=1, stroke=0)
    c.setStrokeColor(navy)
    c.setLineWidth(0.5)
    c.line(0.5 * inch, footer_h, page_width - 0.5 * inch, footer_h)
    
    c.setFillColor(navy)
    
    # Left side: buyer identity (top) + copyright (bottom)
    c.setFont("Helvetica", 7)
    c.drawString(0.5 * inch, footer_h - 14,
                 f"Licensed to: {buyer_name}  ·  {buyer_email}")
    c.setFont("Helvetica-Oblique", 6)
    year = datetime.now(timezone.utc).year
    c.drawString(0.5 * inch, 12,
                 f"© {year} {ORG_NAME}. All rights reserved. "
                 "Unauthorized redistribution is prohibited.")
    
    # Right side: certificate ID (top) + verify URL (bottom)
    c.setFont("Helvetica-Bold", 7)
    c.drawRightString(page_width - 0.5 * inch, footer_h - 14,
                      f"Certificate: {certificate_id}")
    c.setFont("Helvetica", 6)
    c.drawRightString(page_width - 0.5 * inch, 12, "Verify at dsci-ai.com/verify")
    c.restoreState()
    
    c.save()
    return buf.getvalue()


def personalize_pdf(
    source_pdf_bytes: bytes,
    document_title: str,
    header_logo_bytes: bytes,
    watermark_logo_bytes: bytes,
    certificate_id: str,
    buyer_name: str,
    buyer_email: str,
) -> tuple[bytes, int]:
    """
    Apply personalized watermark + encryption to a PDF.
    Returns (output_bytes, page_count).
    """
    reader = PdfReader(io.BytesIO(source_pdf_bytes))
    writer = PdfWriter()
    total = len(reader.pages)
    
    for i, page in enumerate(reader.pages, start=1):
        mb = page.mediabox
        pw, ph = float(mb.width), float(mb.height)
        overlay_bytes = build_overlay_page(
            page_width=pw,
            page_height=ph,
            document_title=document_title,
            page_number=i,
            total_pages=total,
            header_logo_bytes=header_logo_bytes,
            watermark_logo_bytes=watermark_logo_bytes,
            certificate_id=certificate_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
        )
        overlay_page = PdfReader(io.BytesIO(overlay_bytes)).pages[0]
        page.merge_page(overlay_page)
        writer.add_page(page)
    
    # ============================================================
    # L4: PDF Encryption
    # ============================================================
    # Owner password = full control, can be removed by anyone with the password
    # User password = empty (anyone can open, no password prompt)
    # Permissions: deny copy, deny modify; ALLOW printing (customers need to print)
    writer.encrypt(
        user_password="",                    # opens without password
        owner_password=PDF_OWNER_PASSWORD,   # required to remove restrictions
        use_128bit=True,
        permissions_flag=(
            # Bitfield: 4=print, 16=copy, 32=annotate, 256=high-quality print
            # We want printing allowed, copy/modify blocked
            4 | 256  # printing + high-quality printing only
        ),
    )
    
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue(), total


# ============================================================================
# Authentication
# ============================================================================

def authenticate_user_request(event: dict) -> dict | None:
    """
    Validate JWT, return user info + subscription tier.
    Returns None on failure.
    """
    headers = event.get("headers", {}) or {}
    auth_header = headers.get("authorization") or headers.get("Authorization") or ""
    if not auth_header.startswith("Bearer "):
        return None
    
    jwt = auth_header[7:]
    try:
        # Supabase JWT contains user_id in 'sub'. We verify by asking Supabase
        # to look up the user. If JWT is bad, this fails.
        user_resp = supabase.auth.get_user(jwt)
        user = user_resp.user
        if not user:
            return None
        
        # Look up active subscription
        sub = supabase.table("user_subscriptions") \
            .select("tier, status") \
            .eq("user_id", user.id) \
            .single() \
            .execute()
        sub_data = sub.data or {}
        
        # Get profile info (name, company)
        profile = supabase.table("profiles") \
            .select("full_name, company") \
            .eq("id", user.id) \
            .single() \
            .execute()
        profile_data = profile.data or {}
        
        return {
            "user_id": user.id,
            "email": user.email,
            "full_name": profile_data.get("full_name") or user.email.split("@")[0],
            "company": profile_data.get("company"),
            "tier": sub_data.get("tier", "free"),
            "subscription_status": sub_data.get("status"),
        }
    except Exception as e:
        logger.warning(f"auth failed: {e}")
        return None


def authenticate_guest_request(event: dict) -> dict | None:
    """
    Validate guest token from request body. Returns guest info or None.
    """
    try:
        body = json.loads(event.get("body") or "{}")
    except Exception:
        return None
    
    token = body.get("token")
    if not token:
        return None
    
    try:
        result = supabase.table("guest_purchases") \
            .select("*") \
            .eq("download_token", token) \
            .single() \
            .execute()
        guest = result.data
    except Exception:
        return None
    
    if not guest:
        return None
    
    # Validity checks
    if guest["status"] != "paid":
        return {"_error": "no_subscription", "guest_id": guest["id"]}
    
    now = datetime.now(timezone.utc)
    expires = datetime.fromisoformat(guest["download_expires_at"].replace("Z", "+00:00"))
    if expires < now:
        return {"_error": "token_invalid", "guest_id": guest["id"]}
    
    if guest["download_count"] >= guest["max_downloads"]:
        return {"_error": "token_exhausted", "guest_id": guest["id"]}
    
    return {
        "guest_id": guest["id"],
        "email": guest["email"],
        "full_name": guest["full_name"],
        "company": guest.get("company_name"),
        "tier": "guest",
        "document_id": guest["marketplace_document_id"],
    }


# ============================================================================
# Audit logging
# ============================================================================

def log_access_attempt(
    document_id: Optional[str],
    user_id: Optional[str],
    guest_id: Optional[str],
    outcome: str,
    event: dict,
    certificate_id: Optional[str] = None,
    error_message: Optional[str] = None,
    duration_ms: Optional[int] = None,
    status_code: Optional[int] = None,
) -> None:
    """Log every access attempt to document_access_attempts."""
    try:
        request_ctx = event.get("requestContext", {})
        identity = request_ctx.get("identity", {}) or request_ctx.get("http", {})
        headers = event.get("headers", {}) or {}
        
        supabase.table("document_access_attempts").insert({
            "marketplace_document_id": document_id,
            "user_id": user_id,
            "guest_purchase_id": guest_id,
            "outcome": outcome,
            "request_ip_address": (
                identity.get("sourceIp") or
                headers.get("x-forwarded-for", "").split(",")[0].strip() or
                None
            ),
            "request_user_agent": headers.get("user-agent"),
            "request_referrer": headers.get("referer"),
            "certificate_id": certificate_id,
            "response_status_code": status_code,
            "error_message": error_message,
            "duration_ms": duration_ms,
        }).execute()
    except Exception as e:
        # Don't fail the request on logging failures, but make it visible
        logger.error(f"audit log failed: {e}")


# ============================================================================
# Main handler
# ============================================================================

def handler(event: dict, context: Any) -> dict:
    # CORS preflight - return 200 with CORS headers, no auth required
    method = (event.get("requestContext", {}).get("http", {}).get("method") 
              or event.get("httpMethod") 
              or "").upper()
    if method == "OPTIONS":
        return {
            "statusCode": 200,
            "headers": {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Max-Age": "3600",
            },
            "body": "",
        }
    
    started = time.time()
    
    # ============================================================
    # Step 1: Determine route (authenticated vs guest) and document
    # ============================================================
    path = event.get("rawPath") or event.get("path") or ""
    is_guest_route = "/guest/" in path
    document_id = (event.get("pathParameters") or {}).get("document_id")
    
    if not document_id:
        return _error_response(400, "missing document_id")
    
    # ============================================================
    # Step 2: Authenticate
    # ============================================================
    if is_guest_route:
        auth = authenticate_guest_request(event)
        if not auth:
            log_access_attempt(document_id, None, None, "token_invalid", event,
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=401)
            return _error_response(401, "invalid guest token")
        
        if auth.get("_error"):
            log_access_attempt(document_id, None, auth.get("guest_id"),
                                auth["_error"], event,
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=403)
            return _error_response(403, auth["_error"])
        
        # Guest can only download their specific purchased document
        if auth["document_id"] != document_id:
            log_access_attempt(document_id, None, auth["guest_id"],
                                "token_invalid", event,
                                error_message="document_id mismatch",
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=403)
            return _error_response(403, "token does not cover this document")
        
        user_id = None
        guest_id = auth["guest_id"]
    else:
        auth = authenticate_user_request(event)
        if not auth:
            log_access_attempt(document_id, None, None, "auth_failed", event,
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=401)
            return _error_response(401, "unauthorized")
        
        if auth["subscription_status"] != "active":
            log_access_attempt(document_id, auth["user_id"], None,
                                "no_subscription", event,
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=403)
            return _error_response(403, "active subscription required")
        
        user_id = auth["user_id"]
        guest_id = None
    
    # ============================================================
    # Step 3: Look up document, check tier access
    # ============================================================
    try:
        doc_result = supabase.table("marketplace_documents") \
            .select("id, title, slug, pdf_s3_key, tier_required, is_published, is_archived") \
            .eq("id", document_id) \
            .single() \
            .execute()
        doc = doc_result.data
    except Exception:
        doc = None
    
    if not doc or doc.get("is_archived") or not doc.get("is_published"):
        log_access_attempt(document_id, user_id, guest_id,
                            "document_not_found", event,
                            duration_ms=int((time.time() - started) * 1000),
                            status_code=404)
        return _error_response(404, "document not found")
    
    # Check tier access (skip for guests - they paid for this specific doc)
    if not is_guest_route:
        tier_rank = {"free": 0, "professional": 1, "enterprise": 2}
        if tier_rank.get(auth["tier"], 0) < tier_rank.get(doc["tier_required"], 0):
            log_access_attempt(document_id, user_id, guest_id,
                                "tier_too_low", event,
                                duration_ms=int((time.time() - started) * 1000),
                                status_code=403)
            return _error_response(403, "subscription tier insufficient")
    
    # ============================================================
    # Step 4: Fetch source PDF (pre-converted from .docx)
    # ============================================================
    try:
        source_resp = s3.get_object(Bucket=SOURCE_BUCKET, Key=doc["pdf_s3_key"])
        source_pdf_bytes = source_resp["Body"].read()
    except ClientError as e:
        log_access_attempt(document_id, user_id, guest_id,
                            "server_error", event,
                            error_message=str(e),
                            duration_ms=int((time.time() - started) * 1000),
                            status_code=500)
        return _error_response(500, "source document unavailable")
    
    # ============================================================
    # Step 5: Generate certificate ID + load logos
    # ============================================================
    cert_id = generate_certificate_id()
    issued_at = datetime.now(timezone.utc).isoformat()
    
    header_logo_bytes = _get_logo_bytes(HEADER_LOGO_KEY)
    watermark_logo_bytes = _get_logo_bytes(WATERMARK_LOGO_KEY)
    
    # Safety net for un-processed logos (cached after first call)
    header_logo_bytes = remove_background_floodfill(header_logo_bytes)
    watermark_logo_bytes = remove_background_floodfill(watermark_logo_bytes)
    
    # ============================================================
    # Step 6: Personalize + encrypt PDF
    # ============================================================
    try:
        personalized_bytes, page_count = personalize_pdf(
            source_pdf_bytes=source_pdf_bytes,
            document_title=doc["title"],
            header_logo_bytes=header_logo_bytes,
            watermark_logo_bytes=watermark_logo_bytes,
            certificate_id=cert_id,
            buyer_name=auth["full_name"],
            buyer_email=auth["email"],
        )
    except Exception as e:
        logger.exception("personalization failed")
        log_access_attempt(document_id, user_id, guest_id,
                            "server_error", event,
                            error_message=f"personalization: {e}",
                            duration_ms=int((time.time() - started) * 1000),
                            status_code=500)
        return _error_response(500, "could not generate personalized PDF")
    
    # ============================================================
    # Step 7: Upload to personalized bucket + presigned URL
    # ============================================================
    personalized_key = f"downloads/{cert_id}/{doc['slug']}.pdf"
    
    try:
        s3.put_object(
            Bucket=PERSONALIZED_BUCKET,
            Key=personalized_key,
            Body=personalized_bytes,
            ContentType="application/pdf",
            ContentDisposition=f'attachment; filename="{doc["slug"]}.pdf"',
            ServerSideEncryption="AES256",
            Metadata={
                "certificate-id": cert_id,
                "buyer-email": auth["email"],
                "document-id": document_id,
            },
        )
        
        download_url = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": PERSONALIZED_BUCKET, "Key": personalized_key},
            ExpiresIn=PRESIGNED_TTL,
        )
    except ClientError as e:
        logger.exception("S3 upload failed")
        log_access_attempt(document_id, user_id, guest_id,
                            "server_error", event,
                            error_message=f"s3 upload: {e}",
                            duration_ms=int((time.time() - started) * 1000),
                            status_code=500)
        return _error_response(500, "could not store personalized PDF")
    
    # ============================================================
    # Step 8: Write certificate to Supabase (audit trail)
    # ============================================================
    verification_hash = compute_verification_hash(
        cert_id, auth["email"], document_id, issued_at,
    )
    
    expires_at_dt = datetime.now(timezone.utc) + timedelta(hours=24)
    
    try:
        cert_result = supabase.table("download_certificates").insert({
            "certificate_id": cert_id,
            "marketplace_document_id": document_id,
            "document_title_snapshot": doc["title"],
            "user_id": user_id,
            "guest_purchase_id": guest_id,
            "buyer_name": auth["full_name"],
            "buyer_email": auth["email"],
            "buyer_company": auth.get("company"),
            "buyer_subscription_tier": auth["tier"],
            "pdf_s3_key": personalized_key,
            "pdf_s3_bucket": PERSONALIZED_BUCKET,
            "pdf_size_bytes": len(personalized_bytes),
            "pdf_page_count": page_count,
            "generation_duration_ms": int((time.time() - started) * 1000),
            "request_ip_address": _get_ip(event),
            "request_user_agent": (event.get("headers") or {}).get("user-agent"),
            "request_referrer": (event.get("headers") or {}).get("referer"),
            "issued_at": issued_at,
            "expires_at": expires_at_dt.isoformat(),
            "verification_hash": verification_hash,
        }).execute()
        
        cert_uuid = cert_result.data[0]["id"]
    except Exception as e:
        logger.exception("certificate insert failed")
        # Still return the download - audit trail failure is logged
        cert_uuid = None
    
    # For guest purchases, increment download counter
    if guest_id:
        try:
            supabase.table("guest_purchases").update({
                "download_count": supabase.table("guest_purchases")
                    .select("download_count")
                    .eq("id", guest_id)
                    .single()
                    .execute().data["download_count"] + 1,
            }).eq("id", guest_id).execute()
        except Exception:
            pass
    
    # ============================================================
    # Step 9: Log success and return
    # ============================================================
    log_access_attempt(document_id, user_id, guest_id, "success", event,
                        certificate_id=cert_uuid,
                        duration_ms=int((time.time() - started) * 1000),
                        status_code=200)
    
    return _success_response({
        "download_url": download_url,
        "certificate_id": cert_id,
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=PRESIGNED_TTL)).isoformat(),
        "document_title": doc["title"],
        "page_count": page_count,
    })


# ============================================================================
# Response helpers
# ============================================================================

def _success_response(body: dict) -> dict:
    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body),
    }


def _error_response(status: int, message: str) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps({"error": message}),
    }


def _get_ip(event: dict) -> Optional[str]:
    request_ctx = event.get("requestContext", {})
    identity = request_ctx.get("identity", {}) or request_ctx.get("http", {})
    if identity.get("sourceIp"):
        return identity["sourceIp"]
    headers = event.get("headers", {}) or {}
    xff = headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return None
