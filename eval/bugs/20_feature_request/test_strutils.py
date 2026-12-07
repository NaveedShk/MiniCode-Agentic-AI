import unittest
from strutils import capitalize_words, count_vowels
class T(unittest.TestCase):
    def test_cap(self): self.assertEqual(capitalize_words("hi there"), "Hi There")
    def test_vowels(self):
        self.assertEqual(count_vowels("Hello World"), 3)
        self.assertEqual(count_vowels(""), 0)
