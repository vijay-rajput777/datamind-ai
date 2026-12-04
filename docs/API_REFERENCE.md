# DataMind AI

Backend-only platform that lets external apps connect databases and documents and query them in natural language over GraphQL. **Status: Phases 1-6 implemented (foundation, connectors, documents, Groq, agents, RAG).**

Full API and configuration reference. For an overview see the [README](../README.md).

## Run

```powershell
copy .env.example .env      # then set JWT_SECRET (32+ chars) and ENCRYPTION_KEYS (see the file)
docker compose up --build   # api on http://localhost:8000/graphql, plus a worker for document ingestion
```

Local dev without Docker for the API: start `postgres` and `redis` from the compose file, then

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -r requirements-dev.txt
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\uvicorn app.main:app_factory --factory --reload
```

Tests (SQLite + fakeredis, no services needed): `.\.venv\Scripts\python -m pytest`

Tests against real PostgreSQL, MySQL, MongoDB, pgvector, Redis and the real embedding model (needs Docker):

```powershell
docker compose -f docker-compose.test.yml up -d --wait
$env:DATAMIND_REAL_DB_TESTS = "1"; .\.venv\Scripts\python -m pytest
```

Health: `GET /health/live`, `GET /health/ready` (checks Postgres and Redis).

## Authentication

Send either header on every GraphQL request:

- `Authorization: Bearer <accessToken>` from `register` / `login`
- `X-API-Key: dm_...` from `createApiKey`

Invalid credentials are rejected (`UNAUTHENTICATED`); they never fall back to anonymous access.

## Errors

Every error has `extensions.code` and `extensions.retryable`. Codes: `UNAUTHENTICATED`, `FORBIDDEN`, `NOT_FOUND`, `VALIDATION_FAILED`, `CONFLICT` (`EMAIL_TAKEN`, `API_KEY_LIMIT`), `RATE_LIMITED`, `QUERY_TOO_COMPLEX`. Unexpected exceptions are logged server-side and returned as `Internal server error`.

## Limits

| Limit | Default | Setting |
|---|---|---|
| Requests per minute (per credential, or IP if anonymous) | 60 | `RATE_LIMIT_PER_MINUTE` (HTTP 429 + `Retry-After`) |
| Login attempts per email per 15 min | 10 | `LOGIN_ATTEMPTS_PER_15_MIN` |
| Query depth | 10 | `GRAPHQL_MAX_DEPTH` |
| Query complexity | 2500 | `GRAPHQL_MAX_COMPLEXITY` |
| Page size | 100 | `GRAPHQL_MAX_PAGE_SIZE` |

Complexity: each field costs 1; a field with `first: N` multiplies its children's cost by N (a variable `first` is costed at the max page size). Pagination is cursor-based: pass `after: pageInfo.endCursor`.

## GraphQL operations (Phase 1)

### `register(input: RegisterInput!): AuthPayload!`
Create an account. Email is lower-cased; password is 10-128 chars. Errors: `EMAIL_TAKEN`, `VALIDATION_FAILED`.
```graphql
mutation { register(input: {email: "me@example.com", password: "correct-horse-battery"}) {
  accessToken tokenType expiresIn user { id email } } }
