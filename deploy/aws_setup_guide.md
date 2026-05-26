# AWS Deployment Guide — DSCIai Lazy Two-Tier Pipeline

This is a step-by-step manual setup. Follow it once to stand up the
infrastructure. After you've done it manually and verified it works, you can
codify the same setup in Terraform (skeleton in `deploy/terraform/`) for
reproducibility.

## What we're building

```
                          (daily / weekly cron)
                                  │
                                  ▼
    ┌─────────────────┐    ┌──────────────────┐    ┌──────────────────┐
    │ EventBridge     │───▶│ Scraper Lambda   │───▶│ S3: raw-docs     │
    │ Scheduled Rules │    │ (container)      │    │ (Tier 1 store)   │
    └─────────────────┘    └──────────────────┘    └──────────────────┘
                                  │                          │
                                  ▼                          │
                           ┌──────────────┐                  │
                           │ Supabase DB  │◀─────────────────┘
                           │ raw_documents│
                           │ (metadata +  │
                           │  invalidation│
                           │  trigger)    │
                           └──────────────┘
                                  ▲
                                  │ (DB row insert
                                  │  triggers invalidation
                                  │  of cached simplifications)
                                  │
                                  │
    ┌──────────────────┐         │
    │ User on website  │         │
    │ (chatbot or      │         │
    │  webstore)       │         │
    └──────────────────┘         │
            │                    │
            ▼                    │
    ┌──────────────────┐         │
    │ Supabase Edge Fn │         │
    │ request_         │         │
    │ simplified_doc   │         │
    └──────────────────┘         │
            │                    │
            ▼                    │
    ┌──────────────────┐    ┌──────────────────┐    ┌──────────────────┐
    │ API Gateway      │───▶│ Simplifier       │───▶│ S3: simplified-  │
    │ POST /simplify   │    │ Lambda           │    │ docs (Tier 2)    │
    └──────────────────┘    │ (container)      │    │                  │
                            └──────────────────┘    └──────────────────┘
                                  │
                                  ▼
                           ┌──────────────┐
                           │ Supabase DB  │
                           │ simplified_  │
                           │ documents +  │
                           │ doc_chunks   │
                           └──────────────┘
```

## Prerequisites

- AWS account with billing enabled (~$25-40/mo expected after first month)
- Local AWS CLI installed and configured (`aws configure`)
- Local Docker installed (for building Lambda container images)
- A Supabase project from Phase 1, with the `phase2_v2_schema.sql` already run
- API keys ready: Anthropic, OpenAI, OpenStates, LegiScan, CourtListener

Choose a region close to you. The user prefs in this project default to
**`us-west-2`** (Oregon) — fine for Bothell, WA.

---

## Part 1 — Create the two S3 buckets

```bash
# Set vars once
export AWS_REGION=us-west-2
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export RAW_BUCKET=dsci-raw-docs-${ACCOUNT_ID}
export SIMPLIFIED_BUCKET=dsci-simplified-docs-${ACCOUNT_ID}

# Append account ID to the bucket names so they're globally unique.
```

### Create raw-docs bucket (versioned, intelligent-tiering for cost)

```bash
aws s3api create-bucket \
  --bucket $RAW_BUCKET \
  --region $AWS_REGION \
  --create-bucket-configuration LocationConstraint=$AWS_REGION

aws s3api put-bucket-versioning \
  --bucket $RAW_BUCKET \
  --versioning-configuration Status=Enabled

aws s3api put-bucket-encryption \
  --bucket $RAW_BUCKET \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

aws s3api put-public-access-block \
  --bucket $RAW_BUCKET \
  --public-access-block-configuration \
  "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"

# Move objects older than 90 days to Intelligent-Tiering (saves on rarely
# re-read raw text)
cat > /tmp/lifecycle.json <<'EOF'
{
  "Rules": [{
    "ID": "MoveToIntelligentTiering",
    "Status": "Enabled",
    "Filter": {"Prefix": "raw/"},
    "Transitions": [{"Days": 90, "StorageClass": "INTELLIGENT_TIERING"}]
  }]
}
EOF
aws s3api put-bucket-lifecycle-configuration \
  --bucket $RAW_BUCKET \
  --lifecycle-configuration file:///tmp/lifecycle.json
```

