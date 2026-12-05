import re


def normalize_phone_number(value: str | None) -> str | None:
    """Normalize Russian phone variants 8XXXXXXXXXX, 7XXXXXXXXXX, +7XXXXXXXXXX to +7XXXXXXXXXX."""
    if value is None:
        return None
    raw = value.strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    if 7 <= len(digits) <= 15:
        return "+" + digits
    raise ValueError("Некорректный формат телефона")


def phone_lookup_variants(normalized: str | None) -> list[str]:
    if not normalized:
        return []
    digits = re.sub(r"\D", "", normalized)
    values = {normalized, digits, "+" + digits}
    if len(digits) == 11 and digits.startswith("7"):
        national = digits[1:]
        values.update({"8" + national, "7" + national, "+7" + national, "+8" + national, national})
    return list(values)
