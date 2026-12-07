import unittest
from app import process
class T(unittest.TestCase):
    def test_process(self): self.assertEqual(process(["  Ali ", "SARA"]), ["ali", "sara"])
