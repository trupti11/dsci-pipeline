"""Text extraction from PDF, HTML, and eCFR XML."""
from __future__ import annotations

import re

import fitz  # PyMuPDF
import structlog
import trafilatura
from bs4 import BeautifulSoup

log = structlog.get_logger()

_MIN_CHARS_PER_PAGE = 200


def extract_pdf_text(pdf_bytes: bytes) -> tuple[str, dict]:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pages = [p.get_text("text") for p in doc]
        text = _post_process_pdf_text("\n\n".join(pages))
        meta = {
            "page_count": doc.page_count,
            "char_count": len(text),
            "title": (doc.metadata or {}).get("title", ""),
            "author": (doc.metadata or {}).get("author", ""),
            "likely_scanned": doc.page_count > 0 and len(text) / max(doc.page_count, 1) < _MIN_CHARS_PER_PAGE,
        }
        return text, meta
    finally:
        doc.close()


def _post_process_pdf_text(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"-\n(\w)", r"-\1", text)
    text = text.replace("\f", "\n")
    cleaned = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped and not re.fullmatch(r"\d{1,4}", stripped):
            cleaned.append(line)
        elif not stripped:
            cleaned.append(line)
    return "\n".join(cleaned).strip()


def extract_html_text(html_bytes: bytes, url: str | None = None) -> tuple[str, dict]:
    html = html_bytes.decode("utf-8", errors="replace")
    extracted = trafilatura.extract(
        html, url=url, include_tables=True, include_comments=False, favor_precision=True
    )
    if extracted and len(extracted) > 500:
        soup = BeautifulSoup(html, "lxml")
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        return extracted, {"char_count": len(extracted), "title": title, "method": "trafilatura"}

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    return text, {"char_count": len(text), "title": title, "method": "beautifulsoup"}


def extract_ecfr_xml_text(xml_bytes: bytes) -> tuple[str, dict]:
    soup = BeautifulSoup(xml_bytes, "lxml-xml")
    out: list[str] = []
    sections_seen = 0
    for elem in soup.find_all(["HEAD", "P", "FP"]):
        text = elem.get_text(separator=" ", strip=True)
        if not text:
            continue
        if elem.name == "HEAD":
            out.append(f"\n## {text}\n")
            sections_seen += 1
        else:
            out.append(text)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out).strip())
    return body, {"char_count": len(body), "sections": sections_seen, "method": "ecfr_xml"}


def extract(content: bytes, kind: str, url: str | None = None) -> tuple[str, dict]:
    if kind == "pdf":
        return extract_pdf_text(content)
    if kind == "xml":
        return extract_ecfr_xml_text(content)
    if kind == "html":
        return extract_html_text(content, url=url)
    if kind in ("text", "json"):
        return content.decode("utf-8", errors="replace"), {"char_count": len(content)}
    raise ValueError(f"Cannot extract content of kind={kind}")
