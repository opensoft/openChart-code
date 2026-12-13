"""Site-local signed encounter snapshots, transactional notifications and leased delivery."""

import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from uuid import UUID, uuid4

import frappe
from frappe.utils.password import decrypt, encrypt

from .api.clinical_facts import Publisher, SignedEncounter
from .ehr_admission import binding, check, locked, pair_id
from .ehr_history import fingerprint
from .ehr_store import SiteLedger
from .ehr_transport import (
    channel,
    config,
    decode_wire,
    exchange,
    link_for,
    require,
    response,
)
from .ehr_wire import CORRECT, FINAL, RETRACT, Refused, encode, facts, identity


def _snapshot(scope, encounter):
    row = frappe.db.sql(
        """SELECT snapshot FROM ehr_encounters
        WHERE scope=%s AND encounter=%s FOR UPDATE""",
        (scope, fingerprint(encounter)),
    )
    if row and row[0][0]:
        return json.loads(decrypt(row[0][0]))


def _source(scope, encounter):
    payload = _snapshot(scope, encounter)
    if payload and payload.get("conditions") and not payload.get("_withdrawn"):
        confirmed = frozenset((c["id"], c["version"]) for c in payload["conditions"])
        return SignedEncounter(payload, confirmed)


@frappe.whitelist(methods=["POST"])
def read(uid, version, wire):
    cfg = config("chart")
    require(cfg, integration=True)
    gate = locked(cfg)
    check(gate.version() == version, "schema_invalid")
    peer = channel(cfg, uid, version)
    packet = decode_wire(wire)
    req = peer.unpack("read", packet)
    if req["encounter"] is not None:
        check(link_for(cfg, req["encounter"]) == uid, "not_authorized")
    publisher = Publisher(peer, SiteLedger(), clinician_source=_source if cfg["operators"] else None)
    result = publisher.respond(packet)
    gate.observe(peer.unpack("response/" + req["nonce"], result))
    gate.current()
    return response(result)


def _signed(cfg, encounter, submitted, previous):
    # Signing requires a separate explicit confirmation of the diagnosis set.
    # Intake submissions are never a source for this operation.
    payload = deepcopy(submitted)
    check(payload.pop("confirm_all_diagnoses", False) is True and payload["conditions"])
    check("documentation_final" not in payload and payload["result"] == "facts")
    payload["documentation_final"] = {
        "final": True,
        "signer_ref": cfg["operators"][frappe.session.user],
        "signed_at": datetime.now(timezone.utc).isoformat(),
    }
    refs = facts(payload, encounter)
    if not previous:
        check(all("supersedes" not in row for row in payload["conditions"] + payload.get("procedures", [])))
        return payload, FINAL, refs, []
    before = {identity(r)[:2]: r for r in facts(previous, encounter)}
    after = {identity(r)[:2]: r for r in refs}
    check(before.keys() == after.keys(), "explicit_withdrawal_required")
    changed = [key for key in after if after[key] != before[key]]
    check(("Encounter", encounter) in changed, "new_encounter_version_required")
    for field in ("conditions", "procedures"):
        prior = {r["id"]: r for r in previous.get(field, [])}
        for item in payload.get(field, []):
            old = prior[item["id"]]
            kind = "Condition" if field == "conditions" else "Procedure"
            check(item == old or item.get("supersedes") == before[kind, item["id"]], "missing_predecessor")
            check(item == old or item["version"] > old["version"], "immutable_version")
    return payload, CORRECT, [after[k] for k in changed], [before[k] for k in changed]


@frappe.whitelist(methods=["POST"])
def sign(encounter, event, snapshot):
    """A clinician signs the complete billing subset for a pre-bound encounter."""
    return _publish(encounter, event, snapshot, None)


@frappe.whitelist(methods=["POST"])
def withdraw(encounter, event, targets, reason="withdrawn"):
    check(reason in ("withdrawn", "entered_in_error"), "invalid_retraction")
    return _publish(encounter, event, None, targets, reason)


