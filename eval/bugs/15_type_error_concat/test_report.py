import unittest
from report import summary
class T(unittest.TestCase):
    def test_summary(self): self.assertEqual(summary("Cart", [1, 2]), "Cart has 2 items")
