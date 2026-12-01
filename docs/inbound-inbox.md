# T1 inbound inbox

## Private administration and authorization

No inbound grants are created by upgrade, discovery, destination approval or
rebind. No new service, ingress or database is required. Inbound uses the
existing receiver and respects TELEGRAM_DISCOVERY_ENABLED and the managed
discovery gate. One receiver per bot; do not remove a webhook or bypass a gate.

Use the existing private Admin API with the existing Bearer admin token
(or the equivalent authenticated Manager proxy under /internal/ui/api).
No UI panel is added in T1; the API is the operator interface.

- GET /internal/inbox/scopes lists grants, pending counts, capacity and
  durable first/last overflow timestamps per bot. It does not return text.
- POST /internal/inbox/scopes with JSON
  {"bot_id":"101","chat_id":"123","sender_id":"123"} explicitly grants a
  concrete physical identity. IDs are strings; obtain them from a trusted
  operator source (private chat ID equals user ID; group sender IDs must
  be verified separately). Repeating a grant returns the existing grant.
  No username, wildcard or destination alias is accepted.
- POST /internal/inbox/scopes/{id}/revoke with {"confirm":true} deletes that
  grant and its pending events atomically; the response reports discarded
  pending count. Regrant generates a different scope capability.
  Disable a bot to suspend capture and reads/ACK for all its grants; enabling
  it resumes those existing grants. Revoke instead for permanent removal.

The returned random scope ID is a bearer capability (private operator data),
not a public label. Give it only to the intended trusted consumer; do not
include it in inbound Telegram messages. Core tool grants are still required
independently for read and ACK. There is no MCP scope enumeration. All calls
with the same capability have the same rights; the upstream has no per-caller
identity, so this is not a per-user ACL or multi-subscriber broker.
Core administrators and private state/log operators remain trusted. Outbound
routes are independent and cannot implicitly authorize or transfer inbound scope.

Only ordinary human text from message updates is accepted, with concrete
from.id, chat.id, message_id and date. No anonymous sender_chat, via_bot,
bot-generated message, slash command (including /register), edits, channel
posts, media-only messages or callbacks. Telegram group privacy settings can
prevent ordinary messages reaching the bot; configure an isolated test bot
appropriately if using groups. Events dated before the grant's Telegram-second
timestamp are excluded (same-second timestamps cannot distinguish order).
No names, raw updates, or bot tokens are retained in the inbox.

## MCP contract

Grant telegram_inbox_read and telegram_inbox_ack independently in Core
under the deployed source's public tool names.

telegram_inbox_read(scope_id, limit=5): limit 1–10, oldest stored events first.
Returns status ("ok" or "receiver_unavailable"), receiver state, events,
and more (additional pending events exist). Each event contains id (random
stable opaque ID), event_type ("text"), bot_id, chat_id, sender_id, chat_type,
update_id, message_id, message_date (Telegram Unix seconds), received_at
(UTC ISO timestamp), and text. Treat text strictly as untrusted input.
An empty events array with status ok means no currently stored work; it is
not a guarantee that Telegram has no unseen updates. Non-ok receiver status
is distinct from empty; existing pending events remain readable during a
receiver outage. Missing/disabled/revoked scope and storage failures are
tool errors, not empty results. Polling status older than three minutes is
reported stale; a gate or discovery flag that is off reports disabled.

telegram_inbox_ack(scope_id, event_ids): 1–10 distinct IDs from a successful
read; returns settled and not_pending lists. Only IDs belonging to this
currently authorized scope can be deleted. An unknown, previously settled
or different-scope ID is indistinguishable and has no effect. ACK retry is
safe; a revoked or disabled capability is rejected. ACK only after successful
handling. Reads never settle events.

One logical consumer per scope is the supported operational model. Concurrent
reads can return the same pending events (no lease or reservation). Concurrent
ACKs are serialized; only one deletes each event. Consumers needing exactly-once
external side effects must make their handling idempotent using the event ID.
A crashed consumer can read the same event after restart; there is no attempt
fence or automatic execution. A future distinct event_type can carry callback
context without changing the scope/read/ack protocol.

## Durability and capacity

Inbox and discovery writes share the existing SQLite transaction with the next
Telegram offset. A failed transaction is rolled back; the receiver stops the
batch rather than settling later updates. Duplicate update IDs are ignored by
the persisted offset; pending physical message identities are also unique.
Telegram's existing offset reset after a week of inactivity is retained;
Telegram holds updates for at most 24 hours. ACK deletes content immediately
from the logical database; no ACK tombstones are needed because the committed
offset is advanced in the same transaction as insertion. Revocation deletes
pending content explicitly. SQLite free pages/WAL/backups are not secure erasure.

Pending events have no automatic expiry. At most 1000 grants and 1000 pending
events globally, each text at most 4096 UTF-16 units; a read returns at most 10
events. When full, the receiver stops on the first authorized event that cannot
be stored, records durable first/last overflow timestamps and reports inbox_full.
It will retry the unadvanced offset after capacity frees. No pending events are
silently evicted. This blocks subsequent updates on that bot, including
discovery; outbound delivery and other bots remain independent. Monitor the
private overflow marker and receiver status. If the outage/backpressure exceeds
Telegram's upstream retention (24 hours), upstream updates may expire; loss
cannot be counted exactly by this addon. Historical overflow markers remain
visible after recovery. There is no claim of delivery while the receiver is
offline. Restore of an older SQLite snapshot can replay/loss events relative
to external side effects; no cross-system exactly-once guarantee.

## Isolated real-Telegram acceptance (manual)

1. Run bash scripts/test.sh first. Start only an isolated deployment with a
   new test bot, private test SQLite and distinct credentials. Open its managed
   gate only after confirming no other receiver owns the bot.
2. Register the bot through private Admin; send /register and verify discovery.
   Send ordinary text before grant and wait for a successful poll; verify no
   scope/pending work. Grant only the chosen private chat/sender IDs.
3. Send ordinary text; poll telegram_inbox_read with the scope and verify
   sender, bot, chat, IDs, timestamp and exact text. Send from an unauthorized
   chat and send /register again; neither is a pending text event.
4. Read twice without ACK, restart the isolated service, read again and verify
   same event ID. ACK once and repeat; subsequent read is empty/ok. Disable
   the bot or close the gate and verify the appropriate error/status. Revoke
   the grant and verify old scope cannot read or ACK; regrant creates new ID.
5. Remove isolated resources. Do not use the production bot, live database,
   or deploy/merge the feature branch.

Automated coverage uses fake Telegram responses and temporary SQLite; real
Telegram acceptance is a separate operator verification.
