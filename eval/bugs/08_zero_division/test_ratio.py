import unittest
from ratio import percent
class T(unittest.TestCase):
    def test_pct(self): self.assertEqual(percent(1, 4), 25.0)
    def test_zero(self): self.assertEqual(percent(5, 0), 0.0)
