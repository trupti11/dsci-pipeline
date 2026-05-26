-- =============================================================================
-- DSCIai Phase 2 v2 — Schema additions for lazy two-tier document architecture
-- =============================================================================
--
-- Run this in your Supabase project's SQL Editor AFTER the Phase 1 schema.
-- Safe to re-run (uses IF NOT EXISTS).
--
-- The new architecture:
--   raw_documents       = Tier 1. Scraped from origin once per version.
--                         Content lives in S3 / Supabase Storage.
--   simplified_documents = Tier 2. Generated lazily on first access.
--                          Re-generated only when the underlying raw doc
--                          changes (version mismatch).
--
-- The original Phase 1 tables (source_documents, simplified_briefs) are
-- KEPT for backward compatibility but new pipeline writes go to the new
-- tables. The Phase 1 admin review UI can be pointed at the new tables
-- via the views at the bottom of this file.
-- =============================================================================

create extension if not exists vector;
create extension if not exists pgcrypto;  -- for gen_random_uuid


-- =============================================================================
-- TIER 1 — raw_documents (the originals, downloaded once per version)
-- =============================================================================

create table if not exists raw_documents (
    id                     uuid primary key default gen_random_uuid(),
    jurisdiction_id        uuid not null references jurisdictions(id) on delete restrict,
    source_name            text not null,
    source_url             text not null,
    source_kind            text not null,                  -- ecfr_part | pdf_direct | html_scrape | openstates | legiscan | federal_register | courtlistener | westlaw
    content_hash           text not null,                  -- sha256 of normalized text
    version                int not null default 1,         -- monotonic per (jurisdiction_id, source_url)
    parent_document_id     uuid references raw_documents(id),
    s3_raw_text_key        text,                            -- e.g. raw/FMCSA/49cfr382/v3/text.txt
    s3_raw_pdf_key         text,                            -- e.g. raw/FMCSA/49cfr382/v3/source.pdf
    char_count             int,
    page_count             int,
    is_current             boolean not null default true,
    fetched_at             timestamptz not null default now(),
    -- A given (jurisdiction, source_url, content_hash) tuple is unique.
    -- This is what makes "fetch once unless changed" possible.
    constraint raw_documents_unique_content unique (jurisdiction_id, source_url, content_hash)
);

create index if not exists idx_raw_documents_juris_url_current
    on raw_documents (jurisdiction_id, source_url) where is_current;

create index if not exists idx_raw_documents_status
    on raw_documents (is_current, fetched_at desc);


-- =============================================================================
-- TIER 2 — simplified_documents (generated on demand)
-- =============================================================================

create table if not exists simplified_documents (
    id                          uuid primary key default gen_random_uuid(),
    raw_document_id             uuid not null references raw_documents(id) on delete cascade,
    s3_markdown_key             text not null,
    version                     int not null default 1,
    model_name                  text not null,
    model_provider              text not null,             -- anthropic | openai
    key_changes_from_previous   text,
    status                      text not null
        check (status in ('generating', 'pending_review', 'approved', 'rejected', 'superseded'))
        default 'generating',
    reviewer_id                 uuid,
    reviewer_notes              text,
    approved_at                 timestamptz,
    superseded_at               timestamptz,
    is_current                  boolean not null default true,
    input_tokens                int,
    output_tokens               int,
    cost_usd                    numeric(10,4),
    triggered_by                text                         -- chatbot_query | webstore_download | manual_trigger | scheduled
        check (triggered_by in ('chatbot_query', 'webstore_download', 'manual_trigger', 'scheduled', 'invalidation')),
    generated_at                timestamptz not null default now()
);

create index if not exists idx_simplified_docs_raw
    on simplified_documents (raw_document_id, is_current);

create index if not exists idx_simplified_docs_status
    on simplified_documents (status, generated_at desc);


-- =============================================================================
-- VECTOR CHUNKS — embeddings for RAG retrieval
-- =============================================================================

create table if not exists doc_chunks (
    id                       uuid primary key default gen_random_uuid(),
    simplified_document_id   uuid not null references simplified_documents(id) on delete cascade,
    chunk_text               text not null,
    chunk_index              int not null,
    heading_path             text,
    token_count              int,
    embedding                vector(1536) not null
);

create index if not exists idx_doc_chunks_ivfflat
    on doc_chunks using ivfflat (embedding vector_cosine_ops) with (lists = 100);

create index if not exists idx_doc_chunks_simplified
    on doc_chunks (simplified_document_id);


-- =============================================================================
-- COST + EVENT LOG
-- =============================================================================

create table if not exists pipeline_events (
    id           uuid primary key default gen_random_uuid(),
    event_type   text not null,                              -- fetch | simplify | embed | invalidate | error
    jurisdiction_code text,
    source_url   text,
    raw_document_id uuid,
    simplified_document_id uuid,
    payload      jsonb,
    cost_usd     numeric(10,4),
    duration_ms  int,
    created_at   timestamptz not null default now()
);

create index if not exists idx_events_type_date on pipeline_events (event_type, created_at desc);
create index if not exists idx_events_jurisdiction on pipeline_events (jurisdiction_code);


-- =============================================================================
-- INVALIDATION TRIGGER
-- When a new version of a raw_document is inserted with is_current=true,
-- mark all simplified_documents for the previous raw_documents as 'superseded'
-- and is_current=false. The next user request will trigger re-simplification.
-- =============================================================================

