import unittest
from stats import average
class T(unittest.TestCase):
    def test_avg(self): self.assertAlmostEqual(average([1, 2]), 1.5)
    def test_empty(self): self.assertEqual(average([]), 0)
