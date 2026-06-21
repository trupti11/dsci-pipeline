"""
DSCIai Marketplace Pipeline (v2)
=================================

Downloads .docx compliance guides from Google Drive (or a local folder),
converts each to PDF, and applies the DSCIai watermark to every page.

What's in the watermark
-----------------------
- Header band on every page:
    Left:   DSCI logo (small, full opacity, transparent background)
    Center: "Drug & Health Screening Compliance Institute" (line 1)
            Document title (line 2)
    Right:  "Licensed material" (line 1)
            "Page X of Y" (line 2)
- Single large diagonal DSCI logo watermark across the body of each page,
  slightly off-center so it doesn't collide with centered title blocks.
- Logo's near-white background is automatically removed at startup so it
  composites cleanly over content underneath.

Usage
-----

    # Pull from a Google Drive folder
    python build_watermarked_marketplace_pdfs.py \\
        --drive-folder-id 1AbCdEfGhIjKlMnOpQrStUvWxYz \\
        --logo dsci-logo2.png \\
        --output ./marketplace_pdfs \\
        --previews

    # Process a local folder
    python build_watermarked_marketplace_pdfs.py \\
        --local-dir ./kits \\
        --logo dsci-logo2.png \\
        --output ./marketplace_pdfs \\
        --previews

    # Process a single file (for testing)
    python build_watermarked_marketplace_pdfs.py \\
        --local-file ./kits/Alabama.docx \\
        --logo dsci-logo2.png \\
        --output ./marketplace_pdfs

Outputs go to:
    {output}/{stem}.pdf                          - Full watermarked PDF
    {output}/previews/{stem}_preview.pdf          - First 2 pages (if --previews)
    {output}/manifest.json                        - JSON index of everything

Google Drive setup (one-time)
-----------------------------

OPTION A - Service account (headless, recommended):
  1. https://console.cloud.google.com/ → create or pick a project
  2. Enable the Google Drive API
  3. Credentials → Create credentials → Service account → download JSON
  4. In Google Drive, share the source folder with the service account's
     email (ends in @<project>.iam.gserviceaccount.com). Read-only is enough.
  5. export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json

OPTION B - OAuth (interactive):
  1. Same project as above
  2. Credentials → OAuth Client ID → Desktop app
  3. Save the downloaded JSON as `client_secrets.json` next to this script
  4. First run opens a browser to authorize; the token is cached after that

Dependencies
------------

    pip install google-api-python-client google-auth google-auth-oauthlib \\
                google-auth-httplib2 python-docx pypdf pillow reportlab

Also requires LibreOffice on the machine running this script:
    macOS:  brew install --cask libreoffice
    Linux:  apt install libreoffice  (or dnf, pacman, etc.)
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-5s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


class _Logger:
    def __init__(self):
        self._log = logging.getLogger("dsci")

    def _kv(self, kwargs):
        return " ".join(f"{k}={v}" for k, v in kwargs.items())

    def info(self, event, **kwargs):
        self._log.info(f"{event} {self._kv(kwargs)}".rstrip())

    def warning(self, event, **kwargs):
        self._log.warning(f"{event} {self._kv(kwargs)}".rstrip())

    def error(self, event, **kwargs):
        self._log.error(f"{event} {self._kv(kwargs)}".rstrip())

    def exception(self, event, **kwargs):
        self._log.exception(f"{event} {self._kv(kwargs)}".rstrip())


log = _Logger()

# Heavy libraries are imported inside their callers so the script gives a
# clear error when a dependency is missing instead of failing at import.


# ============================================================================
# Brand and layout configuration
# ============================================================================

# Brand color (sampled from the DSCI logo)
NAVY_RGB = (31/255, 49/255, 84/255)

# Organization name printed on every page header
ORG_NAME = "Drug & Health Screening Compliance Institute"

# Single big diagonal watermark settings
WATERMARK_WIDTH_FRACTION = 0.78         # 78% of page width
WATERMARK_OPACITY = 0.12                # very faint so text stays readable
WATERMARK_ROTATION_DEG = 30             # tilted diagonal
WATERMARK_X_OFFSET_FRACTION = -0.05     # shift 5% left of center
WATERMARK_Y_OFFSET_FRACTION = 0.10      # shift 10% above center

# Header band
HEADER_HEIGHT_INCHES = 0.65
HEADER_LOGO_WIDTH_INCHES = 0.85

# Preview PDF
PREVIEW_PAGE_COUNT = 2

# Background-removal threshold for the logo. Pixels with all three RGB
# channels above this value are progressively faded to transparent. 200
# catches the anti-aliased edges of the source logo's checker background.
LOGO_WHITE_THRESHOLD = 200

# Resize logo for embedding efficiency (smaller = smaller PDF output)
LOGO_TARGET_WIDTH_PX = 800


# ============================================================================
# Step 1: Make the logo background transparent
# ============================================================================

def make_logo_transparent(
    src_path: Path,
    dst_path: Path,
    white_threshold: int = LOGO_WHITE_THRESHOLD,
    target_width_px: int = LOGO_TARGET_WIDTH_PX,
) -> Path:
    """
    Convert the logo's near-white background to alpha transparent.

    Strategy: a pixel becomes transparent in proportion to how "white" it
    is. We use the minimum of (R, G, B) so that colored pixels (the green
    D, the navy speech bubble) stay opaque even when one channel is high.
    """
    from PIL import Image

    img = Image.open(src_path).convert("RGBA")
    pixels = img.load()
    width, height = img.size

    for y in range(height):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            min_ch = min(r, g, b)

            if min_ch >= 252:
                # Pure white -> fully transparent
                pixels[x, y] = (r, g, b, 0)
            elif min_ch >= white_threshold:
                # Anti-aliased edge -> proportional fade
                fade_range = 252 - white_threshold
                progress = (min_ch - white_threshold) / fade_range
                new_alpha = int(a * (1.0 - progress))
                pixels[x, y] = (r, g, b, new_alpha)
            # else: colored content -> keep as-is

    # Resize down for embedding efficiency
    w, h = img.size
    if w > target_width_px:
        new_h = int(h * (target_width_px / w))
        img = img.resize((target_width_px, new_h), Image.LANCZOS)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst_path, "PNG", optimize=True)
    return dst_path


# ============================================================================
# Step 2: DOCX title extraction
# ============================================================================

def extract_docx_title(docx_path: Path) -> str:
    """Pull a readable title from a .docx. Falls back to filename."""
    try:
        from docx import Document
    except ImportError:
        return docx_path.stem.replace('_', ' ').replace('-', ' ').title()

    try:
        doc = Document(str(docx_path))
        # First Heading 1 / Title
        for paragraph in doc.paragraphs:
            style_name = (paragraph.style.name or "") if paragraph.style else ""
            text = paragraph.text.strip()
            if text and style_name in ("Heading 1", "Title"):
                return text[:120]
        # Fall back to first non-empty paragraph
        for paragraph in doc.paragraphs:
            text = paragraph.text.strip()
            if text:
                return text[:120]
    except Exception as e:
        log.warning("title.extraction_failed", file=str(docx_path), error=str(e))

    return docx_path.stem.replace('_', ' ').replace('-', ' ').title()


# ============================================================================
# Step 3: DOCX -> PDF via LibreOffice headless
# ============================================================================

def find_libreoffice() -> Optional[str]:
    """Return path to LibreOffice executable, or None if not found."""
    candidates = [
        "libreoffice", "soffice",
        "/usr/bin/libreoffice", "/usr/bin/soffice",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        r"C:\Program Files\LibreOffice\program\soffice.exe",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
        if "/" not in candidate and "\\" not in candidate:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def docx_to_pdf(docx_path: Path, output_pdf: Path, timeout: int = 180) -> None:
    """Convert .docx to PDF using LibreOffice. Renames if needed."""
    soffice = find_libreoffice()
    if not soffice:
        raise RuntimeError(
            "LibreOffice not found. Install it:\n"
            "  macOS: brew install --cask libreoffice\n"
            "  Linux: apt install libreoffice"
        )

    output_dir = output_pdf.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        soffice, "--headless",
        "--convert-to", "pdf",
        "--outdir", str(output_dir),
        str(docx_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"LibreOffice conversion failed: {result.stderr}")

    expected_path = output_dir / f"{docx_path.stem}.pdf"
    if not expected_path.exists():
        raise RuntimeError(f"Expected output {expected_path} not produced")

    if expected_path != output_pdf:
        shutil.move(str(expected_path), str(output_pdf))


# ============================================================================
# Step 4: Watermark overlay
# ============================================================================

def build_watermark_overlay(
    page_width: float,
    page_height: float,
    document_title: str,
    page_number: int,
    total_pages: int,
    logo_image_path: Path,
) -> bytes:
    """Generate one PDF page containing the watermark + header overlay."""
    from PIL import Image
    from reportlab.lib.colors import Color
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas

    navy = Color(*NAVY_RGB)

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=(page_width, page_height))

    # Logo aspect ratio
    with Image.open(logo_image_path) as img:
        logo_w_px, logo_h_px = img.size
    aspect = logo_h_px / logo_w_px

    # ================================================
    # Single big diagonal watermark (slightly off-center)
    # ================================================
    c.saveState()
    c.setFillAlpha(WATERMARK_OPACITY)

    watermark_w = page_width * WATERMARK_WIDTH_FRACTION
    watermark_h = watermark_w * aspect

    center_x = page_width / 2 + (page_width * WATERMARK_X_OFFSET_FRACTION)
    center_y = page_height / 2 + (page_height * WATERMARK_Y_OFFSET_FRACTION)

    c.translate(center_x, center_y)
    c.rotate(WATERMARK_ROTATION_DEG)
    c.drawImage(
        str(logo_image_path),
        -watermark_w / 2,
        -watermark_h / 2,
        width=watermark_w,
        height=watermark_h,
        mask='auto',
        preserveAspectRatio=True,
    )
    c.restoreState()

    # ================================================
    # Header band
    # ================================================
    c.saveState()
    header_height = HEADER_HEIGHT_INCHES * inch
    header_bottom_y = page_height - header_height

    # Light white background so header text reads cleanly over watermark
    c.setFillColorRGB(1, 1, 1, alpha=0.88)
    c.rect(0, header_bottom_y, page_width, header_height, fill=1, stroke=0)

    # Separator line at bottom of header band
    c.setStrokeColor(navy)
    c.setLineWidth(0.75)
    c.line(0.5 * inch, header_bottom_y,
           page_width - 0.5 * inch, header_bottom_y)

    # Left: small logo (full opacity)
    header_logo_w = HEADER_LOGO_WIDTH_INCHES * inch
    header_logo_h = header_logo_w * aspect
    c.setFillAlpha(1.0)
    logo_y = header_bottom_y + (header_height - header_logo_h) / 2
    c.drawImage(
        str(logo_image_path),
        0.5 * inch,
        logo_y,
        width=header_logo_w,
        height=header_logo_h,
        mask='auto',
        preserveAspectRatio=True,
    )

    # Two-line text content
    line1_y = header_bottom_y + header_height - 18
    line2_y = header_bottom_y + 10

    # Center: organization name (line 1), document title (line 2)
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(page_width / 2, line1_y, ORG_NAME)

    c.setFont("Helvetica", 8)
    title_truncated = (
        document_title if len(document_title) <= 80
        else document_title[:77] + "..."
    )
    c.drawCentredString(page_width / 2, line2_y, title_truncated)

    # Right: "Licensed material" (line 1), "Page X of Y" (line 2)
    c.setFont("Helvetica", 8)
    c.drawRightString(page_width - 0.5 * inch, line1_y, "Licensed material")
    c.drawRightString(page_width - 0.5 * inch, line2_y,
                      f"Page {page_number} of {total_pages}")

    c.restoreState()

    c.save()
    return buffer.getvalue()


def apply_watermark(
    input_pdf: Path,
    output_pdf: Path,
    document_title: str,
    logo_image_path: Path,
) -> int:
    """Apply DSCIai watermark to every page. Returns page count."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(input_pdf))
    writer = PdfWriter()
    total = len(reader.pages)

    for i, page in enumerate(reader.pages, start=1):
        mb = page.mediabox
        pw, ph = float(mb.width), float(mb.height)
        overlay_bytes = build_watermark_overlay(
            page_width=pw,
            page_height=ph,
            document_title=document_title,
            page_number=i,
            total_pages=total,
            logo_image_path=logo_image_path,
        )
        overlay_page = PdfReader(io.BytesIO(overlay_bytes)).pages[0]
        page.merge_page(overlay_page)
        writer.add_page(page)

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with open(output_pdf, "wb") as f:
        writer.write(f)
    return total