### Create simplified-docs bucket (versioned, no tiering — frequently read)

```bash
aws s3api create-bucket \
  --bucket $SIMPLIFIED_BUCKET \
  --region $AWS_REGION \
  --create-bucket-configuration LocationConstraint=$AWS_REGION

aws s3api put-bucket-versioning \
  --bucket $SIMPLIFIED_BUCKET \
  --versioning-configuration Status=Enabled

aws s3api put-bucket-encryption \
  --bucket $SIMPLIFIED_BUCKET \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

aws s3api put-public-access-block \
  --bucket $SIMPLIFIED_BUCKET \
  --public-access-block-configuration \
  "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
```

### Add CORS to simplified bucket (so the website can fetch presigned URLs)

```bash
cat > /tmp/cors.json <<'EOF'
{
  "CORSRules": [{
    "AllowedHeaders": ["*"],
    "AllowedMethods": ["GET", "HEAD"],
    "AllowedOrigins": [
      "https://dsci-ai.lovable.app",
      "https://www.your-prod-domain.com"
    ],
    "ExposeHeaders": ["ETag", "Content-Length"],
    "MaxAgeSeconds": 3600
  }]
}
EOF
aws s3api put-bucket-cors \
  --bucket $SIMPLIFIED_BUCKET \
  --cors-configuration file:///tmp/cors.json
```

---

## Part 2 — Store secrets in AWS Secrets Manager

You'll want these accessible from both Lambdas. One secret per logical
group is fine.

```bash
# Bundle the keys into one JSON secret
aws secretsmanager create-secret \
  --name dsci-pipeline-keys \
  --description "API keys for DSCIai pipeline" \
  --secret-string '{
    "SUPABASE_URL":"https://YOUR-PROJECT.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY":"eyJhbG...",
    "ANTHROPIC_API_KEY":"sk-ant-...",
    "OPENAI_API_KEY":"sk-...",
    "OPENSTATES_API_KEY":"...",
    "LEGISCAN_API_KEY":"...",
    "COURTLISTENER_API_KEY":""
  }'

# Note the ARN; Lambda will reference it via env var template or direct API call.
```

To rotate keys later, use `aws secretsmanager update-secret`.

---

## Part 3 — Create IAM roles

### 3a. Scraper Lambda execution role

```bash
cat > /tmp/scraper-trust.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole"
  }]
}
EOF
aws iam create-role \
  --role-name dsci-scraper-lambda-role \
  --assume-role-policy-document file:///tmp/scraper-trust.json

# Basic Lambda logs
aws iam attach-role-policy \
  --role-name dsci-scraper-lambda-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

# S3: write to raw bucket only
cat > /tmp/scraper-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:HeadObject"],
      "Resource": "arn:aws:s3:::${RAW_BUCKET}/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::${RAW_BUCKET}"
    },
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:${AWS_REGION}:${ACCOUNT_ID}:secret:dsci-pipeline-keys*"
    }
  ]
}
EOF
aws iam put-role-policy \
  --role-name dsci-scraper-lambda-role \
  --policy-name dsci-scraper-policy \
  --policy-document file:///tmp/scraper-policy.json
```

### 3b. Simplifier Lambda execution role

```bash
aws iam create-role \
  --role-name dsci-simplifier-lambda-role \
  --assume-role-policy-document file:///tmp/scraper-trust.json  # same trust

aws iam attach-role-policy \
  --role-name dsci-simplifier-lambda-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

cat > /tmp/simplifier-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:HeadObject"],
      "Resource": "arn:aws:s3:::${RAW_BUCKET}/*"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:HeadObject"],
      "Resource": "arn:aws:s3:::${SIMPLIFIED_BUCKET}/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": [
        "arn:aws:s3:::${RAW_BUCKET}",
        "arn:aws:s3:::${SIMPLIFIED_BUCKET}"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:${AWS_REGION}:${ACCOUNT_ID}:secret:dsci-pipeline-keys*"
    }
  ]
}
EOF
aws iam put-role-policy \
  --role-name dsci-simplifier-lambda-role \
  --policy-name dsci-simplifier-policy \
  --policy-document file:///tmp/simplifier-policy.json
```

