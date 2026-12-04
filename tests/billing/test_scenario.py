"""Criterion 11: `python scripts/run_scenario.py billing` runs three full months on the
demo building and prints a balanced balance sheet (exit code 0 only when it balances)."""
from __future__ import annotations

import re
import subprocess
import sys

from tests.conftest import REPO


def test_billing_scenario_prints_a_balanced_sheet(tmp_path):
    workdir = tmp_path / "scenario"
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "run_scenario.py"), "billing", "--workdir", str(workdir)],
                            capture_output=True, text=True, cwd=REPO, timeout=600)
    out = result.stdout
    assert result.returncode == 0, out[-3000:] + result.stderr[-3000:]
    assert "BALANCED / המאזן מאוזן" in out and "NOT BALANCED" not in out
    for period in ("2026-12", "2027-01", "2027-02"):                      # three full months, each one closed
        assert f"=== {period} ===" in out
        assert re.search(rf"closing {period}: .*month can be closed: yes", out)
    assert re.search(r"UNEXPLAINED DIFFERENCE\s+0\.00", out)
    # the printed identity really adds up: computed bank balance == imported lines == the bank's own balance
    figures = {label: int(value.replace(",", "").replace(".", "")) for label, value in re.findall(
        r"(COMPUTED BANK BALANCE|bank balance from the imported lines|the bank's own running balance on its last line|"
        r"LEDGER BALANCE \(opening \+ income - expenses\)|Bank balance before the first bank line)\s+(-?[\d,]+\.\d\d)", out)}
    assert len(figures) == 5
    assert figures["COMPUTED BANK BALANCE"] == figures["bank balance from the imported lines"] \
        == figures["the bank's own running balance on its last line"]

    def amount(label: str) -> int:
        return int(re.search(re.escape(label) + r"\s+(-?[\d,]+\.\d\d)", out).group(1).replace(",", "").replace(".", ""))

    ledger = (amount("Bank balance before the first bank line") + amount("+ income, history before 01.12.2026")
              - amount("- expenses, history") + amount("+ income in the three months") - amount("- expenses in the three months"))
    assert ledger == figures["LEDGER BALANCE (opening + income - expenses)"]
    assert "unit  7: claim_ready" in out and "warning_letter" in out
    assert (workdir / "scenario.db").is_file()


def test_scenario_refuses_to_wipe_a_foreign_directory(tmp_path):
    (tmp_path / "precious.txt").write_text("keep me", encoding="utf-8")
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "run_scenario.py"), "billing", "--workdir", str(tmp_path)],
                            capture_output=True, text=True, cwd=REPO, timeout=120)
    assert result.returncode != 0 and (tmp_path / "precious.txt").read_text(encoding="utf-8") == "keep me"
