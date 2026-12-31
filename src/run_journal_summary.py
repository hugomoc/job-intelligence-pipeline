"""The 00-summary file of a run (J-07): results per job, main reasons, counters, costs and times.

Built at the end from what the run itself learned while it worked; no database query, no request.
A run that crashed gets a shorter summary at the next start of the app, from its step files only.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re

from src import run_journal as rj

# Which reasons may be the main one, most decisive first, per objective. What still stops the job at
# the end of the run comes first: work that is owed, then the job's own page, then the search.
DESCRIPTION_ORDER = (rj.CLOSED, rj.SEARCH_LIMIT, rj.SITE_RATE_LIMITED, rj.SEARCH_PROVIDER, rj.PAGE_BLOCKED,
                     rj.PROTECTED_LINK, rj.UNREADABLE, rj.SEARCH_NO_MATCH, rj.AMBIGUOUS, rj.MISMATCH, rj.OWNERSHIP,
                     rj.UNSUPPORTED, rj.RETRY_WAIT, rj.SEARCH_REUSED, rj.SAVE_REFUSED)
LINK_ORDER = (rj.CLOSED, rj.SEARCH_LIMIT, rj.SITE_RATE_LIMITED, rj.SEARCH_PROVIDER, rj.OWNERSHIP, rj.MISMATCH,
              rj.UNSUPPORTED, rj.AMBIGUOUS, rj.SEARCH_NO_MATCH, rj.RETRY_WAIT, rj.SEARCH_REUSED, rj.PROTECTED_LINK,
              rj.PAGE_BLOCKED, rj.SAVE_REFUSED)
OBJECTIVE_WORDS = {"description": "No description", "link": "No usable link", "assessment": "Not scored"}
MOST_FREQUENT = 10                       # unrecognized sites named in the summary
NO_REASON = "no reason was recorded"
WORKED_ON = "Jobs this run worked on"
MISSING = "Jobs without a complete description"
PRICES_ENV = "JOB_PRICES_FILE"
PRICES_FILE = Path(__file__).resolve().parents[1] / "config" / "prices.json"


def unresolved_objective(outcome: rj.JobOutcome) -> str | None:
    """What is still not done for this job: its description, its link or its assessment (in that order)."""
    if outcome.description in ("missing", "partial", "deferred"):
        return "description"
    if outcome.link in ("protected", "unavailable"):
        return "link"
    if outcome.assessment == rj.NOT_SCORED:
        return "assessment"
    return None


def choose_main(outcome: rj.JobOutcome) -> rj.Reason | None:
    """One main reason for an unresolved job; the others stay contributing. Never the guessed board."""
    objective = unresolved_objective(outcome)
    if objective is None:
        return None
    candidates = [reason for reason in outcome.reasons if reason.words not in rj.NEVER_MAIN]
    order = {"description": DESCRIPTION_ORDER, "link": LINK_ORDER}.get(objective, ())
    for words in order:
        for reason in candidates:
            if reason.words == words and reason.objective in (objective, "any"):
                return reason
    for reason in candidates:
        if reason.objective == objective:
            return reason
    return rj.Reason(rj.UNCLEAR, "the evidence of this run does not settle it", objective)


def main_text(outcome: rj.JobOutcome) -> str:
    objective = unresolved_objective(outcome)
    if objective is None:
        return "Resolved"
    main = outcome.main or choose_main(outcome)
    return f"{OBJECTIVE_WORDS[objective]}: {main.text()}"


# --- Prices: only a price that was saved with its date; never an invented figure ------------------

def load_prices() -> dict:
    """``{"<provider or model>": {"unit": ..., "price": ..., "as_of": "YYYY-MM-DD", "source": ...}}``."""
    path = Path(os.environ.get(PRICES_ENV) or PRICES_FILE)
    try:
        prices = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    valid = {}
    for name, price in (prices.items() if isinstance(prices, dict) else ()):
        if (isinstance(price, dict) and price.get("as_of") and price.get("unit") in
                {"per_credit", "per_request", "per_million_input_tokens", "per_million_tokens"}
                and isinstance(price.get("price"), (int, float))):
            valid[name] = price
    return valid


def cost_text(name: str, use: rj.ProviderUse, prices: dict) -> str:
    price = prices.get(name)
    if price is None:
        return "Cost: not estimated, no price is saved for it (counts only)."
    unit, value, date = price["unit"], float(price["price"]), price["as_of"]
    if unit == "per_credit" and use.credits is not None:
        amount, basis = use.credits * value, f"{use.credits:g} reported credits × ${value:g} per credit"
    elif unit == "per_request":
        amount, basis = use.sent * value, f"{use.sent} requests × ${value:g} per request"
    elif unit == "per_million_tokens" and use.input_tokens is not None:
        tokens = (use.input_tokens or 0) + (use.output_tokens or 0) + (use.reasoning_tokens or 0)
        amount, basis = tokens / 1_000_000 * value, f"{tokens:,} tokens × ${value:g} per million"
    elif unit == "per_million_input_tokens" and use.input_tokens is not None:
        output = float(price.get("output_price", 0.0))
        amount = (use.input_tokens / 1_000_000 * value
                  + ((use.output_tokens or 0) + (use.reasoning_tokens or 0)) / 1_000_000 * output)
        basis = (f"{use.input_tokens:,} input tokens × ${value:g} and "
                 f"{(use.output_tokens or 0) + (use.reasoning_tokens or 0):,} output and reasoning tokens × "
                 f"${output:g} per million")
    else:
        return "Cost: not estimated, the provider reported no usage to apply the saved price to."
    return f"Cost: about ${amount:.4f}, an ESTIMATE ({basis}; price of {date})."


def provider_lines(journal: rj.Journal, prices: dict) -> list[str]:
    lines = []
    for name, use in sorted(journal.providers.items()):
        parts = [f"{name} ({use.kind}): requests sent {use.sent}", f"saved answers reused {use.reused}",
                 f"not sent because of a pause or a rule {use.not_sent}"]
        if use.failed:
            parts.append(f"failed {use.failed}")
        if use.kind == "ai":
            if use.input_tokens is None and use.output_tokens is None:
                parts.append("tokens: not reported")
            else:
                parts.append(f"tokens reported: input {use.input_tokens or 0:,}, output {use.output_tokens or 0:,}, "
                             f"reasoning {'not reported' if use.reasoning_tokens is None else f'{use.reasoning_tokens:,}'}")
        else:
            parts.append("credits: not reported by the provider" if use.credits is None
                         else f"credits reported by the provider: {use.credits:g}")
        lines.append("; ".join(parts) + ". " + cost_text(name, use, prices))
    return lines or ["No search provider, Google job listings or AI request was made."]


# --- The summary --------------------------------------------------------------------------------

def _counter_lines(journal: rj.Journal) -> list[str]:
    lines = []
    for name, definition in rj.COUNTERS.items():
        value = journal.counters.get(name)
        shown = "not measured in this run" if value is None and name not in journal.counted else str(value or 0)
        label, meaning = definition.split(":", 1)
        meaning = meaning.strip()
        lines.append(f"{label}: {shown}. ({meaning[:1].upper() + meaning[1:]})")
    return lines


def _email_lines(journal: rj.Journal) -> list[str]:
    groups = ("not a job alert", "job alert, but no jobs read", "could not be read", "unclear")
    by_source = defaultdict(Counter)
    for email in journal.emails:
        by_source[email["source"]][email["group"]] += 1
    if not by_source:
        return ["Every email that was read gave jobs, or no email was read."]
    lines = []
    for source in sorted(by_source):
        counts = by_source[source]
        lines.append(f"{source}: " + "; ".join(f"{group} {counts[group]}" for group in groups) + ".")
    for group in groups[1:]:
        found = [email for email in journal.emails if email["group"] == group]
        for email in found:
            reason = f" — {email['reason']}" if email["reason"] else ""
            lines.append(f"{group.capitalize()} ({email['source']}): \"{email['subject']}\"{reason}")
    return lines


def _step_time_lines(journal: rj.Journal) -> list[str]:
    lines, total = [], (datetime.now(timezone.utc) - journal.started).total_seconds()
    for step in rj.STEPS[1:]:
        state = journal.steps[step.code]
        if state.started is None or not state.lines:
            continue
        lines.append(f"{step.code} {step.title}: {rj._duration(state.seconds)} of work"
                     f" (first line {rj.stamp(state.started)}, last line {rj.stamp(state.last)}).")
    lines.append(f"Total time of the run: {rj._duration(total)}.")
    return lines


def _assessment_text(outcome: rj.JobOutcome) -> str:
    return outcome.assessment + (f" ({outcome.assessment_detail})" if outcome.assessment_detail else "")


def _assessment_lines(journal: rj.Journal) -> list[str]:
    read = journal.steps["01-emails"].jobs_in
    worked = [outcome for outcome in journal.jobs.values() if outcome.worked or outcome.record_key in read]
    counts = Counter(outcome.assessment for outcome in worked)
    ai_skip = sum(outcome.assessment == rj.SCORED and outcome.assessment_detail.endswith(" SKIP") for outcome in worked)
    return [f"Assessments: scored by AI in this run {counts[rj.SCORED]} (of them AI SKIP {ai_skip}); already had a "
            f"score {counts[rj.HAD_SCORE]}; SKIP by title without an AI call {counts[rj.TITLE_SKIP]}; not scored for "
            f"another reason {counts[rj.NOT_SCORED]}."]


def _far_lines(journal: rj.Journal) -> list[str]:
    from src.work_location import outside_accepted
    if not any(journal.far.values()):
        return ["Left out because they are far from home: none in this run."]
    parts = "; ".join(f"{name} {len(journal.far[name])}" for name, _ in rj.FAR_STEPS)
    different = len({journal.group_of.get(key, key) for jobs in journal.far.values() for key in jobs})
    return [f"Left out because they are far from home{outside_accepted()}: {parts}. These are separate counts: "
            f"one job can be in several, so they are never added up; different jobs: {different}."]


def _site_lines(journal: rj.Journal) -> list[str]:
    found = []
    for site, counts in sorted(journal.sites.items()):
        rejected = {name[len("rejected:"):]: count for name, count in counts.items() if name.startswith("rejected:")}
        found.append(f"Job site {site}: postings checked {counts['checked']}; matched {counts['matched']}; verified "
                     f"{counts['verified']}; rejected {sum(rejected.values())}"
                     + (" (" + "; ".join(f"{name} {count}" for name, count in sorted(rejected.items())) + ")"
                        if rejected else "")
                     + f"; accepted by the Workday legal-name rule (J-03) {counts['j03']}.")
    from src.run_journal_steps import known_site
    unknown = Counter()
    for domain, count in journal.unrecognized.items():
        if not known_site(domain):
            unknown[domain.removeprefix("www.")] += count
    if unknown:
        most = sorted(unknown.items(), key=lambda item: (-item[1], item[0]))[:MOST_FREQUENT]
        found.append(f"Sites not recognized: {len(unknown)} site(s), {sum(unknown.values())} posting address(es). The most "
                     "frequent: " + ", ".join(f"{domain} {count}" for domain, count in most)
                     + ". All of them are in 05-ats; job boards and sites that the app knows are not counted here.")
    return found or ["No posting was checked on a job site in this run."]


def _job_line(outcome: rj.JobOutcome) -> str:
    contributing = [reason.text() for reason in outcome.reasons
                    if outcome.main is None or reason.words != outcome.main.words or reason.detail != outcome.main.detail]
    return (f"{outcome.source or 'unknown source'}{rj.SEPARATOR}Description: {outcome.description}"
            + (f" (from {outcome.description_from})" if outcome.description_from else "")
            + f"; Application link: {outcome.link}; Posting: {outcome.posting}; Assessment: {_assessment_text(outcome)}"
            + f"{rj.SEPARATOR}{main_text(outcome)}"
            + (f"; contributing: {'; '.join(contributing)}" if contributing else ""))


@dataclass
class Counted:
    """Every job of the run, in exactly one of these four lists."""
    worked: list          # its turn in the description steps came; in a run without them, scored or checked
    later: list           # only asked on Google job listings, scored or checked
    emails: list          # read from an email of this run, and not worked on
    left_out: list        # not in an email of this run: left out in 03-selection, or by its title before scoring


def count_jobs(journal: rj.Journal) -> Counted:
    looks_up = "04-company-site" in rj.COMMAND_STEPS.get(journal.kind, rj.STEP_CODES)
    read, decided = journal.steps["01-emails"].jobs_in, journal.steps["03-selection"].jobs_in
    counted = Counted([], [], [], [])
    for key, outcome in journal.jobs.items():
        title_skip = outcome.assessment == rj.TITLE_SKIP                  # never sent to the AI: left out
        if outcome.looked_up or (outcome.worked and not looks_up and not title_skip):
            counted.worked.append(outcome)
        elif outcome.worked and not title_skip:
            counted.later.append(outcome)
        elif key in read:
            counted.emails.append(outcome)
        elif key in decided or title_skip:
            counted.left_out.append(outcome)
    return counted


def _why_not(journal: rj.Journal, outcome: rj.JobOutcome) -> tuple[str, str]:
    """Why this run did not work on a job, and, for a copy, why the job it copies was left out."""
    if outcome.record_key in journal.left_out:
        return journal.left_out[outcome.record_key]
    if outcome.assessment == rj.TITLE_SKIP:
        return outcome.assessment_detail.split(":")[0], ""
    if journal.not_reached:
        return journal.not_reached, ""
    if "03-selection" not in rj.COMMAND_STEPS.get(journal.kind, rj.STEP_CODES):
        return "this run only read emails", ""
    if journal.steps["03-selection"].started is None:
        return "the run ended before its jobs were chosen", ""
    return NO_REASON, ""


def _reason_lines(journal: rj.Journal, outcomes: list) -> list[str]:
    totals, details = Counter(), defaultdict(Counter)
    for outcome in outcomes:
        words, detail = _why_not(journal, outcome)
        totals[words] += 1
        if detail:
            details[words][detail] += 1
    return [f"{words}: {total}" + (" (" + "; ".join(f"{name} {count}" for name, count in details[words].most_common())
                                   + ")" if details[words] else "") for words, total in totals.most_common()]


def write_summary(journal: rj.Journal) -> None:
    """00-summary.log, short and readable. Every line has a time, the step and an event ID."""
    code = rj.SUMMARY
    counted = count_jobs(journal)
    worked = [outcome for outcome in journal.jobs.values() if outcome.worked]
    for outcome in worked:
        if outcome.looked_up and outcome.link == rj.NOT_CHECKED:
            outcome.add_reason(rj.Reason("the run ended during its turn"))
        outcome.main = choose_main(outcome)

    def say(text, job=None):
        journal._write_line(code, text, job=job)

    say(f"{rj.COMMAND_NAMES.get(journal.kind, 'Run')} {journal.run_id[:8]}: started {rj.stamp(journal.started)}, "
        f"ended {rj.stamp()}, outcome: {journal.outcome or 'unknown'}.")
    for line in journal.info_lines():
        say(line)
    if journal.problems:
        say("THE LOG IS INCOMPLETE: " + "; ".join(journal.problems) + ". The run itself went on.")
    say("Counters")
    for line in _counter_lines(journal):
        say(line)
    parts = (len(counted.worked), len(counted.later), len(counted.emails), len(counted.left_out))
    say(f"{WORKED_ON}: {parts[0]}.")
    say(f"Every job of this run, counted once: {sum(parts)}. Worked on: {parts[0]}; only in a later step (Google job "
        f"listings, AI scoring or the posting check): {parts[1]}; read from emails but not worked on: {parts[2]}; left "
        f"out, and not in an email of this run: {parts[3]}.")
    for line in (*_far_lines(journal), *_assessment_lines(journal)):
        say(line)
    say("Postings checked on job sites")
    for line in _site_lines(journal):
        say(line)
    say("Requests and costs, per provider")
    for line in provider_lines(journal, load_prices()):
        say(line)
    say("Time per step")
    for line in _step_time_lines(journal):
        say(line)
    missing = [outcome for outcome in counted.worked if unresolved_objective(outcome) == "description"]
    say(f"{MISSING}: {len(missing)}, by main reason and source (of the {len(counted.worked)} jobs this run worked on)")
    grouped = Counter((outcome.main.words, outcome.source or "unknown") for outcome in missing)
    by_reason = Counter(outcome.main.words for outcome in missing)
    for reason, total in by_reason.most_common():
        sources = "; ".join(f"{source} {count}" for (words, source), count in sorted(grouped.items())
                            if words == reason)
        say(f"{reason}: {total} ({sources})")
    say(f"Total: {sum(by_reason.values())} of {len(missing)}.")
    others = Counter((unresolved_objective(outcome), outcome.main.words) for outcome in worked
                     if unresolved_objective(outcome) in ("link", "assessment"))
    if others:
        say("Jobs with a complete description that are still not resolved, by main reason")
        for (objective, reason), total in sorted(others.items()):
            say(f"{OBJECTIVE_WORDS[objective]}: {reason}: {total}")
    for title, outcomes in (("Read from emails but not worked on", counted.emails),
                            ("Left out, and not in an email of this run", counted.left_out)):
        if outcomes:
            say(f"{title}: {len(outcomes)}, by reason (each job's own line is in 03-selection)"
                if journal.steps["03-selection"].jobs_in else f"{title}: {len(outcomes)}, by reason")
            for line in _reason_lines(journal, outcomes):
                say(line)
            say(f"Total: {len(outcomes)} of {len(outcomes)}.")
    say("Emails without jobs, by source")
    for line in _email_lines(journal):
        say(line)
    say(f"Results per job ({len(worked)} jobs: worked on, or only in a later step; the others are listed with their "
        "reasons in 03-selection)")
    for outcome in sorted(worked, key=lambda o: (unresolved_objective(o) is None, o.source, o.title.casefold())):
        say(_job_line(outcome), job=dict(record_key=outcome.record_key, title=outcome.title,
                                         company_name=outcome.company))
    say(f"Private values removed from the logs (keys, tokens, email addresses, tracking parts of links): "
        f"{journal.removed}.")
    say(f"Errors: {journal.errors} (each is in errors.log and in its own step's file).")


# --- The main numbers, for the page: read back from the saved summary, so they outlive the app -----

SHOWN_NUMBERS = (("Jobs read from emails", rj.COUNTERS["job_observations"].split(":")[0]), ("Jobs worked on", WORKED_ON),
                 ("New descriptions", rj.COUNTERS["newly_recovered_complete"].split(":")[0]),
                 ("Scored by AI", "Assessments: scored by AI in this run"),
                 ("Still no description", MISSING), ("Errors", "Errors"))


def saved_numbers(directory: Path) -> dict[str, int]:
    """The main numbers of a saved run; none when it has no summary with totals (a crashed or an older run)."""
    try:
        path = Path(directory) / rj.part_name(rj.SUMMARY, 1)
        facts = path.stat()
        return dict(_saved_numbers(Path(directory), facts.st_mtime_ns, facts.st_size))
    except OSError:
        return {}


@lru_cache(maxsize=32)
def _saved_numbers(directory: Path, _changed: int, _size: int) -> tuple:
    found, looked_up, missing = {}, 0, 0
    for raw in rj.read_lines(directory, rj.SUMMARY):
        line = rj.parse(raw)
        if line.record_key:
            # A job whose turn came always has a link result; one that was only read from an email never has.
            if "; Application link: not checked;" not in line.text:
                looked_up += 1
                missing += "No description: " in line.text
            continue
        for label, start in SHOWN_NUMBERS:
            if label not in found and (match := re.match(re.escape(start) + r":? ([\d,]+)\b", line.text)):
                found[label] = int(match.group(1).replace(",", ""))
    if found and "Jobs worked on" not in found:
        # A summary written before December 30, 2026 also counted the jobs that were only read from emails.
        found.update({"Jobs worked on": looked_up, "Still no description": missing})
    return tuple((label, found[label]) for label, _ in SHOWN_NUMBERS if label in found)


def write_crash_summary(directory: Path, marker: dict, started: datetime) -> None:
    """For a run that stopped without finishing: what its step files hold."""
    directory = Path(directory)
    lines, last, highest = Counter(), None, 0
    jobs = defaultdict(set)
    for code in (*rj.STEP_CODES[1:], rj.ERRORS):
        for raw in rj.read_lines(directory, code):
            line = rj.parse(raw)
            lines[code] += 1
            if line.moment and (last is None or line.moment > last):
                last = line.moment
            if line.event.startswith("E") and line.event[1:].isdigit():
                highest = max(highest, int(line.event[1:]))
            if line.record_key:
                jobs[code].add(line.record_key)
    stream = rj._Stream(directory, rj.SUMMARY)
    seq = highest

    def say(text):
        nonlocal seq
        seq += 1
        cleaned, _ = rj.scrub(text)
        stream.write((rj.SEPARATOR.join([rj.stamp(), rj.SUMMARY, f"E{seq:07d}", cleaned]) + "\n").encode())

    try:
        say(f"{rj.COMMAND_NAMES.get(marker.get('kind'), 'Run')} {str(marker.get('run_id', directory.name))[:8]}: started "
            f"{rj.stamp(started)}. THE RUN DID NOT FINISH: the app, its process or the computer stopped"
            + (f" after {rj.stamp(last)}" if last else "") + ".")
        info = rj.run_info(directory)
        if info.get("code"):
            from src.code_version import lines as code_lines
            for line in code_lines(info["code"]):
                say(line)
        if info.get("settings"):
            say("Settings: " + "; ".join(f"{name} {value}" for name, value in info["settings"].items()) + ".")
        say("This summary was written at the next start of the app, from the step files only. Every complete "
            "line written before the stop is kept; the totals of each step, the four results per job and the "
            "costs were not built.")
        for code in (*rj.STEP_CODES[1:], rj.ERRORS):
            if lines[code]:
                say(f"{code}: {lines[code]} lines" + (f" about {len(jobs[code])} jobs" if jobs[code] else "") + ".")
    finally:
        stream.close()
