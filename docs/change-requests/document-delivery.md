# Outbound document delivery

Status: proposed, 2026-12-09.

## Context and goal

Telegram currently supports text/HTML and interactive messages, not documents. Switchboard needs to forward original files, initially school PDF attachments, without passing binary content to an LLM.

## Requirements

- Add an independently grantable `telegram_send_document` MCP tool accepting an existing `chat_alias`, a document object (`filename`, `mime_type`, `size_bytes`, `content_base64`), optional caption and `idempotency_key`. The document shape matches the [iPasen attachment change](https://github.com/onogai/agent-switchboard-ipasen/blob/main/docs/change-requests/message-attachments.md) and is source-independent.
- Strictly decode Base64, validate size and safe filename, and upload the original bytes using Telegram Bot API `sendDocument` with multipart/form-data. Enforce a bounded payload (proposed initial limit: 1 MiB original bytes, reconcile with actual MCP/Executor limits). No arbitrary URL fetching or caller-supplied local paths.
- Reuse destination binding, send lock, delivery records, idempotency and safe diagnostics. Fingerprint document bytes by digest together with delivery-relevant metadata, not by persisting the full Base64 in Telegram delivery state. Preserve accepted/failed/unknown semantics; never blindly resend an uncertain delivery.
- Preserve existing text/HTML and interactive contracts. No iPasen-specific behavior, new storage service, workflow engine or unrelated refactoring. Do not log binary content or tokens.

## Acceptance

1. A deterministic MCP/Executor caller can forward a real PDF to an authorized private chat; the downloaded Telegram document has the same bytes and filename as the original.
2. Accepted delivery returns the existing delivery result shape, including Telegram message IDs. Repeating the same idempotent request does not send a duplicate; conflicting payloads and unauthorized destinations are rejected.
3. Invalid Base64, oversized files and failed/uncertain Bot API responses are handled safely. Existing tests remain green; add focused multipart and idempotency tests.
4. Verify the agreed payload limit end to end and document existing Job artifact retention implications for private document data. Keep document bytes out of LLM inputs and diagnostic logs.

Implementation and production deployment are separate from this request.
