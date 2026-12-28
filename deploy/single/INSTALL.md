# One-time server setup for the single-node deploy (nash-srv)

Run these on nash-srv, in order, **before** setting the repository variable `BALER_DEPLOY_ENABLED=true`.
Until that variable is set the Deploy workflow's deploy job is skipped, so merging to `main` first is safe.

What is already true (checked read-only): two runner services run as `github-runner`
(`nash-srv-baler`, `nash-srv-baler-verify`; checkout at
`/home/github-runner/actions-runner-baler/_work/Baler/Baler`). `github-runner` has no group beyond its own, so
it **cannot run docker**. `/etc/sudoers.d/github-runner-baler` exists and grants the old wrapper
`/usr/local/sbin/baler-deploy.sh`. `/var/lib/baler` is root-owned. The live data is
`/mnt/data/single-node/live/data`, owned by `jacob`. `docker` group: `root`, `jacob`.

Steps marked **sudo** need root. The rest run as any user.

1. **sudo** Create the root-owned bare clone the wrapper deploys from, and install the wrapper. The wrapper
   never reads the runner's checkout; it fetches `main` from GitHub into this clone (public repo, no
   credentials) and exports the commit from there.
   ```
   sudo install -d -o root -g root -m 0700 /var/lib/baler/src.git
   sudo git init --bare -q /var/lib/baler/src.git
   sudo install -o root -g root -m 0755 deploy/single/wrapper.sh /usr/local/sbin/baler-deploy-single
   ```
   (The first fetch happens on the first deploy. Test it now with
   `sudo git --git-dir=/var/lib/baler/src.git fetch https://github.com/jacobnash/Baler.git main`.)
2. **sudo** Point the sudoers rule at it, and only it (replaces the old multi-service rule):
   ```
   echo 'github-runner ALL=(root) NOPASSWD: /usr/local/sbin/baler-deploy-single' | sudo tee /etc/sudoers.d/github-runner-baler.new
   sudo visudo -cf /etc/sudoers.d/github-runner-baler.new && sudo mv /etc/sudoers.d/github-runner-baler.new /etc/sudoers.d/github-runner-baler
   sudo chmod 0440 /etc/sudoers.d/github-runner-baler
   ```
   Keep any other lines that file holds for other purposes; the baler one is the only line needed. The mode
   must be 0440 and the file must not contain `.` in its name if you rename it.
3. **sudo** Neutralise the old wrapper, so nothing can start the multi-service stack even by hand:
   ```
   printf '#!/bin/sh\necho "baler-deploy.sh retired: single-node deploys via baler-deploy-single" >&2\nexit 1\n' | sudo tee /usr/local/sbin/baler-deploy.sh >/dev/null
   ```
4. **sudo** Directories. The deploy runs as root through the wrapper, so root writes them; `jacob` keeps read
   access to the data as today:
   ```
   sudo mkdir -p /mnt/data/single-node/live/backups /mnt/data/single-node/live/seccomp
   sudo chmod 700 /mnt/data/single-node/live/backups
   sudo chown root:root /mnt/data/single-node/live/backups /mnt/data/single-node/live/seccomp
   ```
   Each deploy **stops `baler-live` for a few seconds** (stop, cold copy of `baler.db` and `graph/`, verify
   the copy, start the new container); that is what makes the snapshot consistent. Backups keep the newest 10
   and anything under 14 days old, and are pruned only after a good smoke check. After a rollback the data
   the failed deploy wrote is kept next to the data dir as `data.failed-<UTC>`; delete those by hand.
   Container logs of a failed deploy are saved root-only beside the snapshot (`<snapshot>.log`), never
   printed to the job.
   The data dir `/mnt/data/single-node/live/data` stays as it is. Backups hold full copies of the database,
   so they are root-only. The marker dir `/var/lib/baler` already exists and is root-owned: the deploy writes
   `/var/lib/baler/deployed-commit` there.
5. **No sudo** Create a dedicated test account in the app (Admin, or a viewer account that can open Today and
   Findings). Do not reuse a person's account. The password an admin sets for it must be replaced at the first
   sign-in: sign in to the app once as the test account, choose its own password, and put that one in
   the file below. Until then `verify.sh` signs in but is refused (403) at Today and Findings. The same
   goes after an admin resets the password, and when it expires, if password expiry is turned on under
   Users, Sign-in rules. `verify.sh` signs in with an email and password; it can't use an API key.
