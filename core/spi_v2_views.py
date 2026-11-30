from __future__ import annotations


def validate_backends(raw: str | None, mode: str) -> tuple[str, ...]:
    if mode == "off":
        return ()
    if raw is None:
        return ()
    return tuple(name.strip() for name in raw.split(",") if name.strip())
