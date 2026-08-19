"""The public, read-only web surface. `create_app` needs the `[web]` extra."""

from .app import create_app

__all__ = ["create_app"]
