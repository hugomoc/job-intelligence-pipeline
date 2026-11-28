"""Regression: one database, overlapping connection-local scoring snapshots."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from src import candidate_assessments as assessments, description_attachment as attachments
from src.repositories import recommendation_repository as repo


class ConnectionScopedFiltersTests(unittest.TestCase):
    def test_overlapping_connections_and_refresh_keep_snapshots_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "filters.duckdb")
            with duckdb.connect(path) as first, duckdb.connect(path) as second:
                def register(connection, key):
                    with (
                        patch.object(assessments, "completed_record_keys", return_value={key}),
                        patch.object(repo, "automatic_statuses", return_value={key: "applied"}),
                        patch.object(attachments, "active_attachment_record_keys", return_value={key}),
                    ):
                        assessments.register_completed_filter(connection, key)
                        repo.register_automatic_status_filter(connection)
                        attachments.register_attachment_function(connection)

                sql = """WITH jobs(record_key) AS (VALUES ('first'), ('second'), (NULL))
                    SELECT record_key,
                           candidate_has_completed(jobs.record_key),
                           automatic_status_is_new(jobs.record_key),
                           description_attachment_active(jobs.record_key)
                    FROM jobs ORDER BY record_key NULLS LAST"""
                first_expected = [('first', True, False, True), ('second', False, True, False),
                                  (None, False, True, False)]
                second_expected = [('first', False, True, False), ('second', True, False, True),
                                   (None, False, True, False)]
                register(first, "first")
                self.assertEqual(first.execute(sql).fetchall(), first_expected)
                register(second, "second")
                self.assertEqual(first.execute(sql).fetchall(), first_expected)
                self.assertEqual(second.execute(sql).fetchall(), second_expected)
                # Refreshing the snapshot must not reuse stale keys or affect another connection.
                register(first, "second")
                self.assertEqual(first.execute(sql).fetchall(), second_expected)
                with (
                    patch.object(assessments, "completed_record_keys", return_value=set()),
                    patch.object(repo, "automatic_statuses", return_value={"first": "new"}),
                    patch.object(attachments, "active_attachment_record_keys", return_value=set()),
                ):
                    assessments.register_completed_filter(first, "none")
                    repo.register_automatic_status_filter(first)
                    attachments.register_attachment_function(first)
                self.assertEqual(first.execute(sql).fetchall(), [
                    ('first', False, True, False), ('second', False, True, False),
                    (None, False, True, False)])
                self.assertEqual(second.execute(sql).fetchall(), second_expected)
            with duckdb.connect(path) as fresh:
                with self.assertRaises(duckdb.CatalogException):
                    fresh.execute("SELECT candidate_has_completed('first')")


    def test_real_backlog_loader_with_an_overlapping_connection(self):
        from src import database
        from src.test_candidate_assessments import JD, NEW, migrate
        from src.test_recommendation_repository import seed_review_job, with_temp_review_database
        from src.ui.daily_workflow_service import load_scoring_backlog_status

        def scenario():
            migrate(keys=("completed",))
            seed_review_job("unscored", "Data Engineer", description=JD)
            with database.get_connection() as connection:
                for key in ("completed", "unscored"):
                    connection.execute("""
                        INSERT INTO job_matches(record_key,search_id,search_title,match_score,
                            title_score,location_score,keyword_score,freshness_score,
                            matched_keywords,excluded_keywords,reasons,is_recommended,needs_review)
                        VALUES (?, 's', 'Data Engineer',90,90,90,90,90,'[]','[]','[]',true,false)
                        """, [key])
            expected = load_scoring_backlog_status(NEW, 0)
            self.assertEqual(expected.unscored_candidates, 1)
            self.assertEqual(expected.cached_scores, 1)
            with database.get_connection() as overlapping:
                repo.register_exact_posting_identity_function(overlapping)
                assessments.register_completed_filter(overlapping, NEW)
                repo.register_automatic_status_filter(overlapping)
                attachments.register_attachment_function(overlapping)
                for _ in range(2):
                    self.assertEqual(load_scoring_backlog_status(NEW, 0), expected)

        with_temp_review_database(scenario)


if __name__ == "__main__":
    unittest.main()
