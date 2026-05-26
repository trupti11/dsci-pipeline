"""HTTP fetcher with retries, semaphore-based concurrency, content sniffing."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from pipeline.settings import get_settings

log = structlog.get_logger()

ContentKind = Literal["pdf", "html", "xml", "json", "text", "unknown"]


@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes
    content_type: str
    kind: ContentKind


def _sniff_kind(content_type: str, body: bytes) -> ContentKind:
    ct = content_type.lower()
    if "pdf" in ct or body[:5] == b"%PDF-":
        return "pdf"
    if "xml" in ct:
        return "xml"
    if "json" in ct:
        return "json"
    if "html" in ct:
        return "html"
    if "text" in ct:
        return "text"
    return "unknown"


class Fetcher:
    def __init__(self, max_concurrency: int | None = None) -> None:
        s = get_settings()
        self._client = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            headers={"User-Agent": s.http_user_agent},
        )
        self._sem = asyncio.Semaphore(max_concurrency or s.max_concurrent_fetches)

    async def close(self) -> None:
        await self._client.aclose()

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1.5, min=2, max=30),
        retry=retry_if_exception_type((httpx.HTTPError, httpx.TimeoutException)),
        reraise=True,
    )
    async def _fetch_raw(self, url: str) -> httpx.Response:
        async with self._sem:
            resp = await self._client.get(url)
            if resp.status_code == 429 or resp.status_code >= 500:
                resp.raise_for_status()
            return resp

    async def fetch(self, url: str) -> FetchResult:
        log.info("fetch.start", url=url)
        resp = await self._fetch_raw(url)
        body = resp.content
        kind = _sniff_kind(resp.headers.get("content-type", ""), body)
        log.info("fetch.done", url=url, status=resp.status_code, bytes=len(body), kind=kind)
        return FetchResult(
            url=url,
            status=resp.status_code,
            content=body,
            content_type=resp.headers.get("content-type", ""),
            kind=kind,
        )

    async def fetch_many(self, urls: list[str]) -> list[FetchResult | Exception]:
        async def _safe(u: str) -> FetchResult | Exception:
            try:
                return await self.fetch(u)
            except Exception as e:  # noqa: BLE001
                log.warning("fetch.failed", url=u, error=str(e))
                return e

        return await asyncio.gather(*[_safe(u) for u in urls])
