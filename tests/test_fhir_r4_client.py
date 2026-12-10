"""
AI Kill Switch Protocol — Unit Tests: FHIR R4 client (SMART Backend Services auth)

No network, no real keys: a throwaway RSA key is generated per test session and
all HTTP calls are replaced with fakes.
"""

import json
import logging
import time
from urllib.parse import urlparse

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from integrations import fhir_r4_client as fc

TOKEN_URL = "https://fhir.example.org/oauth2/token"
BASE_URL = "https://fhir.example.org/api/FHIR/R4"
CLIENT_ID = "test-client-id"


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def rsa_keypair(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path_factory.mktemp("keys") / "private_key.pem"
    path.write_bytes(pem)
    return path, key.public_key()


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise fc.requests.HTTPError(f"{self.status_code}")


class FakeSession:
    """Records calls; returns a token for POSTs and a canned resource for GETs."""

    def __init__(self, token_payload=None, get_payload=None):
        self.posts: list[dict] = []
        self.gets: list[dict] = []
        self.token_payload = token_payload or {"access_token": "tok-1", "expires_in": 3600}
        self.get_payload = get_payload or {"resourceType": "Observation", "id": "obs-1"}

    def post(self, url, data=None, headers=None, timeout=None):
        self.posts.append({"url": url, "data": data, "headers": headers})
        return FakeResponse(200, self.token_payload)

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append({"url": url, "headers": headers, "params": params})
        return FakeResponse(200, self.get_payload)


@pytest.fixture
def auth(rsa_keypair):
    path, _ = rsa_keypair
    return fc.SmartBackendAuth(token_url=TOKEN_URL, client_id=CLIENT_ID, private_key_path=str(path))


@pytest.fixture
def session(monkeypatch):
    s = FakeSession()
    monkeypatch.setattr(fc, "_get_session", lambda: s)
    return s


# ---------------------------------------------------------------------------
# Client assertion (JWT)
# ---------------------------------------------------------------------------
class TestClientAssertion:
    def test_signed_rs384_with_required_claims(self, auth, rsa_keypair):
        _, public_key = rsa_keypair
        token = auth.build_client_assertion()
        assert jwt.get_unverified_header(token)["alg"] == "RS384"
        claims = jwt.decode(token, public_key, algorithms=["RS384"], audience=TOKEN_URL)
        assert claims["iss"] == CLIENT_ID
        assert claims["sub"] == CLIENT_ID
        assert claims["aud"] == TOKEN_URL
        assert claims["jti"]

    def test_expiry_is_at_most_five_minutes(self, auth, rsa_keypair):
        _, public_key = rsa_keypair
        claims = jwt.decode(
            auth.build_client_assertion(), public_key, algorithms=["RS384"], audience=TOKEN_URL
        )
        assert 0 < claims["exp"] - claims["iat"] <= 300

    def test_jti_is_unique_per_assertion(self, auth):
        a = jwt.decode(auth.build_client_assertion(), options={"verify_signature": False})
        b = jwt.decode(auth.build_client_assertion(), options={"verify_signature": False})
        assert a["jti"] != b["jti"]

    def test_kid_header_set_when_configured(self, rsa_keypair):
        path, _ = rsa_keypair
        a = fc.SmartBackendAuth(
            token_url=TOKEN_URL, client_id=CLIENT_ID, private_key_path=str(path), key_id="kid-1"
        )
        assert jwt.get_unverified_header(a.build_client_assertion())["kid"] == "kid-1"

    def test_missing_private_key_raises_clear_error(self, tmp_path):
        a = fc.SmartBackendAuth(
            token_url=TOKEN_URL,
            client_id=CLIENT_ID,
            private_key_path=str(tmp_path / "nope.pem"),
        )
        with pytest.raises(fc.FhirAuthError, match="private key"):
            a.build_client_assertion()


# ---------------------------------------------------------------------------
# Token request and caching
# ---------------------------------------------------------------------------
class TestTokenRequest:
    def test_token_request_uses_jwt_bearer_assertion_not_secret(self, auth, session):
        assert auth.get_token() == "tok-1"
        data = session.posts[0]["data"]
        assert session.posts[0]["url"] == TOKEN_URL
        assert data["grant_type"] == "client_credentials"
        assert (
            data["client_assertion_type"]
            == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        )
        assert data["client_assertion"].count(".") == 2
        assert "client_secret" not in data
        assert data["scope"].startswith("system/")

    def test_token_is_cached_until_near_expiry(self, auth, session):
        auth.get_token()
        auth.get_token()
        assert len(session.posts) == 1

    def test_expired_token_is_refreshed(self, auth, session):
        auth.get_token()
        auth._expires_at = time.time() - 1
        auth.get_token()
        assert len(session.posts) == 2

    def test_token_value_never_logged(self, auth, session, caplog):
        with caplog.at_level(logging.DEBUG, logger="aksp.fhir_client"):
            auth.get_token()
        assert "tok-1" not in caplog.text
        assert "client_assertion" not in caplog.text


# ---------------------------------------------------------------------------
# TLS enforcement
# ---------------------------------------------------------------------------
class TestTlsEnforcement:
    def test_http_token_url_rejected(self, rsa_keypair):
        path, _ = rsa_keypair
        with pytest.raises(ValueError, match="https"):
            fc.SmartBackendAuth(
                token_url="http://fhir.example.org/token",
                client_id=CLIENT_ID,
                private_key_path=str(path),
            )

    def test_http_base_url_rejected(self, auth, session):
        client = fc.FhirClient(base_url="http://fhir.example.org/R4", auth=auth)
        with pytest.raises(ValueError, match="https"):
            client.read_resource("Observation", "obs-1", requester_agent_id="agt-001")


# ---------------------------------------------------------------------------
# Reads, searches and PHI-safe logging
# ---------------------------------------------------------------------------
class TestReadAndSearch:
    def test_read_sends_bearer_token(self, auth, session):
        client = fc.FhirClient(base_url=BASE_URL, auth=auth)
        result = client.read_resource("Observation", "obs-1", requester_agent_id="agt-001")
        assert result["id"] == "obs-1"
        get = session.gets[0]
        assert get["headers"]["Authorization"] == "Bearer tok-1"
        assert urlparse(get["url"]).scheme == "https"

    def test_search_logs_parameter_names_not_values(self, auth, session, caplog):
        session.get_payload = {"resourceType": "Bundle", "entry": []}
        client = fc.FhirClient(base_url=BASE_URL, auth=auth)
        with caplog.at_level(logging.INFO, logger="aksp.fhir_client"):
            client.search_resources(
                "Patient",
                {"family": "Testpatient", "birthdate": "1990-01-01"},
                requester_agent_id="agt-001",
            )
        assert "Testpatient" not in caplog.text
        assert "1990-01-01" not in caplog.text
        event = next(
            json.loads(r.getMessage()) for r in caplog.records if "FHIR_SEARCH" in r.getMessage()
        )
        assert sorted(event["param_names"]) == ["birthdate", "family"]

    def test_search_returns_bundle_resources(self, auth, session):
        session.get_payload = {
            "resourceType": "Bundle",
            "entry": [{"resource": {"resourceType": "Observation", "id": "a"}}, {}],
        }
        client = fc.FhirClient(base_url=BASE_URL, auth=auth)
        out = client.search_resources("Observation", {}, requester_agent_id="agt-001")
        assert out == [{"resourceType": "Observation", "id": "a"}]


class TestValidateSync:
    def test_invalid_resources_fail_the_cycle(self):
        out = fc.validate_sync("Observation", [{"resourceType": "Patient"}])
        assert out["valid"] is False
        assert out["cycle_failed"] is True

    def test_valid_observation_passes(self):
        out = fc.validate_sync(
            "Observation",
            [{"resourceType": "Observation", "id": "o1", "valueQuantity": {"value": 1}}],
        )
        assert out == {"valid": True, "violations": [], "cycle_failed": False}
