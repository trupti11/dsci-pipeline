// supabase/functions/request_simplified_doc/index.ts
//
// Edge function called by the Lovable website when:
//   1. A user requests a download from the webstore.
//   2. The RAG chatbot finds a relevant raw_document but no current
//      simplified version exists.
//
// Flow:
//   1. Receive { jurisdiction_code, source_url, triggered_by } from the website.
//   2. Look up raw_documents (current=true) for that pair.
//   3. Look up simplified_documents (current=true) for that raw doc.
//   4. If current simplified is approved -> return its presigned S3 URL.
//   5. Otherwise -> POST to the AWS simplifier Lambda via API Gateway URL.
//      The Lambda will write a 'pending_review' row; the website should
//      tell the user "your brief is being prepared, refresh in 30-60s."
//
// Deploy:
//   supabase functions deploy request_simplified_doc --no-verify-jwt
//
// Secrets (set with `supabase secrets set ...`):
//   SIMPLIFIER_LAMBDA_URL   = https://abc123.execute-api.us-west-2.amazonaws.com/prod/simplify
//   SIMPLIFIER_API_KEY      = <shared-secret HMAC key from API Gateway>

// deno-lint-ignore-file no-explicit-any
import { serve } from "https://deno.land/std@0.224.0/http/server.ts";
import { createClient } from "https://esm.sh/@supabase/supabase-js@2";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SUPABASE_SERVICE_ROLE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const SIMPLIFIER_LAMBDA_URL = Deno.env.get("SIMPLIFIER_LAMBDA_URL")!;
const SIMPLIFIER_API_KEY = Deno.env.get("SIMPLIFIER_API_KEY")!;

const supa = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY);

serve(async (req) => {
  if (req.method !== "POST") {
    return new Response("Method not allowed", { status: 405 });
  }

  const { jurisdiction_code, source_url, triggered_by } = await req.json();
  if (!jurisdiction_code || !source_url) {
    return new Response(
      JSON.stringify({ error: "jurisdiction_code and source_url required" }),
      { status: 400, headers: { "Content-Type": "application/json" } }
    );
  }

  // 1. Look up the current state of this (jurisdiction, source).
  const { data: state, error: stateErr } = await supa
    .from("current_document_state")
    .select("*")
    .eq("jurisdiction_code", jurisdiction_code)
    .eq("source_url", source_url)
    .limit(1)
    .maybeSingle();

  if (stateErr || !state) {
    return new Response(
      JSON.stringify({ error: "no raw document found for this source" }),
      { status: 404, headers: { "Content-Type": "application/json" } }
    );
  }

  // 2. If we already have a fresh approved simplified version -> return it.
  if (state.cache_state === "fresh" && state.s3_markdown_key) {
    return new Response(
      JSON.stringify({
        status: "ready",
        simplified_document_id: state.simplified_document_id,
        // Frontend hits a separate /download endpoint that streams from S3
        // via another edge function, or you can return a presigned URL
        // directly if the Lambda issues one. For now: signal ready.
        s3_markdown_key: state.s3_markdown_key,
      }),
      { headers: { "Content-Type": "application/json" } }
    );
  }

  // 3. If a generation is already in flight -> tell the user to poll.
  if (state.cache_state === "generating") {
    return new Response(
      JSON.stringify({
        status: "generating",
        simplified_document_id: state.simplified_document_id,
        message: "Brief is being generated; please retry in 30-60 seconds.",
      }),
      { status: 202, headers: { "Content-Type": "application/json" } }
    );
  }

  // 4. Otherwise -> invoke the simplifier Lambda to start generation.
  const lambdaResp = await fetch(SIMPLIFIER_LAMBDA_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-api-key": SIMPLIFIER_API_KEY,
    },
    body: JSON.stringify({
      raw_document_id: state.raw_document_id,
      triggered_by: triggered_by || "webstore_download",
    }),
  });

  const lambdaJson = await lambdaResp.json();
  return new Response(
    JSON.stringify({
      status: lambdaJson.status === "approved" ? "ready" : "generating",
      ...lambdaJson,
    }),
    {
      status: lambdaResp.ok ? 200 : 502,
      headers: { "Content-Type": "application/json" },
    }
  );
});
