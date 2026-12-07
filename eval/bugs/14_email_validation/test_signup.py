import unittest
from signup import register
class T(unittest.TestCase):
    def test_ok(self): self.assertEqual(register("A@B.com", "longpassword"), {"email": "a@b.com", "ok": True})
    def test_bad_email(self):
        with self.assertRaises(ValueError): register("nope", "longpassword")
    def test_short_pw(self):
        with self.assertRaises(ValueError): register("a@b.com", "short")
