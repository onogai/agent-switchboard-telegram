# Inbox webhooks

A webhook is a signal that matching work exists, not delivery of an inbox item.
The consumer reads and acknowledges actual items through MCP.

- `telegram_inbox_add_webhook(chat_alias, webhook_url, item_type=None, repeat_interval_seconds=60)`
  registers against the current enabled private inbox. Omit item_type to match
  all items. The same inbox/type/URL returns the existing webhook ID and updates
  its interval. Interval 5–86400 seconds; maximum 100 webhooks globally.
- `telegram_inbox_list_webhooks(chat_alias=None)` lists configuration, active
  and pending flags, and last attempted HTTP status (in memory since startup).
  URLs may contain private trigger tokens; grant this tool only to trusted callers.
- `telegram_inbox_remove_webhook(webhook_id)` removes configuration only.

A separate loop checks SQLite approximately once a second. If matching items
exist, it sends a POST with an empty body, no item IDs, alias, data, or
instructions. It repeats after the configured interval while items remain.
No retry queue or receipt: HTTP success does not acknowledge items. HTTP
failure uses the same interval. No redirects, environment proxies or response
body processing; HTTP(S), private service addresses are allowed. Each attempt
uses a fresh HTTP client, so cookies and connections are not shared. HTTP client
INFO URL logging is disabled because trigger URLs can contain tokens. The receiver
gate also stops the notifier. Temporary bot/alias disable suspends notifications;
re-enable resumes. Inbox deletion, rebind or alias deletion removes its webhooks
through the inbox foreign key. An already in-flight request can finish after
disable/removal/ACK. Restart repeats pending signals, not previous successful
notifications. A brief empty interval between checks may not be observed; next
signal can be delayed by the repeat interval. A slow HTTP round may also delay
a check (bounded by 10 seconds); it never blocks the Telegram receiver.

The registration tool is trusted configuration: registering an arbitrary
URL can make the add-on issue HTTP POST requests to internal services. No
external webhook payload or response body is exposed. Empty triggers are
intended for cheap collectors; revisit authorization and abuse limits before
using them for arbitrary side-effecting Tasks.
