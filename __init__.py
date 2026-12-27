try:
    from .compress import Compress
    from .guard import MemoryGuard
    from .remember import Remember
except ImportError:
    from compress import Compress
    from guard import MemoryGuard
    from remember import Remember

__all__ = ["Compress", "MemoryGuard", "Remember"]
