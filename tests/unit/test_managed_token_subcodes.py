"""Each failed check of a managed access token reports its own fixed code.

Every failure used to read ``token_invalid``, so a log could not tell a wrong audience from a
wrong issuer, a missing claim, a bad header, an unknown key or clock skew. Each failed check now
has its own enumerated code. The code never carries a claim value or token text, and every
accept or reject decision is unchanged.
"""

import time
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple, cast

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from miso_client import ManagedIdentityError
from miso_client.models.bootstrap import MANAGED_CODE_PATTERN, TRANSIENT_MANAGED_CODES
from miso_client.models.managed_identity import ManagedIdentityConfig
from miso_client.utils.managed_http import ManagedHttp
from miso_client.utils.managed_verifier import ManagedTokenVerifier

ISSUER = "https://keycloak.test/realms/aifabrix"
AUDIENCE = "miso-controller"
CLIENT_ID = "workload-client"
KID = "kid-1"
SECRET_MARKER = "claim-value-must-not-leak"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

NEW_CODES = [
    "token_header_invalid",
    "token_key_unknown",
    "token_signature_invalid",
    "token_issuer_mismatch",
    "token_audience_mismatch",
    "token_claims_missing",
    "token_expired",
    "token_not_yet_valid",
    "token_claims_invalid",
]


class Jwks:
    """Transport that serves one fixed JWKS."""

    def __init__(self) -> None:
        jwk = cast(Dict[str, Any], RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True))
        self.body = {"keys": [{**jwk, "kid": KID, "use": "sig", "alg": "RS256"}]}
        self.calls = 0

    async def json(self, method: str, url: str, **_: Any) -> Tuple[int, Dict[str, Any]]:
        self.calls += 1
        return 200, self.body


def verifier() -> ManagedTokenVerifier:
    config = SimpleNamespace(
        issuer=ISSUER,
        jwks_endpoint="https://keycloak.test/certs",
        public_forward_headers=lambda: {},
    )
    return ManagedTokenVerifier(cast(ManagedIdentityConfig, config), cast(ManagedHttp, Jwks()))


def claims(**changes: Any) -> Dict[str, Any]:
    now = int(time.time())
    base: Dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "service-account",
        "azp": CLIENT_ID,
        "typ": "Bearer",
        "iat": now,
        "exp": now + 120,
    }
    base.update(changes)
    return {name: value for name, value in base.items() if value is not None}


def token(
    payload: Optional[Dict[str, Any]] = None,
    key: Any = KEY,
    headers: Optional[Dict[str, Any]] = None,
) -> str:
    return jwt.encode(
        payload if payload is not None else claims(),
        key,
        algorithm="RS256",
        headers={"kid": KID, **(headers or {})},
    )


async def rejected(value: str, client_id: Optional[str] = CLIENT_ID) -> ManagedIdentityError:
    with pytest.raises(ManagedIdentityError) as raised:
        await verifier().verify(value, AUDIENCE, client_id)
    return raised.value


async def test_a_valid_token_is_still_accepted():
    result = await verifier().verify(token(), AUDIENCE, CLIENT_ID)

    assert result["sub"] == "service-account"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x" * 65537,
        "not-a-jwt",
        jwt.encode(
            claims(), "shared-secret-shared-secret-32by", algorithm="HS256", headers={"kid": KID}
        ),
        jwt.encode(claims(), KEY, algorithm="RS256"),
        token(headers={"kid": ""}),
        token(headers={"crit": ["exp"]}),
    ],
    ids=["empty", "too-long", "unparsable", "not-rs256", "no-kid", "empty-kid", "crit"],
)
async def test_a_bad_header_reports_token_header_invalid(value):
    assert (await rejected(value)).code == "token_header_invalid"


async def test_a_kid_missing_from_a_fresh_jwks_reports_token_key_unknown():
    assert (await rejected(token(headers={"kid": "kid-unknown"}))).code == "token_key_unknown"


async def test_a_signature_by_another_key_reports_token_signature_invalid():
    assert (await rejected(token(key=OTHER_KEY))).code == "token_signature_invalid"


async def test_a_wrong_issuer_reports_token_issuer_mismatch():
    value = token(claims(iss="https://other.test/realms/aifabrix"))
    assert (await rejected(value)).code == "token_issuer_mismatch"


async def test_a_wrong_audience_reports_token_audience_mismatch():
    assert (await rejected(token(claims(aud="other-app")))).code == "token_audience_mismatch"


@pytest.mark.parametrize("claim", ["exp", "sub", "azp", "typ", "iss", "aud"])
async def test_a_missing_required_claim_reports_token_claims_missing(claim):
    assert (await rejected(token(claims(**{claim: None})))).code == "token_claims_missing"


async def test_an_expired_token_reports_token_expired():
    now = int(time.time())
    value = token(claims(iat=now - 600, exp=now - 60))
    assert (await rejected(value)).code == "token_expired"


@pytest.mark.parametrize("claim", ["iat", "nbf"])
async def test_a_future_iat_or_nbf_reports_token_not_yet_valid(claim):
    value = token(claims(**{claim: int(time.time()) + 600, "exp": int(time.time()) + 900}))
    assert (await rejected(value)).code == "token_not_yet_valid"


@pytest.mark.parametrize(
    ("changes", "client_id"),
    [
        ({"typ": "ID"}, CLIENT_ID),
        ({"sub": ""}, CLIENT_ID),
        ({"sub": 7}, CLIENT_ID),
        ({"azp": ""}, CLIENT_ID),
        ({"azp": 7}, CLIENT_ID),
        ({"exp": time.time() + 120.5}, CLIENT_ID),
        ({}, "another-client"),
    ],
    ids=[
        "typ",
        "empty-sub",
        "sub-not-str",
        "empty-azp",
        "azp-not-str",
        "exp-not-int",
        "azp-not-client",
    ],
)
async def test_a_failed_local_claim_check_reports_token_claims_invalid(changes, client_id):
    assert (await rejected(token(claims(**changes)), client_id)).code == "token_claims_invalid"


async def test_a_code_never_carries_a_claim_value_or_token_text():
    value = token(claims(aud=SECRET_MARKER))
    error = await rejected(value)

    assert error.code == "token_audience_mismatch"
    assert SECRET_MARKER not in str(error)
    assert value not in str(error)


@pytest.mark.parametrize("code", NEW_CODES)
def test_each_new_code_is_a_lasting_safe_managed_code(code):
    assert MANAGED_CODE_PATTERN.fullmatch(code)
    assert code not in TRANSIENT_MANAGED_CODES


async def test_any_other_decode_failure_keeps_the_family_code_token_invalid():
    value = jwt.api_jws.encode(b"not-json", KEY, algorithm="RS256", headers={"kid": KID})
    assert (await rejected(value)).code == "token_invalid"
