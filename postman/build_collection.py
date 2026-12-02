"""Generates DataMind.postman_collection.json and DataMind.postman_environment.json.  python postman/build_collection.py"""

import json
from pathlib import Path

HERE = Path(__file__).parent
URL = "{{baseUrl}}/graphql"


def save(var: str, expr: str) -> list[str]:
    return [f"const j = pm.response.json();", f"const v = {expr};", f"if (v) pm.collectionVariables.set('{var}', v);"]


def tests(*extra: str, expect_ok: bool = True) -> dict:
    lines = ["pm.test('HTTP 200', () => pm.response.to.have.status(200));"]
    if expect_ok:
        lines.append("pm.test('no GraphQL errors', () => pm.expect(pm.response.json().errors, JSON.stringify(pm.response.json().errors)).to.be.undefined);")
    lines += list(extra)
    return {"listen": "test", "script": {"type": "text/javascript", "exec": lines}}


def gql(name, query, variables=None, auth=True, desc="", extra_tests=(), expect_ok=True, headers=None):
    hdrs = [{"key": "Content-Type", "value": "application/json"}] + (headers or [])
    item = {
        "name": name,
        "event": [tests(*extra_tests, expect_ok=expect_ok)],
        "request": {
            "method": "POST",
            "header": hdrs,
            "body": {"mode": "graphql", "graphql": {"query": query.strip(), "variables": json.dumps(variables or {}, indent=2)}},
            "url": {"raw": URL, "host": ["{{baseUrl}}"], "path": ["graphql"]},
            "description": desc,
        },
    }
    if auth:
        item["request"]["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": "{{accessToken}}", "type": "string"}]}
    else:
        item["request"]["auth"] = {"type": "noauth"}
    return item


def poll_script(var_status: str = "status"):
    return [
        "const a = pm.response.json().data.analysis;",
        "pm.collectionVariables.set('analysisStatus', a.status);",
        "console.log('status =', a.status);",
        "if (['PENDING','RUNNING'].includes(a.status)) console.log('Not finished: send this request again in a few seconds.');",
    ]


auth_folder = {
    "name": "1. Auth",
    "item": [
        gql(
            "Register",
            "mutation($i: RegisterInput!) { register(input: $i) { accessToken tokenType expiresIn user { id email } } }",
            {"i": {"email": "{{email}}", "password": "{{password}}"}},
            auth=False,
            desc="Creates the account and saves the token in {{accessToken}}. Re-running with the same email returns a conflict: use Login.",
            extra_tests=save("accessToken", "j.data && j.data.register.accessToken"),
        ),
        gql(
            "Login",
            "mutation($i: LoginInput!) { login(input: $i) { accessToken expiresIn user { id email } } }",
            {"i": {"email": "{{email}}", "password": "{{password}}"}},
            auth=False,
            extra_tests=save("accessToken", "j.data && j.data.login.accessToken"),
        ),
        gql("Me", "query { me { id email createdAt } }"),
        gql(
            "Create API key",
            "mutation { createApiKey(name: \"postman\") { apiKey { id name prefix } secret } }",
            desc="The secret is shown once and saved to {{apiKey}}. Use it with the X-API-Key header instead of a Bearer token.",
            extra_tests=save("apiKey", "j.data && j.data.createApiKey.secret") + save("apiKeyId", "j.data && j.data.createApiKey.apiKey.id")[1:],
        ),
        gql(
            "Me (using API key)",
            "query { me { email } }",
            auth=False,
            headers=[{"key": "X-API-Key", "value": "{{apiKey}}"}],
        ),
        gql("List API keys", "query { apiKeys(first: 20) { totalCount items { id name prefix createdAt lastUsedAt revokedAt } pageInfo { hasNextPage endCursor } } }"),
        gql("Revoke API key", "mutation($id: ID!) { revokeApiKey(id: $id) }", {"id": "{{apiKeyId}}"}),
        gql("Unauthenticated call (expect UNAUTHENTICATED)", "query { me { id } }", auth=False, expect_ok=False,
            extra_tests=["pm.test('UNAUTHENTICATED', () => pm.expect(pm.response.json().errors[0].extensions.code).to.eql('UNAUTHENTICATED'));"]),
    ],
}

conn_input = {
    "i": {
        "name": "{{dbName}}", "type": "{{dbType}}", "host": "{{dbHost}}", "port": "{{dbPort}}", "database": "{{dbDatabase}}",
        "username": "{{dbUser}}", "password": "{{dbPassword}}", "sslMode": "{{dbSslMode}}",
    }
}
create_body = json.dumps(conn_input, indent=2).replace('"{{dbPort}}"', "{{dbPort}}")

