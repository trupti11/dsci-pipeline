"""
DSCIai Marketplace Document Uploader (v2)
==========================================

Uploads BOTH the .docx source AND a clean PDF conversion to S3, organized
by version + jurisdiction. The .docx is the source of truth; the clean PDF
is the operational artifact the download Lambda uses as input for personalization.

CRITICAL: The PDF uploaded here has NO DSCI watermark on it. The watermark,
buyer identity, certificate ID, encryption, and signature are all added FRESH
at download time by the Lambda. That's why every customer download is unique
and traceable.

S3 folder structure
-------------------

s3://dsci-simplified-docs-{account}/
  marketplace-source/
    v1/
      AL/
        al-employer-state-compliance-guide.docx     ← source of truth
        al-employer-state-compliance-guide.pdf      ← clean PDF (Lambda reads this)
        al-employer-state-compliance-guide.preview.pdf  ← public preview
        al-employer-state-compliance-guide.metadata.json
      CA/
        ...
    v2/                                              ← created when laws change
      AL/                                            ← only changed states move to v2
        ...

Usage
-----

    # Make sure .docx files are downloaded locally first (via 
    # build_watermarked_marketplace_pdfs.py or any other method).
    
    # Upload all .docx files from a directory
    python upload_marketplace_documents.py \\
        --docx-dir ./_drive_downloads \\
        --bucket dsci-simplified-docs-${ACCOUNT_ID} \\
        --version 1

    # Single file (e.g., after a law change)
    python upload_marketplace_documents.py \\
        --single-docx ./_drive_downloads/CaliforniaEmployers.docx \\
        --jurisdiction CA \\
        --version 2 \\
        --bucket dsci-simplified-docs-${ACCOUNT_ID}

Dependencies
------------

    pip install boto3 supabase python-slugify python-docx pypdf

Plus LibreOffice on the machine running this script:
    macOS:  brew install --cask libreoffice
    Linux:  apt install libreoffice
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError
from slugify import slugify
from supabase import create_client, Client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-5s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("uploader")


# ============================================================================
# Jurisdiction inference (from filename or title)
# ============================================================================

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
NAME_TO_CODE = {v.lower(): k for k, v in STATE_NAMES.items()}


def infer_jurisdiction(filename: str, title: str = "") -> str:
    """Pull state code from filename/title. Returns 'FEDERAL' if no state found."""
    text = (filename + " " + title).lower()
    
    # Sort by name length descending so "west virginia" matches before "virginia",
    # "north carolina" matches before "carolina" (if that were a state), etc.
    sorted_states = sorted(NAME_TO_CODE.items(), key=lambda kv: -len(kv[0]))
    
    for full_name, code in sorted_states:
        # full_name is already lowercase, e.g. "north carolina"
        variants = [
            full_name,                          # "north carolina"
            full_name.replace(" ", ""),         # "northcarolina"
            full_name.replace(" ", "_"),        # "north_carolina"
            full_name.replace(" ", "-"),        # "north-carolina"
        ]
        for variant in variants:
            if variant in text:
                return code
    
    # Last-resort: explicit 2-letter codes as standalone words ("AL_..." or " AL ")
    for code in STATE_NAMES:
        if re.search(rf'\b{code}\b', filename, re.IGNORECASE):
            return code
    
    if any(w in text for w in ["federal", "dot", "osha", "fmcsa", "faa"]):
        return "FEDERAL"
    
    return "UNKNOWN"


def slug_for(jurisdiction: str, title: str) -> str:
    """Generate URL-safe slug. E.g., 'al-employer-state-compliance-guide'"""
    base = slugify(title)
    jur = jurisdiction.lower()
    if not base.startswith(jur):
        base = f"{jur}-{base}"
    return base[:80]


def extract_title_from_docx(docx_path: Path) -> str:
    """Try to pull a title from the .docx. Falls back to filename."""
    try:
        from docx import Document
        doc = Document(str(docx_path))
        for paragraph in doc.paragraphs:
            style_name = (paragraph.style.name or "") if paragraph.style else ""
            text = paragraph.text.strip()
            if text and style_name in ("Heading 1", "Title"):
                return text[:120]
        for paragraph in doc.paragraphs:
            text = paragraph.text.strip()
            if text:
                return text[:120]
    except Exception as e:
        log.warning(f"title extraction failed for {docx_path.name}: {e}")
    
    return docx_path.stem.replace('_', ' ').replace('-', ' ').title()


# ============================================================================
# LibreOffice .docx → PDF conversion
# ============================================================================

def find_libreoffice() -> Optional[str]:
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
    """Convert .docx to PDF using LibreOffice. CLEAN PDF — no DSCI watermark."""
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


def generate_preview(full_pdf: Path, preview_pdf: Path, page_count: int = 2) -> int:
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
# S3 upload
# ============================================================================

def upload_to_s3(s3, bucket: str, local_path: Path, s3_key: str,
                  content_type: Optional[str] = None) -> dict:
    file_size = local_path.stat().st_size
    
    if not content_type:
        ext = local_path.suffix.lower()
        content_type = {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".json": "application/json",
        }.get(ext, "application/octet-stream")
    
    s3.put_object(
        Bucket=bucket,
        Key=s3_key,
        Body=local_path.read_bytes(),
        ContentType=content_type,
        ServerSideEncryption="AES256",
        Metadata={
            "uploaded-at": datetime.now(timezone.utc).isoformat(),
            "original-filename": local_path.name,
        },
    )
    log.info(f"  uploaded s3://{bucket}/{s3_key} ({file_size:,} bytes)")
    return {"s3_key": s3_key, "s3_bucket": bucket, "size_bytes": file_size}


def upload_json(s3, bucket: str, s3_key: str, data: dict) -> None:
    s3.put_object(
        Bucket=bucket,
        Key=s3_key,
        Body=json.dumps(data, indent=2).encode(),
        ContentType="application/json",
        ServerSideEncryption="AES256",
    )


# ============================================================================
# Supabase insert/update
# ============================================================================

def upsert_marketplace_document(
    supabase: Client,
    *,
    title: str,
    slug: str,
    jurisdiction: str,
    pdf_s3_key: str,
    docx_s3_key: str,
    preview_s3_key: Optional[str],
    pdf_s3_bucket: str,
    page_count: int,
    file_size: int,
    version: int,
    document_type: str = "state_compliance_kit",
    tier_required: str = "professional",
    description: Optional[str] = None,
) -> str:
    if not description:
        if jurisdiction in STATE_NAMES:
            description = (
                f"Comprehensive guide to drug and alcohol testing compliance "
                f"for employers operating in {STATE_NAMES[jurisdiction]}. "
                f"Reviewed and certified by DSCI compliance experts."
            )
        elif jurisdiction == "FEDERAL":
            description = (
                "Federal regulatory guide for drug and alcohol testing compliance. "
                "Reviewed and certified by DSCI compliance experts."
            )
        else:
            description = (
                f"Drug and alcohol testing compliance guide. "
                f"Reviewed and certified by DSCI compliance experts."
            )
    
    payload = {
        "title": title,
        "slug": slug,
        "document_type": document_type,
        "jurisdiction_code": jurisdiction,
        "description": description,
        "pdf_s3_key": pdf_s3_key,
        "pdf_s3_bucket": pdf_s3_bucket,
        "preview_pdf_s3_key": preview_s3_key,
        "page_count": page_count,
        "file_size_bytes": file_size,
        "tier_required": tier_required,
        "version": version,
        "is_published": True,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "last_legal_review_date": datetime.now(timezone.utc).date().isoformat(),
    }
    
    existing = supabase.table("marketplace_documents") \
        .select("id, version") \
        .eq("slug", slug) \
        .execute()
    
    if existing.data:
        row_id = existing.data[0]["id"]
        old_version = existing.data[0]["version"]
        if old_version >= version:
            log.info(f"  skipping {slug} (already at v{old_version} >= v{version})")
            return row_id
        supabase.table("marketplace_documents") \
            .update(payload) \
            .eq("id", row_id) \
            .execute()
        log.info(f"  updated {slug} v{old_version} -> v{version}")
        return row_id
    else:
        result = supabase.table("marketplace_documents").insert(payload).execute()
        row_id = result.data[0]["id"]
        log.info(f"  inserted {slug} v{version} as {row_id}")
        return row_id


# ============================================================================
# Per-document pipeline
# ============================================================================

def process_one_docx(
    *,
    s3,
    supabase: Client,
    bucket: str,
    version: int,
    docx_path: Path,
    workdir: Path,
    title_override: Optional[str] = None,
    jurisdiction_override: Optional[str] = None,
) -> dict:
    title = title_override or extract_title_from_docx(docx_path)
    jurisdiction = jurisdiction_override or infer_jurisdiction(docx_path.name, title)
    
    if jurisdiction == "UNKNOWN":
        log.warning(f"could not infer jurisdiction for {docx_path.name}; using FEDERAL")
        jurisdiction = "FEDERAL"
    
    slug = slug_for(jurisdiction, title)
    log.info(f"processing {docx_path.name} → {slug} (v{version}, {jurisdiction})")
    
    workdir.mkdir(parents=True, exist_ok=True)
    pdf_path = workdir / f"{slug}.pdf"
    preview_path = workdir / f"{slug}.preview.pdf"
    
    # Convert .docx to clean PDF (no DSCI watermark)
    docx_to_pdf(docx_path, pdf_path)
    generate_preview(pdf_path, preview_path, page_count=2)
    
    from pypdf import PdfReader
    full_page_count = len(PdfReader(str(pdf_path)).pages)
    
    # S3 keys (versioned + jurisdictional folder structure)
    base_prefix = f"marketplace-source/v{version}/{jurisdiction}"
    docx_key = f"{base_prefix}/{slug}.docx"
    pdf_key = f"{base_prefix}/{slug}.pdf"
    preview_key = f"{base_prefix}/{slug}.preview.pdf"
    metadata_key = f"{base_prefix}/{slug}.metadata.json"
    
    # Upload all three files
    docx_info = upload_to_s3(s3, bucket, docx_path, docx_key)
    pdf_info = upload_to_s3(s3, bucket, pdf_path, pdf_key)
    upload_to_s3(s3, bucket, preview_path, preview_key)
    
    # Write metadata.json
    metadata = {
        "title": title,
        "slug": slug,
        "jurisdiction": jurisdiction,
        "version": version,
        "docx_s3_key": docx_key,
        "pdf_s3_key": pdf_key,
        "preview_s3_key": preview_key,
        "page_count": full_page_count,
        "docx_size_bytes": docx_info["size_bytes"],
        "pdf_size_bytes": pdf_info["size_bytes"],
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "original_docx_filename": docx_path.name,
    }
    upload_json(s3, bucket, metadata_key, metadata)
    
    # Insert/update marketplace_documents row
    doc_id = upsert_marketplace_document(
        supabase,
        title=title,
        slug=slug,
        jurisdiction=jurisdiction,
        pdf_s3_key=pdf_key,
        docx_s3_key=docx_key,
        preview_s3_key=preview_key,
        pdf_s3_bucket=bucket,
        page_count=full_page_count,
        file_size=pdf_info["size_bytes"],
        version=version,
    )
    
    # Clean up working files
    pdf_path.unlink(missing_ok=True)
    preview_path.unlink(missing_ok=True)
    
    return {
        "doc_id": doc_id,
        "slug": slug,
        "jurisdiction": jurisdiction,
        "docx_key": docx_key,
        "pdf_key": pdf_key,
        "version": version,
        "page_count": full_page_count,
    }


# ============================================================================
# Main
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--docx-dir", type=Path,
                     help="Local directory with .docx files (e.g., ./_drive_downloads)")
    src.add_argument("--single-docx", type=Path,
                     help="Process a single .docx file")
    
    parser.add_argument("--bucket", required=True,
                        help="S3 bucket (existing dsci-simplified-docs-{account})")
    parser.add_argument("--version", type=int, default=1,
                        help="Document version (default 1; bump when laws change)")
    parser.add_argument("--jurisdiction",
                        help="(single-docx mode) Override jurisdiction code (e.g., CA)")
    parser.add_argument("--title",
                        help="(single-docx mode) Override document title")
    parser.add_argument("--workdir", type=Path, default=Path("/tmp/dsci-uploader"),
                        help="Where to put intermediate PDFs during conversion")
    parser.add_argument("--supabase-url", default=os.environ.get("SUPABASE_URL"))
    parser.add_argument("--supabase-key", default=os.environ.get("SUPABASE_SERVICE_KEY"))
    
    args = parser.parse_args()
    
    if not args.supabase_url or not args.supabase_key:
        log.error("Missing Supabase credentials. Set SUPABASE_URL and SUPABASE_SERVICE_KEY env vars or pass --supabase-url / --supabase-key.")
        sys.exit(1)
    
    s3 = boto3.client("s3")
    supabase = create_client(args.supabase_url, args.supabase_key)
    
    docx_files: list[Path] = []
    
    if args.single_docx:
        if not args.single_docx.exists():
            log.error(f"file not found: {args.single_docx}")
            sys.exit(1)
        docx_files = [args.single_docx]
    
    elif args.docx_dir:
        if not args.docx_dir.exists():
            log.error(f"directory not found: {args.docx_dir}")
            sys.exit(1)
        docx_files = sorted(args.docx_dir.glob("*.docx"))
        if not docx_files:
            log.error(f"no .docx files in {args.docx_dir}")
            sys.exit(1)
    
    log.info(f"will process {len(docx_files)} .docx files into v{args.version}")
    
    results = []
    failed = []
    
    for i, docx_file in enumerate(docx_files, 1):
        log.info(f"[{i}/{len(docx_files)}] {docx_file.name}")
        try:
            result = process_one_docx(
                s3=s3, supabase=supabase, bucket=args.bucket,
                version=args.version,
                docx_path=docx_file,
                workdir=args.workdir,
                title_override=args.title,
                jurisdiction_override=args.jurisdiction,
            )
            results.append(result)
        except Exception as e:
            log.exception(f"failed: {docx_file.name}")
            failed.append(docx_file.name)
    
    try:
        if args.workdir.exists():
            shutil.rmtree(args.workdir)
    except Exception:
        pass
    
    log.info("=" * 60)
    log.info(f"DONE: {len(results)} succeeded, {len(failed)} failed")
    if failed:
        log.error(f"failures: {failed}")
        sys.exit(1)


if __name__ == "__main__":
    main()
