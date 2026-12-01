# T1 — Inbound Messages and Inbox: independent review

Reviewed implementation: `8a07064d9bff7eb7db2cd64efe6d107c0cdff2e1`.
Review date: 2026-12-01.
Verdict: **Changes requested — limited follow-up.** No architectural redesign requested.

## Assessment

The implementation is appropriately minimal: one existing receiver, additive SQLite storage, explicit opt-in sender/chat grants, transactional inbox persistence and polling offset advancement, scoped read/ACK, bounded capacity with observable backpressure, and compatibility with existing outbound delivery. The documented single-logical-consumer model and idempotent ACK are sufficient for T1. Do not add leases, a broker or speculative workflow infrastructure.

## Findings

### R1 — P2: clarify and test disabled-bot backlog semantics

References: `telegram_service/discovery.py:137–139`, `telegram_service/store.py:554–561`, `tests/test_inbound_inbox.py:107–126`.

A disabled bot is not polled. Telegram may retain updates sent during the disabled interval. After re-enabling the bot, existing grants still authorize capture of those queued messages. The current test invokes polling while the bot is disabled, which does not reproduce the normal receiver loop and retained backlog.

Define and document whether disabling means a temporary suspension (backlog may be captured after resumption) or exclusion of messages sent during that period. Ensure the implementation matches the documented policy and add a realistic regression test using the normal polling path. Prefer the simplest safe semantics; no new infrastructure.

### R2 — P2: future callback event identity

Reference: `telegram_service/store.py:87–95`, particularly `UNIQUE(bot_id,chat_id,message_id)`.

This constraint is correct for ordinary text but cannot directly represent multiple valid callback events associated with the same original interactive message. The future T2 feedback scenario may permit multiple responses; original message identity is not necessarily event identity.

Either make a minimal justified adjustment now, or explicitly document the compatible migration/extension to be made in T2. Do not implement callback storage or speculative abstractions in T1. Preserve text deduplication and existing durability guarantees.

### R3 — P2: future event-type filtering

References: `telegram_service/app.py:135–149`, `telegram_service/store.py:578–588`.

The current read interface filters by authorized scope, which is sufficient for T1 text. T2 will need independent deterministic readers for free text, shopping feedback and approvals, including when they share a sender/chat scope.

Either add a minimal backward-compatible filter if justified now, or explicitly defer it to T2 with a clear contract expectation. Do not implement future event types, readers or business logic now.

## Verification and acceptance

GitHub Actions run [46671986213](https://github.com/onogai/agent-switchboard-telegram/actions/runs/46671986213) for the reviewed SHA passed: 71 tests, production Compose validation, managed Compose validation. Verified actual CI logs; the reviewer did not independently rerun the suite. Real-Telegram acceptance remains outstanding and is intended for the shared T3 acceptance gate.

Resolve R1; resolve or explicitly document the T2 deferral of R2 and R3. Re-run the full automated test suite and report decisions and remaining limitations. Keep changes focused, commit to the feature branch, and do not merge or deploy.
