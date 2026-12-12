# Clinical-facts publisher

`open_chart.api.clinical_facts.Publisher` is a server-side adapter for the versioned openPractice billing boundary. The default capability reports false and reads return `no_billable_facts`. No patient intake object is a billable encounter.

The host supplies a trusted `open_chart.ehr_wire.Channel` per link. The initial wire version is 1.0. Version 2.0 requires an explicit matching pin at both endpoints. The source, when authorized, must return a `SignedEncounter` from a clinician-owned service for the exact requested scope and encounter. The publisher checks final documentation, signer, diagnosis confirmations and encounter references. The source owns confirmation of the clinician's authority and signature authenticity.

Use `billing_endpoint(publisher.respond)` for signed capability and facts requests. For a finalization or correction use `Publisher.notify` with the encounter identifier, exact resource pointers and a stable event UUID. Corrections include the prior versions in `old`. Use only `resource_refs` for withdrawals. Retrying a stored event returns the original packet. Changes to a patient link require a fresh entitlement decision. After revocation a distinct authorization for historical pointer retractions is required.

The QA harness lives at `deploy/practicelab/clinical_facts_qa.py` in the openPractice code candidate. Run it with both candidate packages installed. It uses a synthetic source and loopback transport. The HMAC authenticates each exchange and does not encrypt it. Do not expose the test listener, inject a real clinical source or install billing routes on a shared site as part of these tests.

The SQLite ledger is for isolated qualification. Shared use requires owner-approved schema alignment, private transport, credentials, an authorized encounter capability and transactional outbox integration with recovery and replay policy. No site hooks or Frappe API methods are registered by this module.
