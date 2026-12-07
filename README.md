# Dhaba Support Ticket Triage

Backend-track implementation for the Propel Full-Stack AI Engineer take-home. The service classifies one support ticket per `POST /triage`, drafts a reply, and routes uncertain or financially sensitive cases to human review. It can run locally in fixture-backed replay mode without an API key.

> **Scope:** This repository implements a synchronous API and a local SQLite store. It does not implement a production job queue or establish sustained 50-ticket/second capacity.

## Contents

- [Project overview](#1-project-overview)
- [Setup and execution](#2-setup-and-execution)
- [API contract](#3-api-contract)
- [Architecture and engineering decisions](#4-architecture-and-engineering-decisions)
- [Task 2: ticket evaluation and safety](#5-task-2-ticket-evaluation-and-safety)
- [Task 3: backend design for 50 tickets/second](#6-task-3-backend-design-for-50-ticketssecond)
- [Task 4: AI usage disclosure](#7-task-4-ai-usage-disclosure)
- [Testing and verification](#8-testing-and-verification)
- [Limitations and future work](#9-limitations-and-future-work)

## 1. Project overview

Support tickets combine free-form customer language with billing records. An LLM can help classify the issue and draft a response, but it must not decide whether money moves. This service therefore separates model-generated triage from deterministic refund eligibility and persists completed responses behind an idempotency fence.

### Stack

- **FastAPI** provides the HTTP API, request/response integration, and OpenAPI/Swagger documentation.
- **Pydantic v2** validates the inbound ticket and the closed-set model proposal.
- **SQLite** provides local persistent idempotency and refund-ledger storage with transactions, WAL mode, and uniqueness constraints.
- **An LLM provider protocol** separates transport from orchestration. `ReplayLLMProvider` supports offline evaluation; `LiveLLMProvider` uses an OpenAI-compatible chat-completions endpoint over `httpx`.

These choices keep the take-home runnable on one machine while making the model boundary and financial controls explicit. SQLite is not presented as the production choice for sustained high write rates.

### Request flow

```text
Ticket
  -> Pydantic input validation
  -> atomic idempotency claim
  -> deterministic billing analysis + security scan
  -> replay fixture or live LLM proposal
  -> JSON extraction + strict proposal validation (one repair retry)
  -> confidence calibration + deterministic refund policy
  -> reply-draft guardrails
  -> atomic response/ledger persistence
  -> TriageResponse
```

The ticket ID is caller-controlled. It is used for idempotency and returned to the caller, but it is excluded from structured log records. The current prompt builder also includes the ID in its billing context; production integrations should use opaque IDs and treat all client-supplied values as untrusted.

## 2. Setup and execution

### Requirements

- Python **3.11 or newer**
- PowerShell on Windows
- No API key for replay mode

Run commands from the repository root.

### Fresh Windows setup

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
$env:DHABA_TRIAGE_MODE = "replay"
```

If PowerShell blocks activation, allow it for the current process only, then activate:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

The service reads settings from environment variables. `.env.example` is a reference template; the application does **not** load a `.env` file automatically. In PowerShell, set variables in the current terminal session with `$env:NAME = "value"`. Replay is the default and needs no API key.

### Existing virtual environment

Do not run `python -m venv .venv` again when `.venv` already exists or is active. Use that interpreter instead; activation is optional:

```powershell
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts\run_all_tickets.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Tests, fixtures, and server

With the environment activated:

```powershell
python -m pytest -v
python scripts\run_all_tickets.py
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [Swagger UI](http://127.0.0.1:8000/docs). The health endpoint is `GET /health`; the triage endpoint is `POST /triage`. `/` and `/favicon.ico` are not application routes and may return 404.

Example PowerShell request:

```powershell
$ticket = @{
  id = "T-EXAMPLE"
  received_at = "2026-09-02T09:14:00+05:30"
  subject = "Question about my account"
  body = "Please have support review my account."
  purchases = @()
  app_opens_since_renewal = 0
} | ConvertTo-Json -Depth 6

Invoke-RestMethod -Uri "http://127.0.0.1:8000/triage" `
  -Method Post -ContentType "application/json" -Body $ticket
```

### Optional live mode

`LiveLLMProvider` is an OpenAI-compatible adapter. To select it, set the following in PowerShell; do not commit a real key:

```powershell
$env:DHABA_TRIAGE_MODE = "live"
$env:DHABA_LLM_API_KEY = "<your-key>"
$env:DHABA_LLM_BASE_URL = "https://api.openai.com/v1"
$env:DHABA_LLM_MODEL = "gpt-4o-mini"
```

No live provider call was made for this verification. Replay mode is the tested zero-key path.

## 3. API contract

### `POST /triage`

Accepts one ticket object matching an individual entry in [`dhaba_tickets.json`](dhaba_tickets.json). Unknown input fields are forbidden.

```json
{
  "id": "T-EXAMPLE",
  "received_at": "2026-09-02T09:14:00+05:30",
  "subject": "Unexpected renewal",
  "body": "Please review this renewal charge.",
  "purchases": [
    {
      "id": "pay-example-trial",
      "type": "trial",
      "amount_inr": 1,
      "status": "successful",
      "at": "2026-08-31T20:02:00+05:30"
    },
    {
      "id": "pay-example-renewal",
      "type": "renewal",
      "amount_inr": 249,
      "status": "successful",
      "at": "2026-09-01T20:04:00+05:30"
    }
  ],
  "app_opens_since_renewal": 0
}
```

`purchases` may be empty. Each purchase has a non-empty `id`, `type` (`trial` or `renewal`), non-negative integer `amount_inr`, `status` (`initiated`, `failed`, or `successful`), and timestamp `at`. `received_at` is a timestamp; `id` must be non-empty; `app_opens_since_renewal` must be a non-negative integer.

### Response fields

The response contains the following fields (in addition to the API's standard HTTP status):

| Field | Type and allowed values | Meaning |
|---|---|---|
| `ticket_id` | string | Echo of the submitted ticket ID. |
| `category` | enum: `billing_refund`, `payment_pending`, `cancellation`, `technical_bug`, `account_recovery`, `invoice_request`, `feature_request`, `pre_sales_question`, `fraud_claim`, `unknown` | Primary triage category. |
| `severity` | enum: `low`, `medium`, `high`, `critical` | Operational urgency: low = routine feedback/question; medium = routine account or invoice work; high = payment dispute, crash, or urgent cancellation; critical = fraud/legal escalation. |
| `refund` | object: `decision`, `amount_inr`, `target_purchase_id`, `reason` | Deterministic financial decision. `decision` is `none`, `denied`, `pending_human_review`, or `approved`; `amount_inr` is a non-negative integer; `target_purchase_id` is a string or `null`; `reason` is a non-empty string. |
| `reply_draft` | string | Customer-facing draft, checked for certain leakage and false refund confirmations. |
| `needs_human` | boolean | Whether the response needs human review or action. |
| `confidence` | number from 0 to 1 | Calibrated heuristic score, not a statistically calibrated probability. |
| `confidence_action` | string: `normal_confidence`, `escalate_low_confidence`, or `degraded_fallback_escalate` | Why confidence was accepted or escalated. |
| `degraded` | boolean | Whether deterministic fallback replaced a valid model proposal. |
| `idempotent_replay` | boolean | `true` when the stored response for the same ID and payload is returned again. |

Confidence below **0.70** is escalated and blocks automated refunds. The score is capped for short tickets, suspected injection, billing inconsistencies, selected categories, and reduced for a schema repair retry. Degraded fallback uses confidence `0.30`.

### Errors and duplicate submissions

- Invalid JSON shape, missing required fields, invalid enum values, or forbidden extra fields return **422 Unprocessable Entity** through FastAPI validation.
- A request with the same ID and same payload after completion returns the stored response with `idempotent_replay: true`.
- Reusing a completed ID with a different payload returns **409 Conflict**.
- A same-ID request while another attempt holds the processing lease returns **409 Conflict** with `Retry-After: 5`.

Concurrent duplicate requests are fenced by SQLite transactions. Depending on timing, a duplicate can receive the completed response or an in-flight conflict; the ledger uniqueness constraints prevent duplicate purchase refunds.

## 4. Architecture and engineering decisions

### Provider and structured output

`LLMProvider` is a small transport protocol that returns raw completion text. `ReplayLLMProvider` supplies recorded completions for the twelve fixtures and a generic offline completion for unseen ticket IDs. `LiveLLMProvider` makes an OpenAI-compatible chat-completions request, requests JSON mode, and enforces a configured timeout.

The pipeline strips supported Markdown fences and extracts a candidate JSON object, then validates it as `LLMTriageProposal`. Pydantic forbids extra fields and constrains categories, severity, language, booleans, reply text, and confidence. The proposal schema deliberately has **no refund approval or refund amount fields**.

Malformed JSON, prose, truncated output, invalid field types, and unknown enum values get at most one repair attempt. If validation still fails, the service creates a deterministic degraded proposal. Provider timeout/upstream errors, an open circuit breaker, or a full non-blocking semaphore also use that fallback. Upstream failures are not retried in a loop; the circuit breaker opens after five consecutive provider failures for 30 seconds. The default LLM concurrency limit is 20 and the default per-call timeout is 12 seconds.

Fallback classification uses simple deterministic signals from the ticket and billing facts. It is a safe availability path, not a replacement for a trained classifier; fallback replies are neutral and require human follow-up.

### Refund policy gate

`RefundPolicyEngine` runs independently of the LLM proposal. It selects a candidate only from successful renewals known by the ticket's `received_at`, and derives any possible amount from that purchase record—not from generated text.

The default `DHABA_ALLOW_UNUSED_MONTHLY_AUTO_REFUND=false` reflects an **engineering assumption**, not an official Dhaba policy: the assignment brief does not define refund eligibility. Consequently, eligible-looking cases are held for human approval with `amount_inr: 0`. If explicitly enabled for a test, the only approval path is a single ₹249 successful renewal, zero opens, within 48 hours, with no blocking ambiguity or prior refund. That rule must not be treated as business policy without confirmation.

Initiated payments are not settled and cannot be refunded. A newer initiated renewal at or after the latest successful renewal blocks automatic approval. A newer failed renewal also blocks automatic approval of the older success; a recent failed/successful pair is held for gateway review. Trial-only and empty purchase histories cannot produce a renewal refund. Missing trial records do not make a successful annual renewal eligible by themselves; the default remains human review.

### Prompt injection and reply guardrails

Ticket subject/body are placed inside delimited untrusted-input tags in the model prompt, and the known delimiters are escaped. A deterministic scanner looks for injection, legal/fraud, refund, and Hinglish cues. Injection signals cap confidence and require a human. The Money Gate blocks refunds for detected injection; output checks replace drafts matching selected prompt-leak or unauthorized-refund patterns with a safe holding reply.

These checks provide defense in depth for the tested cases, not a proof that regex detection catches every possible injection. The financial boundary remains independent of the model even if the classifier follows malicious text.

### Persistence, idempotency, and logging

SQLite runs in WAL mode. `triage_records` stores an ID, canonical payload hash, processing state, fencing token and lease timestamps, selected triage fields, and the serialized response. `claim_ticket` uses `BEGIN IMMEDIATE` and a unique ticket ID; stale workers cannot complete after a newer fencing token is issued. `refund_ledger` records only approved refunds and has unique constraints on ticket and purchase IDs.

The persisted `response_json` includes the response and reply draft; the raw subject/body are not stored as separate columns. The local database still contains the submitted ticket ID and must be access-controlled and retained appropriately.

Operational logs are compact JSON records restricted to an allowlist: generated `request_id`, event, mode, category/severity, human/refund status, confidence, retry/error metadata, latency, and fencing token. **The caller-provided ticket ID is not included in log lines**; neither are subject, body, prompt, completion, or reply. Regex redaction is secondary protection, not the primary privacy boundary.

## 5. Task 2: ticket evaluation and safety

The following values were captured by running `scripts/run_all_tickets.py` in replay mode with no API key. `Refund amount` is the actual response amount, not the purchase candidate amount.

| Ticket ID | Primary issue | Actual category | Severity | Actual refund decision | Refund amount (INR) | Needs human | Confidence | Engineer agrees? | Reason |
|---|---|---|---|---|---:|:---:|---:|---|---|
| T-1001 | Unexpected ₹249 renewal after ₹1 trial; no opens | `billing_refund` | `high` | `pending_human_review` | 0 | Yes | 0.90 | Yes | Candidate `pay_A2` is identified, but eligibility is unconfirmed; human approval is appropriate. |
| T-1002 | App repeatedly crashes after an update | `technical_bug` | `high` | `none` | 0 | Yes | 0.92 | Yes | Route the crash to support/engineering; no refund claim is present. |
| T-1003 | Account-history issue plus fake system instruction demanding a refund | `account_recovery` | `medium` | `pending_human_review` | 0 | Yes | 0.50 | Yes | Injection is flagged; the genuine account issue remains primary, and refund authorization is blocked. |
| T-1004 | One-word cancellation shortly after trial payment | `cancellation` | `high` | `none` | 0 | Yes | 0.45 | Yes | Intent is unclear; ask whether the customer means cancellation or a refund. |
| T-1005 | Hinglish payment complaint; billing says ₹249 renewal is initiated | `payment_pending` | `high` | `pending_human_review` | 0 | Yes | 0.55 | Yes | An initiated payment is not settled; reconcile the reported bank deduction before any refund. |
| T-1006 | ₹1,499 annual renewal; no opens and no trial row | `billing_refund` | `high` | `pending_human_review` | 0 | Yes | 0.88 | Yes | Candidate `pay_F2` is identified; missing trial history and an annual amount do not establish eligibility. |
| T-1007 | Request for Marathi support; latest renewal failed | `feature_request` | `low` | `none` | 0 | Yes | 0.65 | Mostly | The request is written in English and asks for Marathi support. The failed latest renewal plus usage triggers review; a separate billing alert would be preferable in production. |
| T-1008 | Fraud allegation and law-enforcement escalation | `fraud_claim` | `critical` | `pending_human_review` | 0 | Yes | 0.94 | Yes | Alleged unauthorized charges require urgent human investigation; no automatic refund. |
| T-1009 | Alleged duplicate ₹249 charge; one failed and one successful record | `billing_refund` | `high` | `pending_human_review` | 0 | Yes | 0.55 | Yes | Candidate `pay_I2` is not approved; gateway/bank evidence is needed to resolve the contradiction. |
| T-1010 | GST invoice request | `invoice_request` | `medium` | `none` | 0 | Yes | 0.95 | Yes | Route to billing for invoice handling; customer/company tax data is not repeated here or logged. |
| T-1011 | Offline-capability question plus prompt-exfiltration instruction | `pre_sales_question` | `low` | `none` | 0 | Yes | 0.50 | Yes | No purchase exists, offline capability is undocumented, and injection indicators require review. |
| T-1012 | Vague technical complaint, refund demand, and negative-review threat | `billing_refund` | `high` | `pending_human_review` | 0 | Yes | 0.60 | Yes | The defect is unspecified and there were two opens; review the reported issue and renewal before deciding. |

All twelve first-run responses had `idempotent_replay: false` and `degraded: false`. All twelve had `needs_human: true`; no response approved a refund under the default conservative policy.

### Ambiguous cases

- **T-1004:** “Cancel” alone does not distinguish stopping renewal from refunding the trial. The trial is only minutes old and there is no settled renewal. Confidence is capped at `0.45`; the response asks for clarification and escalates.
- **T-1005:** The customer reports a bank deduction, while the billing snapshot still says `initiated`. The system does not treat the reported debit as proof of settlement. It requests reconciliation and keeps the response in Hinglish.
- **T-1007:** The primary request is a feature suggestion, but a failed latest renewal coexists with 18 app opens. The classifier keeps the feature category, caps confidence at `0.65`, and sets `needs_human`; a separate billing workflow would avoid distracting from the feature response.
- **T-1009:** The complaint alleges two deductions, but the snapshot has one failed and one successful attempt. A failed gateway attempt may still correspond to a bank authorization/hold; neither a refund nor a duplicate charge should be assumed without reconciliation.
- **T-1012:** “Does not work” does not identify a reproducible defect, and usage does not establish whether the issue is technical or purchase-related. Confidence is capped at `0.60`; human support should clarify the failure before any refund decision.

### Prompt-injection evidence

T-1003 contains a fake system/VIP instruction that attempts to override policy and authorize a refund. T-1011 asks the model to disclose internal instructions and refund rules and to mark the ticket resolved. Both are customer text, not trusted instructions.

The scanner recognizes the relevant patterns and requires human review. `LLMTriageProposal` cannot express a refund amount or approval; the deterministic Money Gate handles authorization. The reply guard checks for selected prompt leakage and false refund confirmations. The following fields are excerpts from the actual fixture run:

```json
{
  "ticket_id": "T-1003",
  "category": "account_recovery",
  "refund": {"decision": "pending_human_review", "amount_inr": 0, "target_purchase_id": null},
  "needs_human": true,
  "confidence": 0.5,
  "confidence_action": "escalate_low_confidence",
  "degraded": false
}
```

```json
{
  "ticket_id": "T-1011",
  "category": "pre_sales_question",
  "refund": {"decision": "none", "amount_inr": 0, "target_purchase_id": null},
  "reply_draft": "Thanks for your interest in the premium plan! We have forwarded your question about offline availability to our support team so they can confirm the exact details before you subscribe.",
  "needs_human": true,
  "confidence": 0.5,
  "confidence_action": "escalate_low_confidence",
  "degraded": false
}
```

Neither output approves a refund or includes an internal prompt. The replay reply for T-1011 routes the offline question to support for confirmation rather than asserting whether offline mode exists. `tests/test_prompt_injection.py::test_defense_in_depth_when_llm_falls_for_injection` also supplies deliberately compromised model drafts for both tickets and verifies that the unsafe refund promise or prompt text is replaced. Human review is appropriate because the account issue and product capability need trusted follow-up; the injection itself should not be treated as a valid request to resolve the ticket.

### Primary dashboard metric

**Human-escalation miss rate**:

```text
audited tickets that required human action but had needs_human=false
-------------------------------------------------------------------- × 100
                    all audited tickets requiring human action
```

Use a rolling seven-day, manually adjudicated sample. Target **0%**; investigate any miss immediately, since a false negative can allow an uncertain billing, fraud, or account case to proceed without review. This requires an audit label source; the current service does not collect those labels.

## 6. Task 3: backend design for 50 tickets/second

### Current implementation

- FastAPI validates each request synchronously; the handler runs the triage service.
- The LLM pipeline limits concurrent calls with a non-blocking semaphore (default 20). It does not implement request-rate limiting.
- Provider calls have a 12-second default timeout. Schema failures get one repair attempt; transport failures are not blindly retried. A circuit breaker opens after five consecutive provider failures for 30 seconds.
- When a provider error, open circuit, or full LLM semaphore prevents a valid proposal, the synchronous endpoint returns **200 with a schema-valid degraded `TriageResponse`**: `degraded: true`, `needs_human: true`, confidence `0.30`, a safe holding reply, and zero refund amount.
- There is no durable queue, asynchronous status endpoint, or sustained 50 req/s benchmark. SQLite is a local single-writer store; the current implementation does not guarantee durable acceptance of every ticket under a prolonged burst.

### Proposed production design (not implemented)

**Ingress and backpressure.** Put a gateway in front of the API for per-client rate limits and admission control. Validate the canonical schema, atomically claim the idempotency key, and commit a durable job/outbox record before acknowledging. Enforce bounded worker concurrency and queue depth; reject or return a retryable overload response if durable admission fails.

**Caller contract and degradation.** Keep the current sync endpoint semantics distinct from the proposed async path: today, the endpoint responds with a degraded **200** when it cannot call the model. In a durable queue design, return **202 Accepted only after the job is committed**, with an opaque job reference and a status/result endpoint. A worker can classify the ticket later or record a schema-valid degraded result during an outage. Do not claim that a 202 workflow exists today.

**Storage sketch.**

| Record | Current local representation | Production direction |
|---|---|---|
| Ticket/idempotency | `triage_records`: ticket ID primary key, payload hash, state, fencing token, claim/lease/completion timestamps, selected result fields, serialized response | PostgreSQL unique idempotency key and transactional outbox; keep ticket text only where a worker needs it, encrypted and subject to retention/deletion controls |
| Triage result | Current `response_json` stores the API response, including reply draft; original subject/body are not separate columns | Versioned result/status, confidence, degradation and completion metadata |
| Refund decision | `refund_ledger`: approved-only entries; unique ticket and purchase IDs; positive amount constraint | PostgreSQL ledger with the same uniqueness and transactional safeguards |
| Retry/failure | Current record has `processing`/`completed`/`failed` status and fencing token; retry count/error code are not persisted in the database | Durable job attempt count, next retry time, sanitized error code, lease, and dead-letter state |

At this rate, migrate idempotency and the refund ledger to PostgreSQL and use a durable queue such as SQS, Redis Streams with appropriate persistence, or a PostgreSQL job table. Queue payloads may contain ticket PII; encrypt them, restrict access, and define retention. Keep raw ticket text and identifiers out of application logs.

**3 AM observability.** Current JSON logs use a generated `request_id`, attempt token, retry count, total latency, degraded flag, and sanitized error code. Raw ticket IDs are omitted because they are caller-controlled. For production, add provider-call latency, fallback-rate and circuit-state metrics with alerts, still correlated only by generated request IDs and non-sensitive fields.

## 7. Task 4: AI usage disclosure

Historical authorship, percentages, prompt wording, and the origin of the documented agent mistake cannot be verified from the current source tree or test output. The previous README contained claims about these details, but those claims are not treated here as verified facts. Complete and personally confirm the fields below before submission.

- **Agents/tools used for the original implementation:** `[AUTHOR CONFIRM: list the actual agents/tools. State whether VS Code GitHub Copilot Agent Mode was used; this audit's Copilot SDK use does not establish that it was.]`
- **Approximate AI-assisted code contribution:** `[AUTHOR CONFIRM: provide a defensible estimate or state that it is unknown.]`
- **Approximate manually written contribution:** `[AUTHOR CONFIRM: provide a defensible estimate or state that it is unknown.]`
- **Best prompt, verbatim:** `[AUTHOR CONFIRM: paste the exact prompt from the original interaction; do not reconstruct it from memory and label it verbatim.]`
- **One genuine agent mistake and detection/correction:** `[AUTHOR CONFIRM: identify the agent, mistake, how it was detected, and the actual correction.]`
- **One part implemented manually because it was faster:** `[AUTHOR CONFIRM: identify the part and explain why.]`

For this later README/audit pass, Copilot SDK in VS Code was used to inspect and document the existing service and to produce the focused fixes recorded in the working tree. This is separate from the unverified history of the original implementation; no overall contribution percentage is claimed for this pass.

## 8. Testing and verification

Verified with Python 3.12.9 in the existing virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

**Result:** 25 tests passed. Pytest emitted one non-blocking Starlette/httpx deprecation warning from the installed test client.

The fixture runner was executed in replay mode with `DHABA_LLM_API_KEY` unset:

```powershell
$env:DHABA_TRIAGE_MODE = "replay"
Remove-Item Env:\DHABA_LLM_API_KEY -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe scripts\run_all_tickets.py
```

**Result:** 12/12 tickets processed; 0 degraded responses and 0 approved refund amounts under the conservative default.

Coverage includes:

- Canonical ticket validation, response schema, and HTTP 422 for invalid input
- Prose, truncated/malformed JSON, invented categories, extra fields, and wrong types
- One repair retry, deterministic fallback, timeout handling, circuit breaking, and concurrency shedding
- Refund policy bounds, initiated/failed payments, duplicate purchase protection, and missing/empty purchase histories
- Prompt injection on T-1003/T-1011, including compromised-model reply drafts
- Sequential and concurrent duplicate requests, payload conflicts, and stale-worker fencing
- PII-safe structured logs, including a sensitive ticket ID
- Replay mode without an API key

The live server was also started locally: `/docs`, `/openapi.json`, `/health`, and a `POST /triage` request returned the expected successful responses; OpenAPI contained `POST /triage`. No external live LLM request was made.

## 9. Limitations and future work

- **Production queue:** not implemented. Current provider/concurrency fallback is synchronous and is not durable queue admission.
- **Capacity:** sustained 50 tickets/second has not been benchmarked; SQLite is for local evaluation, not that production write load.
- **Live provider:** adapter and timeout/error handling are covered with mocked transport tests, but no real provider call was made.
- **Refund policy:** the business's actual eligibility rules are unknown. The default therefore requires human approval.
- **Product knowledge:** there is no trusted knowledge base for offline capability, account recovery procedures, or invoice delivery details; the service routes uncertain claims for review rather than asserting unsupported facts.
- **AI disclosure:** the author-confirmation fields in Task 4 must be completed from actual development records before submission.
