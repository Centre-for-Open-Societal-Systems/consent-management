"""Find a farmer in the farmer registry and read the phone the OTP is sent to.

Used when ``oan_phone_resolver = registry``. The Consent Manager signs in to the registry's
Keycloak with its own client (client-credentials), then calls the registry staff API
``POST {registry_lookup_api_url}/register-data/search_in_a_register`` with the subject's
ID, exactly as the staff search does. It needs no consent: the lookup only
decides who the code goes to, and the phone is never returned to the partner or logged.

* A ``FARMER_ID`` subject must equal the hit's ``functional_record_id``; every other type is
  the national (Fayda) ID and must equal its ``foundational_id``. The search itself is a text
  match.
* The phone is the ``primary_phone_number`` display field of that hit, exactly as the registry
  holds it; each SMS transport puts it in the form its gateway wants.
* No match, or a match without a phone, is ``None``; the caller answers
  ``otp_destination_unknown`` and no code is sent. A registry or Keycloak failure is an
  ``OtpError`` (``otp_lookup_unavailable``), never a guess.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx

from ..config import Settings

_config = Settings.get_config()
_logger = logging.getLogger(_config.logging_default_logger_name)

#: Tests may inject an httpx transport (e.g. ``httpx.MockTransport``).
_transport = None
_token: dict = {"value": "", "expires": 0.0}
#: Fixed sender in the search envelope, as the registry's own internal search calls do.
_SENDER = {"sender_app_mnemonic": "consent_manager", "sender_app_url": "http://consent-manager"}


class RegistryLookupError(Exception):
    """The registry or its Keycloak could not be reached or refused us."""


def _digits(value) -> str:
    """The bare number of a national ID: ``FAN-1745…`` and ``1745…`` are the same person."""
    return re.sub(r"\D", "", str(value or ""))


async def _bearer(client: httpx.AsyncClient) -> str:
    if _token["value"] and time.monotonic() < _token["expires"]:
        return _token["value"]
    resp = await client.post(
        _config.registry_lookup_token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": _config.registry_lookup_client_id,
            "client_secret": _config.registry_lookup_client_secret,
        },
    )
    if resp.status_code != 200:
        raise RegistryLookupError(f"token_http_{resp.status_code}")
    body = resp.json()
    _token["value"] = body["access_token"]
    # refresh a little before Keycloak would expire it
    _token["expires"] = time.monotonic() + max(10, int(body.get("expires_in", 60)) - 20)
    return _token["value"]


async def find_phone(subject_value: str, subject_type: Optional[str] = None) -> Optional[str]:
    """The local-form phone of the farmer registered under this ID, or None."""
    if subject_type == "FARMER_ID":
        field, normalise = "functional_record_id", lambda v: str(v or "").strip()
    else:
        field, normalise = "foundational_id", _digits
    wanted = normalise(subject_value)
    if not wanted:
        return None
    csrf = uuid.uuid4().hex  # the staff API wants the double-submit pair on every POST
    envelope = {
        "request_header": {
            "request_id": str(uuid.uuid4()),
            "request_timestamp": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            **_SENDER,
        },
        "request_body": {
            "pagination_request": {"current_page": 1, "page_size": 10, "search_text": wanted},
            "request_payload": {"register_id": _config.registry_lookup_register_id},
        },
    }
    try:
        async with httpx.AsyncClient(
            timeout=_config.registry_lookup_timeout_seconds, transport=_transport
        ) as client:
            token = await _bearer(client)
            resp = await client.post(
                f"{_config.registry_lookup_api_url.rstrip('/')}/register-data/search_in_a_register",
                json=envelope,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-CSRF-Token": csrf,
                    "Cookie": f"X-CSRF-Token={csrf}",
                },
            )
        if resp.status_code == 401:
            _token["expires"] = 0.0  # revoked or rotated: sign in again next time
        if resp.status_code != 200:
            raise RegistryLookupError(f"search_http_{resp.status_code}")
        body = resp.json()
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise RegistryLookupError(type(exc).__name__) from exc

    header = body.get("response_header") or {}
    if str(header.get("response_status", "")).upper() == "ERROR":
        raise RegistryLookupError(f"search_error_{header.get('response_error_code')}")
    hits = (body.get("response_body") or {}).get("response_payload") or []
    hit = next((h for h in hits if normalise(h.get(field)) == wanted), None)
    if not hit:
        return None
    for field in hit.get("display_fields") or []:
        if field.get("field_name") == "primary_phone_number":
            return str(field.get("value") or "").strip() or None
    return None
