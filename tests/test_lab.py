import unittest

from sios.lab.workload import normalize_name, quality


class LabWorkloadTests(unittest.TestCase):
    def test_normalize_keeps_a_nonempty_name(self) -> None:
        got = normalize_name("  hello  ")
        self.assertTrue(got)
        self.assertFalse(got.startswith(" "))
        self.assertFalse(got.endswith(" "))
        self.assertIn("hello", got.lower())

    def test_quality_is_a_fraction(self) -> None:
        score = quality()
        self.assertGreaterEqual(score, 0.0)
        self.assertLessEqual(score, 1.0)

    def test_quality_empty(self) -> None:
        self.assertEqual(quality([]), 0.0)


if __name__ == "__main__":
    unittest.main()
