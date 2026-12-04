"""Criterion 11: `python scripts/run_scenario.py dispatch` runs every scenario of the
package on the demo building and prints a timeline; exit code 0 only when all its checks hold."""
from __future__ import annotations

import re
import subprocess
import sys

from tests.conftest import REPO


def test_dispatch_scenario_runs_every_flow_and_prints_a_timeline(tmp_path):
    workdir = tmp_path / "scenario"
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "run_scenario.py"), "dispatch", "--workdir", str(workdir)],
                            capture_output=True, text=True, cwd=REPO, timeout=600)
    out = result.stdout
    assert result.returncode == 0, out[-4000:] + result.stderr[-3000:]
    assert "DISPATCH SCENARIO OK" in out and "[FAILED]" not in out
    for number in range(1, 11):                                    # the ten parts, each with its header
        assert re.search(rf"^=== {number}\. ", out, re.MULTILINE), number
    assert len(re.findall(r"\[ok\]", out)) >= 30
    # a regular call end to end
    assert re.search(r"timeline of ticket \d+:\n(?:.*\n)*?.*opened(?:.*\n)*?.*triage(?:.*\n)*?.*assigned(?:.*\n)*?.*scheduled"
                     r"(?:.*\n)*?.*done_by_vendor(?:.*\n)*?.*verified(?:.*\n)*?.*expense_recorded(?:.*\n)*?.*closed", out)
    for route in ("'route': 'instant'", "'route': 'one_quote'", "'route': 'three_quotes'"):
        assert route in out
    # the night emergency with one unanswered vendor: rows at minutes 0, 5, 10
    emergency = out[out.index("=== 5. "):out.index("=== 6. ")]
    minutes = [(int(minute), channel, result) for minute, channel, result in
               re.findall(r"minute\s+(\d+)\s+attempt \d\s+(\w+)\s+.*?\s(no_answer|accepted)\n", emergency)]
    assert minutes == [(0, "whatsapp", "no_answer"), (0, "voice", "no_answer"), (5, "voice", "no_answer"),
                       (10, "whatsapp", "accepted"), (10, "voice", "accepted")]
    assert "[EMERGENCY]" in emergency and "17.12 02:00" in emergency and "emergency_accepted" in emergency
    # nobody answers: the owner at minute 15
    unanswered = out[out.index("=== 6. "):out.index("=== 7. ")]
    assert re.search(r"minute 15\s+attempt 4\s+voice\s+owner:person:\d+", unanswered)
    assert (workdir / "scenario.db").is_file()
    assert list((workdir / "files").rglob("*ticket-*-incident.pdf")) and list((workdir / "files").rglob("*ticket-*-quotes.pdf"))


def test_quiet_mode_prints_only_the_result(tmp_path):
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "run_scenario.py"), "dispatch", "--workdir",
                             str(tmp_path / "s"), "--quiet"], capture_output=True, text=True, cwd=REPO, timeout=600)
    assert result.returncode == 0 and result.stdout.strip().startswith("DISPATCH SCENARIO OK")
