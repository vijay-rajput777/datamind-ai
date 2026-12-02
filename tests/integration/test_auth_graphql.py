from tests.conftest import LOGIN, REGISTER, register_user

ME = "{ me { id email } }"
CREATE_KEY = "mutation($n:String!){ createApiKey(name:$n){ secret apiKey{ id name prefix revokedAt owner{ email } } } }"
REVOKE = "mutation($id:ID!){ revokeApiKey(id:$id) }"
LIST_KEYS = "query($f:Int,$a:String){ apiKeys(first:$f, after:$a){ totalCount pageInfo{ hasNextPage endCursor } items{ id name } } }"


def code(resp) -> str:
    return resp["errors"][0]["extensions"]["code"]


async def test_register_login_me(gql):
    reg = await gql(REGISTER, {"i": {"email": "Alice@Example.com", "password": "correct-horse-battery"}})
    assert "errors" not in reg
    assert reg["data"]["register"]["user"]["email"] == "alice@example.com"  # normalised
    assert reg["data"]["register"]["tokenType"] == "Bearer"

    login = await gql(LOGIN, {"i": {"email": "alice@example.com", "password": "correct-horse-battery"}})
    token = login["data"]["login"]["accessToken"]
    me = await gql(ME, token=token)
    assert me["data"]["me"]["email"] == "alice@example.com"


async def test_response_never_contains_password_hash(gql, client):
    token = await register_user(gql)
    schema = await gql("{ __type(name:\"UserType\"){ fields{ name } } }")
    names = {f["name"] for f in schema["data"]["__type"]["fields"]}
    assert names == {"id", "email", "createdAt"}
    assert (await gql(ME, token=token))["data"]["me"]["email"]


async def test_duplicate_email_and_validation(gql):
    await register_user(gql)
    dup = await gql(REGISTER, {"i": {"email": "alice@example.com", "password": "another-password-1"}})
    assert code(dup) == "EMAIL_TAKEN"
    short = await gql(REGISTER, {"i": {"email": "b@example.com", "password": "short"}})
    assert code(short) == "VALIDATION_FAILED"
    bad = await gql(REGISTER, {"i": {"email": "not-an-email", "password": "long-enough-password"}})
    assert code(bad) == "VALIDATION_FAILED"


async def test_login_failures_are_uniform(gql):
    await register_user(gql)
    wrong_pw = await gql(LOGIN, {"i": {"email": "alice@example.com", "password": "nope-nope-nope"}})
    no_user = await gql(LOGIN, {"i": {"email": "ghost@example.com", "password": "nope-nope-nope"}})
    assert code(wrong_pw) == code(no_user) == "UNAUTHENTICATED"
    assert wrong_pw["errors"][0]["message"] == no_user["errors"][0]["message"]


async def test_login_brute_force_is_limited(gql):
    await register_user(gql)
    last = None
    for _ in range(12):
        last = await gql(LOGIN, {"i": {"email": "alice@example.com", "password": "wrong-wrong-wrong"}})
    assert code(last) == "RATE_LIMITED"
    # even the right password is blocked while limited
    ok = await gql(LOGIN, {"i": {"email": "alice@example.com", "password": "correct-horse-battery"}})
    assert code(ok) == "RATE_LIMITED"


async def test_unauthenticated_and_invalid_tokens(gql):
    assert code(await gql(ME)) == "UNAUTHENTICATED"
    assert code(await gql(ME, token="garbage")) == "UNAUTHENTICATED"
    assert code(await gql(ME, api_key="dm_notarealkey")) == "UNAUTHENTICATED"


