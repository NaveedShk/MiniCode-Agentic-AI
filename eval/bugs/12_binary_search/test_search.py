import unittest
from search import binary_search
class T(unittest.TestCase):
    def test_found(self):
        a = [1, 3, 5, 7, 9]
        for i, v in enumerate(a): self.assertEqual(binary_search(a, v), i)
    def test_missing(self): self.assertEqual(binary_search([1, 3], 2), -1)
    def test_single(self): self.assertEqual(binary_search([4], 4), 0)
