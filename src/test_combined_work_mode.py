"""J-02: a labelled "On-Site / Hybrid" is Hybrid (user decision, December 28, 2026). Offline."""
import json

import pytest

from src import text_results, work_location
from src.test_location_order import read, row
from src.work_location import CONFLICTING, HYBRID, NOT_STATED, ON_SITE, REMOTE, read_description

AARATECH = "Work Mode: On-Site / Hybrid"


def work_type(text, location="Dallas, TX", **values):
    return read(row(location, text, **values))[1].work_type


@pytest.mark.parametrize("value", [
    "On-Site / Hybrid", "Hybrid / On-Site", "On-site or Hybrid", "Hybrid or Onsite", "On-Site, Hybrid", "Hybrid, On-Site",
    "On-Site | Hybrid", "Hybrid | On-Site", "on site/hybrid", "On-Site, or Hybrid"])
@pytest.mark.parametrize("label", ["Work Mode: ", "**Work Mode:** ", "Workplace type - ", "Job Location Type:\n"])
def test_on_site_and_hybrid_together_are_hybrid(label, value):
    assert work_type(f"Data Engineer\n{label}{value}\nPay: $70,000") == HYBRID


# What the code before this change answers. Values that include remote keep it.
@pytest.mark.parametrize("value, before", [
    ("Hybrid or Remote", NOT_STATED), ("Hybrid / Remote", NOT_STATED), ("Remote / Hybrid", NOT_STATED),
    ("Remote or On-Site", NOT_STATED), ("On-Site / Hybrid / Remote", NOT_STATED), ("Hybrid / On-Site / Remote", NOT_STATED),
    ("On-Site or Hybrid or fully remote", NOT_STATED), ("On-Site / Hybrid (remote possible)", NOT_STATED),
    ("Remote / On-Site / Hybrid", NOT_STATED), ("On-Site / Remote / Hybrid", NOT_STATED),
    ("On-Site, Hybrid, Remote", ON_SITE), ("On-Site | Hybrid | Remote", ON_SITE), ("Hybrid, Remote", HYBRID),
    ("On-Site", ON_SITE), ("Hybrid", HYBRID), ("Remote", REMOTE)])
def test_other_values_are_read_as_before(value, before):
    assert work_type(f"Data Engineer\nWork Mode: {value}\nPay: $70,000") == before


@pytest.mark.parametrize("next_line", ["Remote: No", "Remote support experience is a plus", "Job type: Full-time"])
def test_the_next_line_is_not_part_of_the_value(next_line):
    assert work_type(f"{AARATECH}\n{next_line}") == HYBRID


def test_hybrid_as_a_skill_is_not_a_work_mode():
    assert work_type("Work setting: On-site, hybrid cloud environment") == ON_SITE


def test_another_source_that_says_remote_keeps_the_conflict_rule():
    assert work_type(AARATECH, "Remote") == CONFLICTING                         # same level: sources disagree
    official = dict(official="Dallas, TX", description_source="employer")
    assert work_type(AARATECH, "Remote", **official) == HYBRID                  # the employer's own text wins
    _, work = read(row("Dallas, TX", AARATECH), row("Remote"))
    assert (work.work_type, work.group) == (CONFLICTING, "unclear")


def test_a_reading_saved_before_the_change_is_not_used(tmp_path, monkeypatch):
    """Also when the application was still running while its files were updated: it then saves the
    old answers with the digest of the new files."""
    text = f"{AARATECH}\nA text only this test reads."
    path = tmp_path / "readings.json"
    monkeypatch.setattr(text_results, "results_path", lambda: path)
    monkeypatch.setattr(text_results, "_restored", set())
    for reader in text_results._readers.values():
        monkeypatch.setattr(reader, "answers", {})
    path.write_text(json.dumps({"rules": text_results.rules_digest(), "readers": {
        "work": {text_results.digest(text): [[], [], []]}}}))
    text_results.restore()
    assert read_description(text).modes >= {HYBRID}
    assert work_location._facts.answers
