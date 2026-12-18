# Roadmap implementation record

This record tracks the work requested on 2 November 2026. The comparison in
`docs/comparison.md` was rewritten on 16 December 2026; its v0.3.1 issue evidence
is now an appendix there. “Implemented” here
requires a usable code path and meaningful synthetic regression coverage;
desktop/provider verification is recorded separately and is never inferred from
the presence of a tool.

Development uses synthetic messages and mocked services. No real mailbox writes
or deliveries are needed to build and test these changes.

| ID | State | Implementation and validation |
| --- | --- | --- |
| R01 | Implemented | `policy.py`; read-only/draft-only/full, allowlists and operation boundaries. Direct, CLI, stdio and HTTP rejection tests. |
| R02 | Implemented | Revisioned edit/discard, reviewed special-use handoff, UID-bound reconciliation and conflict-aware replacement. Synthetic MIME/IMAP tests; native sends remain Thunderbird-controlled. |
| R03 | Implemented | `mailbox.py`; explicit read/star/keywords/Gmail labels, bounded batches, capability checks and partial outcomes. Synthetic IMAP tests. |
| R04 | Implemented | Live move/copy/archive/trash/restore/delete and ordinary-folder rename/delete; previews, UIDVALIDITY/COPYUID, scoped expunge and restore receipts tested. |
| R05 | Implemented | Forward drafts with explicit recipients and attachment selection; no inferred Bcc or reply threading. MIME regression tests. |
| R06 | Implemented | BYO browser OAuth enrollment/reconnection with PKCE, state/loopback checks and redacted diagnostics. Mock consent lifecycle; live provider consent remains external verification. |
| R07 | Implemented | HTML/plain alternatives, explicit inline parts and account-bound identity/SMTP selection. Frozen MIME/envelope and revision tests. |
| R08 | Implemented | `pagination.py`; expiring stable snapshots, omission/filter/term diagnostics, up to ten live scopes with partial failures. Index-update and principal-isolation tests. |
| R09 | Implemented; desktop verification open | Native Windows launchers, APPDATA discovery and LOCALAPPDATA storage. Actual Windows CI install/stdio workflow passed; interactive Thunderbird/provider verification remains separate. |
| R10 | Implemented | Frozen 50-item/64-MiB plans, collision-free names, no-overwrite writes, checksums and resume/recovery. Synthetic export tests. |
| R11 | Implemented | Durable operation IDs/history, atomic claims, redaction, scoped pagination, cancellation and partial outcomes across delivery/mailbox/export/scheduled jobs. Journal and effect-boundary tests. |
| R12 | Implemented | Durable account/folder/UIDVALIDITY/UID events, baseline/backlog/dedup/resume, bounded poll/IDLE and explicit service runner. Mock protocol tests. |
| R13 | Implemented | Approved exact revision, SMTP/Gmail/Graph transport, due time/timezone, persistent claims, cancellation, policy revocation and no uncertain retry. Synthetic scheduler/delivery tests. |
| R14 | Implemented | Bounded SPF/DKIM/DMARC header evidence, provenance, unknown/conflicting results; no independent verification or trust verdict. Adversarial-header tests. |
| R15 | Implemented | Header-linked local follow-up candidates, selected folders, age/direction/response exclusions and uncertainty. Same-subject false-merge regression test. |
| R16 | Implemented | Native Gmail/Graph search/read/threads/labels/flags/draft/send, separate scoped credentials and immutable Graph IDs. Mock HTTPS contracts; live consent/delivery remains external verification. |
| R17 | Implemented | Authenticated stateless Streamable HTTP, explicit accounts/file roots, principal-owned persisted state, host/origin/body limits and loopback default. Real MCP ASGI boundary tests; no public deployment. |
| R18 | Implemented | Incremental Maildir adapter and identity-verified source reads. Seven adapter regressions plus existing index/message tests pass; existing IDs/reference format retained. |
| R19 | Implemented | Opt-in bounded local Tesseract/Poppler/Pillow OCR. Six default regressions and an opt-in actual-engine test pass; real synthetic PNG/scanned-PDF extraction succeeded. |
| R20 | Integration implemented; calendar reads, invitation replies and event creation native (0.6.0); desktop verification open | Pinned separate native addon/broker integration, isolated conflicting package environments and three client configurations. Seven helper tests plus actual companion catalogue/stdio validation; native desktop operations not exercised. Native calendar work is described below. |

