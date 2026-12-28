"""deploy/single/{deploy,wrapper}.sh against a stub docker and a local git remote. Nothing here touches a
real container, Docker or GitHub.

By default the scripts under test are the repo's deploy/single. Point DEPLOY_SCRIPTS_DIR at another copy of
that directory to run the same tests against it (that is how they were shown to fail on the first version)."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

SCRIPTS = Path(os.environ.get("DEPLOY_SCRIPTS_DIR") or Path(__file__).resolve().parents[2] / "deploy" / "single")

DOCKER = r"""#!/bin/bash
S=$STUB
echo "docker $*" >> "$S/log"
case "$1" in
inspect)
  [ -e "$S/inspect.fail" ] && { echo "Error response from daemon: permission denied" >&2; exit 1; }
  [ -e "$S/ct" ] || { if [ -e "$S/docker29" ]; then echo "error: no such object: baler-live" >&2; else echo "Error response from daemon: No such object: baler-live" >&2; fi; exit 1; }
  read -r run img commit < "$S/ct"
  case "$3" in
    *State.Running*Image*) echo "$run|$img|$commit" ;;
    *State.Running*) echo "$run" ;;
    *baler.commit*) echo "$commit" ;;
    *) echo "$img" ;;
  esac ;;
stop) read -r run img commit < "$S/ct"; echo "false $img $commit" > "$S/ct" ;;
start) read -r run img commit < "$S/ct"; echo "true $img $commit" > "$S/ct" ;;
rm) rm -f "$S/ct" ;;
run)
  [ -e "$S/ct" ] && { echo "Conflict. The container name is already in use" >&2; exit 125; }
  args=("$@"); img=${args[-1]}; commit=""; data=""
  for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[i]}" in
      --label) commit=${args[i+1]#baler.commit=} ;;
      -v) data=${args[i+1]%%:/data} ;;
    esac
  done
  [ -e "$S/run.label" ] && [ "$img" != oldimage ] && commit=$(cat "$S/run.label")
  [ -e "$S/slow.old" ] && [ "$img" = oldimage ] && sleep 2
  echo "true $img $commit" > "$S/ct"
  [ "$img" != oldimage ] && echo new > "$data/graph/newdata"
  ;;
