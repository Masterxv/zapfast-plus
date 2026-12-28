# Personal number dashboard (Railway)

A separate, private Python web service. It does not modify ZapFast Plus's native application. The Rust companion links to WhatsApp using its pinned protocol library. No message content is retained, no messages are sent, and no public number lookup API is exposed.

## Intended use

This dashboard is for your own linked account and a single explicitly selected conversation. It considers numbers in recent messages sent by you, one international phone number per message. It does not scan history or other people's messages. Numbers already checked in the current session are deduplicated. Uncertain or failed checks stay Unknown, not Unregistered. The results are limited and kept only in memory for the session; there is no export or batch input.

Unofficial linked clients may violate WhatsApp's terms and risk account suspension. You control which account is linked. Do not use the application to enumerate unrelated people or for marketing. Do not use a critical account.

## Railway
Use a new project and connect this repository, with root directory `/railway-dashboard`. The Dockerfile starts both the web application and companion. Set `DASHBOARD_PASSWORD` to at least four characters. For a password shorter than 20 characters, you must also set `DASHBOARD_ACCESS_KEY` to a separate random URL-safe secret of at least 24 characters (for example, generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`). This is essential because the service protects linked-account information. Set a single replica and attach a private persistent Railway volume at `/data` if you want to preserve linking across restarts. The volume contains sensitive WhatsApp device credentials: restrict project access and never share or export the volume. Use the generated HTTPS domain, not an unencrypted connection. Five failed authentication attempts from the same connection address temporarily trigger a cooldown; users behind the same proxy can share that cooldown.

Open the website, sign in with the access key as username (or `admin` if using a long password without an access key) and your password, and scan the displayed QR via WhatsApp Linked devices. Send a message in the intended chat on your own phone to make that conversation available, then explicitly select it in the dashboard. New messages you send in the selected chat will be considered. Use Stop to stop processing. Unlink the companion from your phone to revoke its credentials. Delete the volume if you want to remove its stored session.

## Test locally
`python -m unittest discover -s tests` from this directory. The bridge has its own Rust manifest and tests. Docker builds both components. No live WhatsApp test is performed in CI; QR linking and registration behaviour require your own authorized account.
