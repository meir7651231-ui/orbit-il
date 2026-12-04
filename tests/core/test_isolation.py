"""Acceptance criterion 6: a committee user of building A gets 403 on every route of
building B. The test walks ALL registered routes, so routes added by later packages
are covered automatically as long as their path contains {building_id}."""
from __future__ import annotations

import re

from sqlalchemy import func, select

from app.core import models as m
from app.core.routing import list_routes
from tests.conftest import auth_headers, fresh

PARAM = re.compile(r"\{([a-z_]+)(?::[a-z]+)?\}")


def building_routes(app) -> list[tuple[str, str]]:
    return [(method, path) for path, methods in list_routes(app) for method in sorted(methods)
            if "{building_id}" in path and method not in ("HEAD", "OPTIONS")]


def fill(path: str, building_id: int) -> str:
    return PARAM.sub(lambda match: str(building_id) if match.group(1) == "building_id" else "1", path)


def test_route_walker_sees_every_route(client):
    """Guard for the walker itself: everything in the OpenAPI schema must be found."""
    found = {path for path, _ in list_routes(client.app)}
    documented = set(client.app.openapi()["paths"])
    assert documented <= found, documented - found
    assert {"/health", "/webhooks/whatsapp", "/webhooks/payments", "/webhooks/voice",
            "/mock/pay/{link_id}", "/mock/inbound"} <= found


def test_there_are_building_routes_to_check(client):
    routes = building_routes(client.app)
    assert len(routes) >= 7
    assert ("POST", "/api/buildings/{building_id}/documents") in routes


def test_committee_of_a_gets_403_on_every_route_of_b(client, two_buildings):
    a, b = two_buildings["a"], two_buildings["b"]
    headers = auth_headers(two_buildings["committee_a"])
    checked = []
    for method, path in building_routes(client.app):
        response = client.request(method, fill(path, b.id), headers=headers)
        assert response.status_code == 403, f"{method} {path} answered {response.status_code} for another building"
        checked.append((method, path))
    assert checked
    # the same user is NOT blocked on the own building (so 403 above is really about isolation)
    assert client.get(f"/api/buildings/{a.id}", headers=headers).status_code == 200
    assert client.get(f"/api/buildings/{a.id}/documents", headers=headers).status_code == 200


def test_unknown_building_is_also_403_for_committee(client, two_buildings):
    headers = auth_headers(two_buildings["committee_a"])
    for method, path in building_routes(client.app):
        assert client.request(method, fill(path, 999_999), headers=headers).status_code == 403


def test_every_building_route_requires_login(client, two_buildings):
    for method, path in building_routes(client.app):
        assert client.request(method, fill(path, two_buildings["a"].id)).status_code == 401, (method, path)
        bad = {"Authorization": "Bearer forged.token"}
        assert client.request(method, fill(path, two_buildings["a"].id), headers=bad).status_code == 401


def test_owner_viewer_is_blocked_from_committee_routes_even_in_own_building(client, two_buildings):
    headers = auth_headers(two_buildings["owner_a"])
    for method, path in building_routes(client.app):
        for building in (two_buildings["a"], two_buildings["b"]):
            assert client.request(method, fill(path, building.id), headers=headers).status_code == 403, (method, path)


def test_admin_reaches_both_buildings_and_committee_cannot_use_admin_routes(client, two_buildings):
    admin = auth_headers(two_buildings["admin"])
    assert client.get(f"/api/buildings/{two_buildings['a'].id}", headers=admin).status_code == 200
    assert client.get(f"/api/buildings/{two_buildings['b'].id}", headers=admin).status_code == 200
    committee = auth_headers(two_buildings["committee_a"])
    for path, methods in list_routes(client.app):
        if path.startswith("/admin"):
            for method in methods - {"HEAD", "OPTIONS"}:
                assert client.request(method, path, headers=committee).status_code == 403, (method, path)


def test_cannot_attach_a_unit_or_document_of_another_building(client, db, two_buildings):
    a, b = two_buildings["a"], two_buildings["b"]
    headers = auth_headers(two_buildings["committee_a"])
    unit_b = db.scalar(select(m.Unit).where(m.Unit.building_id == b.id))
    pdf = {"file": ("nesach.pdf", b"%PDF-1.4 demo", "application/pdf")}
    # own building + a unit of the other building -> refused, nothing stored
    response = client.post(f"/api/buildings/{a.id}/documents", headers=headers, files=pdf,
                           data={"doc_type": "land_registry_extract", "unit_id": str(unit_b.id)})
    assert response.status_code == 422
    fresh(db)
    assert db.scalar(select(func.count()).select_from(m.Document)) == 0
    # a document of B is not reachable through A's URL (and B's URL is 403)
    other = client.post(f"/api/buildings/{b.id}/documents", headers=auth_headers(two_buildings["committee_b"]), files=pdf,
                        data={"doc_type": "agreed_bylaws"})
    assert other.status_code == 201
    doc_id = other.json()["id"]
    assert client.get(f"/api/buildings/{a.id}/documents/{doc_id}", headers=headers).status_code == 404
    assert client.get(f"/api/buildings/{a.id}/documents/{doc_id}/download", headers=headers).status_code == 404
    assert client.get(f"/api/buildings/{b.id}/documents/{doc_id}/download", headers=headers).status_code == 403
    assert client.delete(f"/api/buildings/{a.id}/documents/{doc_id}", headers=headers).status_code == 404


def test_building_router_helper_guards_new_routes(two_buildings):
    """A route that a later package adds with building_router() is protected with no extra code."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core.auth import building_router

    router = building_router("/dashboard")

    @router.get("/debtors")
    def debtors(building_id: int) -> dict:
        return {"building_id": building_id}

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as test_client:
        headers = auth_headers(two_buildings["committee_a"])
        assert test_client.get(f"/dashboard/{two_buildings['b'].id}/debtors", headers=headers).status_code == 403
        assert test_client.get(f"/dashboard/{two_buildings['a'].id}/debtors", headers=headers).status_code == 200
        assert test_client.get(f"/dashboard/{two_buildings['a'].id}/debtors").status_code == 401
