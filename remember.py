"""Backward-compatible shim for v1 imports (`from remember import Remember`)."""

from siyaq.remember import Remember, detect_repo_scope

__all__ = ["Remember", "detect_repo_scope"]
