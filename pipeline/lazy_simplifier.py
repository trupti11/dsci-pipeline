"""Lazy simplifier — on-demand Tier 2 generator.

CALLED FROM:
  - lambda_simplifier (via API Gateway / Supabase Edge Function webhook)
  - Local manual trigger via jobs/manual_simplify.py

NOT CALLED FROM:
  - The scheduled scraper (orchestrator.py). The scraper writes Tier 1
    only and never runs an LLM.

Flow for a request {raw_document_id, triggered_by}:

  1. Look up raw_documents row.
  2. Check for an existing current simplified_documents row:
       - 'approved' or 'pending_review' + is_current=true  -> return cached
       - 'generating' + is_current=true                    -> race condition;
         return that row's id so caller can poll
       - none / 'superseded' / 'rejected'                  -> proceed to generate
  3. Insert a 'generating' row in simplified_documents to claim the slot.
  4. Pull raw text from S3 (raw bucket).
  5. If there is a previous approved version of THIS source, fetch its
     markdown for diffing (gives the model context for the change summary).
  6. Call simplifier.simplify() (Claude/OpenAI).
  7. Write markdown to S3 (simplified bucket).
  8. Chunk + embed.
  9. Update simplified_documents row to status='pending_review' with the
     S3 key, costs, key_changes summary.
 10. Write doc_chunks rows.
 11. Log pipeline_events entry with cost + duration.
 12. Return the final row.

If anything fails after step 3, mark the simplified_documents row as
'rejected' with the error in reviewer_notes so an admin can investigate
and so a future call doesn't keep trying the same broken source.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import structlog

from pipeline.change_detector import unified_diff
from pipeline.chunker import chunk_brief
from pipeline.database import Database
from pipeline.embedder import embed_chunks
from pipeline.settings import get_settings
from pipeline.simplifier import simplify
from pipeline.storage import S3Store, slugify

log = structlog.get_logger()


@dataclass
class LazyResult:
    simplified_document_id: str
    s3_markdown_key: str
    status: str
    raw_version: int
    simplified_version: int
    from_cache: bool
    cost_usd: float | None
    duration_ms: int | None


async def simplify_on_demand(
    *,
    raw_document_id: str,
    triggered_by: str = "chatbot_query",
    force_regenerate: bool = False,
) -> LazyResult:
    """Generate (or return cached) simplified brief for a raw document.

    Args:
        raw_document_id: UUID of raw_documents row.
        triggered_by: one of chatbot_query | webstore_download | manual_trigger.
        force_regenerate: if True, ignore cache and run simplifier again.
                          Use this carefully — costs money every time.
    """
    start = time.monotonic()
    db = Database()
    s3 = S3Store()
    settings = get_settings()

    # --- Step 1: lookup raw doc ---
    raw = db.get_raw_by_id(raw_document_id)
    if not raw:
        raise ValueError(f"raw_document_id {raw_document_id} not found")
    if not raw.get("is_current"):
        log.warning(
            "lazy.raw_not_current",
            raw_id=raw_document_id,
            note="Simplifying a stale raw doc — caller should usually fetch the current one",
        )

    # --- Step 2: cache check ---
    if not force_regenerate:
        existing = db.get_current_simplified(raw_document_id)
        if existing:
            status = existing["status"]
            if status in ("approved", "pending_review"):
                duration_ms = int((time.monotonic() - start) * 1000)
                log.info(
                    "lazy.cache_hit",
                    raw_id=raw_document_id,
                    simplified_id=existing["id"],
                    status=status,
                )
                return LazyResult(
                    simplified_document_id=existing["id"],
                    s3_markdown_key=existing["s3_markdown_key"],
                    status=status,
                    raw_version=raw["version"],
                    simplified_version=existing["version"],
                    from_cache=True,
                    cost_usd=existing.get("cost_usd"),
                    duration_ms=duration_ms,
                )
            if status == "generating":
                # Concurrent request in flight. Return its id so the caller
                # can poll. (We could also wait here, but for Lambda we
                # prefer fast return + client-side polling.)
                duration_ms = int((time.monotonic() - start) * 1000)
                log.info("lazy.concurrent_generation", existing_id=existing["id"])
                return LazyResult(
                    simplified_document_id=existing["id"],
                    s3_markdown_key="",
                    status="generating",
                    raw_version=raw["version"],
                    simplified_version=existing["version"],
                    from_cache=False,
                    cost_usd=None,
                    duration_ms=duration_ms,
                )

    # --- Step 3: claim a 'generating' slot ---
    pending = db.begin_simplification(raw_document_id, triggered_by=triggered_by)
    simplified_id = pending["id"]
    simplified_version = pending["version"]
    log.info(
        "lazy.begin",
        raw_id=raw_document_id,
        simplified_id=simplified_id,
        version=simplified_version,
    )

    try:
        # --- Step 4: load raw text from S3 ---
        raw_text = s3.get_raw_text(raw["s3_raw_text_key"])

        # --- Step 5: pull previous approved markdown for diffing ---
        previous_diff: str | None = None
        if raw.get("parent_document_id"):
            # Find the most recent approved simplification of the parent raw doc
            parent_simplified = (
                db._db.table("simplified_documents")  # type: ignore[attr-defined]
                .select("*")
                .eq("raw_document_id", raw["parent_document_id"])
                .eq("status", "approved")
                .order("version", desc=True)
                .limit(1)
                .execute()
            )
            if parent_simplified.data:
                prev_md_key = parent_simplified.data[0]["s3_markdown_key"]
                try:
                    prev_md = s3.get_simplified_markdown(prev_md_key)
                    # Diff against previous markdown (close proxy for the
                    # semantic content of the previous source)
                    previous_diff = unified_diff(prev_md, raw_text)
                except Exception as e:  # noqa: BLE001
                    log.warning("lazy.prev_markdown_unreadable", error=str(e))

        # --- Step 6: simplify ---
        result = await simplify(
            source_text=raw_text,
            jurisdiction_name=raw["source_name"],  # could enrich with juris code
            source_title=raw["source_name"],
            previous_diff=previous_diff,
        )

        # --- Step 7: upload markdown to S3 ---
        source_slug = slugify(raw["source_name"])
        # Derive jurisdiction_code from the raw row's join — for now look it up
        juris_resp = (
            db._db.table("jurisdictions")  # type: ignore[attr-defined]
            .select("code")
            .eq("id", raw["jurisdiction_id"])
            .limit(1)
            .execute()
        )
        jurisdiction_code = juris_resp.data[0]["code"] if juris_resp.data else "UNKNOWN"

        s3_artifact = s3.put_simplified(
            jurisdiction_code=jurisdiction_code,
            source_slug=source_slug,
            simplified_version=simplified_version,
            raw_version=raw["version"],
            markdown=result.plain_language_markdown,
            metadata={
                "model": result.model,
                "provider": result.provider,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cost_usd": result.cost_usd,
                "key_changes_from_previous": result.key_changes_from_previous,
                "triggered_by": triggered_by,
                "raw_document_id": raw_document_id,
            },
        )

        # --- Step 8: chunk + embed ---
        chunks = chunk_brief(result.plain_language_markdown)
        log.info("lazy.chunked", chunk_count=len(chunks), brief_id=simplified_id)
        embeddings = await embed_chunks(chunks) if chunks else []

        # --- Step 9: update simplified_documents row ---
        completed = db.complete_simplification(
            simplified_document_id=simplified_id,
            s3_markdown_key=s3_artifact.markdown_key,
            key_changes_from_previous=result.key_changes_from_previous,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            require_review=True,
        )

        # --- Step 10: write doc_chunks ---
        if chunks:
            db.write_chunks(
                simplified_document_id=simplified_id,
                chunks=chunks,
                embeddings=embeddings,
            )

        duration_ms = int((time.monotonic() - start) * 1000)

        # --- Step 11: event log ---
        db.log_event(
            event_type="simplify",
            jurisdiction_code=jurisdiction_code,
            source_url=raw["source_url"],
            raw_document_id=raw_document_id,
            simplified_document_id=simplified_id,
            payload={
                "version": simplified_version,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "model": result.model,
                "triggered_by": triggered_by,
                "chunks": len(chunks),
            },
            cost_usd=result.cost_usd,
            duration_ms=duration_ms,
        )

        log.info(
            "lazy.complete",
            simplified_id=simplified_id,
            version=simplified_version,
            cost_usd=result.cost_usd,
            duration_ms=duration_ms,
        )

        return LazyResult(
            simplified_document_id=simplified_id,
            s3_markdown_key=s3_artifact.markdown_key,
            status=completed["status"],
            raw_version=raw["version"],
            simplified_version=simplified_version,
            from_cache=False,
            cost_usd=result.cost_usd,
            duration_ms=duration_ms,
        )

    except Exception as e:  # noqa: BLE001
        log.exception("lazy.failed", simplified_id=simplified_id, error=str(e))
        db.fail_simplification(simplified_id, error=str(e))
        db.log_event(
            event_type="error",
            raw_document_id=raw_document_id,
            simplified_document_id=simplified_id,
            payload={"phase": "simplify", "error": str(e)},
        )
        raise


def sync_simplify_on_demand(**kwargs) -> LazyResult:
    """Sync wrapper for environments without an event loop (e.g. simple scripts)."""
    return asyncio.run(simplify_on_demand(**kwargs))
