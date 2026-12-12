import ast
from email.message import EmailMessage
from pathlib import Path

from bs4 import BeautifulSoup

from src.connectors.yahoo_imap import extract_email_content, extract_links
from src.database import create_job_fingerprint, create_record_key
from src.enrichment.job_identity import location_compatibility
from src.matching.job_matcher import calculate_location_score
from src.parsers.builtin import parse_builtin_email
from src.residency_eligibility import ELIGIBLE, INELIGIBLE, Residency, evaluate_residency


SAMPLE_TEXT = """
Find top Jobs at Built In
Job Preferences
Data Engineer,
San Diego, CA, USA, Hybrid, In Office, Remote, Mid Level, Senior Level
Coinbase
Software Engineer, Data Platform Team
Remote
USA
$152,405-$179,300
Coinbase
Staff Analytics Engineer, Compliance Data
Remote
USA
$207,485-$244,100
Get More Recommendations
"""
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/authentic_email_replay/builtin.html"


def test_builtin_jobs_are_extracted() -> None:
    jobs = parse_builtin_email(
        text=SAMPLE_TEXT,
        html=None,
        links=[
            "https://builtin.com/job/software-engineer-data-platform-team/10571814",
            "https://builtin.com/job/staff-analytics-engineer-compliance-data/10570366",
        ],
    )

    assert len(jobs) == 2
    assert jobs[0]["source"] == "builtin"
    assert jobs[0]["company_name"] == "Coinbase"
    assert jobs[0]["title"] == "Software Engineer, Data Platform Team"
    assert jobs[0]["location"] == "Remote"
    assert jobs[0]["salary_text"] == "$152,405-$179,300"
    assert jobs[1]["title"] == "Staff Analytics Engineer, Compliance Data"


def main() -> None:
    test_builtin_jobs_are_extracted()
    test_builtin_digest_preserves_advertised_geography_and_work_arrangement()
    test_builtin_nested_fields_and_missing_salary_use_card_boundaries()
    test_builtin_malformed_digest_does_not_fall_back_to_positional_parsing()
    test_builtin_locations_keep_downstream_filters_and_record_keys_compatible()
    print("Built In parser tests passed.")


def test_builtin_digest_preserves_advertised_geography_and_work_arrangement() -> None:
    message = EmailMessage()
    message.set_content(FIXTURE.read_text(encoding="utf-8"), subtype="html", cte="base64")
    text, html = extract_email_content(message)
    anchors = BeautifulSoup(html, "html.parser").select("td.padded-item a[href]")
    jobs = parse_builtin_email(text=text, html=html, links=extract_links(html, text))
    assert len(jobs) == 5
    for anchor, job in zip(anchors, jobs):
        company, title, mode, location, *salary = anchor.stripped_strings
        assert job["apply_url"] == anchor["href"]
        assert job["source_job_id"] is None
        assert (job["company_name"], job["title"]) == (company, title)
        assert job["location"] == f"{location} ({mode})"
        assert job["salary_text"] == (salary[0] if salary else None)
    assert jobs[0]["location"] == "San Diego, CA (In Office)"
    assert jobs[1]["location"] == "United States (Remote)"
    assert jobs[1]["salary_text"] is None


def test_builtin_nested_fields_and_missing_salary_use_card_boundaries() -> None:
    html = FIXTURE.read_text(encoding="utf-8").replace(
        "Senior Data &amp; Analytics Engineer</div>",
        "<strong>Senior Data</strong> &amp; <em>Analytics Engineer</em></div>",
        1,
    ).replace(
        "<span>In Office</span><span>San Diego, CA</span>",
        "<div><div><span><b>In</b> Office</span></div>"
        "<div><span>San Diego, <strong>CA</strong></span></div></div>",
        1,
    )
    jobs = parse_builtin_email(html=html)
    assert len(jobs) == 5
    assert jobs[0]["title"] == "Senior Data & Analytics Engineer"
    assert jobs[0]["location"] == "San Diego, CA (In Office)"
    assert jobs[1]["salary_text"] is None


def test_builtin_malformed_digest_does_not_fall_back_to_positional_parsing() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    for failure in ("invalid URL", "missing URL", "missing workplace", "malformed salary", "orphaned card"):
        soup = BeautifulSoup(html, "html.parser")
        first = soup.select_one("td.padded-item a")
        if failure == "invalid URL":
            first["href"] = "https://example.invalid/navigation"
        elif failure == "missing URL":
            del first["href"]
        elif failure == "missing workplace":
            first.select("span")[1].decompose()
        elif failure == "malformed salary":
            first.select("span")[-1].string = "unparsed compensation"
        else:
            soup.body.append(first.extract())
        assert parse_builtin_email(text=SAMPLE_TEXT, html=str(soup)) == [], failure


def test_builtin_locations_keep_downstream_filters_and_record_keys_compatible() -> None:
    jobs = parse_builtin_email(html=FIXTURE.read_text(encoding="utf-8"))
    office, remote, *_ = jobs
    tree = ast.parse((ROOT / "streamlit_app.py").read_text(encoding="utf-8"))
    get_city = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "get_city")
    namespace = {}
    exec(compile(ast.Module(body=[get_city], type_ignores=[]), "streamlit_app.py", "exec"), namespace)
    assert namespace["get_city"](remote["location"]) == "Remote"
    assert namespace["get_city"](office["location"]) == "San Diego"
    assert calculate_location_score(remote["location"], None, True) == 20

    assert evaluate_residency(None, remote["location"], Residency("US", "CA")).status == ELIGIBLE
    assert evaluate_residency(
        "Applicants must reside in California.", remote["location"], Residency("US", "AZ")
    ).status == INELIGIBLE
    source = "jobposting_json_ld"
    assert location_compatibility(office["location"], "San Diego, CA", source)[0] == "compatible"
    assert location_compatibility(office["location"], "Phoenix, AZ", source)[0] == "mismatch"
    assert location_compatibility(remote["location"], "Remote, Canada", source)[0] == "mismatch"

    legacy_remote = dict(remote, location="Remote")
    assert create_record_key(remote, "previous-alert") == create_record_key(legacy_remote, "previous-alert")
    assert create_job_fingerprint(remote) != create_job_fingerprint(legacy_remote)


if __name__ == "__main__":
    main()
