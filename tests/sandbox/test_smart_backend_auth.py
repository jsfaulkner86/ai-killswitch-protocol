"""
Sandbox: SMART Backend Services auth against the SMART Health IT reference server.

Proves the FHIR client's JWT client assertion is accepted by a real
authorization server, and that the server is actually validating it (wrong
key, expired and wrong-audience assertions are refused).
"""

import time
import uuid

import jwt
import pytest
import requests

from integrations import fhir_r4_client as fc

from .conftest import KEY_ID, SMART_TOKEN_URL, TIMEOUT


def _post_assertion(assertion: str, scope: str = "system/*.rs") -> requests.Response:
    return requests.post(
        SMART_TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_assertion_type": fc.CLIENT_ASSERTION_TYPE,
            "client_assertion": assertion,
            "scope": scope,
        },
        timeout=TIMEOUT,
    )


def _signed(client_id: str, key_path, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": client_id,
        "sub": client_id,
        "aud": SMART_TOKEN_URL,
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + 300,
        **overrides,
    }
    return jwt.encode(claims, key_path.read_text(), algorithm="RS384", headers={"kid": KEY_ID})


class TestTokenIssued:
    @pytest.mark.parametrize("scope", ["system/*.read", "system/*.rs", "system/Patient.rs"])
    def test_client_obtains_token(self, make_auth, scope):
        token = make_auth(scope=scope).get_token()
        assert isinstance(token, str) and len(token) > 20

    def test_token_reused_from_cache(self, make_auth, monkeypatch):
        auth = make_auth()
        posts = []
        real_session = fc._get_session

        def counting_session():
            s = real_session()
            original = s.post

            def post(*args, **kwargs):
                posts.append(args[0] if args else kwargs.get("url"))
                return original(*args, **kwargs)

            s.post = post
            return s

        monkeypatch.setattr(fc, "_get_session", counting_session)
        first = auth.get_token()
        second = auth.get_token()
        assert first == second
        assert len(posts) == 1


class TestServerRejectsBadAssertions:
    """If these pass, a successful token above means real validation happened."""

    def test_unregistered_key_rejected_by_client(self, make_auth, other_key_path):
        with pytest.raises(fc.FhirAuthError):
            make_auth(key_path=other_key_path).get_token()

    def test_expired_assertion_rejected(self, sandbox_client_id, sandbox_key_path):
        expired = _signed(sandbox_client_id, sandbox_key_path, exp=int(time.time()) - 60)
        r = _post_assertion(expired)
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_grant"

    def test_wrong_audience_rejected(self, sandbox_client_id, sandbox_key_path):
        wrong_aud = _signed(
            sandbox_client_id, sandbox_key_path, aud="https://not-the-token-endpoint.example"
        )
        r = _post_assertion(wrong_aud)
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_grant"

    def test_valid_assertion_accepted_as_control(self, sandbox_client_id, sandbox_key_path):
        r = _post_assertion(_signed(sandbox_client_id, sandbox_key_path))
        assert r.status_code == 200
        assert r.json()["access_token"]
