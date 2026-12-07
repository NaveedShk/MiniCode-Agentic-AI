DISCOUNTS = {"SAVE10": 10, "SAVE20": 20}


def apply_discount(total, code):
    pct = DISCOUNTS.get(code, 0)
    return total * pct / 100 if pct else total
