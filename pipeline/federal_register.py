"""Federal Register API client (no auth)."""
from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import structlog

from pipeline.fetcher import Fetcher

log = structlog.get_logger()
BASE = "https://www.federalregister.gov"


class FederalRegisterClient:
    def __init__(self, fetcher: Fetcher) -> None:
        self._fetcher = fetcher

    async def search_documents(
        self,
        *,
        agencies: list[str] | None = None,
        keyword: str | None = None,
        publication_date_gte: date | None = None,
        document_types: list[str] | None = None,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        params: list[tuple[str, str]] = [
            ("per_page", str(per_page)),
            ("order", "newest"),
            ("fields[]", "document_number"),
            ("fields[]", "title"),
            ("fields[]", "abstract"),
            ("fields[]", "publication_date"),
            ("fields[]", "effective_on"),
            ("fields[]", "html_url"),
            ("fields[]", "pdf_url"),
            ("fields[]", "raw_text_url"),
            ("fields[]", "full_text_xml_url"),
            ("fields[]", "agency_names"),
            ("fields[]", "type"),
        ]
        if agencies:
            for a in agencies:
                params.append(("conditions[agencies][]", a))
        if keyword:
            params.append(("conditions[term]", keyword))
        if publication_date_gte:
            params.append(("conditions[publication_date][gte]", publication_date_gte.isoformat()))
        if document_types:
            for d in document_types:
                params.append(("conditions[type][]", d))

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{BASE}/api/v1/documents.json", params=params)
            resp.raise_for_status()
            data = resp.json()
        results = data.get("results", [])
        log.info("fed_register.search", count=len(results), agencies=agencies, keyword=keyword)
        return results
