# Pumble setup

Pumble's documentation could not be reached while this was built, so the request format below is the common incoming-webhook convention, not a confirmed Pumble specification. Confirm it with the test button before going live.

## Create the webhooks

In Pumble, add an incoming webhook for each channel you want to use (#dispatch, #call-updates, #completed-calls, #missed-calls, #dispatch-admin, #dispatch-errors). Follow Pumble's own help article on incoming webhooks for the current steps. Each webhook gives you a URL; treat it like a password, since anyone with it can post to that channel.

Keep #dispatch-admin and #dispatch-errors private to admins. They receive payouts and company share.

## Add them to Ridgeline

**Settings → Pumble webhooks**: paste each URL into its channel's field and save. URLs must be `https://`. They are encrypted at rest and never displayed again; leave a field empty to keep the stored value, or tick "Remove stored webhook".

## Test

**Integration → Pumble test message**, pick the channel, **Send test**.

- "Pumble accepted the test message (HTTP 2xx)" and the message appears in the channel: done.
- HTTP 2xx but nothing appears, or HTTP 400: the payload field may differ. What is sent is
  `POST <webhook URL>` with `Content-Type: application/json` and body `{"text": "<message>"}`. If Pumble expects a different field name, change **Settings → Delivery → Pumble text field** and test again.
- HTTP 401/403/404: the URL is wrong or the webhook was deleted. Paste it again.

Messages are plain text, one fact per line, with no markdown, so they read the same however Pumble renders them.

## Delivery behaviour

- Each post is stored in an outbox before sending. Restarts do not lose or repeat posts.
- Network errors, timeouts, HTTP 408, 429 and 5xx are retried with exponential backoff (5 s doubling up to 15 min, plus jitter). A `Retry-After` header is honoured.
- Other 4xx responses are retried at most 3 times.
- After the maximum attempts (8 by default) a post is marked failed and #dispatch-errors gets a "Pumble delivery failed" post. Failed posts can be retried from **Notifications**.
- Posts are spaced 1 s apart by default (**Settings → Seconds between posts**).
- Text from Towbook is cleaned before posting: control characters are removed, `@channel`/`@here`/`@everyone`/`@all` are defused, and long fields are truncated.
