"""Scraper orchestrator — Tier 1 only.

Responsibility: detect new versions of raw documents, archive them in S3,
record metadata in raw_documents. THAT IS ALL.

Simplification is now triggered lazily on user demand via the separate
lazy_simplifier module. This orchestrator never calls an LLM.

Flow per source entry in sources.yaml:
  1. Resolve source URL(s).
  2. Fetch raw bytes.
  3. Extract text.
  4. Hash normalized text.
  5. Compare to current raw_documents row for (jurisdiction, source_url).
  6. If hash matches -> done, no work.
  7. If hash differs (or no previous row) -> upload to S3, insert new
     raw_documents version. The DB trigger marks previous version stale
     and supersedes any cached simplifications.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date
from pathlib import Path
from typing import Any

import structlog
import yaml

from pipeline.change_detector import hash_content
from pipeline.database import Database
from pipeline.ecfr_client import EcfrClient
from pipeline.extractors import extract
from pipeline.federal_register import FederalRegisterClient
from pipeline.fetcher import Fetcher
from pipeline.legiscan_client import LegiScanClient
from pipeline.openstates_client import OpenStatesClient
from pipeline.settings import get_settings
from pipeline.storage import S3Store, slugify

log = structlog.get_logger()


# ---------------------------------------------------------------------------
# Source URL resolution
# ---------------------------------------------------------------------------


async def _resolve_urls(source: dict[str, Any], clients: dict) -> list[tuple[str, str, dict]]:
    """Return [(url, kind_hint, source_metadata), ...] for a source entry."""
    kind = source["kind"]

    if kind in ("pdf_direct", "html_scrape"):
        return [(source["url"], kind.replace("_scrape", "").replace("_direct", ""), {"name": source["name"]})]

    if kind == "ecfr_part":
        d = date.today().isoformat()
        title = source["title"]
        part = source["part"]
        xml_url = f"https://www.ecfr.gov/api/versioner/v1/full/{d}/title-{title}.xml?part={part}"
        urls = [(xml_url, "xml", {"name": source["name"]})]
        if source.get("govinfo_pdf"):
            urls.append((source["govinfo_pdf"], "pdf", {"name": source["name"] + " (PDF)"}))
        return urls

    if kind == "federal_register":
        fr: FederalRegisterClient = clients["fr"]
        results = await fr.search_documents(
            agencies=[source["agency_slug"]],
            keyword=source.get("keyword_filter"),
            publication_date_gte=source.get("since_date"),
            per_page=25,
        )
        out: list[tuple[str, str, dict]] = []
        for d in results:
            doc_num = d.get("document_number", "unknown")
            title = d.get("title", "Federal Register notice")
            if d.get("raw_text_url"):
                out.append((d["raw_text_url"], "text", {"name": f"FR {doc_num}: {title}"}))
            elif d.get("pdf_url"):
                out.append((d["pdf_url"], "pdf", {"name": f"FR {doc_num}: {title}"}))
        return out

    if kind == "openstates":
        os_client: OpenStatesClient = clients["openstates"]
        bills_resp = await os_client.search_bills(
            jurisdiction=source["jurisdiction"],
            query=source["query"],
            per_page=10,
        )
        out = []
        for b in bills_resp.get("results", []):
            text_url = await os_client.get_bill_text_url(b)
            if text_url:
                kind_hint = "pdf" if text_url.lower().endswith(".pdf") else "html"
                bill_id = b.get("identifier", "unknown")
                out.append((text_url, kind_hint, {"name": f"{bill_id}: {b.get('title', '')[:80]}"}))
        return out

    if kind == "legiscan":
        ls: LegiScanClient = clients["legiscan"]
        if not ls:
            return []
        results = await ls.search(state=source["state"], query=source["query"])
        out = []
        for hit in results[:10]:
            bill_id = hit.get("bill_id")
            bill_number = hit.get("bill_number", "?")
            if not bill_id:
                continue
            bill = await ls.get_bill(int(bill_id))
            texts = bill.get("texts", [])
            if not texts:
                continue
            latest = texts[0]  # LegiScan returns texts newest-first
            doc_id = latest.get("doc_id")
            # We use a synthetic URL — the doc_id encoded — because LegiScan
            # returns text via API, not URL. The fetcher hits the API.
            synthetic_url = f"legiscan://doc/{doc_id}"
            out.append((synthetic_url, "legiscan_doc", {
                "name": f"{bill_number}: {hit.get('title', '')[:80]}",
                "doc_id": doc_id,
                "bill_id": bill_id,
            }))
        return out

    if kind == "courtlistener":
        # Courtlistener requires its own fetch logic; placeholder for now.
        log.info("courtlistener.skipped", note="See pipeline/courtlistener_client.py (not yet shipped)")
        return []

    if kind == "westlaw":
        s = get_settings()
        if not s.westlaw_api_key:
            log.info("westlaw.skipped", reason="WESTLAW_API_KEY not set")
            return []
        # Westlaw integration stub: requires paid contract + endpoint setup
        log.info("westlaw.skipped", note="Implement when contract is active")
        return []

    raise ValueError(f"Unknown source kind: {kind}")


# ---------------------------------------------------------------------------
# Per-URL pipeline
# ---------------------------------------------------------------------------


async def _process_one_url(
    *,
    url: str,
    kind_hint: str,
    source_meta: dict,
    jurisdiction: str,
    source_kind: str,
    fetcher: Fetcher,
    legiscan: LegiScanClient | None,
    s3: S3Store,
    db: Database,
) -> None:
    s = get_settings()
    start = time.monotonic()

    # ---- Fetch ----
    if kind_hint == "legiscan_doc":
        # Special path: text comes from LegiScan API, not HTTP GET.
        assert legiscan is not None
        doc_id = source_meta["doc_id"]
        raw_bytes, mime = await legiscan.get_bill_text(int(doc_id))
        actual_kind = "pdf" if "pdf" in mime else "html" if "html" in mime else "text"
        text, extract_meta = extract(raw_bytes, actual_kind, url=url)
        pdf_bytes = raw_bytes if actual_kind == "pdf" else None
        html_bytes = raw_bytes if actual_kind == "html" else None
    else:
        try:
            fetch_res = await fetcher.fetch(url)
        except Exception as e:  # noqa: BLE001
            log.warning("scraper.fetch_failed", url=url, error=str(e))
            db.log_event(
                event_type="error",
                jurisdiction_code=jurisdiction,
                source_url=url,
                payload={"phase": "fetch", "error": str(e)},
            )
            return

        actual_kind = fetch_res.kind if fetch_res.kind != "unknown" else kind_hint
        try:
            text, extract_meta = extract(fetch_res.content, actual_kind, url=url)
        except Exception as e:  # noqa: BLE001
            log.warning("scraper.extract_failed", url=url, error=str(e))
            return
        pdf_bytes = fetch_res.content if actual_kind == "pdf" else None
        html_bytes = fetch_res.content if actual_kind == "html" else None

    if not text.strip():
        log.warning("scraper.empty_text", url=url)
        return

    if extract_meta.get("likely_scanned"):
        log.warning("scraper.likely_scanned_pdf", url=url)
        db.log_event(
            event_type="error",
            jurisdiction_code=jurisdiction,
            source_url=url,
            payload={"phase": "extract", "error": "likely_scanned_pdf"},
        )
        return

    # ---- Hash + compare ----
    new_hash = hash_content(text)
    current = db.get_current_raw(jurisdiction, url)
    if current and current["content_hash"] == new_hash:
        log.info("scraper.unchanged", url=url, version=current["version"])
        return

    if s.dry_run:
        log.info("scraper.dry_run_would_archive", url=url, hash=new_hash[:12], chars=len(text))
        return

    # ---- Determine next version + upload to S3 ----
    next_version = (current["version"] + 1) if current else 1
    source_slug = slugify(source_meta["name"])

    artifact = s3.put_raw(
        jurisdiction_code=jurisdiction,
        source_slug=source_slug,
        version=next_version,
        text=text,
        pdf_bytes=pdf_bytes,
        html_bytes=html_bytes,
        metadata={
            "source_url": url,
            "content_hash": new_hash,
            "extract_meta": extract_meta,
            "source_kind": source_kind,
            "source_name": source_meta["name"],
        },
    )

    # ---- Record in raw_documents (DB trigger invalidates cached simplifications) ----
    row = db.insert_raw_version(
        jurisdiction_code=jurisdiction,
        source_name=source_meta["name"],
        source_url=url,
        source_kind=source_kind,
        content_hash=new_hash,
        s3_raw_text_key=artifact.text_key,
        s3_raw_pdf_key=artifact.pdf_key,
        char_count=len(text),
        page_count=extract_meta.get("page_count"),
    )

    duration_ms = int((time.monotonic() - start) * 1000)
    db.log_event(
        event_type="fetch",
        jurisdiction_code=jurisdiction,
        source_url=url,
        raw_document_id=row["id"],
        payload={"version": next_version, "char_count": len(text), "source_kind": source_kind},
        duration_ms=duration_ms,
    )
    log.info(
        "scraper.archived",
        jurisdiction=jurisdiction,
        source_url=url,
        version=next_version,
        raw_id=row["id"],
    )


async def process_source(source: dict[str, Any], clients: dict) -> None:
    jurisdiction = source["jurisdiction_code"]
    log.info("source.start", jurisdiction=jurisdiction, name=source["name"])

    urls = await _resolve_urls(source, clients)
    if not urls:
        log.info("source.no_urls", source=source["name"])
        return

    for url, kind_hint, meta in urls:
        try:
            await _process_one_url(
                url=url,
                kind_hint=kind_hint,
                source_meta=meta,
                jurisdiction=jurisdiction,
                source_kind=source["kind"],
                fetcher=clients["fetcher"],
                legiscan=clients.get("legiscan"),
                s3=clients["s3"],
                db=clients["db"],
            )
        except Exception as e:  # noqa: BLE001
            log.exception(
                "source.url_failed",
                jurisdiction=jurisdiction,
                source=source["name"],
                url=url,
                error=str(e),
            )

    log.info("source.done", jurisdiction=jurisdiction, name=source["name"])


# ---------------------------------------------------------------------------
# Public entrypoints
# ---------------------------------------------------------------------------


def load_sources(yaml_path: Path | None = None) -> list[dict[str, Any]]:
    s = get_settings()
    path = yaml_path or s.sources_yaml_path
    with path.open() as f:
        data = yaml.safe_load(f)
    return list(data.get("federal", [])) + list(data.get("states", []))


async def run_scraper(
    *,
    only_jurisdictions: list[str] | None = None,
    only_frequencies: list[str] | None = None,
) -> None:
    sources = load_sources()
    if only_jurisdictions:
        sources = [s for s in sources if s["jurisdiction_code"] in only_jurisdictions]
    if only_frequencies:
        sources = [s for s in sources if s.get("poll_frequency") in only_frequencies]
    log.info("scraper.start", source_count=len(sources))

    fetcher = Fetcher()
    s3 = S3Store()
    db = Database()
    settings = get_settings()
    legiscan = LegiScanClient() if settings.legiscan_api_key and any(s["kind"] == "legiscan" for s in sources) else None
    openstates = OpenStatesClient() if settings.openstates_api_key and any(s["kind"] == "openstates" for s in sources) else None
    fr = FederalRegisterClient(fetcher)
    ecfr = EcfrClient(fetcher)

    clients = {
        "fetcher": fetcher,
        "s3": s3,
        "db": db,
        "legiscan": legiscan,
        "openstates": openstates,
        "fr": fr,
        "ecfr": ecfr,
    }

    try:
        for src in sources:
            await process_source(src, clients)
    finally:
        await fetcher.close()
        if legiscan:
            await legiscan.close()
        if openstates:
            await openstates.close()

    log.info("scraper.done")


if __name__ == "__main__":
    asyncio.run(run_scraper())
