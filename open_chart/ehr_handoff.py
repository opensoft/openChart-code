"""Opt-in single-issuer patient linking and status-only clinical handoff."""
from datetime import datetime, timezone
import json
from unicodedata import normalize
from uuid import UUID, uuid4

import frappe
from frappe.utils.password import decrypt, encrypt

from .ehr_admission import check, locked, pair_id
from .ehr_history import fingerprint
from .ehr_links import identifier_origin, schema
from .ehr_transport import channel, config, decode_wire, link_for, require, response
from .handoff_wire import PIN, ROLE, STATUS, pack, unpack, validator


def _patient(target):
    rows = frappe.db.sql(
        "SELECT name,patient_name,date_of_birth,sex_recorded,modified FROM `tabOC Patient` WHERE name=%s FOR UPDATE",
        (target,),
    )
    check(len(rows) == 1 and rows[0][0] == target)
    name, display, dob, sex, modified = rows[0]
    return dict(id=name, name=display, birth_date=str(dob) if dob else None,
                administrative_sex=sex, revision=fingerprint([name, display, str(dob), sex, str(modified)]))


def _normalized(name):
    return " ".join(normalize("NFKC", name).casefold().split())


def _admit(cfg, body):
    check(body["office"] == cfg["handoff_office"])
    permitted = cfg["handoff_subjects"].get(body["patient"])
    check(isinstance(permitted, dict) and permitted.get("active") is True)
    return permitted


def _reference(issuer, namespace, value):
    return dict(issuer=issuer, namespace=namespace, value=value)


def _decision(cfg, sent, allowed, revision):
    from .api.v1 import _register_identifier

    subject = dict(sent["subject"])
    patient = subject["openpractice_patient"]["value"]
    payload = sent["payload"]
    snapshot = payload["snapshot"]
    legal = snapshot["legal_name"]
    display = " ".join(part for part in [*legal.get("given", []), legal.get("family"), legal.get("suffix")] if part)
    check(bool(display.strip()))
    new = payload["mode"] == "create_new"
    reason = None
    if new:
        check(allowed.get("create") is True and revision is None and "ehr_patient" not in subject)
        check("confirmed_by" not in payload)
        target = None
    else:
        target = subject["ehr_patient"]["value"]
        check(payload["mode"] == "link_existing" and payload.get("confirmed_by") and target in allowed["targets"])
        check(subject["ehr_patient"] == _reference(cfg["chart"], "openchart", target))
        chart = _patient(target)
        if revision != chart["revision"]:
            return dict(no_write=True, link=sent["link_id"], message=sent["message_id"])
        if not chart["birth_date"]:
            reason = "date_of_birth_empty"
        elif chart["birth_date"] != snapshot["birth_date"] or _normalized(chart["name"]) != _normalized(display):
            reason = "demographics_disagree"

    rows = frappe.db.sql(
        """SELECT patient,value FROM `tabOC Patient External Identifier`
           WHERE issuer_or_endpoint=%s AND namespace='openpractice' AND status='active'
           AND (value=%s OR patient=%s) FOR UPDATE""", (cfg["practice"], patient, target),
    )
    if any(value == patient for _, value in rows):
        reason = "issuer_value_active_elsewhere"
    elif rows:
        reason = "second_active_link_same_issuer"

    if reason:
        outcome = dict(result="identity_review", review_id=str(uuid4()), review_reason=reason)
    else:
        if new:
            target = frappe.get_doc(dict(doctype="OC Patient", patient_name=display,
                                         date_of_birth=snapshot["birth_date"],
                                         sex_recorded=snapshot["administrative_sex"])).insert(ignore_permissions=True).name
            subject["ehr_patient"] = _reference(cfg["chart"], "openchart", target)
        receipt = _register_identifier(target, cfg["practice"], "openpractice", patient,
                                       identifier_origin(sent["link_id"], sent["message_id"]), integration=True)
        check(receipt["status"] == "active")
        outcome = dict(result="linked", applied_version=payload["demographic_version"])
    reply = dict(contract=sent["contract"], contract_version="1.0", issuer=cfg["chart"],
                 message_type="link.result", message_id=str(uuid4()), link_id=sent["link_id"],
                 correlation_id=sent["message_id"], issued_at=datetime.now(timezone.utc).isoformat(),
                 subject=subject, payload=outcome)
    check(schema().is_valid(reply))
    return reply


