"""
Suite-wide test setup.

Many tests exercise real subprocess dispatch on purpose (LocalJobRunner,
AgentDispatch, agent serve, FTP/WOL runners against local fakes), so the suite
opts in to real execution by default. tests/test_execution_gate.py removes the
opt-in and proves every execution path refuses without it.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from autosys.safety import REAL_EXECUTION_ENV_VAR


@pytest.fixture(autouse=True)
def _allow_real_execution_in_tests(monkeypatch):
    monkeypatch.setenv(REAL_EXECUTION_ENV_VAR, "true")


# ---------------------------------------------------------------------------
# OIDC auth fixtures
#
# The simulator no longer keeps its own users; it trusts whatever Cognito
# says. For tests, that means minting RS256 tokens with our own throwaway
# key and making auth.py's JWKS lookup return that key's public half
# instead of fetching anything over the network -- the same shape as the
# real JWKS response, without needing a real Cognito pool for every test.
# ---------------------------------------------------------------------------

@pytest.fixture()
def oidc_env(monkeypatch):
    """The OIDC settings auth.oidc_settings() reads live from the environment."""
    monkeypatch.setenv("AUTOSYS_AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTOSYS_JWT_SECRET", "test-secret-for-oidc-tests-0123456789abcdef")
    monkeypatch.setenv("AUTOSYS_OIDC_REGION", "us-east-1")
    monkeypatch.setenv("AUTOSYS_OIDC_USER_POOL_ID", "us-east-1_TESTPOOL")
    monkeypatch.setenv("AUTOSYS_OIDC_CLIENT_ID", "wcc-test-client")
    monkeypatch.setenv("AUTOSYS_OIDC_DOMAIN", "https://test-pool.auth.us-east-1.amazoncognito.com")
    monkeypatch.setenv("AUTOSYS_PUBLIC_URL", "http://localhost:8080")
    monkeypatch.setenv("AUTOSYS_M2M_CLIENT_IDS", "shinro-worker-test")
    monkeypatch.setenv("AUTOSYS_M2M_SCOPE", "autosys-simulator/read")


@pytest.fixture()
def oidc_keypair(oidc_env, monkeypatch):
    """
    A throwaway RSA key standing in for Cognito's own signing key. Patches
    auth._jwks_client() so the app's token verification resolves to this
    key's public half instead of making a real HTTPS call.
    """
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()

    class _FakeJWKSClient:
        def get_signing_key_from_jwt(self, token):
            return SimpleNamespace(key=public_key)

    monkeypatch.setattr("autosys.app_server.auth._jwks_client", lambda uri: _FakeJWKSClient())
    return private_key


def _mint(private_key, claims: dict, ttl: int = 3600) -> str:
    now = int(time.time())
    return jwt.encode({"iat": now, "exp": now + ttl, **claims}, private_key, algorithm="RS256")


@pytest.fixture()
def id_token(oidc_keypair):
    """id_token(sub=..., email=..., groups=[...], nonce=..., ttl=...) -> a Cognito-shaped ID token."""
    from autosys.app_server.auth import oidc_settings

    def _make(*, sub="user-1", email="user@example.com", groups=None, nonce="test-nonce", ttl=3600, **overrides):
        cfg = oidc_settings()
        claims = {
            "sub": sub, "email": email, "email_verified": True,
            "token_use": "id", "aud": cfg.client_id, "iss": cfg.issuer,
            "nonce": nonce, "cognito:groups": groups or [],
            **overrides,
        }
        return _mint(oidc_keypair, claims, ttl)

    return _make


@pytest.fixture()
def m2m_token(oidc_keypair):
    """m2m_token(client_id=..., scope=..., ttl=...) -> a Cognito-shaped client-credentials access token."""
    from autosys.app_server.auth import oidc_settings

    def _make(*, client_id="shinro-worker-test", scope="autosys-simulator/read", ttl=3600, **overrides):
        cfg = oidc_settings()
        claims = {
            "token_use": "access", "client_id": client_id, "scope": scope, "iss": cfg.issuer,
            **overrides,
        }
        return _mint(oidc_keypair, claims, ttl)

    return _make


@pytest.fixture()
def session_cookie(oidc_env):
    """session_cookie(role) -> this app's own signed session token, as if a user had just signed in."""
    from autosys.app_server.auth import encode_session_token

    def _make(role: str = "viewer", username: str = "user@example.com") -> str:
        return encode_session_token(username, role)

    return _make


# ---------------------------------------------------------------------------
# PostgreSQL test database
#
# One template database is built once per session with the full schema; each
# test that asks for ``pg_db`` gets a copy (CREATE DATABASE ... TEMPLATE), so it
# starts empty and nothing leaks between tests. Needs a role with CREATEDB.
# A missing AUTOSYS_TEST_PG_URL fails the test rather than skipping it: a skip
# would let a CI run go green without testing anything.
# ---------------------------------------------------------------------------

_PG_TEMPLATE = "autosys_test_template"


def _pg_admin(url: str):
    import psycopg2
    from sqlalchemy.engine import make_url
    u = make_url(url)
    conn = psycopg2.connect(host=u.host, port=u.port, user=u.username,
                            password=u.password, dbname=u.database)
    conn.autocommit = True
    return conn, u


@pytest.fixture(scope="session")
def _pg_template():
    import os
    url = os.environ.get("AUTOSYS_TEST_PG_URL")
    if not url:
        pytest.fail(
            "AUTOSYS_TEST_PG_URL is not set. Start PostgreSQL and export e.g. "
            "AUTOSYS_TEST_PG_URL=postgresql://postgres:test@localhost:55432/autosys_test "
            "(the role needs CREATEDB). See CONTRIBUTING.md.", pytrace=False)
    from autosys.db import connection
    from autosys.db.migrations import create_all_sync
    conn, u = _pg_admin(url)
    cur = conn.cursor()
    cur.execute(f'DROP DATABASE IF EXISTS "{_PG_TEMPLATE}"')
    cur.execute(f'CREATE DATABASE "{_PG_TEMPLATE}"')
    old = os.environ.get("AUTOSYS_DB_URL")
    os.environ["AUTOSYS_DB_URL"] = u.set(database=_PG_TEMPLATE).render_as_string(hide_password=False)
    connection.reset_engines()
    create_all_sync()
    connection.get_sync_engine().dispose()
    connection.reset_engines()
    if old is None:
        os.environ.pop("AUTOSYS_DB_URL", None)
    else:
        os.environ["AUTOSYS_DB_URL"] = old
    yield url
    cur.execute(f'DROP DATABASE IF EXISTS "{_PG_TEMPLATE}"')
    conn.close()


@pytest.fixture()
def pg_db(_pg_template, monkeypatch):
    """A fresh, empty, fully migrated PostgreSQL database for one test.
    Sets AUTOSYS_DB_URL and resets the engine cache; drops the copy after."""
    import uuid
    from autosys.db import connection
    conn, u = _pg_admin(_pg_template)
    name = f"autosys_t_{uuid.uuid4().hex[:12]}"
    cur = conn.cursor()
    cur.execute(f'CREATE DATABASE "{name}" TEMPLATE "{_PG_TEMPLATE}"')
    monkeypatch.setenv("AUTOSYS_DB_URL", u.set(database=name).render_as_string(hide_password=False))
    monkeypatch.setenv("AUTOSYS_AUTH_ENABLED", "false")
    connection.reset_engines()
    from autosys.analysis import manifest_build, simulated_risk
    simulated_risk.reset_cache()
    manifest_build.reset_cache()
    yield connection
    connection.reset_engines()
    cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    conn.close()
