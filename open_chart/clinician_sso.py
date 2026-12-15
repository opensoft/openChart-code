"""Keycloak sign-in for a confirmed, site-local openChart clinician."""

from base64 import urlsafe_b64encode
from functools import lru_cache
from hashlib import sha256
import json
import re
from secrets import token_hex
from time import time
from urllib.parse import urlencode

import frappe
import jwt
import requests

from .ehr_admission import check, locked, pair_id
from .ehr_transport import config, exchange
from .ehr_wire import Refused
from .ehr_workspace import seal, unpack, workspace

ROLE = "OpenChart Clinician"
CALLBACK = "/api/method/open_chart.clinician_sso.callback"
PAGE = "/clinical-workspace"
COOKIE = "openchart-qa-flow"
ISSUER = "https://identity.test:8443/realms/clinicians"


def _site():
    cfg = config("chart", include_workspace=False)
    settings = frappe.conf.get("openchart_oidc")
    host = frappe.local.site
    check(settings and settings.get("issuer") == ISSUER and re.fullmatch(r"oc-[0-9a-f]{24}\.localhost", host))
    check(settings["client"] == "chart-" + host.split(".")[0] and settings["secret"])
    check(cfg["workspace_mode"] == "synthetic-qa" and cfg["peer_site"] == "practice-qa.localhost")
    row = workspace(cfg)
    check(row and locked(cfg).phase == "retired")
    return cfg, settings, row.workspace_id


def _redirect(url):
    frappe.response["type"] = "redirect"
    frappe.response["location"] = url
    frappe.local.response.headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _cache(state):
    return frappe.cache.make_key("openchart:provider:" + sha256(state.encode()).hexdigest())


def _callback_uri():
    return "http://" + frappe.local.site + ":18245" + CALLBACK


@frappe.whitelist(allow_guest=True, methods=["GET"])
def begin(launch):
    if not isinstance(launch, str) or not re.fullmatch("[0-9a-f]{64}", launch):
        raise frappe.PermissionError
    cfg, settings, wid = _site()
    state, nonce, verifier, browser = (token_hex(32) for _ in range(4))
    flow = dict(nonce=nonce, verifier=verifier, workspace=wid, launch=launch,
                browser=sha256(browser.encode()).hexdigest(), pair=pair_id(cfg))
    frappe.cache.set(_cache(state), json.dumps(flow), ex=120)
    frappe.local.cookie_manager.set_cookie(COOKIE, browser, max_age=120, httponly=True, secure=False)
    params = dict(client_id=settings["client"], redirect_uri=_callback_uri(), prompt="none",
                  response_type="code", scope="openid", state=state, nonce=nonce,
                  code_challenge_method="S256",
                  code_challenge=urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode())
    _redirect(ISSUER + "/protocol/openid-connect/auth?" + urlencode(params))


@lru_cache(maxsize=1)
def _keys():
    return jwt.PyJWKClient(ISSUER + "/protocol/openid-connect/certs", timeout=5)


def _identity(settings, code, flow):
    client = settings["client"]
    token = requests.post(ISSUER + "/protocol/openid-connect/token", auth=(client, settings["secret"]),
                          data=dict(grant_type="authorization_code", code=code, redirect_uri=_callback_uri(),
                                    code_verifier=flow["verifier"]), allow_redirects=False, timeout=(5, 10))
    check(token.status_code == 200)
    raw = token.json()["id_token"]
    claims = jwt.decode(raw, _keys().get_signing_key_from_jwt(raw).key, algorithms=["RS256"],
                        issuer=ISSUER, audience=client,
                        options={"require": ["iat", "exp", "sub", "iss", "aud", "nonce"]})
    check(claims["nonce"] == flow["nonce"] and claims.get("azp") == client and claims["sub"])
    return sha256(json.dumps([ISSUER, claims["sub"]], separators=(",", ":")).encode()).hexdigest()


def _confirm(cfg, identity, launch=None):
    request = dict(identity=identity, nonce=token_hex(24), timestamp=int(time()), launch=launch)
    wire = seal(cfg, "clinician-access-v1/request", request)
    result = exchange(cfg, pair_id(cfg), "1.0", wire, clinician=True)
    reply = unpack(cfg, "clinician-access-v1/reply", result)
    check(reply["request"] == request and reply["practice"] and reply["setup"])
    return reply["practice"], reply["setup"]


def _account(identity, wid):
    rows = frappe.db.sql(
        "SELECT local_user,workspace_id FROM ehr_clinician WHERE identity_hash=%s FOR UPDATE",
        (identity,),
    )
    if rows:
        user, workspace_id = rows[0]
        check(workspace_id == wid and frappe.db.get_value("User", user, "enabled")
              and ROLE in frappe.get_roles(user))
        return user
    user = "clinician-" + token_hex(16) + "@registry.test"
    doc = frappe.get_doc(dict(doctype="User", email=user, first_name="Clinician",
                              send_welcome_email=0, user_type="Website User", enabled=1,
                              roles=[{"role": ROLE}])).insert(ignore_permissions=True)
    check(ROLE in frappe.get_roles(doc.name))
    frappe.db.sql("INSERT INTO ehr_clinician VALUES (%s,%s,%s,UNIX_TIMESTAMP())", (identity, doc.name, wid))
    return doc.name


def require_sso(login_manager):
    user = login_manager.user
    if (frappe.conf.get("openchart_oidc") and user and user not in frappe.STANDARD_USERS
            and ROLE in frappe.get_roles(user) and frappe.flags.openchart_verified != user):
        raise frappe.AuthenticationError


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None, error=None):
    try:
        cfg, settings, wid = _site()
        browser = frappe.request.cookies.get(COOKIE)
        check(browser and isinstance(state, str) and re.fullmatch("[0-9a-f]{64}", state))
        raw = frappe.cache.getdel(_cache(state))
        frappe.local.cookie_manager.set_cookie(COOKIE, "", max_age=0, httponly=True, secure=False)
        check(raw and not error and isinstance(code, str) and 0 < len(code) < 4096)
        flow = json.loads(raw)
        check(flow["browser"] == sha256(browser.encode()).hexdigest()
              and flow["workspace"] == wid and flow["pair"] == pair_id(cfg))
        identity = _identity(settings, code, flow)
        _confirm(cfg, identity, flow["launch"])
        user = _account(identity, wid)
        check(frappe.session.user in ("Guest", user))
        if frappe.session.user == "Guest":
            frappe.flags.openchart_verified = user
            frappe.local.login_manager.login_as(user)
        frappe.db.commit()
    except (Refused, requests.RequestException, jwt.PyJWTError, ValueError, TypeError, KeyError):
        frappe.db.rollback()
        return _redirect(PAGE + "?unavailable=1")
    _redirect(PAGE)


def current_office():
    user = frappe.session.user
    if user in ("Guest", "Administrator") or ROLE not in frappe.get_roles(user):
        return None
    try:
        cfg, _, wid = _site()
        rows = frappe.db.sql("SELECT identity_hash FROM ehr_clinician WHERE local_user=%s AND workspace_id=%s",
                             (user, wid))
        if len(rows) == 1 and frappe.db.get_value("User", user, "enabled"):
            return _confirm(cfg, rows[0][0])
    except (Refused, requests.RequestException, KeyError, TypeError, ValueError):
        pass
    return None
