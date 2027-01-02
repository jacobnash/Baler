"""What the API reference (baler.single.api_docs) says of each area, and of each route whose module's own documentation
says nothing a customer can use. A module's documentation is written for whoever changes the code; this is written for
whoever calls the server. A route is keyed as api_docs._key spells it: its method, and its path with each id a *."""

AREAS = {
    "alarms": "Rules, and the alarms they open. A rule is a filter that finds points and a little Python that judges them.",
    "analysis": "Hunting and short cycling at one point: the verdict and the trend behind it.",
    "api_docs": "This reference.",
    "audit_log": "The audit: who did what, in one place, as a download, and sent to a log server.",
    "app": "Signing in, users, API keys, sessions, the server's health, and readings sent in or read back.",
    "calc_library": "Ready-made calculations to add and then change like any other.",
    "clinical": "Which units serve clinical rooms, and the energy and setback advice held back from them.",
    "calcs": "Calculations: points and KPIs worked out from other points, kept up to date, with every change recorded.",
    "connectors": "BACnet and Modbus devices, reached through the BACnet driver this server runs.",
    "dashboards": "Dashboards, and the reports made from them.",
    "edit": "Creating, changing and deleting sites, equipment and points, by hand or from a template.",
    "energy": "Energy use, tariffs, cost and weather-adjusted baselines, for one site or all of them.",
    "occupancy": "Records that a building was open on days its meter alone can't tell from a closure.",
    "savings": "A baseline comparison as a report to file, in energy and money.",
    "compare": "Every site against its own baseline at once, and yearly energy budgets.",
    "shutdown": "Whether each building shut down over a closure in its calendar.",
    "measured": "What a building does not measure.",
    "committee": "One printed page about the buildings for people who don't run them.",
    "evidence": "A point's record against its limits: each time it went outside them, the notes on it, and a page to print.",
    "exports": "Downloads in open formats: readings as CSV, and one site or everything as a zip file.",
    "faults": "Fault history: when each rule found a fault, on which equipment.",
    "fieldconn": "Connections that are read on a schedule: SQL, OPC UA, SNMP and oBIX.",
    "findings": "Findings: a fault being followed up, with an owner, a due date, a state and a history. Numbered per site.",
    "findings_export": "The findings log as a spreadsheet.",
    "findings_handoff": "Sending a finding to someone who has no account, as a link.",
    "findings_morning": "The Today page: what changed at a site since the last shift, and the notes left for the next one.",
    "history_load": "History kept by another system, loaded from a CSV file.",
    "findings_pdf": "The findings log as a PDF, with each finding's charts, and the logo printed on it.",
    "jobs": "Jobs: console code run on a schedule. The last 50 runs of each are kept.",
    "kpis": "KPIs over a period, by site and for all sites, against their goals.",
    "mutes": "Muting a fault for a while, with the reason.",
    "notify": "Who is told about alarms, by webhook or email, and after how long.",
    "person_access": "What one person still holds, and ending all of it.",
    "points_list": "Points made from a points list before any controller is connected, and matched to one when it is.",
    "rule_library": "Ready-made rules to add and then change like any other.",
    "rule_packs": "Ready-made rules grouped by equipment type, switched on together and run over the history already stored.",
    "script": "The Python console and its saved functions.",
    "security_page": "Each security control and its value, every port and destination, and where data is stored.",
    "site_calendar": "Each site's calendar: the holidays and closed days that energy baselines, tariffs and rules allow for.",
    "site_settings": "Settings that apply to the whole server. Each change is recorded.",
    "sources": "Other Haystack servers whose records and history are copied here on a schedule.",
    "system_page": "Backups, updates, disk space, and whether each part of the server is working.",
    "tagsuggest": "Tagging suggestions (experimental): what Baler proposes for a site, with its reasons.",
    "tagwork": "Tagging points and equipment. Every change can be previewed first and undone after.",
    "ui": "The web pages.",
    "weather": "Hourly outdoor temperature and humidity for each site that has coordinates, from Open-Meteo.",
    "writes": "Commands to points and controllers' schedules. Each is checked first and recorded.",
}

