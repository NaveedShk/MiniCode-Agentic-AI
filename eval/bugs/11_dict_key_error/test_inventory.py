import unittest
from inventory import count_words
class T(unittest.TestCase):
    def test_count(self): self.assertEqual(count_words(["a", "b", "a"]), {"a": 2, "b": 1})
