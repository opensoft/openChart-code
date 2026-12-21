"""Admission requires the chart and practice to approve the same record."""

import base64
import sqlite3
import sys
from contextlib import closing
from importlib.util import find_spec, module_from_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from open_chart import ehr_admission as admission
from open_chart.ehr_wire import FINAL


class ApprovalDiagnostics(TestCase):
    def setUp(self):
        keys = {role: Ed25519PrivateKey.generate() for role in ("chart", "practice")}
        self.cfg = dict(
            tenant="SYN-TENANT",
            chart="SYN-CHART",
            practice="SYN-PRACTICE",
            transport_key="00" * 32,
            approvers={
                role: base64.b64encode(
                    key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
                ).decode()
                for role, key in keys.items()
            },
        )
        record = dict(
            pair=admission.pair_id(self.cfg),
            contract=admission.CONTRACT,
            pins=admission.PINS,
            legacy_reconciled=True,
            sequence=1,
            phase="legacy",
            previous=None,
            closed={},
            entries={},
        )
        body = b"ehr-admission-v1\0" + admission.encode(record)
        self.proof = {"record": record}
        for role, key in keys.items():
            self.proof[role] = base64.b64encode(key.sign(body)).decode()

    def test_complete_approvals(self):
        self.assertEqual(admission.verify(self.cfg, self.proof), self.proof["record"])

    def test_omitted_approval(self):
        for role in ("chart", "practice"):
            with self.subTest(role=role):
                proof = self.proof.copy()
                del proof[role]
                with self.assertRaisesRegex(admission.Refused, "^approval_invalid$"):
                    admission.verify(self.cfg, proof)

    def test_null_or_empty_approval(self):
        for role in ("chart", "practice"):
            for value in (None, ""):
                with self.subTest(role=role, value=value):
                    proof = {**self.proof, role: value}
                    with self.assertRaisesRegex(admission.Refused, "^approval_invalid$"):
                        admission.verify(self.cfg, proof)

    def test_approval_from_other_role(self):
        proof = {**self.proof, "practice": self.proof["chart"]}
        with self.assertRaisesRegex(admission.Refused, "^approval_invalid$"):
            admission.verify(self.cfg, proof)

    def test_missing_approval_during_dispatch(self):
        for role in ("chart", "practice"):
            for omitted in (True, False):
                for after_send in (True, False):
                    with self.subTest(role=role, omitted=omitted, after_send=after_send):
                        proof = {**self.proof, role: None}
                        if omitted:
                            del proof[role]
                        self._dispatch(proof, after_send, "retry")

    def test_exhausted_retry_can_be_redriven_after_repair(self):
        self._dispatch({**self.proof, "chart": None}, False, "retry", attempts=7)

    def test_invalid_approval_stays_blocked(self):
        for bad in ("", self.proof["chart"], 1):
            for missing in (True, False):
                with self.subTest(value=type(bad).__name__, missing=missing):
                    proof = {**self.proof, "practice": bad}
                    if missing:
                        del proof["chart"]
                    self._dispatch(proof, False, "blocked")

    def _dispatch(self, broken, after_send, outcome, attempts=0):
        """Exercise the real lease, witness checks and status writes without a Frappe site."""
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            witness = Path(tmp) / "witness.json"
            cfg = {**self.cfg, "current_record": str(witness)}
            witness.write_bytes(admission.encode(self.proof))
            gate = admission.Gate(cfg, self.proof["record"])
            mid = "11111111-1111-4111-8111-111111111111"
            msg = dict(message_id=mid, message_type=FINAL, link_id="synthetic-link")
            peer = Mock(scope="synthetic-scope", version="1.0")
            peer.pack.side_effect = lambda _, message: message
            peer.unpack.return_value = {"action": "read_final_facts"}

            db.execute("""CREATE TABLE ehr_outbox(
                seq, pair, message_id, wire_version, binding, envelope,
                attempts, scope, status, lease, next_due, last_code, accepted)""")
            db.execute(
                "INSERT INTO ehr_outbox VALUES (1,?,?, '1.0',?, 'body',?,?,'ready',NULL,0,NULL,NULL)",
                (admission.pair_id(cfg), mid, admission.binding(peer, msg), attempts, peer.scope),
            )
            db.create_function("IF", 3, lambda condition, yes, no: yes if condition else no)
            storage = Mock()

            def sql(statement, values):
                # SQLite has no FOR UPDATE. Each subtest has a private, single-writer database.
                query = statement.replace(" FOR UPDATE", "").replace("%s", "?")
                storage._cursor = db.execute(query, values)
                return storage._cursor.fetchall()

            storage.sql.side_effect = sql
            storage.commit.side_effect = db.commit
            frappe = Mock(conf={"ehr_exchange": cfg}, db=storage)
            frappe.whitelist.return_value = lambda fn: fn
            modules = {"frappe": frappe, "frappe.utils.password": Mock()}
            spec = find_spec("open_chart.ehr_site")
            site = module_from_spec(spec)
            with patch.dict(sys.modules, modules):
                spec.loader.exec_module(site)
            site.config = lambda role: cfg
            site.require = lambda config: None
            site.locked = lambda config: gate
            site.decrypt = lambda body: admission.encode(msg)
            site.channel = Mock(return_value=peer)
            sent = []

            def exchange(config, link, version, packet):
                sent.append(packet["message_id"])
                if after_send and len(sent) == 1:
                    witness.write_bytes(admission.encode(broken))
                return b"receipt"

            site.exchange = exchange
            # Change the signed witness only after the valid lease has committed.
            job = site._lease(cfg)
            if not after_send:
                witness.write_bytes(admission.encode(broken))
            with patch.object(site, "_lease", return_value=job):
                self.assertEqual(site.dispatch(limit=1), 0)
            row = "SELECT status, last_code, envelope, message_id FROM ehr_outbox"
            held = outcome == "blocked" or attempts == 7
            self.assertEqual(db.execute(row).fetchone(), ("held" if held else "ready", outcome, "body", mid))
            self.assertEqual(sent, [mid] if after_send else [])

            witness.write_bytes(admission.encode(self.proof))
            if outcome == "blocked":
                with self.assertRaisesRegex(admission.Refused, "^redrive_refused$"):
                    site.redrive(mid)
                self.assertEqual(site.dispatch(limit=1), 0)
                self.assertEqual(sent, [])
                return
            if held:
                site.redrive(mid)
            else:
                db.execute("UPDATE ehr_outbox SET next_due=0")
            self.assertEqual(site.dispatch(limit=1), 1)
            self.assertEqual(sent, [mid, mid] if after_send else [mid])
            self.assertEqual(db.execute(row).fetchone(), ("accepted", "accepted", None, mid))
