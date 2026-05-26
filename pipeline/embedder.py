"""Embedding generation via OpenAI (text-embedding-3-small, 1536 dims)."""
from __future__ import annotations

import structlog
from openai import AsyncOpenAI

from pipeline.chunker import Chunk
from pipeline.settings import get_settings

log = structlog.get_logger()
_MAX_BATCH = 100


async def embed_chunks(chunks: list[Chunk]) -> list[list[float]]:
    s = get_settings()
    if not s.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    client = AsyncOpenAI(api_key=s.openai_api_key)

    all_vectors: list[list[float]] = []
    for i in range(0, len(chunks), _MAX_BATCH):
        batch = chunks[i : i + _MAX_BATCH]
        resp = await client.embeddings.create(
            model=s.embedding_model,
            input=[c.text for c in batch],
        )
        all_vectors.extend([item.embedding for item in resp.data])
        log.info("embed.batch_done", start=i, size=len(batch))
    return all_vectors
