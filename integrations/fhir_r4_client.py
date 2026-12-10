"""
AI Kill Switch Protocol — FHIR R4 Client
The Faulkner Group | Version 1.1.0
Compliance: HL7 FHIR R4, SMART Backend Services, ONC HTI-1 Final Rule, HIPAA 45 CFR 164.312

Provides authenticated FHIR R4 read access for agents and digital twins.

Authentication follows SMART Backend Services (asymmetric client auth):
  1. Sign a short-lived JWT client assertion (RS384) with the app's private key
  2. POST it to the token endpoint with grant_type=client_credentials
  3. Cache the bearer token and refresh it shortly before it expires
No client secret is used. The matching public key (or JWKS URL) is registered
with the EHR vendor (e.g. Epic) when the backend app is created.

All requests are audit logged. Search parameter values and tokens are never
logged: they can contain PHI or credentials.
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import jwt
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger("aksp.fhir_client")

PHI_MASK = "[MASKED-PHI]"
PHI_LOG_FIELDS = {"name", "birthDate", "ssn", "address", "telecom", "identifier"}

# Variable names match .env.example and the sibling ehr-mcp repo.
FHIR_BASE_URL = os.environ.get("FHIR_BASE_URL", "")
SMART_TOKEN_URL = os.environ.get("SMART_TOKEN_URL", "")
SMART_CLIENT_ID = os.environ.get("SMART_CLIENT_ID", "")
SMART_PRIVATE_KEY_PATH = os.environ.get("SMART_PRIVATE_KEY_PATH", "./keys/private_key.pem")
SMART_KEY_ID = os.environ.get("SMART_KEY_ID", "")
SMART_SCOPE = os.environ.get("SMART_SCOPE", "system/*.read")

REQUEST_TIMEOUT_SEC = 5
JWT_ALGORITHM = "RS384"
ASSERTION_LIFETIME_SEC = 300  # Epic rejects assertions with exp more than 5 minutes out
TOKEN_REFRESH_MARGIN_SEC = 60
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class FhirAuthError(RuntimeError):
    """Raised when a SMART Backend Services token cannot be obtained."""


def _require_https(url: str, name: str) -> None:
    """All FHIR and token traffic must use TLS (CLAUDE.md PHI rules)."""
    if urlparse(url).scheme != "https":
        raise ValueError(f"{name} must be an https:// URL")


def _get_session() -> requests.Session:
    session = requests.Session()
    # urllib3 does not retry POST by default, so token requests (and their
    # single-use jti) are never replayed.
    retry = Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


# ---------------------------------------------------------------------------
# SMART Backend Services auth
# ---------------------------------------------------------------------------
class SmartBackendAuth:
    """Thread-safe SMART Backend Services token manager with caching."""

    def __init__(
        self,
        token_url: str,
        client_id: str,
        private_key_path: str,
        scope: str = "system/*.read",
        key_id: str | None = None,
    ) -> None:
        _require_https(token_url, "SMART_TOKEN_URL")
        if not client_id:
            raise ValueError("SMART_CLIENT_ID is required")
        self.token_url = token_url
        self.client_id = client_id
        self.private_key_path = Path(private_key_path)
        self.scope = scope
        self.key_id = key_id or None
        self._private_key: str | None = None
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._lock = threading.Lock()

    def _load_private_key(self) -> str:
        if self._private_key is None:
            if not self.private_key_path.is_file():
                raise FhirAuthError(
                    "SMART private key not found; set SMART_PRIVATE_KEY_PATH "
                    "(generate with: openssl genrsa -out keys/private_key.pem 2048)"
                )
            self._private_key = self.private_key_path.read_text()
        return self._private_key

    def build_client_assertion(self) -> str:
        """Signed JWT proving the client's identity to the token endpoint."""
        now = int(time.time())
        claims = {
            "iss": self.client_id,
            "sub": self.client_id,
            "aud": self.token_url,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + ASSERTION_LIFETIME_SEC,
        }
        headers = {"kid": self.key_id} if self.key_id else None
        return jwt.encode(
            claims, self._load_private_key(), algorithm=JWT_ALGORITHM, headers=headers
        )

    def get_token(self) -> str:
        """Return a valid bearer token, requesting a new one when near expiry."""
        with self._lock:
            if self._token and time.time() < self._expires_at - TOKEN_REFRESH_MARGIN_SEC:
                return self._token

            response = _get_session().post(
                self.token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_assertion_type": CLIENT_ASSERTION_TYPE,
                    "client_assertion": self.build_client_assertion(),
                    "scope": self.scope,
                },
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT_SEC,
            )
            _audit_log("SMART_TOKEN_REQUEST", {"http_status": response.status_code})
            try:
                response.raise_for_status()
                payload = response.json()
                self._token = payload["access_token"]
            except (requests.HTTPError, KeyError, ValueError) as exc:
                raise FhirAuthError(
                    f"token request failed: {type(exc).__name__} (HTTP {response.status_code})"
                ) from None
            self._expires_at = time.time() + float(payload.get("expires_in", 300))
            return self._token


