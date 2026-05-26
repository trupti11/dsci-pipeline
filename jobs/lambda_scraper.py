"""AWS Lambda handler — scheduled scraper.

Trigger: EventBridge cron rule (e.g. daily at 03:00 UTC for federal,
weekly Mondays 04:00 UTC for states).

Event payload (optional):
  {
    "jurisdictions": ["FMCSA", "DOT_general"],   // filter
    "frequencies": ["daily"]                      // filter
  }

If event is empty, runs all sources at their full registry.

Memory: 1024 MB minimum (PyMuPDF allocates large buffers for large CFR PDFs).
Timeout: 900s (15 min Lambda max). For larger batches, split jurisdictions
across multiple invocations or move to Step Functions / Fargate.

This Lambda is packaged as a container image because the PyMuPDF wheel
plus deps exceeds the 250 MB zip limit.
"""
from __future__ import annotations

import asyncio
import logging

import structlog

from pipeline.orchestrator import run_scraper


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


def lambda_handler(event: dict, context) -> dict:
    _configure_logging()

    jurisdictions = event.get("jurisdictions") if isinstance(event, dict) else None
    frequencies = event.get("frequencies") if isinstance(event, dict) else None

    asyncio.run(
        run_scraper(
            only_jurisdictions=jurisdictions,
            only_frequencies=frequencies,
        )
    )
    return {"status": "ok", "jurisdictions": jurisdictions, "frequencies": frequencies}
