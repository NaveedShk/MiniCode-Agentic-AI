"""Misc helpers."""
import re


def validate_email(email: str) -> bool:
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email) is not None


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def paginate(items: list, page: int, per_page: int = 10) -> list:
    start = (page - 1) * per_page
    return items[start:start + per_page]
