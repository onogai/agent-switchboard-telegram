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
  "choices": [
    {"id":"yes","label":"Approve","style":"success"},
    {"id":"no","label":"Reject","style":"danger"}
  ],
  "row_layout": [2],
  "idempotency_key": "proposal:42:prompt",
  "policy": "once",
  "expires_in_seconds": 3600
}
```

- Destination must be an existing enabled, inbound-enabled private chat.
  Groups and channels are outbound-only in T3.
- Text/optional parse_mode="HTML" follows existing formatting rules, but must
  fit one Telegram message. Choices default to one per row.
- Optional choice style: success (green), danger (red) or primary (blue).
  Omit style for the native client default. Appearance depends on Telegram
  client support. See the [Bot API InlineKeyboardButton](https://core.telegram.org/bots/api#inlinekeyboardbutton).
- Optional row_layout is a list of positive integer row sizes summing exactly
  to the number of choices. For example, [2,1] displays the first two choices
  side by side and the third below; order is unchanged. Omit for legacy layout.
  Styles and non-default layout participate in idempotency fingerprinting;
  explicitly specifying the legacy all-ones layout is equivalent to omission.
- Event type: 1–64 characters, lowercase letter first, then lowercase letters,
  digits, underscore, dot or hyphen. "text" is reserved for T1.
- Context: opaque string, 1–1024 characters; do not include secrets.
  Stable choice IDs: 1–64 ASCII letters/digits/underscore/hyphen, distinct.
  2–8 choices, each label nonblank and at most 64 UTF-16 units.
- The sole responder is derived internally from the destination's private
  chat ID. T3 removes the public sender_ids argument; existing valid T2 private
  request fingerprints and grant generations are preserved. A later grant or
  revoke/regrant cannot activate an old request.
- Policy once (default) and per_sender are retained; both accept at most one
  response for a private destination. Multiple responders are deferred until
  group inbound is designed. Later clicks cannot change the accepted choice.
- expires_in_seconds: 1–604800 (default 3600), measured from local request
  creation. Expiry is checked at processing time, not at click time (Telegram
  callbacks do not provide a click timestamp).
- Required idempotency_key: 1–180 characters, scoped to the current destination
  binding as for other delivery operations. An identical retry never resends,
  including after expiry; conflicting parameters fail. A different binding
  is a different delivery scope. Inbound disable/re-enable on the same
  binding does not reset the idempotency key or reactivate an old request;
  use a new key only for an intentionally new request.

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

Use telegram_inbox_read(destination, limit=5, event_type="approval",
context="proposal:42") to read that partition. Destination, event type and
context are independent optional exact filters combined with AND. Omitting
event_type now returns all event types; use event_type="text" for text only.
Omitting destination searches all active inbound destinations. Distinct event
types such as shopping.feedback and approval permit deterministic partitions
across destinations. This is partitioning, not an additional ACL; Core tool
permission allows access to any inbound-enabled destination. more counts
matching pending events only. Every event includes its destination slug.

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

telegram_inbox_ack settles explicit successfully processed event IDs,
regardless of type, across active inbound destinations when destination is
omitted. A specified destination restricts settlement to its current generation. Reads never acknowledge. There is no new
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
Failure to answer does not undo accepted work. After this ACK attempt, a
newly accepted response triggers best-effort editing of the original message.
The receiver uses 30-second long polling and immediately repolls after a
successful round. Sanitized timing logs separate lock wait, durable settlement,
Telegram ACK, edit (including fallback) and total processing time; see
[receiver diagnostics](../TECHNICAL.md#runtime-behavior).
A full inbox stops the batch
without advancing offset or answering that callback; retry is subject to
Telegram retention and request expiry. The user may see a spinner timeout.
Expiry during downtime/backpressure can prevent acceptance; it does not
remove previously accepted pending responses. T1 overflow markers remain
observable. There is no guaranteed delivery after Telegram retention expires.

At most 1000 outstanding request records globally, with one responder on new
private requests; the 1000-event T1 pending capacity is shared with text. Expired requests
and their response ledger are removed on polling or a new interactive send,
including failed/unknown requests. A closed gate may delay cleanup until
polling resumes or another interactive send. Pending events survive expiry and
request cleanup, retaining their own context and binding. Existing delivery
history/idempotency records are retained according to existing policy.

Turning Inbound off revokes the grant and deletes its pending events, invalidating
that generation for old requests. A disabled bot or ordinary disabled destination
suspends access without revocation. Rebinding/deleting revokes the attached
grant and discards pending events with confirmed impact; new bindings start
inbound-off. Requests for old bindings or detached group grants remain inert.
Buttons are not edited or removed on expiry/rebind; invalid clicks are rejected
server-side. See [inbound migration and lifecycle](inbound-inbox.md#migration-and-lifecycle).

## Interactive message completion UX

After the callback transaction commits, only a newly accepted response
produces a completion edit. The edit targets the validated original bot/chat
and message, with an empty inline keyboard. It appends:

    Response: Approve
    2026-12-01 17:30:00 UTC

The label is obtained from the stored choice, not from callback-supplied text.
The timestamp is the persisted received_at (acceptance time, UTC to seconds),
not an invented Telegram click time. Original text and formatting are preserved
using Telegram's rendered message text and UTF-16 entities, including HTML
formatting, with no parse_mode or HTML interpolation. The appended label is
literal text. Existing link preview options are retained when supplied.

The original message is never truncated: if text/entities are unavailable,
the combined text exceeds 4096 UTF-16 units, or the text edit fails, the addon
attempts keyboard removal alone with editMessageReplyMarkup. This preserves the
original content and the existing send length contract, including already sent
messages. If both attempts fail, the old buttons may remain visible, but are
inert: repeated clicks cannot create another decision. No retry queue, extra
message or schema migration is introduced. A process crash after durable
acceptance and before editing may likewise leave stale buttons. This UX is
best effort, not a transactional delivery guarantee. Editing failures log
only generic diagnostics, never message content or credentials, and cannot
undo the inbox event, ledger, offset or callback ACK. No editing is attempted
on unauthorized, expired, duplicate, failed or uncommitted responses.

## T3 acceptance

Follow the [operator-assisted existing-instance acceptance](inbound-inbox.md#t3-acceptance-on-the-existing-instance-operator-assisted).
After explicit approval, send the example above to the designated private
destination using its slug only. Click Approve and verify the original context,
choice, request ID and binding through the approval filter. Verify the colored
buttons share a row and disappear after the accepted response, with the
original content/formatting and choice label plus UTC acceptance timestamp
visible. Check text-only
reads and wrong context, repeat clicks before/after ACK and restart. Send a
shopping.feedback request to the same private destination and verify the
independent filter. Verify expiry and revoke/regrant reject old choices.
Do not perform destructive rebinds or fault injection on production.
Existing automated tests cover binding changes, concurrent/repeated clicks,
transaction rollback, uncertain delivery and migration. Live acceptance
remains outstanding until the operator performs the controlled update and checks.
