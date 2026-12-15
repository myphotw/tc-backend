import re


def normalize_isbn(value: str | None) -> str | None:
    """Use the same normalized ISBN representation for search and local books."""
    if value is None or not value.strip():
        return None
    value = re.sub(r"[\s-]", "", value).upper()
    if re.fullmatch(r"[0-9]{9}[0-9X]", value):
        digits = [int(digit) for digit in value[:9]]
        check = 10 if value[-1] == "X" else int(value[-1])
        if (sum((10 - index) * digit for index, digit in enumerate(digits)) + check) % 11:
            raise ValueError("Invalid ISBN-10 check digit")
        prefix = "978" + value[:9]
        weighted_sum = sum(
            int(digit) * (1 if index % 2 == 0 else 3)
            for index, digit in enumerate(prefix)
        )
        return f"{prefix}{-weighted_sum % 10}"
    if not re.fullmatch(r"[0-9]{13}", value):
        raise ValueError("Enter a complete ISBN-10 or ISBN-13")
    return value
