"""Fractional indexing for block ordering.

Keys are base-62 strings ordered lexicographically (and by numeric fraction value
with implicit trailing zeros). key_between(a, b) returns a key strictly between a and b;
None means unbounded below (a) or above (b).
"""

DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_IDX = {c: i for i, c in enumerate(DIGITS)}
MAX_D = len(DIGITS) - 1


def _succ(s: str) -> str:
    """Smallest key strictly greater than s."""
    for j in range(len(s) - 1, -1, -1):
        d = _IDX[s[j]]
        if d < MAX_D:
            return s[:j] + DIGITS[d + 1]
    return s + "1"


def key_between(a, b) -> str:
    if a is None:
        a = ""
    if b is None:
        if a == "":
            return "U"
        return _succ(a)
    if not a < b:
        raise ValueError(f"key_between requires a < b, got {a!r} >= {b!r}")
    i = 0
    while True:
        da = _IDX[a[i]] if i < len(a) else 0
        db = _IDX[b[i]] if i < len(b) else 0
        if da != db:
            prefix = b[:i]  # common prefix (b's explicit leading zeros included)
            if db - da > 1:
                return prefix + DIGITS[(da + db) // 2]
            # db == da + 1: keep digit da, make tail strictly greater than a's tail.
            # Result is still < b because at position i it has da < db.
            return prefix + DIGITS[da] + _succ(a[i + 1:])
        i += 1
