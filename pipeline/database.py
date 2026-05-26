"""Supabase client targeting the v2 schema (raw_documents + simplified_documents).

Writes happen via supabase-py using the service-role key, which bypasses RLS.
Never expose this key client-side.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import structlog
from supabase import Client, create_client

from pipeline.chunker import Chunk
from pipeline.settings import get_settings

log = structlog.get_logger()


class Database:
    def __init__(self) -> None:
        s = get_settings()
        self._db: Client = create_client(s.supabase_url, s.supabase_service_role_key)

    # -------- Jurisdiction lookup --------

    def get_jurisdiction_id(self, code: str) -> str:
        res = self._db.table("jurisdictions").select("id").eq("code", code).limit(1).execute()
        if not res.data:
            raise KeyError(f"Jurisdiction {code} not found. Seed it first.")
        return res.data[0]["id"]

    # -------- Tier 1: raw_documents --------

    def get_current_raw(self, jurisdiction_code: str, source_url: str) -> dict[str, Any] | None:
        """Return the current raw_documents row for this jurisdiction+source, if any."""
        jid = self.get_jurisdiction_id(jurisdiction_code)
        res = (
            self._db.table("raw_documents")
            .select("*")
            .eq("jurisdiction_id", jid)
            .eq("source_url", source_url)
            .eq("is_current", True)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def get_raw_by_id(self, raw_id: str) -> dict[str, Any] | None:
        res = self._db.table("raw_documents").select("*").eq("id", raw_id).limit(1).execute()
        return res.data[0] if res.data else None

    def insert_raw_version(
        self,
        *,
        jurisdiction_code: str,
        source_name: str,
        source_url: str,
        source_kind: str,
        content_hash: str,
        s3_raw_text_key: str,
        s3_raw_pdf_key: str | None,
        char_count: int,
        page_count: int | None,
    ) -> dict[str, Any]:
        """Insert a new version. The DB trigger marks previous versions
        is_current=false and supersedes their simplifications.
        """
        jid = self.get_jurisdiction_id(jurisdiction_code)

        # Determine next version + parent
        prev = self.get_current_raw(jurisdiction_code, source_url)
        next_version = (prev["version"] + 1) if prev else 1
        parent_id = prev["id"] if prev else None

        row = {
            "jurisdiction_id": jid,
            "source_name": source_name,
            "source_url": source_url,
            "source_kind": source_kind,
            "content_hash": content_hash,
            "version": next_version,
            "parent_document_id": parent_id,
            "s3_raw_text_key": s3_raw_text_key,
            "s3_raw_pdf_key": s3_raw_pdf_key,
            "char_count": char_count,
            "page_count": page_count,
            "is_current": True,
        }
        res = self._db.table("raw_documents").insert(row).execute()
        log.info(
            "db.raw.inserted",
            jurisdiction=jurisdiction_code,
            version=next_version,
            id=res.data[0]["id"],
        )
        return res.data[0]

    # -------- Tier 2: simplified_documents --------

    def get_current_simplified(self, raw_document_id: str) -> dict[str, Any] | None:
        res = (
            self._db.table("simplified_documents")
            .select("*")
            .eq("raw_document_id", raw_document_id)
            .eq("is_current", True)
            .order("version", desc=True)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def begin_simplification(self, raw_document_id: str, triggered_by: str) -> dict[str, Any]:
        """Create a row in 'generating' status to mark that simplification is in flight.

        Returns the new row. If a sibling is already 'generating' (concurrent
        request), the caller should bail and return that row instead.
        """
        # Bump version: 1 + max sibling version
        existing = (
            self._db.table("simplified_documents")
            .select("version")
            .eq("raw_document_id", raw_document_id)
            .order("version", desc=True)
            .limit(1)
            .execute()
        )
        next_version = (existing.data[0]["version"] + 1) if existing.data else 1

        s = get_settings()
        row = {
            "raw_document_id": raw_document_id,
            "version": next_version,
            "model_name": s.simplifier_model,
            "model_provider": s.simplifier_provider,
            "status": "generating",
            "triggered_by": triggered_by,
            "is_current": True,
            "s3_markdown_key": "",  # filled in once generation completes
        }
        res = self._db.table("simplified_documents").insert(row).execute()
        return res.data[0]

    def complete_simplification(
        self,
        *,
        simplified_document_id: str,
        s3_markdown_key: str,
        key_changes_from_previous: str | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        require_review: bool = True,
    ) -> dict[str, Any]:
        updates = {
            "s3_markdown_key": s3_markdown_key,
            "key_changes_from_previous": key_changes_from_previous,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "status": "pending_review" if require_review else "approved",
        }
        if not require_review:
            updates["approved_at"] = datetime.now(timezone.utc).isoformat()
        res = (
            self._db.table("simplified_documents")
            .update(updates)
            .eq("id", simplified_document_id)
            .execute()
        )
        return res.data[0]

    def fail_simplification(self, simplified_document_id: str, error: str) -> None:
        self._db.table("simplified_documents").update(
            {"status": "rejected", "reviewer_notes": f"Auto-rejected: {error}", "is_current": False}
        ).eq("id", simplified_document_id).execute()

    # -------- Vector chunks --------

    def write_chunks(
        self,
        *,
        simplified_document_id: str,
        chunks: list[Chunk],
        embeddings: list[list[float]],
    ) -> None:
        rows = [
            {
                "simplified_document_id": simplified_document_id,
                "chunk_text": c.text,
                "chunk_index": c.index,
                "heading_path": c.heading_path,
                "token_count": c.token_count,
                "embedding": emb,
            }
            for c, emb in zip(chunks, embeddings, strict=True)
        ]
        # Delete any existing chunks first (in case of regeneration)
        self._db.table("doc_chunks").delete().eq(
            "simplified_document_id", simplified_document_id
        ).execute()
        # Insert in batches of 50 to stay under request size limits
        for i in range(0, len(rows), 50):
            self._db.table("doc_chunks").insert(rows[i : i + 50]).execute()
        log.info("db.chunks.written", count=len(rows), brief_id=simplified_document_id)

    # -------- Event log --------

    def log_event(
        self,
        *,
        event_type: str,
        jurisdiction_code: str | None = None,
        source_url: str | None = None,
        raw_document_id: str | None = None,
        simplified_document_id: str | None = None,
        payload: dict | None = None,
        cost_usd: float | None = None,
        duration_ms: int | None = None,
    ) -> None:
        row = {
            "event_type": event_type,
            "jurisdiction_code": jurisdiction_code,
            "source_url": source_url,
            "raw_document_id": raw_document_id,
            "simplified_document_id": simplified_document_id,
            "payload": payload,
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
        }
        try:
            self._db.table("pipeline_events").insert(row).execute()
        except Exception as e:  # noqa: BLE001
            log.warning("event.log_failed", error=str(e))

    # -------- Convenience: state lookup for webstore + chatbot --------

    def get_current_state(self, jurisdiction_code: str, source_url: str) -> dict[str, Any] | None:
        """Return one row from current_document_state for a given (juris, url)."""
        res = (
            self._db.table("current_document_state")
            .select("*")
            .eq("jurisdiction_code", jurisdiction_code)
            .eq("source_url", source_url)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None
