"""Generates the buggy-program benchmark in eval/bugs/<case>/ (code + unittest tests + meta.json).

Each case: one buggy module, a test file that fails on the bug, a natural-language task,
a category, and the buggy line the fix should touch. Run: python eval/make_bugs.py
"""
import json
import os
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "bugs")

# (id, category, module_name, buggy_code, test_code, task)
CASES = [
    ("01_syntax_colon", "syntax", "mathx", """
def square(x)
    return x * x
""", """
from mathx import square
class T(unittest.TestCase):
    def test_sq(self): self.assertEqual(square(4), 16)
""", "The program crashes when imported. Fix it."),

    ("02_name_error", "runtime", "greet", """
def greet(name):
    return "Hello, " + nme + "!"
""", """
from greet import greet
class T(unittest.TestCase):
    def test_greet(self): self.assertEqual(greet("Sara"), "Hello, Sara!")
""", "greet() raises an error. Fix it."),

    ("03_off_by_one_range", "logic", "sums", """
def sum_to(n):
    \"\"\"Sum of 1..n inclusive.\"\"\"
    total = 0
    for i in range(1, n):
        total += i
    return total
""", """
from sums import sum_to
class T(unittest.TestCase):
    def test_sum(self): self.assertEqual(sum_to(5), 15)
    def test_one(self): self.assertEqual(sum_to(1), 1)
""", "sum_to gives wrong results. Fix it so the tests pass."),

    ("04_wrong_comparison", "condition", "grades", """
def is_passing(score):
    \"\"\"A score of 50 or more passes.\"\"\"
    return score > 50
""", """
from grades import is_passing
class T(unittest.TestCase):
    def test_edge(self): self.assertTrue(is_passing(50))
    def test_fail(self): self.assertFalse(is_passing(49))
""", "Students with exactly 50 marks are failing but should pass. Fix it."),

    ("05_missing_validation", "validation", "bank", """
class Account:
    def __init__(self, balance=0):
        self.balance = balance

    def withdraw(self, amount):
        self.balance -= amount
        return self.balance
""", """
from bank import Account
class T(unittest.TestCase):
    def test_ok(self): self.assertEqual(Account(100).withdraw(30), 70)
    def test_overdraw(self):
        with self.assertRaises(ValueError): Account(10).withdraw(50)
    def test_negative(self):
        with self.assertRaises(ValueError): Account(10).withdraw(-5)
""", "withdraw should raise ValueError for negative amounts or when there is not enough balance. Add the validation."),

    ("06_mutable_default", "logic", "todo", """
def add_task(task, tasks=[]):
    tasks.append(task)
    return tasks
""", """
from todo import add_task
class T(unittest.TestCase):
    def test_independent(self):
        self.assertEqual(add_task("a"), ["a"])
        self.assertEqual(add_task("b"), ["b"])
""", "Calling add_task twice leaks tasks between calls. Fix it."),

    ("07_integer_division", "logic", "stats", """
def average(nums):
    if not nums:
        return 0
    return sum(nums) // len(nums)
""", """
from stats import average
class T(unittest.TestCase):
    def test_avg(self): self.assertAlmostEqual(average([1, 2]), 1.5)
    def test_empty(self): self.assertEqual(average([]), 0)
""", "average([1, 2]) should be 1.5. Fix it."),

    ("08_zero_division", "runtime", "ratio", """
def percent(part, whole):
    return round(part / whole * 100, 1)
""", """
from ratio import percent
class T(unittest.TestCase):
    def test_pct(self): self.assertEqual(percent(1, 4), 25.0)
    def test_zero(self): self.assertEqual(percent(5, 0), 0.0)
""", "percent crashes when whole is 0; it should return 0.0 in that case."),

    ("09_wrong_operator", "logic", "temp", """
def c_to_f(c):
    return c * 9 / 5 - 32
""", """
from temp import c_to_f
class T(unittest.TestCase):
    def test_boil(self): self.assertEqual(c_to_f(100), 212)
    def test_freeze(self): self.assertEqual(c_to_f(0), 32)
""", "The Celsius to Fahrenheit conversion is wrong. Fix it."),

    ("10_string_reverse", "logic", "pal", """
def is_palindrome(s):
    cleaned = "".join(ch.lower() for ch in s if ch.isalnum())
    return cleaned == cleaned[::1]
""", """
from pal import is_palindrome
class T(unittest.TestCase):
    def test_yes(self): self.assertTrue(is_palindrome("A man, a plan, a canal: Panama"))
    def test_no(self): self.assertFalse(is_palindrome("hello"))
""", "is_palindrome returns True for everything. Fix it."),

    ("11_dict_key_error", "runtime", "inventory", """
def count_words(words):
    counts = {}
    for w in words:
        counts[w] += 1
    return counts
""", """
from inventory import count_words
class T(unittest.TestCase):
    def test_count(self): self.assertEqual(count_words(["a", "b", "a"]), {"a": 2, "b": 1})
""", "count_words crashes with a KeyError. Fix it."),

    ("12_binary_search", "logic", "search", """
def binary_search(arr, target):
    lo, hi = 0, len(arr) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if arr[mid] == target:
            return mid
        if arr[mid] < target:
            lo = mid + 1
        else:
            hi = mid - 1
    return -1
""", """
from search import binary_search
class T(unittest.TestCase):
    def test_found(self):
        a = [1, 3, 5, 7, 9]
        for i, v in enumerate(a): self.assertEqual(binary_search(a, v), i)
    def test_missing(self): self.assertEqual(binary_search([1, 3], 2), -1)
    def test_single(self): self.assertEqual(binary_search([4], 4), 0)
""", "binary_search fails to find some elements. Fix it."),

    ("13_fizzbuzz_order", "condition", "fizz", """
def fizzbuzz(n):
    if n % 3 == 0:
        return "Fizz"
    elif n % 5 == 0:
        return "Buzz"
    elif n % 15 == 0:
        return "FizzBuzz"
    return str(n)
""", """
from fizz import fizzbuzz
class T(unittest.TestCase):
    def test_all(self):
        self.assertEqual([fizzbuzz(i) for i in (3, 5, 15, 7)], ["Fizz", "Buzz", "FizzBuzz", "7"])
""", "fizzbuzz(15) returns the wrong value. Fix it."),

    ("14_email_validation", "validation", "signup", """
def register(email, password):
    \"\"\"Register a user. Email must contain '@' and a '.', password at least 8 chars.\"\"\"
    return {"email": email.lower(), "ok": True}
""", """
from signup import register
class T(unittest.TestCase):
    def test_ok(self): self.assertEqual(register("A@B.com", "longpassword"), {"email": "a@b.com", "ok": True})
    def test_bad_email(self):
        with self.assertRaises(ValueError): register("nope", "longpassword")
    def test_short_pw(self):
        with self.assertRaises(ValueError): register("a@b.com", "short")
""", "register should validate input as its docstring says and raise ValueError on bad email or short password."),

    ("15_type_error_concat", "runtime", "report", """
def summary(name, items):
    return name + " has " + len(items) + " items"
""", """
from report import summary
class T(unittest.TestCase):
    def test_summary(self): self.assertEqual(summary("Cart", [1, 2]), "Cart has 2 items")
""", "summary raises a TypeError. Fix it."),

    ("16_shallow_copy", "logic", "matrix", """
def make_grid(rows, cols, fill=0):
    return [[fill] * cols] * rows
""", """
from matrix import make_grid
class T(unittest.TestCase):
    def test_independent_rows(self):
        g = make_grid(2, 2)
        g[0][0] = 1
        self.assertEqual(g, [[1, 0], [0, 0]])
""", "Changing one cell in the grid changes every row. Fix make_grid."),

    ("17_multi_file_import", "multi-file", "app", """
from helpers import normalise


def process(names):
    return [normalise(n) for n in names]
""", """
from app import process
class T(unittest.TestCase):
    def test_process(self): self.assertEqual(process(["  Ali ", "SARA"]), ["ali", "sara"])
""", "process() does not work. Fix the bug.", {"helpers.py": """
def normalize(name):
    return name.strip().lower()
"""}),

    ("18_multi_file_logic", "multi-file", "checkout", """
from pricing import apply_discount


def checkout(total, code):
    return apply_discount(total, code)
""", """
from checkout import checkout
class T(unittest.TestCase):
    def test_save10(self): self.assertEqual(checkout(200, "SAVE10"), 180.0)
    def test_none(self): self.assertEqual(checkout(200, ""), 200)
""", "Discount codes give the wrong price at checkout. Fix the bug.", {"pricing.py": """
DISCOUNTS = {"SAVE10": 10, "SAVE20": 20}


def apply_discount(total, code):
    pct = DISCOUNTS.get(code, 0)
    return total * pct / 100 if pct else total
"""}),

    ("19_infinite_loop_guard", "logic", "collatz", """
def collatz_steps(n):
    steps = 0
    while n != 1:
        if n % 2 == 0:
            n = n / 2
        else:
            n = 3 * n + 1
        steps += 1
    return steps


def collatz_path(n):
    path = [n]
    while n != 1:
        n = n // 2 if n % 2 == 0 else 3 * n + 1
        path.append(n)
    return path
""", """
from collatz import collatz_path, collatz_steps
class T(unittest.TestCase):
    def test_steps(self): self.assertEqual(collatz_steps(6), 8)
    def test_path_ints(self): self.assertTrue(all(isinstance(x, int) for x in collatz_path(6)))
    def test_invalid(self):
        with self.assertRaises(ValueError): collatz_steps(0)
""", "collatz_steps hangs for n=0 and should raise ValueError for n < 1. Fix it."),

    ("20_feature_request", "generation", "strutils", """
def capitalize_words(s):
    return " ".join(w.capitalize() for w in s.split())
""", """
from strutils import capitalize_words, count_vowels
class T(unittest.TestCase):
    def test_cap(self): self.assertEqual(capitalize_words("hi there"), "Hi There")
    def test_vowels(self):
        self.assertEqual(count_vowels("Hello World"), 3)
        self.assertEqual(count_vowels(""), 0)
""", "Add a function count_vowels(s) to strutils.py that returns the number of vowels (a, e, i, o, u, case-insensitive)."),
]


def main():
    for case in CASES:
        cid, cat, mod, code, test, task = case[:6]
        extra = case[6] if len(case) > 6 else {}
        d = os.path.join(OUT, cid)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{mod}.py"), "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(code).lstrip())
        for name, src in extra.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(textwrap.dedent(src).lstrip())
        with open(os.path.join(d, f"test_{mod}.py"), "w", encoding="utf-8") as f:
            f.write("import unittest\n" + textwrap.dedent(test).lstrip())
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"id": cid, "category": cat, "task": task,
                       "test_command": "python -m unittest discover -q"}, f, indent=2)
    print(f"wrote {len(CASES)} cases to {OUT}")


if __name__ == "__main__":
    main()
