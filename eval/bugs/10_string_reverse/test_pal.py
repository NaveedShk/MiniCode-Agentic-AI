import unittest
from pal import is_palindrome
class T(unittest.TestCase):
    def test_yes(self): self.assertTrue(is_palindrome("A man, a plan, a canal: Panama"))
    def test_no(self): self.assertFalse(is_palindrome("hello"))
