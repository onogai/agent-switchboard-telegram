# T2 — Interactive Messages and Callbacks

Status: proposed change request, 2026-12-01. Implementation must wait for T1 review and acceptance.
Dependency: the accepted T1 Inbound Messages and Inbox implementation. This document is prepared independently on main; synchronize the branch with the accepted T1 baseline before implementation and reconcile the contract with the actual T1 design.

## Context and goal

Switchboard is an agent-first platform. Telegram is an independent transport addon, not a workflow engine. T1 adds authorized inbound text and a durable MCP-readable inbox. T2 extends that foundation with interactive outbound messages and structured responses. T3 will validate the complete two-way integration.

The intended future architecture is scheduled Tasks reading the Telegram inbox over MCP, with deterministic prefetch, optional agent execution and acknowledgement after successful handling. Empty polls should not invoke an LLM. Job Proposals will separate interpretation of external requests from actual execution, with explicit user approval. Recipes will package these scenarios later.

Two representative cases drive this request:

- Shopping feedback: a deal is sent with buttons such as Interesting / Not interesting. Responses identify the deal and chosen option; a later scheduled agent can process them in batches and update a shopping profile.
- Approval: a request is sent with Approve / Reject buttons referring to an immutable proposal. A later deterministic reader can apply the authorized decision without an LLM.

Telegram must distinguish these contexts mechanically, not interpret their meaning. Neither profile updates nor Job Proposals are T2 deliverables.

## Requirements

### Interactive delivery

- Expose a small MCP contract for sending a message with inline buttons to an existing authorized destination. Preserve normal text/HTML delivery and existing destination management.
- For the initial scope, one interactive request fits in one Telegram message. Each request carries a caller-defined event type, opaque context/reference and a bounded set of choices with stable identifiers. The addon retains the association needed to interpret responses after a restart.
- Support authorized responders, expiry and response cardinality appropriate to feedback and one-time approval. Use existing inbound authorization and destination binding boundaries from T1; outbound access alone does not grant inbound authority.
- Treat button labels and caller context as data. Callback values must resolve to a known server-side request/choice, not execute arbitrary commands or accept caller-supplied business authority.
- Preserve the existing delivery outcome semantics, including uncertain outcomes. Do not blindly resend a possibly delivered request or leave an ambiguous request able to authorize an unrelated action.

### Callback reception and inbox

- Extend the same Telegram receiver used by T1; no second polling owner. Handle button callbacks and acknowledge them to Telegram appropriately.
- Validate the responder, request, choice, original message/chat/bot association, current authorization, binding, expiry and response policy before accepting a callback. Unknown, unauthorized, stale, tampered or already consumed single-use responses cannot create a new authorized decision.
- Persist accepted responses in the T1 inbox using its durability and acknowledgement model. Make the event type, original context/reference, selected option and relevant trusted transport identity available as structured data so a deterministic consumer can filter and process them.
- Preserve the distinction between Telegram callback acknowledgement and MCP acknowledgement of completed consumer work. Restarts, duplicate updates and concurrent/repeated clicks must not cause loss or duplicate acceptance of a single-use decision.
- Maintain bounded retention and cleanup of request/response state, with documented behavior for pending events, expired requests, revoked authorization and destination rebinds.

## Constraints

- Build on the reviewed T1 implementation, reusing its receiver, SQLite, inbox, authorization and read/ACK contracts. Keep text and callback events accessible through the same conceptual interface. Make only justified additive changes to T1.
- No Tasks, Core, Knowledge or Recipes implementation; no direct calls to those addons, Event Bus, new service/container, public webhook or shared PostgreSQL.
- No business-specific approval or shopping logic. A valid Telegram response records a user's choice; it does not itself authorize or execute a downstream Job.
- No separate UI for interactive scenarios, native emoji-reaction ingestion, free-text conversation state machine or general workflow DSL. Use existing management mechanisms where needed.
- Preserve existing outbound MCP contracts, summaries, discovery, T1 inbound behavior, authorization and deployment safeguards. New interactive capabilities must be independently grantable; no implicit permission expansion.
- Choose the simplest implementation that satisfies these use cases. Do not predefine speculative future abstractions or refactor unrelated code.

## Acceptance

1. Using an isolated real bot, an MCP caller sends an interactive message, an authorized user presses a button, and the structured response is read and acknowledged through the T1 inbox. The original reference and choice are correct.
2. Feedback and approval responses can be selected independently using the inbox contract. No LLM or business logic is required to classify them.
3. Unauthorized, unknown, expired, revoked, misbound and duplicate single-use callbacks cannot create another accepted decision. Restart, repeated updates, concurrent clicks and persistence failure preserve the documented semantics.
4. Delivery failures and uncertain outcomes, request expiry and inbox cleanup behave safely. Existing text inbox, outbound delivery, discovery, management and migration tests remain green.
5. Run the full repository test suite and add focused automated tests. Document a real-Telegram acceptance procedure, report actual results and identify any manual checks still pending. No separate synthetic PoC or production deployment.

## Delivery

After T1 approval and branch synchronization, implement on this branch. Document the MCP contract and operational behavior, including authorization, callback lifecycle and failure recovery. Commit a reviewable change and report design decisions, tests and limitations. Do not merge or deploy.

The implementation agent owns detailed API names, schemas, storage layout and internal algorithms. Resolve those against the accepted T1 implementation, not against assumptions made while this request was drafted. Escalate genuine architectural blockers rather than adding infrastructure or weakening the requirements.
