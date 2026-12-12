"""openChart billing boundary. No whitelisted method, patient intake or chart-table access.

The default site has no clinician encounter capability (CF-06). An independently
authorized source may supply only finalized, clinician-authored snapshots.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import sqlite3
from uuid import UUID, uuid4

from open_chart.ehr_wire import (
    CONTRACT, CORRECT, FINAL, RETRACT, Refused, encode, facts, identity, predecessors,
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
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS published(
                    scope TEXT, ref TEXT, encounter TEXT, retired INTEGER DEFAULT 0,
                    PRIMARY KEY(scope,ref));
                CREATE TABLE IF NOT EXISTS read_requests(
                    scope TEXT, nonce TEXT, PRIMARY KEY(scope,nonce));
                CREATE TABLE IF NOT EXISTS sent(
                    scope TEXT, event TEXT, packet BLOB, PRIMARY KEY(scope,event));
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _message(self, kind, payload, event=None):
        peer = self.peer
        msg = dict(contract=CONTRACT, contract_version=peer.version, issuer=peer.chart,
                   link_id=peer.link, subject=peer.subject, message_id=event or str(uuid4()),
                   issued_at=datetime.now(timezone.utc).isoformat(), message_type=kind, payload=payload)
        peer.validate(msg)
        return msg

    def _key(self, ref):
        return sha256(encode(identity(ref))).hexdigest()

    def _known(self, db, ref):
        return db.execute("SELECT encounter,retired FROM published WHERE scope=? AND ref=?",
                          (self.peer.scope, self._key(ref))).fetchone()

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
        if publish is not None:
            selected = {identity(ref) for ref in publish}
            if not selected.issubset({identity(ref) for ref in refs}):
                raise Refused("unverified_notification")
            refs = publish
        encounter = sha256(encode(encounter_id)).hexdigest()
        for ref in refs:
            known = self._known(db, ref)
            if known and known != (encounter, 0):
                raise Refused("stale_fact")
            db.execute("INSERT OR IGNORE INTO published(scope,ref,encounter) VALUES(?,?,?)",
                       (self.peer.scope, self._key(ref), encounter))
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
            packet = self.peer.pack("response/" + nonce, msg)
            self.peer.require("read")
            return packet

    def _check_withdrawal(self, db, targets):
        keys = {self._key(ref) for ref in targets}
        for ref in targets:
            if ref["resource_type"] == "Encounter":
                # Never send only a subset of the encounter's remaining withdrawals.
                encounter = sha256(encode(ref["id"])).hexdigest()
                active = db.execute("""SELECT ref FROM published
                                       WHERE scope=? AND encounter=? AND retired=0""",
                                    (self.peer.scope, encounter))
                if any(row[0] not in keys for row in active):
                    raise Refused("incomplete_withdrawal")

    def _confirm(self, db, encounter, refs, old):
        if not encounter:
            raise Refused("missing_encounter")
        payload = self._read(db, encounter, publish=refs)
        if payload["result"] != "facts":
            raise Refused("unverified_notification")
        previous = {identity(row["supersedes"]) for group in ("conditions", "procedures")
                    for row in payload.get(group, []) if "supersedes" in row}
        for ref in old:
            if self._known(db, ref) != (sha256(encode(encounter)).hexdigest(), 0):
                raise Refused("unknown_predecessor")
            if ref["resource_type"] != "Encounter" and identity(ref) not in previous:
                raise Refused("unverified_predecessor")

    def notify(self, kind, refs, *, old=(), reason=None, event=None, encounter=None):
        """Use a stable source-event UUID. Persist the original packet for retries."""
        self.peer.require(kind)
        if kind not in (FINAL, CORRECT, RETRACT) or (kind != RETRACT and self.source is None):
            raise Refused("publication_disabled")
        payload = {"resource_refs": list(refs)}
        if old:
            payload["supersedes"] = list(old)
        if kind == RETRACT:
            if old or reason not in ("withdrawn", "entered_in_error"):
                raise Refused("invalid_retraction")
            payload["retraction_reason"] = reason
        elif reason is not None or (kind == FINAL and old):
            raise Refused("schema_invalid")
        event = str(uuid4()) if event is None else str(UUID(event))
        msg = self._message(kind, payload, event)
        peer = self.peer
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT packet FROM sent WHERE scope=? AND event=?",
                                  (peer.scope, event)).fetchone()
            if previous:
                recorded = peer.unpack("notify", previous[0])
                if recorded["message_type"] != kind or recorded["payload"] != payload:
                    raise Refused("event_conflict")
                peer.require(kind)
                return previous[0]
            if kind == CORRECT:
                predecessors(payload["resource_refs"], payload.get("supersedes", []))
            targets = payload["resource_refs"] if kind == RETRACT else payload.get("supersedes", [])
            if kind == RETRACT:
                self._check_withdrawal(db, targets)
            else:
                self._confirm(db, encounter, payload["resource_refs"], targets)
            for ref in targets:
                known = self._known(db, ref)
                if not known or known[1]:
                    raise Refused("unpublished_target")
            for ref in targets:
                db.execute("UPDATE published SET retired=1 WHERE scope=? AND ref=?",
                           (peer.scope, self._key(ref)))
            packet = peer.pack("notify", msg)
            db.execute("INSERT INTO sent VALUES(?,?,?)", (peer.scope, event, packet))
            peer.require(kind)
            return packet
