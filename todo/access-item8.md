# Item 8a: user administration, per-site access, audit, the code grant, device prefixes

Branch `sn-access`. This file holds the decisions and their reasons. The code is `src/baler/single/access.py` (the
route table), `accounts.py` and `app.py` (users and keys), and each module's routes.

## Part 1: user administration (admins only)

| Route | What it does |
|---|---|
| `GET /auth/users` | every user, without password hashes |
| `POST /auth/users` | `{email, role, password?, display_name?, sites?}`. With no password, the server makes a one-time one, shown in this answer only |
| `PATCH /auth/users/<id>` | `{role?, disabled?, display_name?, sites?}`, all or nothing |
| `POST /auth/users/<id>/password` | `{password?}`: the password given, or a one-time one |
| `DELETE /auth/users/<id>` | removes the user and revokes the API keys made for them |
| `POST /auth/password` | `{current, new}`: any user changes their own password; this is how a one-time password is replaced |

- Every change ends the user's earlier sessions, through the existing `tokens_after`.
- A one-time password (`users.must_change`) opens a session that may only replace it. It can also read `/auth/me` and sign out; everything else is a 403 that says so. Haystack refuses that session (401), and SCRAM refuses that account.
- **The last enabled admin.** No change may leave the install without an enabled admin: a demotion, disabling or deletion of the last one is a 409, whoever asks, the admin themself included.
  - The check runs inside the change's own transaction (`BEGIN IMMEDIATE`). Two admins demoting each other at once leave one (a test runs it 10 times).
  - The CLI's primitives (`set_role`, `set_disabled`, `delete_user`) hold the same line.
- **SSO hook (not built): `SingleAccounts.login_external(email, ip, how)`.**
  - An identity provider (OIDC, SAML, a trusted proxy header) proves who the caller is, and this maps the address it vouches for to an **existing**, enabled, non-device user.
  - That user's role, sites and grants apply. No account is created, and no password is checked or changed.
  - It is audited as a sign-in with `how` naming the provider. A route that runs the provider's flow calls it and returns the token, as `/auth/login` does.

## Part 2: per-site access

**Model.**
- `users.sites` is a JSON list of Site record URIs. NULL means every site, as before.
- A record belongs to a site when the site reaches it in the graph the way a Haystack `siteRef` does (`hasPart`, `hasPoint`, and what a member feeds). This covers imported records, equipment mapped from Windrow, weather stations (the site `hasPart` the station) and calc outputs (the target `hasPoint` its output).
- A record on no site is outside every limited user's reach.

**Who is limited.**
- Viewers and operators with sites set.
- An API key made for a user (`POST /auth/api-keys {user}`). It takes that user's sites, looked up at each request, so narrowing the user narrows the key at once. It is good only while the user is enabled, and has at least the key's role. Deleting the user revokes it.
- **Admins are never limited, as asked.** Setting sites on an admin is a 400, and promoting a limited user to admin clears their sites. Device accounts aren't limited here either: their reach is their MQTT name (part 5).
- An empty list is refused (400). Code that takes a site list reads `[]` as "every site", so the empty list could never be allowed to mean "none".

**What a limited user is told.**
- A record of another site is a 404, or is left out of a list, with the same answer a record that doesn't exist gets: "no such point: <what you sent>" from writes, an empty result from Haystack's read by id.
- Routes whose data no site filter reaches give a plain 403, "not available to an account limited to some sites". It names nothing. It is checked before the handler, in `app.Handler._route`.

**Haystack.**
- `SingleAccounts.session()` returns the caller's `SiteScope`, a `baler.scope.Scope`.
- `read` and `nav` put it in the SPARQL, so a filter's path hop (`siteRef->dis`) can't test another site's tags.
- `read` by id, `hisRead`, `hisWrite`, `pointWrite` and `watchSub`/`watchPoll` go through the existing scope checks, so a record outside it reads as missing.
- A limited read uses the SPARQL path, not the in-memory record index, which is slower. Speed for limited users wasn't measured.

### The decision, route by route (`access.ROUTES`)

Admin-only routes need no decision: admins are unlimited.