---

## Part 4 — Build & push container images to ECR

```bash
# Create two ECR repos
aws ecr create-repository --repository-name dsci-scraper --region $AWS_REGION
aws ecr create-repository --repository-name dsci-simplifier --region $AWS_REGION

# Authenticate Docker to ECR
aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin ${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com

# Build & push scraper
cd /path/to/dsci_pipeline
docker build -t dsci-scraper -f deploy/Dockerfile.scraper .
docker tag dsci-scraper:latest \
  ${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-scraper:latest
docker push ${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-scraper:latest

# Build & push simplifier
docker build -t dsci-simplifier -f deploy/Dockerfile.simplifier .
docker tag dsci-simplifier:latest \
  ${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-simplifier:latest
docker push ${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-simplifier:latest
```

**Windows note:** if you're building on Windows with Docker Desktop, the
above commands work in PowerShell with minor adjustments (replace
`$AWS_REGION` with `$env:AWS_REGION` syntax, use `set` for vars, etc.).
Or use WSL2 — much easier.

---

## Part 5 — Create the two Lambda functions

You need to fetch the secret into env vars at runtime, which Lambda does
automatically when you reference Secrets Manager via the `--environment`
shape `{"Variables": {"SECRET_NAME": "..."}}` and have the Lambda boot
script unpack it. Simpler: just bake the unpacking into Python.

Easier approach: set the secret values as individual Lambda env vars. The
downside is rotation requires updating Lambda, not just the secret. For an
MVP this is fine; revisit later.

### Get secret values (one-time fetch)

```bash
SECRET_JSON=$(aws secretsmanager get-secret-value \
  --secret-id dsci-pipeline-keys \
  --query SecretString --output text)

# Parse with jq into individual vars (install jq first if needed)
export SUPABASE_URL=$(echo $SECRET_JSON | jq -r .SUPABASE_URL)
export SUPABASE_SERVICE_ROLE_KEY=$(echo $SECRET_JSON | jq -r .SUPABASE_SERVICE_ROLE_KEY)
export ANTHROPIC_API_KEY=$(echo $SECRET_JSON | jq -r .ANTHROPIC_API_KEY)
export OPENAI_API_KEY=$(echo $SECRET_JSON | jq -r .OPENAI_API_KEY)
export OPENSTATES_API_KEY=$(echo $SECRET_JSON | jq -r .OPENSTATES_API_KEY)
export LEGISCAN_API_KEY=$(echo $SECRET_JSON | jq -r .LEGISCAN_API_KEY)
```

### 5a. Create scraper Lambda

```bash
aws lambda create-function \
  --function-name dsci-scraper \
  --package-type Image \
  --code ImageUri=${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-scraper:latest \
  --role arn:aws:iam::${ACCOUNT_ID}:role/dsci-scraper-lambda-role \
  --timeout 900 \
  --memory-size 1024 \
  --region $AWS_REGION \
  --environment "Variables={
    AWS_REGION=${AWS_REGION},
    S3_BUCKET_RAW=${RAW_BUCKET},
    S3_BUCKET_SIMPLIFIED=${SIMPLIFIED_BUCKET},
    SUPABASE_URL=${SUPABASE_URL},
    SUPABASE_SERVICE_ROLE_KEY=${SUPABASE_SERVICE_ROLE_KEY},
    ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY},
    OPENAI_API_KEY=${OPENAI_API_KEY},
    OPENSTATES_API_KEY=${OPENSTATES_API_KEY},
    LEGISCAN_API_KEY=${LEGISCAN_API_KEY},
    LOG_LEVEL=INFO
  }"
```

### 5b. Create simplifier Lambda

