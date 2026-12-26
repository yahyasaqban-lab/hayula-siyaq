"""Allow invoking Siyaq via `python -m siyaq`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
