# DSCIai Compliance Pipeline (Phase 2 — Lazy Two-Tier Architecture)

Python pipeline that:
1. **Scrapes** federal + state drug-and-alcohol-testing laws from authoritative sources, once per version, into an S3 raw-document store.
2. **Simplifies on demand** — when the website's RAG chatbot or webstore download surfaces a raw document, the Lambda simplifier produces a layman markdown brief, embeds it, and writes it to the simplified-document store.
3. **Pseudo-caches** simplified briefs against the raw-document version: when the raw doc changes, the cached simplification is automatically marked stale by a DB trigger, and the next user request triggers a re-simplification (with a change-summary block).

The website is a separate Lovable project; this pipeline communicates with it through the shared Supabase project from Phase 1.

---

## Architecture

```
                          ┌──────────────────────┐
   (cron daily/weekly) ──▶│   Scraper Lambda     │
                          │   (no LLM calls)     │
                          └───────────┬──────────┘
                                      │
                          ┌───────────┴──────────┐
                          ▼                      ▼
                  ┌──────────────┐       ┌──────────────┐
                  │ S3 raw-docs  │       │ Supabase DB  │
                  │ (Tier 1)     │       │ raw_documents│
                  └──────────────┘       └──────────────┘
                                                 │
                                                 │ DB trigger marks
                                                 │ cached simplifications
                                                 │ stale on new version
                                                 ▼
                                         ┌──────────────┐
                                         │ simplified_  │
                                         │ documents    │
                                         │ (Tier 2 meta)│
                                         └──────────────┘
                                                 ▲
                                                 │
   User on website ──▶ Supabase Edge Fn ──▶ Simplifier Lambda
   (chatbot or                             (runs LLM only on
    webstore)                              cache miss)
                                                 │
                                                 ▼
                                         ┌──────────────┐
                                         │ S3 simplified│
                                         │ -docs (Tier 2│
                                         │  content)    │
                                         └──────────────┘
```

**Key property:** the LLM only runs when a user actually requests a document, and only when there is no current simplified version for the current raw version. This minimizes the cost of Anthropic / OpenAI API usage.

---

## Quick start

### 1. Run the SQL schema additions

In Supabase Dashboard -> SQL Editor, paste and run `sql/phase2_v2_schema.sql`. This adds `raw_documents`, `simplified_documents`, `doc_chunks`, `pipeline_events`, the `invalidate_old_simplifications` trigger, the `current_document_state` view, the `match_doc_chunks` RPC, and RLS policies.

### 2. Set up environment

```bash
git clone <repo> dsci-pipeline
cd dsci-pipeline
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in .env with your real values
```

### 3. AWS deployment

Follow `deploy/aws_setup_guide.md` start to finish. The guide assumes you've already deployed the Phase 1 schema to Supabase.

### 4. Initial scrape

After AWS is set up, kick off the first run (see Part 10 of the AWS guide). Expect 30-60 minutes for the full federal + state scrape, costing under $1 in AWS compute. No LLM cost yet — that comes only when documents are requested.

### 5. Connect the website

Deploy `deploy/supabase_edge_function_request_simplified_doc.ts` to Supabase. Point the Lovable webstore + chatbot at the edge function. From the user's perspective:

- First time someone asks the chatbot about FMCSA 49 CFR 382:
  - Edge function notices no current simplification exists.
  - It invokes the simplifier Lambda.
  - Lambda returns "generating, retry in 30-60 seconds."
  - Chatbot UI shows a spinner / "preparing brief" message.
  - User refreshes, brief is ready (and now cached for everyone else).

- Subsequent requests for the same brief:
  - Edge function returns the cached brief immediately. **No LLM cost.**

---

## Sources

`config/sources.yaml` — 51 jurisdictions (50 states + DC + federal agencies). For each state we wire up: the codified statute URL, an OpenStates query for active bills, and a LegiScan query for cross-reference. Federal sources hit the eCFR XML API + govinfo.gov PDF archives.

**Free APIs (all integrated):**
- eCFR — no auth, generous
- Federal Register — no auth
- OpenStates v3 — free key, 500 requests/day
- LegiScan — free 30K queries/month
- CourtListener — free key (still adding case law extraction; stub in place)

