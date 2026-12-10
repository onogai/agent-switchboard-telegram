# Choice messages

`telegram_send_choices(chat_alias, text, response_type, reference, choices,
idempotency_key, expires_in_seconds=3600, parse_mode=None, row_layout=None)`
sends one message with a finite set of possible answers, not a workflow or
dialog system. It requires an enabled inbox on a private chat, group or supergroup alias.
Enable a group inbox only if its participants are trusted to answer.

Example:
```json
{"chat_alias":"family","text":"Approve proposal 42?","response_type":"approval",
 "reference":"proposal:42","choices":[{"id":"yes","label":"Approve","style":"success"},
 {"id":"no","label":"Reject","style":"danger"}],"row_layout":[2],
 "idempotency_key":"proposal:42:prompt","expires_in_seconds":3600}
```

- Text or Telegram HTML must fit one Telegram message (4096 UTF-16 units).
- 2–8 choices; stable distinct IDs (ASCII letters, digits, underscore or hyphen,
  1–64 chars) and nonblank labels (max 64 UTF-16 units).
- Optional styles: success, danger, primary. Optional row sizes sum to the
  choice count; default one per row.
- Response type is an application-defined inbox item classifier (1–64 chars,
  lowercase letter first, then lowercase letters, digits, underscore, dot or
  hyphen); text is reserved. Reference is a caller-defined opaque string
  (1–1024 chars). Neither is executable.
- At most one answer before expiry (1–604800 seconds from creation): the
  private chat's user, or the first human participant in an enabled group.
  No configurable response policy. Group text is not captured.
- Required idempotency key (1–180 chars) is scoped to the current binding.
  Retrying the identical request returns its recorded send; a different request
  with the same key fails. Expiry or disabling/re-enabling the inbox does not
  permit resending a prior key. Use a new key only for a new message.

Only a confirmed Telegram send can accept an answer. The send and choice
configuration commit together before the Telegram request. The receiver checks
the actual bot, chat, human sender, message, binding, inbox ID, choice token
and expiry. In a private chat the sender must also match the chat ID.
It stores the answer in the inbox and an answered-message marker in the same
transaction as the update offset. The marker prevents a second answer even
after the inbox item is ACKed. Expired choice metadata and markers can be
removed; pending inbox items remain.

The choice item contains `choice_message_id` (the original send ID),
`choice_id`, `callback_id`, `item_type` (the response type), `reference` and
the original message identity. Read by exact alias/type/reference with
`telegram_inbox_read`; ACK the returned item ID only after successful handling.
After durable acceptance, the receiver answers Telegram's callback and makes
a best-effort edit to append the answer and remove buttons, preserving text
entities. Edit failures never undo acceptance.

Existing callback tokens, message IDs and send fingerprints survive the
semantic migration. Historical private requests using either old policy
continue to accept at most one answer.