```bash
aws lambda create-function \
  --function-name dsci-simplifier \
  --package-type Image \
  --code ImageUri=${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/dsci-simplifier:latest \
  --role arn:aws:iam::${ACCOUNT_ID}:role/dsci-simplifier-lambda-role \
  --timeout 900 \
  --memory-size 1024 \
  --region $AWS_REGION \
  --environment "Variables={
    AWS_REGION=${AWS_REGION},
    S3_BUCKET_RAW=${RAW_BUCKET},
    S3_BUCKET_SIMPLIFIED=${SIMPLIFIED_BUCKET},
    SUPABASE_URL=${SUPABASE_URL},
    SUPABASE_SERVICE_ROLE_KEY=${SUPABASE_SERVICE_ROLE_KEY},
    ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY},
    OPENAI_API_KEY=${OPENAI_API_KEY},
    SIMPLIFIER_MODEL=claude-haiku-4-5-20251001,
    LOG_LEVEL=INFO
  }"
```

---

## Part 6 — EventBridge schedules for the scraper

Three rules:

### Daily at 03:00 UTC — federal sources

```bash
aws events put-rule \
  --name dsci-scraper-daily-federal \
  --schedule-expression "cron(0 3 * * ? *)" \
  --description "DSCIai scraper — daily federal"

cat > /tmp/scraper-input-federal.json <<'EOF'
{
  "jurisdictions": ["DOT_general","FMCSA","FAA","FRA","FTA","USCG","PHMSA","NRC","SAMHSA","EEOC","FED_CASELAW"],
  "frequencies": ["daily"]
}
EOF

aws events put-targets \
  --rule dsci-scraper-daily-federal \
  --targets "[{
    \"Id\":\"1\",
    \"Arn\":\"arn:aws:lambda:${AWS_REGION}:${ACCOUNT_ID}:function:dsci-scraper\",
    \"Input\":\"$(cat /tmp/scraper-input-federal.json | jq -c . | sed 's/"/\\"/g')\"
  }]"

aws lambda add-permission \
  --function-name dsci-scraper \
  --statement-id allow-eventbridge-daily-federal \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn arn:aws:events:${AWS_REGION}:${ACCOUNT_ID}:rule/dsci-scraper-daily-federal
```

### Weekly Monday 04:00 UTC — state sources

```bash
aws events put-rule \
  --name dsci-scraper-weekly-states \
  --schedule-expression "cron(0 4 ? * MON *)" \
  --description "DSCIai scraper — weekly all states"

cat > /tmp/scraper-input-states.json <<'EOF'
{
  "frequencies": ["weekly","daily"]
}
EOF
# (No jurisdiction filter — scraper runs for everything matching frequencies)

aws events put-targets \
  --rule dsci-scraper-weekly-states \
  --targets "[{
    \"Id\":\"1\",
    \"Arn\":\"arn:aws:lambda:${AWS_REGION}:${ACCOUNT_ID}:function:dsci-scraper\"
  }]"

aws lambda add-permission \
  --function-name dsci-scraper \
  --statement-id allow-eventbridge-weekly-states \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn arn:aws:events:${AWS_REGION}:${ACCOUNT_ID}:rule/dsci-scraper-weekly-states
```

### Monthly — SAMHSA / DOT ODAPC PDFs

```bash
aws events put-rule \
  --name dsci-scraper-monthly \
  --schedule-expression "cron(0 5 1 * ? *)" \
  --description "DSCIai scraper — monthly low-frequency sources"

aws events put-targets \
  --rule dsci-scraper-monthly \
  --targets "[{
    \"Id\":\"1\",
    \"Arn\":\"arn:aws:lambda:${AWS_REGION}:${ACCOUNT_ID}:function:dsci-scraper\",
    \"Input\":\"{\\\"frequencies\\\":[\\\"monthly\\\"]}\"
  }]"

aws lambda add-permission \
  --function-name dsci-scraper \
  --statement-id allow-eventbridge-monthly \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn arn:aws:events:${AWS_REGION}:${ACCOUNT_ID}:rule/dsci-scraper-monthly
```

---

## Part 7 — API Gateway HTTP endpoint for the simplifier

