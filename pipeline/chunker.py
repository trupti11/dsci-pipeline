"""Chunk simplified markdown briefs into vector-DB-ready segments."""
from __future__ import annotations

from dataclasses import dataclass

import tiktoken
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

_TARGET_TOKENS = 400
_OVERLAP_TOKENS = 60


@dataclass
class Chunk:
    text: str
    index: int
    heading_path: str
    token_count: int


_ENCODER = tiktoken.get_encoding("cl100k_base")


def chunk_brief(markdown: str) -> list[Chunk]:
    header_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=[("#", "h1"), ("##", "h2"), ("###", "h3")],
        strip_headers=False,
    )
    header_chunks = header_splitter.split_text(markdown)

    char_target = _TARGET_TOKENS * 4
    char_overlap = _OVERLAP_TOKENS * 4
    recursive = RecursiveCharacterTextSplitter(
        chunk_size=char_target,
        chunk_overlap=char_overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
    )

    result: list[Chunk] = []
    idx = 0
    for hc in header_chunks:
        heading_parts = [v for v in hc.metadata.values() if v]
        heading_path = " > ".join(heading_parts)
        for st in recursive.split_text(hc.page_content):
            token_count = len(_ENCODER.encode(st))
            if token_count < 20:
                continue
            result.append(Chunk(text=st, index=idx, heading_path=heading_path, token_count=token_count))
            idx += 1
    return result
