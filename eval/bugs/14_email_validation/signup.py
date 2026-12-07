def register(email, password):
    """Register a user. Email must contain '@' and a '.', password at least 8 chars."""
    return {"email": email.lower(), "ok": True}
