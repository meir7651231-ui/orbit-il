"""Uploaded documents for a debt claim file (addition to plan 5.3, see docs/changes.md)."""
from __future__ import annotations

from sqlalchemy import select

from app.core import files
from app.core import models as m
from tests.conftest import auth_headers, fresh


def test_upload_list_download_delete(client, db, two_buildings):
    a = two_buildings["a"]
    user = two_buildings["committee_a"]
    headers = auth_headers(user)
    unit = db.scalar(select(m.Unit).where(m.Unit.building_id == a.id))
    case = m.DebtCase(building_id=a.id, unit_id=unit.id, total_agorot=70_000)
    db.add(case)
    db.commit()

    content = b"%PDF-1.4 land registry extract"
    response = client.post(f"/api/buildings/{a.id}/documents", headers=headers,
                           files={"file": ("../../נסח טאבו.pdf", content, "application/pdf")},
                           data={"doc_type": "land_registry_extract", "debt_case_id": str(case.id), "title": "נסח רישום"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["unit_id"] == unit.id and body["debt_case_id"] == case.id and body["uploaded_by_person_id"] == user.person_id
    assert body["uploaded_at"] and body["size_bytes"] == len(content)

    fresh(db)
    doc = db.get(m.Document, body["id"])
    assert doc.doc_type == m.DocumentType.LAND_REGISTRY_EXTRACT
    assert doc.file_path.startswith(f"buildings/{a.id}/documents/") and ".." not in doc.file_path
    assert files.get_storage().read(doc.file_path) == content

    listed = client.get(f"/api/buildings/{a.id}/documents?debt_case_id={case.id}", headers=headers).json()
    assert [d["id"] for d in listed] == [doc.id]
    assert client.get(f"/api/buildings/{a.id}/documents?doc_type=agreed_bylaws", headers=headers).json() == []
    download = client.get(f"/api/buildings/{a.id}/documents/{doc.id}/download", headers=headers)
    assert download.status_code == 200 and download.content == content
    fresh(db)
    audit_actions = set(db.scalars(select(m.AuditLog.action).where(m.AuditLog.entity == "documents")))
    assert {"create", "document_downloaded"} <= audit_actions

    key = doc.file_path
    assert client.delete(f"/api/buildings/{a.id}/documents/{doc.id}", headers=headers).status_code == 200
    assert not files.get_storage().exists(key)


def test_upload_validation(client, two_buildings):
    a = two_buildings["a"]
    headers = auth_headers(two_buildings["committee_a"])
    url = f"/api/buildings/{a.id}/documents"
    pdf = ("a.pdf", b"%PDF", "application/pdf")
    assert client.post(url, headers=headers, files={"file": pdf}, data={"doc_type": "nonsense"}).status_code == 422
    exe = ("virus.exe", b"MZ", "application/octet-stream")
    assert client.post(url, headers=headers, files={"file": exe}, data={"doc_type": "other"}).status_code == 415
    empty = ("a.pdf", b"", "application/pdf")
    assert client.post(url, headers=headers, files={"file": empty}, data={"doc_type": "other"}).status_code == 400


def test_storage_refuses_path_traversal(tmp_path):
    storage = files.LocalFileStorage(tmp_path)
    storage.save("a/b.txt", b"x")
    assert storage.read("a/b.txt") == b"x"
    for bad in ("../outside.txt", "a/../../outside.txt", "/etc/passwd"):
        try:
            storage.save(bad, b"x")
        except ValueError:
            continue
        raise AssertionError(f"{bad} was accepted")
    assert files.safe_filename("../../etc/passwd") == "passwd"
    assert "/" not in files.safe_filename("a/b\\c d.pdf")
