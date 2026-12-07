"""Shopping cart."""
from dataclasses import dataclass, field


@dataclass
class Item:
    name: str
    price: float
    qty: int = 1


@dataclass
class Cart:
    items: list = field(default_factory=list)

    def add(self, item: Item) -> None:
        self.items.append(item)

    def remove(self, name: str) -> None:
        self.items = [i for i in self.items if i.name != name]

    def subtotal(self) -> float:
        return sum(i.price * i.qty for i in self.items)

    def total(self, discount_percent: float = 0) -> float:
        return round(self.subtotal() * (1 - discount_percent / 100), 2)
