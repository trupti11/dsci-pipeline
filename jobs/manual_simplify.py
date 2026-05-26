"""Manual simplification trigger — useful for testing or admin overrides.

  python -m jobs.manual_simplify --raw-id <uuid>
  python -m jobs.manual_simplify --raw-id <uuid> --force
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import structlog

from pipeline.lazy_simplifier import simplify_on_demand
from pipeline.settings import get_settings


def _configure_logging() -> None:
    s = get_settings()
    logging.basicConfig(level=s.log_level, format="%(message)s", stream=sys.stdout)
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, s.log_level)),
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw-id", required=True, help="raw_documents.id (UUID)")
    parser.add_argument("--force", action="store_true", help="Ignore cache, re-run simplifier")
    parser.add_argument(
        "--triggered-by",
        default="manual_trigger",
        choices=["chatbot_query", "webstore_download", "manual_trigger", "scheduled"],
    )
    args = parser.parse_args()

    _configure_logging()

    result = asyncio.run(
        simplify_on_demand(
            raw_document_id=args.raw_id,
            triggered_by=args.triggered_by,
            force_regenerate=args.force,
        )
    )
    print(json.dumps(
        {
            "simplified_document_id": result.simplified_document_id,
            "status": result.status,
            "s3_markdown_key": result.s3_markdown_key,
            "raw_version": result.raw_version,
            "simplified_version": result.simplified_version,
            "from_cache": result.from_cache,
            "cost_usd": result.cost_usd,
            "duration_ms": result.duration_ms,
        },
        indent=2,
    ))


if __name__ == "__main__":
    main()
