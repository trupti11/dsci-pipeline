"""AWS Lambda handler — on-demand simplifier.

Triggers:
  - API Gateway (POST /simplify with HMAC or JWT auth)
  - Supabase Edge Function calling the Lambda URL directly
  - Direct invocation from internal admin tools

Event payload:
  {
    "raw_document_id": "<uuid>",
    "triggered_by": "chatbot_query" | "webstore_download" | "manual_trigger",
    "force_regenerate": false
  }

When the chatbot RAG retriever finds no chunks for a relevant raw document,
or when the webstore catalog needs to serve a download, the website Edge
Function POSTs to the API Gateway endpoint with the raw_document_id. This
Lambda runs the lazy_simplifier flow.

Memory: 1024 MB (vector ops + Claude/OpenAI clients).
Timeout: 900s. Simplifying a max-size CFR Part (~120K chars) can take 90-180s.
Packaged as container image.

Response:
  {
    "simplified_document_id": "<uuid>",
    "status": "pending_review" | "approved" | "generating" | "rejected",
    "s3_markdown_key": "simplified/.../brief.md",
    "presigned_url": "https://...",    // for direct browser download
    "from_cache": true|false,
    "cost_usd": 0.0123,
    "duration_ms": 12345
  }
"""
from __future__ import annotations

import asyncio
import json
import logging
import traceback

import structlog

from pipeline.lazy_simplifier import simplify_on_demand
from pipeline.storage import S3Store


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )


def _parse_event(event: dict) -> dict:
    """Normalize event payload across direct invoke and API Gateway formats."""
    if isinstance(event, dict) and "body" in event:
        body = event["body"]
        if isinstance(body, str):
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return {}
        return body or {}
    return event or {}


def _response(status_code: int, body: dict) -> dict:
    """API Gateway-style response (also works for direct invocation)."""
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def lambda_handler(event: dict, context) -> dict:
    _configure_logging()
    log = structlog.get_logger()

    payload = _parse_event(event)
    raw_document_id = payload.get("raw_document_id")
    if not raw_document_id:
        return _response(400, {"error": "raw_document_id is required"})

    triggered_by = payload.get("triggered_by", "manual_trigger")
    force_regenerate = bool(payload.get("force_regenerate", False))

    try:
        result = asyncio.run(
            simplify_on_demand(
                raw_document_id=raw_document_id,
                triggered_by=triggered_by,
                force_regenerate=force_regenerate,
            )
        )

        body: dict = {
            "simplified_document_id": result.simplified_document_id,
            "status": result.status,
            "s3_markdown_key": result.s3_markdown_key,
            "raw_version": result.raw_version,
            "simplified_version": result.simplified_version,
            "from_cache": result.from_cache,
            "cost_usd": result.cost_usd,
            "duration_ms": result.duration_ms,
        }

        # If status is approved or pending_review, generate a presigned URL
        # so the webstore can let the user download immediately.
        if result.status in ("approved", "pending_review") and result.s3_markdown_key:
            try:
                s3 = S3Store()
                body["presigned_url"] = s3.presign_simplified(
                    result.s3_markdown_key, ttl_seconds=3600
                )
            except Exception as e:  # noqa: BLE001
                log.warning("presign.failed", error=str(e))

        return _response(200, body)

    except ValueError as e:
        return _response(404, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        log.exception("simplifier.lambda_failed")
        return _response(
            500,
            {
                "error": "simplification failed",
                "detail": str(e),
                "traceback": traceback.format_exc() if logging.getLogger().level <= logging.DEBUG else None,
            },
        )

def handler(event, context):
    headers = event.get("headers", {})
    expected = os.environ["SIMPLIFIER_SHARED_SECRET"]
    if headers.get("x-api-key") != expected:
        return {"statusCode": 401, "body": "Unauthorized"}