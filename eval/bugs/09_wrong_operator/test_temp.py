import unittest
from temp import c_to_f
class T(unittest.TestCase):
    def test_boil(self): self.assertEqual(c_to_f(100), 212)
    def test_freeze(self): self.assertEqual(c_to_f(0), 32)
