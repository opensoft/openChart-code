"""Admission requires the chart and practice to approve the same record."""

import base64
from unittest import TestCase

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from open_chart import ehr_admission as admission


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
