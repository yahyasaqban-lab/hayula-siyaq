"""Backward-compatible shim for v1 imports (`from compress import Compress`)."""

from siyaq.compress import Compress, detect_content_type, strip_terminal_noise

__all__ = ["Compress", "detect_content_type", "strip_terminal_noise"]
