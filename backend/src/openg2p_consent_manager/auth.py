"""Keycloak-based caller authentication and role authorization.

Mirrors the OpenG2P AWE service: bearer tokens are verified against the Keycloak
JWKS, roles are read from both ``realm_access`` and every ``resource_access.*``
client block, and ``require_role`` gates admin endpoints. Service-to-service
callers (client-credentials tokens) authenticate the same way and are detected
by the absence of an ``email`` claim.
"""
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import httpx
import jwt
from fastapi import Depends, Header, HTTPException, status

from .config import Settings

_config = Settings.get_config()
_logger = logging.getLogger(_config.logging_default_logger_name)

# Lazily-built, cached JWKS client (PyJWKClient caches keys internally).
_jwk_client: Optional[jwt.PyJWKClient] = None

# token-hash -> (expires_monotonic, national_id, name)
_userinfo_cache: Dict[str, Tuple[float, str, Optional[str]]] = {}


def _cache_userinfo(
    key: str, national_id: str, name: Optional[str], token_exp
) -> None:
    ttl = _config.auth_userinfo_cache_seconds
    if isinstance(token_exp, (int, float)):
        ttl = min(ttl, token_exp - time.time())
    if ttl <= 0 or _config.auth_userinfo_cache_max_entries <= 0:
        return
    now = time.monotonic()
    expired = [k for k, v in _userinfo_cache.items() if v[0] <= now]
    for k in expired:
        del _userinfo_cache[k]
    while len(_userinfo_cache) >= _config.auth_userinfo_cache_max_entries:
        _userinfo_cache.pop(next(iter(_userinfo_cache)))
    _userinfo_cache[key] = (now + ttl, national_id, name)


@dataclass
class CallerIdentity:
    subject: str
    subject_id_type: Optional[str]
    subject_id_value: Optional[str]
    name: Optional[str]
    roles: List[str] = field(default_factory=list)
    is_service_account: bool = False
    raw_claims: dict = field(default_factory=dict)


def _get_jwk_client() -> jwt.PyJWKClient:
    global _jwk_client
    if _jwk_client is None:
        _jwk_client = jwt.PyJWKClient(_config.auth_jwks_url)
    return _jwk_client


def _verify_token(token: str) -> dict:
    # Dev mode — no signature verification.
    if not _config.auth_enabled or not _config.auth_issuer:
        _logger.warning(
            "auth disabled or auth_issuer unset — bearer token decoded WITHOUT "
            "signature verification (dev only)."
        )
        try:
            return jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid bearer token: {exc}",
            )
    try:
        signing_key = _get_jwk_client().get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=_config.auth_algorithms,
            issuer=_config.auth_issuer,
            audience=_config.auth_audience or None,
            options={"verify_aud": bool(_config.auth_audience)},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: {exc}",
        )
    except Exception as exc:  # JWKS unreachable
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not reach Keycloak JWKS: {exc}",
        )


def _extract_roles(claims: dict) -> List[str]:
    """Union of realm-scoped and every client-scoped role on the token."""
    roles: set[str] = set()
    roles.update((claims.get("realm_access") or {}).get("roles") or [])
    for entry in (claims.get("resource_access") or {}).values():
        if isinstance(entry, dict):
            roles.update(entry.get("roles") or [])
    return sorted(roles)


def _identity_from_claims(claims: dict) -> CallerIdentity:
    sub = claims.get("sub") or claims.get("preferred_username")
    subject_value = (
        claims.get("subject_id_value")
        or claims.get("preferred_username")
        or claims.get("sub")
    )
    return CallerIdentity(
        subject=sub,
        subject_id_type=claims.get("subject_id_type") or _config.subject_default_id_type,
        subject_id_value=subject_value,
        name=(claims.get("name") or None),
        roles=_extract_roles(claims),
        is_service_account="email" not in claims,
        raw_claims=claims,
    )


async def _userinfo_identity(token: str, claims: dict) -> dict:
    """Resolve national ID from userinfo; require matching sub."""
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject"
        )
    key = hashlib.sha256(token.encode()).hexdigest()
    hit = _userinfo_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return {
            **claims,
            "subject_id_value": hit[1],
            "name": claims.get("name") or hit[2],
        }
    try:
        async with httpx.AsyncClient(timeout=_config.auth_userinfo_timeout_seconds) as client:
            response = await client.get(
                _config.auth_userinfo_url,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        _logger.error("userinfo request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reach the userinfo endpoint",
        )
    if response.status_code in (401, 403):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Userinfo rejected the token"
        )
    if response.status_code != 200:
        _logger.error("userinfo answered HTTP %s", response.status_code)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Userinfo failed",
        )
    try:
        if "jwt" in response.headers.get("content-type", "").lower():
            info = jwt.decode(response.text.strip(), options={"verify_signature": False})
        else:
            info = response.json()
    except (jwt.PyJWTError, ValueError) as exc:
        _logger.error("userinfo answer could not be parsed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Invalid userinfo answer"
        )
    if not isinstance(info, dict) or info.get("sub") != sub:
        _logger.warning("userinfo is for another subject")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Userinfo is for another subject"
        )
    national_id = info.get(_config.subject_auth_subject_claim)
    if national_id is None or not str(national_id).strip():
        _logger.warning("userinfo did not identify a subject")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token does not identify a subject",
        )
    national_id_str = str(national_id).strip()
    name = info.get("name") or None
    _cache_userinfo(key, national_id_str, name, claims.get("exp"))
    return {
        **claims,
        "subject_id_value": national_id_str,
        "name": claims.get("name") or name,
    }