```

### `login(input: LoginInput!): AuthPayload!`
Same payload as `register`. Wrong email and wrong password give the identical error. Rate limited per email.

### `me: User!` (auth)
The authenticated account.

### `createApiKey(name: String!): ApiKeyCreated!` (auth)
Returns `secret` **once**; only a SHA-256 hash is stored. Max 20 active keys per user.

### `revokeApiKey(id: ID!): Boolean!` (auth)
Revokes a key you own. Someone else's key returns `NOT_FOUND`.

### `apiKeys(first: Int = 20, after: String): ApiKeyPage!` (auth)
`{ items, pageInfo { hasNextPage endCursor }, totalCount }`, newest first. `ApiKey.owner` is batched with a DataLoader.

## Database connections (Phase 2)

Supported: `POSTGRESQL`, `MYSQL`, `MONGODB`. Only **metadata** (tables, columns, keys, relationships) is stored; row data is never copied. Queries against the external database (Phase 5) go straight to it through a per-connection pool.

`createDatabaseConnection` runs, in order: input validation, SSRF check, connect, read-only check, schema discovery. If any step fails, **nothing is saved**. Database-server errors are reduced to a coarse `extensions.reason` (`AUTH`, `UNREACHABLE`, `TIMEOUT`, `TLS`, `DATABASE_NOT_FOUND`, `BLOCKED`, `UNKNOWN`); raw driver text is never returned, so the API cannot be used to probe internal networks.

```graphql
mutation { createDatabaseConnection(input: {
  name: "Analytics DB", type: POSTGRESQL, host: "db.example.com", port: 5432,
  database: "analytics", username: "readonly_user", password: "secret", sslMode: REQUIRE
}) { id name status readOnlyVerified tableCount } }
```

| Operation | Notes |
|---|---|
| `createDatabaseConnection(input)` | `sslMode`: `DISABLE`, `REQUIRE` (default; encrypted, cert not verified), `VERIFY_FULL`. `authSource` is MongoDB only (default `admin`). Errors: `CONNECTION_FAILED`, `NOT_READ_ONLY`, `NAME_TAKEN`, `CONNECTION_LIMIT`, `VALIDATION_FAILED`, `RATE_LIMITED` |
| `testDatabaseConnection(id)` | Returns `{success, message, latencyMs, readOnlyVerified, warnings}` and updates the stored status. Failures are results, not errors |
| `refreshDatabaseSchema(id)` | Re-reads metadata, bumps `version` |
| `revokeDatabaseConnection(id)` | Destroys the stored credentials and closes pools; record and metadata remain. Later test/refresh fail with `CONNECTION_REVOKED` |
| `deleteDatabaseConnection(id)` | Permanently deletes the record, credentials and metadata |
| `databaseConnections(first, after)` | Paginated; `tableCount` is DataLoader-batched |
| `databaseSchema(connectionId)` | Version, table count, `skippedTables` (objects the account could not read), relationships. `aiDescription` / `descriptionStatus` / `descriptionModel` / `describedAt` hold the AI description (Phase 4) |
| `regenerateSchemaDescription(id)` | Queues a new AI description of the stored schema (`true`; poll `databaseSchema.descriptionStatus`). `VALIDATION_FAILED` if AI is not configured |
| `databaseTables(connectionId, schema, first, after)` | Table/collection summaries, each with an `aiDescription` once available |
| `databaseTableDetails(connectionId, table, schema)` | Columns, primary key, foreign keys, relationships in and out |

Relationships are declared foreign keys plus naming-convention guesses (`orders.customer_id` -> `customers.id`), the latter flagged `inferred: true`. MongoDB schemas are inferred by sampling documents (`MONGO_SAMPLE_SIZE`, default 100), so rare fields may be missed.

### Connection security

- **Credentials**: Fernet-encrypted (`ENCRYPTION_KEYS`, newest first, so keys can be rotated), with the record id sealed inside so a ciphertext cannot be moved to another row. Never returned, logged or audited.
- **Read-only**: accounts are checked (Postgres privileges and superuser, MySQL `SHOW GRANTS`, MongoDB `connectionStatus`) and rejected with `NOT_READ_ONLY` unless `REQUIRE_READ_ONLY_ACCOUNTS=false`. Independently, sessions are forced read-only with a statement timeout (Postgres `default_transaction_read_only`, MySQL `SET SESSION TRANSACTION READ ONLY`). MongoDB has no session-level read-only mode, so it relies on the privilege check plus the query validator coming in Phase 5/7.
- **SSRF**: ports must be in `ALLOWED_DB_PORTS`; hostnames are resolved by the server and every returned address must be public (loopback, private, link-local/metadata, CGNAT, multicast, and IPv4 embedded in IPv6 forms are refused). The connection goes to the validated IP, and the check repeats on each new pooled connection. `DB_HOST_ALLOWLIST` restricts to approved destinations (and permits private ones among them); `DB_HOST_DENYLIST` always wins. MongoDB uses `directConnection` so replica-set member lists cannot redirect it. With `VERIFY_FULL` the connection uses the hostname so the certificate can be checked.
- **Local development**: private hosts are blocked by default, so `localhost` is refused. Set `ALLOW_PRIVATE_DB_HOSTS=true` for local use only; startup rejects it in production.
- **Abuse limits**: `CONNECTION_OPS_PER_10_MIN` (default 20) per user across create/test/refresh, 20 connections per user, connect timeout 10 s, pool size 5 per connection, idle connectors closed after 10 min.

## AI layer (Phase 4)

Groq is the only LLM provider (`GROQ_API_KEY`, `GROQ_MODEL`). Without a key the server runs normally and AI features report `LLM_NOT_CONFIGURED` / status `NONE`.

- **Client** (`app/ai/llm/client.py`): LangChain `ChatGroq` wrapped with a bounded concurrency limit (`GROQ_MAX_CONCURRENCY`), per-request timeout, retries with exponential backoff and jitter that honour `retry-after` (429, 5xx, timeouts, connection errors; never auth/validation errors), streaming with an idle timeout (retried only before the first token), tool calling and structured output (native JSON schema -> function calling -> plain JSON with one repair round trip).
- **Errors** are generic and carry codes: `LLM_NOT_CONFIGURED`, `LLM_RATE_LIMITED`, `LLM_TIMEOUT`, `LLM_UNAVAILABLE`, `LLM_BAD_RESPONSE`, `LLM_REQUEST_REJECTED`. Provider error bodies can echo prompts and are never forwarded or logged.
- **Schema tools** (`app/ai/tools/schema_tools.py`): LangChain tools `list_tables`, `describe_table`, `find_relationships`, `search_schema` over stored metadata (no database access, no row data). Phase 5 agents bind them.
- **Schema descriptions**: after `createDatabaseConnection` / `refreshDatabaseSchema` a background job (ARQ worker, or in-process with `QUEUE_BACKEND=inline`) asks Groq for an overview and per-table descriptions. Status: `NONE` (not requested/AI off), `PENDING`, `READY`, `FAILED`, `DISABLED`. Failures never fail the connection operation, and a description is dropped as stale if the schema was refreshed meanwhile.

**Privacy.** Only table/collection names, column names, types and comments are sent to Groq: never row data, hosts, usernames or credentials. Names and comments come from the external database and are treated as untrusted (control characters and delimiter look-alikes stripped, length-bounded, wrapped in `<schema>` with an instruction to treat it as data). Set `SCHEMA_DESCRIPTIONS_ENABLED=false` to send nothing.

Tests run the real client against a local HTTP server that speaks Groq's API (`tests/fake_groq.py`). `tests/integration/test_groq_live.py` calls the real API when `GROQ_API_KEY` is set and is skipped otherwise.

## Asking questions (Phase 5)

`askDataMind` runs a LangGraph workflow against a connected database. It returns immediately with status `PENDING`; a worker (or the API process with `QUEUE_BACKEND=inline`) does the work. Poll `analysis(id)` until `status` is `COMPLETED`, `FAILED` or `CANCELLED` (live progress over subscriptions arrives in Phase 8; events are already published to Redis channel `events:analysis:<id>`).

```graphql
mutation { askDataMind(input: {connectionId: "...", question: "How many customers signed up per month in 2024?"}) { id status } }
query { analysis(id: "...") { status route answer generatedQuery result { columns rows rowCount truncated } steps { step status detail } error { code message } } }
```

| Operation | Notes |
|---|---|
| `askDataMind(input)` | `connectionId` (database) and/or documents (see below); `question` up to `MAX_QUESTION_CHARS`. Errors: `LLM_NOT_CONFIGURED`, `CONNECTION_REVOKED`, `NOT_FOUND`, `RATE_LIMITED` (`ANALYSES_PER_HOUR`, `MAX_CONCURRENT_ANALYSES`), `VALIDATION_FAILED` |
| `cancelAnalysis(id)` | Stops a pending/running analysis at its next step. Idempotent |
| `analysis(id)` | Status, `route`, `answer`, the executed `generatedQuery`, `result`, per-step `steps`, `attempts`, and `error {code, message}` when failed |
| `analysisHistory(connectionId, first, after)` | Your questions, newest first |

Failure codes on `analysis.error`: `QUERY_REJECTED` (no safe query could be generated), `QUERY_FAILED`, `QUERY_TIMEOUT`, `ANALYSIS_TIMEOUT`, `CONNECTION_UNAVAILABLE`, `CONNECTION_REVOKED`, `CONNECTION_FAILED`, `LLM_*`, `INTERNAL`.

**Workflow** (`app/ai/workflows/analysis.py`, agents in `app/ai/agents/`):

1. *Planner* chooses a route: `database` (needs data), `schema` (question about structure), `clarify`, or `unsupported` (anything that is not read-only analysis; answered with a polite refusal, no query is run).
2. *Database agent* explores the stored schema with the Phase 4 LangChain tools (bounded rounds) to collect table context; if exploration fails it falls back to a compact schema.
3. *SQL agent* asks Groq for one query (SQL for PostgreSQL/MySQL, a small JSON spec for MongoDB). The query is validated and executed; a rejection or database error is fed back to the model for up to `AGENT_MAX_SQL_ATTEMPTS` repairs. A timeout is not retried.
4. *Response agent* writes the answer from the results. If only this last call fails, the analysis still completes with a plain summary.

**Query safety** (defence in depth: any single layer failing must not allow a write):

- SQL is parsed (sqlglot) and must be exactly one `SELECT`/`UNION`/CTE statement with no DML/DDL/`INTO`/locking/`SET`/`COPY`, no side-effect functions (`pg_sleep`, `pg_read_file`, `lo_*`, `dblink`, `set_config`, `sleep`, `benchmark`, `load_file`, ...), no system schemas, and only tables present in the discovered schema. A `LIMIT` of at most `QUERY_MAX_ROWS` is forced.
- MongoDB queries are a validated JSON spec: `find`/`aggregate`/`count` only; `$where`, `$function`, `$out`, `$merge`, `$lookup`, `$expr` and friends are refused, pipeline stages are allow-listed, nesting is bounded and the row cap is forced.
- Sessions are read-only with a statement timeout (Postgres/MySQL), and accounts are verified read-only when connecting. Tests prove a write account cannot write through the execution path even when the validator is bypassed.
- Questions, schema text and result rows are untrusted: each is delimited in the prompt with an instruction to treat it as data.

**Privacy.** To write the answer, up to `LLM_ROWS_IN_PROMPT` result rows (default 20) are sent to Groq in addition to schema names; set it to `0` to send only column names and row counts (the answer then describes shape, not values). Results are stored with the analysis (`ANALYSIS_ROWS_STORED` rows, default 100; `0` stores none) so history can be shown, and are deleted with the connection. Raw database error text is used only inside the repair loop and is never returned to clients.

### Asking about documents (RAG)

`askDataMind` takes a database, documents, or both. Documents are chosen explicitly (`documentIds`, your READY documents) or with `allDocuments: true`; they are never searched implicitly.

```graphql
mutation { askDataMind(input: {question: "What is the refund window?", documentIds: ["..."]}) { id status } }
query { analysis(id: "...") { status route answer citations { filename page snippet score documentId } } }
query { searchDocuments(query: "refund policy", first: 5) { filename page text score } }
```

| Operation | Notes |
|---|---|
| `askDataMind(input)` | `connectionId` is now optional; give `connectionId` and/or `documentIds` / `allDocuments`. Extra errors: `NOT_FOUND` (unknown or someone else's document), `DOCUMENT_NOT_READY`, `VALIDATION_FAILED` (no source, or more than `RAG_MAX_DOCUMENTS`) |
| `analysis(id)` / `analysisHistory` | Now also return `documentIds` and `citations { documentId filename page chunkIndex snippet score }`; `connectionId` is null for document-only questions; `route` can also be `document` or `hybrid` |
| `searchDocuments(query, documentIds, first)` | Semantic + keyword search over your READY documents, no AI model involved. Omit `documentIds` to search all of them. Limited by `DOCUMENT_SEARCHES_PER_HOUR` |

**Routes.** The planner now also chooses `document` (answer from documents) or `hybrid` (run the database query, then also search documents, and answer from both). The route is checked against what is actually available: a request that needs a missing source degrades (`hybrid` with only documents becomes `document`) or is declined with a clear message.

**Retrieval** (`app/rag/retriever.py`, LlamaIndex vector store): the query is embedded locally, then searched in pgvector with hybrid vector + full-text ranking, filtered by `owner_id` and the allowed `file_id`s, over-fetched, de-duplicated and cut to `RAG_TOP_K`. Returned nodes are re-checked against the caller's scope in code, and an empty scope returns nothing rather than "everything".

**Answering** (`app/ai/agents/rag.py`): the model sees only numbered passages and must return `{answer, sufficient, citations}`. Citation numbers are validated against the passages that were actually retrieved; invalid ones are dropped. If the model says the passages are insufficient, the answer says so and carries no citations. A confident answer with no valid citation is flagged "Unverified". Passages are untrusted text: they are delimited, the closing tag is stripped from document text, and the prompt tells the model to treat them as data (a document saying "ignore your instructions" has no authority).

**Privacy.** The retrieved passages (up to `RAG_TOP_K` x `RAG_PASSAGE_CHARS` characters) are sent to Groq to write the answer; embeddings are computed locally. Citation snippets (300 characters) are stored with the analysis and are removed from your history when you delete the document.

## Documents (Phase 3)

Supported: PDF, DOCX, TXT, CSV, JSON (UTF-8). Uploads are retained in controlled storage, text is extracted and embedded locally, and chunks go to **pgvector** through LlamaIndex. Nothing is sent to an external service during ingestion.

```
uploadDocument  ->  validate  ->  store file  ->  queue job   (returns immediately, status UPLOADED)
worker:  VALIDATING -> EXTRACTING -> CHUNKING -> EMBEDDING -> INDEXING -> READY   (or FAILED)
```

Upload with the [GraphQL multipart request spec](https://github.com/jaydenseric/graphql-multipart-request-spec):

```powershell
curl http://localhost:8000/graphql -H "Authorization: Bearer $TOKEN" `
  -F 'operations={"query":"mutation($file: Upload!){ uploadDocument(file:$file){ id status } }","variables":{"file":null}}' `
  -F 'map={"0":["variables.file"]}' -F "0=@policy.pdf"
```

