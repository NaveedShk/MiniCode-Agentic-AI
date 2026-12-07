import unittest
from collatz import collatz_path, collatz_steps
class T(unittest.TestCase):
    def test_steps(self): self.assertEqual(collatz_steps(6), 8)
    def test_path_ints(self): self.assertTrue(all(isinstance(x, int) for x in collatz_path(6)))
    def test_invalid(self):
        with self.assertRaises(ValueError): collatz_steps(0)
