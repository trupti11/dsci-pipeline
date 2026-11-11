"""
Ask Bill - DSCI compliance Q&A Lambda
======================================

Receives a question + optional jurisdiction filter from the frontend,
runs RAG against document_chunks in Supabase, asks Claude to synthesize
an answer with citations, returns structured JSON.

Auth: validates Supabase JWT (issued by the DSCI Supabase project)
Flow:
  1. Parse + auth check
  2. Get embeddings for question (OpenAI)
  3. Vector search via Supabase RPC search_document_chunks
  4. Build prompt with retrieved chunks
  5. Ask Claude (anthropic) to answer with citations
  6. Log to ask_bill_conversations
  7. Return JSON: {answer, citations, latency_ms}
"""

from __future__ import annotations

import json
import logging
import os
import time
import traceback
from typing import Any

import boto3
from openai import OpenAI
from anthropic import Anthropic
from supabase import create_client, Client


log = logging.getLogger()
log.setLevel(logging.INFO)


# ============================================================================
# Configuration
# ============================================================================

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]

EMBEDDING_MODEL = "text-embedding-3-small"  # 1536 dim, matches schema
ANSWER_MODEL = "claude-sonnet-4-5"   # current strongest Claude
DEFAULT_MATCH_COUNT = 5              # how many chunks to retrieve
ANSWER_MAX_TOKENS = 1024             # cap on response length

# Tier gating - free tier users can ask, but limit nudges them to upgrade
ALLOWED_TIERS = {"free", "professional", "enterprise"}

# Init clients once (warm-start reuse)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
openai_client = OpenAI(api_key=OPENAI_API_KEY)
anthropic_client = Anthropic(api_key=ANTHROPIC_API_KEY)


# ============================================================================
# Prompt
# ============================================================================

SYSTEM_PROMPT = """You are Bill Current, a leading attorney specializing in workplace drug 
and alcohol testing compliance. You answer questions from HR professionals, MROs, and 
employers about state-specific drug testing law.

CRITICAL RULES:

1. Only answer using the source passages provided below. Do NOT use general legal 
   knowledge from your training data.

2. Quote directly from the source passages whenever possible. Use exact wording, in 
   quotation marks, with a citation tag like [Source 1] or [Source 2].

3. If the source passages don't contain the answer, say so explicitly. Do not 
   speculate. Example: "The provided source materials don't contain a clear answer 
   to this question. Please refer to a licensed attorney for a definitive ruling."

4. Be specific about which jurisdiction your answer applies to. If a user asks 
   about "drug testing rules" without specifying a state, point out that rules 
   vary and ask them to specify.

5. Format answers as plain prose. No markdown headers, no bullet lists unless the 
   source material itself was a list. Cite sources inline like [Source 1].

6. Never offer legal advice. State the rule, cite the source, recommend they 
   consult an attorney for their specific situation.

7. If the question is not about workplace drug testing compliance, politely 
   decline and redirect to topics you can help with.
"""


def build_user_prompt(question: str, jurisdiction: str | None, chunks: list[dict]) -> str:
    parts = []
    
    if jurisdiction:
        parts.append(f"Question (jurisdiction: {jurisdiction}): {question}\n")
    else:
        parts.append(f"Question: {question}\n")
    
    parts.append("Source passages:\n")
    
    for i, c in enumerate(chunks, 1):
        cite_label = f"Source {i}"
        title = c.get("document_title", "Unknown")
        page = c.get("page_number") or "?"
        jur = c.get("jurisdiction_code") or "?"
        text = c.get("chunk_text", "")
        
        parts.append(f"[{cite_label}] {title} (Page {page}, {jur})\n{text}\n")
    
    parts.append("\nAnswer the question using only these source passages. Quote verbatim where possible and cite sources inline.")
    
    return "\n".join(parts)


# ============================================================================
# Auth + tier gating
# ============================================================================

def get_user_from_jwt(jwt_token: str) -> dict | None:
    """Validate JWT against Supabase, return user info or None."""
    try:
        # Supabase admin API: get user from JWT
        result = supabase.auth.get_user(jwt_token)
        if not result or not result.user:
            return None
        return {
            "id": result.user.id,
            "email": result.user.email,
        }
    except Exception as e:
        log.warning(f"JWT validation failed: {e}")
        return None


def get_subscription_tier(user_id: str) -> str:
    """Return the user's subscription tier, or 'free' as default."""
    try:
        result = supabase.table("user_subscriptions") \
            .select("tier, status") \
            .eq("user_id", user_id) \
            .single() \
            .execute()
        if result.data and result.data.get("status") == "active":
            return result.data["tier"]
    except Exception as e:
        log.info(f"no subscription found for user {user_id}: {e}")
    return "free"


# ============================================================================
# RAG flow
# ============================================================================

def embed_question(question: str) -> list[float]:
    response = openai_client.embeddings.create(
        model=EMBEDDING_MODEL,
        input=question,
    )
    return response.data[0].embedding


