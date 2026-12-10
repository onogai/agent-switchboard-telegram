# Chat inboxes

Enable Inbox on a private chat or group/supergroup alias in the private Manager panel. An inbox
has a stable ID for its lifetime, and belongs to the current binding. Turning
Inbox off deletes its pending items after explicit confirmation; enabling it
again creates a new inbox ID. Rebinding or deleting an alias deletes its inbox
and invalidates old choice messages. Disabling a bot or alias suspends capture
and read/ACK without deleting the inbox. Groups capture only button answers;
any human participant may provide the single accepted answer. Channels remain send-only.
Core permissions grant tool access across enabled inboxes; filters partition
work, not caller authority.

## Reading and acknowledgment

`telegram_inbox_read(chat_alias=None, limit=5, item_type=None, reference=None)`
returns pending `items`, oldest inserted first, with `more` indicating additional
matching items. All three filters are optional exact AND filters; no filters
means all enabled inboxes. An explicit unknown, disabled or inbox-disabled alias
is an error. Limit is 1–10. Use `item_type="text"` for ordinary text only; choice
answers use the sender's configured response type. Text has no reference.
Every item carries an ID, chat alias, Telegram identity, type and received time;
text items contain text, choice items contain choice metadata instead.

`telegram_inbox_ack(item_ids, chat_alias=None)` removes 1–10 distinct explicit
IDs from enabled inboxes (optionally one alias). Returns `acknowledged` and
`not_pending` lists. Retry is safe. ACK only after successful processing;
reading never removes items. Concurrent reads can return the same item: no lease,
reservation, replay or event stream. Consumers should be idempotent by item ID.

Receiver status is separate: stored items remain readable during receiver
outages when the bot and alias are enabled. Empty items with healthy status
means no matching stored work, not proof Telegram has no unseen updates.
Receiver states become stale after three minutes.

## Capture and lifecycle

Only ordinary human private text from the matching sender is captured; no
commands, edits, media-only messages, groups or channels. Text before inbox
creation is ignored (Telegram timestamps have second precision). Button
answers follow the choice-message contract.

At most 1000 inboxes and 1000 pending items globally, including detached
legacy inboxes; full capacity stops advancement before the next authorized
update. Offset and item commit together, with no silent eviction. Telegram
retention is finite; snapshots can replay or lose events relative to external
effects. No cross-system exactly-once guarantee.

Private Admin can inspect and explicitly delete detached historical inboxes
through `GET /internal/inboxes` and `POST /internal/inboxes/{inbox_id}/delete`
with `{"confirm":true}`. They never capture, read or authorize answers.
