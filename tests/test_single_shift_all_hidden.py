"""#564: the "Every site" view of the last shift hides what the Findings list hides."""
from __future__ import annotations

import time

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import EQ, SITE, app, served  # noqa: F401 - fixtures


def test_every_site_hides_a_finding_the_findings_list_hides_from_a_limited_reader(app, served):  # noqa: F811 - fixtures
    """A finding at the reader's site about a unit outside their scope (one moved since) is on no list of theirs."""
    now = time.time()
    with app.pool.connection() as conn:
        for n, subject, title in ((50, EQ["zulu.ahu1"], "ZULU moved unit"), (51, EQ["alpha.ahu1"], "alpha plain")):
            fid = conn.execute(
                "INSERT INTO findings (site, number, kind, subject, title, class, state, first_seen, last_seen, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                (SITE["alpha"], n, "manual", subject, title, "comfort", "new", now, now, now, now)).fetchone()[0]
            conn.execute("INSERT INTO finding_events (finding_id, at, who, who_kind, action) VALUES (?,?,?,?,?)",
                         (fid, now - 60, "Night Nora", "user", "snoozed"))
    base, h = served
    said = requests.get(base + "/morning", params={"site": "all"}, headers=h["operator"], timeout=30).text
    assert "alpha plain" in said and "ZULU moved unit" not in said
    assert "ZULU moved unit" in requests.get(base + "/morning", params={"site": "all"}, headers=h["admin"], timeout=30).text