6. **sudo** The credentials file for verify, owned by the runner user, mode 600, outside any checkout:
   ```
   sudo -u github-runner sh -c 'umask 077; cat > /home/github-runner/.config/baler/single-verify.env' <<'ENV'
   BALER_TEST_URL=https://timberdoodle.nash.engineering
   BALER_TEST_EMAIL=<the test account's email>
   BALER_TEST_PASSWORD=<the password it chose for itself, not the one an admin set>
   ENV
   ```
   (`/home/github-runner/.config/baler` exists from the earlier setup; if not,
   `sudo -u github-runner mkdir -m 700 -p` it.) The existing `live-check.env` is for the old stack and is not
   read any more.
7. **No sudo** Runner labels: nothing to change; the jobs use the existing `self-hosted, nash-srv, baler`
   runner and, if `BALER_VERIFY_RUNNER=baler-verify` is set, the verify runner.
8. **First run, by hand, to prove it** (as `jacob`, who has docker; no sudo; this *does* redeploy, so do it
   when a brief restart of `baler-live` is fine). From a checkout of the commit to deploy:
   ```
   DRY_RUN=1 ROOT=$PWD deploy/single/deploy.sh "$(git rev-parse HEAD)" 2026.01.01.1   # reads only; prints the docker commands
   deploy/single/deploy.sh "$(git rev-parse HEAD)" 2026.01.01.1                         # the real thing
   ```
   Note `BACKUP_DIR` and `SECCOMP_DIR` default to the root-owned dirs from step 4; as `jacob` set
   `BACKUP_DIR=$HOME/baler-backups SECCOMP_DIR=$HOME/baler-seccomp MARKER=$HOME/.baler-deployed` for this try,
   or run it as `sudo` root. Skip this step if you would rather let the workflow do the first deploy.
9. **No sudo** Switch it on, and run it once from Actions to see the first deploy and release:
   ```
   gh variable set BALER_DEPLOY_ENABLED --body true -R jacobnash/Baler
   gh variable set BALER_VERIFY_RUNNER --body baler-verify -R jacobnash/Baler   # optional
   gh workflow run Deploy -R jacobnash/Baler
   ```

Caddy and DNS are untouched: Caddy already sends `timberdoodle.nash.engineering` to `127.0.0.1:8080`, where
`baler-live` publishes. Links in emails start with `PUBLIC_URL`, set in `deploy.sh` (the wrapper passes no environment on). The old multi-service stack must stay stopped (same port).

## Downgrades and the first deploy
`deploy.sh` refuses to replace a live container whose `baler.commit` label is not an ancestor of the new sha
(checked in the root-owned clone). No container, or no label, counts as a first deploy and is allowed. Two
cases need the override: a deliberate rollback to an older commit, and the very first deploy if the hand-started
`baler-live` carries a commit that is not in `main`'s history (for example the `single-node` branch was
squash-merged). Then, as root, with the sha the refusal message prints:
```
echo <the new 40-hex sha> | sudo tee /var/lib/baler/allow-downgrade && sudo chmod 600 /var/lib/baler/allow-downgrade
```
The file must be root-owned, not writable by others, and hold exactly that sha; it is deleted when used. A
refusal changes nothing (the deploy exits 5 before the build).

## What happens to the old pieces
- `deploy/nash-srv/setup-runner.sh`: its runner provisioning stays valid. Its wrapper section (step 3 inside)
  is **retired**: do not re-run it for the wrapper (it would reinstall the old `baler-deploy.sh` and its sudoers
  rule). Re-running it later is only for adding a runner; if you do, repeat steps 2 and 3 above afterwards.
- `deploy/nash-srv/seed-demo-account.sh` (and `tests/test_seed_demo_account.py`): no longer called; single-node
  has no `/auth/orgs`, and accounts live in `/data`. Delete both with the old compose files when the
  multi-service stack is removed.
- First merge to `main`: cannot run the old wrapper, three independent reasons: the workflow no longer calls
  it; the deploy job is skipped until `BALER_DEPLOY_ENABLED=true`; and after step 3 the old wrapper just exits 1.
