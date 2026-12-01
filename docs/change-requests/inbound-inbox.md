# T1 — Inbound Messages and Inbox

Status: proposed implementation request, 2026-12-01.
Base: main at c90af114ae80b6dcbaf51e098573ed37fe517b2e.

## Context and motivation

Switchboard is an agent-first platform. Telegram is currently an independent outbound delivery addon with chat discovery, approved destinations, encrypted bot credentials and its own SQLite state. We want it to become a generic two-way communication channel, without coupling it to Tasks or introducing new shared infrastructure.

The longer-term architecture is deliberately simple:

- T1 (this request): receive authorized text messages and expose a durable inbox through MCP.
- T2: send interactive messages with inline buttons, receive callbacks through the same receiver, and expose typed responses with their original context through the inbox.
- T3: validate the complete Telegram integration against real scenarios.
- Later, Tasks will support deterministic prefetch, skip empty runs without invoking an LLM, optional agent/deterministic execution and postprocessing. Scheduled readers will consume Telegram inbox events over MCP.
- Later still, Job Proposals will separate interpretation of untrusted user text from actual tool execution. An authorized approval will refer to a specific immutable proposal. Recipes will package working scenarios independently of the addons.

Representative use cases:
- Daily batch processing of shopping feedback to refine a Knowledge profile.
- Frequent deterministic processing of approve/reject responses.
- Frequent polling of free-text messages; launch a restricted interpreter only if work exists, then propose a Job for user approval.

These are context for design decisions, not additional T1 deliverables. Telegram must not interpret business intent, create Jobs, update profiles, or grant execution authority. It is a transport and durable inbox.

## Goal

An operator can opt in to receiving text from specific authorized Telegram users/chats, send a real message to a bot, retrieve it over MCP and explicitly acknowledge its successful handling. The addon should be independently useful before any Tasks changes.

## Existing implementation

Review the current repository and its contracts before designing the change. The existing ChatDiscovery receiver already owns getUpdates polling, discovery offsets and the managed deployment gate. It currently stores chat metadata rather than message bodies. Existing SQLite storage, bot/destination management, delivery and summary operations, tests and migration tooling are relevant foundations. Reuse existing mechanisms where they fit rather than building a parallel subsystem.

## Requirements

### Inbound reception and authorization

- Extend the existing receiver; maintain one polling owner per bot and preserve webhook/receiver-conflict behavior and managed deployment safeguards.
- Inbound message capture is opt-in and fail-closed. Upgrading an existing installation must not silently begin collecting messages. Authorize concrete sender and chat identities; approval of an outbound destination alone is not permission to ingest all messages from that chat.
- For T1 support ordinary text messages. Preserve existing discovery/registration behavior and do not treat registration commands, bot-generated messages, unsupported update types or unauthorized traffic as ordinary inbox requests.
- Retain enough trusted transport metadata to identify the authorized sender, chat/bot context, event and original message. Treat text as untrusted data, never as an instruction to the addon.
- Provide a practical, documented operator mechanism for managing inbound authorization, using existing private administration boundaries. Revoked permissions must prevent new capture and must not enable stale or unauthorized reads.

### Durable inbox and MCP contract

- Persist accepted events in the addon's SQLite state with stable identifiers and enough context for later processing. Telegram update settlement must not advance past an accepted event before durable storage. Handle retries, duplicates and restarts without losing accepted events or producing duplicates.
- Expose a small MCP interface for bounded batch reading and explicit acknowledgement, with a useful filter/scope mechanism. A read does not acknowledge successful handling. Pending events remain recoverable after consumer failure; repeated acknowledgement is safe and cannot accidentally settle unrelated events.
- Design the event envelope and read/ack contract so T2 can add callback responses with an opaque context/reference and a distinct event type without redesigning T1. Do not implement callbacks now.
- Keep consumption authorization, filtering and acknowledgement scope enforceable by code rather than trusting an agent's prompt. Document supported consumer semantics (including concurrency and redelivery). Do not introduce a general-purpose message broker or multi-subscriber architecture unless a real requirement makes it necessary.
- Bound storage and response sizes; define retention/cleanup and observable overflow/expiry behavior. Do not silently discard pending work. Avoid collecting or exposing unnecessary private data, bot secrets or raw updates.
- Distinguish an empty inbox from a receiver/storage error. A deterministic future prefetch must be able to tell whether there is work without an LLM.

## Constraints

- No Core, Tasks, Knowledge, Recipes or shared PostgreSQL changes; no Event Bus, new service/container, public webhook endpoint, or workflow engine.
- Keep current MCP names, schemas and behavior backward compatible for outbound send, summaries and destination listing. Preserve chat discovery, rebind semantics, encryption, migrations and deployment safety.
- Use existing administration/authentication boundaries and Core MCP tool grants. New read/ack capabilities must be independently grantable. Do not expose a new anonymous ingress or broaden existing permissions by default.
- Keep the change minimal, maintainable and consistent with repository conventions. Choose the simplest appropriate schema/API and implementation; avoid unrelated refactoring and speculative T2/T3 abstractions.
- No production deployment, live data migration, or changes to real bot configuration as part of implementation. Use an isolated test bot/state for live acceptance; never run two receivers for the same bot.

## Acceptance

1. An explicitly authorized user sends a text message to the test bot; the event is available through MCP with correct identity/context and content. Unauthorized/disabled input does not enter the inbox.
2. Bounded reads return useful events; empty reads are distinguishable from failure. The same unacknowledged event can be recovered after a failed consumer or restart. ACK settles only its authorized scope, is safe to repeat, and acknowledged events are not returned as pending.
3. Receiver crash/restart, duplicate Telegram updates and storage failure do not silently lose or duplicate accepted events. Cover the relevant boundary between inbox persistence and polling offsets.
4. Existing databases can be upgraded without losing credentials, destinations, offsets, summaries or delivery history; inbound capture remains off until explicitly enabled. Existing outbound, discovery, management and migration regressions pass.
5. Run the full repository test suite and add targeted automated tests for the new behavior, authorization, durability and failure paths. Provide a short real-Telegram acceptance procedure and report what actually ran, including any manual verification still required. No separate synthetic PoC is needed.

## Delivery

Implement on this branch. Document the MCP contract, operator configuration, lifecycle/retention, recovery behavior and any meaningful design decisions. Keep the change reviewable; report tests and remaining limitations. Do not merge or deploy.

The implementation agent owns the detailed design (names, schemas, persistence layout, batching protocol and internal structure) within these requirements. If a genuine architectural constraint prevents satisfying them, explain it rather than inventing infrastructure or silently weakening the contract.
