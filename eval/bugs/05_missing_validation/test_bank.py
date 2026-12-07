import unittest
from bank import Account
class T(unittest.TestCase):
    def test_ok(self): self.assertEqual(Account(100).withdraw(30), 70)
    def test_overdraw(self):
        with self.assertRaises(ValueError): Account(10).withdraw(50)
    def test_negative(self):
        with self.assertRaises(ValueError): Account(10).withdraw(-5)
