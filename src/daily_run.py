"""The daily run from the command line: emails, descriptions, job board search, scoring.

    python -m src.daily_run [--skip-ats-search]

The same steps, limits and lock as "Ingest, enrich and score" in the app.
"""
from __future__ import annotations

import argparse
import sys

from src import run_lock
from src.workflow_observability import cli


def _steps(arguments) -> None:
    from src.ui import daily_workflow_service as service
    ingestion = service.run_email_ingestion()
    print(f"New jobs from emails: {ingestion.inserted_jobs}")
    enrichment = service.run_description_enrichment(search_request_limit=arguments.search_limit)
    print(f"Descriptions updated: {enrichment.descriptions_updated}")
    try:
        report = service.run_job_board_search(enabled=False if arguments.skip_ats_search else None,
                                              enrichment_summary=enrichment, tell=print)
        print("\n".join(report.lines))
    except service.DailyWorkflowError as error:
        print(f"{error} The next run continues it.")             # scoring goes on without it
    scoring = service.run_unscored_job_backlog(resume_hash=None, limit=arguments.score_limit, minimum_rule_score=0,
                                               workflow="ingest_enrich_score", enrichment_summary=enrichment)
    print(f"New job scores saved: {scoring.scores_saved}")


def main(arguments=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--skip-ats-search", action="store_true", help="run everything except the job board search")
    parser.add_argument("--score-limit", type=int, default=20, help="jobs to score at most (default: 20)")
    parser.add_argument("--search-limit", type=int, default=25, help="searches for descriptions at most (default: 25)")
    arguments = parser.parse_args(arguments)
    if arguments.score_limit < 1 or arguments.search_limit < 0:
        parser.error("the limits must be positive")
    if not run_lock.acquire():
        print(run_lock.MESSAGE)
        return 1
    from src.ui.daily_workflow_service import DailyWorkflowError
    try:
        cli("daily")(_steps)(arguments)
    except DailyWorkflowError as error:
        print(f"The run stopped: {error}")
        return 1
    finally:
        run_lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
