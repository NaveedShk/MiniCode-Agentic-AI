import unittest
from greet import greet
class T(unittest.TestCase):
    def test_greet(self): self.assertEqual(greet("Sara"), "Hello, Sara!")
