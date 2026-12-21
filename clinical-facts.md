# Clinical-facts publisher

`open_chart.api.clinical_facts.Publisher` is a server-side adapter for the versioned openPractice billing boundary. The default capability reports false and reads return `no_billable_facts`. No patient intake object is a billable encounter.

The host supplies a trusted `open_chart.ehr_wire.Channel` per link. The initial wire version is 1.0. Version 2.0 requires an explicit matching pin at both endpoints. The source, when authorized, must return a `SignedEncounter` from a clinician-owned service for the exact requested scope and encounter. The publisher checks final documentation, signer, diagnosis confirmations and encounter references. The source owns confirmation of the clinician's authority and signature authenticity.

Use `billing_endpoint(publisher.respond)` for signed capability and facts requests. For a finalization or correction use `Publisher.notify` with the encounter identifier, exact resource pointers and a stable event UUID. Corrections include the prior versions in `old`. Use only `resource_refs` for withdrawals. Retrying a stored event preserves the original message ID and body. Changes to a patient link require a fresh entitlement decision. After revocation a distinct authorization for historical pointer retractions is required.

The QA harness lives at `deploy/practicelab/clinical_facts_qa.py` in the openPractice code candidate. Run it with both candidate packages installed. It uses a synthetic source and loopback transport. The HMAC authenticates each exchange and does not encrypt it. Do not expose the test listener, inject a real clinical source or install billing routes on a shared site as part of these tests.

SQLite remains available for isolated adapter qualification. The following Frappe integration uses the site's transactional MariaDB connection and is disabled by default.

## Frappe site connection

This integration is opt-in. With no `ehr_exchange` settings the background tasks do nothing. The site adapters require Frappe with MariaDB, its password encryption service, requests and cryptography with Ed25519 support. Configure only one ordered pair per site. Run the site migration after adding the binding so the site creates its own `ehr_*` tables. No clinical tables are shared. Keep the integration accounts, signing authority and billing staff separate.

- Both sites need the same tenant, stable `chart` and `practice` issuer IDs, the two approval public keys in `approvers`, distinct per-pair `transport_key` and `link_key` values, and the independently pinned `patient_link_pin`. Supply credentials from protected server configuration. Never put signing keys on either app.
- Each site needs its own `role`, `local_site`, `peer_site`, private HTTPS `origin`, inbound `integration_user`, outbound `peer_token`, `operator_role`, `operators` mapping of users to opaque signers and `link_operators` list. Plain HTTP is limited to 127.0.0.1 between localhost test sites.
- The server's `links` map contains already verified UUIDs, `patient`, `subscriber`, unique `encounters` and current `billing_access`. Provisioning or matching patients is outside this connection. An ended link only permits historical withdrawals if explicitly authorized on each side. A paused link denies even these. Revocation and its receipt stay on patient-link 1.0.
- The chart clinician calls `open_chart.ehr_site.sign` by authenticated POST with the encounter, stable source event UUID and full confirmed billing snapshot. The server supplies the signer and time. Corrections advance the encounter version and identify superseded resources. `withdraw` accepts exact previously published pointers. A submitted intake alone never publishes a claim or a clinical fact.
- `open_practice.ehr_site.review` reads through the billing controller's source. `review_status` returns the review action for a prior revision. A connected site never falls back to mock data after a failed read. No integration notification issues or voids a claim.

## Delivery and handoff

The clinician update, source event identity, version history and encrypted outbound envelope commit together. The scheduled dispatcher leases work for 90 seconds. Transport retries preserve the body and message ID with exponential delays capped at one hour. A missing or null witness signature after leasing stops dispatch and schedules a retry with the original message ID, even if the receiver already replied. Each attempt requires both approvals. An empty or invalid signature blocks delivery even when the other signature is missing. After eight retryable failures, the row is held. A permitted local operator can redrive a retryable row under its original identity. Investigate blocked or uncertain receipts before closure. Never mint a replacement ID. A successful receipt removes the outbound body. Retain the comparison hashes, receipts, history and approval audit through the agreed retry, recovery and retention windows.

The `ehr_admission` module verifies two Ed25519 signatures over the canonical record with the `ehr-admission-v1` prefix and a NUL separator. Keep `current_record` on independently managed read-only storage outside the site backup. Use the same signed checkpoint on both peers. Local administrative installation is separate from the delivery API. The applications cannot sign or publish approvals.

