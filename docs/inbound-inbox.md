# Destination-based inbound inbox (T1–T3)

## Operator configuration

Inbound is opt-in for private destinations only. Existing outbound routes
do not automatically acquire a grant. Open the Telegram Destinations panel
in Manager and use **Enable inbound** on the private destination. The
verified private chat ID is also the sole allowed sender ID. The scope ID
remains an internal authorization generation, not an agent credential.
Groups, supergroups and channels remain outbound-only.

- list_destinations includes inbound_enabled for each enabled destination.
- Private GET /internal/destinations and /internal/destinations/{slug}/impact
  show inbound_enabled and inbound_pending.
- Private PUT /internal/destinations/{slug}/inbound with
  {"expected_binding_id":"<current binding>","enabled":true} creates the
  grant idempotently. To turn it off, use enabled=false and confirm=true.
  The UI displays the pending count before confirmation. Revocation discards
  all pending events for that binding, including arrivals between review and
  confirmation; the response reports the actual discarded_pending count.
  A stale binding is rejected. Enabling again creates a fresh generation.
- Private GET /internal/inbox/scopes still exposes migration diagnostics,
  pending counts, and durable first/last overflow timestamps per bot to
  authenticated operators. POST /internal/inbox/scopes is removed.
  Private POST /internal/inbox/scopes/{id}/revoke with {"confirm":true}
  remains available for explicit cleanup of detached legacy grants.

The private Admin API requires the existing bearer admin token; the
Manager proxy also enforces its browser session and CSRF. Core tool
permissions are the only agent authorization layer: an agent granted read,
ACK or interactive send can use that tool on any inbound-enabled private
destination. The addon has no per-agent ACL, secret or caller identity.
Keep the upstream private; grant the three tools independently in Core.
Filters partition work, not authority. Outbound permission alone cannot
enable inbound.

## Migration and lifecycle

The additive migration attaches each existing unambiguous private grant to
its matching current bot/chat destination binding when sender_id equals
chat_id. Existing valid scope IDs, text and callback events, event IDs,
requests, response ledgers, offsets and delivery history are preserved.
A grant is left detached if it has no matching private destination, the
physical route was retired at or after its grant timestamp (including the
same-second ambiguity), or its pending events have incompatible transport
identity or callback binding. Detached grants and their pending records
are retained for operator inspection/explicit discard, but cannot capture,
read, ACK or authorize interactive responses via MCP. A detached grant
matching a desired private identity must be explicitly revoked through
private Admin before enabling a new grant. Detached records still count
toward storage limits. Reopening the database does not repeat attachment.

Rebind/delete already require explicit binding confirmation. They revoke the
old attached grant and discard its pending events atomically; impact and
result report the counts. New or recreated destinations start with inbound
off even if they reuse the same slug or physical chat. No old callback can
be reactivated by enabling the new grant. Already processed decisions
remain in downstream systems; addon revocation is not a rollback of them.

Disabling a bot suspends polling, read/ACK and interactive send without
revoking grants. Re-enable may recover authorized retained backlog within
Telegram's 24-hour retention. An in-flight poll may settle without capture
after authorization changes. Disabling the destination (ordinary route
toggle) suspends capture/read/ACK/send while preserving its attached grant
and already pending events. Updates polled while that destination is disabled
are ignored. To permanently revoke, turn off Inbound. Re-enabling a route
or bot alone does not create a new grant.

Only ordinary human private-chat text from the matching sender is captured.
No anonymous sender_chat, via_bot, bot-generated message, slash command
(including /register), edits, channel posts, group messages or media-only
messages. Button callbacks follow the [interactive contract](interactive-messages.md).
Events dated before grant creation (Telegram seconds) are excluded; same-second
ordering is not distinguishable. No raw updates, names or bot tokens are
retained in the inbox.

## MCP contract (optional filters)

`telegram_inbox_read(destination=None, limit=5, event_type=None, context=None)`:
all three filters are independent and optional, combined with AND. Omitted
or null filters impose no restriction. Without filters, read all pending
events from active inbound-enabled private destinations. An explicitly
provided destination must be valid and active; unknown, disabled, unsupported
or inbound-disabled destinations remain tool errors. Event type and context
are exact matches (no wildcard or substring). Text events have no context.

**Intentional change:** omitting event_type now includes every event type,
including callback events. Text-only consumers must explicitly pass
event_type="text". Refresh Core's tool schemas and update existing callers
before rollout. The tool names and Core grants are unchanged.

Examples:
- `telegram_inbox_read()`: all active destinations and event types.
- `telegram_inbox_read(event_type="text")`: text across all active destinations.
- `telegram_inbox_read(context="proposal:42")`: all matching event types.
- `telegram_inbox_read(destination="family", event_type="approval", context="proposal:42")`:
  intersection of the three exact filters.

Limit remains 1–10 (default 5), globally oldest stored event first (SQLite
insertion order, not Telegram message timestamp or per-bot update ID).
Filters apply before LIMIT; more means additional matching pending events.
Every event now includes its destination slug, along with existing fields:
id, event_type, bot_id, chat_id, sender_id, chat_type, update_id,
message_id, message_date (Telegram Unix seconds), received_at (UTC ISO
timestamp) and text for text events. Treat text as untrusted data.
See the interactive contract for structured callback fields.

