# Personal number dashboard (Railway)

A separate, private Python web service. It does not modify ZapFast Plus's native application. The Rust companion links to WhatsApp using its pinned protocol library. No message content is retained, no messages are sent, and no public number lookup API is exposed.

## Intended use

This dashboard is for your own linked account and a single explicitly selected conversation. It detects international-format phone numbers in recent messages sent by you, including one number per line in multiline messages. Multiline detection normalizes and deduplicates locally and labels each candidate Detected (not checked); it does not make registration requests. For a contact you have permission to verify, send a standalone number to use the existing individual six-checks-per-hour flow. It does not scan history or other people's messages. Numbers already checked in the current session are deduplicated. Uncertain or failed checks stay Unknown, not Unregistered. The results are limited and kept only in memory for the session; there is no export or bulk registration lookup.

Unofficial linked clients may violate WhatsApp's terms and risk account suspension. You control which account is linked. Do not use the application to enumerate unrelated people or for marketing. Do not use a critical account.

## Railway
Use a new project and connect this repository's `railway-number-dashboard` branch (not `main`). Leave the service root directory at the repository root (`/` or blank). The root Dockerfile builds only this dashboard; it never builds the desktop application. Alternatively, set root directory to `/railway-dashboard` to use the equivalent Dockerfile in that folder. If Railway is compiling the desktop `zapfast` package or `libspa-sys`, verify the deployment branch and Dockerfile builder before redeploying. The Dockerfile starts both the web application and companion. Set `DASHBOARD_PASSWORD` to at least four characters. Four-character passwords are weak; use a randomly generated password, preferably longer, and do not expose the dashboard to untrusted public traffic. Set a single replica and attach a private persistent Railway volume at `/data` if you want to preserve linking across restarts. The volume contains sensitive WhatsApp device credentials: restrict project access and never share or export the volume. Use the generated HTTPS domain, not an unencrypted connection. Every five failed authentication attempts trigger a dashboard-wide login cooldown, initially one minute and increasing after repeated failures. This can temporarily block the owner as well as an attacker.

Open the website, sign in with username `admin` and your password, and scan the displayed QR via WhatsApp Linked devices. Your own WhatsApp Message yourself conversation is selected automatically after linking. New messages you send there will be considered. Paste one number per line to detect up to 30 unique candidates per selected session. Repeating a list does not duplicate entries or replace a checked status. To change to a different chat, send a message in that chat to make it available, then explicitly select it in the dashboard. An explicit Stop action is respected until you choose a chat again or start a new deployment session. Use Stop to stop processing. Unlink the companion from your phone to revoke its credentials. Delete the volume if you want to remove its stored session.

## Test locally
`python -m unittest discover -s tests` from this directory. The bridge has its own Rust manifest and tests. Docker builds both components. No live WhatsApp test is performed in CI; QR linking and registration behaviour require your own authorized account.

## Runtime reliability

The web process remains available if the WhatsApp bridge stops. Unexpected bridge exits are retried up to three times with a short increasing delay. An explicit unlink is not retried. If retries are exhausted, the dashboard stays online and reports Bridge stopped; use the authenticated Reconnect WhatsApp button for a bounded manual retry (at most once every five minutes). This preserves the stored session, does not retry explicit unlinking, and never sends messages. The Railway log includes the bridge exit code; inspect it if reconnecting fails.

For continuous service, check **Settings → Deploy → Serverless** in Railway and disable it if your plan permits; redeploy for the change to apply. Railway's sleep is separate from the bridge supervisor. The Free plan may require serverless sleep. Attach a private volume at /data to preserve your linked-device session across restarts. No artificial traffic is sent to bypass provider sleep.

Conversation selectors use available synced contact names, the linked account's name for self-chat, and group subjects. If a name has not synced, select the conversation and enter a custom name. Custom names are kept for the current deployment session only. A conversation ID remains the internal selection key; renaming does not change the filter.


## Local number file import

While linked and with an active conversation, use Upload numbers. TXT supports one international-format number (including +) per line. CSV supports a phone_number (or phone/number/mobile) column, or a one-column list. Uploads are limited to 64 KiB and 30 unique imported numbers in the selected session. Duplicates are normalized and merged; live individual check results take precedence over imported candidates. Import never triggers WhatsApp requests or creates messages. The consent checkbox confirms permission to store contacts, not independent verification of consent. Imported candidates remain Detected until an existing permitted individual check supplies a result. The Clear uploaded list button removes the local imported candidates, not WhatsApp messages. Imports are cleared on conversation change, Stop, unlink or container startup. No original file or raw message is retained.

The dashboard refreshes every four seconds while visible and idle, with a manual Refresh now link. Refresh pauses while editing a form or when the page is hidden. This changes display latency only; registration-check limits and upstream request behavior are unchanged.