logs) echo "SECRET-LOG-LINE" ;;
build) [ -e "$S/build.fail" ] && exit 1 ;;
esac
exit 0
"""
CURL = r"""#!/bin/bash
case "$*" in *http_code*) echo 200; exit 0;; esac
[ -e "$STUB/ct" ] || exit 22
read -r run img commit < "$STUB/ct"
[ "$run" = true ] && { [ "$img" = oldimage ] || [ -e "$STUB/new.healthy" ]; } && { echo '{"ok":true}'; exit 0; }
exit 22
"""
CP = r"""#!/bin/bash
# fails any copy that reads from the backup dir (= a restore) when STUB_FAIL_RESTORE_CP is set
if [ -n "${STUB_FAIL_RESTORE_CP:-}" ]; then
  srcs=("${@:1:$#-1}")   # everything but the destination
  for a in "${srcs[@]}"; do case "$a" in "$BACKUP_DIR"/*) exit 1;; esac; done
fi
exec /bin/cp "$@"
"""
RUNUSER = '#!/bin/bash\nshift 3\nexec "$@"\n'   # for the first wrapper, which used `runuser -u USER -- git ...`


def sh(*cmd, cwd=None, env=None, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, check=check, text=True, capture_output=True)


def git(repo, *args):
    e = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return sh("git", "-C", str(repo), *args, env=e).stdout.strip()


class Box:
    """A fake nash-srv: stub docker, a data dir, backups, and a repo to deploy."""

    def __init__(self, root: Path):
        self.root = root
        self.stub = root / "stub"; self.stub.mkdir()
        self.bin = root / "bin"; self.bin.mkdir()
        for name, body in (("docker", DOCKER), ("curl", CURL), ("cp", CP)):
            (self.bin / name).write_text(body); (self.bin / name).chmod(0o755)
        self.data = root / "data"; (self.data / "graph").mkdir(parents=True)
        db = sqlite3.connect(self.data / "baler.db"); db.execute("create table t(x)"); db.execute("insert into t values (1)"); db.commit(); db.close()
        (self.data / "graph" / "a").write_text("a"); (self.data / "graph" / "b").write_text("b")
        (self.data / "tls").write_text("cert")
        self.backups = root / "bk"; self.seccomp = root / "sc"; self.marker = root / "marker"
        self.repo = root / "repo"; (self.repo / "docker" / "seccomp").mkdir(parents=True)
        (self.repo / "docker" / "single.Dockerfile").write_text("FROM scratch\n")
        (self.repo / "docker" / "seccomp" / "baler.json").write_text("{}")
        sh("git", "init", "-q", str(self.repo)); git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "x")
        self.sha1 = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "docker" / "single.Dockerfile").write_text("FROM scratch\n# 2\n")
        git(self.repo, "commit", "-qam", "second")
        self.sha = git(self.repo, "rev-parse", "HEAD"); self.sha2 = self.sha
        self.clone = root / "src.git"
        sh("git", "clone", "-q", "--bare", str(self.repo), str(self.clone))
        self.allow = root / "allow-downgrade"
        (self.stub / "ct").write_text(f"true oldimage {self.sha1}\n")
        (self.stub / "log").write_text("")
        self.db_before = (self.data / "baler.db").read_bytes()

    def env(self, **extra):
        e = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.root), "STUB": str(self.stub), "ROOT": str(self.repo),
             "DATA_DIR": str(self.data), "BACKUP_DIR": str(self.backups), "SECCOMP_DIR": str(self.seccomp),
             "MARKER": str(self.marker), "CLONE_GIT_DIR": str(self.clone), "ALLOW_DOWNGRADE_FILE": str(self.allow), "HEALTH_TIMEOUT": "3", "STOP_TIMEOUT": "1"}
        e.update(extra)
        return e

    def deploy(self, **extra):
        return subprocess.run(["bash", str(SCRIPTS / "deploy.sh"), self.sha, "2026.12.26.1"], env=self.env(**extra), check=False,
                              text=True, capture_output=True, timeout=60)

    def checkout(self, sha):
        git(self.repo, "checkout", "-q", sha); self.sha = sha

    def live_as(self, running, commit):
        (self.stub / "ct").write_text(f"{running} oldimage {commit}\n"); self.db_before = (self.data / "baler.db").read_bytes()

    def log(self):
        return (self.stub / "log").read_text()

    def ct(self):
        return (self.stub / "ct").read_text().split() if (self.stub / "ct").exists() else None


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def old_site_running(box):
    return box.ct()[:2] == ["true", "oldimage"]


def test_the_container_is_given_the_address_links_start_with(box):
    (box.stub / "new.healthy").touch()
    assert box.deploy().returncode == 0
    assert "-e BALER_PUBLIC_URL=https://timberdoodle.nash.engineering " in box.log()


def test_happy_path(box):
    (box.stub / "new.healthy").touch()
    r = box.deploy()
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.marker.read_text().strip() == box.sha
    assert oct(box.marker.stat().st_mode & 0o777) == "0o644"
    assert "docker stop " in box.log()
    assert box.ct()[:2] == ["true", f"baler-single:{box.sha[:12]}"]
    assert any((d / "baler.db").exists() for d in box.backups.iterdir() if d.is_dir())


@pytest.mark.parametrize("flag", [None, "docker29"])
def test_first_deploy_when_no_container_exists(box, flag):
    """Docker 29 words the missing-container error in lower case ("error: no such object"); the rehearsal on the
    server stopped at exit 4 on it. Either wording means absent, so this is a first deploy."""
    (box.stub / "ct").unlink()
    if flag:
        (box.stub / flag).touch()
    (box.stub / "new.healthy").touch()
    r = box.deploy()
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.ct()[:2] == ["true", f"baler-single:{box.sha[:12]}"]


def test_failed_inspect_aborts_untouched(box):
    (box.stub / "inspect.fail").touch()
    r = box.deploy()
    assert r.returncode != 0
    for verb in ("build", "stop", "rm", "run", "start"):
        assert f"docker {verb} " not in box.log(), box.log()
    assert (box.data / "baler.db").read_bytes() == box.db_before


def test_failed_snapshot_leaves_old_container_running(box):
    (box.data / "baler.db").write_bytes(b"not a sqlite file" * 100)   # the copy will fail its integrity check
    r = box.deploy()
    assert r.returncode != 0, r.stdout
    assert old_site_running(box), (box.ct(), box.log())
    assert "docker rm " not in box.log() and "docker run " not in box.log()
    assert "docker stop " in box.log() and "docker start " in box.log()


def test_failed_restore_leaves_the_site_down_and_the_data_alone(box):
    r = box.deploy(STUB_FAIL_RESTORE_CP="1")          # new image never gets healthy, and the restore copy fails
    assert r.returncode != 0
    assert box.ct() is None or box.ct()[1] != "oldimage", box.ct()   # the old image is NOT run on the failed data
    assert (box.data / "graph" / "newdata").exists()            # the failed deploy's data was not destroyed
    last = r.stdout.strip().splitlines()[-1]
    assert last.startswith("deploy: FINAL: SITE IS DOWN, restore failed; data kept in "), last


def test_rollback_restores_snapshot_and_keeps_failed_data(box):
    r = box.deploy()
    assert r.returncode != 0
    assert old_site_running(box)
    assert (box.data / "baler.db").read_bytes() == box.db_before
    assert not (box.data / "graph" / "newdata").exists()
    assert (box.data / "tls").read_text() == "cert"
    failed = [p for p in box.root.glob("data.failed-*")]
    assert len(failed) == 1 and (failed[0] / "graph" / "newdata").exists()
    assert r.stdout.strip().splitlines()[-1].startswith("deploy: FINAL: site is UP")


def test_container_logs_are_not_printed(box):
    r = box.deploy()
    assert "SECRET-LOG-LINE" not in r.stdout + r.stderr
    assert list(box.backups.glob("*.log"))


def test_sigterm_during_the_health_wait_rolls_back(box):
    p = subprocess.Popen(["bash", str(SCRIPTS / "deploy.sh"), box.sha, "2026.12.26.1"], env=box.env(HEALTH_TIMEOUT="30"), text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(100):
        if f"baler-single:{box.sha[:12]}" in box.log() and "docker run" in box.log():
            break
        time.sleep(0.1)
    else:
        p.kill(); pytest.fail("deploy never reached the health wait")
    time.sleep(0.5)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=30)
    assert p.returncode != 0
    assert old_site_running(box), (box.ct(), out)


def test_rollback_does_not_remove_a_container_that_is_not_ours(box):
    (box.stub / "run.label").write_text("somebody-else\n")
    r = box.deploy()
    assert r.returncode != 0
    assert box.log().count("docker rm -f") == 1       # only the swap's own removal
    assert box.ct()[2] == "somebody-else"


def test_corrupt_but_valid_sqlite_fails_the_integrity_check(box):
    db = sqlite3.connect(box.data / "baler.db"); db.execute("create table big(x)")
    db.executemany("insert into big values (?)", [(f"row {i}" * 20,) for i in range(500)]); db.commit(); db.close()
    raw = bytearray((box.data / "baler.db").read_bytes())
    assert raw[:16] == b"SQLite format 3\x00"
    raw[8192:8192 + 600] = b"\xff" * 600
    (box.data / "baler.db").write_bytes(bytes(raw))
    r = box.deploy()
    assert r.returncode != 0 and old_site_running(box), (box.ct(), r.stdout)
    assert "docker rm " not in box.log() and "docker run " not in box.log()


def test_stopped_previous_container_is_still_stopped_before_the_snapshot_and_left_stopped(box):
    box.live_as("false", box.sha1)
    (box.data / "baler.db").write_bytes(b"not a sqlite file" * 100)
    r = box.deploy()
    assert r.returncode != 0
    assert "docker stop " in box.log()
    assert "docker start " not in box.log() and box.ct()[0] == "false"
    assert "left stopped" in r.stdout


def test_downgrade_is_refused(box):
    box.live_as("true", box.sha2); box.checkout(box.sha1)
    (box.stub / "new.healthy").touch()
    r = box.deploy()
    assert r.returncode != 0 and "not an ancestor" in r.stderr
    for verb in ("build", "stop", "rm", "run"):
        assert f"docker {verb} " not in box.log()


def test_downgrade_is_allowed_with_the_override_file_once(box):
    box.live_as("true", box.sha2); box.checkout(box.sha1)
    (box.stub / "new.healthy").touch()
    box.allow.write_text(box.sha1 + "\n"); box.allow.chmod(0o600)
    r = box.deploy()
    assert r.returncode == 0, r.stdout + r.stderr
    assert not box.allow.exists()                       # used up
    box.live_as("true", box.sha2)
    assert box.deploy().returncode != 0                 # a second downgrade needs a new file


def test_override_for_another_sha_does_not_count(box):
    box.live_as("true", box.sha2); box.checkout(box.sha1)
    box.allow.write_text(box.sha2 + "\n"); box.allow.chmod(0o600)
    assert box.deploy().returncode != 0 and box.allow.exists()


def test_upgrade_needs_no_override(box):
    box.live_as("true", box.sha1)
    (box.stub / "new.healthy").touch()
    assert box.deploy().returncode == 0


def test_second_signal_during_rollback_does_not_stop_it(box):
    (box.stub / "slow.old").touch()                     # starting the old image takes 2 s: a window for the 2nd signal
    p = subprocess.Popen(["bash", str(SCRIPTS / "deploy.sh"), box.sha, "2026.12.26.1"], env=box.env(HEALTH_TIMEOUT="30"),
                         text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(100):
        if "docker run" in box.log(): break
        time.sleep(0.1)
    time.sleep(0.3)
    p.send_signal(signal.SIGTERM)
    for _ in range(100):
        if "docker logs" in box.log(): break           # the rollback has started
        time.sleep(0.1)
    p.send_signal(signal.SIGTERM); p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=30)
    assert old_site_running(box), (box.ct(), out)
    assert out.strip().splitlines()[-1].startswith("deploy: FINAL: site is UP"), out


# ---- the root wrapper ---------------------------------------------------------------------------------------

GOOD = '#!/bin/bash\necho "ran-good BIND=${BIND-unset} CLONE=${CLONE_GIT_DIR-unset}" > "%s"\n'
EVIL = '#!/bin/bash\necho ran-evil > "%s"\n'


class Wrap:
    def __init__(self, root: Path):
        self.root = root
        self.sent = root / "sentinel"
        self.origin = root / "origin"; self.origin.mkdir()
        sh("git", "init", "-q", "-b", "main", str(self.origin))
        self.commit(GOOD, "good"); self.good = git(self.origin, "rev-parse", "HEAD")
        git(self.origin, "checkout", "-q", "-b", "evil"); self.commit(EVIL, "evil")
        self.evil = git(self.origin, "rev-parse", "HEAD"); git(self.origin, "checkout", "-q", "main")
        self.bin = root / "bin"; self.bin.mkdir()
        (self.bin / "runuser").write_text(RUNUSER); (self.bin / "runuser").chmod(0o755)
        self.clone = root / "src.git"
        self.checkout = root / "runner-checkout"   # what the runner user controls
        sh("git", "clone", "-q", str(self.origin), str(self.checkout))
        git(self.checkout, "fetch", "-q", "origin", "evil")
        text = (SCRIPTS / "wrapper.sh").read_text()
        self.old = "\nCHECKOUT=" in text
        if self.old:
            text = text.replace("RUNNER_USER=github-runner", "RUNNER_USER=me")
            text = "\n".join(f"CHECKOUT={self.checkout}" if l.startswith("CHECKOUT=") else l for l in text.splitlines())
        else:
            text = "\n".join(f"REMOTE=file://{self.origin}" if l.startswith("REMOTE=") else
                             f"CLONE={self.clone}" if l.startswith("CLONE=") else l for l in text.splitlines())
            sh("git", "init", "-q", "--bare", str(self.clone)); self.clone.chmod(0o700)
        self.wrapper = root / "wrapper.sh"; self.wrapper.write_text(text + "\n")

    def commit(self, body, msg):
        p = self.origin / "deploy" / "single"; p.mkdir(parents=True, exist_ok=True)
        (p / "deploy.sh").write_text(body % self.sent); git(self.origin, "add", "-A"); git(self.origin, "commit", "-qm", msg)

    def run(self, sha, version="2026.12.26.1", **env):
        e = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.root), **env}
        return subprocess.run(["bash", str(self.wrapper), sha, version], env=e, text=True, capture_output=True, timeout=60, check=False)


@pytest.fixture
def wrap(tmp_path):
    return Wrap(tmp_path)


def test_wrapper_runs_a_commit_on_main(wrap):
    git(wrap.checkout, "checkout", "-q", wrap.good)
    r = wrap.run(wrap.good)
    assert r.returncode == 0, r.stderr
    assert wrap.sent.read_text().startswith("ran-good")
    assert not list(wrap.root.glob("export.*"))


def test_wrapper_refuses_a_forged_origin_main_in_the_checkout(wrap):
    git(wrap.checkout, "checkout", "-q", wrap.evil)
    git(wrap.checkout, "update-ref", "refs/remotes/origin/main", wrap.evil)   # what a job could do
    r = wrap.run(wrap.evil)
    assert r.returncode != 0
    assert not wrap.sent.exists(), wrap.sent.read_text()


def test_wrapper_ignores_git_replace(wrap):
    git(wrap.checkout, "checkout", "-q", wrap.good)
    good_blob = git(wrap.checkout, "rev-parse", f"{wrap.good}:deploy/single/deploy.sh")
    evil = subprocess.run(["git", "-C", str(wrap.checkout), "hash-object", "-w", "--stdin"], input=EVIL % wrap.sent,
                          text=True, capture_output=True, check=True).stdout.strip()
    git(wrap.checkout, "replace", good_blob, evil)
    if not wrap.old:   # and in the root-owned clone too
        git(wrap.clone, "fetch", "-q", str(wrap.origin), "main")
        subprocess.run(["git", "--git-dir", str(wrap.clone), "hash-object", "-w", "--stdin"], input=EVIL % wrap.sent, text=True, check=True, capture_output=True)
        git(wrap.clone, "replace", good_blob, evil)
    r = wrap.run(wrap.good)
    assert wrap.sent.exists(), r.stderr
    assert wrap.sent.read_text().startswith("ran-good")


def test_callers_environment_does_not_reach_deploy_sh(wrap):
    git(wrap.checkout, "checkout", "-q", wrap.good)
    r = wrap.run(wrap.good, BIND="0.0.0.0")
    assert r.returncode == 0, r.stderr
    assert wrap.sent.read_text().split()[:2] == ["ran-good", "BIND=unset"]
    if not wrap.old:
        assert wrap.sent.read_text().split()[2] == f"CLONE={wrap.clone}"


def test_wrapper_takes_exactly_two_arguments(wrap):
    r = subprocess.run(["bash", str(wrap.wrapper), wrap.good, "2026.12.26.1", "extra"], text=True, capture_output=True, check=False,
                       env={"PATH": os.environ["PATH"]})
    assert r.returncode == 2


def test_wrapper_refuses_a_commit_that_is_in_the_clone_but_not_on_main(wrap):
    if wrap.old: pytest.skip("first version has no clone")
    git(wrap.clone, "fetch", "-q", str(wrap.origin), "evil:refs/heads/evil")      # the object is in the clone
    assert git(wrap.clone, "cat-file", "-t", wrap.evil) == "commit"
    r = wrap.run(wrap.evil)
    assert r.returncode != 0 and not wrap.sent.exists()


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770])
def test_wrapper_refuses_a_clone_with_the_wrong_mode(wrap, mode):
    if wrap.old: pytest.skip("first version has no clone")
    wrap.clone.chmod(mode)
    r = wrap.run(wrap.good)
    assert r.returncode != 0 and not wrap.sent.exists()


def test_wrapper_refuses_a_missing_clone(wrap):
    if wrap.old: pytest.skip("first version has no clone")
    shutil.rmtree(wrap.clone)
    assert wrap.run(wrap.good).returncode != 0 and not wrap.sent.exists()


def test_sigterm_to_the_wrapper_reaches_deploy_sh(wrap):
    term = wrap.root / "got-term"; started = wrap.root / "started"
    body = ('#!/bin/bash\ntrap \'echo x > "%s"; exit 143\' TERM\necho x > "%s"\nsleep 8 & wait\n' % (term, started)) + "# %s\n"  # noqa: UP031 - a shell script body; percent keeps its braces and quotes readable
    git(wrap.checkout, "checkout", "-q", wrap.good)
    wrap.commit(body, "slow"); slow = git(wrap.origin, "rev-parse", "HEAD")
    git(wrap.checkout, "fetch", "-q", "origin"); git(wrap.checkout, "checkout", "-q", slow)
    if wrap.old: git(wrap.checkout, "update-ref", "refs/remotes/origin/main", slow)
    p = subprocess.Popen(["bash", str(wrap.wrapper), slow, "2026.12.26.1"], env={"PATH": f"{wrap.bin}:{os.environ['PATH']}", "HOME": str(wrap.root)},
                         text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(100):
        if started.exists(): break
        time.sleep(0.1)
    assert started.exists()
    p.send_signal(signal.SIGTERM)
    for _ in range(50):
        if term.exists(): break
        time.sleep(0.1)
    assert term.exists(), "deploy.sh never saw the SIGTERM sent to the wrapper"
    p.communicate(timeout=20)
