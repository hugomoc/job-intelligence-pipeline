"""Standalone regression tests for the indexed, deterministic history matcher."""

from datetime import datetime, timedelta, timezone
import unittest

from src.similar_role_history import (
    HistoryIndex, LookupStats, PostingObservation, normalized_complete_description, role_key,
)


LOCATION = "United States (Remote)"
CURRENT = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
OLDER = CURRENT - timedelta(days=26)
ACTION = CURRENT - timedelta(days=5)
JD = (
    "Responsibilities: Design and maintain operational reports for distributed teams. "
    "Document reliable batch processing and create procedures for data review. "
    "Requirements: At least 5 years of experience with C++ and pipeline monitoring. "
    "Travel is not required for daily operations or annual planning. "
) * 3
OTHER_JD = JD.replace("operational reports", "clinic scheduling")
PARTIAL = "Responsibilities: Maintain our batch processing infrastructure."


def observation(key, *, group=None, source="linkedin", native_id=None, title="Senior Data Engineer",
                company="Example Analytics", location=LOCATION, description=JD, discovered=OLDER,
                status="applied", action=ACTION, scope=None, official_company=None, official_location=None):
    return PostingObservation(key, group or key, f"{source}|{native_id or key}", False, False,
                              company, title, location, description, discovered, None, status,
                              action, scope, official_company, official_location)


def current(**changes):
    return observation("current", **(dict(discovered=CURRENT, status=None, action=None) | changes))


class SimilarRoleHistoryTests(unittest.TestCase):
    def test_label_normalization_is_conservative(self):
        exact = role_key("Example Analytics", "Senior C++ Engineer — Data II", LOCATION)
        self.assertIsNotNone(exact)
        self.assertEqual(exact, role_key("  EXAMPLE  ANALYTICS ", "senior C++ engineer - data II", LOCATION.lower()))
        for other in (
            ("Example Analytics, LLC", "Senior C++ Engineer — Data II", LOCATION),
            ("Example Analytics", "Senior C Engineer — Data II", LOCATION),
            ("Example Analytics", "Senior C++ Engineer — Data III", LOCATION),
            ("Example Analytics", "Senior C++ Engineer — Security II", LOCATION),
            ("Example Analytics", "Senior C++ Engineer — Data II", "Remote (United States)"),
        ):
            self.assertNotEqual(exact, role_key(*other))
        self.assertIsNotNone(role_key("Example Analytics", "Remote Sensing Engineer", "San Diego, CA (Hybrid)"))
        explicit_country = role_key("Example Analytics", "Engineer", "US (Remote)")
        self.assertIsNotNone(explicit_country)
        self.assertNotEqual(explicit_country, role_key("Example Analytics", "Engineer", LOCATION))
        for place in ("Remote", "Anywhere", "100% Remote", "Hybrid", "Remote opportunity"):
            self.assertIsNone(role_key("Example Analytics", "Senior C++ Engineer", place))

    def test_description_comparison_preserves_punctuation_and_semantics(self):
        normalized = normalized_complete_description(JD)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized, normalized_complete_description(JD.replace("\n", "\r\n\r\n")))
        for text in (JD.replace("C++", "C#"), JD.replace("C++", "C"),
                     JD.replace("5 years", "4 years"), JD.replace("is not required", "is required")):
            self.assertNotEqual(normalized, normalized_complete_description(text))
        self.assertIsNone(normalized_complete_description(PARTIAL))

    def test_unscoped_native_id_in_separate_source_namespaces_is_independent(self):
        original = observation("earlier", source="lensa", native_id="123")
        same_namespace = observation("duplicate", native_id="123")
        index = HistoryIndex([current(native_id="123"), original, same_namespace])
        self.assertEqual([match.group for match in index.find("current")], ["earlier"])

    def test_query_bounds_and_exact_totals_in_a_busy_role(self):
        record = current()
        busy = [observation(f"native-{i}", group=f"prior-{i}") for i in range(600)]
        # Each pair of aliases is already grouped by P5. Later source observations
        # and actions may not introduce a second count for that group.
        aliases = [observation(f"alias-{i}", group=f"prior-{i}", source="lensa",
                               action=ACTION - timedelta(hours=1)) for i in range(600)]
        expired = [observation(f"expired-{i}", discovered=CURRENT - timedelta(days=181)) for i in range(400)]
        unrelated = [observation(f"other-{i}", company=f"Distinct Employer {i}") for i in range(10000)]
        for inventory in ([record, *busy, *aliases], [record, *busy, *aliases, *expired, *unrelated]):
            with self.subTest(records=len(inventory)):
                stats = LookupStats()
                matches = HistoryIndex(inventory).find("current", stats)
                self.assertEqual(len(matches), 600)
                self.assertEqual(len({match.group for match in matches}), 600)
                self.assertTrue(all(match.action_key.startswith("native-") and match.matching for match in matches))
                self.assertEqual((stats.lookups, stats.candidate_groups, stats.action_rows,
                                  stats.description_comparisons, stats.rejections), (1, 600, 1200, 600, {}))

    def test_mixed_group_evidence_counts_only_the_latest_qualifying_action(self):
        entries = [
            current(),
            observation("selected", group="applied", description=None),
            observation("spare", group="applied", action=ACTION - timedelta(days=2)),
            observation("removed", group="removed", status="removed"),
            observation("second-alert", group="removed", status="removed", action=ACTION - timedelta(days=2)),
            observation("rejected", description=OTHER_JD),
        ]
        stats = LookupStats()
        matches = HistoryIndex(entries).find("current", stats)
        self.assertEqual({(row.group, row.action_key, row.matching) for row in matches}, {
            ("applied", "selected", False), ("removed", "removed", True),
        })
        self.assertEqual(stats.rejections, {"complete descriptions differ": 1})

    def test_explicit_work_arrangement_in_an_incomplete_record_can_veto(self):
        stats = LookupStats()
        prior = observation("prior", description="This is an on-site role. Brief text.")
        self.assertFalse(HistoryIndex([current(), prior]).find("current", stats))
        self.assertEqual(stats.rejections, {"contradictory work arrangement": 1})
        self.assertEqual(stats.description_comparisons, 0)

    def test_authoritative_company_or_residency_conflicts_veto_before_text(self):
        for evidence, category in (
            ({"official_company": "Other Analytics"}, "contradictory authoritative employer"),
            ({"official_location": "Candidates must live in North Carolina."}, "residency"),
        ):
            with self.subTest(evidence=evidence):
                prior = observation("prior", scope="greenhouse:123|tenant:us/example", **evidence)
                stats = LookupStats()
                self.assertFalse(HistoryIndex([current(), prior]).find("current", stats))
                self.assertEqual(stats.rejections, {category: 1})
                self.assertEqual(stats.description_comparisons, 0)


if __name__ == "__main__":
    unittest.main()
