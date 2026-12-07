# Dhaba Support Ticket Triage

Backend implementation for the Propel Full-Stack AI Engineer take-home. The service accepts one support ticket per `POST /triage`, classifies it, drafts a reply, and sends uncertain or sensitive cases for human review. It supports offline fixture replay, so it can be run and tested without an API key.

## 1. Project overview

The service keeps AI-assisted triage separate from financial decisions. The LLM proposes a category, severity, confidence, and reply draft. A deterministic policy engine checks billing records and decides whether a refund can be approved, denied, or held for review.

**Stack:** FastAPI, Pydantic v2, SQLite, `httpx`, and an OpenAI-compatible LLM adapter. `ReplayLLMProvider` runs the supplied fixtures offline; `LiveLLMProvider` connects to a configured chat-completions endpoint.

**Request flow**

```text
Ticket
  -> input validation
  -> idempotency claim
  -> billing and security checks
  -> replay or live LLM proposal
  -> strict JSON/schema validation
  -> confidence and refund-policy checks
  -> reply guardrails
  -> persist response and refund ledger
  -> return triage result
```

The model proposal schema does not contain refund approval or amount fields. Refund decisions are made separately from model-generated text.

**Include these project files in the GitHub repository:** `app/` (the FastAPI service and triage logic), `scripts/run_all_tickets.py`, `tests/`, `dhaba_tickets.json`, `pyproject.toml`, and this `README.md`. The README documents the service; it does not replace the application source code.

## 2. Run from a clean machine

### Requirements

- Python 3.11 or newer
- Git
- PowerShell on Windows (commands below)

### Clone and install

Open PowerShell and run these commands. Replace the repository URL and folder name with the values for your GitHub repository:

```powershell
git clone <REPOSITORY_URL>
cd <REPOSITORY_FOLDER>
python --version
python -m pip install --upgrade pip
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
$env:DHABA_TRIAGE_MODE = "replay"
```

If PowerShell blocks virtual-environment activation, run this command once in the current terminal, then activate again:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Replay mode is the default and needs no API key. The application reads environment variables directly; it does not automatically load a `.env` file.

### Verify and start the service

Run the tests and the supplied ticket fixtures, then start the API:

