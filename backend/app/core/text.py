"""Shared text normalization for category comparisons."""

__all__ = ["singularize"]


def singularize(category: str) -> str:
    """Compare "laptops" vs "laptop": lowercase, drop one trailing 's'."""
    c = category.strip().lower()
    return c[:-1] if c.endswith("s") and len(c) > 3 else c
