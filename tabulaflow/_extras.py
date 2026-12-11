"""Install hints for features that need an optional ``tabulaflow-slim`` extra."""

from importlib.util import find_spec


def missing_extra(extra: str) -> ImportError:
    """Build the error for a feature whose optional dependencies are not installed.

    Args:
        extra: The ``tabulaflow-slim`` extra that provides the feature.

    Returns:
        An ``ImportError`` naming the extra to install.
    """
    return ImportError(f'This feature requires the "{extra}" extra: pip install "tabulaflow-slim[{extra}]"')


def require_extra(extra: str, *modules: str) -> None:
    """Check that modules are importable without importing them.

    Args:
        extra: The ``tabulaflow-slim`` extra that provides the modules.
        *modules: Importable module names, such as ``"opentelemetry.sdk"``.

    Raises:
        ImportError: If any module is not installed.
    """
    for module in modules:
        try:
            installed = find_spec(module) is not None
        except ModuleNotFoundError:
            installed = False
        if not installed:
            raise missing_extra(extra)
