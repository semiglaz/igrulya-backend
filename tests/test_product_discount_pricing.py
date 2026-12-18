from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.admin import ProductCreate, ProductUpdate
from app.services.pricing import calculate_discount_percent


def test_product_create_without_discount():
    product = ProductCreate(name="Мишка", retail_price=Decimal("1490.00"))
    assert product.old_price is None


def test_product_create_with_discount():
    product = ProductCreate(name="Мишка", retail_price=Decimal("1490.00"), old_price=Decimal("1990.00"))
    assert product.old_price == Decimal("1990.00")


@pytest.mark.parametrize("old_price", ["0", "-1", "1490"])
def test_product_create_rejects_invalid_old_price(old_price):
    with pytest.raises(ValidationError):
        ProductCreate(name="Мишка", retail_price=Decimal("1490.00"), old_price=Decimal(old_price))


def test_product_update_accepts_null_to_remove_discount():
    update = ProductUpdate(old_price=None)
    assert "old_price" in update.model_dump(exclude_unset=True)
    assert update.model_dump(exclude_unset=True)["old_price"] is None


def test_discount_percent_is_calculated_and_not_stored():
    assert calculate_discount_percent(Decimal("1990.00"), Decimal("1490.00")) == 25
    assert calculate_discount_percent(None, Decimal("1490.00")) is None