def generate_preview(
    full_pdf: Path,
    preview_pdf: Path,
    page_count: int = PREVIEW_PAGE_COUNT,
) -> int:
    """Write the first N pages of full_pdf to preview_pdf."""
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(str(full_pdf))
    writer = PdfWriter()
    actual = min(page_count, len(reader.pages))
    for i in range(actual):
        writer.add_page(reader.pages[i])
    preview_pdf.parent.mkdir(parents=True, exist_ok=True)
    with open(preview_pdf, "wb") as f:
        writer.write(f)
    return actual


# ============================================================================
# Step 5: Google Drive download
# ============================================================================

DOCX_MIMETYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
GOOGLE_DOC_MIMETYPE = "application/vnd.google-apps.document"
FOLDER_MIMETYPE = "application/vnd.google-apps.folder"


def get_drive_service():
    """Build a Drive API client using a service account or OAuth."""
    try:
        from googleapiclient.discovery import build
        from google.oauth2 import service_account
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError as e:
        raise RuntimeError(
            "Google libraries not installed. Run:\n"
            "  pip install google-api-python-client google-auth "
            "google-auth-oauthlib google-auth-httplib2"
        ) from e

    SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

    # Service account
    sa_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if sa_path and Path(sa_path).exists():
        creds = service_account.Credentials.from_service_account_file(
            sa_path, scopes=SCOPES,
        )
        log.info("drive.auth", method="service_account", path=sa_path)
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    # OAuth
    token_path = Path("drive_token.json")
    secrets_path = Path("client_secrets.json")

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secrets_path.exists():
                raise RuntimeError(
                    "No credentials found. Either:\n"
                    "  (a) export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json\n"
                    "  (b) place client_secrets.json next to this script"
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(secrets_path), SCOPES,
            )
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())

    log.info("drive.auth", method="oauth")
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_docx_in_folder(service, folder_id: str,
                         recursive: bool = False) -> list[dict]:
    """List .docx and Google Doc files in a Drive folder."""
    files: list[dict] = []
    folders_to_walk = [folder_id]
    while folders_to_walk:
        current = folders_to_walk.pop(0)
        page_token = None
        while True:
            query = (
                f"'{current}' in parents and trashed = false and "
                f"(mimeType = '{DOCX_MIMETYPE}' or "
                f" mimeType = '{GOOGLE_DOC_MIMETYPE}' or "
                f" mimeType = '{FOLDER_MIMETYPE}')"
            )
            response = service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, modifiedTime, size)",
                pageToken=page_token,
                pageSize=200,
            ).execute()

            for entry in response.get("files", []):
                if entry["mimeType"] == FOLDER_MIMETYPE:
                    if recursive:
                        folders_to_walk.append(entry["id"])
                else:
                    files.append(entry)

            page_token = response.get("nextPageToken")
            if not page_token:
                break

    log.info("drive.listed", folder_id=folder_id,
             file_count=len(files), recursive=recursive)
    return files


