"""eCFR API client (no auth required)."""
from __future__ import annotations

import json
from datetime import date
from typing import Any

import structlog

from pipeline.fetcher import Fetcher

log = structlog.get_logger()
BASE = "https://www.ecfr.gov"


class EcfrClient:
    def __init__(self, fetcher: Fetcher) -> None:
        self._fetcher = fetcher

    async def get_title_metadata(self, title: int) -> dict[str, Any]:
        res = await self._fetcher.fetch(f"{BASE}/api/versioner/v1/titles.json")
        data = json.loads(res.content)
        for t in data.get("titles", []):
            if t.get("number") == title:
                return t
        raise KeyError(f"Title {title} not found")

    async def get_part_xml(self, title: int, part: int, on_date: date | None = None) -> bytes:
        d = (on_date or date.today()).isoformat()
        url = f"{BASE}/api/versioner/v1/full/{d}/title-{title}.xml?part={part}"
        res = await self._fetcher.fetch(url)
        return res.content

    async def get_part_versions(self, title: int, part: int) -> list[dict[str, Any]]:
        url = f"{BASE}/api/versioner/v1/versions/title-{title}.json?part={part}"
        res = await self._fetcher.fetch(url)
        data = json.loads(res.content)
        return data.get("content_versions", [])
