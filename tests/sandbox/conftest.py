"""
Fixtures for sandbox integration tests.

These tests call public test servers, so they are opt-in:

    pytest -m sandbox          (or: make sandbox)

No secrets are needed. Each run generates a throwaway RSA key and registers it
with the SMART Health IT reference server, which encodes the public key into
the client ID it returns. Nothing here is real patient data.

If a sandbox is unreachable the tests skip with the reason; an auth rejection
or wrong result is a failure.
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from integrations import fhir_r4_client as fc

SMART_SANDBOX = "https://bulk-data.smarthealthit.org"
SMART_TOKEN_URL = f"{SMART_SANDBOX}/auth/token"
SMART_REGISTER_URL = f"{SMART_SANDBOX}/auth/register"
HAPI_BASE_URL = "https://hapi.fhir.org/baseR4"
KEY_ID = "aksp-sandbox"
TIMEOUT = 30


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/sandbox" in str(item.fspath).replace("\\", "/"):
            item.add_marker(pytest.mark.sandbox)


def _skip_if_unreachable(exc: Exception, what: str) -> None:
    if isinstance(exc, requests.ConnectionError | requests.Timeout):
        pytest.skip(f"{what} unreachable: {type(exc).__name__}")
    raise exc


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _write_pem(key: rsa.RSAPrivateKey, path: Path) -> Path:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


@pytest.fixture(scope="session")
def sandbox_key() -> rsa.RSAPrivateKey:
    return _new_key()


@pytest.fixture(scope="session")
def sandbox_key_path(sandbox_key, tmp_path_factory) -> Path:
    return _write_pem(sandbox_key, tmp_path_factory.mktemp("sandbox-keys") / "private_key.pem")


@pytest.fixture(scope="session")
def other_key_path(tmp_path_factory) -> Path:
    """A key the sandbox has never seen, for negative tests."""
    return _write_pem(_new_key(), tmp_path_factory.mktemp("other-keys") / "private_key.pem")


@pytest.fixture(scope="session")
def sandbox_client_id(sandbox_key) -> str:
    jwk = json.loads(RSAAlgorithm.to_jwk(sandbox_key.public_key()))
    jwk.update({"kid": KEY_ID, "alg": "RS384", "use": "sig", "key_ops": ["verify"]})
    try:
        r = requests.post(
            SMART_REGISTER_URL, data={"jwks": json.dumps({"keys": [jwk]})}, timeout=TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001
        _skip_if_unreachable(exc, "SMART sandbox")
    r.raise_for_status()
    return r.text.strip()


@pytest.fixture
def make_auth(sandbox_client_id, sandbox_key_path):
    def _make(scope: str = "system/*.read", key_path: Path | None = None) -> fc.SmartBackendAuth:
        return fc.SmartBackendAuth(
            token_url=SMART_TOKEN_URL,
            client_id=sandbox_client_id,
            private_key_path=str(key_path or sandbox_key_path),
            scope=scope,
            key_id=KEY_ID,
        )

    return _make


class PublicServerAuth:
    """
    Stand-in for SmartBackendAuth against HAPI's open public server, which
    ignores the Authorization header. Keeps FhirClient's bearer-token path
    exercised; production code has no unauthenticated mode.
    """

    def get_token(self) -> str:
        return "public-sandbox-no-auth"


@pytest.fixture
def hapi_client() -> Iterator[fc.FhirClient]:
    try:
        requests.get(f"{HAPI_BASE_URL}/metadata", params={"_summary": "true"}, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        _skip_if_unreachable(exc, "HAPI FHIR sandbox")
    yield fc.FhirClient(HAPI_BASE_URL, PublicServerAuth())  # type: ignore[arg-type]
