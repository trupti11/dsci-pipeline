"""LLM-driven simplification of legal text -> structured layman markdown.

The result tracks input/output token counts and approximate USD cost so the
calling Lambda can write that data into the simplified_documents row for
billing / monitoring.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import structlog
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from pipeline.settings import get_settings

log = structlog.get_logger()

SYSTEM_PROMPT = """You are a compliance writer who turns dense U.S. drug-and-alcohol
testing law into plain-English briefs for HR managers, drivers, and small-business
owners who are not lawyers.

YOUR JOB: rewrite the source text into a layman-readable markdown brief that
preserves every legally significant detail. The brief will be reviewed by a
licensed compliance professional before publication.

NON-NEGOTIABLE RULES:
1. Preserve every numeric threshold exactly (cutoff levels in ng/mL,
   blood-alcohol concentrations, random-testing rates, time windows for
   post-accident testing, retest deadlines).
2. Preserve every statute and regulation citation in the form the source uses.
3. Preserve every agency, role, and entity name (MRO, SAP, DER, DOT, FMCSA, etc.)
   with a short parenthetical definition on first mention.
4. Do not invent facts. If something is ambiguous, write "the statute does not
   specify" rather than guessing.
5. Do not give legal advice. End the brief with the disclaimer line below.
6. Write at roughly an 8th-grade reading level. Short sentences. Active voice.

REQUIRED OUTPUT STRUCTURE (use these exact h1 headings):

# TL;DR
Two or three sentences. What this law does, who it covers.

# Who this applies to
Bulleted list. Be specific about employer size, industry, and employee type.

# What employers must do
Bulleted list. Include thresholds, timelines, required documentation.
Cite the relevant section after each bullet.

# What employees should know
Bulleted list of employee rights, testing scenarios, consequences.

# Penalties for non-compliance
What can happen to an employer who violates this.

# Important caveats
Conflicts with other laws (federal preemption, ADA, cannabis state laws),
common misconceptions, recent court decisions if mentioned in source.

# Citations
Bulleted list of every statute, regulation, or case cited in the source.

---
This brief is informational and is not legal advice."""


CHANGE_SUMMARY_SYSTEM_PROMPT = """You are reading a unified diff between two
versions of a U.S. drug-and-alcohol testing statute or regulation. Summarize
what materially changed for employers and employees.

Output a markdown bulleted list. Group changes into:
**Substantive changes** (changes that alter what someone must do or what is allowed)
**Clarifying changes** (rewording, renumbering, cross-reference updates)
**No material change** (only if the diff is purely cosmetic)

