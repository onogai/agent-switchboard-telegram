# T3 — Destination-based Inbound and Acceptance

## Goal

T1/T2 are merged. Production acceptance exposed a usability blocker: agents need manually provisioned scope IDs to read/ACK and numeric sender IDs to send interactive messages. Make the Telegram addon usable through destination names alone, consistently with existing outbound delivery.

## Requirements

- Use destination as the public address for inbox read, ACK and interactive send. Remove required scope_id and sender_ids from the public MCP contracts; do not expose scope credentials or require manual ID discovery. Keep exact event_type/context filters, text-only default reads, bounded batches and existing delivery semantics.
- Core tool permissions are the only agent authorization layer. An agent granted read or ACK may use that tool for any inbound-enabled destination. Do not introduce per-agent ACLs, additional tokens or changes to Core.
- Add an Inbound toggle to the existing Destinations UI, for private chats only. Enabling creates the authorization for the private chat's user (sender_id equals chat_id); disabling revokes it, with explicit confirmation and pending-event impact where applicable. Use existing management authorization. Expose inbound availability in list_destinations.
- For now groups and channels remain outbound-only: no public group inbox or interactive responses. Interactive send requires an inbound-enabled private destination and resolves the responder internally. Preserve ordinary outbound delivery to all supported destinations.
- Reuse T1/T2 storage, authorization checks, receiver, response ledger and transaction boundaries. Keep internal scope IDs as implementation details where useful. Preserve existing valid private-chat grants and pending events during migration. Resolve destination and its current physical binding consistently with authorization in capture/read/ACK/send; no implicit grant transfer or exposure of old pending events on rebind/delete/recreate. Fail closed for missing, disabled, unsupported or unauthorized targets. Document lifecycle and any migration/discard behavior.

## Acceptance

- Update MCP and operator documentation, including the intentional contract change; run the full suite and add focused regression tests for private enable/disable, existing grant migration, unsupported chat types, destination isolation, rebind/delete/recreate, callback authorization, ACK and legacy outbound behavior.
- Perform real end-to-end acceptance with the operator on the existing Telegram instance and bot after review and controlled update: enable inbound via UI, send text and interactive messages, read/filter/ACK using only destination names, verify repeated clicks, restart and revocation. Verify Core grants and normal outbound behavior. Do not deliberately inject storage/network failures into production; retain automated coverage. Report actual results and outstanding manual checks separately.

## Out of scope / backlog

Group inbound use cases and sender management; Contacts directory and trusted-contact selection; separate disabled/callbacks-only/full inbound levels; native reactions; Tasks pipeline, Job Proposals and Recipes. No new services or unrelated refactoring.

Implement the smallest coherent change on this branch. Commit and push; do not merge or deploy before review.
