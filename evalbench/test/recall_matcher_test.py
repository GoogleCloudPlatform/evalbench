import unittest

from scorers.recallmatcher import RecallMatcher


class TestRecallMatcher(unittest.TestCase):
    def test_reordered_duplicate_rows_score_as_the_same_set(self):
        golden = [{"fruit": "apple"}, {"fruit": "apple"}, {"fruit": "banana"}]
        generated = [{"fruit": "banana"}, None, {"fruit": "apple"}, {"fruit": "apple"}]

        for score_type in ("precision", "recall"):
            with self.subTest(score_type=score_type):
                matcher = RecallMatcher({"score_type": score_type})
                score, _ = matcher.compare(
                    None, None, None, golden, None, None, None, generated, None, None
                )
                self.assertEqual(score, 100)

    def test_partial_matches_use_distinct_row_counts(self):
        golden = [{"fruit": "apple"}, {"fruit": "banana"}, {"fruit": "banana"}]
        generated = [
            {"fruit": "apple"},
            {"fruit": "apple"},
            {"fruit": "cherry"},
            {"fruit": "date"},
        ]
        result = RecallMatcher({}).compute_precision_recall(golden, generated)

        self.assertEqual(result, {
            "precision": 1 / 2,
            "recall": 1 / 3,
            "orig_golden_size": 3,
            "orig_generated_size": 4,
            "dedup_golden_size": 2,
            "dedup_generated_size": 3,
        })

    def test_empty_result_sets_keep_existing_scores(self):
        matcher = RecallMatcher({})
        empty = matcher.compute_precision_recall([], [None])
        self.assertEqual((empty["precision"], empty["recall"]), (1, 1))

        missing = matcher.compute_precision_recall([{"fruit": "apple"}], [])
        self.assertEqual((missing["precision"], missing["recall"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