For each substantive change, state the OLD rule and the NEW rule. Cite the
section number. Do not editorialize."""


# Approximate USD per 1M tokens.
# Anthropic Claude Haiku 4.5 (2025-10-01): $1.00 input / $5.00 output (use real values from docs)
# Anthropic Claude Opus 4.7: ~$15 input / $75 output (rough estimate; verify)
# OpenAI gpt-4o-mini: $0.15 input / $0.60 output
_PRICE_TABLE = {
    "claude-haiku-4-5-20251001": (1.00, 5.00),
    "claude-opus-4-7": (15.00, 75.00),
    "claude-opus-4-6": (15.00, 75.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
}


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    in_per_m, out_per_m = _PRICE_TABLE.get(model, (3.0, 15.0))
    return round((input_tokens / 1_000_000) * in_per_m + (output_tokens / 1_000_000) * out_per_m, 6)


@dataclass
class SimplificationResult:
    plain_language_markdown: str
    key_changes_from_previous: str | None
    model: str
    provider: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    input_chars: int
    output_chars: int


_ONE_SHOT_CAP = 120_000


def _anthropic() -> AsyncAnthropic:
    s = get_settings()
    if not s.anthropic_api_key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    return AsyncAnthropic(api_key=s.anthropic_api_key)


def _openai() -> AsyncOpenAI:
    s = get_settings()
    if not s.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    return AsyncOpenAI(api_key=s.openai_api_key)


async def simplify(
    *,
    source_text: str,
    jurisdiction_name: str,
    source_title: str,
    previous_diff: str | None = None,
) -> SimplificationResult:
    s = get_settings()
    accum_in = 0
    accum_out = 0

    if len(source_text) <= _ONE_SHOT_CAP:
        body, t_in, t_out = await _simplify_one_shot(source_text, jurisdiction_name, source_title)
        accum_in += t_in
        accum_out += t_out
    else:
        body, t_in, t_out = await _simplify_map_reduce(source_text, jurisdiction_name, source_title)
        accum_in += t_in
        accum_out += t_out

    change_summary: str | None = None
    if previous_diff:
        change_summary, t_in2, t_out2 = await _summarize_changes(previous_diff, jurisdiction_name)
        accum_in += t_in2
        accum_out += t_out2

    cost = estimate_cost_usd(s.simplifier_model, accum_in, accum_out)
    return SimplificationResult(
        plain_language_markdown=body,
        key_changes_from_previous=change_summary,
        model=s.simplifier_model,
        provider=s.simplifier_provider,
        input_tokens=accum_in,
        output_tokens=accum_out,
        cost_usd=cost,
        input_chars=len(source_text),
        output_chars=len(body),
    )


async def _simplify_one_shot(text: str, jurisdiction: str, source_title: str) -> tuple[str, int, int]:
    s = get_settings()
    user_msg = (
        f"Jurisdiction: {jurisdiction}\nSource: {source_title}\n\n"
        f"SOURCE TEXT:\n---\n{text}\n---\n\nProduce the simplified brief now."
    )

    if s.simplifier_provider == "anthropic":
        client = _anthropic()
        resp = await client.messages.create(
            model=s.simplifier_model,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_msg}],
        )
        parts = [b.text for b in resp.content if hasattr(b, "text")]
        return "\n".join(parts), resp.usage.input_tokens, resp.usage.output_tokens

    client = _openai()
    resp = await client.chat.completions.create(
        model=s.simplifier_model,
        max_tokens=4096,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
    )
    return (
        resp.choices[0].message.content or "",
        resp.usage.prompt_tokens if resp.usage else 0,
        resp.usage.completion_tokens if resp.usage else 0,
    )


async def _simplify_map_reduce(text: str, jurisdiction: str, source_title: str) -> tuple[str, int, int]:
    chunks = _split_for_map_reduce(text, _ONE_SHOT_CAP - 5_000)
    log.info("simplify.map_reduce.chunks", count=len(chunks), source=source_title)

    results = await asyncio.gather(*[
        _simplify_one_shot(c, jurisdiction, f"{source_title} (part {i + 1}/{len(chunks)})")
        for i, c in enumerate(chunks)
    ])
    partials = [r[0] for r in results]
    in_tokens = sum(r[1] for r in results)
    out_tokens = sum(r[2] for r in results)

    merge_msg = (
        f"You produced {len(partials)} partial briefs for different sections of "
        f"{source_title} ({jurisdiction}). Merge them into ONE final brief that "
        f"follows the required structure. Eliminate duplication. Preserve every "
        f"unique threshold and citation across all partials.\n\n"
        + "\n\n=== PARTIAL ===\n\n".join(partials)
    )
    final, in2, out2 = await _simplify_one_shot(merge_msg, jurisdiction, source_title)
    return final, in_tokens + in2, out_tokens + out2


def _split_for_map_reduce(text: str, max_chars: int) -> list[str]:
    paragraphs = text.split("\n\n")
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for p in paragraphs:
        plen = len(p) + 2
        if current_len + plen > max_chars and current:
            chunks.append("\n\n".join(current))
            current = [p]
            current_len = plen
        else:
            current.append(p)
            current_len += plen
    if current:
        chunks.append("\n\n".join(current))
    return chunks


async def _summarize_changes(diff: str, jurisdiction: str) -> tuple[str, int, int]:
    s = get_settings()
    user_msg = (
        f"Jurisdiction: {jurisdiction}\n\nUNIFIED DIFF:\n---\n{diff}\n---\n\n"
        f"Summarize the changes per the system instructions."
    )

    if s.simplifier_provider == "anthropic":
        client = _anthropic()
        resp = await client.messages.create(
            model=s.simplifier_model,
            max_tokens=2048,
            system=CHANGE_SUMMARY_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_msg}],
        )
        parts = [b.text for b in resp.content if hasattr(b, "text")]
        return "\n".join(parts), resp.usage.input_tokens, resp.usage.output_tokens

    client = _openai()
    resp = await client.chat.completions.create(
        model=s.simplifier_model,
        max_tokens=2048,
        messages=[
            {"role": "system", "content": CHANGE_SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
    )
    return (
        resp.choices[0].message.content or "",
        resp.usage.prompt_tokens if resp.usage else 0,
        resp.usage.completion_tokens if resp.usage else 0,
    )
