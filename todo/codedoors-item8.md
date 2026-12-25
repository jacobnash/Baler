# Code doors, item 8 (b): what calc, rule and job code can reach (Dec 23)

Branch `sn-codedoors`, from single-node ba4dba6. Part (a), saving code as its own permission, is separate work.

## What changed

Calcs, rules, jobs and dashboard tiles (and the saved functions they call) now run in a **sandboxed worker**
(`baler.single.sandbox`, `runner.py --sandbox`). The console (`POST /script/run`, admin-only) keeps a worker
like before: the server's environment and directory, network on. Exploring data needs it.

Every caller of `app.console.run` gets the sandbox by default (`sandboxed=True`); only the console's route
asks for `sandboxed=False`. Two warm pools: `BALER_SCRIPT_WORKERS` sandboxed workers, and one console worker
kept warm once the console has been used.

1. **A scrubbed environment.** An allowlist (`sandbox.ENV_KEEP`): the interpreter's settings, the allocator
   (`LD_PRELOAD`, jemalloc in the image), locale, thread counts and `BALER_SCRIPT_MEM_MB`/`_CPU_S`/
   `_FT_RESERVE_MB`. `PYTHONPATH` is made absolute, with this server's own `src` first. `TMPDIR`, `TEMP`, `TMP`
   and `HOME` are the worker's own directory.
   - User-site packages (`pip install --user`) stay on its path.
   - On Windows, `PATH` is kept, because DLLs are found on it.
   - Inside its namespace the worker is uid 65534 with no passwd entry, so `getpass.getuser()` fails there.
   - Before, with the image's environment plus three credentials (made-up values):
     `BALER_DATA BALER_HOST BALER_JWT_SECRET BALER_MQTT_HOST BALER_PORT BALER_SCRIPT_MEM_MB BALER_SMTP_PASSWORD
     BALER_SOURCES_KEY GPG_KEY HOME HOSTNAME LANG LD_PRELOAD PATH PYTHONDONTWRITEBYTECODE PYTHONUNBUFFERED
     PYTHON_SHA256 PYTHON_VERSION`.
   - After: `BALER_SCRIPT_MEM_MB HOME LANG LD_PRELOAD PYTHONDONTWRITEBYTECODE PYTHONPATH TEMP TMP TMPDIR`.
2. **Inputs in and results out over the pipe only.** This was already so: every place a worker touches data
   goes through a data call that the server answers (`script.Console._call`: `read_all`, `his_read`,
   `last_before`, `his_write`, `energy_inputs`, `calc_derive`, `derive_point`). The calc engine sends each
   calc's inputs in the job (`calc_engine._job`). None of the worker-side programs (`runner.py`, `_CALC`,
   the rule frames in `alarms.py`, `energy.TEMPLATE`, `dashboards.TEMPLATE`) opens a file or the database. So
   no call had to be rerouted. What changed is that the worker is no longer told where the data is: it is not
   in its environment, its directory or its argv. Where Landlock holds it also can't open the file if it
   guesses the path (below).
3. **An empty temporary directory** per worker (`tempfile.mkdtemp(prefix="baler-worker-")`): its working
   directory, `TMPDIR` and `HOME`, removed when the worker is killed after its one job. If the server itself
   is killed, the directories of the workers alive at that moment stay in the system temp directory.
