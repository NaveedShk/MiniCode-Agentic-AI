import unittest
from grades import is_passing
class T(unittest.TestCase):
    def test_edge(self): self.assertTrue(is_passing(50))
    def test_fail(self): self.assertFalse(is_passing(49))