def download_drive_file(service, file_meta: dict, destination: Path) -> Path:
    """Download a Drive file. Exports Google Docs as .docx."""
    from googleapiclient.http import MediaIoBaseDownload

    destination.parent.mkdir(parents=True, exist_ok=True)

    if file_meta["mimeType"] == GOOGLE_DOC_MIMETYPE:
        request = service.files().export_media(
            fileId=file_meta["id"], mimeType=DOCX_MIMETYPE,
        )
    else:
        request = service.files().get_media(fileId=file_meta["id"])

    with open(destination, "wb") as f:
        downloader = MediaIoBaseDownload(f, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

    log.info("drive.downloaded", name=file_meta["name"],
             dest=str(destination), size=destination.stat().st_size)
    return destination


# ============================================================================
# Step 6: Per-file pipeline
# ============================================================================

def process_one_docx(
    docx_path: Path,
    output_dir: Path,
    logo_image_path: Path,
    generate_preview_pdf: bool = False,
    title_override: Optional[str] = None,
) -> dict[str, Any]:
    """Convert one .docx -> watermarked PDF + optional preview."""

    stem = docx_path.stem
    title = title_override or extract_docx_title(docx_path)

    unwatermarked = output_dir / "_intermediate" / f"{stem}.pdf"
    watermarked = output_dir / f"{stem}.pdf"
    preview = output_dir / "previews" / f"{stem}_preview.pdf"

    started = time.time()

    log.info("process.start", file=docx_path.name, title=title)

    # 1: docx -> PDF
    docx_to_pdf(docx_path, unwatermarked)
    log.info("process.docx_to_pdf_done", file=docx_path.name)

    # 2: Watermark
    page_count = apply_watermark(unwatermarked, watermarked, title,
                                  logo_image_path)
    log.info("process.watermarked", file=docx_path.name, pages=page_count)

    # 3: Preview (optional)
    preview_pages = 0
    if generate_preview_pdf:
        preview_pages = generate_preview(watermarked, preview)
        log.info("process.preview_done", file=docx_path.name,
                 preview_pages=preview_pages)

    # 4: Clean intermediate
    try:
        unwatermarked.unlink()
        intermediate_dir = output_dir / "_intermediate"
        if intermediate_dir.exists() and not any(intermediate_dir.iterdir()):
            intermediate_dir.rmdir()
    except Exception:
        pass

    duration = time.time() - started
    return {
        "source_docx": str(docx_path),
        "title": title,
        "pdf_path": str(watermarked),
        "pdf_size_bytes": watermarked.stat().st_size,
        "page_count": page_count,
        "preview_path": str(preview) if generate_preview_pdf else None,
        "preview_pages": preview_pages,
        "duration_seconds": round(duration, 2),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================================
# Main entry
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--drive-folder-id",
                        help="Google Drive folder ID containing .docx files")
    source.add_argument("--local-dir", type=Path,
                        help="Local directory containing .docx files")
    source.add_argument("--local-file", type=Path,
                        help="Process a single .docx file (good for testing)")

    parser.add_argument("--logo", type=Path, required=True,
                        help="Path to DSCI logo PNG")
    parser.add_argument("--output", type=Path, default=Path("./marketplace_pdfs"),
                        help="Output directory (default: ./marketplace_pdfs)")
    parser.add_argument("--previews", action="store_true",
                        help="Generate preview PDFs (first 2 pages)")
    parser.add_argument("--recursive", action="store_true",
                        help="Recursively walk subfolders (Drive mode only)")
    parser.add_argument("--workdir", type=Path, default=Path("./_drive_downloads"),
                        help="Where to cache downloaded .docx files from Drive")

    args = parser.parse_args()

    if not args.logo.exists():
        log.error("logo.missing", path=str(args.logo))
        sys.exit(1)

    args.output.mkdir(parents=True, exist_ok=True)

    # Step 1: prepare the logo (make background transparent + resize)
    log.info("logo.preparing", source=str(args.logo))
    prepared_logo = args.output / "_logo_transparent.png"
    make_logo_transparent(args.logo, prepared_logo)
    log.info("logo.ready", path=str(prepared_logo),
             size_bytes=prepared_logo.stat().st_size)

    # Collect input .docx files
    docx_files: list[Path] = []

    if args.local_file:
        if not args.local_file.exists():
            log.error("file.missing", path=str(args.local_file))
            sys.exit(1)
        if args.local_file.suffix.lower() != ".docx":
            log.error("file.not_docx", path=str(args.local_file))
            sys.exit(1)
        docx_files = [args.local_file]

    elif args.local_dir:
        if not args.local_dir.exists():
            log.error("dir.missing", path=str(args.local_dir))
            sys.exit(1)
        pattern = "**/*.docx" if args.recursive else "*.docx"
        docx_files = sorted(args.local_dir.glob(pattern))
        if not docx_files:
            log.error("no_docx_files", dir=str(args.local_dir))
            sys.exit(1)

    elif args.drive_folder_id:
        args.workdir.mkdir(parents=True, exist_ok=True)
        service = get_drive_service()
        drive_files = list_docx_in_folder(service, args.drive_folder_id,
                                          recursive=args.recursive)
        if not drive_files:
            log.error("drive.no_docx", folder_id=args.drive_folder_id)
            sys.exit(1)
        for entry in drive_files:
            safe_name = entry["name"]
            if not safe_name.lower().endswith(".docx"):
                safe_name += ".docx"
            dest = args.workdir / safe_name
            download_drive_file(service, entry, dest)
            docx_files.append(dest)

    # Process every file
    log.info("batch.start", count=len(docx_files),
             output=str(args.output), previews=args.previews)

    manifest: list[dict[str, Any]] = []
    failed: list[str] = []

    for docx_file in docx_files:
        try:
            result = process_one_docx(
                docx_file,
                args.output,
                prepared_logo,
                generate_preview_pdf=args.previews,
            )
            manifest.append(result)
        except Exception as e:
            log.exception("process.failed", file=str(docx_file), error=str(e))
            failed.append(docx_file.name)

    manifest_path = args.output / "manifest.json"
    with open(manifest_path, "w") as f:
        json.dump({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "input_source": (
                f"drive:{args.drive_folder_id}" if args.drive_folder_id
                else f"local:{args.local_dir or args.local_file}"
            ),
            "succeeded_count": len(manifest),
            "failed_count": len(failed),
            "failed_files": failed,
            "documents": manifest,
        }, f, indent=2)

    log.info("batch.done",
             succeeded=len(manifest),
             failed=len(failed),
             manifest=str(manifest_path))

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
