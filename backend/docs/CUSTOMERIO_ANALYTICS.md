# Customer.io product analytics — December 11, 2026

## Current design reporting — December 14, 2026

For design decisions, use the private live report in the [TakeShape SQL editor](https://supabase.com/dashboard/project/pxnbfdsyuzweevkvremi/sql/new). It works with the existing app, without an analytics prompt, new device collection or a TestFlight release. Mobile PR 21 and the associated build 28 archive are a deferred opt-in variant. The event contract below describes that separate integration. Do not treat a service operation as consent to export a profile.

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

## App analytics settings — December 15, 2026

The revised mobile draft exposes **Disable app analytics** in Manage Account and in Home options → Privacy for guests. It adds no prompt during launch, signup or capture. The Dec 11 signed build predates these controls. For a new installation, the existing internal service totals apply and individual activity sharing is off.

| Choice | Internal service totals | Optional events / Customer.io |
| --- | --- | --- |
| No saved preference | Included | Off |
| Disable app analytics on | Excluded after sync | Off |
| Disable app analytics switched back off | Included after sync | Off |
| Share app activity explicitly enabled | Included | On after consent, export only after account verification |

The service checks a live homeowner token on `GET /api/v1/analytics/preference`. This read never creates a guest or a profile. The event collector accepts `totals_only` for preference changes without events. A true value requires false consent. Omission preserves existing consent semantics. It returns the effective preference alongside the receipt. Only the service role can call `analytics_accept_v2`. At matching timestamps, off wins over totals, then sharing. Disabled activity cannot be resurrected by a late batch. Before a guest has a session, the app remembers the choice and sends it again on binding. A signed-out device retains an unacknowledged withdrawal only for the same account’s next login. Keep separate email suppression and subscription preferences intact.

The report recalculates from stored operations. Disabling excludes that account’s existing rows, and restoring totals includes retained operations again. No service records are erased. Withdrawal stops new collection on the device immediately. Server changes apply when synced. Previously delivered activity requires a separate deletion request.

## Architecture and identity

`POST /api/v1/analytics/events` accepts bounded, consented events into a Supabase transactional outbox. A random subject UUID plus a separately generated secret proves continuity of one installation/browser; only a live Supabase `/auth/v1/user` verification can attach an auth user. URL parameters never identify a person. The subject can bind from anonymous to one user, never between users. A different account or logout rotates the client subject and drops pending local history. Guest-to-registered upgrades retain the same Supabase UUID.

Supabase Auth UUID is canonical. `homeowners.auth_user_id` maps it to the distinct homeowner UUID used by quote intakes, uploads, and legacy conversations. Do not confuse these identifiers. Multiple installations of one verified account share a single unique `analytics_people.cio_id` mapping.

Anonymous and unconfirmed guest events remain in the first-party queue, visible in the protected summary, until the same proven subject binds to a verified account. They are not exported as duplicate Customer.io people. Verification uses the current Auth user, not an email passed by a client. The worker looks up the verified email in Customer.io and refuses ambiguous results. Existing `provider-referral:<provider>:<lead>` IDs, emails, unsubscribe, suppression, and eligibility attributes remain unchanged. Updates use the immutable Customer.io `cio_id`. New profiles use `takeshape:<authUUID>` and are marked `do_not_contact=true`, `campaign_eligible=false`. Analytics opt-in is not marketing consent.

Customer.io attributes added: `takeshape_auth_user_id`, `takeshape_homeowner_id`, `takeshape_analytics_schema=1`. The IDs support private chat lookup; transcripts and media never go into analytics.

## Event contract (schema 1)

| Events | Observation / authority |
| --- | --- |
| `download_page_viewed`, `scan_link_clicked` | Consented browser page with a TakeShape download link; scan_link_clicked additionally requires source=customerio. Not an email-provider click receipt. |
| `app_download_clicked` | Outbound App Store/TestFlight button click; never a verified download or install. |
| `first_app_open`, `app_opened`, `session_started` | First consented observed launch with this instrumentation; foreground activity; session after 30 minutes away. Existing installs can generate first_app_open. |
| `onboarding_step_viewed` | Onboarding state transition, including replay dimension. |
| `scan_started`, `scan_completed`, `scan_cancelled`, `scan_failed` | Client capture activity; capture_mode distinguishes lidar/walkthrough. Completion follows local save, not merely Stop. Interrupted attempts can later recover and complete. |
| `upload_started`, `upload_completed`, `upload_failed` | Client transfer attempt/outcome; revision fences existing product delivery. |
| `signup_submitted`, `sign_in_completed` | Client action; signup_submitted does not claim account creation. |
| `chat_started`, `message_sent`, `reply_received`, `chat_failed`, `quote_cta_clicked` | Client action or received response. Local capture-help replies are explicitly distinguished. |
| `account_created`, `account_confirmed` | Verified server Auth timestamps within the retention window. |
| `conversation_started`, `message_persisted`, `reply_persisted` | Same transaction as durable quote-intake transcript records. |
| `chat_turn_completed` | Same transaction as a legacy flow journal chat turn. |
| `upload_registered` | Same transaction as asset registration; not independent proof of physical capture. |
| `quote_requested`, `quote_status_changed` | Persisted quote request/receipt and status transition. Never emitted just from pressing a button. |

Events carry stable IDs and occurrence timestamps. Client metadata is an explicit bounded allowlist: platform, app version/build, session, capture mode/capability, project/conversation/message/capture/revision identifiers, step, bounded source/campaign/provider/batch tags, destination, reply kind, replay flag and coarse error code. No arbitrary URLs, tokens, emails, addresses, messages or file paths. Server events include authority=server; client observations include authority=client. Retry IDs remain fixed, including the derived Customer.io Track API ULID.

## Delivery, consent and deletion

Clients persist bounded offline queues (iOS 500 events; browser 200) for up to 29 days, send asynchronously, and remove only acknowledged IDs. The server acknowledges after commit, not after Customer.io receipt. PostgreSQL claims lease rows for 10 minutes, serialize each owner, and fence stale acknowledgements. Each worker batch has at most five 60-second deliveries. Failed calls back off to six hours; replay uses the same IDs. Expired ordinary events and tombstones are pruned after 30 days while the worker runs. Customer.io has separate workspace retention; this implementation does not claim a 30-day vendor-history expiry.

Consent is explicit and off by default. Account choices have timestamps; stale devices cannot override a newer choice and equal timestamps favor withdrawal. Opt-out clears pending events and stops server event generation. Already delivered or concurrently transmitting activity cannot be recalled by a local switch. Account deletion first commits a stop flag, waits for active leases, and creates a durable Customer.io deletion receipt that survives Auth deletion. A private Auth deletion trigger covers admin deletion paths too. Failed external removals retry; successful receipts are removed. Keep the worker running for pending deletions.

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

Hermetic backend and SQL tests cover bounded data, identity collisions, role access, anonymous conversion, deduplication, lease fencing, retry, opt-out, equal-timestamp withdrawal, transactional outcomes, deletion and private lookup authorization. An explicit synthetic @example.invalid account verified local collector → real Supabase → real Customer.io receipt, existing suppressed profile reuse and one activity after a duplicate retry. QA profiles/accounts were removed; no emails/provider requests were sent.

Run the explicit external test only in a non-sending setup:

```sh
PYTHONPATH=. python tests/analytics/live_receipt.py --env-file /private/path/to/server.env --report /private/path/to/receipt.json
```

It refuses active campaigns before creating a related disposable QA profile. It is excluded from normal pytest. Unit tests force delivery off. The SQL suite uses test-only PGlite with `PGLITE_PATH` pointing to its installed package.

Before iOS distribution, verify the signed archive, privacy manifest, and App Store privacy answers. The manifest declares linked analytics email, user IDs, installation IDs and product interaction, with no advertising tracking. Public policy must describe the optional Customer.io integration and controls. Existing capture/orientation/auth/quote regression tests remain required. Simulator fixtures do not establish physical camera/LiDAR behavior.

Official references: [Track identity](https://docs.customer.io/integrations/api/track/identify/), [Track vs CDP](https://docs.customer.io/integrations/api/track-vs-cdp-api/), [Apple campaign attribution](https://developer.apple.com/help/app-store-connect-analytics/acquisition/campaign-links/), [Apple privacy details](https://developer.apple.com/app-store/app-privacy-details/).
