# Seccomp profile for the single-node image

`baler.json` is Docker's default seccomp profile plus one rule. Run the image with it so that the sandbox's
fifth confinement layer, the network namespace, works:

    docker run --security-opt seccomp=docker/seccomp/baler.json ... baler-single
    docker compose -f docker/compose.single.yml up -d      # sets it already

## Files

| File | What it is |
|---|---|
| `default-moby-profiles-seccomp-v0.2.3.json` | Docker's default profile, unmodified: `seccomp/default.json` of [moby/profiles](https://github.com/moby/profiles) at tag `seccomp/v0.2.3`, the version Docker Engine 29.6.2 vendors (its `go.mod`). sha256 `536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74` |
| `baler.json` | The default plus the rule below, nothing else. Made from the default by `python tests/test_seccomp_profile.py --write` |

`tests/test_seccomp_profile.py` checks the default's sha256, that `baler.json` is byte for byte the default
plus this one rule, and that no rule for `unshare`, `clone`, `clone3`, `setns`, `mount` or the other
namespace and mount calls changed. Updating Docker's default: replace the vendored file (new name, new
sha256 in the test and here), run `--write`, and read the diff.

## The diff

```diff
@@ -870,6 +870,19 @@
 					"CAP_PERFMON"
 				]
 			}
+		},
+		{
+			"names": [
+				"unshare"
+			],
+			"action": "SCMP_ACT_ALLOW",
+			"args": [
+				{
+					"index": 0,
+					"value": 1342177280,
+					"op": "SCMP_CMP_EQ"
+				}
+			]
 		}
 	]
 }
```

1342177280 is `0x50000000` = `CLONE_NEWUSER | CLONE_NEWNET`.

## Why

Each sandboxed worker (`src/baler/single/sandbox.py`) calls `os.unshare(CLONE_NEWUSER | CLONE_NEWNET)` as it
starts: a new user namespace (so it needs no capability) holding a new network namespace with no interfaces
but a down loopback, so code has no network at all. That is Baler's only namespace call. Right after it, and
before Landlock, the worker drops every capability it got in its new user namespace (`_drop_caps`: bounding
and ambient sets, then effective, permitted and inheritable), so loopback stays down and code in the worker
has no `CAP_NET_ADMIN` to use. A worker whose capabilities can't be dropped reports the namespace layer as
missing, so `refuse` fails closed. Outside Docker on Ubuntu (`kernel.apparmor_restrict_unprivileged_userns=1`)
AppArmor refuses the bounding-set drop, so the bounding set is kept there (the namespace layer's detail says
so); effective, permitted, inheritable and ambient are still 0, and with no exec, that was reviewed and ruled
safe. The worker also sets no_new_privs itself, so it holds on a kernel without Landlock.

Docker's default profile allows `unshare` only to containers given `CAP_SYS_ADMIN`; the image doesn't get it,
so the call fails with `EPERM` and the worker runs with four layers of five. Under the setting
`code_confinement = refuse` every code run a viewer or operator starts (energy, the KPI peak, dashboards,
calc explanations) is then refused with 403; under `warn` it runs without the namespace.

## The argument filter: `SCMP_CMP_EQ`, not `SCMP_CMP_MASKED_EQ`

`SCMP_CMP_EQ` with `0x50000000` allows the call only when the flags argument is exactly
`CLONE_NEWUSER | CLONE_NEWNET`. `SCMP_CMP_MASKED_EQ` tests `(flags & mask) == value`: with mask and value
`0x50000000` it would also pass those two bits combined with any others, for example `CLONE_NEWNS` (a mount
namespace), `CLONE_NEWPID`, `CLONE_NEWIPC`, `CLONE_NEWUTS`, `CLONE_NEWCGROUP`, or the non-namespace
`CLONE_FILES`/`CLONE_FS`/`CLONE_SYSVSEM`. Baler never passes anything else, so the exact value is all it needs.

## What it does not allow

Everything else in the default stays as it was. In particular, without `CAP_SYS_ADMIN`:

- `unshare` with any other flags: user namespace alone, network alone, user + mount, user + pid, ... (`EPERM`);
- `clone` with any namespace flag (the default's `SCMP_CMP_MASKED_EQ` rule), and `clone3` (`ENOSYS`);
- `setns`, so no joining another namespace;
- `mount`, `umount2`, `pivot_root`, `move_mount`, `open_tree`, `fsopen` and the rest of the mount calls;
- no new capability, no `--privileged`, no AppArmor change: the container keeps `docker-default`.

Seccomp filters are inherited and can't be loosened, so a process inside the new namespaces is held by the
same profile: holding capabilities in its own user namespace doesn't open these calls.

Checked in a container of the image with this profile (`--network none`, uid 0): `unshare` with user only, net
only, user + net + mount and user + net + pid, and `setns`, all `EPERM`; `unshare(CLONE_NEWUSER|CLONE_NEWNET)`
succeeds; inside it `mount`, `setns` and `unshare` with user + net + mount are still `EPERM`.

## What it newly allows (for review)

- Any process in the container may now create a user namespace with a network namespace in it, and, once it
  has written its own uid and gid maps, do it again from inside one (nesting, up to the kernel's limits).
- A process that does so holds `CAP_NET_ADMIN` over its own, empty network namespace. That reaches kernel code
  a container without `CAP_NET_ADMIN` couldn't reach before: netfilter / nf_tables and traffic control
  through netlink, raw and packet sockets. That code has had privilege-escalation bugs (for example
  CVE-2024-1086 in nf_tables, exploited from exactly a user + network namespace).
- Baler's sandboxed workers don't keep it: they drop every capability right after `unshare`, so a
  compromised worker can't bring an interface up, talk to nf_tables or open a packet socket (`EPERM`). And
  Landlock is what stops a worker from nesting a namespace of its own: its uid is unmapped in its namespace,
  a new one needs a uid map, and Landlock refuses the write to `/proc/self/uid_map`.
- What remains is a compromised server process: it is the container's root, without Landlock, and can still
  make the namespace and use nf_tables in it. That is the same process that already holds the database and
  every secret.
- Operations: this profile leans on the kernel's netfilter hardening. Keep the host kernel current (security
  updates applied and rebooted into). On a host that can't be kept current, leave the profile off and the
  setting at `refuse`: non-admins' code is then refused, not run with less.
- The host's `kernel.apparmor_restrict_unprivileged_userns=1` did not stop it under `docker-default`
  (tested on Ubuntu, kernel 6.8): that sysctl isn't a second check here.