| Route family | Scoped how | Why |
|---|---|---|
| `/api/*` (Haystack read, nav, hisRead, hisWrite, pointWrite, watch*) | SiteScope in the query and on every id | the records themselves |
| `GET /ingest/history`, `DELETE /ingest/history`, `POST /ingest`, `/ingest/ingest` | 404 for a point outside; ingest writes only to points the sites already hold | history and its writes |
| `GET /alarms`, `POST /alarms/<n>/ack`, `POST /periods/<n>/mute` | list filtered by the alarm's point; ack and mute 404 outside | alarms and mutes |
| `GET /faults` | `sites=` within theirs (404 outside), default theirs; `equips=` likewise. Failed calcs' error text and span ids left out | fault history |
| `GET /analysis/oscillation`, `/analysis/cycling` | 404 for a point outside | one point's history |
| `GET /calcs`, `/calcs/<n>` | the definition is shared; reach checks and failed spans of their targets only; no error text (it may name any target) | outputs per target |
| `GET /calcs/<n>/explain`, `/quality`, `/params` | one target of theirs (404 outside; with no `target=`, their only one); params rows filtered | Explain and outputs |
| `GET /calcs/<n>/runs`, `/calcs/storage`, `/calcs/capacity` | as is | counts, no records |
| `GET /calcs/untracked` | filtered by owner | derived points |
| `GET /calcs/audit`, `/calcs/deleted`, `/calcs/<n>/(audit\|versions\|diff\|params/audit)` | refused (403) | the change trail of every target |
| `GET /calcs/library` | fit counts blanked | they count targets across every site |
| `POST/PATCH/DELETE /records`, `/records/bulk`, `/records/edits`, `/records/from-template`, `POST /records/templates` | 404 outside. A new record must hang off a record of theirs; no new sites; bulk by filter reads within scope | the model |
| `GET /records/templates`, `DELETE /records/templates/<id>` | global | equip shapes, no records |
| `GET /weather`, `/calendar`, `/energy`, `/energy/baseline`, `/kpis`, `/kpis/peak` | `sites=` within theirs, default theirs; a site outside is a 404 (KPIs match an id's ending against their sites only) | KPIs, energy, the portfolio |
| `GET /energy/tariffs` | a tariff is shared; the sites it prices filtered | tariff definitions |
| `GET /dashboards`, `/dashboards/<id>` | dashboards scoped to their sites, and portfolio ones (to read) | |
| `GET /dashboards/<id>/(data\|report)` | sites and equips narrowed to theirs; function tiles not run (admin code needn't honour a site list) | reports |
| `GET /dashboards/_/(choices\|kpis)` | their sites, equips and KPI points | |
| `POST /dashboards`, `/dashboards/<id>/send`, `DELETE` | only dashboards scoped to their sites; never over another's or a portfolio one; no function tiles | a report goes out by email |
| `POST /writes`, `GET /writes`, `/writes/(sites\|active\|audit)`, `/schedules*` | point and equip outside: "no such point/equipment", as for an unknown one; lists filtered; Windrow sites are those of their equipment | writes and schedules |
| `GET /tagging/sites` | filtered | |
| `/tagging/(point\|equips\|csv\|validate\|export-model)`, `POST /tagging/(pattern\|like\|equips-from-pattern\|move\|template-apply\|refs-table\|csv)` | `site=` must be one of theirs (404, and with no site); the model export and the checks see their sites only; every operation the route builds is checked | tagging and exports |
| `POST /tagging/preview`, `/tagging/apply` | every operation's id, target equip and site must be theirs (a new equip on a site of theirs) | |
| `GET /tagging/changes`, `/tagging/export`, `/tagging/import-report`, `POST /tagging/undo`, `/tagging/reapply` | refused | the install's change log and session files span every site |
| `GET /jobs`, `/jobs/<id>/runs` | refused | admin code over the whole install; its summaries say what it found |
| `GET /rules/packs` | refused | counts of what each pack covers, over every site |
| connectors (`/connectors*`, operator routes) | refused | the install's field plumbing (Windrow, polled sources), not one site's |
| `GET /rules`, `/rules/library`, `/script/functions`, `/settings`, `/tagging/(picklist\|templates\|saved-templates)`, `POST /tagging/saved-templates` | global | definitions and vocabularies written by admins or operators; no site's data |
| `/auth/me`, `/auth/logout`, `/auth/password`, `/ui`, `/health` | global | the caller's own account; the pages; counts |

The UI hides the Jobs and Connectors tabs from a limited user. The Users view sets a user's sites, and the API keys
view sets who a key is for.

**Known limits, stated.**
- Creating a record with a key that is already taken answers 409. That tells a limited operator the key exists, not whose. Keys share one namespace.
- A rule's or calc's definition (its filter, its name) is shared with everyone; it holds no record.
- A dashboard's name is visible when it is a portfolio dashboard.
- Search here is Haystack `read` and the filters above. Exports are the tagging CSV and model, and dashboard reports, all scoped.

### Tests (`tests/test_single_site_access.py`)
- `test_every_viewer_or_operator_route_has_a_site_decision`: a new route fails until it is in `access.ROUTES`. It reads the ACCESS table, so the routes test and this one agree.
- **The walk.** Every route in the table, as a limited viewer, operator and operator's key, plain and with zulu ids in the query and body.
  - No "zulu" in any answer. The exception is a 404, or a 400 saying "no such ...", that repeats what was sent.
  - Refused routes give the plain 403.
  - No stored change, and no graph write, is made through a zulu id.
- **The control.** `test_the_same_walk_lets_an_unlimited_user_see_zulu` runs as an unlimited operator on the same fixture and sees zulu where the walk looks: alarms, the calendar, faults, dashboards, tagging, the write audit, tariffs, the pickers. So the walk's silence is the scoping, not an empty fixture. This is how the walk is shown to catch a leak.
- **The mutation check was refused and not run.** A temporary edit to `access.scope` to make the tests fail on purpose was refused by the session's permission check. Per instruction, no edit to src was made to show a failure, by any route.
- **One test per route family:** Haystack, alarms and mutes, faults/KPIs/energy, dashboards and reports, calcs and Explain, records and ingest, writes and schedules, tagging, the refused routes, users, keys and admins.

## Part 3: the audit of administration and auth

Two bounded tables, both newest 10,000 rows (`throttle.KEEP`), both admin only:

| Route | Table | What is in it |
|---|---|---|
| `GET /auth/audit?limit=` | `auth_audit` (existed) | sign-ins ok and failed (who, address, how: UI, SCRAM, password change, external), throttling, bad tokens; now also **sign-outs** and **own password changes** |
| `GET /auth/changes?limit=` | `access_audit` (new) | user created, changed, password reset, deleted; **sites changed**; API key created and revoked; code granted and taken away (part 4). Each with who, from where, and before and after |

- `limit` is 1 to 1000, default 200.
- Before and after hold only the fields that changed (a PATCH), or the whole record (a create or delete). They never hold a password, a one-time password, a password hash or a key. A one-time password shows as `"one_time_password": true`.
- A refused change (409 last admin, 400) is not recorded as made. A revoke of a key already revoked adds no row.
- The CLI's `create-admin` and `api-key create|revoke` record with actor `command line`. `/auth/setup` records the first admin with actor `first-run setup`.
- The Users view has an "Audit" section that shows both, newest first, loaded when it is opened.
- Not recorded: reads, and refusals of admin routes to non-admins. The write audit and the connector audit stay where they were.

Tests: `tests/test_single_users.py` (sign-ins, failures and sign-outs with who and where; user changes with before and after and no secrets; refused changes not recorded; key create and revoke; admin only and bounded). `tests/test_single_site_access.py` checks that a scope change is recorded as `sites changed`.

## Part 4: saving code is its own grant

- `users.code`: a per-user grant, off by default, set with `PATCH /auth/users/<id> {code: true|false}`. Only an admin **who holds the grant** may give it; any admin may take it away. Without that rule any admin could grant themself, and the grant would be only a marker. Each change is in `/auth/changes` as `code granted` or `code taken away`, and it ends the user's sessions like any change.
- Only an admin can hold it. Giving it to a viewer or operator is a 400. A demotion clears it, and promoting the user to admin again does not bring it back.
- **Needs admin AND the grant** (`app.require_code`, 403 "needs the code grant" otherwise):

| Route | Why |
|---|---|
| `POST /calcs` | saves a calc's expression (a new calc, or a new version) |
| `POST /calcs/<n>/versions/<v>/accept\|reject\|rollback` | makes a version's expression live, or puts an old one back |
| `POST /calcs/deleted/<n>/restore` | puts a deleted calc's expression back |
| `POST /rules` | saves rule code |
| `POST /rules/to-calcs` | saves calc expressions made from rules |
| `POST /script/functions` | saves a function |
| `POST /jobs` | saves a job's code |

- **Stay at admin:**
  - Parameter tuning (`/calcs/<n>/params`).
  - Checks, judge-again, switching a calc on or off, `/calcs/bind` and `/calcs/test` (these store nothing).
  - Running and testing rules and jobs, and deleting anything.
  - The console (`/script/run`, `/script/axon`), which saves nothing.
  - **The shipped libraries** (`/calcs/library/<id>`, `/rules/library/<id>`, `/rules/packs/apply`). They install code that ships with Baler, picked by id; no one writes it here. That is a judgment call; it is one line each to move them over.
  - To split `/rules/to-calcs` from `/rules/history-test`, the route template `/rules/(to-calcs|history-test)` became two templates. Nothing was renamed.
- **API keys:**
  - A key made for a user (`user`) may save code while that user is an enabled admin with the grant.
  - An install-wide admin key (made for no user, which includes every key from before this item and every key from the `api-key create` CLI) may not. To script code changes, make a key for an admin who has the grant.
- **Who has it:**
  - **Upgrade.** An install from before this change gives the grant to every existing admin, once, when the column is added (`db._grant_code_to_existing_admins`, in the same transaction as the `ALTER`). Each one is recorded in `/auth/changes` as `code granted` by `upgrade`. Take it away under Users where it isn't wanted.
  - **New installs.** The install's first admin (`/auth/setup` or `create-admin`) has it, because there is no one else to give it. Every later user starts without it, a later admin included. A device account made first doesn't count.
- In the UI, the Users view has a "Code" column. For an admin it is a "may save code" checkbox, which asks for confirmation before changing.

Tests:
- `tests/test_single_users.py` (part 4 section):
  - an admin without the grant is refused, and the console isn't;
  - granting lets them save; taking it away refuses again; both are audited;
  - the grant is for admins only, and goes with a demotion;
  - a key for an admin with the grant may save, and an install-wide admin key may not;
  - the first admin has the grant and later ones don't;
  - the upgrade grants existing admins once, and records it.
- `tests/test_single_routes.py`: the ACCESS table has a new least level, `code`, and is walked with an admin with the grant, an admin without it, an install-wide admin key, and a key for the admin who has it.
- `tests/test_single_roles.py`: every code route refuses a viewer, an operator, an admin without the grant, and an install-wide admin key.

## Part 5: per-site device MQTT prefixes

`mqtt.TopicAcl.topic_filtering`, for publish and subscribe alike:

| Who | Under `fbf/` (ingest) | Records its tags may name (part 6) | Under `cmd/` (Windrow's commands) |
|---|---|---|---|
| a device account `name@site` | `fbf/<site>/...` only (`fbf/#`, `fbf/+/...` and other sites refused) | none on another Site: an `equip/<id>/tags` id, equipRef or siteRef on a Site that isn't its own is refused and counted against the account. Unplaced or unknown: taken | `cmd/<site>/...` only (as before) |
| a device account with no `@` (install-wide) | anywhere, **only while the graph has at most one Site**; refused otherwise | any (as before) | `cmd/<name>/...` (as before) |
| anonymous (loopback binds only) | anywhere (as before: trusted like the host) | any (as before) | anywhere (as before) |
| the broker's internal client | anywhere | any | anywhere |

A last will is held to the same columns: a CONNECT whose will the account may not publish is refused (part 6).

- `Bridge.one_site()` counts `brick:Site` records in the graph. It counts again only when the graph's generation changes, off the broker's event loop.
- The site in the topic is matched exactly against the part of the account name after the `@`. Baler's own managed Windrow already uses `windrow@<site>` and publishes under `fbf/<site>/`, so it is unaffected.
- **Fixing a refused device account.** A gateway or Windrow whose account has no `@` (for example `hospital-a`) and that stops delivering readings once a second site exists:
  1. Create a device account per site it publishes for, named `<name>@<site>`, where `<site>` is the first topic level after `fbf/`. For example, use `POST /auth/users {"email": "windrow@hospital-a", "role": "device", "password": ...}` or the Users view.
  2. Point the gateway at it.
  3. Delete the old account. A gateway publishing for several sites needs one connection per site.
- The broker drops a refused publish: the reading never arrives. Whether the client is told depends on the broker library's MQTT version handling, so check the node's data, not the gateway's log.
- Test: `tests/test_single_mqtt.py`.
  - `test_today_a_device_publishes_another_sites_readings_a_finding_for_item_8` is now `test_a_device_cannot_publish_another_sites_readings`. Over a real broker, site-b's reading is dropped and site-a's is stored. It also checks the ACL topic by topic for publish and subscribe.
  - Two new tests cover a device named without a site: allowed with 0 or 1 sites and refused with 2, and refused as soon as a second site appears.

## Part 6: ingest knows who published, and holds a site's device to its site's records

Part 5's ACL sees topics, not payloads. A site's device publishing `fbf/<its site>/equip/<haystack id>/tags`,
or a point's tags with `equipRef`/`siteRef`, wrote to `urn:equip:haystack:<id>`, a URI shared by the whole
install. So it could tag another site's equipment, or make its point a member of another site. Decided: option
(a), the publisher's site is carried into ingest. Haystack equipment URIs are not namespaced by site (option b),
so no stored id changes and reverting the commits is the whole of reverting it.

Part 6 came in two commits: the first, and the fixes from an independent review of it. Some of what the review
found had been there before part 6 (marked **before** below).

### Who published: the broker (`baler.single.mqtt`, `_broker_class`)

The fixes are a thin subclass of amqtt's `Broker` (`_broker_class`) plus Baler's own auth and ACL plugins
(`AccountsAuth`, `TopicAcl`). The subclass overrides three private methods of amqtt 0.12.2:
`_initialize_client_session` (amqtt's, copied, with the admission check added), `_authenticate` and
`_broadcast_message`. No amqtt file is edited in place: on Dec 23 all 90 files of the installed package
matched the hashes in its wheel's RECORD. amqtt is pinned to exactly `0.12.2` (pyproject's `mqtt` extra,
`docker/single-ft.Dockerfile`; `docker/single.Dockerfile` installs `.[single,mqtt]`). **An amqtt upgrade must
pass `tests/test_single_mqtt_broker_regressions.py`**, which runs every one of these regressions against the
real broker.

**amqtt 0.12.2's own defects**, found here, for reporting upstream if wanted (nothing has been filed). The line
numbers are in `amqtt/broker.py`:
1. `_initialize_client_session` (~615-635): a CONNECT with `clean_session=0` and a client id the broker
   already has copies its will, username and password onto the cached session *before* authentication.
2. `_handle_client_session` (~669-695): the take-over of a live connection with that client id happens
   whether or not authentication passed. The refused session is also stored in `_sessions`, before the
   CONNACK. With (1), anyone who can reach the broker, without a password, can drop a client and have a will
   of their choosing sent as that client.
3. `_initialize_client_session` (~605-611): a `clean_session=1` CONNECT deletes the existing session with
   that id, its subscriptions and queued messages included, before authentication.
4. On an abnormal disconnect (~795-810), a last will is broadcast without `topic_filtering`, so the topic
   ACL never sees it. A will on a `$` topic is also sent: the [MQTT-4.7.2-1] check applies only to PUBLISH.
5. A persistent session is reused by whichever user next connects with its client id. Its subscriptions,
   checked by the ACL for the old user, and its queued messages go to the new one.
6. Because of (1), `session.username` isn't the authenticated user. A plugin that reads it in `topic_filtering`
   (as amqtt's own topic plugins do) can be shown an unauthenticated name while the old connection is live.
7. Not a defect, a limit: the `MESSAGE_BROADCAST`/`MESSAGE_RECEIVED` events carry only a client id, not the
   session, so a plugin can't tell who sent a message without looking the id up, and the id can change hands.

- **A CONNECT is authenticated before amqtt touches any cached session.** amqtt, for a CONNECT naming a client
  id it already has, copied the CONNECT's will, username and password onto that session, and deleted it for a
  clean CONNECT, *before* checking the password, then took the live connection over whether or not the
  password was right. So anyone who could reach the broker, without a password, could drop a device's
  connection and have a will of their choosing sent as that device (Windrow's client id is predictable:
  `windrow-<site>-<instance>`). Now `_initialize_client_session` (amqtt's, with this added) authenticates the
  CONNECT on its own new session first (`_admit`). A refused CONNECT gets "not authorized" and changes
  nothing. amqtt's own second `_authenticate` is answered from that, once per CONNECT; nothing else is let in.
- **The account.** `AccountsAuth` stamps the account it authenticated on the session (`baler_account`), as
  stored (`auth.normalize_email`: `Windrow@SITE-A` is `windrow@site-a`, under `fbf/site-a/`). The ACL, the
  envelope below and the refusal counts use that, never `session.username`.
- **A session belongs to the account that made it.** Another account naming its client id is refused while the
  session is connected (its in-flight messages would go out under the newcomer's name). When it isn't
  connected, the old session is discarded first: its subscriptions and queued messages go with it.
  **Before:** another site's device reconnecting with an offline persistent session's client id inherited its
  `cmd/<site>/#` subscription and the commands queued for it.
- **Last wills.** amqtt sends a will without asking the ACL. **Before:** `windrow@site-a` could set a will on
  `cmd/site-b/w/write`, drop its connection, and site-b's Windrow received the command (Windrow writes points
  on command). The first commit stopped this for `fbf/` at ingest only. Now a CONNECT whose will its account
  may not publish is refused, and everything a client's session sends (a will included) is checked against
  the ACL again before it is delivered. A will on a `$` topic is refused.
- **The envelope.** Each message under the ingest topic is delivered as before, and also handed to the
  internal subscriber on `$baler/ingest`, framed with the stamped account. The internal client doesn't
  subscribe to `fbf/#`. A device can't publish or subscribe there (amqtt refuses client publishes to `$`
  topics, and the ACL refuses it as outside `fbf/` and `cmd/`). Ingest asks the ACL again for the stamped account.
- **A clean CONNECT re-checks before deleting.** Between `_admit` and amqtt's delete of the old session for a
  clean CONNECT, another account's connection can register under the same id. It is checked again right
  before the delete, and refused if another account's session is live. There is no test: the window is an
  await inside the broker, and no client can hit it on demand.
- **The internal client's id is random per start.** **Before:** it was fixed (`baler-single-ingest`), and a
  clean CONNECT with it, unauthenticated, deleted its subscription before the password was checked: ingest
  stopped until a restart. The admission fix alone closes that; the random id as well.

### What ingest refuses (`tag_ingest.apply(..., site="fbf/<site>/")`, `tag_ingest._SiteGuard`)

For a tags message from a `name@site` account, the records it names are: the equipment of an
`.../equip/<id>/tags` topic, the equipment an `equipRef` links to (`urn:equip:haystack:<text>`, as the link
query resolves it), and the site a `siteRef` names (that, or the URI it spells).

Membership is the graph's, as access decides it:
- **The Sites a target is on:** Sites reaching it through `access.MEMBER` (hasPart, ^feeds, hasPoint; a Site is
  on itself). Equipment linked to a Site is that Site's whether or not it has points yet.
- **The device's Sites**, from its account's site name (`<site>` in `name@<site>`, the first topic level after
  `fbf/`, which is also Windrow's `--site-id`):
  - the Site whose Haystack id is the name (`urn:equip:haystack:<site>`: a site rec published or imported
    with that id);
  - a Site tagged `windrowSite` with the name. Set this on an imported Site whose id is something else (the
    record editor), the same tag Windrow puts on its equipment. A site's device can't set it: `windrowSite` and
    `windrowInstance` are left out of its Haystack-id equipment and point tags (`tag_ingest.ROUTE_TAGS`), and the
    message is counted as refused against it. The rest of the message is taken. Otherwise it could tag the only Site
    of a one-Site install, or an id an import later makes a Site, and own that Site once there were two. It could
    also reroute a record's point writes (`writes._route` follows these tags). Windrow's own connection inventory
    (`{prefix}/equip/tags`, keyed by its topic) still sets them. `mine()` still trusts the tag on a Site: it can't
    tell when or how a tag was written, and with device writes stripped only an admin, an import or an
    install-wide publisher can write it. A tag a device planted before this change stays, and an admin can
    remove it;
  - a Site holding equipment of the device's own connections (`urn:equip:fbf/<site>/...`), mapped there.
- A target on one or more Sites, none of them the device's, is refused. A target on no Site (unknown,
  unplaced) is taken, as is anything on an install with at most one Site.
- What a device publishes (points, tags, a siteRef's text) never puts an id on a Site. So a device can't
  claim another site's id ahead of it, and its own imported records are its own from the start. **The first
  commit got this wrong:** it judged by fbf/ points, so an imported site's own device was refused for its own
  records for ever (the refused link was what would have made them "own"), and a device could squat an id
  and have the real site's tags refused for ever.

A message naming anything outside is refused whole. It is counted in `stats["refused"]` (on `/health`,
public: the count only) and by account in `Bridge.refused`: up to 200 names, the rest as `(others)`. That is
`brokerRefused` on `GET /connectors`, for admins only, since it names every site's devices. It is logged with
the account's name (the first 20 per account).

When a site's device publishes an equip rec, it links its own site's points only, so another site's point that
named the id first doesn't join it.

Install-wide publishers (a device account with no `@`, anonymous loopback clients) go through the same handler
as before, unchecked. The scale profile's listener (mosquitto, `mqtt_listener`) doesn't know who published and is
unchanged.

**What it costs an install.** On an install with two or more Sites, a site's device may tag or link to a placed
record only when its Site is one of the device's: by id, by `windrowSite`, or by holding its mapped
connection equipment. Windrow strips `equipRef`/`siteRef` and publishes no Haystack-id equipment, so it is
unaffected. Windrow's will (its status topic under its own `cmd/<site>/`) is allowed.

### Tests

The ingest tests are in `tests/test_single_mqtt.py`. Every broker regression is in
`tests/test_single_mqtt_broker_regressions.py`, against the real broker. That covers the CONNECT, wills,
sessions, the ingest client, the envelope, the stamp and windrowSite, plus checks that Windrow and
install-wide publishers still work. An amqtt upgrade must pass that file. Tests, over the real broker
unless said:

Ingest:
- `test_a_device_cannot_tag_another_sites_equipment_by_haystack_id`: refused, counted as `{"windrow@site-a": 1}`;
  its own site's equipment takes the same message.
- `test_a_devices_point_cannot_join_another_sites_equipment_by_equipref`, `..._name_another_site_by_siteref`.
- `test_an_install_wide_publisher_still_links_anywhere_while_a_sites_device_is_refused`.
- `test_a_point_naming_equipment_before_it_exists_does_not_join_another_sites_equipment`.
- (unit, `tag_ingest.apply`) `test_a_sites_own_imported_records_are_its_own`,
  `test_a_site_named_otherwise_is_a_devices_by_its_windrowsite_tag`, `test_a_device_cannot_squat_another_sites_equipment_id`,
  `test_a_device_cannot_tag_another_sites_equipment_that_has_no_points_yet`.

The broker (`test_single_mqtt_broker_regressions.py`):
- `test_a_refused_connect_leaves_a_live_session_alone` (persistent victim and wrong password; clean victim and
  anonymous attacker).
- `test_the_ingest_client_cannot_be_reached_by_its_client_id`.
- `test_a_sites_device_cannot_leave_a_will_on_another_sites_command_tree`.
- `test_a_last_will_on_another_sites_topic_is_not_ingested`.
- `test_another_account_does_not_inherit_an_offline_persistent_session`.
- `test_another_account_cannot_take_over_a_live_session`.
- `test_a_client_cannot_reach_the_ingest_envelope_topic`.
- `test_the_acl_reads_the_authenticated_account_not_the_sessions_username` (unit).
- `test_a_device_account_is_taken_as_stored`.
- `test_refusals_are_counted_under_a_bounded_number_of_names` (unit, in `test_single_mqtt.py`).
- `test_a_device_cannot_plant_windrowsite_on_the_only_site_and_own_it_later`,
  `test_a_device_cannot_preplant_windrowsite_on_an_id_that_later_becomes_a_site`,
  `test_route_tags_from_a_device_are_counted_by_name_and_its_connection_still_sets_them`.
- Still working: `test_windrow_reconnecting_keeps_its_session_and_queued_commands`,
  `test_the_same_account_may_take_its_own_live_session_over`,
  `test_an_install_wide_device_and_anonymous_loopback_still_ingest`.
- `tests/test_single_connectors.py::test_settings_are_an_admins_and_checked`: `brokerRefused` for admins only.

Each fix's test fails against the code before that fix, run with `PYTHONPATH` at an unchanged checkout. The "still working" checks guard against the fixes breaking Windrow. The reconnect one also failed on the first part 6 commit, which didn't normalise the account name.

## Part 7: signed Windrow commands

Point writes and credentials must not rest on the broker's ACL alone. amqtt has delivered a last will its ACL
never checked, and a site's own device account may publish on its command topic anyway. So Baler signs every
command it sends on `cmd/<site>/<instance>/...`, and Windrow runs only what verifies. The format and the
routes are on the sign-in page ("Signed commands to Windrow") and in Windrow's `docs/command-channel.md`.

**Baler** (branch sn-signcmd):
- `baler/command_sign.py`: format v1.
  - HMAC-SHA256 over a fixed prefix, the topic, site, instance, action, key id, counter and time (ms), then
    the canonical JSON body.
  - The command carries `sig` (`v`, `kid`, `ctr`, `ts`, `mac`).
- `baler/single/command_keys.py` and the `command_keys` table: one live key per (site, instance), with its
  counter.
  - The key is in the database file, like `meta.jwt_secret` and source passwords.
  - It is never in an answer after the one that issued it, never in `/health`, never logged. The audit
    names the key id.
- `point_write.Commander(signer=...)` signs and publishes under one lock, so counters go out in order.
  - With no live key the command is refused ("no command key") and nothing is published.
  - single-node always passes the signer, with or without the embedded broker.
- Enrolment, rotation and revocation:
  - `POST /auth/users {role: device, instance}` returns `command_key` with the one-time password.
  - `POST /writes/keys` issues a key or rotates it (the old key is revoked at once).
  - `POST /writes/keys/revoke` revokes the live key.
  - `GET /writes/keys` lists keys without the key itself. All of these routes are admin only.
  - Deleting the device account revokes its keys.
- The Windrow that Baler runs (`connectors.py`) gets its key in `device.json` (0600), next to its broker
  password, and receives it as `WINDROW_COMMAND_KEY`. When that file's key is no longer live, Baler issues a
  new one.

**Windrow** (branch baler-single-node):
- `windrow/command_auth.py`'s `Verifier` checks each command before dispatch.
  - MAC and key id are compared in constant time.
  - The counter must be above the last one accepted. That counter is kept per key id in
    `--command-state-file` and written (fsync, then rename) before the command runs.
  - `ts` must be within `--command-max-age` (60 s) in the past and 30 s in the future.
- A refused command runs nothing.
  - Windrow answers it on `.../result` with `refused: unsigned|bad_mac|replayed|stale|no_key`.
  - Refusals are counted by reason in the heartbeat (`commands_refused`).
  - Each refusal is logged with the topic, action, key id and counter, without the key.
- `main()` always installs the verifier. With no key, everything is refused unless
  `--allow-unsigned-commands` / `WINDROW_ALLOW_UNSIGNED_COMMANDS=1` is set (documented as a transition
  opt-out).
- `sig` is an envelope field, so handlers never see it.

### Tests

Fails-before runs used the same new test files with `PYTHONPATH` at an unchanged checkout: Baler 6a3896e (a
detached worktree) and Windrow a4d4559.

- `tests/test_single_writes_windrow.py::test_windrow_runs_only_what_baler_signed` (real Windrow, real
  broker). It uses `windrow@site-a`'s own ACL rights to send:
  - a last will planted on `cmd/site-a/w1/point-write`;
  - a direct unsigned publish;
  - a replay of Baler's own signed write;
  - a stale command;
  - a command signed with site-b's key.

  Each is refused by reason, and the controller keeps Baler's signed 65. Against Windrow a4d4559, the planted
  will wrote 50 to the controller (`{'ok': True, ... 'present_value': 50.0, 'request_id': 'will-1'}`).
- `tests/test_single_signed_commands.py`. Its verifier is written from the documented format, and it shares a
  test vector with Windrow's tests.
  - The format matches the vector.
  - A command is signed for its instance with a rising counter.
  - Another site's key doesn't verify.
  - After rotation the old key fails, and no key appears in a list or in `/health`.
  - A revoked instance is sent nothing.
  - Key routes are admin only.
  - Enrolment issues the key once, and deleting the account revokes it.

  All 7 fail on 6a3896e: unsigned commands (`_verify(None, ...)`), 404 on `/writes/keys`, no `command_key`.
- `tests/test_single_routes.py`: the three key routes, admin only.
- Windrow `tests/test_command_auth.py` (11 tests): the vector, valid runs, unsigned, replayed (also after a
  restart), stale and future, another site's key, another instance or topic, a tampered body, the old key
  after rotation, no key, opt-out, the log without the key, `sig` not passed to handlers, the key read from
  `WINDROW_COMMAND_KEY`. All 11 fail on a4d4559, where `windrow.command_auth` doesn't exist.

### Review of part 7, and what came of it

Each fix has a test. Each test fails against the parent commit's source, unpacked with `git archive` (Baler
ab410ad, Windrow 02e8116) and used through `PYTHONPATH`.

- **HIGH: `windrow.haystack_source` ran `point_write` unsigned.** It is a second command handler on
  `cmd/<site>/<instance>/#`.
  - Fix: it now takes the same `Verifier`, built from the same options (`command_auth.add_args`), with its
    own counter file (`windrow-haystack-command-counter.json`). It refuses everything with no key, and skips
    its own echoed results.
  - Tests: Windrow `tests/test_haystack_source_commands.py`. These need openhay, so they run with Baler's
    venv.
- **The counter is now `max(stored + 1, now_ms)`.** Before, restoring from an older backup (or any counter
  rollback) left Windrow refusing every command as replayed until the counter caught up.
  - Test: `test_a_restored_database_still_signs_above_what_windrow_accepted`.
- **`baler.db`, its `-wal`/`-shm`, the backup archive and its `baler.db` member are now 0600.** They hold raw
  command keys and the session-signing key. A restore sets the restored file to 0600 too.
  - Test: `test_single_backup.py::test_the_database_the_archive_and_a_restore_are_owner_only`.
- **`Commander._on_message` matches a result to its command only on that instance's result topic.** Before,
  another site's device could answer a command by copying its id onto its own result topic.
  - Test: `test_point_write_commander.py::test_a_result_from_another_instance_does_not_answer_the_command`.
  - Results themselves are still not signed (below).
- **The Windrow counter file's edge cases:**
  - Missing at start: a command signed before the start is refused as `replayed`.
  - Corrupt: the file is moved aside as `<file>.corrupt-<ts>` and logged. Windrow keeps running and refuses
    every command (`bad_state`) until an operator deletes it. A restart doesn't clear it, and it never
    crash-loops.
  - The directory is fsynced after the rename.
  - `--command-max-skew` is now an option.
  - An unreadable key, or `WINDROW_COMMAND_KEY=revoked`, refuses everything as `no_key` rather than stopping
    the process.
- **`CommandKeys._check` refuses control characters and Unicode whitespace** in a site or instance.
  - Test: `test_a_site_or_instance_with_a_control_character_is_refused`.
- **Revocation at the device is documented, with tests.** On the sign-in page and in Windrow's
  `docs/command-channel.md`: a compromised key stays valid at the device until it is rotated there, followed
  by the operator steps.
  - Tests: `test_restarting_with_a_new_key_invalidates_the_old_one_at_the_device` (this held already on the
    parent) and `test_a_device_can_revoke_its_key_without_a_replacement`.
  - The managed Windrow's behaviour is documented: it keeps its old key until restarted, then is re-issued a
    key, so revoking it lasts until its next start.

**Re-review (2026-12):**
- **A corrupt counter file that can't be moved aside** used to let signed commands run. It is now `bad_state`
  until it is fixed and Windrow restarted.
- **A missing counter directory** used to crash at start, in a loop. The directory is now created. If it
  can't be, the result is `bad_state`, logged, with no exception.
- **Two processes on one counter file** would accept each other's replays. Windrow now holds an exclusive
  `flock` on `<file>.lock` for the life of the process, and the second process gets `bad_state` with a
  message naming the file.
- **The opt-out is now loud.** With `--allow-unsigned-commands`, Windrow logs a WARNING at start, from
  `windrow.api` and `windrow.haystack_source` both, since both build the `Verifier`. The heartbeat carries
  `allowUnsigned`.
- **Tests:** Windrow `tests/test_command_auth.py`, the last 8 tests. Each fails on 3a1939c.

### Left open
- **The compose / scale profile does not sign.** Known limitation; it fails closed. These senders still publish unsigned commands:
  - `haystack_api.py`'s default Commander (`pw.Commander()`, line 813);
  - `edges.py:160`;
  - `commissioning_api.py:2709`.

  A Windrow with a key refuses them. Nothing is switched to `--allow-unsigned-commands` to make them work.
  They need a key store there; the single-node `CommandKeys` is the model.
- **Out-of-order arrival.** Known limitation; it fails closed. The counter must strictly rise, so if two signed commands arrive out of order,
  the earlier one is refused as replayed. Baler publishes them in order, under one lock and on one client,
  so this needs a broker that reorders.
- **The opt-out bypasses `bad_state`.** With `--allow-unsigned-commands`, unsigned commands run even while the
  counter file is quarantined or unusable. That is by design and documented. The flag is off by default. When
  it is on, Windrow logs a WARNING at start and its heartbeat carries `"allowUnsigned": true`.
- **Rolling out.** An updated Windrow without a key refuses every command. An edge Windrow needs
  `WINDROW_COMMAND_KEY`, from `POST /writes/keys` or from re-enrolling. An older Windrow ignores `sig` and runs
  unsigned commands, so it is not protected until it is upgraded.
- **A key is a plain secret in the database file**, like the session-signing key. Whoever can read the file
  can sign commands.
- **Results and status are not signed.** Known limitation; it fails closed. Windrow's answers on `.../result`
  and `.../status` are still protected by the ACL alone. Baler takes a result only from the topic of the
  instance it commanded. A site's device could forge an outcome for its own site's commands, but it cannot
  make one run.
- **Queued commands.** A command the broker held while the site was offline is refused as stale on arrival.
  Baler has stopped waiting for its answer by then.

## Playwright check: `tests/e2e/single_ui_users.js`

Driven by `tests/test_single_ui_users.py`, which reuses the alpha/zulu fixture. The server binds 127.0.0.1 on the first free port of 8150–8159 (`BALER_E2E_PORTS` changes the range). Screenshots go to `$BALER_UI_SHOTS` at deviceScaleFactor 1. There are 16 checks:
- An admin adds a viewer limited to Alpha with a one-time password. The audit shows the creation and not the password.
- That viewer signs in, must replace the password, and then sees only Alpha: in the tree, on the page, and from Haystack `read`.
- An unlimited viewer sees both sites. They aren't shown Users, are sent elsewhere from `#users`, and get a 403 from `/auth/users`.

**What it found, now fixed.** The Points tree was loaded once per page and kept across sign-out, so the next user in the same tab was shown the previous user's sites. The server answered correctly; the page didn't ask again. Sign-out now resets the Points view, and empties the Users view (the user list, the audit, the site choices).

## Review of the whole diff (a fresh reviewer), and what came of it

Fixed, each with a test:
- `GET /calcs/<n>/runs` gave a limited user each run's error text, which names every failing target on any site, plus the install-wide target count. Now a limited caller gets `"failed"` and no counts. Test: `test_calcs_outputs_and_explain`, with an unlimited control.
- Any admin could give themself the code grant. Now only a holder may give it. Test: `test_only_an_admin_holding_the_grant_may_give_it`.
- A device account's site part wasn't checked: `x@+` could subscribe to `fbf/+/#`. Names are now checked when created: one plain topic level of letters, digits, `.`, `_` or `-`. The ACL refuses a malformed one too. Tests: `test_a_device_account_name_says_one_plain_site`, plus the ACL cases in the MQTT test.
- A limited user whose stored site list was empty or unreadable would have been read as every site by dashboards, energy and faults. It now fails closed (`narrow_sites` raises NotFound). No API path stores such a list. Test: `test_a_limited_user_whose_sites_are_unreadable_reaches_nothing`.

**Left open, stated:**
- ~~**MQTT tags can reach another site's equipment.**~~ Done in part 6: the broker tells ingest which account
  published, and a site's device's tags may name only its own Site's records. What part 6 leaves:
  - Equipment on no Site is anyone's to tag. A site's device can tag unplaced equipment that is really
    another site's, or link its point to it. If that equipment is then placed on another Site, the point
    becomes a member of it. Placing equipment on its Site (mapping, the record editor, an import) ends it.
  - A siteRef to a Site that doesn't exist yet is taken (it names nothing). If a Site with that id appears
    later, `siteRef==@id` filters match the stored text. Access (`SiteScope`) follows graph links, not that text.
  - A point naming an equipRef before the equipment exists, when an **install-wide** publisher later creates
    that equipment on another Site, is linked to it as before.
  - The scale profile (mosquitto, `mqtt_listener`) is unchanged: its listener can't tell who published.
- **A no-`@` device's subscription outlives the switch.** It subscribed to `fbf/#` while the install had one site, and it keeps receiving after a second site appears. The broker checks subscriptions only when they are made. Restarting the broker, or recreating the account as `name@site`, ends it.
- **409 on a taken key.** Creating a record with a key that is taken says so before the scope check. A tagging `equip` op naming another site's equipment is a 404, where an unknown id is accepted. Both tell a limited operator that an id exists, not what it holds.
- `not_judged` counts on `/faults` and `/rules` are install-wide numbers, not names.
- For a limited caller, `list_alarms` and `/writes/audit` filter in Python after reading without the SQL `LIMIT`. Correct, but a full scan on large tables.
