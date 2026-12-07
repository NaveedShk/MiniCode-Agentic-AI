import unittest
from sums import sum_to
class T(unittest.TestCase):
    def test_sum(self): self.assertEqual(sum_to(5), 15)
    def test_one(self): self.assertEqual(sum_to(1), 1)
