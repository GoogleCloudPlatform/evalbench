"""Utility for dynamically loading custom classes via module paths."""

import importlib
import inspect
import os
import sys
import threading

_SYS_PATH_LOCK = threading.Lock()

# Env var that lists permitted modules for restricted processes.
PERMITTED_MODULES_SETTING = "EVALBENCH_CUSTOM_CLASS_MODULES"

# True after restrict_custom_classes().
_restricted = False


class CustomClassNotPermittedError(PermissionError):
    """Raised when a restricted process blocks a custom class."""


def restrict_custom_classes() -> None:
    """Limits load_custom_class to permitted modules for this process.

    The eval server and case runner call this because their configs come
    from a client.
    """
    global _restricted
    _restricted = True


def _check_permitted_module(class_path: str, mod_name: str) -> None:
    """Raises PermissionError if a restricted process blocks mod_name.

    Permitted modules come from EVALBENCH_CUSTOM_CLASS_MODULES
    (comma-separated). Each entry also permits its submodules. Empty blocks
    all custom classes.

    load_custom_class calls this twice: once for the module in class_path,
    and once for the module that defines the loaded class.
    """
    if not _restricted:
        return
    allowed = [
        name.strip()
        for name in os.environ.get(PERMITTED_MODULES_SETTING, "").split(",")
        if name.strip()
    ]
    if any(mod_name == name or mod_name.startswith(name + ".")
           for name in allowed):
        return
    raise CustomClassNotPermittedError(
        f"This process does not load the custom class '{class_path}'. "
        f"The {PERMITTED_MODULES_SETTING} variable sets the permitted modules "
        "of the eval server and of a case container."
    )


def _import_with_cwd_fallback(mod_name: str):
    """Imports mod_name, falling back to appending os.getcwd() to sys.path."""
    try:
        return importlib.import_module(mod_name)
    except ModuleNotFoundError as e:
        if e.name is None or not (
            mod_name == e.name or mod_name.startswith(e.name + ".")
        ):
            raise
        cwd = os.path.abspath(os.getcwd())
        with _SYS_PATH_LOCK:
            if not any(os.path.abspath(p or cwd) == cwd for p in sys.path):
                # Keep cwd at the end of sys.path so lazy runtime imports work
                # without shadowing standard library or installed packages.
                sys.path.append(cwd)
                importlib.invalidate_caches()
        return importlib.import_module(mod_name)


def load_custom_class(class_path: str):
    """Dynamically imports and returns a class from a module path.

    Supports both 'module.submodule.ClassName' and 'module:ClassName' formats.
    If the target module is not found on sys.path (e.g., when invoked via an
    isolated entrypoint like `uvx`), falls back to appending `os.getcwd()` to
    `sys.path` as a last resort.

    Args:
        class_path: Fully qualified string path to the class.

    Returns:
        The imported class or attribute.

    Raises:
        ValueError: If class_path format is invalid.
        PermissionError: If a restricted process does not permit the module.
        ImportError: If the module cannot be imported.
        AttributeError: If the class does not exist in the module.

    Note:
        Loaded classes are not enforced via strict inheritance (issubclass),
        enabling duck-typed implementations of connectors and generators.
    """
    if ":" in class_path:
        mod_name, cls_name = class_path.split(":", 1)
    elif "." in class_path:
        mod_name, cls_name = class_path.rsplit(".", 1)
    else:
        raise ValueError(
            f"Invalid class_path '{class_path}'. Expected format"
            " 'module.submodule.ClassName' or 'module:ClassName'."
        )

    _check_permitted_module(class_path, mod_name)

    try:
        mod = _import_with_cwd_fallback(mod_name)
    except ImportError as e:
        raise ImportError(
            f"Failed to import module '{mod_name}' for custom class: {e}"
        ) from e

    if not hasattr(mod, cls_name):
        raise AttributeError(
            f"Module '{mod_name}' has no attribute or class '{cls_name}'."
        )

    loaded = getattr(mod, cls_name)
    # A restricted process loads only classes, not functions or modules, and
    # only classes that a permitted module defines (not re-exports like
    # "from subprocess import Popen").
    if _restricted and not inspect.isclass(loaded):
        raise CustomClassNotPermittedError(
            f"This process loads only classes for '{class_path}', not "
            f"{type(loaded).__name__}."
        )
    _check_permitted_module(class_path, getattr(loaded, "__module__", None) or "")
    return loaded
