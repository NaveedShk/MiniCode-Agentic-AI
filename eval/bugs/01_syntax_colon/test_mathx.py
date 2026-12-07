import unittest
from mathx import square
class T(unittest.TestCase):
    def test_sq(self): self.assertEqual(square(4), 16)
