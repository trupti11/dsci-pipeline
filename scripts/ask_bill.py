"""
Ask Bill — RAG over DSCI Marketplace Guides
============================================

Three-part system:
  1. INGEST: Extract text from each PDF, chunk it, generate embeddings, 
     store in Supabase pgvector
  2. SEARCH: Given a user question, find top-K relevant chunks via vector 
     similarity, optionally filter by jurisdiction
  3. ANSWER: Send the question + retrieved chunks to Claude with a strict
     prompt that REQUIRES it to quote directly from the chunks (no 
     hallucination, every answer cites a specific guide and page)

Why each piece matters
----------------------
- Chunking by section (not arbitrary token windows) preserves meaning. 
  We use the PDF's natural section boundaries (headings) and fall back to
  paragraph boundaries.
- Embeddings via OpenAI text-embedding-3-small ($0.02/1M tokens, cheapest 
  high-quality option). For 51 guides × ~30 pages × 500 tokens/chunk, 
  ingestion costs about $0.50 one-time.
- Storage in pgvector means no extra infrastructure — uses your existing 
  Supabase.
- Answer generation via Claude Sonnet 4 with a strict prompt that demands 
  quotation, so customers get verbatim text from DSCI's content (not 
  paraphrases that could be wrong).

Setup (one-time)
----------------

Run this in Supabase SQL Editor first:

    CREATE EXTENSION IF NOT EXISTS vector;
    
    -- Then run create_ask_bill_schema() below
    -- or paste the SQL from MIGRATION_SQL constant at the bottom of this file

Usage
-----

Ingest:
    python ask_bill.py ingest \\
        --pdfs ./marketplace_pdfs/*.pdf \\
        --supabase-url $SUPABASE_URL \\
        --supabase-key $SUPABASE_SERVICE_KEY \\
        --openai-key $OPENAI_API_KEY

Search (CLI test):
    python ask_bill.py search \\
        --question "Can I drug test employees randomly in California?" \\
        --jurisdiction CA

Answer (the full RAG flow):
    python ask_bill.py answer \\
        --question "Can I drug test employees randomly in California?" \\
        --user-tier professional \\
        --user-id <user_uuid>

Dependencies
------------
    pip install openai anthropic supabase pypdf python-slugify tiktoken
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-5s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("askbill")


# ============================================================================
# Config
# ============================================================================

EMBEDDING_MODEL = "text-embedding-3-small"   # $0.02/1M tokens, 1536-dim vectors
EMBEDDING_DIM = 1536
CHUNK_TOKEN_TARGET = 400   # smaller = more precise, bigger = more context
CHUNK_OVERLAP_TOKENS = 50
TOP_K = 5                   # retrieve top-5 chunks per question
ANSWER_MODEL = "claude-sonnet-4-20250514"


# ============================================================================
# PDF text extraction
# ============================================================================

def extract_pdf_text_by_page(pdf_path: Path) -> list[dict]:
    """
    Returns list of {page_number, text} for each page.
    """
    from pypdf import PdfReader
    
    reader = PdfReader(str(pdf_path))
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as e:
            log.warning(f"text extraction failed on page {i} of {pdf_path.name}: {e}")
            text = ""
        pages.append({"page_number": i, "text": text.strip()})
    return pages


# ============================================================================
# Chunking
# ============================================================================

def chunk_text(text: str, target_tokens: int = CHUNK_TOKEN_TARGET,
                overlap_tokens: int = CHUNK_OVERLAP_TOKENS) -> list[str]:
    """
    Split text into chunks of ~target_tokens, respecting paragraph boundaries.
    Uses tiktoken for accurate token counting.
    """
    try:
        import tiktoken
    except ImportError:
        log.warning("tiktoken not installed; using word-based chunking")
        return _chunk_by_words(text, target_tokens, overlap_tokens)
    
    enc = tiktoken.get_encoding("cl100k_base")
    
    # Split by paragraphs first
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    
    chunks = []
    current_chunk = []
    current_tokens = 0
    
    for para in paragraphs:
        para_tokens = len(enc.encode(para))
        
        # Skip empty/tiny paragraphs
        if para_tokens < 5:
            continue
        
        if current_tokens + para_tokens > target_tokens and current_chunk:
            # Emit current chunk
            chunks.append("\n\n".join(current_chunk))
            
            # Start new chunk with overlap (last N tokens of previous)
            if overlap_tokens > 0 and current_chunk:
                last_para = current_chunk[-1]
                last_tokens = len(enc.encode(last_para))
                if last_tokens <= overlap_tokens * 2:
                    current_chunk = [last_para]
                    current_tokens = last_tokens
                else:
                    current_chunk = []
                    current_tokens = 0
            else:
                current_chunk = []
                current_tokens = 0
        
        current_chunk.append(para)
        current_tokens += para_tokens
    
    if current_chunk:
        chunks.append("\n\n".join(current_chunk))
    
    return chunks


def _chunk_by_words(text: str, target_words: int = 300,
                     overlap_words: int = 40) -> list[str]:
    """Fallback chunker if tiktoken isn't available."""
    words = text.split()
    chunks = []
    i = 0
    while i < len(words):
        chunk = " ".join(words[i:i + target_words])
        chunks.append(chunk)
        i += target_words - overlap_words
    return chunks


