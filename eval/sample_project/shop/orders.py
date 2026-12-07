"""Order processing."""
from .cart import Cart

TAX_RATE = 0.1


def calculate_tax(amount: float) -> float:
    return round(amount * TAX_RATE, 2)


def place_order(cart: Cart, discount_percent: float = 0) -> dict:
    if not cart.items:
        raise ValueError("cart is empty")
    net = cart.total(discount_percent)
    return {"items": len(cart.items), "net": net, "tax": calculate_tax(net), "gross": round(net + calculate_tax(net), 2)}