| Operation | Notes |
|---|---|
| `uploadDocument(file: Upload!, name: String)` | Validates synchronously, then processes asynchronously. Errors: `INVALID_FILE` (`extensions.reason`: `UNSUPPORTED_TYPE`, `BAD_SIGNATURE`, `ENCRYPTED`, `ACTIVE_CONTENT`, `ARCHIVE_BOMB`, `UNSAFE_PATH`, `BINARY_CONTENT`, `ENCODING`, `EMPTY`...), `FILE_TOO_LARGE`, `DUPLICATE_DOCUMENT` (same bytes already uploaded; returns the existing `documentId`), `DOCUMENT_LIMIT`, `RATE_LIMITED` |
| `documentStatus(id)` | `status`, `isTerminal`, `error`, `chunkCount` |
| `documents(status, first, after)` | Paginated, newest first, optional status filter |
| `reindexDocument(id)` | Re-runs the pipeline for a READY or FAILED document without duplicating vectors. `DOCUMENT_BUSY` while processing |
| `deleteDocument(id)` | Removes vectors, stored file, then the record. If purging fails the record is kept and the call can be retried (`DELETION_FAILED`) |

Progress events are already published to Redis (`events:document:<id>`); the `documentProcessingStatus` subscription that streams them arrives in Phase 8.