def retrieve_chunks(question_embedding: list[float], 
                    jurisdiction: str | None,
                    match_count: int = DEFAULT_MATCH_COUNT) -> list[dict]:
    """Call the search_document_chunks RPC."""
    payload = {
        "query_embedding": question_embedding,
        "match_count": match_count,
    }
    if jurisdiction:
        payload["jurisdiction_filter"] = jurisdiction
    
    result = supabase.rpc("search_document_chunks", payload).execute()
    return result.data or []


def generate_answer(question: str, jurisdiction: str | None, chunks: list[dict]) -> dict:
    """Call Claude with the chunks as context. Returns {answer, model, tokens}."""
    if not chunks:
        return {
            "answer": "I couldn't find relevant source material to answer your question. The compliance guides in my knowledge base may not cover this topic, or it may need to be phrased differently. Could you try rephrasing, or specify a state/jurisdiction?",
            "model": ANSWER_MODEL,
            "tokens": 0,
        }
    
    user_prompt = build_user_prompt(question, jurisdiction, chunks)
    
    response = anthropic_client.messages.create(
        model=ANSWER_MODEL,
        max_tokens=ANSWER_MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_prompt}],
    )
    
    answer_text = response.content[0].text if response.content else ""
    
    return {
        "answer": answer_text,
        "model": ANSWER_MODEL,
        "tokens": response.usage.output_tokens if response.usage else 0,
    }


def log_conversation(user_id: str, question: str, jurisdiction: str | None,
                     answer: str, chunks: list[dict], model: str,
                     response_time_ms: int) -> None:
    """Audit log to ask_bill_conversations table."""
    try:
        cited_documents = [
            {
                "document_id": str(c.get("document_id")) if c.get("document_id") else None,
                "title": c.get("document_title"),
                "page": c.get("page_number"),
                "jurisdiction": c.get("jurisdiction_code"),
                "similarity": c.get("similarity"),
            }
            for c in chunks
        ]
        
        cited_chunk_ids = [str(c.get("chunk_id")) for c in chunks if c.get("chunk_id")]
        
        supabase.table("ask_bill_conversations").insert({
            "user_id": user_id,
            "question": question,
            "jurisdiction_filter": jurisdiction,
            "answer": answer,
            "cited_chunk_ids": cited_chunk_ids,
            "cited_documents": cited_documents,
            "model_used": model,
            "retrieval_count": len(chunks),
            "response_time_ms": response_time_ms,
        }).execute()
    except Exception as e:
        log.warning(f"failed to log conversation: {e}")
        # Don't fail the request just because logging failed


# ============================================================================
# Lambda handler
# ============================================================================

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
    "Access-Control-Max-Age": "3600",
}


def response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json", **CORS_HEADERS},
        "body": json.dumps(body),
    }


def handler(event: dict, context: Any) -> dict:
    # CORS preflight - return 200 with CORS headers, no auth required
    method = (
        event.get("requestContext", {}).get("http", {}).get("method")
        or event.get("httpMethod")
        or ""
    ).upper()
    if method == "OPTIONS":
        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": "",
        }
    
    started = time.time()
    
    try:
        # Parse body
        body_str = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            import base64
            body_str = base64.b64decode(body_str).decode()
        
        body = json.loads(body_str) if isinstance(body_str, str) else body_str
        
        question = (body.get("question") or "").strip()
        jurisdiction = body.get("jurisdiction")  # optional, e.g. "CA"
        
        if not question:
            return response(400, {"error": "question is required"})
        if len(question) > 2000:
            return response(400, {"error": "question too long (max 2000 chars)"})
        
        # Auth check
        auth_header = event.get("headers", {}).get("authorization") or \
                      event.get("headers", {}).get("Authorization", "")
        
        if not auth_header.startswith("Bearer "):
            return response(401, {"error": "unauthorized"})
        
        jwt_token = auth_header[len("Bearer "):]
        user = get_user_from_jwt(jwt_token)
        if not user:
            return response(401, {"error": "invalid token"})
        
        # Tier check
        tier = get_subscription_tier(user["id"])
        if tier not in ALLOWED_TIERS:
            return response(403, {"error": "subscription required"})
        
        # Retrieval
        embedding = embed_question(question)
        chunks = retrieve_chunks(embedding, jurisdiction)
        
        # Generation
        result = generate_answer(question, jurisdiction, chunks)
        answer_text = result["answer"]
        
        # Audit log
        response_time_ms = int((time.time() - started) * 1000)
        log_conversation(
            user_id=user["id"],
            question=question,
            jurisdiction=jurisdiction,
            answer=answer_text,
            chunks=chunks,
            model=result["model"],
            response_time_ms=response_time_ms,
        )
        
        # Format citations for the client
        citations = [
            {
                "label": f"Source {i+1}",
                "document_title": c.get("document_title"),
                "jurisdiction": c.get("jurisdiction_code"),
                "page": c.get("page_number"),
                "similarity": c.get("similarity"),
                "excerpt": (c.get("chunk_text") or "")[:300] + "...",
            }
            for i, c in enumerate(chunks)
        ]
        
        return response(200, {
            "answer": answer_text,
            "citations": citations,
            "tier": tier,
            "response_time_ms": response_time_ms,
            "model": result["model"],
        })
    
    except Exception as e:
        log.error(f"handler error: {e}\n{traceback.format_exc()}")
        return response(500, {"error": "internal server error"})
