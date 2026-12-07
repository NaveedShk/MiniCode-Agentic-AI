import unittest
from checkout import checkout
class T(unittest.TestCase):
    def test_save10(self): self.assertEqual(checkout(200, "SAVE10"), 180.0)
    def test_none(self): self.assertEqual(checkout(200, ""), 200)