# ============================================================================
# Embeddings via OpenAI
# ============================================================================

def get_embeddings(texts: list[str], api_key: str,
                    batch_size: int = 100) -> list[list[float]]:
    """Batch-fetch embeddings from OpenAI."""
    from openai import OpenAI
    client = OpenAI(api_key=api_key)
    
    all_embeddings = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        # Clean texts (OpenAI rejects empty strings)
        clean_batch = [t if t.strip() else " " for t in batch]
        
        response = client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=clean_batch,
        )
        all_embeddings.extend([e.embedding for e in response.data])
        log.info(f"  embedded {min(i + batch_size, len(texts))}/{len(texts)}")
    
    return all_embeddings


# ============================================================================
# Schema migration for Ask Bill
# ============================================================================

MIGRATION_SQL = """
-- Run this in Supabase SQL Editor before ingest.
-- Idempotent - safe to re-run.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS document_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    
    -- Source identification
    marketplace_document_id UUID REFERENCES marketplace_documents(id) ON DELETE CASCADE,
    document_title TEXT NOT NULL,
    jurisdiction_code TEXT,
    document_version INTEGER NOT NULL DEFAULT 1,
    
    -- Location within document
    page_number INTEGER,
    chunk_index INTEGER NOT NULL,   -- 0-based order within the document
    
    -- Content
    chunk_text TEXT NOT NULL,
    chunk_tokens INTEGER,
    
    -- Vector embedding (1536-dim for text-embedding-3-small)
    embedding vector(1536),
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc 
    ON document_chunks (marketplace_document_id);
CREATE INDEX IF NOT EXISTS idx_chunks_jurisdiction 
    ON document_chunks (jurisdiction_code);

-- Vector similarity index (cosine distance)
CREATE INDEX IF NOT EXISTS idx_chunks_embedding 
    ON document_chunks USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);


-- Ask Bill conversation history (for context across turns)
CREATE TABLE IF NOT EXISTS ask_bill_conversations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES auth.users(id) ON DELETE CASCADE,
    
    -- The question
    question TEXT NOT NULL,
    
    -- Optional filters
    jurisdiction_filter TEXT,
    
    -- The answer + citations
    answer TEXT NOT NULL,
    cited_chunk_ids UUID[],
    cited_documents JSONB,           -- [{doc_id, title, page_numbers}]
    
    -- Metadata
    model_used TEXT,
    retrieval_count INTEGER,
    response_tokens INTEGER,
    response_time_ms INTEGER,
    
    -- Feedback (filled in by user later)
    user_rating SMALLINT CHECK (user_rating BETWEEN 1 AND 5),
    user_feedback TEXT,
    
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ask_user 
    ON ask_bill_conversations (user_id, created_at DESC);


-- RLS policies
ALTER TABLE document_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE ask_bill_conversations ENABLE ROW LEVEL SECURITY;

-- Service role does everything; users can read chunks but only their own conversations
DROP POLICY IF EXISTS chunks_service_all ON document_chunks;
CREATE POLICY chunks_service_all ON document_chunks
    USING (auth.role() = 'service_role') WITH CHECK (auth.role() = 'service_role');

DROP POLICY IF EXISTS chunks_authenticated_read ON document_chunks;
CREATE POLICY chunks_authenticated_read ON document_chunks
    FOR SELECT USING (auth.uid() IS NOT NULL);

DROP POLICY IF EXISTS conversations_own ON ask_bill_conversations;
CREATE POLICY conversations_own ON ask_bill_conversations
    USING (user_id = auth.uid()) WITH CHECK (user_id = auth.uid());

DROP POLICY IF EXISTS conversations_service ON ask_bill_conversations;
CREATE POLICY conversations_service ON ask_bill_conversations
    USING (auth.role() = 'service_role') WITH CHECK (auth.role() = 'service_role');


-- Vector search RPC function (called by Ask Bill Lambda)
CREATE OR REPLACE FUNCTION search_document_chunks(
    query_embedding vector(1536),
    match_count INT DEFAULT 5,
    jurisdiction_filter TEXT DEFAULT NULL
)
RETURNS TABLE (
    chunk_id UUID,
    document_id UUID,
    document_title TEXT,
    jurisdiction_code TEXT,
    page_number INTEGER,
    chunk_text TEXT,
    similarity FLOAT
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        dc.id AS chunk_id,
        dc.marketplace_document_id AS document_id,
        dc.document_title,
        dc.jurisdiction_code,
        dc.page_number,
        dc.chunk_text,
        1 - (dc.embedding <=> query_embedding) AS similarity
    FROM document_chunks dc
    WHERE 
        (jurisdiction_filter IS NULL OR dc.jurisdiction_code = jurisdiction_filter)
        AND dc.embedding IS NOT NULL
    ORDER BY dc.embedding <=> query_embedding
    LIMIT match_count;
END;
$$ LANGUAGE plpgsql STABLE;

GRANT EXECUTE ON FUNCTION search_document_chunks(vector, INT, TEXT) TO authenticated;
"""