The final integrated CI suite passed **329 tests**, with two expected Linux-run skips:
the native Windows launcher execution and the separately exercised optional
real-OCR smoke. The 78-message/13-case keyword benchmark retained recall,
precision, MRR and top-1 accuracy of **1.0**, including its negative case. The
0.4.0 wheel/sdist build and fresh-venv plus `uv tool install` checks passed on
Linux/Python 3.11: six launchers, three client configurations, 56-tool protocol
discovery, synthetic search/read/reference/resource/attachments/drafts and
unchanged fixture profiles. Application networking was blocked and the keyring
disabled during those install checks. The final publication runs the
[integrated CI matrix](https://github.com/simonjamescarroll/thunderbirdmcp/actions/runs/41535462708),
which passed all five jobs at runtime/test commit `97e9748`.
The macOS release job uses the supported `macos-15-intel` image: GitHub's arm64
runner pool reported capacity failures before acquiring a runner. This changes
the execution architecture, not the required suite/benchmark/install checks;
the current release does not claim a completed Apple Silicon CI run.
That Intel job also exposed a real installation gap: newer ONNX Runtime wheels
omit Intel macOS. The package now selects the available 1.23.x runtime there
and declares Intel Python 3.10–3.13 support; other platforms retain their locked
runtime versions. The full required macOS checks run against this dependency set.
The native Windows
isolation check is [CI run 41531190251](https://github.com/simonjamescarroll/thunderbirdmcp/actions/runs/41531190251),
whose Windows install job passed; the final integrated release has its own CI.

All 20 implementation items now have usable paths. R09 and R20 retain the
separate desktop/provider validation work described below; this is not a claim
of universal provider compatibility. Actual OCR testing used an isolated
Tesseract 4.1.1/English engine and Poppler with synthetic PNG and image-only PDF
documents, not personal mail. The opt-in smoke can be repeated with installed
engines using `TB_RUN_OCR_SMOKE=1` and the OCR test module.

**R20 change in 0.6.0.** The owner chose to bring calendar reads,
mailed-invitation replies and single-event creation into this server, partly
reversing the original companion-only decision. Event edits and deletions,
tasks, contacts, filters and settings remained with the companion. Usage and
limits are in the [workflow guide](workflows.md#calendars-and-invitations).

**R20 change after 0.6.0 (unreleased).** Task reads (`list_tasks`) and CalDAV
event edits and deletions (`update_event`, `delete_event`) are native; task
changes, contacts, filters and settings remain with the companion. The task
layout was checked against comm-central's storage provider: `cal_todos` columns
and `getTodoFromRow`, the shared item flags (all-day when the entry or due date
is a date), and `CalTodo.isCompleted`. PERCENT-COMPLETE is not a promoted
property, so it lives in `cal_properties`; `#prepareTodo` fills `todo_complete`
from a misspelt `PERCENT-COMPLETED` property, so that column is read only as a
fallback. Item location was checked against `CalDavCalendar`: cached calendars
store `etag\x1Apath\x1AisInbox` per item in `cal_metadata`, updated only at
sync, and Thunderbird itself modifies and deletes with `If-Match` on that ETag.
We use the cached path but take the ETag from a fresh GET. SOGo's source
returns 412 for a mismatched `If-Match` on PUT but does not evaluate it on
DELETE. Tests use synthetic stores and the loopback fake CalDAV server only; no
edit or deletion has touched a real server.

Storage semantics for the read tools (item flags, offline-deletion journal,
floating times, exception rows, recurrence-ID and EXDATE matching, rule limits)
were checked against comm-central's storage provider, `CalRecurrenceInfo` and
`CalRecurrenceRule` source; the real store schema was inspected for structure
only. Embedded VTIMEZONEs are evaluated by a bounded transition table instead of
dateutil's `tzical`, whose per-lookup cost let a hostile zone stall the server.
All 597 libical tzdata-derived VTIMEZONEs are accepted and match zoneinfo over
2020-2027, gaps and overlaps included, except America/Havana, where that file
and tzdata 2026e disagree about the November 2026 transition. SOGo's scheduling
behaviour was established from its source, not from a live server: it mails
invitations on PUT only when `SOGoAppointmentSendEMailNotifications` is enabled,
checks `SCHEDULE-AGENT` only on the ORGANIZER, never writes `SCHEDULE-STATUS`
and ignores `If-None-Match`.

Two independent reviews and one re-check were run; their confirmed findings were
fixed with regression tests. The last fix pass was checked with the suite and
the reviewers' probe scripts, not re-reviewed. The full suite passes **402
tests** with the two expected skips, on synthetic stores, mail and a loopback
fake CalDAV server, including stdio protocol tests. The only real-server
exercise is one event with one attendee written to a SOGo calendar on 17
November 2026: the PUT was accepted and delivery was reported as unknown;
whether the attendee was notified is unconfirmed. No invitation reply or
`invite_by_mail` draft has been sent, and no mail client has processed one.

Pending external verification is explicit: real mailbox-provider consent,
delivery/flags/folders/IDLE behavior and interactive Thunderbird addon operations
have not been exercised with the user's mail. Application approval/tenant
policies, installed OCR engines/languages and native addon installation remain
configuration requirements. Synthetic tests are not independent user reports.