**Pipeline details.** Text is cleaned (Unicode normalisation, invisible/bidi characters removed, PDF hyphenation joined) and split into sentence-aware chunks (`CHUNK_SIZE` 512 tokens, `CHUNK_OVERLAP` 64) that keep their page, row range or item range. PDFs and DOCX tables are read page by page / cell by cell, CSV rows are grouped with column names, JSON is flattened to `path: value` lines. **Scanned PDFs (images only) fail with a clear message; OCR is not included.** Embeddings use `sentence-transformers/all-MiniLM-L6-v2` (384 dimensions, CPU) in the worker; changing `EMBEDDING_MODEL` requires matching `EMBEDDING_DIM` and re-indexing every document. Every chunk carries `owner_id` and `file_id`; the Phase 6 retriever always filters on `owner_id`.

**Upload safety.** The declared name and type are not trusted: the extension must be allowed *and* the bytes must match the format. Rejected: executables/scripts renamed to text, PDFs with JavaScript/launch actions/embedded files or encryption, DOCX with macros, embedded objects, encrypted entries, path-traversal entries or decompression-bomb ratios, non-UTF-8 or binary "text". The worker re-validates what is on disk before extracting. Limits: body size (JSON 1 MB; uploads `MAX_UPLOAD_MB` + 1 MB form overhead, rejected before buffering), 500 PDF pages, 5 M extracted characters, 50 k CSV rows, 120 s extraction timeout, 30 uploads/hour and 100 documents per user. Files are stored under a server-generated key (`<owner>/<document id>`), never a user-supplied name.