# ============================================================================
# Ingest pipeline
# ============================================================================

def ingest_pdf(
    pdf_path: Path,
    marketplace_document_id: str,
    document_title: str,
    jurisdiction_code: str,
    document_version: int,
    supabase_client,
    openai_api_key: str,
) -> int:
    """
    Extract, chunk, embed, store. Returns number of chunks created.
    """
    log.info(f"ingesting {pdf_path.name} ({document_title})")
    
    # Extract text page-by-page
    pages = extract_pdf_text_by_page(pdf_path)
    
    # Build chunks with page tracking
    all_chunks = []
    for page in pages:
        if not page["text"].strip():
            continue
        page_chunks = chunk_text(page["text"])
        for chunk in page_chunks:
            if len(chunk.strip()) < 50:    # skip tiny chunks
                continue
            all_chunks.append({
                "page_number": page["page_number"],
                "text": chunk,
            })
    
    if not all_chunks:
        log.warning(f"no chunks extracted from {pdf_path.name}")
        return 0
    
    log.info(f"  extracted {len(all_chunks)} chunks across {len(pages)} pages")
    
    # Generate embeddings
    embeddings = get_embeddings(
        [c["text"] for c in all_chunks],
        api_key=openai_api_key,
    )
    
    # Delete existing chunks for this document version (so re-ingest is idempotent)
    supabase_client.table("document_chunks") \
        .delete() \
        .eq("marketplace_document_id", marketplace_document_id) \
        .eq("document_version", document_version) \
        .execute()
    
    # Insert in batches
    BATCH = 50
    rows_to_insert = []
    for i, (chunk, emb) in enumerate(zip(all_chunks, embeddings)):
        rows_to_insert.append({
            "marketplace_document_id": marketplace_document_id,
            "document_title": document_title,
            "jurisdiction_code": jurisdiction_code,
            "document_version": document_version,
            "page_number": chunk["page_number"],
            "chunk_index": i,
            "chunk_text": chunk["text"],
            "chunk_tokens": len(chunk["text"].split()),    # rough estimate
            "embedding": emb,
        })
    
    inserted = 0
    for i in range(0, len(rows_to_insert), BATCH):
        batch = rows_to_insert[i:i + BATCH]
        supabase_client.table("document_chunks").insert(batch).execute()
        inserted += len(batch)
        log.info(f"  inserted {inserted}/{len(rows_to_insert)}")
    
    log.info(f"  done: {inserted} chunks stored")
    return inserted


# ============================================================================
# Search (used by the Ask Bill Lambda/endpoint)
# ============================================================================