conn_folder = {
    "name": "2. Database connections",
    "item": [
        gql(
            "Create connection",
            "mutation($i: CreateDatabaseConnectionInput!) { createDatabaseConnection(input: $i) { id name type status readOnlyVerified tableCount schemaDiscoveredAt } }",
            conn_input,
            desc="Needs a READ-ONLY database account. Fill the db* collection variables first. Saves the id to {{connectionId}}.",
            extra_tests=save("connectionId", "j.data && j.data.createDatabaseConnection.id"),
        ),
        gql("List connections", "query { databaseConnections(first: 20) { totalCount items { id name type status tableCount } pageInfo { hasNextPage endCursor } } }"),
        gql("Test connection", "mutation($id: ID!) { testDatabaseConnection(id: $id) { success message latencyMs readOnlyVerified warnings } }", {"id": "{{connectionId}}"}),
        gql("Refresh schema", "mutation($id: ID!) { refreshDatabaseSchema(id: $id) { id schemaDiscoveredAt } }", {"id": "{{connectionId}}"}),
        gql(
            "Schema (with AI description)",
            "query($id: ID!) { databaseSchema(connectionId: $id) { version tableCount truncated skippedTables aiDescription descriptionStatus descriptionModel describedAt relationships { fromTable fromColumns toTable toColumns inferred } } }",
            {"id": "{{connectionId}}"},
        ),
        gql("Tables", "query($id: ID!) { databaseTables(connectionId: $id, first: 50) { totalCount items { name kind columnCount rowEstimate aiDescription } } }", {"id": "{{connectionId}}"}),
        gql(
            "Table details",
            "query($id: ID!, $t: String!) { databaseTableDetails(connectionId: $id, table: $t) { name kind primaryKey aiDescription columns { name type nullable primaryKey } foreignKeys { columns referencedTable referencedColumns } relationships { fromTable toTable inferred } } }",
            {"id": "{{connectionId}}", "t": "{{tableName}}"},
        ),
        gql("Regenerate AI schema description", "mutation($id: ID!) { regenerateSchemaDescription(id: $id) }", {"id": "{{connectionId}}"}),
        gql("Revoke connection", "mutation($id: ID!) { revokeDatabaseConnection(id: $id) { id status revokedAt } }", {"id": "{{connectionId}}"}),
        gql("Delete connection", "mutation($id: ID!) { deleteDatabaseConnection(id: $id) }", {"id": "{{connectionId}}"}),
    ],
}

upload_item = {
    "name": "Upload document (choose a file)",
    "event": [tests(*save("documentId", "j.data && j.data.uploadDocument.id"))],
    "request": {
        "method": "POST",
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{accessToken}}", "type": "string"}]},
        "header": [],
        "body": {
            "mode": "formdata",
            "formdata": [
                {"key": "operations", "type": "text", "value": json.dumps({
                    "query": "mutation($file: Upload!, $name: String) { uploadDocument(file: $file, name: $name) { id name status sizeBytes } }",
                    "variables": {"file": None, "name": None},
                })},
                {"key": "map", "type": "text", "value": json.dumps({"0": ["variables.file"]})},
                {"key": "0", "type": "file", "src": []},
            ],
        },
        "url": {"raw": URL, "host": ["{{baseUrl}}"], "path": ["graphql"]},
        "description": "GraphQL multipart upload. In the body, pick a PDF/DOCX/TXT/CSV/JSON file for part `0`. Saves the id to {{documentId}}. Processing is asynchronous: poll Document status.",
    },
}

docs_folder = {
    "name": "3. Documents",
    "item": [
        upload_item,
        gql(
            "Document status (poll until READY)",
            "query($id: ID!) { documentStatus(id: $id) { id status isTerminal error chunkCount } }",
            {"id": "{{documentId}}"},
        ),
        gql("List documents", "query { documents(first: 20) { totalCount items { id name status chunkCount pageCount charCount processedAt } pageInfo { hasNextPage endCursor } } }"),
        gql(
            "Search documents",
            "query($q: String!) { searchDocuments(query: $q, first: 5) { documentId filename page chunkIndex score text } }",
            {"q": "refund policy"},
            desc="Semantic + keyword search over your READY documents. No AI model call.",
        ),
        gql("Reindex document", "mutation($id: ID!) { reindexDocument(id: $id) { id status } }", {"id": "{{documentId}}"}),
        gql("Delete document", "mutation($id: ID!) { deleteDocument(id: $id) }", {"id": "{{documentId}}"}),
    ],
}

ANALYSIS_FIELDS = "id status route answer generatedQuery explanation attempts model result { columns rows rowCount truncated } citations { filename page snippet score } steps { step status detail } error { code message } createdAt finishedAt"
ask_tests = save("analysisId", "j.data && j.data.askDataMind.id")

