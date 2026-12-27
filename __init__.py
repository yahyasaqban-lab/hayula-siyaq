try:
    from .compress import Compress
    from .remember import Remember
except ImportError:
    from compress import Compress
    from remember import Remember

__all__ = ["Compress", "Remember"]
