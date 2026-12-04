"""Independent P6 version 1 retained-contradiction regressions (offline)."""
import unittest

from src.similar_role_history import HistoryIndex, normalized_complete_description
from src.test_similar_role_history import current, observation


class IndependentHistoryReviewTests(unittest.TestCase):
    def test_conflicting_explicit_requisition_ids_in_partial_descriptions(self):
        earlier = observation("prior", description="Requisition ID: 55219\nMaintain data pipelines.")
        later = current(description="Requisition ID: 55220\nMaintain data pipelines.")
        self.assertIsNone(normalized_complete_description(earlier.description))
        self.assertIsNone(normalized_complete_description(later.description))
        self.assertFalse(HistoryIndex([later, earlier]).find("current"))

    def test_same_explicit_requisition_clue_preserves_independent_context(self):
        description = "Requisition ID: 55219\nMaintain data pipelines."
        matches = HistoryIndex([current(description=description),
                                observation("prior", description=description)]).find("current")
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0].matching)

    def test_authoritative_full_state_names_expose_distinct_hybrid_locations(self):
        later = current(location="United States (Hybrid)",
                        scope="greenhouse:201|tenant:us/example",
                        official_location="San Diego, California (Hybrid)")
        earlier = observation("prior", location="United States (Hybrid)",
                              scope="lever:123|tenant:jobs.lever.co/example",
                              official_location="Denver, Colorado (Hybrid)")
        self.assertFalse(HistoryIndex([later, earlier]).find("current"))

    def test_compatible_authoritative_full_state_locations_preserve_context(self):
        later = current(location="United States (Hybrid)",
                        scope="greenhouse:201|tenant:us/example",
                        official_location="San Diego, California (Hybrid)")
        earlier = observation("prior", location="United States (Hybrid)",
                              scope="lever:123|tenant:jobs.lever.co/example",
                              official_location="San Diego, California (Hybrid)")
        self.assertEqual(len(HistoryIndex([later, earlier]).find("current")), 1)

    def test_explicit_fully_onsite_arrangement_vetoes_remote_context(self):
        later = current(description="Work arrangement: Remote")
        earlier = observation("prior", description="Work arrangement: Fully on-site")
        self.assertIsNone(normalized_complete_description(earlier.description))
        self.assertFalse(HistoryIndex([later, earlier]).find("current"))

    def test_explicit_compatible_remote_arrangements_preserve_context(self):
        later = current(description="Work arrangement: Remote")
        earlier = observation("prior", description="Work arrangement: Fully remote")
        matches = HistoryIndex([later, earlier]).find("current")
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0].matching)


if __name__ == "__main__":
    unittest.main()