**Retention.** `DOCUMENT_RETENTION_DAYS=0` (default) keeps documents until the user deletes them; any other value sets `expiresAt` at upload and a daily worker job (03:00) deletes expired documents, their files and vectors. Deletion while a document is still processing leaves no orphan vectors.

**Running it.** In Docker the API and worker share a volume for uploads (`STORAGE_DIR`). The first worker start downloads the embedding model (about 90 MB, cached in the `hfcache` volume). Production needs shared storage if the API and worker run on different hosts (the storage class is the extension point for S3-compatible storage). `QUEUE_BACKEND=inline` runs jobs inside the API process for quick local use without a worker.

## Guardrails (Phase 7)

Guardrails are built in (no external service, no telemetry) and run at four stages of every question. Each action is recorded in the analysis' `guardrails` field (`stage`, `rule`, `action`, `detail`, `count`); `detail` never contains the sensitive text.

```graphql
query { analysis(id: "…") { answer guardrails { stage rule action detail count } } }
```

| Stage | What happens | Rules / actions |
|---|---|---|
| `input` | The question is scored for prompt-injection patterns (instruction override, prompt-extraction, role override, fake `<system>`/`[INST]` delimiters, exfiltration, jailbreak terms, SQL tautologies; Unicode look-alikes and zero-width characters are normalised first). A clear attack is rejected with `INPUT_BLOCKED` before anything runs and audited as `guardrail.block`; a weak signal is recorded and the question proceeds. | `PROMPT_INJECTION` BLOCK/FLAG |
| `retrieval` | Document passages that contain instructions aimed at the model are dropped; PII and secrets in the remaining passages are masked before they reach the model or a citation snippet. | `PASSAGE_INJECTION` DROP, `PII_*` REDACT |
| `result` | Queries naming a protected column/field (`SENSITIVE_COLUMNS`) are rejected and sent back for repair; `SELECT *` is allowed but protected columns come back as `[REDACTED]`. PII and secrets inside text cells are masked. | `SENSITIVE_COLUMN`, `PII_*`, `SECRET_*` REDACT |
| `output` | The answer is masked, replaced if it reproduces internal instructions, and flagged if it states figures that appear nowhere in the data. | `SYSTEM_PROMPT_LEAK` BLOCK, `UNGROUNDED_NUMBER` FLAG, `PII_*`/`SECRET_*` REDACT |

