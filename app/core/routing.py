"""List every HTTP route of the application as (path, methods).

FastAPI versions differ in how included routers appear in app.routes (flat APIRoute
objects in older versions, lazily expanded router objects in newer ones). The
isolation test depends on seeing ALL routes, so the walk lives here and the test
cross-checks it against the OpenAPI schema.
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def _walk(routes: list[Any], prefix: str = "") -> Iterator[tuple[str, set[str]]]:
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):                      # newer FastAPI: included router
            for ctx in contexts():
                inner = getattr(ctx, "starlette_route", None)
                path = getattr(ctx, "path", "") or getattr(inner, "path", "")
                methods = getattr(ctx, "methods", None) or getattr(inner, "methods", None)
                if path and methods:
                    yield prefix + path, set(methods)
            continue
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        sub_routes = getattr(route, "routes", None)
        if path is not None and methods:
            yield prefix + path, set(methods)
        elif path is not None and sub_routes:       # Mount with sub-routes
            yield from _walk(sub_routes, prefix + path)


def list_routes(app: Any) -> list[tuple[str, set[str]]]:
    return sorted(_walk(app.routes), key=lambda item: item[0])