**Paid APIs (configured but inactive unless you have a contract):**
- Westlaw / Thomson Reuters Legal API — enterprise contract required. Pricing starts ~$78-381/mo for individual Westlaw seats; commercial API contracts are typically thousands per month, negotiated through enterprise sales. Set `WESTLAW_API_KEY` to activate the Westlaw entries in `sources.yaml`.

---

## Local development

```bash
# Run scraper locally (talks to AWS S3 via your IAM credentials)
python -m jobs.scheduled_scraper --jurisdictions FMCSA DOT_general

# Test simplifier on a specific raw_document_id
python -m jobs.manual_simplify --raw-id <uuid-from-supabase>

# Dry run (no S3 writes, no DB writes)
DRY_RUN=true python -m jobs.scheduled_scraper --jurisdictions WA
```

---

## Project layout

```
dsci_pipeline/
├── README.md                       # this file
├── requirements.txt
├── .env.example
├── config/
│   └── sources.yaml                # complete 51-jurisdiction registry
├── sql/
│   └── phase2_v2_schema.sql        # run this in Supabase SQL editor
├── pipeline/
│   ├── settings.py                 # pydantic env loader
│   ├── fetcher.py                  # async HTTP w/ retries
│   ├── extractors.py               # PDF/HTML/XML -> text
│   ├── change_detector.py          # hashing + unified diff
│   ├── ecfr_client.py              # eCFR API (no auth)
│   ├── federal_register.py         # Federal Register API (no auth)
│   ├── openstates_client.py        # OpenStates v3
│   ├── legiscan_client.py          # LegiScan (free + paid tiers)
│   ├── simplifier.py               # Claude prompts + map-reduce
│   ├── chunker.py                  # heading-aware markdown chunks
│   ├── embedder.py                 # OpenAI text-embedding-3-small
│   ├── storage.py                  # S3 abstraction (two buckets)
│   ├── database.py                 # Supabase v2 schema client
│   ├── orchestrator.py             # SCRAPER ONLY — no LLM calls
│   └── lazy_simplifier.py          # ON-DEMAND — called by simplifier Lambda
├── jobs/
│   ├── scheduled_scraper.py        # local entrypoint for scraper
│   ├── manual_simplify.py          # local entrypoint for simplifier
│   ├── lambda_scraper.py           # AWS Lambda handler — scraper
│   └── lambda_simplifier.py        # AWS Lambda handler — simplifier
└── deploy/
    ├── Dockerfile.scraper          # container image for scraper Lambda
    ├── Dockerfile.simplifier       # container image for simplifier Lambda
    ├── aws_setup_guide.md          # DETAILED step-by-step AWS deployment
    └── supabase_edge_function_request_simplified_doc.ts  # website -> Lambda bridge
```

---

## Cost summary

Steady state (~30 doc changes/month, ~50 simplifications/month):

- AWS infrastructure: **~$5-10/mo** (Lambda + S3 + API Gateway + secrets)
- Anthropic Claude Haiku 4.5 (lazy simplifications): **~$15-30/mo**
- OpenAI embeddings: **~$1/mo**

**Total: ~$25-40/mo steady state.** First-month one-time initial scrape adds ~$50-200 depending on how many docs get simplified during the seed.

The lazy architecture means you pay LLM costs only for documents users actually look at. If 60% of the corpus never gets queried, you save 60% of what an eager-simplification pipeline would cost.

---

## What's NOT in this version

- **OCR for scanned PDFs.** A few state statutes are scanned image PDFs. The extractor flags these (`likely_scanned: true`) and skips. Add Tesseract or AWS Textract when you hit one that matters.
- **Case law deep integration.** CourtListener is wired in as a source kind but the client stub needs fleshing out (one async class similar to `legiscan_client.py`). Add when you're ready to ingest case law alongside statutes.
- **Phase 3 (RAG chatbot).** That's another Lovable prompt — it consumes the `match_doc_chunks` RPC defined in the schema. Ask when you're ready.
