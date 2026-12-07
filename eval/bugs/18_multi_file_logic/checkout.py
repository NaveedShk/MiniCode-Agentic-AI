from pricing import apply_discount


def checkout(total, code):
    return apply_discount(total, code)