ROUTES = {
    "GET /docs/api.json": "This reference as JSON: [{area, summary, routes: [{method, path, text, described}]}]. No sign-in needed.",
    "GET /auth/changes": "Who changed which user, API key, site limit or permission to save code, from where, before and after; "
                         "newest first. ?limit= up to 1000, 200 unless given. Admins only.",
    "GET /docs/api": "This page: every route the server answers, by area. No sign-in needed.",
    # signing in, users and keys
    "GET /health": "Whether the server is running, its version, and counts of users, points and readings. No sign-in needed.",
    "GET /auth/setup": "{needsSetup, banner?}: needsSetup is true until the first admin is created; banner is the text an "
                       "admin set to show before sign-in (the setting login_banner). No sign-in needed.",
    "POST /auth/login": "{email, password}: sign in. The answer carries the token to send with every other request. After "
                        "several wrong passwords the next try has to wait.",
    "POST /auth/logout": "End this session. An API key is revoked by an admin instead.",
    "GET /auth/me": "Who is asking: the account or API key, its role and the sites it reaches.",
    "GET /auth/users": "Every account, with its role and sites. Admins only.",
    "DELETE /auth/users/*": "Delete an account. Admins only; the last admin can't be deleted.",
    "GET /auth/api-keys": "Every API key: its name, role, sites and expiry, never the key itself. Admins only.",
    "DELETE /auth/api-keys/*": "Revoke an API key at once. Admins only.",
    "GET /tls": "The server's HTTPS certificate: whom it names, its fingerprint and when it expires, with a warning from 30 "
                "days before. {\"https\": false} when the server has none. Admins only.",
    "GET /audit": "Who did what, newest first: sign-ins, accounts and keys, settings, records, commands, mutes, connectors and "
                  "calculations. ?kind= one of those (the answer lists them), ?who= part of a name, ?from= and ?to= dates, "
                  "?limit= up to 1000. Admins only.",
    "GET /audit.csv": "The same as a CSV file, with the same filters. Admins only.",
    "GET /audit/forwarding": "The log server new audit entries are sent to, and when the last was sent or failed. Set it with "
                             "PATCH /settings, {\"syslog\": {host, port, protocol}}. Admins only.",
    "POST /audit/forwarding/test": "Send one test message to the log server now. Admins only.",
    "GET /system": "The version, the last backup and tested restore, disk space, each background service, and how long data is "
                   "kept. Admins only.",
    "POST /system/update-check": "Ask GitHub for the newest release now: its number, notes and commit. Nothing about this server "
                                 "is sent, and Baler never asks by itself. Admins only.",
    "GET /auth/users/*/access": "What one person still holds: API keys, open sessions, repair links they sent or were sent (with "
                                "their expiry), and their last sign-in. Never a key, a link or a session id. Admins only.",
    "POST /auth/users/*/end-access": "End everything that person holds in one step: the account is disabled, its sessions end, its API "
                                     "keys are revoked and its repair links withdrawn. Refused for the last admin and for the last "
                                     "admin who may save code. Recorded. Admins only.",
    "GET /security": "Each security control with its value, every port with its direction, what is listening and connected now, every "
                     "destination this server can call out to, and where data is stored. No secret is in it. Admins only.",
    "GET /security.csv": "The same as a CSV file. Admins only.",
    "GET /writes/in-hand": "What has been left in hand, by site: each point held at a manual priority, with its value, since when, and "
                           "who by where that is known. reporting is how many of the site's points say what is commanding them.",
    # readings
    "POST /ingest/ingest": "The same as POST /ingest.",
    "GET /ingest/history": "A point's readings, [{ts, value}], from start up to end, all in epoch seconds. If a calculated "
                           "point's figures aren't trusted, the X-Baler-Not-Trusted header says why.",
    "DELETE /ingest/history": "Delete one stored reading: ?point=&ts=&reason=. Admins only. Who deleted it, its value and the "
                              "reason are recorded (GET /auth/changes).",
    # rules and alarms
    "GET /alarms": "The alarms: open ones, or all of them. An open alarm on a data feed that has stopped says which feed, "
                   "so the page can show them as one entry.",
    "POST /alarms/*/ack": "Acknowledge an alarm. Operators and admins.",
    "GET /rules": "Every rule.",
    "POST /rules": "{name, filter, code, severity, enabled, cost_per_hour, id?}: create a rule, or change the one with that "
                   "id. Admins who may save code.",
    "DELETE /rules/*": "Delete a rule. Admins only.",
    "POST /rules/*/test": "Judge the points now and answer with the result; no alarm changes. Admins only.",
    "POST /rules/*/run": "Judge the points now, opening and clearing alarms. Admins only.",
    "POST /rules/*/backfill": "{days} or {start, end}: run the rule over past history and keep the faults it finds. Admins only.",
    "POST /rules/history-test": "{filter, code, days | start, end | all}: try an unsaved rule over past history, by unit with each fault period and a chart; {filter, extent: true}: how far back its points' history goes. Nothing is kept. Admins who may save code.",
    "POST /rules/to-calcs": "Turn rules into calculations that keep their fault periods. Admins who may save code.",
    "GET /analysis/oscillation": "Whether a point hunts (swings steadily) over a period, with each episode in words, the trend "
                                 "and its spectrum.",
    "GET /analysis/cycling": "Whether equipment starts and stops too often over a period. min_on and min_off are the shortest "
                             "acceptable runs and stops, in seconds; per_hour is the most starts in an hour.",
    "GET /faults": "The faults found over a period, by rule and equipment, for the sites or equipment named.",
    "POST /calcs": "Create a calculation, or a new version of one ({id, ...}). Admins who may save code.",
    "POST /calcs/deleted/*/restore": "Bring back a deleted calculation. Admins who may save code.",
    "POST /calcs/*/versions/*/accept": "Make a waiting version the current one. One with steps not judged needs override and a "
                                       "reason. Admins who may save code.",
    "POST /calcs/*/versions/*/reject": "Drop a waiting version. Admins who may save code.",
    "POST /calcs/*/versions/*/rollback": "Bring back an old version: it is worked out again and waits to be accepted. Admins who may "
                                         "save code.",
    "POST /calcs/*/check": "{target}: work out one target in full, to see how far back the calculation reaches. Admins only.",
    "GET /calcs/*/versions/*/code": "One version of a calculation as text; with against=<another version>, the lines that differ. "
                                    "Operators and admins.",
    "GET /calcs/*/removal": "What deleting a calculation would take with it, and what still reads it. Admins only.",
    "POST /calcs/*/switch": "{on: true or false, reason}: turn a calculation on or off. Admins only.",
    "GET /kpis/peak": "The highest demand of all the sites together: their demand added up at each moment.",
    # findings and the Today page
    "POST /findings": "{rule_id, equip} to raise a finding from a fault, or {equip, title, ...} to raise one by hand. "
                      "Operators and admins.",
    "GET /findings/*": "One finding, with its evidence and history.",
    "GET /findings": "?state, site, kind; rule, outcome, from, to (the ones a rule's count on Alarms is of); reason (only "
                     "those closed as won't fix for it): the findings at the sites you reach.",
    "PATCH /findings/*": "Change any of class, owner_name, owner_email, owner_phone, due, action, measure and work_order. "
                         "Operators and admins.",
    "POST /findings/*/ack": "Acknowledge a new finding. Operators and admins.",
    "POST /findings/*/assign": "{owner_name, owner_email or owner_phone, due?}: give the finding an owner. Operators and admins.",
    "POST /findings/*/fixed": "{done, found?, by?, cause?, actual_cost?}: report the repair. Baler then watches whether the fault "
                              "stays clear. Operators and admins.",
    "POST /findings/*/verify": "Confirm the repair, once the data shows the fault stayed clear. Operators and admins.",
    "POST /findings/*/wontfix": "{reason}: close the finding without a repair. A health and safety finding needs an admin.",
    "POST /findings/*/reopen": "{note}: reopen a finding that was closed without a repair, saying why. Operators and admins.",
    "POST /findings/*/snooze": "{until}: set the finding aside until a date, a year away at most. Never a health and safety "
                               "finding. Operators and admins.",
    "POST /findings/*/unsnooze": "End a snooze early. Operators and admins.",
    "POST /findings/*/claims/*/confirm": "Accept the answer the person with the finding's link gave: the finding closes "
                                         "as won't fix with that reason. Operators and admins.",
    "POST /findings/*/claims/*/reject": "{note}: turn the answer down, with a note the link's page shows them. The "
                                        "finding stays open. Operators and admins.",
    "POST /findings/*/recompute": "Add a new dated copy of the evidence beside the first one, once an hour at most. Operators "
                                  "and admins.",
    "POST /findings/bulk": "{ids, action, ...}: acknowledge, assign, snooze or close as won't fix up to 200 findings at once, "
                           "each as its own action takes it (not a duplicate, nor a repair report). Answers which were "
                           "done and which refused, with why. Operators and admins.",
    "GET /findings/by-rule": "?days=90: per rule and site, the findings it raised over the past days and how they ended "
                             "(confirmed fixed, false finding, by design or accepted, open), for the sites you reach; "
                             "and, under withheld, each energy or setback rule held back from units that serve "
                             "clinical rooms: on how many of your units, and why.",
    "GET /findings/by-unit": "?equip=: one unit's past faults and repairs, newest first: when each fault came and "
                             "ended, what was found and done and whether the repair held, the notes left on them, and "
                             "how often each fault came and the most days in a row it was on. Only the findings you "
                             "may open; those from rules withheld on the unit since it was marked as serving clinical "
                             "rooms are left out, and how many is said (withheld).",
    "GET /findings/export.xlsx": "The findings log as a spreadsheet, for the sites you reach.",
    "GET /findings/export.pdf": "The findings log as a PDF, for the sites you reach.",
    "GET /findings/logo": "The logo printed on the PDF.",
    "POST /findings/logo": "{png: base64}: set the logo printed on the PDF. A PNG of at most 300 KB and 600 pixels. Admins only.",
    "DELETE /findings/logo": "Remove the logo printed on the PDF. Admins only.",
    "GET /f/*": "The page a finding's link opens, for someone with no account. Opening it changes nothing. "
                "Outside the building's network an admin's setting decides: it is refused (the default), it leads to signing in, "
                "or it opens there too.",
    "POST /f/*/ack": "The person with the link has seen the finding: a new one is acknowledged. Open where the page is.",
    "POST /f/*/fixed": "{done, found?}: the repair, reported from that page, as a form or JSON. Open where the page is.",
    "POST /f/*/claim": "{answer, note}: the person with the link says it is not a fault, by design, or a bad sensor. The "
                       "finding stays as it is until someone at the site confirms. Open where the page is.",
    "POST /f/*/note": "{note}: a later note from the person with the link, once a repair is reported and until the finding "
                      "closes, kept on its history. Open where the page is.",
    "GET /findings/*/links": "The links made for a finding: to whom, when and what each one's email did, never the links "
                             "themselves. Operators and admins.",
    "GET /findings/*/links/*/message": "One working link's address and the text sent with it, to copy again. Operators and "
                                       "admins of its site. Not for a finding withheld since its unit was marked as "
                                       "serving clinical rooms: its text carries advice no longer given.",
    "POST /findings/*/links/*/revoke": "Stop a link working. Operators and admins.",
    "POST /findings/*/send": "{name, email, due?, note?}: assign the finding and email its link to that person. Operators and admins. "
                             "A finding withheld since its unit was marked as serving clinical rooms is not sent.",
    "GET /morning": "A site's Today page as data, with each data feed that has stopped there and what waits on it. With "
                    "site=all: the last shift across every site you may see, site by site.",
    "GET /morning/notes": "A site's shift notes, dismissed ones too.",
    "POST /morning/notes": "{site, text}: leave a note for the next shift. site can be all: a note every site shows, for an operator or admin who may see every site.",
    "POST /morning/notes/*/dismiss": "Take a shift note off the Today page. Operators and admins.",
    "POST /periods/*/mute": "{reason, until}: mute a fault until a time (ISO, or epoch milliseconds). Operators and admins.",
    # dashboards, energy, calendar, weather
    "GET /dashboards": "Every dashboard.",
    "POST /dashboards": "{name, scope, range, tiles, report_schedule, report_to, id?}: create a dashboard, or change the one with "
                        "that id. Operators and admins.",
    "GET /dashboards/*": "One dashboard, as it is set up.",
    "DELETE /dashboards/*": "Delete a dashboard. Operators and admins.",
    "GET /dashboards/_/choices": "The sites and equipment a dashboard can show.",
    "GET /dashboards/_/kpis": "The KPIs a dashboard can show.",
    "GET /energy/tariffs": "Every tariff you may see.",
    "POST /energy/tariffs": "Create a tariff, or change the one with that id. Admins only.",
    "DELETE /energy/tariffs/*": "Delete a tariff. Admins only.",
    "POST /energy/sites": "{site, tariff_id}: choose a site's tariff; null for none. Admins only.",
    "POST /energy/limits": "{site, cv_rmse_pct, nmbe_pct, source, reason}: the model-fit limits a site's programme requires of its "
                           "baselines, and the document they are from; both limits null for the defaults. Admins only.",
    "GET /energy/baseline": "A site's use over a period against what its baseline period and the weather predict.",
    "GET /energy/open": "The days a building was confirmed open and occupied, for one site (?site=) or all you reach.",
    "POST /energy/open": "{site, from, to?, note}: record that a building was open and occupied, so its baseline doesn't take a deep "
                         "saving for a closure. Dates are YYYY-MM-DD, both included, and over. Admins only.",
    "DELETE /energy/open/*": "Delete a record that a building was open. Admins only.",
    "GET /reports/savings": "One site's baseline comparison (?site=, ?baseline=, ?range=) as a page to print, with its money, method, "
                            "adjustments and every day's inputs; ?format=csv for the same as a file.",
    "GET /energy/compare": "Every chosen site (?sites=) over a period (?range=) against its own baseline (?baseline=), the most over it first; "
                           "a result that isn't reliable is listed with why, not ranked.",
    "GET /energy/budget": "Each chosen site's energy budget for a calendar year (?year=), and its use so far in it.",
    "POST /energy/budget": "{site, year, kwh, cost}: a site's energy budget for a calendar year, in kWh, money or both; both null removes "
                           "it. Admins only.",
    "GET /energy/shutdown": "Whether each chosen site shut down on its calendar's closed days between two dates (?from=, ?to=), what the "
                            "difference cost, and the units and findings that kept on. Units serving clinical rooms are "
                            "never named, nor their findings; how many were left out is said (left_out).",
    "GET /energy/measured": "The common measurements one site (?site=) lacks for its building type, and which energy its figures leave out.",
    "GET /calendar": "The calendar entries, for one site (?site=) or all you reach.",
    "POST /calendar": "{site, from, to?, kind: closed or holiday, label?}, or a list of them: add entries. Dates are "
                      "YYYY-MM-DD, both included. Operators and admins, for the sites they reach.",
    "DELETE /calendar/*": "Delete a calendar entry. Operators and admins, for the sites they reach.",
    "POST /weather/sites": "{site, lat, lon, units: metric or imperial}: set where a site's weather is read for. Admins only.",
    "DELETE /weather/sites/*": "Stop reading weather for a site. Admins only.",
    "POST /weather/sync": "{site?, start?}: read the weather now. Admins only.",
    # jobs, console, notifications, settings, sources
    "GET /jobs": "Every job, with its last run.",
    "POST /jobs": "{name, code, schedule, enabled, id?}: create a job, or change the one with that id. Admins who may save code.",
    "DELETE /jobs/*": "Delete a job. Admins only.",
    "POST /jobs/*/run": "Run a job now. Admins only.",
    "GET /jobs/*/runs": "A job's last runs: when, how long and the result.",
    "POST /script/run": "{code, format: full or summary}: run Python against the live data and answer with the result. Admins who may save code.",
    "POST /script/axon": "{axon} -> {python, status: converted, partial or failed, unmapped, error}: the same expression in Python; "
                         "unmapped names the functions left to convert by hand. Nothing is run. Admins only.",
    "GET /script/confinement": "Which limits on what saved code can do are active here, and why any is not. Admins only.",
    "GET /script/functions": "The saved functions.",
    "POST /script/functions": "{name, code, doc}: save a function for the console, jobs and rules. Admins who may save code.",
    "DELETE /script/functions/*": "Delete a saved function. Admins only.",
    "GET /notify/targets": "Who is told about alarms. Admins only.",
    "POST /notify/targets": "{name, kind: webhook or email, target, min_severity, delay_min, on_clear, enabled, id?}: add someone to "
                            "tell, or change the one with that id. Admins only.",
    "DELETE /notify/targets/*": "Stop telling this one. Admins only.",
    "POST /notify/targets/*/test": "Send a test message. Admins only.",
    "GET /notify/log": "The messages sent, and any that failed. Admins only.",
    "PATCH /settings": "{key: value, ..., reason?}: change settings. Admins only; each change is recorded.",
    "GET /sources": "Every source, with its last run; never its password. Admins only.",
    "POST /sources": "{name, url, username, password, point_filter?, equip_filter?, since?, schedule?, enabled?, overlap_s?, "
                     "recheck_days?}: add a source, or change the one of that name. Admins only.",
    "POST /sources/test": "The same body: sign in there and say what it is and how many points this user sees. Keeps nothing. Admins only.",
    "GET /points/list": "The points made from a points list, and whether a controller has been connected to each. ?site= or ?point= narrows it.",
    "POST /points/list": "{file, csv, site, dry_run?}: make equipment and points from a CSV points list, before any controller is "
                         "connected. dry_run (the default) only says what would be made and which rows are refused. Operators and admins.",
    "POST /points/list/match": "{equip, objects: [{object_identifier, name, units}]}: which of a controller's objects is which listed "
                               "point of that equipment, and why the rest are not matched. Changes nothing. Operators and admins.",
    "GET /history/loads": "The history loaded from files, newest first: file, point, period, readings and time zone. ?point= for one.",
    "POST /history/loads": "{file, csv, site?, tz?, dates?, dry_run?}: history from a CSV file onto points already here. dry_run "
                           "(the default) says what matched, the period and the gaps; readings held already are never changed. Admins only.",
    "DELETE /sources/*": "Remove a source. Admins only.",
    "POST /sources/*/run": "Read a source now. Admins only.",
    # connectors
    "POST /connectors/bacnet": "{enabled, address, site, foreign, ttl, network}: turn BACnet and Modbus on or off, and choose the "
                               "network interface. Admins only.",
    "POST /connectors/sources": "{id?, kind, name, settings, secrets?, schedule?, enabled?}: add a connection, or change the one with "
                                "that id. Admins only.",
    "DELETE /connectors/sources/*": "Remove a connection. Admins only.",
    "GET /connectors/bacnet/api/status": "The BACnet driver's state: its connections, devices and last error. Operators and admins.",
    "GET /connectors/bacnet/api/bacnet/network": "The BACnet network the BACnet driver is on. Operators and admins.",
    "GET /connectors/bacnet/api/announced": "The devices that announced themselves. Operators and admins.",
    "GET /connectors/bacnet/api/devices": "The known devices, with the status of each. Operators and admins.",
    "PATCH /connectors/bacnet/api/devices/*": "Change a device's status. Admins only.",
    "POST /connectors/bacnet/api/discover": "Look for BACnet devices. Admins only.",
    "POST /connectors/bacnet/api/discover/routers": "Look for BACnet routers and the networks behind them. Admins only.",
    "POST /connectors/bacnet/api/learn": "Read which points a BACnet device has. Admins only.",
    "POST /connectors/bacnet/api/schedules": "Read a BACnet device's schedules. Admins only.",
    "GET /connectors/bacnet/api/jobs": "The searches and reads running in the background. Operators and admins.",
    "POST /connectors/bacnet/api/jobs": "Start a search or read in the background. Admins only.",
    "GET /connectors/bacnet/api/jobs/*": "One background search or read, and its result. Operators and admins.",
    "GET /connectors/bacnet/api/connections": "The BACnet connections. Operators and admins.",
    "POST /connectors/bacnet/api/connections": "Add a BACnet connection. Admins only.",
    "PATCH /connectors/bacnet/api/connections/*": "Change a BACnet connection. Admins only.",
    "DELETE /connectors/bacnet/api/connections/*": "Remove a BACnet connection. Admins only.",
    "PATCH /connectors/bacnet/api/connections/*/credential": "Change the credential a BACnet connection uses. Admins only.",
    "GET /connectors/bacnet/api/connections/*/alarms": "The alarms the device itself holds. Operators and admins.",
    "GET /connectors/bacnet/api/connections/*/schedules": "The device's own schedules. Operators and admins.",
    "GET /connectors/bacnet/api/modbus/connections": "The Modbus connections. Operators and admins.",
    "POST /connectors/bacnet/api/modbus/connections": "Add a Modbus connection. Admins only.",
    "PATCH /connectors/bacnet/api/modbus/connections/*": "Change a Modbus connection. Admins only.",
    "DELETE /connectors/bacnet/api/modbus/connections/*": "Remove a Modbus connection. Admins only.",
    "PATCH /connectors/bacnet/api/modbus/connections/*/credential": "Change the credential a Modbus connection uses. Admins only.",
    "POST /connectors/bacnet/api/modbus/discover": "Look for Modbus devices. Admins only.",
    "POST /connectors/bacnet/api/modbus/test-read": "Read a Modbus register once, to check its settings. Admins only.",
    **{f"{m} /connectors/bacnet/api/write": "Always refused. Send commands with POST /writes, which checks and records them."
       for m in ("POST", "PATCH", "DELETE")},
    # records, tagging, pages, commands
    "GET /records/clinical": "?id=: for a unit, the room it serves (set with PATCH /records, tag clinical: one of the "
                             "room types listed, or no tag for not clinical), why it counts as clinical and the energy "
                             "and setback rules held back from it; for a site, how many of its units are marked and "
                             "whether it looks like a hospital with none marked. Only records you may see.",
    "GET /records/search": "?q=: the records you may see whose name holds every word, in any order and case; when there are none, "
                           "points and equipment tagged as that kind. The first 8 different words are read. "
                           "{rows, more, by: name or kind, none: what was searched, when nothing was found}.",
    "DELETE /records/templates/*": "Delete a saved equipment template. Operators and admins.",
    "GET /tagging/saved-templates": "The saved tagging templates: for a type of equipment, which point names get which tags.",
    "POST /tagging/saved-templates": "{name, type, rows: [{match, markers}]}: save one; {name, delete: true}: delete it. Operators "
                                     "and admins.",
    "POST /tagging/move": "{site, match, equip, dry_run}: put the points whose names match on a piece of equipment. equip "
                          "is its id, or \"none\" to take them off theirs; or leave it out and have the pattern name it: in "
                          "\"<equip> Zone Temp\", <equip> captures the equipment's name. Operators and admins.",
    "GET /tagging/workbench": "What Baler proposes for a site: equipment, links, point tags and corrections, each with its "
                              "reasons, and questions where it isn't sure.",
    "GET /tagging/csv": "The site's equipment and points as a CSV table to edit.",
    "GET /tagging/export": "One session's changes as a file, to apply to another copy of the model.",
    "POST /tagging/reapply": "{doc, dry_run}: apply the changes in such a file. dry_run only says what they would do. Operators "
                             "and admins.",
    "POST /tagging/preview": "{ops}: what a set of changes would do. Nothing is changed.",
    "GET /ui": "The web pages, and the files they are made of. No sign-in needed; the data on them does need it.",
    "GET /ui/.*": "The web pages, and the files they are made of. No sign-in needed; the data on them does need it.",
    "POST /writes": "{point, value, level: 8 unless given, minutes?, reason}: command a point. Operators and admins.",
    "POST /writes/default": "{point, value, reason, confirm?}: set the value a point falls back to when nothing commands it. "
                            "Admins only.",
    "GET /writes": "What Baler commands at a point, level by level, how it reaches the controller, and the past commands.",
    "POST /writes/sites": "{site, enabled?, high_levels?, life_safety?, operator_min?, operator_max?, reason}: change a site's command "
                          "settings. Admins only.",
    "POST /schedules": "{equip, object, weekly?, exceptions?, default?, minutes?, reason}: write a controller's schedule. Operators "
                       "and admins.",
    "GET /writes/sites": "Each site's command settings: whether commands are on, the range operators may use, and the "
                         "life-safety limits.",
    "GET /writes/keys": "Which connectors have a key for signing commands, never the keys. Admins only.",
    "POST /writes/keys": "{site, instance}: make a new signing key for that connector, shown in this answer only. The old one stops "
                         "at once. Admins only.",
    "POST /writes/keys/revoke": "{site, instance}: remove that connector's signing key. Baler then sends it no commands. Admins only.",
}
