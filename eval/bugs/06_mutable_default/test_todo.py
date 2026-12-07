import unittest
from todo import add_task
class T(unittest.TestCase):
    def test_independent(self):
        self.assertEqual(add_task("a"), ["a"])
        self.assertEqual(add_task("b"), ["b"])