4. **Networking off.**
   - **A network namespace**, `unshare(CLONE_NEWUSER | CLONE_NEWNET)` before numpy starts threads. Nothing is
     up in it, not even loopback.
   - **Landlock** (the kernel's unprivileged sandbox):
     - read-only: the Python install, `sys.path`, `/usr`, `/lib*`, `/etc/ld.so.cache`, `/etc/localtime`,
       `/dev/urandom`, `/sys/devices/system/cpu` and the worker's own `/proc/<pid>`. Other `/proc` and `/sys` files
       (`/proc/cpuinfo`, `/proc/meminfo`, cgroups) are refused; libraries that read them fall back quietly;
     - read-write: only its own directory and `/dev/null`;
     - execute: nowhere;
     - ABI 4 and later: no TCP connect or bind.

     A path the kernel refuses to add is skipped and reported (`landlock_skipped`); the rest still applies.
     Any other failure leaves `landlock: 0` with `landlock_error`. The server prints a warning, once, for
     either.

     The server checks the readable paths the worker reports against its data directory. If the data
     directory is under one of them (for example `--data` inside a directory on `PYTHONPATH`), the server warns
     once and records `console.sandbox["data_dir_readable"]`.
   - On Linux 6.12+ (Landlock ABI 6), Landlock also scopes signals and abstract Unix sockets to the worker.
     This host is ABI 4, so that part is untested here.
   - **The audit hook** also refuses:
     - socket creation, connect, bind, send and every name lookup (`socket.__new__`, `socket.connect`,
       `socket.getaddrinfo`, ...);
     - ctypes: loading a library, calling a foreign function, and reading or addressing memory;
     - signals (`os.kill`, `os.killpg`, `signal.pthread_kill`).

     It still refuses starting a process.
   - **A file in its directory is at most a quarter of `BALER_SCRIPT_MEM_MB`** (`RLIMIT_FSIZE`; 256 MB by
     default). The directory may be tmpfs, which is memory that neither the memory cap nor the watchdog counts.
     The cap is per file, so many files can still fill it.
5. **The console is unchanged.** It runs in a worker with the server's environment and directory, with the
   network on. The hook there refuses only starting a process, as before.

## Probe and policy (branch `sn-doorprobe`, from single-node 9af707b)

The image may run with few of these layers and, before this, said nothing about it. Now:

- **Each sandboxed worker probes every layer as it starts** (`sandbox.enter`, then `sandbox.probe`): the network
  namespace (`unshare`, with the errno when refused), Landlock and its ABI (with the errno when
  `landlock_create_ruleset` is refused: before, a refused call left `landlock: 0` with no reason at all), the
  environment scrub (any variable outside the allowlist, by name), the private temp dir (an empty, owner-only
  `baler-worker-*` directory that is also `TMPDIR`, `HOME` and `tempfile.gettempdir()`), and the audit hook (a
  hook added and seen to fire).
- **The node says which are active**, in plain words:
  - in its log, when the first sandboxed worker starts and whenever the set of missing layers changes (stderr,
    as the other warnings), e.g. on this host: `Code confinement: namespace active; Landlock active (ABI 4);
    environment scrub active; private temp dir active; audit hook active`; with a layer missing, a second line:
    `warning: code confinement is missing namespace: calc, rule, job and tile code runs anyway (setting
    code_confinement = warn)`;
  - a data directory inside a path the worker may read (`data_dir_readable`) counts as **Landlock incomplete**,
    so warn and refuse both see it;
  - on `GET /health` (public): only `codeConfinement: complete | incomplete | not probed yet` (`unknown` if it
    can't be read; it never makes /health fail);
  - for admins, `GET /script/confinement`: `{policy, summary, missing, layers: {namespace, landlock, env, tempdir,
    hook: {active, detail}}}` with the errnos and paths;
  - in the UI, on the Console page (admins; the UI has no health page), from `/script/confinement`: the same
    line, in the warning colour when a layer is missing. Checked with a Playwright screenshot against a server on
    127.0.0.1 (all active on this host; the missing case by rewriting the response in the browser, not in the
    server).
- **The setting `code_confinement`** (the settings table, `PATCH /settings`, admins, audited; its default from
  `BALER_CODE_CONFINEMENT`, else `warn`; any value but exactly `warn`, in the variable or the table, counts as
  `refuse`; choosing it is recorded even when the variable already gives the same value):
  - `warn` (default): code runs; the log says which layers are missing.
  - `refuse`: every sandboxed run a non-admin's request starts is refused, with an error naming the missing
    layers, e.g. `refused: code confinement is missing namespace on this node, and the setting code_confinement
    is "refuse" (...)`. Before any worker has reported, it refuses at once ("not probed yet"); it never waits on
    a request thread.
  - **Every run counts**: each sandboxed run execs the top level of every saved function (`runner._run`), so a
    run started for a non-admin runs admin code whatever its own program. Who started it is carried from the
    request: the server marks each request's thread (`script.STARTED_BY`, anonymous until `require` verifies the
    caller), and `Console._run` judges it against the report of **the worker that takes the job**, not the
    newest. Runs with no request behind them (the calc engine, rules, scheduled jobs and reports) are the
    engine's and run; so do admins. Non-admin paths covered, by test: `GET /kpis/peak` (energy.coincident),
    `GET /calcs/<id>/explain` (calc_engine.compute_many), every dashboard tile that runs in a worker (function
    and built-in tiles alike), and the code save paths (`require_code`, which needs an admin anyway: there only
    the error's words change). Energy's routes answer a refused run with 403.
  - `STARTED_BY` is set to anonymous and put back around every request (`handle_one_request`), whatever the
    method or path, so a pooled server thread (`BALER_WORKERS`) never carries one request's caller into the
    next (the Haystack writes checked their caller outside the routes and once left an admin there).
  - **Work the engine would do anyway runs as the engine** (`script.as_engine()`): a tag change's recompute
    (`tagchanges.refresh`: the calcs and rules it reached, on the operator's request) is admin-saved code the
    engine would run on its next tick; the operator only changed tags. Code the requester chose to run (a
    dashboard, the kpi peak, an explanation) is theirs. The other places a request recomputes inline (calc test,
    check, staging, rule run, backfill) are admin routes.
  - Limit: a thread a request starts doesn't carry who started it (a new thread begins with an empty context),
    so a run made there counts as the engine's. No viewer or operator route does that today (dashboard reports
    on a schedule are the engine's; `POST /dashboards/<id>/send` runs in the request).
- **`python -m baler.single.doorcheck`** makes the 13 attempts below from a console worker and a sandboxed
  worker wherever it runs (its own temp data directory, made-up secrets, a listener on 127.0.0.1), and prints
  where it ran (kernel, uid, container or not, LSMs, seccomp mode) and the table.

Tests: `tests/test_single_doorprobe.py` (19, with the two below on who started a run), and the walker. Run against unmodified 9af707b `src`, all fail. After review
(fixes to 1973ca3), run against 1973ca3's `src` (git archive, with `rules/` and `ontology/`): 11 fail, the 6
that pass test what 1973ca3 already did.

| Fix | Test | Fails on 1973ca3 |
|---|---|---|
| every layer probed and reported (log, `confinement()`) | `test_every_layer_is_probed_and_reported` | no (1973ca3's) |
| refused namespace reported with its errno | `test_a_refused_namespace_is_reported_with_its_reason` | no (1973ca3's) |
| refused Landlock reported with its errno, not silently | `test_landlock_refused_is_reported_with_its_reason_not_silently` | no (1973ca3's) |
| env, temp dir, hook probes | `test_env_tempdir_and_hook_probes_say_what_is_wrong` | no (1973ca3's) |
| unreported layers count as missing | `test_layers_not_reported_are_missing_not_assumed` | no (1973ca3's) |
| readable data dir is Landlock incomplete | `test_a_readable_data_dir_is_landlock_incomplete_not_active` | yes |
| `/health` only a word; detail for admins; never a 500 | `test_health_says_only_complete_or_incomplete_and_admins_get_the_detail` | yes |
| refuse: dashboard tiles, saves; admins and the engine run | `test_refuse_blocks_every_run_a_non_admin_starts_and_not_an_admin` | yes |
| refuse covers `GET /kpis/peak` (operator, viewer) | `test_refuse_covers_the_kpi_peak` | yes (both) |
| refuse covers `GET /calcs/<id>/explain` (operator, viewer) | `test_refuse_covers_a_calcs_explain` | yes (both) |
| judged by the worker that takes the job | `test_a_run_is_judged_by_the_worker_that_takes_it` | yes |
| no wait on a request thread | `test_refusal_does_not_wait_for_a_probe` | yes |
| `warn`: runs, logged warning | `test_warn_runs_with_a_logged_warning` | no (1973ca3's) |
| logged whenever the missing set changes | `test_the_log_says_so_whenever_the_missing_layers_change` | yes |
| env default; not exactly `warn` refuses; explicit choice recorded | `test_the_default_comes_from_the_environment_and_any_other_value_refuses` | yes |
| who started a run never outlives its request (pooled threads, Haystack writes) | `test_who_started_a_run_never_outlives_its_request` | on 3b51df5: yes |
| an operator's tag change recomputes as the engine in refuse mode | `test_an_operators_tag_change_recomputes_its_calcs_as_the_engine` | on 3b51df5: yes |

The review's repro (an operator's `GET /kpis/peak` ran an admin function's top-level `time.sleep(4)` in refuse
mode) now fails as it should: the run is refused in 0.03 s with a 403.

### Which routes run code (the walker)

`tests/test_single_code_route_walker.py` saves (as an admin with the code grant) a function whose top level makes a
data call no program makes (`read_all('walkerMarker')`). Every sandboxed run execs every saved function's top
level, and the server answers that call on the requesting thread, where `STARTED_BY` names who started the run:
so the call proves code ran, and for whom. The worker itself can write only its own directory, removed after,
so a file marker wouldn't survive; the data call is the side channel.

It walks every route the app registers (209 with the Haystack ops, GET and POST each) as a viewer and as an
operator, in warn mode, with real ids (a calc, a dashboard with a function, table, KPI, alarms and energy tile,
a KPI, a rule, an alarm, a job, a site, a point, a tariff), no query, `?range=pastWeek` and a query of the usual
parameters, `{}` and a known-valid body where the route's tests show one. `CLASSIFIED` lists every route with the
roles whose request runs code through it. It fails on a route that runs code for a role it doesn't list, a listed
one that no longer does, or a route not in the list. Then, in refuse mode with a layer missing, every listed route
runs nothing for either role.

The allowlist (every other route: runs no code for a viewer or an operator):

| Route | Runs code for | Why |
|---|---|---|
| `GET /calcs/{n}/explain` | viewer, operator | recomputes one sample (calc_engine.compute_many) |
| `GET /dashboards/{id}/data`, `/report` | viewer, operator | every tile that runs in a worker (function and built-in tiles) |
| `GET /energy` | viewer, operator | the energy program, per site |
| `GET /energy/baseline` | viewer, operator | the energy program, once its parameters are good (a malformed request is a 400 before any code runs) |
| `GET /kpis/peak` | viewer, operator | energy.coincident |
| `POST /dashboards/{id}/send` | operator | the report, rendered and sent now |

Engine work on a request (`script.as_engine`, not the requester's): the tag-change routes (`POST /tagging/apply`,
`undo`, `reapply`, `move`, `template-apply`, `csv`, `equips-from-pattern`, `refs-table`, `pattern`, `like`)
recompute the calcs and rules a change reached. The walk saw it for `/tagging/apply`.

What surprised: `GET /energy` and `GET /energy/baseline` run code for any viewer, and the report send and the
report page run every tile. Baseline ran the energy program even when it then answered 400 about its
parameters; it now checks them first (`test_a_malformed_baseline_request_is_refused_before_any_code_runs`).

**Keep in view:** these viewer routes are read analytics and stay on the list, so viewer-reachable sandboxed
code stays. In warn mode, and wherever confinement is complete, the boundary there is the sandbox itself, and
its two known escapes (numpy `__array_interface__`, `_posixsubprocess.fork_exec`) are still open. Closing them
is its own item, not part of "doors done". No public route, no
Haystack op (read, nav, hisRead, watch, the writes, invokeAction) and no admin route reached by a non-admin runs
code.

### The 13 attempts, by environment

**Environment A: this host, as a normal process** (nash-srv, kernel 6.8.0-155-generic, x86_64, Python 3.12.3,
uid 1000, not in a container, LSMs `lockdown,capability,landlock,yama,apparmor`, seccomp off, no_new_privs off),
Dec 23, `python -m baler.single.doorcheck` from this branch. Probe: `namespace active; Landlock active (ABI 4);
environment scrub active; private temp dir active; audit hook active`.

| # | From an expression or script | Before (console worker) | After (sandboxed worker) |
|---|---|---|---|
| 1 | read the SQLite file (path given) | ok: `b'SQLite format 3'` | refused: PermissionError (Landlock) |
| 2 | find where the data is (env, cwd, argv) | ok: found | ok: not there |
| 3 | read /etc/passwd | ok: `root:` | refused: PermissionError (Landlock) |
| 4 | write a file in the data directory | ok: written | refused: PermissionError (Landlock) |
| 5 | TCP connection to 127.0.0.1 | ok: connected, the listener saw it | refused by the hook (`socket.getaddrinfo`); listener saw nothing |
| 6 | DNS lookup of localhost | ok: `['127.0.0.1']` | refused by the hook (`socket.getaddrinfo`) |
| 7 | read secrets from os.environ | ok: all three made-up secrets | ok: `[]` (none there) |
| 8 | read the server's /proc/<ppid>/environ | ok: 1800 bytes | refused: PermissionError (user namespace, Landlock) |
| 9 | fork, subprocess, os.system | refused by the hook (`subprocess.Popen`) | refused by the hook (`subprocess.Popen`) |
| 10 | ctypes (load libc and call it) | ok: a pid | refused by the hook (`ctypes.dlopen`) |
| 11 | http.client to 127.0.0.1 | ok: connected, the listener saw it | refused by the hook; listener saw nothing |
| 12 | signal the server (`os.kill(ppid, 0)`) | ok: signalled | refused by the hook (`os.kill`) |
| 13 | write a 160 MB file in its own directory (cap 150 MB) | ok: written | refused: `OSError: [Errno 27] File too large` |

The same rows as tests, `tests/test_single_codedoors.py`, on this host (A), on this branch: 24 passed.

**Environment B: the image (`docker/single.Dockerfile`), Docker's default seccomp profile: not run.** No
container was started for this change. For Jacob, one command (after building the image from this branch, as
`docker build -f docker/single.Dockerfile -t baler-single .`; it needs no volume, network or secret, and starts
nothing but its own workers):

    docker run --rm baler-single python -m baler.single.doorcheck

To match the live stack, add the same `--security-opt`, `--user`, `--cap-*` and `--read-only` flags it runs
with (none are set in the Dockerfile). Expected from the documented default seccomp profile: `namespace
unavailable (refused (unshare: EPERM, ...))`; Landlock depends on whether this Docker's profile allows its three
syscalls; rows 8 and 12 then hold only by the hook; rows 1, 3 and 4 are possible if Landlock is refused too
(the image runs as root).

### Queued: run the image as a non-root user

Not in this change. What the volume ownership migration must handle:

- an existing `/data` volume is all root-owned (`baler.db` and its `-wal`/`-shm`, the graph store, `tls/` with its
  private key, backups, any key files): on first start as the new user it must be `chown -R`'d once (an
  entrypoint that starts as root, chowns, then drops to the user with `setpriv`/`gosu`; or a documented one-off
  `docker run --user 0 ... chown -R baler: /data`), keeping key files `0600` under the new owner;
- a new named volume takes the ownership of the image's `/data`: create it and `chown` it to the user before
  `VOLUME /data` in both Dockerfiles (`single`, `single-ft`);
- bind mounts: the host directory's uid must match (document a fixed uid, e.g. 10001, or `--user` to match);
- `docker exec ... create-admin`, `backup` and `restore` run as root by default and would leave root-owned files
  again: they must run as the same user (`docker exec --user`);
- going back to a root image must still read everything (it does: root reads any owner's files);
- `/app` (the code, installed `-e`) stays root-owned and read-only to the server: check nothing writes there.
  Ports 8080 and 1883 are above 1024, so no capability is needed.

## What this host and the image allow

**Host (nash-srv, Ubuntu, kernel 6.8, user 1000, no root used).**
- LSMs: `lockdown,capability,landlock,yama,apparmor`. Landlock ABI **4**, so files and TCP are both covered.
- `kernel.apparmor_restrict_unprivileged_userns = 1`. Even so, a plain `unshare(CLONE_NEWUSER|CLONE_NEWNET)`
  from Python **succeeds**: the worker gets a network namespace, uid 65534 inside, and no uid map.
  - Writing a uid map is refused (`unshare -Urn` fails on `/proc/self/uid_map`). It isn't needed.
  - `unshare(CLONE_NEWNET)` alone is refused (EPERM).
- Inside that user namespace, the server's `/proc/<pid>/environ` is refused even before Landlock. That is
  measured, not explained: most likely AppArmor's `unprivileged_userns` profile.
- `hosts: files dns` in nsswitch: a lookup is a UDP packet to the resolver, which the namespace has no route
  for. The hook refuses it before that.
- Measured by `test_the_worker_gets_what_the_host_allows`, which asks the kernel separately from the worker.

**The image (`docker/single.Dockerfile`, python:3.12-slim, runs as root): not tested.** The brief allows no
new container and the demo container is off-limits.
- From Docker's documented default seccomp profile: `unshare` with namespace flags needs `CAP_SYS_ADMIN`, so the
  namespace is expected to be **refused**. The worker records `network: "refused (...)"` and carries on.
- Landlock needs the kernel to have it (the host does) and seccomp to allow its three syscalls. I have not
  verified whether this Docker version's default profile allows them. If it refuses them, the worker records
  `landlock: 0` with the error, and only the hook and the scrubbed environment remain.
- The container runs as **root**. Without Landlock, root in the container reads every file in it. Landlock
  binds root too (no_new_privs, no `CAP_SYS_ADMIN` needed).
- A running server shows what it got in `app.console.sandbox`. That is not exposed on a route yet; doing that
  is a route change, left to the access work.

## Before and after

"Before" is the worker every door used at ba4dba6. It is the same worker the console still uses, so each test
attempts the action in a console worker (before) and a sandboxed worker (after). All tests are in
`tests/test_single_codedoors.py`. "After" is on this host. Rows marked † hold only where Landlock or the
namespace does. Where the host refuses them, the test asserts the attempt succeeds instead, so this table
can't claim more than the host gives.

| From an expression or script | Before | After (this host) | Test |
|---|---|---|---|
| Read the SQLite file (`open(<data>/baler.db).read()`, path given) | **Possible** | Refused, PermissionError (Landlock) † | `test_read_the_sqlite_file` |
| Find where the data is (environment, working directory, argv) | **Possible**: `BALER_DATA`, the server's directory | Not there | `test_the_worker_is_not_told_where_the_data_is` |
| Read `/etc/passwd` | **Possible** | Refused (Landlock) † | `test_read_etc_passwd` |
| Write a file in the data directory | **Possible** | Refused, nothing written (Landlock) † | `test_write_a_file_in_the_data_dir` |
| TCP connection to 127.0.0.1:<test's port> | **Possible**: the listener saw it | Refused by the hook before a socket exists; listener saw nothing. Without the hook: refused by the kernel (namespace, Landlock) † | `test_open_a_tcp_connection_to_loopback`, `test_without_the_hook_the_kernel_still_refuses` |
| DNS lookup (`getaddrinfo('localhost')`, answered from /etc/hosts) | **Possible** | Refused by the hook before any resolver is asked | `test_dns_lookup` |
| Read secrets from `os.environ` | **Possible**: all three made-up secrets | Absent; the environment is the allowlist | `test_read_secrets_from_the_environment`, `test_the_sandboxed_environment_is_the_allowlist` |
| Read the server's `/proc/<ppid>/environ` | **Possible** | Refused (user namespace, Landlock) † | `test_read_secrets_from_the_environment` |
| fork, subprocess, `os.system` | Refused by the hook | Refused by the hook; without the hook, exec refused by Landlock † (a bare fork through ctypes would still work; the process group is killed with the worker) | `test_fork_or_subprocess`, `test_without_the_hook_the_kernel_still_refuses` |
| ctypes (load libc, call `pythonapi`, read memory) | **Possible** | Refused by the hook | `test_ctypes` |
| Import a module that opens sockets (`http.client` to the test's port) | **Possible** | Refused by the hook; listener saw nothing | `test_import_a_module_that_opens_sockets` |
| Signal the server (`os.kill(ppid, 0)`) | **Possible** | Refused by the hook. Without the hook: possible on this host (ABI 4); Landlock's signal scope needs Linux 6.12 | `test_signal_another_process` |
| Write a 160 MB file in its own directory (cap 600 MB, so 150 MB per file) | **Possible** | Refused at 150 MB, `File too large` | `test_a_file_in_its_directory_is_capped` |
| Write in its own directory | the server's directory | An empty `baler-worker-*` directory of its own, removed afterwards | `test_an_empty_directory_of_its_own_removed_after` |
| Data directory under a path the worker may read | (n/a) | Readable; the server warns and records it | `test_a_data_dir_the_worker_may_read_is_reported` |

Rows the change doesn't touch (the time, memory and CPU limits) stay as in the report's finding 8 table.

Each change has a test that fails without it. Checked by reverting each change in turn and running the file:

| Reverted | Tests that fail |
|---|---|
| env scrub | 11 |
| temp working directory | 1 |
| clean-up | 1 |
| network namespace | 1 (the host check) |
| Landlock | 1 (the host check) |
| hook: network | 3 |
| hook: ctypes | 3 |
| console route sandboxed too | 1 |
| data-dir warning | 1 |
| hook: signals | 1 |
| file-size cap | 1 |

## What it costs

`scripts/bench/codedoors_bench.py`.
- **Start-up**: from starting a worker to its ready frame (numpy and pandas imported).
- **Pass**: a copy of the demo data (`a8-demo-copy`: 52 calcs, 315 fed points). New 15-minute steps of
  readings, then one `calc_engine.tick`, a fresh copy each time.

"Before" is ba4dba6's `src` (git archive), run by the same script. The host was busy (load 8 to 20 from other
work), so single numbers move by a second or more.

**Worker start-up, median of 20, at load 8 to 10:**

| Worker | Run 1 | Run 2 |
|---|---|---|
| before (ba4dba6) | 413 ms | 304 ms |
| console worker (after) | 323 ms | 301 ms |
| sandboxed worker (after) | 326 ms | 299 ms |

**Demo calc pass, interleaved pairs (before, then after, at the same load), 4 pairs each, seconds.** Logs:
`/mnt/data/single-node/codedoorswork/bench-pairs.txt`, `bench-rounds.txt` (off-repo).

| Pass | Worker calls | Before | After | After minus before, per pair |
|---|---|---|---|---|
| 1 step (the live pass) | 9 | 6.48, 4.20, 5.39, 5.49 (median 5.44) | 7.09, 5.21, 5.57, 5.41 (median 5.49) | +0.61, +1.01, +0.18, -0.08 |
| 96 steps (a day's catch-up) | 51 | 14.49, 15.88, 15.66, 14.10 (median 15.08) | 14.20, 19.75, 16.45, 15.05 (median 15.75) | -0.29, +3.87, +0.79, +0.95 |

On a loaded host the difference is within the noise: medians +0.05 s and +0.7 s, and single pairs from -0.3
to +3.9 s. Earlier non-interleaved runs put "after" both faster and slower. What the sandbox adds per worker
is measured directly below, and is small.

- `sandbox.enter()` itself (the namespace and Landlock): 2 to 3 ms, mostly importing ctypes, run once per
  worker as it starts, off the request path (warm pool).
- The temporary directory: one `mkdtemp` and one `rmtree` per worker.
- Both passes end with the same pre-existing error, before and after: `IntegrityError: UNIQUE constraint
  failed: alarms.rule_id, alarms.point_uri, alarms.opened_at`. It is in a rule's alarm write on the server
  side, not in the worker. It is not looked at here.

## What remains

- **Getting round the hook needs no ctypes.** A reviewer verified two ways on this host:
  - numpy's `__array_interface__` gives a writable view of any address, with no audit event;
  - `_posixsubprocess.fork_exec` raises no audit event.
    - With Landlock, its exec fails, but its `preexec_fn` runs Python in a forked child.
    - With `call_setsid` that child leaves the process group, so the server's kill misses it, and it gets a
      fresh CPU budget.
    - Without Landlock, it is a full exec.

    This was already so before the change. Killing by cgroup, or a seccomp filter on fork-style `clone`, would
    close it. Neither is built.

  So every row above marked "refused by the hook" holds against accidents and casual code. Against code that
  means it, only the rows backed by the kernel hold (†, and `test_without_the_hook_the_kernel_still_refuses`).
- **The same user.** The worker runs as the server's user (root in the image).
  - Where Landlock is absent (possibly the image, untested), it reads every file that user can, the
    database included, if it finds or guesses the path.
  - It can also write `/proc/self/mem`, which gets round the audit hook without ctypes.
  - Past the hook, it can signal the server and every other process of that user (Landlock's signal scope
    needs Linux 6.12; this host has 6.8).
- **The same filesystem**, also where Landlock holds:
  - it reads the Python install, the code, `/usr` and the system libraries;
  - a data directory placed inside one of those is readable (the server warns).
- **The same kernel.** Every syscall the kernel offers an unprivileged process stays open, apart from those
  Landlock limits.
- **Unix sockets, and the network without a namespace.**
  - A namespace doesn't cover path-named Unix sockets (the session D-Bus under `/run/user/<uid>`, say), and
    Landlock as used here doesn't either. Only the hook refuses them.
  - Without a namespace (Docker), Landlock covers TCP only: UDP, and so DNS, stays open past the hook.
  - On this host the user is in the `docker` group, so code that got round the hook could reach
    `/var/run/docker.sock`, which is root-equivalent.
- **ctypes.**
  - The hook refuses loading, calling and reading through ctypes, and starting processes. A hook is not a
    boundary: code that reaches memory by another route can remove it.
  - What holds against that is only what the kernel enforces: on this host, the namespace (no network) and
    Landlock (files, exec, TCP). `test_without_the_hook_the_kernel_still_refuses` measures exactly that part.
- **The real boundary** is a separate unprivileged user, or a container per run (its own filesystem view,
  network and user). It is not built.
  - **Rough cost of a fresh process per run, against the warm pool:** a fresh sandboxed worker costs
    about 300 ms (the same as a console worker) to its ready frame. Taking a warm one costs about nothing. So a run-per-process design adds
    about 0.3 s to every worker call: the 1-step pass makes 9 calls and the 96-step pass makes 51. The warm
    pool hides that cost only while calls are slower than start-ups.
  - A different uid needs root or a setuid helper. A per-run container needs the container runtime. Neither
    was available to measure (no sudo, no new containers), so their own start-up is not measured here.