create or replace function invalidate_old_simplifications()
returns trigger
language plpgsql
as $$
begin
    if new.is_current = true then
        update raw_documents
            set is_current = false
            where jurisdiction_id = new.jurisdiction_id
              and source_url = new.source_url
              and id != new.id
              and is_current = true;

        update simplified_documents sd
            set status = 'superseded',
                is_current = false,
                superseded_at = now()
            from raw_documents rd
            where sd.raw_document_id = rd.id
              and rd.jurisdiction_id = new.jurisdiction_id
              and rd.source_url = new.source_url
              and rd.id != new.id
              and sd.is_current = true;
    end if;
    return new;
end;
$$;

drop trigger if exists raw_document_inserted on raw_documents;
create trigger raw_document_inserted
    after insert on raw_documents
    for each row
    execute function invalidate_old_simplifications();


-- =============================================================================
-- VIEW — what the public website should query
-- One row per (jurisdiction, source_url) showing the current state.
-- =============================================================================

create or replace view current_document_state as
select
    j.code             as jurisdiction_code,
    j.name             as jurisdiction_name,
    j.type             as jurisdiction_type,
    rd.id              as raw_document_id,
    rd.source_name,
    rd.source_url,
    rd.source_kind,
    rd.version         as raw_version,
    rd.fetched_at      as raw_fetched_at,
    rd.char_count,
    rd.page_count,
    sd.id              as simplified_document_id,
    sd.status          as simplified_status,
    sd.version         as simplified_version,
    sd.approved_at     as simplified_approved_at,
    sd.s3_markdown_key,
    sd.model_name,
    case
        when sd.id is null then 'never_simplified'
        when sd.status = 'approved' and sd.is_current then 'fresh'
        when sd.status = 'pending_review' and sd.is_current then 'pending_review'
        when sd.status = 'generating' and sd.is_current then 'generating'
        when sd.status = 'superseded' then 'stale'
        when sd.status = 'rejected' then 'rejected'
        else 'unknown'
    end                as cache_state
from raw_documents rd
join jurisdictions j on j.id = rd.jurisdiction_id
left join lateral (
    select * from simplified_documents
    where raw_document_id = rd.id
    order by version desc
    limit 1
) sd on true
where rd.is_current;


-- =============================================================================
-- RLS — assumes Phase 1 helper functions exist (is_admin(), etc.)
-- =============================================================================

alter table raw_documents enable row level security;
alter table simplified_documents enable row level security;
alter table doc_chunks enable row level security;
alter table pipeline_events enable row level security;

-- raw_documents: admins read all; everyone else nothing (raw text is not public)
drop policy if exists raw_documents_admin_all on raw_documents;
create policy raw_documents_admin_all on raw_documents
    for all using (auth.role() = 'service_role' or coalesce(is_admin(), false));

-- simplified_documents: admins read all; public reads only approved+current
drop policy if exists simplified_documents_admin_all on simplified_documents;
create policy simplified_documents_admin_all on simplified_documents
    for all using (auth.role() = 'service_role' or coalesce(is_admin(), false));

drop policy if exists simplified_documents_public_read on simplified_documents;
create policy simplified_documents_public_read on simplified_documents
    for select using (status = 'approved' and is_current = true);

-- doc_chunks: same as simplified_documents
drop policy if exists doc_chunks_admin_all on doc_chunks;
create policy doc_chunks_admin_all on doc_chunks
    for all using (auth.role() = 'service_role' or coalesce(is_admin(), false));

drop policy if exists doc_chunks_public_read on doc_chunks;
create policy doc_chunks_public_read on doc_chunks
    for select using (
        exists (
            select 1 from simplified_documents sd
            where sd.id = doc_chunks.simplified_document_id
              and sd.status = 'approved'
              and sd.is_current = true
        )
    );

-- pipeline_events: admins only
drop policy if exists pipeline_events_admin on pipeline_events;
create policy pipeline_events_admin on pipeline_events
    for all using (auth.role() = 'service_role' or coalesce(is_admin(), false));


-- =============================================================================
-- pgvector similarity search RPC for the RAG chatbot (used in Phase 3)
-- =============================================================================

create or replace function match_doc_chunks(
    query_embedding vector(1536),
    match_count int default 8,
    jurisdiction_filter text default null
)
returns table (
    chunk_id uuid,
    simplified_document_id uuid,
    chunk_text text,
    heading_path text,
    similarity float,
    jurisdiction_code text,
    source_name text,
    source_url text
)
language sql
stable
as $$
    select
        dc.id              as chunk_id,
        dc.simplified_document_id,
        dc.chunk_text,
        dc.heading_path,
        1 - (dc.embedding <=> query_embedding) as similarity,
        j.code             as jurisdiction_code,
        rd.source_name,
        rd.source_url
    from doc_chunks dc
    join simplified_documents sd on sd.id = dc.simplified_document_id
    join raw_documents rd        on rd.id = sd.raw_document_id
    join jurisdictions j         on j.id  = rd.jurisdiction_id
    where sd.status = 'approved'
      and sd.is_current = true
      and (jurisdiction_filter is null or j.code = jurisdiction_filter)
    order by dc.embedding <=> query_embedding
    limit match_count
$$;
