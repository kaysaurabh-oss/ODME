"""Lossless instrument strike identity shared by engine and snapshot bookkeeping."""
from decimal import Decimal, InvalidOperation


def strike_key(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n <= 0:
            raise ValueError("Invalid strike")
        return format(n.normalize(), "f")
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid strike") from exc


def exact_key_map(values):
    """Rekey surviving legacy values by their explicit numeric strike, never infer lost keys."""
    if not isinstance(values, dict):
        return {}
    out, duplicates = {}, set()
    for key, row in values.items():
        if not isinstance(row, dict):
            continue
        try:
            k = strike_key(row.get("strike", key))
        except ValueError:
            continue
        if k in out:
            duplicates.add(k)
        else:
            out[k] = row
    return {k: v for k, v in out.items() if k not in duplicates}
