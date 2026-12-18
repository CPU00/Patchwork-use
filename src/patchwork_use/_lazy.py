"""PEP 562 lazy-export helper shared by every ``patchwork_use`` package ``__init__``.

Package initialisers only declare *where* each public name lives. Nothing is imported
until a name is actually accessed, so ``import patchwork_use.kernel`` (or any single
submodule) no longer drags the whole runtime, numpy, PIL, or cloud SDKs into memory.

Static type checkers still see the real symbols through ``if TYPE_CHECKING:`` imports
in each ``__init__``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
import importlib
import importlib.util
from typing import Any


def attach_lazy(
    package_name: str,
    package_globals: MutableMapping[str, Any],
    exports: Mapping[str, tuple[str, str]],
) -> tuple[Callable[[str], Any], Callable[[], list[str]]]:
    """Return ``(__getattr__, __dir__)`` implementing lazy attribute resolution.

    ``exports`` maps ``public_name -> (relative_module, attribute_name)``, for example
    ``{"ActionGateway": (".gateway", "ActionGateway")}``. Unknown names fall back to
    importing a same-named submodule (``pkg.gateway``) so attribute-style access to
    submodules keeps working exactly like with eager initialisers.
    """

    def __getattr__(name: str) -> Any:
        target = exports.get(name)
        if target is not None:
            module = importlib.import_module(target[0], package_name)
            value = getattr(module, target[1])
            package_globals[name] = value
            return value
        if not name.startswith("__"):
            full_name = f"{package_name}.{name}"
            try:
                spec = importlib.util.find_spec(full_name)
            except (ImportError, ValueError):
                spec = None
            if spec is not None:
                module = importlib.import_module(full_name)
                package_globals[name] = module
                return module
        raise AttributeError(f"module {package_name!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(set(package_globals) | set(exports))

    return __getattr__, __dir__


__all__ = ["attach_lazy"]