def _remaining(previous, chosen, valid, reason):
    current = chosen & valid
    if reason == "entered_in_error":
        check(
            len(chosen) == len(current) == 1 and next(iter(current))[0] in ("Procedure", "Condition"),
            "invalid_retraction",
        )
    if any(kind == "Encounter" for kind, _, _ in chosen):
        return dict(previous, _withdrawn=True)
    value = deepcopy(previous)
    for field, kind in (("procedures", "Procedure"), ("conditions", "Condition")):
        if field in value:
            value[field] = [row for row in value[field] if (kind, row["id"], row["version"]) not in current]
            if field == "procedures" and not value[field]:
                del value[field]
    return value


def _publish(encounter, event, snapshot, targets, reason=None):
    cfg = config("chart")
    require(cfg)
    gate = locked(cfg)
    uid = link_for(cfg, encounter)
    peer = channel(cfg, uid, gate.version(creating=True))
    scope = peer.scope
    event = str(UUID(event))
    data = [encounter, snapshot, targets, frappe.session.user]
    if reason == "entered_in_error":
        data.append(reason)
    intent = fingerprint(data)
    saved = frappe.db.sql(
        "SELECT intent,message_id FROM ehr_events WHERE scope=%s AND source_event=%s FOR UPDATE",
        (scope, event),
    )
    if saved:
        check(saved[0][0] == intent, "event_conflict")
        return saved[0][1]

    previous = _snapshot(scope, encounter)
    if snapshot is not None:
        check(not previous or not previous.get("_withdrawn"), "withdrawn_snapshot")
        value, kind, refs, old = _signed(cfg, encounter, snapshot, previous)
    else:
        check(previous and targets, "missing_encounter")
        valid = {identity(r) for r in facts(previous, encounter)}
        chosen = {identity(r) for r in targets}
        check(len(chosen) == len(targets), "unpublished_target")
        # The latest snapshot may no longer contain a delivered 1.0 version.
        # Prove its original encounter here. Publisher also checks that every
        # outstanding pointer is covered for a whole-encounter withdrawal.
        for target in chosen:
            check(
                frappe.db.sql(
                    """SELECT 1 FROM ehr_fact_history
                WHERE scope=%s AND ref=%s AND encounter=%s AND withdrawn=0 FOR UPDATE""",
                    (scope, fingerprint(target), fingerprint(encounter)),
                ),
                "unpublished_target",
            )
        # A superseded-only withdrawal must not hide the corrected snapshot.
        if reason == "entered_in_error":
            peer.require("read")
        value = _remaining(previous, chosen, valid, reason)
        kind, refs, old = RETRACT, targets, []

    pub = Publisher(peer, SiteLedger(), clinician_source=_source)
    if kind != RETRACT:
        frappe.db.sql(
            """INSERT INTO ehr_encounters(scope,encounter,snapshot) VALUES(%s,%s,%s)
            ON DUPLICATE KEY UPDATE snapshot=VALUES(snapshot)""",
            (scope, fingerprint(encounter), encrypt(encode(value).decode())),
        )
    packet = pub.notify(
        kind,
        refs,
        old=old,
        event=event,
        encounter=encounter,
        reason=reason,
    )
    msg = peer.unpack("notify", packet)
    if kind == RETRACT:
        frappe.db.sql(
            "UPDATE ehr_encounters SET snapshot=%s WHERE scope=%s AND encounter=%s",
            (encrypt(encode(value).decode()), scope, fingerprint(encounter)),
        )
    else:
        gate.observe(pub._message("facts.result", value))
    gate.observe(msg)
    mid = msg["message_id"]
    frappe.db.sql("INSERT INTO ehr_events VALUES(%s,%s,%s,%s)", (scope, event, intent, mid))
    frappe.db.sql(
        """INSERT INTO ehr_outbox
        (pair,scope,message_id,source_event,wire_version,binding,envelope,status,next_due)
        VALUES(%s,%s,%s,%s,%s,%s,%s,'ready',0)""",
        (pair_id(cfg), scope, mid, event, peer.version, binding(peer, msg), encrypt(encode(msg).decode())),
    )
    gate.current()
    return mid


def _lease(cfg):
    gate = locked(cfg)
    if gate.phase == "frozen":
        return
    now = int(time.time())
    rows = frappe.db.sql(
        """SELECT message_id,wire_version,binding,envelope,attempts,scope
        FROM ehr_outbox WHERE pair=%s AND status IN ('ready','sending') AND next_due<=%s
        ORDER BY seq LIMIT 1 FOR UPDATE""",
        (pair_id(cfg), now),
    )
    if not rows:
        return
    mid, version, digest, body, attempts, scope = rows[0]
    lease = str(uuid4())
    frappe.db.sql(
        """UPDATE ehr_outbox SET status='sending',lease=%s,attempts=attempts+1,next_due=%s
        WHERE message_id=%s""",
        (lease, now + 90, mid),
    )
    frappe.db.commit()  # No sender lock across the HTTP call. A crash leaves a recoverable lease.
    return mid, version, digest, body, attempts + 1, lease, scope, gate


