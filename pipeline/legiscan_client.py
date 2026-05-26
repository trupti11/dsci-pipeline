"""LegiScan API client.

Docs: https://legiscan.com/gaits/documentation/legiscan
Base: https://api.legiscan.com/

Free public tier: 30,000 queries/month.
Paid tiers: 100K-250K queries/month.

Key operations we use:
  - getSearch(state, query) -> list of bills matching the query
  - getBill(id) -> full bill metadata + document references
  - getBillText(doc_id) -> Base64-encoded bill text (PDF or HTML)

API key passes as ?key=<KEY> query parameter (not header — LegiScan's choice).
"""
from __future__ import annotations

import base64
from typing import Any

import httpx
import structlog

from pipeline.settings import get_settings

log = structlog.get_logger()

BASE = "https://api.legiscan.com"


class LegiScanClient:
    def __init__(self) -> None:
        s = get_settings()
        if not s.legiscan_api_key:
            raise RuntimeError(
                "LEGISCAN_API_KEY not set. Register at "
                "https://legiscan.com/user/register"
            )
        self._key = s.legiscan_api_key
        self._client = httpx.AsyncClient(
            base_url=BASE,
            timeout=30.0,
            headers={"User-Agent": s.http_user_agent},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, op: str, **params) -> dict[str, Any]:
        params["op"] = op
        params["key"] = self._key
        resp = await self._client.get("/", params=params)
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "OK":
            raise RuntimeError(f"LegiScan {op} failed: {data}")
        return data

    async def search(self, state: str, query: str, year: int = 2) -> list[dict[str, Any]]:
        """Search bills by state and full-text query.

        Args:
            state: USPS code, e.g. 'CA', 'WA'. Use 'US' for Congress.
            query: search expression. Supports boolean (AND/OR/NOT) and
                   field operators (text:, title:, status:).
            year: 1=all years, 2=current biennium (default), 3=current year,
                  4=recent biennium

        Returns: list of bill summaries. Each dict includes bill_id, bill_number,
        last_action, last_action_date, change_hash, url.
        """
        data = await self._call("getSearch", state=state, query=query, year=year)
        results = data.get("searchresult", {})
        # First key is 'summary'; remaining keys are integer indexes
        return [v for k, v in results.items() if k != "summary"]

    async def get_bill(self, bill_id: int) -> dict[str, Any]:
        """Full bill metadata including the texts[] list (documents)."""
        data = await self._call("getBill", id=bill_id)
        return data.get("bill", {})

    async def get_bill_text(self, doc_id: int) -> tuple[bytes, str]:
        """Fetch the bill text document by doc_id.

        Returns (raw_bytes, mime_type). LegiScan returns the document Base64-
        encoded in the JSON envelope; we decode here.
        """
        data = await self._call("getBillText", id=doc_id)
        text = data.get("text", {})
        mime = text.get("mime", "application/octet-stream")
        b64 = text.get("doc", "")
        raw = base64.b64decode(b64) if b64 else b""
        return raw, mime
