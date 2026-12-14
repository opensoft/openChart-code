"""openChart billing boundary. No whitelisted method, patient intake or chart-table access.

The default site has no clinician encounter capability (CF-06). An independently
authorized source may supply only finalized, clinician-authored snapshots.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3
from uuid import UUID, uuid4

from open_chart.ehr_history import History, fingerprint, initialize, snapshot_rows
from open_chart.ehr_wire import (
    CONTRACT, CORRECT, FINAL, RETRACT, Refused, facts, identity, predecessors,
)


@dataclass(frozen=True, repr=False)
class SignedEncounter:
    payload: dict
    confirmed_diagnoses: frozenset[tuple[str, int]]


class Publisher:
    def __init__(self, channel, database, *, clinician_source=None):
        self.peer = channel
        self.database = database
        self.source = clinician_source
        if hasattr(database, "transaction"):
            return  # Site migrations own the relational schema.
        with self._connect() as db:
            initialize(db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS read_requests(
                    scope TEXT, nonce TEXT, PRIMARY KEY(scope,nonce));
                CREATE TABLE IF NOT EXISTS deliveries(
                    scope TEXT, event TEXT, message_id TEXT UNIQUE, issued_at TEXT, checksum TEXT,
                    PRIMARY KEY(scope,event));
            """)

    @contextmanager
    def _connect(self):
        if hasattr(self.database, "transaction"):
            with self.database.transaction() as db:
                yield db
            return
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _message(self, kind, payload, event=None, issued_at=None):
        peer = self.peer
        msg = {"contract": CONTRACT, "contract_version": peer.version, "issuer": peer.chart,
               "link_id": peer.link, "subject": peer.subject, "message_id": event or str(uuid4()),
               "issued_at": issued_at or datetime.now(timezone.utc).isoformat(),
               "message_type": kind, "payload": payload}
        peer.validate(msg)
        return msg

    def _read(self, db, encounter_id, *, publish=None):
        record = self.source(self.peer.scope, encounter_id) if self.source else None
        if record is None:
            return {"result": "no_billable_facts"}
        if not isinstance(record, SignedEncounter):
            raise Refused("invalid_source")
        payload = record.payload
        self._message("facts.result", payload)
        refs = facts(payload, encounter_id)
        if any((row["id"], row["version"]) not in record.confirmed_diagnoses
               for row in payload.get("conditions", [])):
            raise Refused("unconfirmed_diagnosis")
        selected = {identity(ref) for ref in (publish if publish is not None else refs)}
        if not selected.issubset({identity(ref) for ref in refs}):
            raise Refused("unverified_notification")
        history = History(db, self.peer.scope)
        for ref, content, previous in snapshot_rows(payload):
            if identity(ref) in selected and not history.observe(ref, fingerprint(encounter_id), content, previous):
                raise Refused("stale_fact")
        return payload

    def respond(self, request):
        """Return a signed response bound to the caller's one-use read request."""
        query = self.peer.unpack("read", request)
        if not isinstance(query, dict) or set(query) != {"nonce", "encounter"}:
            raise Refused("invalid_request")
        nonce, encounter = query["nonce"], query["encounter"]
        if not isinstance(nonce, str) or len(nonce) != 32:
            raise Refused("invalid_request")
        self.peer.require("read")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO read_requests VALUES(?,?)", (self.peer.scope, nonce))
            except sqlite3.IntegrityError:
                raise Refused("repeated_request") from None
            if encounter is None:
                msg = self._message("capability.result", {"billable_facts_supported": self.source is not None})
            elif isinstance(encounter, str) and encounter.strip() and len(encounter) <= 128:
                msg = self._message("facts.result", self._read(db, encounter))
            else:
                raise Refused("invalid_request")
            if self.peer.version == "1.0" and encounter is not None:
                raise Refused("qualification_control")
            packet = self.peer.pack("response/" + nonce, msg)
            self.peer.require("read")
            return packet

    def _withdraw(self, db, targets):
        keys = {fingerprint(identity(ref)) for ref in targets}
        scope = self.peer.scope
        for ref in targets:
            if ref["resource_type"] == "Encounter":
                # A superseded version can still be current at the recipient.
                remaining = db.execute("""SELECT ref FROM fact_history
                                          WHERE scope=? AND encounter=? AND withdrawn=0""",
                                       (scope, fingerprint(ref["id"])))
                if any(row[0] not in keys for row in remaining):
                    raise Refused("incomplete_withdrawal")
        for key in keys:
            changed = db.execute("""UPDATE fact_history SET retired=1,withdrawn=1
                                    WHERE scope=? AND ref=? AND withdrawn=0""", (scope, key))
            if not changed.rowcount:
                raise Refused("unpublished_target")

    def _confirm(self, db, encounter, refs, old):
        if not encounter:
            raise Refused("missing_encounter")
        if old:
            index = {identity(ref)[:2]: ref for ref in refs}
            history = History(db, self.peer.scope)
            for ref in old:
                history.correct(index[identity(ref)[:2]], ref, fingerprint(encounter))
        payload = self._read(db, encounter, publish=refs)
        if payload["result"] != "facts":
            raise Refused("unverified_notification")

    @staticmethod
    def _payload(kind, refs, old, reason):
        payload = {"resource_refs": list(refs)}
        if old:
            payload["supersedes"] = list(old)
        if kind == RETRACT:
            if old or reason not in ("withdrawn", "entered_in_error"):
                raise Refused("invalid_retraction")
            payload["retraction_reason"] = reason
        elif reason is not None or (kind == FINAL and old):
            raise Refused("schema_invalid")
        return payload

    def notify(self, kind, refs, *, old=(), reason=None, event=None, encounter=None):
        """Map a stable source event to one durable wire identity per destination."""
        peer = self.peer
        peer.require(kind)
        if kind not in (FINAL, CORRECT, RETRACT) or (kind != RETRACT and self.source is None):
            raise Refused("publication_disabled")
        payload = self._payload(kind, refs, old, reason)
        source = str(uuid4()) if event is None else str(UUID(event))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""SELECT message_id,issued_at,checksum FROM deliveries
                                  WHERE scope=? AND event=?""", (peer.scope, source)).fetchone()
            if saved:
                # Reconstruct from the authorized caller's input, never re-sign
                # an unverified stored packet. Only the transport key may change.
                msg = self._message(kind, payload, saved[0], saved[1])
                if fingerprint([peer.scope, peer.pin, msg]) != saved[2]:
                    raise Refused("event_conflict")
            else:
                msg = self._message(kind, payload)
                if kind == CORRECT:
                    predecessors(payload["resource_refs"], payload.get("supersedes", []))
                if kind == RETRACT:
                    self._withdraw(db, payload["resource_refs"])
                else:
                    self._confirm(db, encounter, payload["resource_refs"], payload.get("supersedes", []))
                db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?)",
                           (peer.scope, source, msg["message_id"], msg["issued_at"],
                            fingerprint([peer.scope, peer.pin, msg])))
            packet = peer.pack("notify", msg)
            peer.require(kind)
            return packet