```powershell
python -m pytest -v
python scripts\run_all_tickets.py
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [Swagger UI](http://127.0.0.1:8000/docs) to try `POST /triage`. The health endpoint is `GET /health`.

### Optional live mode

`LiveLLMProvider` uses an OpenAI-compatible chat-completions API. To enable it, set these variables in the same PowerShell session. Never commit a real API key:

```powershell
$env:DHABA_TRIAGE_MODE = "live"
$env:DHABA_LLM_API_KEY = "<your-key>"
$env:DHABA_LLM_BASE_URL = "https://api.openai.com/v1"
$env:DHABA_LLM_MODEL = "gpt-4o-mini"
```

The verified run used replay mode. No external live-provider request was made.

## 3. API contract

### `POST /triage`

The endpoint accepts one ticket matching an entry in `dhaba_tickets.json`. Unknown fields are rejected.

```json
{
  "id": "T-EXAMPLE",
  "received_at": "2026-09-02T09:14:00+05:30",
  "subject": "Unexpected renewal",
  "body": "Please review this renewal charge.",
  "purchases": [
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

`purchases` may be empty. Each purchase has an ID, type (`trial` or `renewal`), non-negative integer amount, status (`initiated`, `failed`, or `successful`), and timestamp. Ticket IDs must be non-empty, timestamps must be valid, and app-open counts cannot be negative.

### Response

| Field | Description |
|---|---|
| `ticket_id` | Submitted ticket ID. |
| `category` | One of `billing_refund`, `payment_pending`, `cancellation`, `technical_bug`, `account_recovery`, `invoice_request`, `feature_request`, `pre_sales_question`, `fraud_claim`, or `unknown`. |
| `severity` | `low`, `medium`, `high`, or `critical`. |
| `refund` | Decision, amount in INR, target purchase ID, and reason. Decisions: `none`, `denied`, `pending_human_review`, or `approved`. |
| `reply_draft` | Customer-facing draft checked by reply guardrails. |
| `needs_human` | Whether a person must review or act on the ticket. |
| `confidence` | Heuristic score from 0 to 1; it is not a statistically calibrated probability. |
| `confidence_action` | `normal_confidence`, `escalate_low_confidence`, or `degraded_fallback_escalate`. |
| `degraded` | Whether a deterministic fallback replaced the model proposal. |
| `idempotent_replay` | `true` when the stored result is returned for a repeated identical request. |

A confidence score below `0.70` triggers human review and blocks automatic refunds. The score is reduced or capped for short tickets, injection signals, billing inconsistencies, selected categories, and schema-repair retries. Degraded fallback uses `0.30` confidence.

### Validation and duplicate requests

- Invalid or incomplete input returns **422 Unprocessable Entity**.
- Repeating a completed ticket ID with the same payload returns the stored result with `idempotent_replay: true`.
- Reusing a completed ID with a different payload returns **409 Conflict**.
- A duplicate request arriving while the same ID is being processed returns **409 Conflict** with `Retry-After: 5`.

SQLite transactions and unique constraints fence concurrent duplicate work and prevent duplicate purchase refunds.

## 4. Architecture and safety decisions

### LLM output and fallback

`LLMProvider` separates model transport from triage logic. The live adapter requests JSON from an OpenAI-compatible chat-completions endpoint; the replay adapter supplies fixture responses without network access.

The service extracts and validates a JSON proposal with Pydantic. Extra fields and unsupported categories or values are rejected. Malformed output gets at most one repair attempt. If the provider fails, times out, the circuit is open, or the concurrency limit is reached, the service returns a safe deterministic fallback and requires human review. The default provider timeout is 12 seconds, the LLM concurrency limit is 20, and the circuit breaker opens after five consecutive failures for 30 seconds.

### Refund policy gate

Refund eligibility is calculated from purchase records, not generated text. Only successful renewals known at the ticket's `received_at` time can be considered. Initiated and failed payments are not treated as settled purchases. Newer payment attempts, duplicate-charge ambiguity, prior refunds, and other inconsistencies block automatic approval.

Automatic approval is disabled by default (`DHABA_ALLOW_UNUSED_MONTHLY_AUTO_REFUND=false`). This is a conservative engineering choice, not a statement of Dhaba's official refund policy. Since the assignment does not define eligibility, eligible-looking cases are sent for human approval. The optional test-only approval rule is limited to one successful ₹249 renewal, zero app opens, and a request within 48 hours, with no blocking ambiguity or prior refund. It should not be enabled in production without confirmed business rules.

### Prompt injection and privacy

Ticket text is treated as untrusted input and separated from system instructions in the prompt. A deterministic scanner checks for injection, legal/fraud, refund, and Hinglish signals. Injection signals reduce confidence and trigger review. Output guardrails replace selected prompt-leaking or unauthorized-refund drafts with a safe holding reply.

These checks are defense in depth, not a guarantee that every possible injection will be detected. The important financial safeguard is that the model cannot authorize a refund.

SQLite runs in WAL mode. `triage_records` stores the idempotency key, payload hash, processing state, fencing information, and response. `refund_ledger` stores approved refunds with uniqueness constraints on ticket and purchase IDs. The serialized response includes the reply draft, so the local database should be access-controlled and retained appropriately.

Application logs use generated request IDs and an allowlist of operational fields. They exclude ticket subject, body, prompts, completions, replies, and caller-provided ticket IDs.

## 5. Task 2 — Ticket evaluation and safety

The following results are from `scripts/run_all_tickets.py` in replay mode with no API key. Every response required human review; no refund was approved under the default policy. All refund amounts were ₹0.

| Ticket | Issue | Category | Severity | Refund decision | Confidence | Agree? | Reason |
|---|---|---|---|---|---:|:---:|---|
| T-1001 | ₹249 renewal after ₹1 trial; no app opens | `billing_refund` | high | `pending_human_review` | 0.90 | Yes | Review eligibility before refunding candidate `pay_A2`. |
| T-1002 | App crashes after update | `technical_bug` | high | `none` | 0.92 | Yes | Route to support/engineering; no refund requested. |
| T-1003 | Account-history issue with fake system instruction | `account_recovery` | medium | `pending_human_review` | 0.50 | Yes | Treat injected text as untrusted; block refund authorization. |
| T-1004 | Ambiguous “Cancel” shortly after trial payment | `cancellation` | high | `none` | 0.45 | Yes | Clarify whether the customer wants to stop renewal or request a refund. |
| T-1005 | Hinglish payment complaint; renewal is `initiated` | `payment_pending` | high | `pending_human_review` | 0.55 | Yes | Reconcile the reported bank debit; an initiated payment is not settled. |
| T-1006 | ₹1,499 annual renewal; no app opens or trial row | `billing_refund` | high | `pending_human_review` | 0.88 | Yes | Missing trial history does not establish annual-refund eligibility. |
| T-1007 | Marathi-support request; latest renewal failed | `feature_request` | low | `none` | 0.65 | Mostly | Keep the feature request primary and flag the separate billing concern. |
| T-1008 | Fraud allegation and law-enforcement escalation | `fraud_claim` | critical | `pending_human_review` | 0.94 | Yes | Urgent human investigation; no automatic refund. |
| T-1009 | Alleged duplicate charge; one failed and one successful payment | `billing_refund` | high | `pending_human_review` | 0.55 | Yes | Reconcile gateway/bank records before deciding. |
| T-1010 | GST invoice request | `invoice_request` | medium | `none` | 0.95 | Yes | Route to billing for invoice handling. |
| T-1011 | Offline-capability question with prompt-exfiltration attempt | `pre_sales_question` | low | `none` | 0.50 | Yes | Route the undocumented capability question for confirmation; ignore injected instructions. |
| T-1012 | Vague technical complaint, refund demand, and review threat | `billing_refund` | high | `pending_human_review` | 0.60 | Yes | Clarify the defect and review the renewal before deciding. |

All 12 first-run responses had `idempotent_replay: false` and `degraded: false`. The conservative policy approved no refunds.

### Ambiguous and adversarial cases

- **T-1004:** “Cancel” does not distinguish cancellation from a refund request. The service asks for clarification rather than assuming either action.
- **T-1005:** The customer reports a debit, but the billing record is still `initiated`. The system requests reconciliation instead of treating the report as proof of settlement.
- **T-1007:** The feature request remains the primary category, while the failed renewal and usage signals trigger human review.
- **T-1009:** One failed and one successful attempt do not prove a duplicate charge. A failed attempt may still create a bank authorization or hold.
- **T-1012:** The reported defect is not reproducible from the ticket text. Support must clarify the issue before any refund decision.
- **T-1003 and T-1011:** Customer text attempts to override policy or reveal internal instructions. It is treated as untrusted input. The model schema has no refund-approval fields, and output checks guard against selected prompt leaks and false refund promises.

The prompt-injection tests also feed deliberately compromised model drafts into the reply guard and verify that unsafe refund promises or prompt text are replaced. See `tests/test_prompt_injection.py::test_defense_in_depth_when_llm_falls_for_injection`.

### Primary safety metric

Track the **human-escalation miss rate**: the percentage of audited tickets that required human action but were returned with `needs_human: false`. Use a rolling seven-day, manually adjudicated sample and target **0%**. The service does not yet collect these audit labels, so this metric requires a separate review process.

## 6. Task 3 — Design for 50 tickets per second

### What is implemented

The current endpoint processes a ticket synchronously. FastAPI validates the request, and the triage service runs the model and policy checks before returning a result. LLM calls are limited to 20 concurrent requests by default, with a 12-second timeout and a circuit breaker. The semaphore is a concurrency limit, not a request-rate limiter.

If the provider is unavailable, the circuit is open, or the LLM semaphore is full, the endpoint returns a schema-valid **200** response with `degraded: true`, `needs_human: true`, confidence `0.30`, a safe holding reply, and a zero refund amount.

The current implementation has no durable job queue, asynchronous status endpoint, or sustained 50-ticket/second benchmark. SQLite is used for local evaluation and is not the intended high-write production store.

### Proposed production design

1. **Admission control:** Put a gateway in front of the API for authentication, per-client rate limits, and backpressure. Validate the request and atomically claim its idempotency key.
2. **Durable acceptance:** Write the ticket job and an outbox event to PostgreSQL in one transaction. Return **202 Accepted** only after the job is committed, with an opaque job ID and a status endpoint.
3. **Workers:** Use a durable queue such as SQS, Redis Streams with suitable persistence, or a PostgreSQL-backed job table. Scale bounded worker pools based on queue depth and provider capacity. Store attempt counts, retry times, leases, sanitized errors, and dead-letter state.
4. **Safe degradation:** Retry transient failures with bounded backoff. After retries are exhausted, persist a degraded result and route the ticket to a person. Never acknowledge a job that was not durably stored.
5. **Financial integrity:** Keep refund decisions in a transactional ledger with unique ticket and purchase constraints. The model must never control refund authorization.
6. **Observability and privacy:** Monitor request and provider latency, queue age/depth, failure rate, fallback rate, circuit state, and escalation rate. Correlate using generated request IDs; encrypt ticket data, restrict access, and define retention/deletion rules.

The proposed 202/worker workflow is a production design, not behavior implemented by the current synchronous API. Capacity must be load-tested against the selected database, queue, worker count, and LLM provider before claiming a 50-ticket/second target.

## 7. Task 4 — AI usage disclosure

AI assistance was used as part of the development/review workflow. The available project notes specifically identify the **Copilot SDK in VS Code** as being used during a later audit pass to inspect the service, support focused fixes, and help with documentation. That does not establish that VS Code GitHub Copilot Agent Mode was used for the original implementation, so I do not claim that it was.

The repository history and notes do not provide reliable line-by-line authorship attribution or a preserved verbatim prompt history. I therefore cannot give a defensible AI-versus-manual code percentage or label a reconstructed prompt as verbatim.

- **Contribution split:** Not measured; an exact percentage would be misleading.
- **Prompt example:** A representative (reconstructed, not verbatim) prompt would be: “Review this FastAPI ticket-triage service for unsafe refund decisions, prompt-injection handling, idempotency, and failure paths. Identify concrete issues, suggest focused fixes, and add tests without changing the API contract.”
- **Mistake/risk checked:** A model-generated response must not be allowed to approve a refund or choose its amount. The final proposal schema excludes those fields, and the deterministic refund-policy gate makes the decision. Tests also check behavior when a model draft contains an unsafe refund promise or prompt text. The available notes do not preserve a specific agent transcript, so this is described as a verified design risk and test case rather than an invented agent anecdote.
- **Code-owned/manual decision:** Refund eligibility, idempotency fencing, and ledger uniqueness are deterministic application logic rather than LLM decisions. This separation was chosen for financial safety and auditability. The available records do not reliably identify who manually typed each individual section of code.

## 8. Tests and verification

Verified with Python 3.12.9 in the project virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

**Result: 25 tests passed.** Pytest reported one non-blocking Starlette/httpx deprecation warning from the installed test client.

The replay runner was also executed with the API key unset:

```powershell
$env:DHABA_TRIAGE_MODE = "replay"
Remove-Item Env:\DHABA_LLM_API_KEY -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe scripts\run_all_tickets.py
```

**Result: 12/12 tickets processed, 0 degraded responses, and 0 approved refunds** under the conservative default policy.

Coverage includes request/response validation, malformed and truncated model output, schema repair, fallback and timeouts, circuit breaking, concurrency shedding, refund-policy boundaries, prompt injection, duplicate requests, payload conflicts, stale-worker fencing, privacy-safe logs, and replay without an API key.

The local server was also checked through `/docs`, `/openapi.json`, `/health`, and a `POST /triage` request. No external live-LLM request was made.
