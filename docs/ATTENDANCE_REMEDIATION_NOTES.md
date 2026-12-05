# Attendance automation forensic remediation notes

## WebApp authentication boundary

The current WebApp login uses a shared password and a freely entered display name. Neither proves an individual user's identity. The remediation therefore leaves viewing and dry-run previews available but denies real WebApp writes until trusted per-user authentication sets `st.session_state["authenticated_actor_id"]`.

A future authentication integration must set this value server-side from a verified identity-provider subject. It must not copy a freely entered name or trust a browser-provided role. That principal must map to an active RBAC user, with course permissions assigned explicitly. No identity provider or paid service has been added. Until this integration exists, WebApp upload, Paste Names, Zoom, Review resolution, revert, and absent-offer write actions remain read-only for real writes.

The shared writer also rejects every non-dry-run call without an actor and a course-level permission check. The interactive CLI supplies the local OS account returned by `getpass.getuser()`; configure that exact account under `attendance.rbac.local_users` with an appropriate role, and use `user_assignments` or database course grants for editor access. The example mapping is deliberately empty by default. The CLI identity does not override the WebApp's trusted-identity requirement.

## Attendance values source

`attendance.write.values_source` is `config`, not `sheet`. The current resolver returns `attendance.courses.<course>.allowed_values` from YAML; it does not read Google Sheets data-validation dropdowns. Review uses the resolved session's configured value list. This is a code/config verification only, not a claim that live Sheets dropdowns were inspected.

`Excused` is not introduced. The configured allowed values remain the source of truth, and unsupported values are rejected before a write.

## Student identity at the write boundary

A spreadsheet row number is not a permanent student identity. Before reconciliation or a retry, the writer re-reads the configured `name_col`, normalizes the expected and live names with the existing Arabic/English matching normalizer, and verifies that the expected normalized name occurs exactly once at that row. A missing column, changed row name, duplicate normalized name, or mismatched attendance old value is a conflict. No Student Code is assumed or added.

The configured resolver still uses its existing `name_col` default if a course omits the key; the writer does not invent a different column. Delayed writes now persist name-column and session metadata. Historical queued items without that metadata will not be retried automatically; they require review/re-creation with current session metadata.

## DLQ retry safety

New DLQ payloads persist the cumulative session number, session type, session/type/name columns, and original actor. Retry calls the resolver using the supported `course_key`, `session_num`, `session_type`, and config arguments, then compares the resolved sheet ID/tab and column metadata with the stored destination before writing. Incomplete or inconsistent legacy entries remain failed/pending with a diagnostic and are never sent to a guessed destination. The actor must still be authorized for the course at retry time.

## OCR and identity confidence

Handwriting/name-reading confidence remains separate from model-suggested identity confidence. The former drives OCR quality/review decisions; the latter remains only an identity suggestion for roster matching. Second-pass merge and review persistence keep both values separate. No OCR accuracy improvement is claimed: no verified OCR evaluation dataset was provided, so accuracy claims are not measurable from this task's evidence.

## Alias, variant, and OCR-correction learning

New alias votes, variant suggestions, and OCR corrections are linked to the originating human resolution using `upload_id:item_id`. Undo subtracts only those tracked contributions. Approved learned variants are removed from the learned YAML section when their tracked source count reaches zero. Existing legacy alias vote files retain their old JSON structure; new provenance is stored in sidecars. Legacy learned aliases/corrections without provenance are not guessed at or automatically removed by undo. Variant suggestions remain inactive until explicit human approval.

The configured `alias_min_confirmations: 1` is unchanged. At 1, one human confirmation can satisfy the alias fast-path threshold and may auto-accept that spelling later. Raising it to 2 would require a second independent confirmation and reduce single-vote risk, but would increase review volume and delay alias reuse. This is a business-behavior decision and is not changed in this patch.

## Two-phase write limitation

`attendance.write.two_phase` remains `false`. Existing attendance writes update Google Sheets and then SQLite; those are separate systems and do not share an atomic transaction. If the Sheets write succeeds and the SQLite commit fails, the operation is not an atomic transaction and must not be represented as one.

Safe future enablement requires a separately designed and tested idempotent prepare/commit protocol, durable operation IDs, explicit recovery for each partial-failure window, reviewed database migrations if required, production-like failure testing, and explicit approval. No migration has been applied or proposed as part of this remediation.

## Deployment prerequisites and risks

- Integrate trusted per-user authentication and set the server-side authenticated actor claim; otherwise all real WebApp writes remain blocked by design.
- Map trusted actors to active RBAC principals and explicitly configure course grants.
- Review old pending write/DLQ records. Missing actor/name-column/session metadata will be refused, not guessed.
- Run the full mocked test suite and the CI pipeline on the final branch head before deployment.
- Validate the configured `name_col` for every course against its actual Student Master source during an approved operational review. This repository task did not inspect or alter live Sheets.
- Keep `two_phase: false`; do not change alias confirmation threshold without a business decision.
