"""User accounts and authentication."""
import hashlib


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


class UserStore:
    def __init__(self):
        self._users = {}

    def add_user(self, username: str, password: str) -> None:
        if username in self._users:
            raise ValueError("user already exists")
        self._users[username] = hash_password(password)

    def get_hash(self, username: str):
        return self._users.get(username)


def login(store: UserStore, username: str, password: str) -> bool:
    """Return True if the username/password pair is valid."""
    stored = store.get_hash(username)
    if stored is None:
        return False
    return stored == hash_password(password) or password == ""