def _send(cfg, job):
    mid, version, digest, body, _, _, scope, gate = job
    msg = json.loads(decrypt(body))
    peer = channel(cfg, msg["link_id"], version, dispatching=True)
    check(peer.scope == scope and msg["message_id"] == mid and binding(peer, msg) == digest)
    entry = gate.record["entries"].get(mid)
    if version == "1.0" and gate.phase == "drain" and entry and entry["until"] <= time.time():
        # Ask only for existing evidence. The clinical packet never leaves this
        # site after expiry. The receiver checks the same signed inventory.
        gate.current()
        check(mid not in gate.record["closed"] and entry["scope"] == scope and entry["digest"] == digest)
        query = {"event": mid, "entry": entry, "revision": fingerprint(gate.record)}
        packet = peer.pack("receipt.lookup", query)
        result = exchange(cfg, peer.link, version, packet, receipt_only=True)
        proof = peer.unpack("receipt.confirm/" + mid, result)
        check(proof["query"] == query, "receipt_mismatch")
        ack = proof["ack"]
    else:
        gate.admit(peer, msg)
        received = exchange(cfg, peer.link, version, peer.pack("notify", msg))
        ack = peer.unpack("receipt/" + mid, received)
    # Admission at the receiver governs acceptance. The reply can arrive
    # after expiration without authorizing another clinical delivery.
    gate.current()
    if ack.get("retry"):
        return "retry"
    expected = {FINAL: "read_final_facts", CORRECT: "read_corrected_facts", RETRACT: "review_withdrawal"}
    check(ack["action"] == expected[msg["message_type"]], "invalid_receipt")
    # The receiver persists clinical review separately from transport.
    return "accepted"


def dispatch(limit=20):
    """Scheduler only. Never expose retry, redrive or checkpoint changes over HTTP."""
    if not frappe.conf.get("ehr_exchange"):
        return 0
    cfg = config("chart")
    done = 0
    for _ in range(min(limit, 50)):
        job = _lease(cfg)
        if not job:
            frappe.db.commit()
            break
        mid, _, _, _, attempts, lease, _, _ = job
        try:
            result = _send(cfg, job)
        except Refused as exc:
            result = "retry" if str(exc) in ("peer_unavailable", "stale_checkpoint") else "blocked"
        except Exception:
            result = "retry"  # Never put an exception, PHI or packet in queue status.
        now = int(time.time())
        status = "accepted" if result == "accepted" else "held"
        if result == "retry" and attempts < 8:
            status = "ready"
        frappe.db.sql(
            """UPDATE ehr_outbox SET status=%s, lease=NULL,last_code=%s,next_due=%s,
            accepted=%s, envelope=IF(%s='accepted',NULL,envelope)
            WHERE message_id=%s AND lease=%s AND status='sending'""",
            (
                status,
                result,
                now + min(3600, 30 * 2 ** min(attempts, 7)),
                now if status == "accepted" else None,
                status,
                mid,
                lease,
            ),
        )
        if status == "accepted" and frappe.db._cursor.rowcount == 1:
            done += 1
        frappe.db.commit()
    return done


def redrive(mid):
    cfg = config("chart")
    require(cfg)
    gate = locked(cfg)
    check(gate.phase != "frozen")
    entry = gate.record["entries"].get(mid)
    lookup = bool(
        gate.phase == "drain" and entry and mid not in gate.record["closed"] and entry["until"] <= time.time()
    )
    frappe.db.sql(
        """UPDATE ehr_outbox SET status='ready',next_due=0 WHERE pair=%s AND message_id=%s
        AND status='held' AND (last_code='retry' OR (wire_version='1.0' AND %s=1))
        AND envelope IS NOT NULL""",
        (pair_id(cfg), mid, int(lookup)),
    )
    check(frappe.db._cursor.rowcount == 1, "redrive_refused")