def search_chunks(
    question: str,
    supabase_client,
    openai_api_key: str,
    jurisdiction_filter: Optional[str] = None,
    top_k: int = TOP_K,
) -> list[dict]:
    """
    Embed the question, retrieve top-K most similar chunks.
    """
    # Embed the question
    question_embedding = get_embeddings([question], api_key=openai_api_key)[0]
    
    # Vector search via RPC
    result = supabase_client.rpc("search_document_chunks", {
        "query_embedding": question_embedding,
        "match_count": top_k,
        "jurisdiction_filter": jurisdiction_filter,
    }).execute()
    
    return result.data or []


# ============================================================================
# Answer generation via Claude
# ============================================================================

ANSWER_SYSTEM_PROMPT = """You are Bill, a senior compliance expert at the Drug & Health Screening Compliance Institute (DSCI). You answer HR professionals' questions about workplace drug and alcohol testing law.

Your single most important rule: You ONLY answer using the provided source chunks from DSCI's compliance guides. You quote directly from them. You never paraphrase or invent information.

Your answer format:

1. Lead with the direct answer in 1-2 sentences.
2. Provide a DIRECT QUOTE from the most relevant source, formatted as:
   > "<exact text from chunk>"
   — {Document Title}, page {page_number}
3. If the question involves multiple jurisdictions, quote from each one.
4. If the chunks do not contain enough information to answer, say so clearly: "I cannot answer this from DSCI's current compliance guides. Please consult with DSCI's compliance experts directly."
5. Never speculate, never paraphrase law, never offer general legal advice. If a quote is needed, USE THE QUOTE.

Tone: Direct, professional, confident when the source supports the claim. Honest when it doesn't."""


def generate_answer(
    question: str,
    chunks: list[dict],
    anthropic_api_key: str,
) -> dict:
    """
    Given the question + retrieved chunks, generate Bill's quoted answer.
    """
    from anthropic import Anthropic
    
    if not chunks:
        return {
            "answer": "I couldn't find anything in DSCI's compliance guides that addresses this question. Please consult DSCI's compliance experts directly.",
            "cited_chunks": [],
            "model": ANSWER_MODEL,
        }
    
    # Build source context
    sources_text = ""
    for i, chunk in enumerate(chunks, 1):
        sources_text += f"\n[SOURCE {i}]\n"
        sources_text += f"Document: {chunk['document_title']}\n"
        sources_text += f"Page: {chunk['page_number']}\n"
        sources_text += f"Jurisdiction: {chunk.get('jurisdiction_code', 'N/A')}\n"
        sources_text += f"Text:\n{chunk['chunk_text']}\n"
        sources_text += f"[END SOURCE {i}]\n"
    
    user_message = f"""Question from HR professional:
{question}

Source material from DSCI's compliance guides:
{sources_text}

Answer the question following the rules. Quote directly from the sources."""
    
    client = Anthropic(api_key=anthropic_api_key)
    response = client.messages.create(
        model=ANSWER_MODEL,
        max_tokens=1024,
        system=ANSWER_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )
    
    return {
        "answer": response.content[0].text,
        "cited_chunks": [c["chunk_id"] for c in chunks],
        "model": ANSWER_MODEL,
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
    }


# ============================================================================
# Full RAG: answer endpoint (what your Lambda calls)
# ============================================================================

