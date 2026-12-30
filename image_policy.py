"""Disable unused Pillow math until a fixed upstream wheel can be pinned."""
import sys


def apply():
    # GHSA-rr9w-vmjp-9cg9. No untrusted image calculation in this beta.
    for name in ("PIL.ImageMath", "PIL._imagingmath"):
        if sys.modules.get(name) is not None:
            raise RuntimeError("Pillow math loaded before safety policy")
        sys.modules[name] = None
