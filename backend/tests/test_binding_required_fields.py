"""A new binding must name its Partner-Management partner (DC-469), and a field
of only spaces counts as empty."""
import uuid

CONTROLLER = "farmer-registry"


def _audience():
    return f"req-{uuid.uuid4().hex[:8]}"


def test_new_audience_without_partner_mgmt_id_is_rejected(call):
    status, body = call("POST", "/consent/v1/partners", json={
        "audience": _audience(), "controller_id": CONTROLLER,
    })
    assert status == 422, body
    assert body["field"] == "partner_mgmt_id"


def test_blank_partner_mgmt_id_is_rejected(call):
    for blank in ("", "   "):
        status, body = call("POST", "/consent/v1/partners", json={
            "audience": _audience(), "controller_id": CONTROLLER, "partner_mgmt_id": blank,
        })
        assert status == 422, (blank, body)
        assert body["field"] == "partner_mgmt_id"


def test_blank_audience_or_controller_is_rejected(call):
    for payload in (
        {"audience": "   ", "controller_id": CONTROLLER, "partner_mgmt_id": "PM_X"},
        {"audience": _audience(), "controller_id": "  ", "partner_mgmt_id": "PM_X"},
    ):
        status, body = call("POST", "/consent/v1/partners", json=payload)
        # Schema validation errors come back as 400 (the common error handler).
        assert status == 400, (payload, body)


def test_values_are_trimmed(call):
    audience = _audience()
    status, body = call("POST", "/consent/v1/partners", json={
        "audience": f"  {audience} ", "controller_id": f" {CONTROLLER} ",
        "partner_mgmt_id": "  PM_TRIM  ",
    })
    assert status == 201, body
    assert body["audience"] == audience
    assert body["controller_id"] == CONTROLLER
    assert body["partner_mgmt_id"] == "PM_TRIM"


def test_second_binding_inherits_partner_mgmt_id(call):
    audience = _audience()
    status, _ = call("POST", "/consent/v1/partners", json={
        "audience": audience, "controller_id": CONTROLLER, "partner_mgmt_id": "PM_FIRST",
    })
    assert status == 201
    status, body = call("POST", "/consent/v1/partners", json={
        "audience": audience, "controller_id": "livestock-registry",
    })
    assert status == 201, body
    assert body["partner_mgmt_id"] == "PM_FIRST"


def test_update_rejects_blank_partner_mgmt_id(call):
    status, body = call("POST", "/consent/v1/partners", json={
        "audience": _audience(), "controller_id": CONTROLLER, "partner_mgmt_id": "PM_UPD",
    })
    assert status == 201, body
    status, body = call("PATCH", f"/consent/v1/partners/{body['id']}", json={
        "partner_mgmt_id": "  ",
    })
    assert status == 400, body
