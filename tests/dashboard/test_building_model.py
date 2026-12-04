"""The 3D view of the building on the overview: the data it draws and who may read it."""
from __future__ import annotations

from tests.dashboard.conftest import HTML, login

CHAIR, OWNER_ONLY = "0501234567", "0501234517"


def test_overview_carries_the_3d_view_and_its_script(client, demo):
    login(client, CHAIR)
    page = client.get(f"/dashboard/{demo.id}", headers=HTML).text
    assert f'data-b3d="/dashboard/{demo.id}/model.json"' in page
    assert '/static/building3d.js' in page
    assert client.get("/static/building3d.js").status_code == 200
    assert client.get("/static/vendor/three.min.js").status_code == 200


def test_model_has_every_active_unit_with_floor_and_balance_and_the_open_tickets(client, demo):
    login(client, CHAIR)
    model = client.get(f"/dashboard/{demo.id}/model.json").json()
    assert len(model["units"]) == 24
    assert {u["floor"] for u in model["units"]} == {1, 2, 3, 4, 5, 6}
    unit7 = next(u for u in model["units"] if u["number"] == "7")
    assert unit7["owes"] is True and unit7["balance"] == "700.00"
    assert sum(1 for u in model["units"] if u["owes"]) >= 1
    assert model["faults"], "the demo has open tickets"
    pump = next(f for f in model["faults"] if f["id"] == 5)
    assert pump["system"] == "water" and pump["waiting"] is True
    roof = next(f for f in model["faults"] if f["id"] == 6)
    assert roof["roof"] is True


def test_model_is_closed_to_an_owner_viewer_and_to_visitors(client, demo):
    login(client, OWNER_ONLY)
    assert client.get(f"/dashboard/{demo.id}/model.json").status_code == 403
    client.cookies.clear()
    assert client.get(f"/dashboard/{demo.id}/model.json", follow_redirects=False).status_code in (303, 401, 403)
