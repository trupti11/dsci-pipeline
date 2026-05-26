"""Local entrypoint for the scraper.

Run from project root:
  python -m jobs.scheduled_scraper
  python -m jobs.scheduled_scraper --jurisdictions FMCSA DOT_general --frequencies daily

For first-time initial load:
  python -m jobs.scheduled_scraper --all
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import structlog

from pipeline.orchestrator import run_scraper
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
    parser.add_argument("--jurisdictions", nargs="*", default=None)
    parser.add_argument("--frequencies", nargs="*", default=None)
    parser.add_argument("--all", action="store_true", help="Ignore frequency filter")
    args = parser.parse_args()

    _configure_logging()

    frequencies = None if args.all else args.frequencies
    asyncio.run(
        run_scraper(
            only_jurisdictions=args.jurisdictions,
            only_frequencies=frequencies,
        )
    )


if __name__ == "__main__":
    main()