`telegram_inbox_ack(event_ids, destination=None)`: 1–10 distinct explicit IDs.
Returns settled and not_pending in request order within each list. Without
destination, IDs from any active inbound-enabled destination can be settled
in one transaction. With destination, settlement is restricted to that
destination's current generation; invalid explicit destinations remain
errors. Previously ACKed, unknown, inaccessible and out-of-filter IDs are
indistinguishable (not_pending). No wildcard or bulk acknowledgment without
IDs. Retrying ACK is safe. ACK only after successful handling. Reads never
settle.

Both operations resolve active grants against the current physical
destination binding and enabled bot in the same SQLite transaction as the
event query or deletion. Disabled routes/bots, revoked or detached grants,
and retired generations are never included in a global read or ACK. No
additional ACL is introduced: all active inbound destinations are in one
trusted administrative domain. The filter is a work partition, not a
permission boundary.

Read returns status ("ok" or "receiver_unavailable"), receiver, events and
more. For a specified destination, receiver retains its single-bot shape.
For a global read, receiver contains state and a bots map keyed by bot ID
for every active inbound destination's bot, including those with no matching
events. The aggregate is ok only when all relevant receivers are polling
and fresh; an unhealthy receiver gives receiver_unavailable with state
unavailable. The closed gate/discovery flag gives disabled. With no active
destinations and discovery enabled, state is no_active_destinations and
status is ok. Polling status older than three minutes is stale. The receiver uses
30-second long polling (45-second HTTP timeout) without a success-path sleep;
unsuccessful rounds and closed gates back off five seconds. See
[receiver cadence and diagnostics](../TECHNICAL.md#runtime-behavior). Storage
failures remain tool errors. Already stored events remain readable during
receiver outages when the destination and bot are enabled. Empty events
with status ok means no matching stored work, not proof Telegram has no
unseen updates.

Use one logical consumer or nonoverlapping event partitions where practical.
Overlapping/concurrent reads can return the same event; there is no lease,
reservation or automatic execution. Make external handling idempotent by
event ID.

## Durability and capacity

T1/T2 guarantees remain: inbox, response ledger (callbacks) and offset
commit together; failure rolls back and stops the batch. The persisted
offset suppresses replays; text message identity and callback identity have
separate uniqueness constraints. The response ledger prevents repeated
clicks even after ACK until expiry. The existing seven-day offset-reset
rule remains. ACK removes only the pending event. Revocation discards
pending content; SQLite free pages/WAL/backups are not secure erasure.

At most 1000 scopes and 1000 pending events globally, including detached
legacy data, with text at most 4096 UTF-16 units and callback context at
most 1024 characters. Full inbox stops before settling the next authorized
update, records durable overflow timestamps and reports inbox_full; no
silent pending eviction. Subsequent updates on that bot (including
discovery) are delayed until capacity is available; other bots and outbound
delivery remain independent. Backpressure/outages beyond Telegram's retention
can lose unseen updates. Restoring an older snapshot can replay or lose events
relative to external effects; no cross-system exactly-once guarantee.

## T3 acceptance on the existing instance (operator-assisted)

Pending until review and a separately approved controlled update. Do not
deploy or send live messages merely because automated CI passes.

1. Run bash scripts/test.sh; review the feature and confirm the exact commit.
   Before the controlled update, back up the existing database, image,
   configuration and matching credentials, run the read-only SQLite
   preflight on a copy, confirm one receiver and preserve the discovery gate.
   Follow the targeted existing-instance update and rollback procedure;
   never start a second receiver or recreate unrelated services.
2. Refresh Core tool schemas and inspect actual public tool grants. Use an
   explicitly approved test caller and private destination on the existing
   bot. Verify ordinary outbound send still works and group/channel routes
   remain outbound-only. Verify an ungranted caller cannot use read/ACK or
   interactive send. Do not grant an agent more tools than the test requires.
3. In Manager, enable Inbound for the test private destination (or verify
   its valid migrated grant). Send a unique harmless text from Telegram.
   Read with destination only; verify exact text/identity and stable event
   ID on reread. Verify an unauthorized chat is not captured. Check the
   [interactive acceptance](interactive-messages.md#t3-acceptance) and
   separate event-type/context partitions.
4. ACK only the designated test events; repeat ACK, confirm explicit text-only and
   filtered reads contain no remaining test events, and confirm another explicit
   destination cannot ACK these IDs. Verify global read and ACK on designated
   IDs across test destinations without settling unrelated production events. With operator approval restart only the Telegram service;
   verify a designated unACKed event remains stable, and ACK it afterward.
5. Review pending counts before turning Inbound off. With explicit operator
   approval confirm revocation only for the test destination, verify read,
   ACK and interactive send fail closed, and confirm old buttons cannot
   create decisions after re-enable. Restore the operator-approved original
   toggle/grants; do not discard unrelated production events. Do not inject
   network/storage faults or destructive rebinds on production; automated
   tests cover those cases.
6. Record actual commit/image, migration and live test outcomes separately
   from CI. If any check cannot safely be performed, mark it pending and
   preserve the backup/rollback path.

Automated tests use fake Telegram and disposable SQLite. Real acceptance
requires the operator and actual controlled update; it is not claimed here.
