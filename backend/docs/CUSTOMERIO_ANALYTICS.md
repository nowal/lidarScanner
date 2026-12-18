# Customer.io product analytics — December 18, 2026

## Current design reporting — December 14, 2026

For design decisions, use the private live report in the [TakeShape SQL editor](https://supabase.com/dashboard/project/pxnbfdsyuzweevkvremi/sql/new). It works with the existing app, without an analytics prompt, new device collection or a TestFlight release. TestFlight builds 28 and 29 include the single-switch client from mobile PR 21. The existing service report by itself never authorizes individual delivery.

```sql
select * from analytics_private.service_design_metrics order by position;
```

This admin-only view recalculates from existing service records on every read. It has no snapshot or scheduling job. Counts cover the last 7 days, the preceding 7 days and the last 30 and 90 days. Only counts and metric names/positions leave the query. App users and the API service role cannot query the view. The report excludes explicitly opted-out and deleting accounts. Removed source records drop out automatically. Internal use, testing, returning users and multiple projects can affect every total. These are operational counts, not unique customers or attributed campaigns.

- Homeowner profiles include guest records. Confirmations use the email confirmation date on currently linked accounts. These are independent totals, not a signup conversion rate.
- Projects use the first retained scan context or walkthrough video registration per owner and project. Revisions and ancillary files do not create new projects. Publication checks for a matching **current** server revision. An unmatched revision may still be in progress, be missing older metadata or have been superseded. This is not a failure rate or evidence of a physical scan.
- A later chat or request counts once per project when a thread for that same owner and project was created at or after the first retained upload and has a homeowner message or a request, respectively. Existing threads and older flows are excluded from those two counts.
- Saved threads include empty drafts. Message and reply counts check only the order of sender roles, without selecting text. An opening greeting does not count as a reply. Threads with a request count the saved request reference independently. Legacy chat turns are separate. Quote requests use the request creation time across flows and acceptance checks the stored acceptance record.
- Each project, thread and request cohort shows its **current** outcomes. Older cohorts have more time to progress. Device-only activity, first open, permission choices, offline attempts, cancellations, account-level journeys and attribution to a particular email cannot be inferred from this report. It never reads the Customer.io queue or sends events.

The public policy describes service totals separately from optional app events. For App Store privacy, include Analytics for linked Product Interaction and User ID along with existing functionality purposes. The report does not use email addresses, device IDs, contact details, ad tracking or marketing lists. Product interaction data used for design is distinct from the user's actual text or media.

Run `node tests/analytics/service_design_metrics.test.mjs` from the backend folder with `PGLITE_PATH` set to a test-only PGlite installation. To remove only the report, drop the view `analytics_private.service_design_metrics`. It has no writes, triggers or dependencies from the app.

## Pre-signup analytics and drop-off report

The guest screen starts pseudonymous activity by default after session resolution, including when opening a saved project. The app preserves prior opt-outs. It has no in-app guest control, analytics notice or signup footer in these two builds. Signed-in homeowners have one switch. Server delivery is configured independently. Before public distribution, review the accessible in-app policy link, disclosure, permission and withdrawal flow against [App Review Guideline 5.1.1](https://developer.apple.com/app-store/review/guidelines/#privacy).

**Find departures.** In Customer.io open **Profile activity → Anonymous**. The server uses [anonymous events](https://docs.customer.io/messaging/people/anonymous/) instead of creating an extra Person for every installation. Customer.io holds unlinked events for up to 30 days. After linking, find Anonymous Data Merged in Identified or review the existing contact's activity. Exact same-person identification across installs cannot be inferred.

After applying both migrations, run the backend's `docs/guest_dropoff.sql` in the private Supabase SQL editor. The service role, anonymous clients and signed-in clients have no read access to `analytics_private.guest_dropoff`. That report includes the random Customer.io alias, timeline, last meaningful step, capture and message milestones, attempted signup and verified signup. A linked signup is a verified backend association. Customer.io delivery can lag. No email, text, account or project identifier is included. Inactivity means 24 hours since the last event, and changes on return. An existing account login, switching devices, offline usage and expiring IDs can all appear as departures. Count random guest journeys, not installations or unique people. First open is the first observed use with active guest or account analytics. Older builds and returning installations can skip the welcome screen.

```sql
select last_step, count(*) as guest_ids
from analytics_private.guest_dropoff
where status='inactive_24h'
group by last_step order by guest_ids desc;
```

**Guest journey.** The client stores an independent, file-protected random ticket with up to 500 events. A guest request to `POST /api/v1/analytics/guest` carries a scoped secret over HTTPS. Only the server stores its hash and assigns the separate Customer.io anonymous ID. The guest allowlist includes version, build, capability, mode, replay flag, onboarding step and event order. No guest email, session, project, message, conversation or account identifier is exported. The event ID supports duplicate detection. The client discards expired tickets after 29 days. Guest withdrawals clear queued data and retry offline using a separate tombstone. The service removes the guest timeline on sync and rejects old retries. Unlinked events already at Customer.io can remain until expiry. Resuming starts a fresh guest ID.

**Registration.** A new homeowner signup or guest upgrade adds a domain-separated hash of the device proof to Auth metadata. This is neither an email nor a consent flag. A regular login drops the guest ticket without linking. On registration the server requires the ticket proof, matching signup receipt in verified Auth, confirmed email, homeowner mapping, actual signup event and active account preference. This demonstrates continuity of a device and signup flow, not who physically held the device. Anonymous events drain before the existing account worker sends the one-use anonymous ID on the resolved Customer.io profile. No irreversible profile-to-profile merge is used. Actor changes, opt-outs and deletion interrupt the flow. A previously saved guest opt-out also disables analytics on the new account at registration on that device.

**Release checks.** Guest delivery is off unless `CUSTOMER_IO_GUEST_MODE` explicitly matches `CUSTOMER_IO_DELIVERY_MODE` (internal or live). Internal mode also checks the synthetic guest proof hash in `CUSTOMER_IO_TEST_GUEST_SHA256` and the account email allowlist. Review Apple 5.1.1–5.1.2 and the default with the owner before any public use. Publish accurate App Store answers and privacy pages. Verify the workspace's anonymous merge setting, test with suppressed internal QA only, and review all event and segment triggers first. [Merged events from the last 72 hours may trigger automations](https://docs.customer.io/messaging/people/anonymous/). Older events can affect segments. This code makes no campaign or subscription changes.

The non-sending `tests/analytics/live_guest_receipt.py` script uses simulated Auth and database rows and a real disposable Customer.io contact. It stops on active or unknown campaigns. A December 15 check verified one first-open activity after two sends, association to the existing contact, preserved suppression and contact removal.

## Account settings

The only analytics UI in builds 28 and 29 is **Disable app analytics** under Home options → Manage Account. Its off position means the user has not opted out. Delivery also depends on the server preference and configuration. Registration can associate guest activity with a verified account. A regular login discards the guest journey.

The existing `notice_version` field identifies the app variant. `ios-guest-no-ui-v3` and `ios-account-switch-v3` indicate that guests have no controls and signed-in homeowners have a switch. Neither value asserts disclosure or consent. The API also accepts the prior draft versions for compatibility, including pending withdrawals.

| Account state | Internal service totals | Individual Customer.io activity |
| --- | --- | --- |
| Guest after session resolution | Included | Random guest ID until verified signup or expiry |
| Guest with a saved opt-out | Included | Off |
| Older signed-in session without an account choice | Included | Off until login or account completion |
| New verified homeowner sign-in or completed registration with no prior choice | Included | On after the server returns its default |
| Previously selected totals only | Included | Off |
| Disable app analytics on in Home options → Manage Account | Excluded after sync | Off |
| Disable app analytics switched back off | Included after sync | On for new events |

The app first posts an empty batch to `POST /api/v1/analytics/account` with `notice_version=ios-account-switch-v3`. The server checks the live Auth token, verified email and homeowner. It returns an existing choice or initializes a default atomically. This never sets `consent=true`. An account default has a distinct server-generated `account_default_at` timestamp. Only retries with the matching timestamp are eligible. This endpoint never adopts a guest subject. The separate guest link verifies a matching signup. An explicit choice always supersedes the default. The device discards old queued events when the basis changes, including when a second device disables and re-enables analytics between uploads.

Restoring a session on its own only reads `GET /api/v1/analytics/preference`. A matching signup receipt can resume the account check across relaunch. Without a match an older session waits for login or password completion. The regular `POST /api/v1/analytics/events` endpoint handles switch changes and existing explicit choices. Legacy totals-only preferences remain effective until changed. The report recalculates from stored operations. Opting out immediately stops local collection and clears the device queue. Server changes apply after sync. If signed out while offline, an unsent withdrawal retries only for the same owner on return. An opt-out does not erase service records or previously delivered activity.

**Before rollout** review the default-on data flow against [Apple guidelines 5.1.1 and 5.1.2](https://developer.apple.com/app-store/review/guidelines/#privacy), including the separate requirements for disclosure and third-party sharing. The manifest and a developer assessment of legal basis do not establish Apple approval. Publish matching privacy information and review App Store Connect answers for linked Analytics purposes. Validate with a non-sending internal identity before any public release.

**Deployment order**

1. Apply `20261218154851_account_analytics_default.sql` followed by `20261218154858_guest_analytics.sql` before updating the API. Both versions are recorded in the TakeShapeApp migration history.
2. Set `CUSTOMER_IO_GUEST_MODE` to match the intended `CUSTOMER_IO_DELIVERY_MODE` before rollout. A mismatch rejects guest tracking with HTTP 403. Builds 28 and 29 discard the current guest journey on that response.
3. Deploy the processor. Verify both POST routes, guest and account receipts, deduplication, withdrawal and delivery with a suppressed test profile. Never replay the migrations during an application rollback.

## Architecture and identity

`POST /api/v1/analytics/events` accepts bounded events with explicit preferences into a Supabase transactional outbox. A random subject UUID plus a separately generated secret proves continuity of one installation/browser. Only a live Supabase `/auth/v1/user` verification can attach an auth user. URL parameters never identify a person. The subject can bind from anonymous to one user, never between users. A different account or logout rotates the client subject and drops pending local history. Guest-to-registered upgrades retain the same Supabase UUID.

Supabase Auth UUID is canonical. `homeowners.auth_user_id` maps it to the distinct homeowner UUID used by quote intakes, uploads, and legacy conversations. Do not confuse these identifiers. Multiple installations of one verified account share a single unique `analytics_people.cio_id` mapping.

Legacy and browser clients retain anonymous events in a separate first-party queue. This iOS version uses the guest flow above. Verification uses the current Auth user, not an email passed by a client. The worker looks up the verified email in Customer.io and refuses ambiguous results. Existing `provider-referral:<provider>:<lead>` IDs, emails, unsubscribe, suppression, and eligibility attributes remain unchanged. Updates use the immutable Customer.io `cio_id`. New profiles use `takeshape:<authUUID>` and are marked `do_not_contact=true`, `campaign_eligible=false`. Analytics settings never change marketing consent.

Customer.io attributes added: `takeshape_auth_user_id`, `takeshape_homeowner_id`, `takeshape_analytics_schema=1`. The IDs support private chat lookup; transcripts and media never go into analytics.

## Event contract (schema 1)

| Events | Observation / authority |
| --- | --- |
| `download_page_viewed`, `scan_link_clicked` | Consented browser page with a TakeShape download link; scan_link_clicked additionally requires source=customerio. Not an email-provider click receipt. |
| `app_download_clicked` | Outbound App Store/TestFlight button click; never a verified download or install. |
| `first_app_open`, `app_opened`, `session_started` | First observation after analytics starts, including during authentication. Foreground activity and sessions after 30 minutes away. Existing installs can generate first_app_open. |
| `onboarding_step_viewed` | Onboarding state transition, including replay dimension. |
| `scan_started`, `scan_completed`, `scan_cancelled`, `scan_failed` | Client capture activity; capture_mode distinguishes lidar/walkthrough. Completion follows local save, not merely Stop. Interrupted attempts can later recover and complete. |
| `upload_started`, `upload_completed`, `upload_failed` | Client transfer attempt/outcome; revision fences existing product delivery. |
| `signup_submitted`, `sign_in_completed` | The current iOS version can report sign_in_completed after the account check. Guest signup_submitted records a validated submission attempt, without contact data. |
| `chat_started`, `message_sent`, `reply_received`, `chat_failed`, `quote_cta_clicked` | Client action or received response. Local capture-help replies are explicitly distinguished. |
| `account_created`, `account_confirmed` | Auth timestamps on the legacy explicit-choice path within the retention window. The default path does not backfill guest account creation or confirmation. |
| `conversation_started`, `message_persisted`, `reply_persisted` | Same transaction as durable quote-intake transcript records. |
| `chat_turn_completed` | Same transaction as a legacy flow journal chat turn. |
| `upload_registered` | Same transaction as asset registration; not independent proof of physical capture. |
| `quote_requested`, `quote_status_changed` | Persisted quote request/receipt and status transition. Never emitted just from pressing a button. |

Events carry stable IDs and occurrence timestamps. Client metadata is an explicit bounded allowlist: platform, app version/build, session, capture mode/capability, project/conversation/message/capture/revision identifiers, step, bounded source/campaign/provider/batch tags, destination, reply kind, replay flag and coarse error code. No arbitrary URLs, tokens, emails, addresses, messages or file paths. Server events include authority=server; client observations include authority=client. Retry IDs remain fixed, including the derived Customer.io Track API ULID.

## Delivery, consent and deletion

Clients persist bounded offline queues (iOS 500 events; browser 200) for up to 29 days, send asynchronously, and remove only acknowledged IDs. The server acknowledges after commit, not after Customer.io receipt. PostgreSQL claims lease rows for 10 minutes, serialize each owner, and fence stale acknowledgements. Each worker batch has at most five 60-second deliveries. Failed calls back off to six hours; replay uses the same IDs. Expired ordinary events and tombstones are pruned after 30 days while the worker runs. Customer.io has separate workspace retention; this implementation does not claim a 30-day vendor-history expiry.

The account default is recorded separately from explicit choices. Stale devices cannot override a newer choice and equal timestamps favor withdrawal. Opt-out clears pending events and stops server event generation. Already delivered or concurrently transmitting activity cannot be recalled by a local switch. Account deletion first commits a stop flag, waits for active leases, and creates a durable Customer.io deletion receipt that survives Auth deletion. A private Auth deletion trigger covers admin deletion paths too. Failed external removals retry; successful receipts are removed. Keep the worker running for pending deletions.

## Configuration and operation

Existing Render processor: `lidarai-processor`, service `srv-d8oqeksm0tmc73d1vdl0`, repository main. No new paid service or unrelated branch is required. Database: TakeShapeApp `pxnbfdsyuzweevkvremi`. Service-only migrations define the queue, delivery fences, summary and consent ordering. RLS is enabled with no public-client grants. Advisor additions are informational no-policy findings, intentional for service-only tables; existing unrelated warnings are unchanged.

Server secrets: `CUSTOMER_IO_SITE_ID`, `CUSTOMER_IO_TRACK_API_KEY`, `CUSTOMER_IO_APP_API_KEY`; `CUSTOMER_IO_REGION=us|eu`. Never put these in an app or browser. `CUSTOMER_IO_DELIVERY_MODE=off|internal|live` defaults off. Internal mode exports only verified emails in `CUSTOMER_IO_TEST_EMAILS` (comma separated). Configuration uses the existing Render service env store; values omitted from repository configuration remain there. A saved change becomes active on the next deployment.

Protected endpoints use the existing ops Bearer token, never a token in a URL:

- `GET /api/v1/ops/analytics/summary?days=30`: counts by event/authority, delivered/anonymous/identified pending. Subjects are deduplicated within each event, not an ordered cohort conversion calculation or verified humans. Opt-outs/deletions and finite retention alter historical totals.
- `GET /api/v1/ops/analytics/users/<takeshape_auth_user_id>/conversations`: current intake and legacy conversation summaries.
- `GET /api/v1/ops/analytics/users/<takeshape_auth_user_id>/conversations/<conversation_id>`: scoped private existing history. Auth ownership is checked before retrieval; responses are no-store. Legacy output is limited to 200 rows. Local-only pre-capture messages are unavailable until product persistence saves them.

Use these through a trusted internal client with `Authorization: Bearer $LIDARAI_OPS_TOKEN`. No public chat-history URL is created. A Customer.io profile's canonical IDs are lookup keys, not access credentials.

## Campaign attribution and measurement limits

Noah chose to keep direct App Store campaign links. Three live-discovered campaigns (Cohorts A/B/C) were drafts/inactive; no sends or activation were performed. Native Customer.io email/link activity remains the email layer. Matching a later verified account to the existing contact connects its app activity to that person; it does not prove a particular email caused an install. No recipient ID is accepted from arbitrary links.

Direct links skip a website view. App Store/TestFlight does not pass arbitrary email identifiers into a new app installation. No deterministic cross-install attribution, actual download receipt, IDFA, fingerprinting, pasteboard reading, or ATT advertising tracking was added. Apple campaign links can provide aggregate attribution, subject to Apple's thresholds, but require the account's verified provider token; none was invented. First-open and button-click counts must never be labeled installs. Same-person cross-device joins require verified authentication. Unmatched/ambiguous contacts remain queued, not guessed.

Optional Next.js instrumentation is behind both `NEXT_PUBLIC_PRODUCT_ANALYTICS_ENABLED` and `PRODUCT_ANALYTICS_ENABLED`. It does not change campaign links. It detects actual TakeShape download anchors, supports explicit consent/GPC/DNT, and sends through a same-origin proxy. The main web checkout's user changes are preserved in a separate worktree; this dormant integration is not a newly published download page.

## Verification and rollout

Hermetic backend and SQL tests cover bounded data, identity collisions, role access, anonymous conversion, deduplication, lease fencing, retry, opt-out, equal-timestamp withdrawal, transactional outcomes, deletion and private lookup authorization. For the earlier explicit-choice flow, a synthetic @example.invalid account verified local collector → real Supabase → real Customer.io receipt, existing suppressed profile reuse and one activity after a duplicate retry. QA profiles/accounts were removed; no emails/provider requests were sent.

Run the explicit external test only in a non-sending setup:

```sh
PYTHONPATH=. python tests/analytics/live_receipt.py --env-file /private/path/to/server.env --report /private/path/to/receipt.json
```

It refuses active campaigns before creating a related disposable QA profile. It is excluded from normal pytest. Unit tests force delivery off. The SQL suite uses test-only PGlite with `PGLITE_PATH` pointing to its installed package.

Before iOS distribution, verify the signed archive, privacy manifest, and App Store privacy answers. The manifest declares linked analytics email, user IDs, installation IDs and product interaction, with no advertising tracking. Public policy must describe the verified-account default and combined opt-out. Existing capture/orientation/auth/quote regression tests remain required. Simulator fixtures do not establish physical camera/LiDAR behavior.

Official references: [Track identity](https://docs.customer.io/integrations/api/track/identify/), [Track vs CDP](https://docs.customer.io/integrations/api/track-vs-cdp-api/), [Apple campaign attribution](https://developer.apple.com/help/app-store-connect-analytics/acquisition/campaign-links/), [Apple privacy details](https://developer.apple.com/app-store/app-privacy-details/).