def _link(cfg, action, body):
    allowed = _admit(cfg, body)
    pair = pair_id(cfg)
    source = fingerprint([body["office"], body["patient"]])
    uid = body["link"]
    if uid is not None:
        check(str(UUID(uid)) == uid)
        check(not frappe.db.sql("SELECT 1 FROM ehr_revoked WHERE pair=%s AND uid=%s FOR UPDATE", (pair, uid)))
    if action == "compare":
        target = body["target"]
        check(set(body) == {"office", "patient", "target", "link"})
        if uid is None:
            check(target in allowed["targets"])
        else:
            check(frappe.db.sql("""SELECT 1 FROM ehr_initial WHERE pair=%s AND uid=%s
                  AND source=%s AND active_target=%s FOR UPDATE""", (pair, uid, source, fingerprint(target))))
        return dict(_patient(target), issuer=cfg["chart"], namespace="openchart")

    expected = {"office", "patient", "link", "message"}
    check(action in ("confirm", "lookup") and uid is not None)
    check(set(body) == (expected if action == "lookup" else expected | {"sent", "revision"}))
    mid = body["message"]
    check(str(UUID(mid)) == mid)
    prior = frappe.db.sql("""SELECT uid,mid,source,intent,decision FROM ehr_initial
                           WHERE pair=%s AND (uid=%s OR mid=%s) FOR UPDATE""", (pair, uid, mid))
    if prior:
        check(len(prior) == 1 and tuple(prior[0][:3]) == (uid, mid, source))
        check(action == "lookup" or fingerprint(body) == prior[0][3])
        result = json.loads(decrypt(prior[0][4]))
        if "sent" in result and "ehr_patient" in result["sent"]["subject"]:
            check(result["sent"]["subject"]["ehr_patient"]["value"] in allowed["targets"])
        elif "sent" in result:
            check(allowed.get("create") is True)
        return result["reply"]
    if action == "lookup":
        return None
    sent = body["sent"]
    check(schema().is_valid(sent) and sent["message_type"] == "link.request")
    check(sent["issuer"] == cfg["practice"] and sent["message_id"] == mid and sent["link_id"] == uid)
    check(sent["subject"]["openpractice_patient"] == _reference(cfg["practice"], "openpractice", body["patient"]))
    reply = _decision(cfg, sent, allowed, body["revision"])
    target = None
    if reply.get("payload", {}).get("result") == "linked":
        target = fingerprint(reply["subject"]["ehr_patient"]["value"])
    sealed = encrypt(json.dumps(dict(sent=sent, reply=reply)))
    frappe.db.sql("""INSERT INTO ehr_initial(pair,uid,mid,source,intent,decision,active_source,active_target)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                  (pair, uid, mid, source, fingerprint(body), sealed, source if target else None, target))
    return reply


def _context(cfg, gate, encounter):
    check(cfg.get("documentation_status_pin") == PIN and cfg.get("handoff_enabled") is True)
    uid = link_for(cfg, encounter)
    peer = channel(cfg, uid, gate.version())
    peer.require("read")
    return uid, peer.scope


def _author(scope, encounter):
    rows = frappe.db.sql("SELECT author FROM ehr_started WHERE scope=%s AND encounter=%s FOR UPDATE",
                         (scope, fingerprint(encounter)))
    return rows[0][0] if rows else None


def require_author(scope, encounter):
    check(_author(scope, encounter) == fingerprint(frappe.session.user), "not_authorized")


@frappe.whitelist(methods=["POST"])
def begin(encounter):
    """Named clinician attests that work has begun. No draft content is published."""
    from .ehr_site import _snapshot

    cfg = config("chart")
    require(cfg)
    gate = locked(cfg)
    _, scope = _context(cfg, gate, encounter)
    check(not _snapshot(scope, encounter))
    if not _author(scope, encounter):
        frappe.db.sql("INSERT INTO ehr_started(scope,encounter,author) VALUES (%s,%s,%s)",
                      (scope, fingerprint(encounter), fingerprint(frappe.session.user)))
    require_author(scope, encounter)
    gate.current()
    return {"started": True}


def _status(cfg, gate, nonce, body):
    from .ehr_site import _snapshot

    encounter = body["encounter"]
    uid, scope = _context(cfg, gate, encounter)
    fields = dict(contract=STATUS, contract_version="1.0", tenant=cfg["tenant"], practice=cfg["practice"],
                  chart=cfg["chart"], link=uid, patient=cfg["links"][uid]["patient"], encounter=encounter)
    check(body == dict(fields, pin=PIN))
    record = _snapshot(scope, encounter)
    if record:
        state = "withdrawn" if record.get("_withdrawn") else "final"
    else:
        state = "unsigned" if _author(scope, encounter) else "unavailable"
    result = dict(fields, request=nonce, status=state)
    check(validator().is_valid(result))
    return result


@frappe.whitelist(methods=["POST"])
def receive(uid, version, wire):
    cfg = config("chart")
    require(cfg, integration=True)
    roles = frappe.get_roles(frappe.session.user)
    check(ROLE in roles and "System Manager" not in roles)
    check(version == "1.0" and UUID(hex=uid).hex == uid)
    request = unpack(cfg, "request", uid, decode_wire(wire))
    check(set(request) == {"action", "body"})
    gate = locked(cfg)
    gate.current()
    action, body = request["action"], request["body"]
    result = _status(cfg, gate, uid, body) if action == "status" else _link(cfg, action, body)
    gate.current()
    return response(pack(cfg, "reply", uid, dict(action=action, body=result)))
