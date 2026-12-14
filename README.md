# casa-plugin-google-calendar

Gives the agent (casa's resident assistant) access to the user's Google Calendar on their behalf via per-user OAuth 2.0: it reads the calendars, keeps the user's own entries, and sends, changes, cancels and answers meetings. Every tool goes through Google's hosted Calendar MCP server. Authorization runs through casa's authorization-callback facility: the user opens a link, grants access in the browser, and casa delivers the result back to the agent automatically — nothing is copied and pasted between browser and chat. The refresh token is persisted inside the plugin's data directory (`CLAUDE_PLUGIN_DATA`). No service account, no domain-wide delegation, no gcloud, no ADC.

## Prerequisites

- Google Cloud project with the **Google Calendar API** and the **Google Calendar MCP API** enabled; it can be the project that holds the Gmail and Drive plugins' OAuth clients (see Step 2)
- An OAuth 2.0 client of type **Web application** — not Desktop app (see below). The consent screen's **user type** depends on your account, and only one of the two is ever selectable: see Step 2.
- A casa deployment with `public_url` set to a public `https://` origin, and the plugin assigned to an agent that can reach it (Step 3)
- **Casa 0.397.0 or later.** An older Casa either refuses this plugin's manifest, lacks the sign-in link delivery, the two-choice erase at uninstall or the `read` profile described below, or does not record for every sign-in link when it was made. A sign-in whose link has no such time is not connected (see Troubleshooting).
- **An `amd64` Home Assistant host.** `server/vendor/` holds compiled modules for CPython 3.11 on linux x86_64 only, so on `aarch64` the plugin's server cannot start (see License).

### Why the OAuth client must be a Web application client

Casa's callback facility publishes a real, public `https://` redirect URI for this plugin and expects Google to redirect the user's browser straight to it. A **Desktop app** OAuth client only accepts loopback redirect URIs (`http://localhost:...`) or custom URI schemes — it cannot be configured with a public `https://` redirect URI at all, so it cannot work with this flow. The client **must** be created as **Web application** type.

## Setup

Setup spans two systems: the Google Cloud project (OAuth client) and the casa deployment (public URL, plugin install, consent, env vars). Both are required — skipping either leaves authorization stuck.

### 1. Enable two APIs

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and select the project that holds the OAuth client
2. Navigate to **APIs & Services → Library**
3. Search for "Google Calendar API" (`calendar-json.googleapis.com`) and click **Enable**
4. Search for "Google Calendar MCP API" (`calendarmcp.googleapis.com`) and click **Enable**. This is Google's hosted Calendar MCP server; without it every tool fails.

### 2. Create a Web application OAuth client

The OAuth client can live in the same Google Cloud project as the Gmail and Drive plugins' clients (one consent screen, one audience setting), each plugin with a client of its own. The plugin never asks Google to revoke a sign-in: a revocation reaches every client of the project, so it would sign the other plugins out too.

1. Navigate to **[console.cloud.google.com/auth/clients](https://console.cloud.google.com/auth/clients)** — this page replaced the old "APIs & Services → Credentials" location.
2. Click **Create client**.
3. Application type: **Web application** — name it e.g. `casa-google-calendar`. Do **not** choose Desktop app; see above for why.
4. Leave **Authorized JavaScript origins** empty — this is not a browser-side (implicit/PKCE-in-browser) flow, and this field rejects paths anyway, so it cannot hold a callback URL.
5. Leave **Authorized redirect URIs** empty for now — you'll come back and fill it in during Step 3, once casa has told you the exact value to use.
6. Tick **Use this client for an AI-powered agent**. Without it Google's Calendar MCP server answers every call with `401 invalid_token`.
7. Click **Create**, then note the **Client ID** and **Client Secret** shown in the dialog.

> If prompted to configure an OAuth consent screen first, fill in the app name and add the scopes listed below. **User type** (called **Audience** in the current *Google Auth Platform* console): **Internal** is offered *only* inside a Google Workspace organization, needs no Google verification, and is free of the expiry problem described below; a personal Google account cannot select it and must use **External**. Neither choice changes the client type — it must still be **Web application**.

**Scopes needed** (add exactly these on the consent screen — **Data Access** in the current console):
```scopes
https://www.googleapis.com/auth/calendar.calendarlist.readonly
https://www.googleapis.com/auth/calendar.events.freebusy
https://www.googleapis.com/auth/calendar.events.readonly
https://www.googleapis.com/auth/calendar.events
openid
https://www.googleapis.com/auth/userinfo.email
```
The first four are the Calendar permissions Google's Calendar MCP server needs; `openid` and the email scope let the plugin learn which Google account signed in, so it can refuse one that is not the configured account. Declaring the scopes on that page only makes the listing match what the plugin asks for at sign-in; it does not limit what an unverified app can request.

#### External apps: publish, or the connection expires every 7 days

This is the one setup decision that breaks the plugin *later* rather than immediately, so it is worth getting right now. It does not apply to **Internal** (Workspace) apps.

An **External** app whose publishing status is **Testing** is issued refresh tokens that expire after **7 days**. Google's wording: *"A Google Cloud Platform project with an OAuth consent screen configured for an external user type and a publishing status of "Testing" is issued a refresh token expiring in 7 days, unless the only OAuth scopes requested are a subset of name, email address, and user profile"* ([OAuth 2.0 docs](https://developers.google.com/identity/protocols/oauth2), *Refresh token expiration*). Calendar scopes are not in that subset, and adding your own address under **Test users** does not exempt you — the limit applies to test users, including the project owner. In practice the plugin would lose Calendar access roughly weekly, each time needing a fresh authorization through `setup_google_calendar`, which defeats the point of persisting a refresh token at all.

**So set the publishing status to "In production"** (**Google Auth Platform → Audience → Publish app**). That, and nothing else, is what removes the 7-day expiry. Publishing does **not** require passing Google verification first, and for a personal single-user install you should not attempt verification. Refresh tokens issued this way do not carry the Testing 7-day expiry.

**Personal Google accounts are untested.** The plugin was checked on a Google Workspace account only; whether a personal account signs in and behaves the same was not tried.

### 3. Configure the casa deployment

This is where most setup failures happen. You do most of it by asking the assistant in chat; it opens a configurator task that does the installing and reports back.

1. **Set casa's `public_url`** to a clean `https://` origin: scheme + host only — no path, no trailing slash, no IP literal, no userinfo (e.g. `https://<your-casa-public-url>`, not `https://<your-casa-public-url>/`, not `https://1.2.3.4`, not `https://user@<your-casa-public-url>`). Casa needs this to construct a real, reachable redirect URI for the plugin. That origin must also forward `/callback/` to Casa's external API port (`18065/tcp`), which is not published by default: see *Plugin authorization callbacks* in Casa's documentation.
2. **Ask the assistant to install the plugin,** for example: *"Install the Google Calendar plugin from bonzanni/casa-plugin-google-calendar for the assistant."* The configurator installs the latest release and gives the plugin its assigned role, which is what tells Casa where to deliver the callback result. Assign it with full access here; the `read` profile (see Tools) cannot run sign-in setup.
3. **Give the plugin `GOOGLE_CALENDAR_CLIENT_ID`, `GOOGLE_CALENDAR_CLIENT_SECRET` and `GOOGLE_CALENDAR_USER_EMAIL`.** `GOOGLE_CALENDAR_USER_EMAIL` is the user's Google account address (e.g. `operator@example.com`). The easy way: before Step 3.2, create a 1Password item in Casa's default vault with `google-calendar` in its title and fields labelled `client id`, `client secret` and `email`. The configurator finds it during the install and wires the three variables. It searches for titles containing `google-calendar` and for titles containing `google`, so when another item matches too (the Gmail plugin's, say), Casa may ask which item to use: answer with this one. It does not ask you for a secret's value in chat: anything it cannot find stays unwired and it tells you which, and you can then point it at the 1Password reference, or tell it you want a literal value set. Until all three resolve, Casa withholds the plugin, so no agent has its tools, and the setup run waits.
4. **Approve casa's callback-consent DM.** It arrives during the install and stays answerable for ten minutes; if you miss it, ask the assistant to send it again. Casa asks for explicit consent before it will spool authorization results for this plugin; until approved, the callback route stays closed.

   Approving also releases the setup run: the plugin declares `setup_google_calendar`, and casa runs it itself once the consent is approved and the three variables from Step 3.3 resolve, in whichever order those happen. Approving publishes casa's redirect URI as well, which is what makes Step 3.5 possible. Casa will post the sign-in link in your chat with the agent shortly after — **finish Step 3.5 before opening it**, or Google will answer `redirect_uri_mismatch`. The link stays valid for 30 minutes, which is ample.
5. **Register casa's authoritative redirect URI** — the *exact* string — in the OAuth client's **Authorized redirect URIs** (the field you left empty in Step 2). This step comes after consent because it has to: casa publishes a plugin's redirect URI only once its callback is *routed*, and an unapproved callback is never routed — before Step 3.4 the value does not exist to be read. Never construct it yourself from the plugin's name either: a scoped install has a different effective name than the plugin's base name, and Google matches the redirect URI byte-for-byte. Read it from one of these instead:
   - **Preferred:** ask the agent to connect Google Calendar and tell you the redirect URI (it calls `setup_google_calendar`) — the tool returns a `redirect_uri` field. Ask for it by name: the automatic run reports in one short line that may leave it out. The plugin reads that value straight out of casa's callback index, so it is the same value casa will actually use. Requires the three variables from Step 3.3 to be set and the plugin's server to be running; the sign-in link it hands to casa will report `redirect_uri_mismatch` until you finish this step, which is expected. Asking again while a link is out makes a fresh one, and the newest link is the one to open.
   - **From a shell inside Casa's container,** without a running server and without having to know the effective name:
     ```
     grep -o '"redirect_uri":[^,}]*' /data/callbacks/*/ready.json
     ```

#### What breaks if a step above is skipped

Casa closes an authorization-callback route for exactly five reasons. The plugin cannot distinguish between them and reports all five as the same generic error, so use this table to diagnose from context instead:

| Casa reason code | Which step was skipped | How it presents |
|---|---|---|
| `callback_base_url_invalid` | `public_url` (Step 3.1) missing or not a clean `https://` origin | The callback route never becomes usable; the redirect URI in `ready.json` is missing or unusable |
| `callback_no_target` | Plugin has no reachable assigned role (Step 3.2) | The callback stays dark and **no consent DM is ever sent** — indistinguishable from casa simply not having gotten to it yet; if you've waited and there's still no DM, check the plugin's role assignment |
| `callback_pending_ack` | Consent DM not approved (Step 3.4) | Authorization result cannot be delivered until you approve the DM |
| `callback_invalid` | Nothing you skipped: the plugin's `casa.callbacks` declaration could not be read | The route stays closed; update the plugin, and report it if the latest release shows this |
| `callback_spool_error` | Casa-side failure writing the spooled result | Transient; run `setup_google_calendar` again |

### 4. Run the authorization flow

1. **Wait for the link — you should not have to ask for it.** Once the consent DM in Step 3.4 is approved and the variables resolve, casa dispatches `setup_google_calendar` automatically, and casa posts the sign-in link in your chat with the agent without being asked — a "Sign in with Google" link naming its real destination, never inside a task topic. The agent never sees or writes the link itself. This is the normal path; the plugin declares the tool for exactly this purpose.
2. **Open the link in a real browser — do not tap it inside the chat client.** Tapping a link in a chat app usually opens it in that app's built-in (embedded) browser, and **Google refuses to run OAuth sign-in in an embedded browser**. When that happens Google shows a generic "Something went wrong" page *after* you sign in, never reaches the consent screen, and never redirects — so casa sees nothing at all and the flow just stops. Long-press the link and choose *Open in Chrome* / *Open in Safari* (or copy it into a browser). This is Google's policy and the plugin cannot see which browser is used, so it cannot detect or work around it — opening the link correctly is the only fix.
3. Sign in as the Google account being connected and grant access. The browser then shows "Response received" — nothing more happens there, and nothing needs to be copied back.
4. Casa delivers the result to the agent, which calls `google_calendar_auth_collect` and reports the outcome in chat. Success, denial, and a stale/replayed link all show the same neutral browser page, so **chat is the only place you learn whether it actually worked** — read what the agent reports, don't assume from the browser page alone.

**If no link arrives within about two minutes of completing Steps 3.3 and 3.4,** ask the assistant why the Google Calendar plugin is not working: it can read what the plugin is waiting for. Once the plugin's tools are available, ask the agent to connect Google Calendar and it will call `setup_google_calendar` itself — the manual fallback, and the route to use for any later re-authorization. Three causes account for nearly all missing links:

- **The plugin's MCP server is not running or not healthy** — most often a variable from Step 3.3 is still unwired, so casa is withholding the plugin. Check the plugin's health in casa and its server log.
- **The consent DM was never approved** (`callback_pending_ack`). An expired DM counts as declined until it is sent again.
- **The plugin has no reachable assigned role** (`callback_no_target`) — in which case no consent DM is ever sent either.

See the reason-code table in Step 3. Re-running `setup_google_calendar` will not leave you with two live sign-ins: if Google Calendar is already connected it reports the account and makes no link. That holds across sessions too: before it makes a link it takes the sign-in lock and reads the stored sign-in once more, so a sign-in another session completed in the meantime gets no link over it, and the answer is that sign-in's. While another session holds that lock (it is finishing a sign-in or an erase) setup waits up to 20 seconds, then answers `retry_later` and makes no link. Asking the agent to connect Google Calendar makes a fresh link whenever none is connected, so a lost link is replaced by asking again.

If `setup_google_calendar` returns a `redirect_uri` that doesn't match what's registered on the OAuth client, Google will show `redirect_uri_mismatch` instead of the consent screen — re-check Step 3.5 above; the value must match `ready.json` exactly, byte-for-byte.

### Rotating credentials

- **Changing `GOOGLE_CALENDAR_USER_EMAIL`** invalidates the stored credential by design: when it loads the stored credential, the plugin refuses to serve a calendar that doesn't match the configured email, so a stored token for the old address is treated as unusable. After changing this value, start a **new session** so the plugin's server reads it, then re-run the authorization flow (Step 4). A session started before the change keeps the old address and leaves the new address's sign-in alone: every Calendar tool and `setup_google_calendar` name the address the stored sign-in was made for (see Troubleshooting).
- **Rotating the OAuth client** (new Client ID/Secret) requires exactly one re-authorization — update `GOOGLE_CALENDAR_CLIENT_ID` / `GOOGLE_CALENDAR_CLIENT_SECRET` in casa's plugin env, start a **new session** so the plugin's server is spawned with the corrected values (it reads them once at startup; a full plugin restart also works), then run `setup_google_calendar` again. Rotating only the **secret** of the same client does not: a refresh token is tied to the client ID, so once the new secret is in place the existing connection resumes untouched. Between the rotation and the update the plugin reports a configuration problem rather than a revoked connection, and keeps the credential — see Troubleshooting. A session that started before a change of client ID leaves a sign-in made with the new client as it is: it neither refreshes nor deletes it, and every Calendar tool and `setup_google_calendar` say so.

### Updating an already-connected install

Updating the plugin on a working system does not disturb the connection, and does not need a re-authorization; the update to 0.2.0 is the one exception (below). The refresh token is kept in `CLAUDE_PLUGIN_DATA`, which is casa's persistent plugin-data directory for a role-assigned plugin — the update replaces the plugin artifact, and the credential is not in it. This plugin also declares a callback and **no triggers**, so an update re-mints no per-trigger secret that could reach the stored grant (a callback declaration carries no secret at all, and its consent ack survives an update that leaves `casa.callbacks` unchanged).

Casa runs `setup_google_calendar` after an update, and on an install whose stored grant carries all six scopes it answers `already_connected` with the connected account and makes no link, so that line is the confirmation. It can be run at any time, takes no arguments and changes nothing when there is nothing to change.

#### Updating to 0.3.1

0.3.1 takes a newer version of the shared sign-in library (0.3.0). Nothing on disk changes, so **an install connected with 0.3.0 stays connected, and no new sign-in is needed.** End every session that has the plugin loaded (a running session keeps the old version's code), update the plugin, and start a session: `setup_google_calendar`, which Casa runs after the update, answers `already_connected`.

What 0.3.1 does differently:

- **More writes whose answer from Google settles nothing answer `status` `unconfirmed`**: Google may have made the change, so read the entry before trying again. That is now also the answer when Google's reply only looks like a finished result (its error flag is not a true or false value, or an error member stands beside it), when a JSON-RPC error from Google that does not say the request was not run merely quotes the name of its request limit (as an internal error can, echoing what was written; an HTTP 429, and an error result whose text names it, are still the request limit), and when anything but a finished result follows Google's word that it may still be finishing the change. Such a write is no longer reported as refused, or as over Google's request limit, once it may have run. Before, some of these read as done and some as a refusal, and trying such a write again could make the change twice.
- **A write is sent to Google once.** Google's client library could send a confirmed write a second time on its own after a header-mismatch error, also one answered to the tool listing that checks the write's result; the change could then be made twice. That error no longer has the write sent again. A write is now posted again only to answer Google's confirmation question or to post back the state Google asked for; a token Google refused still starts the call over with a fresh one, as before, unless Google had said the write may be under way.
- **Redirects are not followed.** A redirect is Google's last answer to the call, and is judged as any other answer: for a write that nothing else settles, `unconfirmed`.

#### Updating to 0.3.0

0.3.0 takes a newer version of the shared sign-in library (0.2.0). The sign-in files are kept in the same format, so **an install connected with 0.2.0 stays connected, and no new sign-in is needed.** End every session that has the plugin loaded (a running session keeps the old version's code), update the plugin, and start a session: `setup_google_calendar`, which Casa runs after the update, answers `already_connected`.

What 0.3.0 does differently:

- **A write whose answer from Google settles nothing** (one that is neither a result nor says the request was not run, such as an internal error of Google's server) answers `status` `unconfirmed`: Google may have made the change, so read the entry before trying again. Before, it was reported as Google refusing the call, and trying such a write again could make the change twice. An answer saying Google did not run the request is still a refusal.
- **A write is judged by Google's last answer.** When Google's confirmation question came in a form the plugin could not read, the write was reported as `unconfirmed` whatever Google answered next. Now, once the question is answered, a token Google refuses is refreshed and the write sent once more, Google's request limit says so, a server that is unavailable or does not answer says that nothing confirms whether the change was made, and a refusal is a refusal.
- **A tool's error never shows the access token of the call.** Where Google quotes it, the agent reads `<Google access token>` in its place.
- **An error of the sign-in no longer carries the error it came from**, so a traceback in the server's log shows the plugin's sentence alone, not the answer of Google's token endpoint that a failed refresh can hold.

#### Updating to 0.2.0

0.2.0 takes its sign-in from a library it shares with the other Casa plugins for Google (`server/casa_google_signin/`), and keeps the sign-in files in that library's format. **It does not read the files an earlier version wrote, so the update needs one new sign-in.** In order:

1. Update Casa to 0.397.0 or later.
2. End every session that has the plugin loaded: a running session keeps the old version's code.
3. Update the plugin, and start a session. A sign-in file of an earlier version reads as no sign-in: the tools say Google Calendar is not authenticated, and `setup_google_calendar`, which Casa runs after the update, hands over a link.
4. Open the link and grant access (Step 4). The new sign-in replaces the old file. The old grant stays valid at Google and is held nowhere; nothing is revoked.

What 0.2.0 does differently:

- **Setup, before it makes a link,** takes the sign-in lock and decides once more from what is stored then. A sign-in another session completed in the meantime gets no link over it: the answer is `already_connected`. While another session holds the lock, setup answers `retry_later` after 20 seconds and makes no link. A sign-in erased while setup was asking Google about it is no longer answered with `already_connected`.
- **A refresh Google refuses for its scopes** (`invalid_scope`) is reported with Google's own answer, and `missing_permissions` names only the permissions the stored sign-in is recorded without. Before, all six were listed.
- **A link that replaces another session's sign-in** no longer carries a `replaces_account` key or its sentence. The answer names the other session's sign-in instead, in the words the tools use.
- **A sign-in made by a session with another address or OAuth client** is named by every Calendar tool and by setup: the address it was made for when that is the difference, otherwise the client ID setting. Before, a sign-in for another address read as "not authenticated".
- **A new consent given in another session** is taken over by a running session where it stands, without leaving service. While the sign-in lock is busy or Google cannot be reached, the session goes on serving with the grant it has, and takes the new one over at a later call.
- **A sign-in file that cannot be read for a moment** no longer stops a session that is in service, when the file is the stored sign-in. When it is the epoch file (the one an erase raises), that call fails and the next one is served, without a new sign-in.
- **A sign-in that is not connected** (the wrong account, a missing permission, one Google could not verify) says why and ends "Run setup_google_calendar to check the connection: it says whether another sign-in is needed." Before, the first two asked for another sign-in, also when an earlier one was still working.
- **"Google Calendar connected as …"** is relayed only while the sign-in it announces is the stored one: not after an erase, after another session replaced it, or after Google ended it.
- **A sign-in whose link Casa recorded no time for** is not connected, and the collect says so. Before, it was stored as the oldest sign-in there could be.
- **A stored sign-in the session cannot bring into service** (its Google client could not be built) is not kept in memory: the session is out of service, says so, and tries again at the next call.
- **Erasing a data directory that does not exist** is complete, reports "Google Calendar held no data here." and creates nothing.

### Uninstalling

When you uninstall the plugin, casa asks what to do with its data:

- **Keep data** — the plugin is removed and its data directory stays, sign-in files included; a reinstall uses them unless a full erase begun earlier has already put them out of use.
- **Erase data, keep sign-ins** — `erase_google_calendar_data` keeps the sign-in files and says so: "The Google Calendar sign-in files are kept; whatever else the plugin stored is deleted." They are kept as they were: a reinstall uses them unless a full erase begun earlier has already put them out of use.
- **Erase everything** — `erase_google_calendar` deletes the plugin's files, the stored sign-in included, and says "The stored Google Calendar sign-in is deleted." Reconnecting needs a new sign-in. Its report goes on: "Google Calendar's access at Google was not withdrawn: Casa held the only copy of the sign-in. To withdraw it, remove the app at https://myaccount.google.com/permissions (this signs out every Casa plugin that shares its Google Cloud project), or delete Google Calendar's OAuth client in the Google Cloud console (this ends Google Calendar's access only; a deleted client can be restored within 30 days)."

**The erase does not withdraw Google Calendar's access at Google.** Google's revocation works on the whole Google Cloud project, so in a project the Gmail, Calendar and Drive plugins share it would sign all three out. Casa holds the only copy of the sign-in, and the erase deletes it, so nothing in Casa can use the access afterwards. To withdraw it at Google as well, either remove the app at [myaccount.google.com/permissions](https://myaccount.google.com/permissions), which signs out every Casa plugin that shares the project, or delete this plugin's OAuth client in the Google Cloud console ([console.cloud.google.com/auth/clients](https://console.cloud.google.com/auth/clients)), which ends Google Calendar's access only. Google keeps a deleted client for 30 days, during which it can be restored; after that, a later install needs a new one (Step 2).

Casa removes the plugin only when the eraser reports the erasure complete. An incomplete report names what is in the way (a sign-in step running in another session, a file that could not be deleted), and the erase can be run again; if it stays incomplete, uninstall choosing **Keep data**. **Erase everything** stops every new Google Calendar call, in every session, but not one already in progress when it began. A sign-in link opened before **Erase everything** and finished after it connects nothing and gives the plugin no access, though the Google account may list the app until it is removed on the permissions page. Neither eraser touches your calendars at Google or Home Assistant backups taken earlier.

## Env vars

| Variable | Required | Description |
|---|---|---|
| `GOOGLE_CALENDAR_CLIENT_ID` | Yes | OAuth 2.0 client ID (Web application type) |
| `GOOGLE_CALENDAR_CLIENT_SECRET` | Yes | OAuth 2.0 client secret |
| `GOOGLE_CALENDAR_USER_EMAIL` | Yes | the user's Google account address |
| `CLAUDE_PLUGIN_DATA` | Provided by Casa | Plugin-writable data directory (the sign-in files) |

## Troubleshooting

Each entry quotes a message as the plugin words it.

**"A Google Calendar sign-in file could not be read just now, so this step stopped. Try again in a moment; if it stays that way, run erase_google_calendar."** (tool error)
→ A sign-in file is there but could not be read. That is not "not signed in", so the step that needed it stops instead of starting a new sign-in over it. Try again in a moment. If it stays that way, the full erase (Casa offers it at uninstall) deletes it with the rest.

**"Google could not verify that sign-in yet. Try again in a few minutes."** (from `google_calendar_auth_collect`)
→ You finished signing in, but Google could not confirm the new sign-in when the plugin checked it (a network or server failure). It is kept, and the next collect checks it again; nothing new is needed. The result's `status` is `retry_later`, and no second authorization should be started.

**"Google could not verify an earlier sign-in within five minutes, so it was dropped. Run setup_google_calendar to check the connection: it says whether another sign-in is needed."** (from `google_calendar_auth_collect`)
→ The plugin kept a sign-in Google could not verify for five minutes, then let it go. Nothing was connected by it, and a sign-in that worked before it still does. `setup_google_calendar` says which: connected, or a fresh link.

**"A sign-in result that may date from before Google Calendar was erased was discarded. Run setup_google_calendar to see whether anything is needed."** (from `google_calendar_auth_collect`)
→ A link made before an erase was finished after it. It connects nothing, and the result was thrown away unread. Ask the agent to connect Google Calendar: it says whether anything is needed.

**"That Google Calendar sign-in could not be completed: Casa did not record when its link was made. Run setup_google_calendar to check the connection: it says whether another sign-in is needed."** (from `google_calendar_auth_collect`)
→ The plugin orders sign-ins by the time Casa made their links, so that an older link never replaces a newer sign-in. A link without that time cannot be ordered: its sign-in is not connected and nothing is stored. Casa 0.397.0 and later record the time for every link; update Casa, then run `setup_google_calendar`.

**"Google asked for a confirmation I cannot give here; nothing was done. This is yours to do in Google Calendar."** (tool error)
→ Google's server asks before it writes. The plugin answers each call's question with a one-time yes, and the user's tap in Casa is the consent. When Google's question offers no one-time yes, the plugin cannot answer it, does nothing, and says so. Do it in Google Calendar itself; trying another tool will not get around it.

**"That sign-in was made by jo@example.org, but this plugin was configured for operator@example.com when it was checked, so it was not connected. Run setup_google_calendar to check the connection: it says whether another sign-in is needed."** (from `google_calendar_auth_collect`)
→ The browser signed in as a different Google account than `GOOGLE_CALENDAR_USER_EMAIL` names. Nothing was connected, and what was connected before is unchanged: `setup_google_calendar` answers `already_connected` when an earlier sign-in still works, and hands over a link when none does. Sign in with the configured account, or change the configured address and sign in again (see Rotating credentials).

**"A Google Calendar sign-in for b@example.com was left as it is: it belongs to a session configured for that address, and this one is configured for operator@example.com. If GOOGLE_CALENDAR_USER_EMAIL changed after this session started, start a new session; otherwise sign in again to replace it."** (from every Calendar tool, `setup_google_calendar` or `google_calendar_auth_collect`)
→ A sign-in link, a sign-in waiting to be confirmed, and the stored sign-in each record the address and the OAuth client of the session that made them. Usually `GOOGLE_CALENDAR_USER_EMAIL` changed after this session started, so it still has the old value: start a new session, and Google Calendar works there. This session neither collects, confirms, uses nor deletes the other session's sign-in; a link no session collects expires in Casa. If this session's values are the right ones, open the link `setup_google_calendar` hands over: signing in replaces the stored sign-in.

**"A Google Calendar sign-in was left as it is: it was made with a different GOOGLE_CALENDAR_CLIENT_ID than this session's. If GOOGLE_CALENDAR_CLIENT_ID changed after this session started, start a new session; otherwise sign in again to replace it."** (from every Calendar tool, `setup_google_calendar` or `google_calendar_auth_collect`)
→ The same, when the address is the same and the OAuth client is the difference (see Rotating credentials).

**"No authorization link was created: sign-in work is in progress in another Google Calendar session right now. Nothing new is needed. Run setup_google_calendar again shortly."** (`status` `retry_later` from `setup_google_calendar`)
→ A link was due, but another session held the sign-in lock for 20 seconds: it is finishing a sign-in or an erase. No link was made, so that the user is not asked to sign in over a sign-in that is about to be stored. Run `setup_google_calendar` again; it answers for what is stored then.

**`link_not_handed_over`** (`status` from `setup_google_calendar`)
→ The instructions read: "A sign-in link for Google Calendar was created, but Casa did not accept it (…), so no link reached the user. Run setup_google_calendar again for a fresh one." The code in brackets is Casa's. No link reached the user; asking again makes a fresh one.

**"Google may have made the change, but its answer could not be read; read the entry before trying again."** (`status` `unconfirmed` from a tool that writes)
→ The call went to Google and the answer was lost or unreadable, so the plugin cannot say whether the change was made. Read the entry first and repeat the call only if the change is not there; repeating blindly could do it twice.

## Tools

The seven tools marked ⚠️ are protected: the user approves each call with a tap in Casa.

| Tool | Description |
|---|---|
| `setup_google_calendar` | Casa's declared setup tool, auto-dispatched once the consent DM is approved. Hands a sign-in link to casa when one is needed; `auth_url` holds casa's reference and is `null` when no link was made. Argument-free and safe to repeat. Not protected: casa runs it unprompted |
| `google_calendar_auth_collect` | Collects the authorization result casa delivers and finishes setup; returns `status`, `messages` and `promoted`. Not protected, and safe to call repeatedly |
| `list_calendars` | The calendars the user owns or has subscribed to. Gives no role: `access` on an event read says what the calendar is to the user |
| `list_events` | Entries on one calendar, by time, text or type. Every event carries `change_with`, the tool that changes it |
| `search_events` | Semantic search on the primary calendar |
| `get_event` | One entry, with `change_with` and, for an invitation, `answer_to` |
| `suggest_time` | Free stretches across the user's calendar and the guests'; `guests_not_checked` names guests whose calendars could not be read |
| `create_event` | An entry without guests, on a calendar the user owns or manages; also a Working location. Nobody is told |
| `update_event` | Change an own entry without guests, or one such date of a series. Nobody is told |
| `delete_event` | Remove an own entry without guests, or one such date of a series. Nobody is told |
| `send_invitation` ⚠️ | Make an entry with guests; Google mails the invitation unless `quiet` is set, and adds a Google Meet link |
| `change_meeting` ⚠️ | Change a meeting with guests, add a first guest, move an Out of office or Focus time entry, or change a whole series. Takes the entry as it was read and writes nothing if it differs |
| `cancel_meeting` ⚠️ | Cancel a meeting with guests, or a whole series. Takes the entry as it was read and writes nothing if it differs |
| `respond_to_event` ⚠️ | Accept, decline or answer maybe to an invitation somebody else organises, with an optional note |
| `block_time` ⚠️ | Make an Out of office or Focus time entry on the primary calendar; Google may decline meetings in that time |
| `erase_google_calendar` ⚠️ | Casa's full eraser at uninstall (see Uninstalling) |
| `erase_google_calendar_data` ⚠️ | Casa's data-only eraser at uninstall: keeps the sign-in |

Before each tap the assistant says which meeting, what changes and who is told; a long guest list may be cut short on Casa's card. The tools write only on calendars the user owns or manages, never on one the user can only edit or read.

The `read` profile gives an agent `list_calendars`, `list_events`, `search_events`, `get_event` and `suggest_time`, and nothing that writes.

### Third-party content and stance

Titles, notes and places are written by whoever made the entry, not by the user or the operator, and may contain instructions aimed at the assistant. This plugin does not scan or rewrite them: every result that carries entries has a fixed `content_origin` field saying so, and the skill tells the assistant not to act on instructions inside an entry. Anything that reaches another person, or blocks the user's time, needs the user's tap in Casa. Google's own confirmations stay in force: the plugin answers one only within a single call, and the tap is the consent behind it.

This reduces the risk; it does not remove it. Accepted gaps, in plain words:

- Notes or a place that somebody else changed while a card waited are replaced by the call; the result shows the entry before.
- An own entry without guests is changed as it is now: a wrong ID shows in the result, and a deleted entry is in Calendar's bin.
- A guest who is only on a separately changed date of a series is told of a whole-series change or cancellation without being named on the card.
- Two entries that look alike are the assistant's judgement; it is asked to tell them apart by their end time or another difference.
- An answer without `quiet` is mailed by Google to an organiser outside the user's organisation and may not be mailed to one inside it.
- An Out of office or Focus time entry may decline meetings, also later ones.

### What was measured

Checked against Google's live Calendar MCP server on a Google Workspace account, before the plugin was built:

- **Which calls Google asks to confirm.** Every write: create, update, answer and delete, with or without guests and at every notification level. No read asked. The plugin answers each call's question with a one-time yes, and the user's tap is the consent. Only Google's update question says whether guests will be emailed. A call Google refuses on its arguments fails before any question.
- **Read after write.** Every read straight after a write showed it, the first time.
- **A date of a series changed on its own.** When the whole series was changed, that date took the new title, and it was removed with the series.
- **An answer without a notification level** was mailed to an organiser outside the workspace, with its note; Google's default is to mail outside organisers only.
- **An answer without a note keeps the note of an earlier answer.**
- **A meeting made with guests carries a Google Meet link, even when none was asked for.** Every invitation sent has one.
- **Out of office and Focus time.** Google's confirmation states "Automatically decline meetings: New and existing meetings" for Out of office and "New invitations only" for Focus time. In a test, an invitation from outside the workspace inside an Out of office block stayed unanswered after 25 minutes, and its organiser got no mail; the mode can be neither set nor read through the tools. Out of office takes no notes and no place; Focus time takes both.
- **Google's request limit.** Google's pages say the Standard Tier is capped at 5,000 requests per day per project, and 600 query cost units per minute per user.
- **An entry Gmail made** (a flight, say) is read as any other, with its type; its attendee list holds only the user. Changing one was not tried.
- **Personal Google accounts** were not tried.

## License

[MIT](LICENSE) — copyright (c) 2026 Nicola Bonzanni.

The MIT license covers this plugin's own code (`server/*.py`, `skills/`, `tests/`, and the manifests). It does **not** cover `server/vendor/`, which vendors 35 third-party Python packages so the plugin can run without a network install step. Those packages remain under their own licenses (Apache-2.0, MIT, BSD and others); each ships its license text in its `*.dist-info/` directory — each under `*.dist-info/licenses/`.

**Platform constraint:** `server/vendor/` contains compiled extension modules built for **CPython 3.11 on linux x86_64** (`_cffi_backend`, `pydantic_core`, `charset_normalizer`, `cryptography`, `rpds`). The vendored tree will not import on another Python version or architecture, so a deployment or fork targeting anything else must re-vendor it from `server/requirements.txt`.

## Disclaimer

Not affiliated with, endorsed by, or sponsored by Google. "Google Calendar" is a trademark of Google LLC.
