# Clinical-facts publisher

`open_chart.api.clinical_facts.Publisher` is a server-side adapter for the versioned openPractice billing boundary. The default capability reports false and reads return `no_billable_facts`. No patient intake object is a billable encounter.

The host supplies a trusted `open_chart.ehr_wire.Channel` per link. The initial wire version is 1.0. Version 2.0 requires an explicit matching pin at both endpoints. The source, when authorized, must return a `SignedEncounter` from a clinician-owned service for the exact requested scope and encounter. The publisher checks final documentation, signer, diagnosis confirmations and encounter references. The source owns confirmation of the clinician's authority and signature authenticity.

Use `billing_endpoint(publisher.respond)` for signed capability and facts requests. For a finalization or correction use `Publisher.notify` with the encounter identifier, exact resource pointers and a stable event UUID. Corrections include the prior versions in `old`. Use only `resource_refs` for withdrawals. Retrying a stored event preserves the original message ID and body. Changes to a patient link require a fresh entitlement decision. After revocation a distinct authorization for historical pointer retractions is required.

The QA harness lives at `deploy/practicelab/clinical_facts_qa.py` in the openPractice code candidate. Run it with both candidate packages installed. It uses a synthetic source and loopback transport. The HMAC authenticates each exchange and does not encrypt it. Do not expose the test listener, inject a real clinical source or install billing routes on a shared site as part of these tests.

The SQLite ledger is for isolated qualification. Shared use requires owner-approved schema alignment, private transport, credentials, an authorized encounter capability and transactional outbox integration with recovery and replay policy. No site hooks or Frappe API methods are registered by this module.

## Ledger and retry behavior

A link UUID has one canonical spelling. Each signed fact version binds to one content digest within its scope. A correction can name a successor before its signed read. The successor stays ineligible until the read confirms its content. A superseded pointer remains retractable if a correction never arrived. An unmatched in-flight withdrawal returns a reconciliation flag. If every pending read ends without a matching fact, the receiver records the unresolved pointer hash.

Reuse the source event UUID on retry. Each destination has its own persistent wire message ID. Read that ID from the authenticated notification when verifying the receipt. The publisher reconstructs the original body from the supplied event and stored delivery metadata, verifies its digest and signs it with the current authorized key. Retry with the original schema and pin. A changed payload, peer scope or version cannot take over an existing delivery.

Use fresh qualification ledgers. The adapters refuse the earlier prototype databases because their hashed identities cannot be safely reconstructed. Preserve any such ledger for reconciliation. No shared-site migration is included.

The repository includes a transitive dependency lock. Check it with `uv lock --check` and use `uv sync --locked` in an isolated development environment.
