"""Siyaq — safe, recoverable context compression + adaptive bullet memory for coding agents."""

from .ccr import CCRStore, normalize_handle
from .compress import Compress, detect_content_type, strip_terminal_noise
from .remember import Remember, detect_repo_scope
from .tokens import count_tokens, token_counter_info

__version__ = "2.0.0"

__all__ = [
    "CCRStore",
    "Compress",
    "Remember",
    "__version__",
    "count_tokens",
    "detect_content_type",
    "detect_repo_scope",
    "normalize_handle",
    "strip_terminal_noise",
    "token_counter_info",
]
