import unittest

from shop.auth import UserStore, login
from shop.cart import Cart, Item
from shop.orders import place_order
from shop.utils import paginate, slugify, validate_email


class TestAuth(unittest.TestCase):
    def setUp(self):
        self.store = UserStore()
        self.store.add_user("ali", "secret")

    def test_valid_login(self):
        self.assertTrue(login(self.store, "ali", "secret"))

    def test_wrong_password(self):
        self.assertFalse(login(self.store, "ali", "nope"))

    def test_empty_password_rejected(self):
        self.assertFalse(login(self.store, "ali", ""))


class TestShop(unittest.TestCase):
    def test_order(self):
        cart = Cart()
        cart.add(Item("pen", 10.0, 2))
        self.assertEqual(place_order(cart)["gross"], 22.0)

    def test_utils(self):
        self.assertTrue(validate_email("a@b.com"))
        self.assertEqual(slugify("Hello World!"), "hello-world")
        self.assertEqual(paginate(list(range(25)), 3), [20, 21, 22, 23, 24])
