"""Loopback-only clinical facts API for a single disposable QA bench.

No shared-site hooks. Only the QA Framework worker starts this process.
"""
import json
import os
import secrets
from pathlib import Path
from uuid import UUID, uuid4
from wsgiref.simple_server import make_server, WSGIRequestHandler

from open_chart.api.clinical_facts import Publisher, SignedEncounter
from open_chart.ehr_wire import Channel, PINS, billing_endpoint

FIXTURE = "completed-office-visit"
VERSION = "2.0"


def synthetic_visit(encounter):
    return {
        "result": "facts",
        "encounter": {"id": encounter, "version": 1, "status": "finished",
                      "period": {"start": "2026-11-20T10:00:00-07:00"}},
        "documentation_final": {"final": True, "signer_ref": "SYN-CLINICIAN",
                                "signed_at": "2026-11-20T11:00:00-07:00"},
        "conditions": [
            {"id": f"SYN-DX-{rank}", "version": 1, "rank": rank,
             "category": "encounter-diagnosis", "encounter_ref": encounter,
             "code": {"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": code}}
            for rank, code in enumerate(("E11.9", "I10"), 1)
        ]
    }


class ClinicalSandbox:
    """One lease per pod. The fixture source is independent of intake submissions."""

    def __init__(self, bench):
        self.bench = bench
        self.state = "empty"
        self.grant = None

    def create(self, run):
        self.state = "starting"
        site = self.bench.create(run)
        patient = site["patient"]
        peer = dict(tenant="SYN-" + run, chart="openchart-test", practice="openpractice-test",
                    chart_patient=patient, subscriber="SYN-SUBSCRIBER", link=str(uuid4()))
        encounter = "SYN-VISIT-" + UUID(run).hex[:12]
        path = site["private"] / "signed-visit.json"
        with path.open("x", encoding="utf8") as out:
            json.dump(dict(patient=patient, visit=synthetic_visit(encounter)), out)
        key = secrets.token_bytes(32)
        channel = Channel(**peer, key=key, authorize=lambda: "active" if self.state == "active" else "revoked",
                          version=VERSION, pin=PINS[VERSION])

        def source(scope, reference):
            if scope != channel.scope or reference != encounter:
                return None
            record = json.loads(path.read_text(encoding="utf8"))
            if record["patient"] != patient or record["visit"] != synthetic_visit(encounter):
                raise ValueError("invalid_synthetic_source")
            return SignedEncounter(record["visit"], frozenset({("SYN-DX-1", 1), ("SYN-DX-2", 1)}))

        publisher = Publisher(channel, site["private"] / "publisher.sqlite", clinician_source=source)
        self.billing = billing_endpoint(publisher.respond)
        self.grant = secrets.token_hex(32)
        self.state = "active"
        return dict(run=run, peer=peer, key=key.hex(), encounter=encounter,
                    releaseToken=self.grant, version=VERSION, pin=PINS[VERSION],
                    apps=site["apps"], database=site["version"])

    def __call__(self, env, respond):
        def send(status, result=None):
            respond(status, [("Cache-Control", "no-store"), ("Content-Type", "application/json")])
            return [json.dumps(result or {}).encode()]

        if env.get("REMOTE_ADDR") != "127.0.0.1" or env.get("REQUEST_METHOD") != "POST":
            return send("403 Forbidden")
        path = env["PATH_INFO"]
        if path == "/billing":
            if self.state != "active":
                # Consume the bounded request before closing the socket. Some
                # TCP stacks reset a connection that still has unread bytes.
                try:
                    size = int(env.get("CONTENT_LENGTH") or "0")
                except ValueError:
                    return send("400 Bad Request")
                if 0 < size <= 1_048_576:
                    env["wsgi.input"].read(size)
                return send("410 Gone")
            return self.billing(env, respond)
        try:
            length = int(env.get("CONTENT_LENGTH") or "0")
            if not 0 < length <= 512:
                raise ValueError
            body = json.loads(env["wsgi.input"].read(length))
            if path == "/create":
                if self.state != "empty":
                    return send("409 Conflict")
                run = body["run"]
                if (str(UUID(run)) != run or
                        body != {"run": run, "fixture": FIXTURE, "version": VERSION, "pin": PINS[VERSION]}):
                    raise ValueError
            elif path == "/release":
                if (self.state != "active" or set(body) != {"releaseToken"} or
                        not secrets.compare_digest(body["releaseToken"], self.grant)):
                    return send("403 Forbidden")
            else:
                return send("404 Not Found")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return send("400 Bad Request")
        try:
            if path == "/create":
                return send("201 Created", self.create(run))
            self.state = "closed"
            self.billing = self.grant = None
            return send("200 OK", self.bench.release())
        except Exception as exc:
            self.state = "failed"
            import traceback
            print("QA site operation failed", type(exc).__name__,
                  [(Path(t.filename).name, t.lineno) for t in traceback.extract_tb(exc.__traceback__)[-7:]], flush=True)
            return send("500 Internal Server Error")


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    from disposable_bench import DisposableBench
    os.umask(0o077)
    with make_server("127.0.0.1", 8500, ClinicalSandbox(DisposableBench()), handler_class=Quiet) as http:
        http.serve_forever()