async def test_api_key_lifecycle(gql):
    token = await register_user(gql)
    created = await gql(CREATE_KEY, {"n": "ci"}, token=token)
    data = created["data"]["createApiKey"]
    secret, key_id = data["secret"], data["apiKey"]["id"]
    assert secret.startswith("dm_") and data["apiKey"]["owner"]["email"] == "alice@example.com"

    # the key authenticates without a JWT
    assert (await gql(ME, api_key=secret))["data"]["me"]["email"] == "alice@example.com"

    # the secret is never returned again
    listed = await gql(LIST_KEYS, {"f": 10}, token=token)
    assert listed["data"]["apiKeys"]["totalCount"] == 1
    assert secret not in str(listed)

    assert (await gql(REVOKE, {"id": key_id}, token=token))["data"]["revokeApiKey"] is True
    assert code(await gql(ME, api_key=secret)) == "UNAUTHENTICATED"


async def test_cannot_revoke_another_users_key(gql):
    alice = await register_user(gql, "alice@example.com")
    bob = await register_user(gql, "bob@example.com")
    key_id = (await gql(CREATE_KEY, {"n": "k"}, token=alice))["data"]["createApiKey"]["apiKey"]["id"]
    attempt = await gql(REVOKE, {"id": key_id}, token=bob)
    assert code(attempt) == "NOT_FOUND"
    assert (await gql(LIST_KEYS, {"f": 10}, token=bob))["data"]["apiKeys"]["totalCount"] == 0
    assert (await gql(LIST_KEYS, {"f": 10}, token=alice))["data"]["apiKeys"]["totalCount"] == 1


async def test_pagination(gql):
    token = await register_user(gql)
    for i in range(5):
        await gql(CREATE_KEY, {"n": f"k{i}"}, token=token)
    p1 = (await gql(LIST_KEYS, {"f": 2}, token=token))["data"]["apiKeys"]
    assert len(p1["items"]) == 2 and p1["pageInfo"]["hasNextPage"] and p1["totalCount"] == 5
    p3 = (await gql(LIST_KEYS, {"f": 2, "a": "bz0z"[:0] or None}, token=token))["data"]["apiKeys"]
    assert len(p3["items"]) == 2
    cur = p1["pageInfo"]["endCursor"]
    p2 = (await gql(LIST_KEYS, {"f": 2, "a": cur}, token=token))["data"]["apiKeys"]
    assert {i["id"] for i in p1["items"]}.isdisjoint({i["id"] for i in p2["items"]})
    last = (await gql(LIST_KEYS, {"f": 10, "a": p2["pageInfo"]["endCursor"]}, token=token))["data"]["apiKeys"]
    assert len(last["items"]) == 1 and not last["pageInfo"]["hasNextPage"]
    bad = await gql(LIST_KEYS, {"f": 2, "a": "!!!"}, token=token)
    assert code(bad) == "VALIDATION_FAILED"


async def test_depth_limit(gql):
    nested = "{ me " + "{ id }" + " }"
    assert "errors" not in await gql(nested, token=await register_user(gql))
    deep = "{ " + "a { " * 15 + "b" + " }" * 15 + " }"
    resp = await gql(deep)
    assert any("depth" in e["message"].lower() for e in resp["errors"])


async def test_complexity_limit(gql):
    one = "items { id name prefix createdAt lastUsedAt revokedAt owner { id email createdAt } }"
    q = "{ " + " ".join(f"k{i}: apiKeys(first: 100) {{ {one} }}" for i in range(3)) + " }"  # 3 x ~1100 > 2500
    token = await register_user(gql)
    resp = await gql(q, token=token)
    assert resp["errors"][0]["extensions"]["code"] == "QUERY_TOO_COMPLEX"


async def test_introspection_works_within_depth_limit(gql):
    resp = await gql("{ __schema { queryType { name } types { name fields { name type { name ofType { name ofType { name } } } } } } }")
    assert "errors" not in resp


async def test_unexpected_errors_are_masked(app, gql, monkeypatch):
    token = await register_user(gql)

    async def boom(*a, **k):
        raise RuntimeError("secret internal detail: postgresql://u:pw@host/db")

    monkeypatch.setattr("app.services.auth_service.AuthService.list_api_keys", boom)
    resp = await gql(LIST_KEYS, {"f": 1}, token=token)
    assert resp["errors"][0]["message"] == "Internal server error"
    assert "pw@host" not in str(resp)
