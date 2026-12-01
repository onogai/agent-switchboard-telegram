# T2 interactive messages and callbacks

## MCP contract

Grant telegram_send_interactive separately in Core. It is an outbound
capability, not an inbound grant or a read/ACK capability.

Example arguments:
```json
{
  "destination": "family",
  "text": "Approve proposal 42?",
  "event_type": "approval",
  "context": "proposal:42",
  "choices": [{"id":"yes","label":"Approve"},{"id":"no","label":"Reject"}],
  "sender_ids": ["123"],
  "idempotency_key": "proposal:42:prompt",
  "policy": "once",
  "expires_in_seconds": 3600
}
```

- Destination must be an existing enabled private chat, group or supergroup.
- Text/optional parse_mode="HTML" follows existing formatting rules, but must
  fit one Telegram message. Choices are displayed one per row.
- Event type: 1–64 characters, lowercase letter first, then lowercase letters,
  digits, underscore, dot or hyphen. "text" is reserved for T1.
- Context: opaque string, 1–1024 characters; do not include secrets.
  Stable choice IDs: 1–64 ASCII letters/digits/underscore/hyphen, distinct.
  2–8 choices, each label nonblank and at most 64 UTF-16 units.
- 1–20 distinct explicit numeric sender IDs (strings), each with an existing
  T1 grant matching the destination's bot/chat. The grant generation is
  snapshotted at send; neither later grants nor revoke/regrant can activate
  an old request for that sender.
- Policy once (default) accepts at most one response across all responders.
  per_sender accepts at most one per listed sender, not unlimited clicks or
  mutable votes. Both use first accepted response; later clicks cannot change it.
- expires_in_seconds: 1–604800 (default 3600), measured from local request
  creation. Expiry is checked at processing time, not at click time (Telegram
  callbacks do not provide a click timestamp).
- Required idempotency_key: 1–180 characters, scoped to the current destination
  binding as for other delivery operations. An identical retry never resends,
  including after expiry; conflicting parameters fail. A different binding
  is a different delivery scope.

The response uses the existing delivery envelope. delivery_id is also the
interactive request ID. accepted means Telegram confirmed one matching message
and the result is persisted; only such a request can produce responses.
Definite rejection yields failed; an uncertain send, malformed success or
interrupted attempt cannot activate a request. If local persistence fails
after sending, retry the SAME key to inspect the outcome, never blindly send
with a new key. Buttons on an unconfirmed message remain inert. A request
record and the in-progress delivery are created in the same transaction,
before contacting Telegram. The existing in-process delivery lock also
serializes callback settlement with send completion and rebind.

## Receiving responses

The existing gated polling receiver also subscribes to callback_query.
Callback data is a bounded opaque request/choice token, not a command, context,
sender identity or scope capability. Each choice has a random token; the
receiver resolves it against the saved request. It validates the actual
polling bot, original message/chat ID and chat type, confirmed delivery,
current enabled destination binding and bot, sender's current T1 grant
generation, expiry and response policy. Inline-mode, inaccessible, malformed,
unknown or otherwise invalid callbacks cannot generate a decision.

Use telegram_inbox_read(scope_id, limit=5, event_type="approval",
context="proposal:42") to read that partition. The context filter is optional
and exact. An unfiltered legacy call still returns only text. Distinct event
types such as shopping.feedback and approval permit independent deterministic
readers within a scope. This is partitioning, not an additional ACL; the
scope capability still authorizes all its partitions. more counts matching
pending events only.

Callback events carry the existing id, bot_id, chat_id, sender_id, chat_type,
update_id, message_id, message_date, event_type and received_at, plus:

- callback_id: Telegram callback query identity.
- request_id: original delivery ID.
- binding_id: original destination binding.
- context: original caller-supplied opaque reference.
- choice_id: original stable selected choice ID.

message_date is the original Telegram message's timestamp, not the click time.
There is no text field on callback events. Context and choice IDs are data,
not trusted authorization to execute a downstream action. Downstream readers
must verify the referenced immutable proposal or other business state.

The same scope-bound telegram_inbox_ack settles explicit successfully processed
event IDs, regardless of type. Reads never acknowledge. There is no new
subscriber model, lease, automatic task creation or workflow logic.

## Durability, lifecycle and cleanup

T1 migration is transactional: replace the old message uniqueness constraint
with a text-only unique index and a bot/callback-ID index. Preserve original
inbox fields, IDs, row order, grants and offsets. Callback response policy
is recorded separately from pending inbox content. Response ledger insertion,
inbox insertion and offset advancement commit in one transaction. ACK deletes
pending content, not the response ledger; duplicate/repeated clicks cannot
reopen a decision after ACK. On rollback, offset and ledger remain unchanged.

Telegram answerCallbackQuery is best effort after durable settlement; it
closes the button spinner and reports recorded or unavailable/already recorded.
Failure to answer does not undo accepted work. A full inbox stops the batch
without advancing offset or answering that callback; retry is subject to
Telegram retention and request expiry. The user may see a spinner timeout.
Expiry during downtime/backpressure can prevent acceptance; it does not
remove previously accepted pending responses. T1 overflow markers remain
observable. There is no guaranteed delivery after Telegram retention expires.

At most 1000 outstanding request records globally, with at most 20 responders
each; the 1000-event T1 pending capacity is shared with text. Expired requests
and their response ledger are removed on polling or a new interactive send,
including failed/unknown requests. A closed gate may delay cleanup until
polling resumes or another interactive send. Pending events survive expiry and
request cleanup, retaining their own context and binding. Existing delivery
history/idempotency records are retained according to existing policy.

Revoking a scope deletes its pending events per T1 and invalidates that grant
generation for all old requests. A disabled bot suspends polling/access per T1;
a disabled destination blocks new responses while disabled. Rebinding/deleting
a destination permanently invalidates requests for its old binding. Responses
already accepted before rebind remain historical pending events in their
original scope, not transferred to a new binding. Buttons are not edited or
removed on expiry/rebind; invalid clicks are rejected server-side.

## Isolated real-Telegram acceptance (T3)

Run the full repository suite first. With a dedicated test bot and isolated
database, ensure no other receiver, enable the normal gate, register a private
chat or group destination, grant exact responder scope and grant the new send
tool plus read/ACK in Core. Send the example above, click Approve, and verify
the response through the approval filter. Check text-only reads, wrong context,
repeat click before/after ACK and restart, and unauthorized group member.
Send a shopping.feedback request with per_sender and two authorized group
members; verify one choice each with the same message ID and separate callback
IDs. Test expiry, revoke/regrant and rebind; old buttons must not create new
decisions. Verify a pending response survives expiry and restart. Keep all
tests isolated; do not deploy to production. The automated tests use a fake
Telegram API and real temporary SQLite; real bot acceptance is still manual.