def answer_question(
    question: str,
    user_id: Optional[str],
    supabase_client,
    openai_api_key: str,
    anthropic_api_key: str,
    jurisdiction_filter: Optional[str] = None,
    log_to_db: bool = True,
) -> dict:
    """
    Full RAG flow: embed question → retrieve chunks → generate answer.
    Returns the answer plus citation metadata + logs to conversation history.
    """
    started = time.time()
    
    # Retrieve
    chunks = search_chunks(
        question, supabase_client, openai_api_key,
        jurisdiction_filter=jurisdiction_filter,
    )
    
    # Generate
    result = generate_answer(question, chunks, anthropic_api_key)
    duration_ms = int((time.time() - started) * 1000)
    
    # Build cited_documents summary
    cited_docs = {}
    for chunk in chunks:
        key = chunk["document_id"]
        if key not in cited_docs:
            cited_docs[key] = {
                "document_id": key,
                "title": chunk["document_title"],
                "jurisdiction": chunk.get("jurisdiction_code"),
                "page_numbers": [],
            }
        if chunk["page_number"] not in cited_docs[key]["page_numbers"]:
            cited_docs[key]["page_numbers"].append(chunk["page_number"])
    
    response = {
        "answer": result["answer"],
        "cited_documents": list(cited_docs.values()),
        "model": result["model"],
        "response_time_ms": duration_ms,
        "retrieval_count": len(chunks),
    }
    
    # Log to conversation history
    if log_to_db and user_id:
        try:
            supabase_client.table("ask_bill_conversations").insert({
                "user_id": user_id,
                "question": question,
                "jurisdiction_filter": jurisdiction_filter,
                "answer": result["answer"],
                "cited_chunk_ids": result["cited_chunks"],
                "cited_documents": list(cited_docs.values()),
                "model_used": result["model"],
                "retrieval_count": len(chunks),
                "response_tokens": result.get("output_tokens"),
                "response_time_ms": duration_ms,
            }).execute()
        except Exception as e:
            log.warning(f"failed to log conversation: {e}")
    
    return response