1. Start with a reconciled legacy record and the exact pinned schemas. Any known prototype deliveries must be accounted for first. Never infer that an unobserved queue is empty.
2. Stage the matching frozen inventory on both peers. It includes at most 1,000 distinct unclosed 1.0 IDs with scope, sanitized digest and expiration. A mismatch, a pending read, an unresolved withdrawal or an incompatible identity blocks the transition. Reads and changes serialize on the local peer row. A site with a staged record that differs from the current external record refuses clinical traffic.
3. The external authority may publish a checkpoint only after independently verifying both installations. In the frozen state new work queues for 2.0 but cannot dispatch. A separately approved drain record enables that work and admits only eligible original 1.0 deliveries. Patient-link revocations and receipts use their own version and key.
4. Retirement requires a signed disposition for every member and matching local evidence. After recovery compare both peers with the authoritative checkpoint, reconcile any missing post-backup receipts, and verify matching outbox IDs before reopening traffic. A checkpoint digest alone cannot establish that a same-phase snapshot contains every later delivery.

## Recovery and review on an installed site

Both custodians stage the signed candidate with `ehr_admission.install(proof)`. The pending proof is separate from the current checkpoint. A staged site pauses clinical traffic until the external record matches. Once published, call install again on both sites to commit the checkpoint and verify the audit entries. A site operation observing publication can also complete this step.

If membership changes before publication, suspend external publication on both peers. With the previous witness still current, a local custodian calls `abort_stage(proof)` for the exact pending candidate on each staged site. Confirm the prior phase and the recorded abort, inventory both peers again and obtain fresh signatures on a new candidate. The aborted revision cannot be staged again. Never roll back a published checkpoint.

A receipt arriving after the deadline can confirm an earlier acceptance. After expiry there is no clinical replay or receipt lookup API. For a lost reply, custodians compare the exact scoped outbox ID, version and digest with the local receiver receipt. In the next jointly signed drain or retirement record, set the disposition to accepted and carry the receiptâ€™s original UTC timestamp verbatim in `recovered`, keyed by the original ID. Keep this mapping in later checkpoints. Both installations verify the evidence before publication. The sender only finalizes the reconciliation after publication. An unaccepted expired correction closes with a signed expired disposition. Its pending clinical history remains separate from the retired delivery.

A withdrawal can be accepted for transport while its clinical review is open. A billing operator investigates each unresolved event against the available evidence and documents the review. Run `open_practice.ehr_site.resolve_unseen(uid, event, target, evidence)` locally as that operator, passing the original link ID, wire event ID, exact pointer and the separate review record UUID. The operation requires the matching receipt. Commit and verify the retained pointer, operator hash, evidence UUID and resolution time. An identifiers-only exception cannot establish a clinical guard. The original withdrawal remains effective for facts with independent provenance. A pointer with billing evidence requires the billing workflow.

Use `withdraw` with `reason="entered_in_error"` only for a single current Condition or Procedure entered in error on an active link. All other withdrawals use `withdrawn`. Retain the same event and reason on retry. A partial withdrawal preserves the other signed facts. If it leaves a diagnosis rank gap, sign a corrected version with consecutive ranks before another billing read. A billing review checks the encounter, revision, accessible cases and evidence of portal transmission. Staff decide how to handle an affected submission.

Patient-link revocations retry independently. The first revocation stores its effective end in Unix seconds. If a pre-existing row has no recorded time, reconcile it against historical evidence before relying on that date.

## Isolated qualification

Run `deploy/practicelab/ehr_site_qa.py` from the practice code package only in a disposable QA bench. It requires the two freshly migrated and unbound localhost sites named in the script, an empty exchange ledger, normal Python execution without optimization, both packages importable, local MariaDB and Redis, a private temporary `/qa` directory and `QA_EHR_DISPOSABLE=1`. It checks both sites before creating the local tables. It provisions synthetic actors and keys, writes local test configuration, runs both HTTP sites and starts a separate sender process. Use a fresh bench for another run. Do not run this script on a shared site. It grants no real peer admission.


## Ledger and retry behavior

A link UUID has one canonical spelling. Each signed fact version binds to one content digest within its scope. A correction can name a successor before its signed read. The successor stays ineligible until the read confirms its content. A superseded pointer remains retractable if a correction never arrived. An unmatched in-flight withdrawal returns a reconciliation flag. If every pending read ends without a matching fact, the receiver records the unresolved pointer hash.

Reuse the source event UUID on retry. Each destination has its own persistent wire message ID. Read that ID from the authenticated notification when verifying the receipt. The publisher reconstructs the original body from the supplied event and stored delivery metadata, verifies its digest and signs it with the current authorized key. Retry with the original schema and pin. A changed payload, peer scope or version cannot take over an existing delivery.

Use fresh qualification ledgers. The adapters refuse the earlier prototype databases because their hashed identities cannot be safely reconstructed. Preserve any such ledger for reconciliation. No shared-site migration is included.

The repository includes a transitive dependency lock. Check it with `uv lock --check` and use `uv sync --locked` in an isolated development environment.
