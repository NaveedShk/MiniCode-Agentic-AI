import unittest
from matrix import make_grid
class T(unittest.TestCase):
    def test_independent_rows(self):
        g = make_grid(2, 2)
        g[0][0] = 1
        self.assertEqual(g, [[1, 0], [0, 0]])