```bash
# Create an HTTP API
API_ID=$(aws apigatewayv2 create-api \
  --name dsci-simplifier-api \
  --protocol-type HTTP \
  --target arn:aws:lambda:${AWS_REGION}:${ACCOUNT_ID}:function:dsci-simplifier \
  --query ApiId --output text)

# Allow API Gateway to invoke the Lambda
aws lambda add-permission \
  --function-name dsci-simplifier \
  --statement-id allow-apigw \
  --action lambda:InvokeFunction \
  --principal apigateway.amazonaws.com \
  --source-arn "arn:aws:execute-api:${AWS_REGION}:${ACCOUNT_ID}:${API_ID}/*"

# Get the invoke URL
echo "Simplifier endpoint:"
echo "https://${API_ID}.execute-api.${AWS_REGION}.amazonaws.com/simplify"
```

**Security:** For an MVP, add a shared-secret header check inside the
Lambda handler (read from a `SIMPLIFIER_API_KEY` env var and compare). For
production, use API Gateway's JWT authorizer with Supabase as the issuer,
or a Lambda authorizer that validates a signed JWT from your Edge Function.

---

## Part 8 — Connect Supabase to the simplifier

In Supabase Dashboard -> Edge Functions:

1. Deploy `deploy/supabase_edge_function_request_simplified_doc.ts` as a new
   function called `request_simplified_doc`.

2. Set secrets:
   ```bash
   supabase secrets set \
     SIMPLIFIER_LAMBDA_URL=https://${API_ID}.execute-api.${AWS_REGION}.amazonaws.com/simplify \
     SIMPLIFIER_API_KEY=<choose-a-strong-shared-secret>
   ```

3. From the Lovable website, the chatbot and webstore call this edge
   function whenever they need to surface a simplified brief. The edge
   function handles cache lookup + Lambda invocation transparently.

---

## Part 9 — CloudWatch alarms

```bash
# Alarm: scraper errors
aws cloudwatch put-metric-alarm \
  --alarm-name dsci-scraper-errors \
  --metric-name Errors \
  --namespace AWS/Lambda \
  --dimensions Name=FunctionName,Value=dsci-scraper \
  --statistic Sum \
  --period 3600 \
  --threshold 3 \
  --comparison-operator GreaterThanThreshold \
  --evaluation-periods 1 \
  --alarm-actions arn:aws:sns:${AWS_REGION}:${ACCOUNT_ID}:dsci-alerts

# Alarm: simplifier errors (more aggressive — affects user-facing latency)
aws cloudwatch put-metric-alarm \
  --alarm-name dsci-simplifier-errors \
  --metric-name Errors \
  --namespace AWS/Lambda \
  --dimensions Name=FunctionName,Value=dsci-simplifier \
  --statistic Sum \
  --period 300 \
  --threshold 5 \
  --comparison-operator GreaterThanThreshold \
  --evaluation-periods 1 \
  --alarm-actions arn:aws:sns:${AWS_REGION}:${ACCOUNT_ID}:dsci-alerts
```

(Create the SNS topic separately and subscribe your email.)

---

## Part 10 — First run

### 10a. Initial federal scrape (manual)

```bash
aws lambda invoke \
  --function-name dsci-scraper \
  --payload '{"jurisdictions":["DOT_general","FMCSA","FAA","FRA","FTA","USCG","PHMSA","NRC","SAMHSA","EEOC"]}' \
  --cli-binary-format raw-in-base64-out \
  /tmp/scraper-out.json

cat /tmp/scraper-out.json
```

Then check the raw bucket: `aws s3 ls s3://$RAW_BUCKET/raw/ --recursive`

### 10b. Initial state scrape (split into batches to avoid the 15-min Lambda timeout)

```bash
# Run states in batches of ~10. Adjust if you hit timeouts.
for BATCH in \
  '["AL","AK","AZ","AR","CA","CO","CT","DE","DC","FL"]' \
  '["GA","HI","ID","IL","IN","IA","KS","KY","LA","ME"]' \
  '["MD","MA","MI","MN","MS","MO","MT","NE","NV","NH"]' \
  '["NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI"]' \
  '["SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY"]'
do
  aws lambda invoke \
    --function-name dsci-scraper \
    --payload "{\"jurisdictions\":${BATCH}}" \
    --cli-binary-format raw-in-base64-out \
    /tmp/out-${RANDOM}.json
  sleep 30  # give servers a break
done
```

