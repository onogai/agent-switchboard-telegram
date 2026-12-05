# Telegram vocabulary and single-answer model

This change follows the legacy feature removal in PR #22. It intentionally
renames contracts by actual behavior; no webhook implementation is included.

## Migration

Existing SQLite is upgraded using its historical migrations if necessary,
then tables and columns are renamed in a transaction. Preserve bot tokens,
alias bindings, send IDs, original idempotency fingerprints, update offsets,
inbox IDs, item IDs, choice tokens and answered markers. A choice message stores
the one private inbox ID instead of a responder map and policy; legacy requests
without a matching private responder stay inert. The old policy and responder
map are redundant for the supported model and removed; snapshot before rollout.
Old once/per_sender fingerprint encodings are both recognized for idempotent
retry. The historical send operation label interactive becomes choices; the
original request hashes stay unchanged. Historical summary tables are kept, with renamed alias columns, until
a separate state-aware retirement. Detached historical inboxes remain inert
and deletable only by explicit admin confirmation.

## Breaking contract and rollout

No production change is part of this PR. Before updating, snapshot the host/VM
and run the read-only SQLite preflight on the actual database. Stop the receiver
and preserve gate state: rename the existing database-directory
`discovery.enabled` to `receiver.enabled` **only if the old gate exists**.
Do not create a gate for a disabled instance. Update the managed add-on and
refresh/review the Core tool registry/grants. Do not deploy while old consumers
are active. Pause affected scheduled tasks, migrate definitions and validate
them against the refreshed contracts, then resume; verify no old queued or
running jobs use the old schema. Restore the VM/database snapshot and matching
old code/config together if rollback is required.

| Old | New |
| --- | --- |
| list_destinations / telegram_list_destinations | list_chat_aliases / telegram_list_chat_aliases |
| telegram_send_interactive | telegram_send_choices |
| destination | chat_alias |
| slug | alias |
| destinations | chat_aliases |
| inbound_enabled / inbound_pending | inbox_enabled / inbox_pending |
| event_type (choice send) | response_type |
| event_type (inbox read/item) | item_type |
| context | reference |
| event_ids / events | item_ids / items |
| delivery_id | send_id |
| request_id | choice_message_id |
| settled | acknowledged |
| policy | removed; one answer |

The add-on manifest ID remains unchanged as an installation identity, not a
domain concept. Receiver env variables now use TELEGRAM_RECEIVER_* names.
Manual callers must update as well. The production scheduled Tasks were
previously checked: ordinary sends and the inbox reader/ACK are active.

## Acceptance

- Fresh and historical DB initialization; migration and reopening preserve IDs
  and row order, encrypted credentials, offsets, existing callback answers,
  pending items, old send idempotency and binding isolation.
- Old grant generations remain inert after inbox deletion/recreation; answer
  can only be accepted once, including across restart and after ACK.
- Catalog and management UI expose the new vocabulary; no legacy MCP aliases.
- CI, isolated migration test and actual production copy preflight required.
