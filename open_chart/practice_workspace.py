"""Create one isolated workspace per approved synthetic site pair. No clinician privileges."""

import re
import time
from uuid import uuid4

import frappe

from .ehr_admission import check, locked
from .ehr_transport import config, decode_wire, require, response
from .ehr_workspace import SUBSCRIBER, VERSION, create, save_sample, seal, unpack, workspace


def _sample(cfg, row):
    # Only the registrar can create identifiers. Conflicts and time-limited
    # identifiers require review outside this single-visit rehearsal.
    matches = frappe.get_all(
        "OC Patient External Identifier",
        filters={"issuer_or_endpoint": cfg["practice"], "value": SUBSCRIBER},
        fields=["patient", "namespace", "status", "effective_start", "effective_end"],
    )
    check(len(matches) == 1, "identity_review")
    match = matches[0]
    check(match.namespace == "openpractice" and match.status == "active"
          and not match.effective_start and not match.effective_end
          and frappe.db.exists("OC Patient", match.patient), "identity_review")
    sample = dict(patient=match.patient, uid=row.workspace_id, encounter="SYN-" + row.workspace_id)
    save_sample(cfg, row, sample)
    return sample


@frappe.whitelist(methods=["POST"])
def activate(uid, version, wire):
    cfg = config("chart", include_workspace=False)
    require(cfg, integration=True)
    check(version == VERSION and re.fullmatch("[0-9a-f]{64}", uid), "schema_invalid")
    request = unpack(cfg, "request", decode_wire(wire))
    check(set(request) == {"practice", "actor", "action", "nonce", "timestamp", "workspace"})
    check(request["practice"] == uid and re.fullmatch("[0-9a-f]{64}", request["actor"]))
    check(abs(time.time() - request["timestamp"]) < 90 and re.fullmatch("[0-9a-f]{32}", request["nonce"]))
    row = workspace(cfg, lock=True)
    check(not row or row.practice_ref == uid, "workspace_conflict")
    sample = None
    if request["action"] == "start":
        check(request["workspace"] is None)
        if not row:
            create(cfg, uid, str(uuid4()), request["actor"])
            row = workspace(cfg, lock=True)
    else:
        check(request["action"] == "sample" and row and row.workspace_id == request["workspace"])
        sample = _sample(cfg, row)
    locked(cfg).current()
    reply = dict(request=request, workspace=row.workspace_id, sample=sample)
    return response(seal(cfg, "reply", reply))
