"""S3 storage for the two-tier document architecture.

Tier 1 (raw_docs bucket): original text + PDFs downloaded from sources.
    Key layout:
        raw/{jurisdiction_code}/{source_slug}/v{version}/text.txt
        raw/{jurisdiction_code}/{source_slug}/v{version}/source.pdf  (optional)
        raw/{jurisdiction_code}/{source_slug}/v{version}/source.html (optional)
        raw/{jurisdiction_code}/{source_slug}/v{version}/metadata.json

Tier 2 (simplified_docs bucket): generated markdown briefs.
    Key layout:
        simplified/{jurisdiction_code}/{source_slug}/v{version}/brief.md
        simplified/{jurisdiction_code}/{source_slug}/v{version}/metadata.json

Why two buckets and not one?
    - Different lifecycle: raw is immutable; simplified can be regenerated.
    - Different access patterns: simplified is served to users (CDN-friendly);
      raw is admin-only.
    - Different IAM policies: scraper Lambda writes to raw only; simplifier
      Lambda reads raw + writes simplified.
    - Different cost tiers: enable Intelligent-Tiering on raw (rarely
      re-read), keep simplified in Standard.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import boto3
import structlog
from botocore.client import Config
from botocore.exceptions import ClientError

from pipeline.settings import get_settings

log = structlog.get_logger()


def slugify(s: str) -> str:
    """Turn a source name into a filesystem-safe slug.

    'RCW 49.44.240 — Marijuana / Pre-employment Testing'
    -> 'rcw-49-44-240-marijuana-pre-employment-testing'
    """
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")[:80]


@dataclass
class RawArtifact:
    """A complete raw document — text plus optionally the original PDF/HTML."""
    jurisdiction_code: str
    source_slug: str
    version: int
    text: str
    text_key: str
    pdf_bytes: bytes | None = None
    pdf_key: str | None = None
    html_bytes: bytes | None = None
    html_key: str | None = None
    metadata: dict | None = None


@dataclass
class SimplifiedArtifact:
    jurisdiction_code: str
    source_slug: str
    raw_version: int
    simplified_version: int
    markdown_key: str
    markdown: str
    metadata: dict


class S3Store:
    def __init__(self) -> None:
        s = get_settings()
        self._s3 = boto3.client(
            "s3",
            region_name=s.aws_region,
            config=Config(retries={"max_attempts": 6, "mode": "standard"}),
        )
        self._raw_bucket = s.s3_bucket_raw
        self._simplified_bucket = s.s3_bucket_simplified

    # -------- Raw (Tier 1) --------

    def raw_text_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"raw/{jurisdiction_code}/{source_slug}/v{version}/text.txt"

    def raw_pdf_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"raw/{jurisdiction_code}/{source_slug}/v{version}/source.pdf"

    def raw_html_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"raw/{jurisdiction_code}/{source_slug}/v{version}/source.html"

    def raw_meta_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"raw/{jurisdiction_code}/{source_slug}/v{version}/metadata.json"

    def put_raw(
        self,
        *,
        jurisdiction_code: str,
        source_slug: str,
        version: int,
        text: str,
        pdf_bytes: bytes | None = None,
        html_bytes: bytes | None = None,
        metadata: dict | None = None,
    ) -> RawArtifact:
        text_key = self.raw_text_key(jurisdiction_code, source_slug, version)
        self._s3.put_object(
            Bucket=self._raw_bucket,
            Key=text_key,
            Body=text.encode("utf-8"),
            ContentType="text/plain; charset=utf-8",
        )

        pdf_key: str | None = None
        html_key: str | None = None

        if pdf_bytes:
            pdf_key = self.raw_pdf_key(jurisdiction_code, source_slug, version)
            self._s3.put_object(
                Bucket=self._raw_bucket,
                Key=pdf_key,
                Body=pdf_bytes,
                ContentType="application/pdf",
            )
        if html_bytes:
            html_key = self.raw_html_key(jurisdiction_code, source_slug, version)
            self._s3.put_object(
                Bucket=self._raw_bucket,
                Key=html_key,
                Body=html_bytes,
                ContentType="text/html; charset=utf-8",
            )

        meta = {
            "jurisdiction_code": jurisdiction_code,
            "source_slug": source_slug,
            "version": version,
            "stored_at": datetime.now(timezone.utc).isoformat(),
            **(metadata or {}),
        }
        meta_key = self.raw_meta_key(jurisdiction_code, source_slug, version)
        self._s3.put_object(
            Bucket=self._raw_bucket,
            Key=meta_key,
            Body=json.dumps(meta, indent=2).encode("utf-8"),
            ContentType="application/json",
        )

        log.info(
            "s3.raw.stored",
            jurisdiction=jurisdiction_code,
            source=source_slug,
            version=version,
            text_key=text_key,
            has_pdf=pdf_key is not None,
        )
        return RawArtifact(
            jurisdiction_code=jurisdiction_code,
            source_slug=source_slug,
            version=version,
            text=text,
            text_key=text_key,
            pdf_bytes=pdf_bytes,
            pdf_key=pdf_key,
            html_bytes=html_bytes,
            html_key=html_key,
            metadata=meta,
        )

    def get_raw_text(self, text_key: str) -> str:
        resp = self._s3.get_object(Bucket=self._raw_bucket, Key=text_key)
        return resp["Body"].read().decode("utf-8")

    def raw_exists(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._raw_bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    # -------- Simplified (Tier 2) --------

    def simplified_markdown_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"simplified/{jurisdiction_code}/{source_slug}/v{version}/brief.md"

    def simplified_meta_key(self, jurisdiction_code: str, source_slug: str, version: int) -> str:
        return f"simplified/{jurisdiction_code}/{source_slug}/v{version}/metadata.json"

    def put_simplified(
        self,
        *,
        jurisdiction_code: str,
        source_slug: str,
        simplified_version: int,
        raw_version: int,
        markdown: str,
        metadata: dict,
    ) -> SimplifiedArtifact:
        md_key = self.simplified_markdown_key(jurisdiction_code, source_slug, simplified_version)
        self._s3.put_object(
            Bucket=self._simplified_bucket,
            Key=md_key,
            Body=markdown.encode("utf-8"),
            ContentType="text/markdown; charset=utf-8",
        )

        meta = {
            "jurisdiction_code": jurisdiction_code,
            "source_slug": source_slug,
            "simplified_version": simplified_version,
            "raw_version": raw_version,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            **metadata,
        }
        meta_key = self.simplified_meta_key(jurisdiction_code, source_slug, simplified_version)
        self._s3.put_object(
            Bucket=self._simplified_bucket,
            Key=meta_key,
            Body=json.dumps(meta, indent=2).encode("utf-8"),
            ContentType="application/json",
        )

        log.info(
            "s3.simplified.stored",
            jurisdiction=jurisdiction_code,
            source=source_slug,
            simplified_version=simplified_version,
            raw_version=raw_version,
        )
        return SimplifiedArtifact(
            jurisdiction_code=jurisdiction_code,
            source_slug=source_slug,
            raw_version=raw_version,
            simplified_version=simplified_version,
            markdown_key=md_key,
            markdown=markdown,
            metadata=meta,
        )

    def get_simplified_markdown(self, key: str) -> str:
        resp = self._s3.get_object(Bucket=self._simplified_bucket, Key=key)
        return resp["Body"].read().decode("utf-8")

    def simplified_exists(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._simplified_bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    # -------- Presigned URLs for direct CDN/browser download --------

    def presign_simplified(self, key: str, ttl_seconds: int = 3600) -> str:
        return self._s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._simplified_bucket, "Key": key},
            ExpiresIn=ttl_seconds,
        )
