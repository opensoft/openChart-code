"""Optional receiver for the two-site staff pilot. No clinical authority is granted here."""

import time

import frappe
import requests


def adapter():
    # Standalone openChart sites have no openPractice dependency.
    if not (frappe.conf.get("staff_sso_pilot") or {}).get("enabled"):
        raise frappe.DoesNotExistError
    from open_practice import staff_oidc

    return staff_oidc, staff_oidc.config("chart")


def authorize(oidc, cfg, sub, **data):
    user = cfg["accounts"].get(sub)
    oidc.require(
        user and user not in frappe.STANDARD_USERS and frappe.db.get_value("User", user, "enabled")
    )
    response = requests.post(
        oidc.APP + "/api/method/open_practice.staff_sso.verify_chart",
        headers={"X-Chart-Channel": cfg["channel"]},
        json=dict(client=cfg["client"], subject=sub, **data),
        timeout=(3, 12),
        allow_redirects=False,
    )
    oidc.require(response.status_code == 200)
    scope = response.json()["message"]
    oidc.require(scope["practice"] == cfg["practice"] and scope["lease"])
    return user, scope["lease"]


def before_request():
    if not (frappe.conf.get("staff_sso_pilot") or {}).get("enabled") or frappe.session.user == "Guest":
        return
    oidc, cfg = adapter()
    try:
        session = oidc.read("chart", oidc.session_key())
        oidc.require(session and session["exp"] > time.time())
        user, _ = authorize(oidc, cfg, session["sub"], lease=session["lease"])
        oidc.require(frappe.session.user == user)
        frappe.flags.verified_clinician = user
    except oidc.ERRORS:
        oidc.audit("chart access ended")
        from frappe.handler import logout

        logout()
        raise frappe.PermissionError from None


@frappe.whitelist(allow_guest=True, methods=["GET"])
def enter(ticket):
    oidc, cfg = adapter()
    if not isinstance(ticket, str) or len(ticket) != 43:
        oidc.audit("chart denied")
        return oidc.redirect(oidc.APP + "/connected-logins?result=retry")
    oidc.start(cfg, "chart", data={"ticket": ticket}, prompt="none")


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None):
    oidc, cfg = adapter()
    try:
        flow, claims = oidc.finish(cfg, state, code)
        oidc.require(flow["action"] == "chart")
        sub = claims["sub"]
        user, lease = authorize(oidc, cfg, sub, ticket=flow["data"]["ticket"])
        oidc.require(frappe.session.user in ("Guest", user))
        if frappe.session.user == "Guest":
            frappe.local.login_manager.login_as(user)
            frappe.db.commit()
        oidc.put("chart", oidc.session_key(), dict(sub=sub, lease=lease, exp=claims["exp"]), ttl=900)
        oidc.audit("chart opened")
        oidc.redirect("/clinician")
    except oidc.ERRORS:
        oidc.audit("chart denied")
        oidc.redirect(oidc.APP + "/connected-logins?result=retry")
