"""OpenStates API v3 client.

Docs: https://docs.openstates.org/api-v3/
Root: https://v3.openstates.org/
"""
from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import structlog

from pipeline.settings import get_settings

log = structlog.get_logger()
BASE = "https://v3.openstates.org"


class OpenStatesClient:
    def __init__(self) -> None:
        s = get_settings()
        if not s.openstates_api_key:
            raise RuntimeError(
                "OPENSTATES_API_KEY not set. Register free at "
                "https://openstates.org/accounts/profile/"
            )
        self._client = httpx.AsyncClient(
            base_url=BASE,
            headers={
                "X-API-KEY": s.openstates_api_key,
                "User-Agent": s.http_user_agent,
            },
            timeout=30.0,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def search_bills(
        self,
        jurisdiction: str,
        query: str,
        updated_since: date | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "jurisdiction": jurisdiction,
            "q": query,
            "include": ["sponsorships", "abstracts", "actions", "versions"],
            "page": page,
            "per_page": per_page,
            "sort": "updated_desc",
        }
        if updated_since:
            params["updated_since"] = updated_since.isoformat()

        resp = await self._client.get("/bills", params=params)
        resp.raise_for_status()
        return resp.json()

    async def get_bill_text_url(self, bill: dict[str, Any]) -> str | None:
        versions = bill.get("versions", [])
        if not versions:
            return None
        latest = versions[0]
        for link in latest.get("links", []):
            if link.get("media_type", "").lower() == "application/pdf":
                return link["url"]
        if latest.get("links"):
            return latest["links"][0].get("url")
        return None
