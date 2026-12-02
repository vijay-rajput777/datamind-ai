import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pydantic import ValidationError

from app.core.logging import redact
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    verify_password,
)
from tests.conftest import SECRET, make_settings


def test_password_roundtrip_and_unknown_user():
    h = hash_password("s3cret-password")
    assert h != "s3cret-password"
    assert verify_password("s3cret-password", h)
    assert not verify_password("wrong", h)
    assert not verify_password("anything", None)


def test_jwt_roundtrip():
    s = make_settings()
    uid = uuid.uuid4()
    assert decode_access_token(create_access_token(uid, s).token, s) == uid


def test_jwt_rejects_tampering_expiry_and_wrong_alg():
    s = make_settings()
    uid = uuid.uuid4()
    token = create_access_token(uid, s).token
    assert decode_access_token(token + "x", s) is None
    assert decode_access_token("garbage", s) is None
    expired = jwt.encode(
        {"sub": str(uid), "exp": datetime.now(UTC) - timedelta(minutes=1), "typ": "access"}, SECRET, algorithm="HS256"
    )
    assert decode_access_token(expired, s) is None
    none_alg = jwt.encode({"sub": str(uid), "exp": datetime.now(UTC) + timedelta(hours=1), "typ": "access"}, None, algorithm="none")
    assert decode_access_token(none_alg, s) is None
    wrong_type = jwt.encode(
        {"sub": str(uid), "exp": datetime.now(UTC) + timedelta(hours=1), "typ": "refresh"}, SECRET, algorithm="HS256"
    )
    assert decode_access_token(wrong_type, s) is None


def test_api_key_generation():
    a, b = generate_api_key(), generate_api_key()
    assert a.secret != b.secret
    assert a.secret.startswith("dm_") and a.secret.startswith(a.prefix)
    assert a.key_hash == hash_api_key(a.secret)
    assert a.secret not in a.key_hash


def test_short_jwt_secret_rejected():
    with pytest.raises(ValidationError):
        make_settings(jwt_secret="short")


def test_production_rejects_placeholder_secret():
    with pytest.raises(ValidationError):
        make_settings(environment="production", jwt_secret="change-me-" + "x" * 30)


def test_log_redaction():
    assert "hunter2" not in redact("connect postgresql://bob:hunter2@db.example.com/x")
    assert "abc.def.ghi" not in redact("Authorization: Bearer abc.def.ghi")
    assert "hunter2" not in redact('{"password": "hunter2"}')
    assert "dm_" + "A" * 30 not in redact("key dm_" + "A" * 30)