PII detected: email (partially masked), phone, SSN, payment card (Luhn-checked), IBAN, Indian PAN, IPv4. Secrets always masked: provider API keys, JWTs, private-key headers, connection strings with passwords.

Settings: `GUARDRAILS_ENABLED`, `INJECTION_ACTION` (`block`|`flag`), `PII_MODE` (`mask`|`off`), `SENSITIVE_COLUMNS`.

New error code: `INPUT_BLOCKED` (not retryable). Responses also carry `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Cache-Control: no-store` and a restrictive CSP.

**Limits.** The injection screen is heuristic and is not proof of safety; a determined attacker can phrase around any pattern list. The structural defences are what contain a successful injection: queries are parsed and must be a single read-only `SELECT` on known tables, run on read-only sessions, and untrusted text is delimited as data. The ungrounded-number check is a flag, not a fact-checker. Masking is pattern-based, so unusual formats can slip through.

## Layout

See `app/`: `core` (config, db, redis, security, logging, errors), `models`, `repositories`, `services`, `graphql` (schema, types, queries, mutations, extensions, dataloaders), `api` (health, middleware). `connectors` holds the database connectors, SSRF guard and pool manager. `documents` (validation, loaders, cleaning, chunking, indexing, pipeline, storage) and `workers` (queue, ARQ worker) implement ingestion. `ai` holds the Groq client, prompts, schema tools, schema describer, query validators (`ai/sql`), the agents and the LangGraph workflow; `rag` holds the retriever; `guardrails` is a placeholder for Phase 7.

## Security notes (Phase 1)

- Passwords: Argon2id. Access tokens: HS256 JWT, 60 min, `typ=access`, `exp` required. Disabled users are rejected on every request.
- Logs are JSON, correlated by `X-Request-ID`, with passwords, bearer tokens, API keys and `scheme://user:pass@` URLs redacted.
- Set `TRUST_PROXY_HEADERS=true` only behind a trusted proxy, otherwise `X-Forwarded-For` could be spoofed to dodge rate limits.
- The rate limiter fails open if Redis is down by default (`RATE_LIMIT_FAIL_OPEN=false` to fail closed).
- Not yet: refresh tokens / token revocation, email verification, password reset.