# ============================================================================
# CLI
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)
    
    # ingest
    p_ingest = subparsers.add_parser("ingest", help="Ingest PDFs into vector store")
    p_ingest.add_argument("--pdfs", nargs="+", required=True,
                          help="Local PDF paths to ingest")
    p_ingest.add_argument("--from-marketplace", action="store_true",
                          help="Pull document IDs from marketplace_documents table by matching filename")
    p_ingest.add_argument("--supabase-url", default=os.environ.get("SUPABASE_URL"))
    p_ingest.add_argument("--supabase-key", default=os.environ.get("SUPABASE_SERVICE_KEY"))
    p_ingest.add_argument("--openai-key", default=os.environ.get("OPENAI_API_KEY"))
    
    # search (CLI test)
    p_search = subparsers.add_parser("search", help="Search chunks (CLI test)")
    p_search.add_argument("--question", required=True)
    p_search.add_argument("--jurisdiction")
    p_search.add_argument("--supabase-url", default=os.environ.get("SUPABASE_URL"))
    p_search.add_argument("--supabase-key", default=os.environ.get("SUPABASE_SERVICE_KEY"))
    p_search.add_argument("--openai-key", default=os.environ.get("OPENAI_API_KEY"))
    
    # answer (full RAG flow)
    p_answer = subparsers.add_parser("answer", help="Full RAG answer (CLI test)")
    p_answer.add_argument("--question", required=True)
    p_answer.add_argument("--jurisdiction")
    p_answer.add_argument("--user-id")
    p_answer.add_argument("--supabase-url", default=os.environ.get("SUPABASE_URL"))
    p_answer.add_argument("--supabase-key", default=os.environ.get("SUPABASE_SERVICE_KEY"))
    p_answer.add_argument("--openai-key", default=os.environ.get("OPENAI_API_KEY"))
    p_answer.add_argument("--anthropic-key", default=os.environ.get("ANTHROPIC_API_KEY"))
    
    # migration helper
    subparsers.add_parser("migration-sql", help="Print the schema migration SQL")
    
    args = parser.parse_args()
    
    if args.command == "migration-sql":
        print(MIGRATION_SQL)
        return
    
    from supabase import create_client
    supabase = create_client(args.supabase_url, args.supabase_key)
    
    if args.command == "ingest":
        # Get marketplace_documents to map PDFs to document IDs
        docs_result = supabase.table("marketplace_documents") \
            .select("id, title, slug, jurisdiction_code, version, pdf_s3_key") \
            .execute()
        
        # Build lookups: slug -> row, jurisdiction -> list of rows
        by_slug = {d["slug"]: d for d in docs_result.data}
        by_jurisdiction = {}
        for d in docs_result.data:
            jc = d.get("jurisdiction_code") or "FEDERAL"
            by_jurisdiction.setdefault(jc, []).append(d)
        
        # State name -> code (for inferring jurisdiction from filename)
        STATE_NAME_TO_CODE = {
            "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
            "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
            "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
            "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
            "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
            "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
            "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
            "newhampshire": "NH", "newjersey": "NJ", "newmexico": "NM", "newyork": "NY",
            "northcarolina": "NC", "northdakota": "ND", "ohio": "OH", "oklahoma": "OK",
            "oregon": "OR", "pennsylvania": "PA", "rhodeisland": "RI", "southcarolina": "SC",
            "southdakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
            "vermont": "VT", "virginia": "VA", "washington": "WA", "westvirginia": "WV",
            "wisconsin": "WI", "wyoming": "WY", "districtofcolumbia": "DC",
        }
        # Sort by name length descending so "westvirginia" matches before "virginia"
        sorted_states = sorted(STATE_NAME_TO_CODE.items(), key=lambda kv: -len(kv[0]))
        
        from slugify import slugify
        
        for pdf_path_str in args.pdfs:
            pdf_path = Path(pdf_path_str)
            if not pdf_path.exists():
                log.warning(f"missing: {pdf_path}")
                continue
            
            stem = pdf_path.stem
            normalized = stem.lower().replace(" ", "").replace("_", "").replace("-", "")
            stem_slug = slugify(stem)
            
            matched = None
            
            # Strategy 1: direct slug match (handles cases where filenames are already slug-like)
            for slug, doc in by_slug.items():
                if slug == stem_slug or slug in stem_slug or stem_slug in slug:
                    matched = doc
                    break
            
            # Strategy 2: infer state from filename, pick the matching document
            if not matched:
                inferred_code = None
                for state_name, code in sorted_states:
                    if state_name in normalized:
                        inferred_code = code
                        break
                
                if not inferred_code:
                    # Federal docs
                    if any(w in normalized for w in ["federal", "dot", "osha", "fmcsa", "faa", "rescheduling", "mro", "stateslaws"]):
                        inferred_code = "FEDERAL"
                
                if inferred_code and inferred_code in by_jurisdiction:
                    candidates = by_jurisdiction[inferred_code]
                    if len(candidates) == 1:
                        matched = candidates[0]
                    else:
                        # Multiple docs for this state — pick the most generic one
                        # (shortest slug, e.g. "al-employers" beats "al-some-case-name")
                        # OR the one whose slug pattern looks like "{xx}-employers" or "{xx}-an-employers..."
                        generic = [c for c in candidates if c["slug"].endswith("-employers") 
                                   or "-an-employer" in c["slug"]
                                   or c["slug"] == f"{inferred_code.lower()}-employers"]
                        if generic:
                            matched = sorted(generic, key=lambda c: len(c["slug"]))[0]
                        else:
                            matched = sorted(candidates, key=lambda c: len(c["slug"]))[0]
            
            if not matched:
                log.warning(f"could not match {pdf_path.name} to a marketplace_documents row; skipping")
                continue
            
            log.info(f"matched {pdf_path.name} → {matched['slug']} ({matched['jurisdiction_code']})")
            
            ingest_pdf(
                pdf_path=pdf_path,
                marketplace_document_id=matched["id"],
                document_title=matched["title"],
                jurisdiction_code=matched["jurisdiction_code"] or "FEDERAL",
                document_version=matched["version"] or 1,
                supabase_client=supabase,
                openai_api_key=args.openai_key,
            )
    
    elif args.command == "search":
        chunks = search_chunks(
            args.question, supabase, args.openai_key,
            jurisdiction_filter=args.jurisdiction,
        )
        for i, chunk in enumerate(chunks, 1):
            print(f"\n=== Result {i} (similarity: {chunk['similarity']:.3f}) ===")
            print(f"  Document: {chunk['document_title']}")
            print(f"  Page: {chunk['page_number']}")
            print(f"  Jurisdiction: {chunk.get('jurisdiction_code')}")
            print(f"  Text: {chunk['chunk_text'][:300]}...")
    
    elif args.command == "answer":
        result = answer_question(
            args.question, args.user_id, supabase,
            args.openai_key, args.anthropic_key,
            jurisdiction_filter=args.jurisdiction,
        )
        print("\n" + "=" * 70)
        print("ANSWER:")
        print("=" * 70)
        print(result["answer"])
        print("\n" + "=" * 70)
        print("CITED DOCUMENTS:")
        print("=" * 70)
        for doc in result["cited_documents"]:
            print(f"- {doc['title']} (pages: {doc['page_numbers']})")
        print(f"\nResponse time: {result['response_time_ms']}ms")


if __name__ == "__main__":
    main()