# ---------------------------------------------------------------------------
# FHIR client
# ---------------------------------------------------------------------------
class FhirClient:
    """Read-only FHIR R4 client for agents and digital twins."""

    def __init__(self, base_url: str, auth: SmartBackendAuth) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth = auth

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.auth.get_token()}",
            "Accept": "application/fhir+json",
        }

    def read_resource(
        self, resource_type: str, resource_id: str, requester_agent_id: str
    ) -> dict[str, Any]:
        """Read a single FHIR R4 resource by type and ID. Raises on non-2xx responses."""
        _require_https(self.base_url, "FHIR_BASE_URL")
        url = f"{self.base_url}/{resource_type}/{resource_id}"
        response = _get_session().get(url, headers=self._headers(), timeout=REQUEST_TIMEOUT_SEC)
        _audit_log(
            "FHIR_READ",
            {
                "resource_type": resource_type,
                "resource_id": resource_id,
                "requester_agent_id": requester_agent_id,
                "http_status": response.status_code,
            },
        )
        response.raise_for_status()
        return response.json()

    def search_resources(
        self, resource_type: str, params: dict[str, Any], requester_agent_id: str
    ) -> list[dict[str, Any]]:
        """Search FHIR R4 resources. Logs parameter names only, never values."""
        _require_https(self.base_url, "FHIR_BASE_URL")
        url = f"{self.base_url}/{resource_type}"
        response = _get_session().get(
            url, headers=self._headers(), params=params, timeout=REQUEST_TIMEOUT_SEC
        )
        _audit_log(
            "FHIR_SEARCH",
            {
                "resource_type": resource_type,
                "param_names": sorted(params),
                "requester_agent_id": requester_agent_id,
                "http_status": response.status_code,
            },
        )
        response.raise_for_status()
        entries = response.json().get("entry", [])
        return [e["resource"] for e in entries if "resource" in e]


_default_client: FhirClient | None = None


def get_default_client() -> FhirClient:
    """Client configured from environment variables (see .env.example)."""
    global _default_client
    if _default_client is None:
        auth = SmartBackendAuth(
            token_url=SMART_TOKEN_URL,
            client_id=SMART_CLIENT_ID,
            private_key_path=SMART_PRIVATE_KEY_PATH,
            scope=SMART_SCOPE,
            key_id=SMART_KEY_ID,
        )
        _default_client = FhirClient(FHIR_BASE_URL, auth)
    return _default_client


def read_resource(resource_type: str, resource_id: str, requester_agent_id: str) -> dict[str, Any]:
    """Module-level convenience wrapper using the environment-configured client."""
    return get_default_client().read_resource(resource_type, resource_id, requester_agent_id)


def search_resources(
    resource_type: str, params: dict[str, Any], requester_agent_id: str
) -> list[dict[str, Any]]:
    """Module-level convenience wrapper using the environment-configured client."""
    return get_default_client().search_resources(resource_type, params, requester_agent_id)


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
def _mask_phi(resource: dict) -> dict:
    """Remove PHI fields from a FHIR resource dict for safe logging."""
    return {k: (PHI_MASK if k in PHI_LOG_FIELDS else v) for k, v in resource.items()}


def _audit_log(event_type: str, details: dict) -> None:
    logger.info(
        json.dumps(
            {
                "audit_event_id": str(uuid.uuid4()),
                "event_type": event_type,
                "timestamp": datetime.now(UTC).isoformat(),
                **details,
            }
        )
    )


# ---------------------------------------------------------------------------
# Sync validation (AT-003)
# ---------------------------------------------------------------------------
def validate_sync(resource_type: str, resources: list[dict]) -> dict[str, Any]:
    """
    Validate one FHIR sync cycle against the sync rules.
    Returns dict with valid (bool), violations (list) and cycle_failed (bool).
    A single failed cycle does not fire AT-003 by itself: the policy fires it
    after consecutive failures, which digital_twins/fhir_sync_monitor.py counts.
    """
    violations = []
    for resource in resources:
        if resource.get("resourceType") != resource_type:
            violations.append(f"Resource type mismatch: expected {resource_type}")
        if "id" not in resource:
            violations.append("Missing required field: id")
        if (
            resource_type == "Observation"
            and "valueQuantity" not in resource
            and "valueString" not in resource
        ):
            violations.append(f"Observation {resource.get('id')} missing value field")

    valid = len(violations) == 0
    _audit_log(
        "FHIR_SYNC_VALIDATION",
        {
            "resource_type": resource_type,
            "resource_count": len(resources),
            "valid": valid,
            "violations": violations,
            "cycle_failed": not valid,
        },
    )
    return {"valid": valid, "violations": violations, "cycle_failed": not valid}