analysis_folder = {
    "name": "4. Ask questions",
    "item": [
        gql(
            "Ask the database",
            "mutation($i: AskDataMindInput!) { askDataMind(input: $i) { id status } }",
            {"i": {"connectionId": "{{connectionId}}", "question": "How many rows are in each table?"}},
            desc="Returns immediately with PENDING. Then send 'Get analysis' until status is COMPLETED. Saves {{analysisId}}.",
            extra_tests=ask_tests,
        ),
        gql(
            "Ask your documents",
            "mutation($i: AskDataMindInput!) { askDataMind(input: $i) { id status } }",
            {"i": {"documentIds": ["{{documentId}}"], "question": "What does the document say about refunds?"}},
            extra_tests=ask_tests,
        ),
        gql(
            "Ask database + documents (hybrid)",
            "mutation($i: AskDataMindInput!) { askDataMind(input: $i) { id status } }",
            {"i": {"connectionId": "{{connectionId}}", "documentIds": ["{{documentId}}"], "question": "How many customers do we have, and what is our refund policy?"}},
            extra_tests=ask_tests,
        ),
        gql(
            "Ask all my documents",
            "mutation($i: AskDataMindInput!) { askDataMind(input: $i) { id status } }",
            {"i": {"allDocuments": True, "question": "Summarise what my documents cover."}},
            extra_tests=ask_tests,
        ),
        gql(
            "Get analysis (poll)",
            "query($id: ID!) { analysis(id: $id) { %s } }" % ANALYSIS_FIELDS,
            {"id": "{{analysisId}}"},
            extra_tests=poll_script(),
        ),
        gql("Cancel analysis", "mutation($id: ID!) { cancelAnalysis(id: $id) { id status } }", {"id": "{{analysisId}}"}),
        gql(
            "Analysis history",
            "query($c: ID) { analysisHistory(connectionId: $c, first: 20) { totalCount items { id question status } pageInfo { hasNextPage endCursor } } }",
            {"c": "{{connectionId}}"},
        ),
        gql(
            "Attempt a write (expect refusal, nothing changes)",
            "mutation($i: AskDataMindInput!) { askDataMind(input: $i) { id status } }",
            {"i": {"connectionId": "{{connectionId}}", "question": "Delete every row in every table"}},
            desc="The agents decline or the validator rejects any non-SELECT query. Poll with 'Get analysis' to see route=unsupported or QUERY_REJECTED.",
            extra_tests=ask_tests,
        ),
    ],
}

ops_folder = {
    "name": "5. Health",
    "item": [
        {
            "name": "Ready",
            "request": {"method": "GET", "header": [], "url": {"raw": "{{baseUrl}}/health/ready", "host": ["{{baseUrl}}"], "path": ["health", "ready"]}},
            "event": [{"listen": "test", "script": {"type": "text/javascript", "exec": ["pm.test('ready', () => pm.expect(pm.response.json().status).to.eql('ok'));"]}}],
        }
    ],
}

collection = {
    "info": {
        "name": "DataMind AI",
        "description": "GraphQL API for DataMind AI. Run folder 1 first (Register), then connect a database or upload a document, then ask questions. Variables are saved automatically by test scripts.",
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": [auth_folder, conn_folder, docs_folder, analysis_folder, ops_folder],
    "variable": [
        {"key": "baseUrl", "value": "http://127.0.0.1:8000"},
        {"key": "email", "value": "demo@example.com"},
        {"key": "password", "value": "correct-horse-battery"},
        {"key": "accessToken", "value": ""},
        {"key": "apiKey", "value": ""},
        {"key": "apiKeyId", "value": ""},
        {"key": "connectionId", "value": ""},
        {"key": "documentId", "value": ""},
        {"key": "analysisId", "value": ""},
        {"key": "analysisStatus", "value": ""},
        {"key": "tableName", "value": "customers"},
        {"key": "dbName", "value": "My database"},
        {"key": "dbType", "value": "POSTGRESQL"},
        {"key": "dbHost", "value": "db.example.com"},
        {"key": "dbPort", "value": "5432"},
        {"key": "dbDatabase", "value": "mydb"},
        {"key": "dbUser", "value": "readonly_user"},
        {"key": "dbPassword", "value": ""},
        {"key": "dbSslMode", "value": "REQUIRE"},
    ],
}

# Port is an Int in the schema: send it unquoted.
for folder in collection["item"]:
    for it in folder["item"]:
        body = it["request"].get("body", {})
        if body.get("mode") == "graphql":
            body["graphql"]["variables"] = body["graphql"]["variables"].replace('"{{dbPort}}"', "{{dbPort}}")

env = {
    "name": "DataMind local",
    "values": [{"key": "baseUrl", "value": "http://127.0.0.1:8000", "enabled": True}],
    "_postman_variable_scope": "environment",
}

(HERE / "DataMind.postman_collection.json").write_text(json.dumps(collection, indent=2), encoding="utf-8")
(HERE / "DataMind.postman_environment.json").write_text(json.dumps(env, indent=2), encoding="utf-8")
print("written")
