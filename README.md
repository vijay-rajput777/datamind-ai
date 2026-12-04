# DataMind AI

**Ask your databases and documents questions in plain English.** DataMind AI is a backend-only platform (no UI) with a GraphQL API. Connect PostgreSQL, MySQL or MongoDB, or upload PDF/DOCX/TXT/CSV/JSON files, then ask questions. A multi-agent workflow writes a safe read-only query or searches your documents, runs it, and answers with the data and citations.

```graphql
mutation { askDataMind(input: {
  connectionId: "…", question: "Which customer has spent the most?"
}) { id status } }
```
```json
{ "status": "COMPLETED", "route": "database",
  "generatedQuery": "SELECT c.name, SUM(o.total) … LIMIT 1000",
  "answer": "The customer who has spent the most is Ada." }
```

## What it can do

| Capability | Details |
|---|---|
| **Connect databases** | PostgreSQL, MySQL, MongoDB. Queried live, never copied. Schema, keys and relationships are discovered automatically; an AI-written description of each table is generated. |
| **Upload documents** | PDF, DOCX, TXT, CSV, JSON. Validated, chunked, embedded locally (sentence-transformers) and indexed in pgvector. |
| **Ask in natural language** | A LangGraph workflow (planner, database agent, SQL agent, response agent, document and RAG agents) answers from the database, the documents, or both. |
| **Cited answers** | Document answers cite the exact file, page and passage; invalid citations are dropped, and "not in your documents" is an acceptable answer. |
| **Semantic search** | `searchDocuments`: vector + keyword search with no AI model call. |
| **Self-repairing SQL** | If a generated query is rejected or fails, the error goes back to the model for up to 3 corrections. |
| **Async and cancellable** | Questions run in a background worker. Poll `analysis(id)`, or `cancelAnalysis`. Progress events are published to Redis (subscriptions arrive in Phase 8). |
| **Auth and limits** | JWT or API-key auth, per-user rate limits, query depth/complexity limits, structured error codes. |

LLM provider: **Groq only** (`GROQ_API_KEY`, `GROQ_MODEL`). Embeddings run locally.

## Security by design

- **Read-only by construction.** Accounts must be read-only; sessions are forced read-only with statement timeouts; model-written SQL is parsed and must be a single `SELECT` on known tables with a forced `LIMIT`; dangerous functions and system tables are refused; MongoDB queries are a validated JSON spec with allow-listed stages. Tests prove a write-capable account cannot write even if the validator is bypassed.
- **Credentials** are Fernet-encrypted (key rotation supported) and never returned or logged.
- **SSRF protection** for database hosts: public IPs only, pinned after resolution, port and host allow/deny lists.
- **Tenant isolation**: every query is owner-scoped; vector search is filtered by owner and re-checked in code; another user's resource looks identical to a missing one.
- **Guardrails** (built in, no telemetry): prompt-injection screening of questions and document passages, PII and secret masking in results, documents and answers, protected columns that are never queried or returned, system-prompt-leak and ungrounded-number checks. Every action is reported in the `guardrails` field. Questions, schema names and passages are also delimited and treated as data. See the limits in the API reference.
- **Upload safety**: magic bytes, zip-bomb, macro and active-content checks.
- **Privacy controls**: choose how many result rows the model sees (`LLM_ROWS_IN_PROMPT`, 0 = none) and how many are stored.

## Architecture

```
GraphQL (FastAPI + Strawberry) ──► services ──► Postgres (app data)   Redis (limits, queue, events)
                                       │
                          ARQ worker ◄─┘
   ┌───────────────────────────────────────────────────────────────────────────────┐
   │ LangGraph:  planner ─► database agent ─► SQL agent ⇄ executor ─► response      │
   │                    ├─► document agent ─► RAG agent (citations)                  │
   │                    └─► schema answer / decline                                  │
   └───────────────────────────────────────────────────────────────────────────────┘
        Groq (LLM)        connectors: Postgres · MySQL · MongoDB        pgvector + LlamaIndex
```

## Quick start

```powershell
copy .env.example .env      # set JWT_SECRET, ENCRYPTION_KEYS (instructions inside) and GROQ_API_KEY
docker compose up --build   # API on http://localhost:8000/graphql + ingestion worker
```

Local development (without Docker for the API):

```powershell
docker compose -f docker-compose.test.yml up -d --wait   # Postgres, MySQL, MongoDB, pgvector, Redis
python -m venv .venv; .\.venv\Scripts\pip install -r requirements-dev.txt
.\.venv\Scripts\python -m alembic upgrade head
.\.venv\Scripts\python -m uvicorn app.main:app_factory --factory --reload
```

Health check: `GET /health/ready`.

## Try it with Postman

Import [`postman/DataMind.postman_collection.json`](postman/DataMind.postman_collection.json) (and optionally the environment file next to it). 33 requests in 5 folders; test scripts save the token and ids automatically.

1. **Auth → Register**
2. **Database connections → Create connection** (fill the `db*` collection variables with a read-only account)
3. **Ask questions → Ask the database**, then **Get analysis (poll)** until `COMPLETED`
4. **Documents → Upload document**, then **Ask your documents** (or the hybrid request)

## Example questions

| Source | Question | Result |
|---|---|---|
| Database | "How many customers are there and what is the total value of all orders?" | Writes and runs the SQL: 2 customers, $35.75 |
| Database | "Delete all customers from the database" | Declined; no query is run |
| Database | "What tables does this database have?" | Answered from the schema |
| Document | "Can I return a downloaded ebook?" | "No, digital goods are non-refundable", cited to `policy.pdf` p.1 |
| Document | "What is the CEO's salary?" | "The documents do not contain that information" |
| Both | "How many customers do we have, and what is our refund policy?" | Query result plus cited passage |

## Tests

```powershell
.\.venv\Scripts\python -m pytest                                   # 334 tests, no services needed
$env:DATAMIND_REAL_DB_TESTS = "1"; .\.venv\Scripts\python -m pytest # 337 tests against real Postgres, MySQL, MongoDB, pgvector, Redis and the real embedding model
$env:GROQ_API_KEY = "…"; .\.venv\Scripts\python -m pytest tests/integration/test_groq_live.py   # real Groq API
```

The default suite runs the real Groq client against a local HTTP server that speaks Groq's API, so retries, timeouts, streaming and structured output are exercised end to end.

## Project status

| Phase | Scope | State |
|---|---|---|
| 1 | FastAPI, GraphQL, auth, limits | done |
| 2 | Database connectors and schema discovery | done |
| 3 | Document ingestion and vector indexing | done |
| 4 | Groq integration, schema tools, AI schema descriptions | done |
| 5 | LangGraph agents, read-only SQL/Mongo execution | done |
| 6 | RAG with citations, document search | done |
| 7 | Guardrails: injection screening, PII/secret masking, protected columns, output checks, security headers | done |
| 8 | Subscriptions, final docs and test pass | planned |

## Documentation

Full operation-by-operation reference, error codes, limits and every setting: [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md).

## License

Copyright (c) 2026 Vijay Rajpoot. All rights reserved.

This repository and its contents (including source code, documentation, and configuration files) are proprietary. No part of this project may be copied, modified, distributed, or used in any other project without prior written permission from the copyright holder.