async def current_identity(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> CallerIdentity:
    """Require a valid Keycloak bearer token; return the caller's identity."""
    if not _config.auth_enabled:
        # Dev convenience — synthesise an admin-ish identity.
        return CallerIdentity(
            subject="dev", subject_id_type=_config.subject_default_id_type,
            subject_id_value="dev", name="dev",
            roles=[_config.auth_admin_role], is_service_account=True, raw_claims={},
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token"
        )
    token = authorization[len("Bearer ") :]
    claims = _verify_token(token)
    if not (claims.get("sub") or claims.get("preferred_username")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject"
        )
    # eSignet tokens have no national ID; resolve it from userinfo.
    if _config.auth_userinfo_url and not (
        claims.get("subject_id_value") or claims.get("preferred_username")
    ):
        claims = await _userinfo_identity(token, claims)
    return _identity_from_claims(claims)


def require_role(role: str):
    """Dependency factory — gate an endpoint on a single Keycloak role."""

    async def _checker(
        identity: CallerIdentity = Depends(current_identity),
    ) -> CallerIdentity:
        if not _config.auth_enabled:
            return identity
        if role not in identity.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=f"Role '{role}' required"
            )
        return identity

    return _checker


async def get_current_subject(
    identity: CallerIdentity = Depends(current_identity),
) -> Dict[str, str]:
    """Subject identity for the ``/my/*`` endpoints, scoped to the caller."""
    if not identity.subject_id_value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token does not identify a subject",
        )
    return {
        "subject_id_type": identity.subject_id_type,
        "subject_id_value": identity.subject_id_value,
    }


def require_any_role(*roles: str):
    """Dependency factory — gate an endpoint on any one of several roles."""

    async def _checker(
        identity: CallerIdentity = Depends(current_identity),
    ) -> CallerIdentity:
        if not _config.auth_enabled:
            return identity
        if not set(roles) & set(identity.roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"One of roles {sorted(roles)} required",
            )
        return identity

    return _checker


def staff_username(identity: CallerIdentity) -> str:
    """The staff user's display name for audit fields (verified_by)."""
    return (identity.raw_claims or {}).get("preferred_username") or identity.subject or "unknown"


# ── Partner realm (partner portal users) ─────────────────────────────────────
# Partner users log in to a separate Keycloak realm. Their tokens are verified
# with the partner_auth_* settings, never with the staff realm's.

_partner_jwk_client: Optional[jwt.PyJWKClient] = None


@dataclass
class PartnerUser:
    username: str
    name: Optional[str]
    partner_id: str  # the partner's audience, e.g. bank-a
    roles: List[str] = field(default_factory=list)
    raw_claims: dict = field(default_factory=dict)


def _get_partner_jwk_client() -> jwt.PyJWKClient:
    global _partner_jwk_client
    if _partner_jwk_client is None:
        url = _config.partner_auth_jwks_url or (
            _config.partner_auth_issuer.rstrip("/") + "/protocol/openid-connect/certs"
        )
        _partner_jwk_client = jwt.PyJWKClient(url)
    return _partner_jwk_client


def _verify_partner_token(token: str) -> dict:
    try:
        signing_key = _get_partner_jwk_client().get_signing_key_from_jwt(token)
    except jwt.PyJWKClientConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not reach the partner realm JWKS: {exc}",
        )
    except jwt.PyJWTError as exc:
        # Malformed token or no key for its kid.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid bearer token: {exc}"
        )
    except Exception as exc:  # JWKS unreachable
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not reach the partner realm JWKS: {exc}",
        )
    try:
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=_config.auth_algorithms,
            issuer=_config.partner_auth_issuer,
            audience=_config.partner_auth_audience or None,
            options={"verify_aud": bool(_config.partner_auth_audience), "require": ["exp"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: {exc}",
        )


def _partner_claim(claims: dict) -> Optional[str]:
    value = claims.get(_config.partner_auth_partner_claim)
    # A multivalued user attribute maps to a list; accept exactly one value.
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    return value if isinstance(value, str) and value.strip() else None


async def current_partner_user(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> PartnerUser:
    """Require a valid partner-realm bearer token with a ``partner_id`` claim and
    a partner role. The partner portal API is disabled (404) while the partner
    realm issuer is not configured."""
    if not _config.partner_auth_issuer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token"
        )
    claims = _verify_partner_token(authorization[len("Bearer ") :])
    username = claims.get("preferred_username") or claims.get("sub")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject"
        )
    partner_id = _partner_claim(claims)
    if partner_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Token has no '{_config.partner_auth_partner_claim}' claim",
        )
    roles = _extract_roles(claims)
    if not set(roles) & set(_config.partner_auth_roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"One of roles {sorted(_config.partner_auth_roles)} required",
        )
    return PartnerUser(
        username=username, name=claims.get("name") or None, partner_id=partner_id.strip(),
        roles=roles, raw_claims=claims,
    )
