# Payment Reconciliation Engine (n8n + Python)

Month-end reconciliation for a web shop, automated end to end. A fictional US store,
**Sunset Trail Outfitters**, uploads three exports — orders (Shopify-style), card payments
(Stripe-style balance export) and the bank statement. The engine matches
**order → charge → payout → bank deposit**, flags everything that does not reconcile,
explains each issue in plain English and returns an Excel workbook ready for the accountant.

n8n orchestrates (form, waiting, signature check, AI summary, email, job history).
Python does the heavy lifting n8n is not built for (data cleaning, fuzzy matching, statistics, Excel).

> All data in this repository is synthetic, generated with Faker. No real company or person.

## Architecture

```
n8n                                              recon-engine (FastAPI, Docker)
───                                              ─────────────────────────────
Form (3 CSV files) ──POST /jobs (signed)───────▶ 202 + job_id at once
                                                  │  background worker:
Wait node (resume on webhook, time limit) ◀──────┘  pandas clean → match → detect → Excel
   │  callback signed HMAC-SHA256(timestamp.body)
   ├─ verify signature + 5-minute freshness
   ├─ GET /jobs/{id}/report (Excel)
   ├─ LLM writes the summary from the totals JSON (it never does arithmetic)
   ├─ email to the accountant with the workbook attached
   └─ job history in Postgres (schema `reconciliation`)
Failure lane: service down (retries + alert), timeout, bad file (clear message to uploader),
invalid / expired signature.
```

The service has **no public port**: n8n reaches it over the internal Docker network.

## What it detects

| Issue | Rule |
|---|---|
| Charge without order | card charge with no order of that customer/amount in the date window |
| Order without charge | paid order with no card charge within 48 h |
| Amount mismatch | order and charge paired by customer + date, but amounts differ |
| Duplicate charge | same customer and amount charged twice within 24 h, only one order |
| Payout missing in bank | processor payout with no bank deposit of that amount within 5 days |
| Refund without order | refund pointing to a charge that is not linked to any order |
| Anomalous sales day | robust z-score (median/MAD) of daily sales above 3.5 |

There is **no shared id** between the shop and the processor, so orders and charges are paired by
*amount + date window + fuzzy customer name* (`rapidfuzz`), with a greedy one-to-one assignment.
If the amounts differ, the name must be a near-exact match, so the engine never invents a mismatch
between two unrelated people.

Data cleaning handles mixed date formats, `$1,234.50` / `1.234,56` / `(45.10)` amounts, currency
spellings, typos and casing in names, `,` `;` `\t` `|` separators, alternative column names,
duplicated export rows and processor fees / multi-charge payouts / partial refunds.

## Accuracy (synthetic months with injected issues)

`generator/` builds a month (~350 orders) of deliberately dirty exports plus a `truth.json` listing
26 issues planted on purpose. `evaluation/` compares the engine output with that truth.

```
python -m evaluation.evaluate --seeds 7 21 42
```

| seed | expected | found | invented | invented (amount types) | recall | precision |
|---|---|---|---|---|---|---|
| 7 | 26 | 26 | 0 | 0 | 100.0% | 100.0% |
| 21 | 26 | 26 | 0 | 0 | 100.0% | 100.0% |
| 42 | 26 | 26 | 0 | 0 | 100.0% | 100.0% |

Recall = planted issues found; precision = found issues that were really planted.
Caveat: the generator and the engine were written together, so real exports will be harder.

## Excel report

Summary sheet (KPIs, issues by type, amount at risk, 3 charts), one sheet per issue type,
matched orders and payouts. Header styling, frozen header row, filters, money formats.
Every text cell is protected against formula injection (`=`, `+`, `-`, `@` are neutralised).

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/jobs` | signed | multipart: `orders`, `payments`, `bank` files + `resume_url` + `idempotency_key`. Returns **202** + `job_id`; the same key returns the existing job (**200**, `duplicate: true`) |
| GET | `/jobs/{id}` | signed | status, totals, error |
| GET | `/jobs/{id}/report` | signed | the Excel workbook |
| GET | `/health` | none | liveness |

Interactive docs at `/docs` (only reachable through an SSH tunnel; never exposed).

### No API key anywhere

There is no static API key. Every request carries `X-Recon-Timestamp` and
`X-Recon-Signature = HMAC_SHA256(HMAC_SECRET, f"{timestamp}.req.{METHOD}.{path}")`, valid for
5 minutes and only for that method and path. n8n never holds the secret: a Postgres function
(`reconciliation.sign_request`, security definer) returns the signature right before each call. So
nothing reusable is stored in n8n credentials, expressions or execution logs.

### Callback signature

When a job ends the service POSTs to the n8n `resume_url`:

```json
{"payload": "<exact JSON string>", "timestamp": 1797000000, "signature": "<hex>"}
```

`signature = HMAC_SHA256(HMAC_SECRET, f"{timestamp}.{payload}")`. The receiver recomputes it and
rejects mismatches and timestamps older than 5 minutes. Signing the exact string avoids JSON
re-serialisation differences. The callback host is allow-listed (`CALLBACK_ALLOWED_HOSTS`) to
prevent SSRF.

### Robustness

- Bad files (empty, binary, missing columns, unreadable dates) are rejected up front with **422** and a human-readable message.
- Uploads are capped (`MAX_FILE_MB`, default 15). A 10 MB payments export (~78k charges) runs in ~90 s with a 603 MB memory peak.
- One job at a time per container; job state in SQLite on a volume.
- Test hooks for the n8n side (`test_delay_seconds`, `test_callback=bad_signature|expired`) only work when `ALLOW_TEST_DELAY=true`; keep it `false` in real use.
- If the container restarts mid-job, the job is marked failed on start-up and n8n is told (signed), so nothing waits forever.

## Run it

```bash
cp .env.example .env        # set HMAC_SECRET, N8N_DOCKER_NETWORK, CALLBACK_ALLOWED_HOSTS
docker compose up -d --build
```

The compose file publishes no ports, caps memory/CPU/PIDs, runs read-only as a non-root user and
joins the existing n8n network as an external network (it does not modify n8n).

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest                                    # matching rules, loaders, signature, API, regression vs truth
python -m generator.generate --seed 7 --out data/seed7
```

## Layout

```
app/          FastAPI service: loaders (cleaning), engine (rules), report (Excel), signing, jobs
generator/    synthetic month generator with ground truth
evaluation/   recall / precision against the ground truth
tests/        pytest
samples/      one generated month (seed 7) and the Excel report it produces
```

## License

MIT