### 10c. Verify

In Supabase SQL editor:

```sql
select jurisdiction_code, count(*) as raw_count
from current_document_state
group by jurisdiction_code
order by jurisdiction_code;
```

You should see rows for every jurisdiction whose sources successfully scraped.

### 10d. Test simplifier (one document)

```bash
# Grab a raw_document_id from Supabase
RAW_ID=<paste-uuid-here>

aws lambda invoke \
  --function-name dsci-simplifier \
  --payload "{\"raw_document_id\":\"${RAW_ID}\",\"triggered_by\":\"manual_trigger\"}" \
  --cli-binary-format raw-in-base64-out \
  /tmp/simplifier-out.json

cat /tmp/simplifier-out.json
```

This will write to `s3://$SIMPLIFIED_BUCKET/simplified/...` and insert a
`pending_review` row in `simplified_documents`. Approve it in the Lovable
admin UI, and the chatbot's RAG retrieval will start using it.

---

## Cost estimates

For DSCI's expected volume (51 jurisdictions, ~200 source docs, ~30 doc changes per month):

| Component | Steady state | First-month one-time |
|---|---|---|
| Lambda compute (scraper + simplifier) | $2-5/mo | $5-10 |
| S3 storage (raw + simplified, <5 GB) | $1/mo | — |
| S3 requests | $0.50/mo | $2 |
| API Gateway (low volume) | $0.50/mo | — |
| Anthropic Claude Haiku 4.5 (30 docs × ~30K tokens each) | $15-30/mo | $40-150 (initial full simplify) |
| OpenAI embeddings | $1/mo | $2-5 |
| CloudWatch logs | $1/mo | — |
| Secrets Manager | $0.40/mo | — |
| **Total** | **~$25-40/mo** | **~$50-200 one-time** |

If you keep deferring simplification (lazy architecture is doing its job),
many docs may never get simplified at all until someone actually requests
them — pushing your steady-state LLM cost lower still.

If you switch to **Claude Opus 4.7** for tougher states (CA, MN, MT),
multiply the LLM cost by roughly 5x for that subset only.

---

## Common issues

**"Cannot pull image from ECR"** — Lambda has its own ECR pull permission
that doesn't always work cross-account. If you see this, double-check the
function and ECR repo are in the same AWS account and region.

**Scraper Lambda times out on initial load** — split into smaller
jurisdiction batches (see Part 10b). The Lambda 15-minute hard limit is
real. For the truly large initial load consider running scheduled_scraper
locally once on your laptop — it just talks to AWS via IAM credentials.

**Simplifier returns 500 with 'AnthropicError: model not found'** —
Anthropic occasionally renames model IDs. Update `SIMPLIFIER_MODEL` env
var on the Lambda and look at https://docs.claude.com for current IDs.

**RLS blocks writes from Lambda** — your Lambda is using the
service-role key which bypasses RLS. Make sure the env var is set
correctly. If it's missing, the supabase-py client falls back to anon
and writes silently fail.

**S3 bucket name already taken** — bucket names are globally unique.
Append your account ID or a random suffix (the example commands above
already do this).

---

## What's NOT in this guide (and why)

- **CloudFront** in front of the simplified bucket. Adds ~$1-3/mo and 50-100ms
  reduction in latency. Worth adding once you have real users.
- **WAF** on the API Gateway. Add once you're public; not urgent for an MVP.
- **Lambda concurrent execution reserved capacity**. The simplifier can spike
  under chatbot load. Set reserved concurrency once you see usage patterns.
- **VPC + private subnets** for Lambda. Not needed; the Lambdas talk only to
  AWS-managed services and the public internet (Anthropic, OpenAI, Supabase).
- **Cognito user pool**. Auth lives in Supabase. The simplifier API Gateway
  uses a shared-secret header for now; upgrade to JWT validation later.
