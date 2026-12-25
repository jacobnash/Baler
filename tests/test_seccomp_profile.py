"""docker/seccomp/baler.json is Docker's default seccomp profile plus one rule, and nothing else.

The rule lets the sandbox's namespace layer (baler.single.sandbox: unshare(CLONE_NEWUSER | CLONE_NEWNET))
work in the container. docker/seccomp/README.md says why and what it does not allow.

Regenerate baler.json after updating the vendored default:

    python tests/test_seccomp_profile.py --write
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

SECCOMP = Path(__file__).resolve().parent.parent / "docker" / "seccomp"
DEFAULT = SECCOMP / "default-moby-profiles-seccomp-v0.2.3.json"
# BALER_SECCOMP_PROFILE: check another file instead (to see this test fail on a widened copy)
PROFILE = Path(os.environ.get("BALER_SECCOMP_PROFILE") or SECCOMP / "baler.json")
DEFAULT_SHA256 = "536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74"

CLONE_NEWUSER, CLONE_NEWNET = 0x10000000, 0x40000000
RULE = {"names": ["unshare"], "action": "SCMP_ACT_ALLOW",
        "args": [{"index": 0, "value": CLONE_NEWUSER | CLONE_NEWNET, "op": "SCMP_CMP_EQ"}]}
NAMESPACE_CALLS = {"unshare", "clone", "clone3", "setns", "mount", "umount", "umount2", "mount_setattr",
                   "move_mount", "open_tree", "fsopen", "fsmount", "fsconfig", "fspick", "pivot_root", "chroot"}


def expected() -> dict:
    out = json.loads(DEFAULT.read_text())
    out["syscalls"].append(copy.deepcopy(RULE))
    return out


def render(profile: dict) -> str:
    return json.dumps(profile, indent="\t")  # the vendored default's own layout: the diff is the rule alone


def test_default_is_the_vendored_upstream_file():
    import hashlib
    assert hashlib.sha256(DEFAULT.read_bytes()).hexdigest() == DEFAULT_SHA256


def test_profile_is_default_plus_one_rule():
    got = json.loads(PROFILE.read_text())
    assert got == expected()
    assert PROFILE.read_text() == render(expected())


def test_the_added_rule_is_unshare_of_exactly_user_and_net():
    default, got = json.loads(DEFAULT.read_text()), json.loads(PROFILE.read_text())
    added = [r for r in got["syscalls"] if r not in default["syscalls"]]
    assert added == [RULE]
    (arg,) = added[0]["args"]
    assert added[0]["names"] == ["unshare"]
    assert (arg["index"], arg["op"], arg["value"]) == (0, "SCMP_CMP_EQ", 0x50000000)
    assert "includes" not in added[0] and "excludes" not in added[0]


def test_no_other_namespace_or_mount_rule_is_relaxed():
    default, got = json.loads(DEFAULT.read_text()), json.loads(PROFILE.read_text())
    assert {k: v for k, v in got.items() if k != "syscalls"} == {k: v for k, v in default.items() if k != "syscalls"}
    before = [r for r in default["syscalls"] if NAMESPACE_CALLS & set(r["names"])]
    after = [r for r in got["syscalls"] if NAMESPACE_CALLS & set(r["names"])]
    assert after == before + [RULE]
    assert got["defaultAction"] == "SCMP_ACT_ERRNO"


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        (SECCOMP / "baler.json").write_text(render(expected()))
    else:
        sys.exit("usage: python tests/test_seccomp_profile.py --write")
