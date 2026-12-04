"""Core JSON API of package 2: building import and uploaded documents.

Every route with {building_id} goes through auth.building_router(), which enforces
building isolation (403 for a committee user of another building). The HTML screens
are package 6; they can call these functions or routes.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, files, importer
from app.core.auth import CurrentUser, building_router, get_current_user, require_admin
from app.core.db import get_db
from app.core.models import Building, DebtCase, Document, DocumentType, Unit

router = building_router("/api/buildings", tags=["buildings"])
admin_router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _building_or_404(db: Session, building_id: int) -> Building:
    building = db.get(Building, building_id)
    if building is None:
        raise HTTPException(status_code=404, detail="הבניין לא נמצא")
    return building


def _document_dict(doc: Document) -> dict:
    return {"id": doc.id, "building_id": doc.building_id, "unit_id": doc.unit_id, "debt_case_id": doc.debt_case_id,
            "doc_type": doc.doc_type.value, "title": doc.title, "original_filename": doc.original_filename,
            "content_type": doc.content_type, "size_bytes": doc.size_bytes,
            "uploaded_by_person_id": doc.uploaded_by_person_id, "uploaded_at": doc.uploaded_at.isoformat()}


@router.get("")
def get_building(building_id: int, db: Session = Depends(get_db)) -> dict:
    b = _building_or_404(db, building_id)
    return {"id": b.id, "name": b.name, "address": b.address, "city": b.city, "status": b.status.value,
            "units_count": b.units_count, "fee_method": b.fee_method.value, "bylaws_type": b.bylaws_type.value}


# ---- Excel import -------------------------------------------------------------
async def _read_upload(upload: UploadFile, allowed: set[str]) -> bytes:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in allowed:
        raise HTTPException(status_code=415, detail="סוג הקובץ אינו נתמך")
    data = await upload.read(files.MAX_UPLOAD_BYTES + 1)
    if len(data) > files.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="הקובץ גדול מדי (עד 15MB)")
    if not data:
        raise HTTPException(status_code=400, detail="הקובץ ריק")
    return data


def _import_response(result: importer.ImportResult, db: Session) -> Response:
    import json

    if result.ok:
        db.commit()
    else:
        db.rollback()
    return Response(content=json.dumps(result.as_dict(), ensure_ascii=False), media_type="application/json",
                    status_code=201 if result.ok else 422)


@router.post("/import")
async def import_units(building_id: int, file: UploadFile = File(...), db: Session = Depends(get_db)) -> Response:
    """Fill an existing building (with no units yet) from the Excel template."""
    _building_or_404(db, building_id)
    data = await _read_upload(file, {".xlsx"})
    return _import_response(importer.import_building(db, data, building_id=building_id), db)


@admin_router.post("/buildings/import")
async def import_new_building(file: UploadFile = File(...), db: Session = Depends(get_db)) -> Response:
    """Create a new building (status onboarding) from the Excel template. Admin only."""
    data = await _read_upload(file, {".xlsx"})
    return _import_response(importer.import_building(db, data), db)


# ---- Uploaded documents (claim file items and other committee uploads) ----------
@router.get("/documents")
def list_documents(building_id: int, doc_type: str | None = None, unit_id: int | None = None,
                   debt_case_id: int | None = None, db: Session = Depends(get_db)) -> list[dict]:
    stmt = select(Document).where(Document.building_id == building_id).order_by(Document.id.desc())
    if doc_type:
        if doc_type not in {t.value for t in DocumentType}:
            raise HTTPException(status_code=422, detail="סוג מסמך לא מוכר")
        stmt = stmt.where(Document.doc_type == doc_type)
    if unit_id is not None:
        stmt = stmt.where(Document.unit_id == unit_id)
    if debt_case_id is not None:
        stmt = stmt.where(Document.debt_case_id == debt_case_id)
    return [_document_dict(d) for d in db.scalars(stmt)]


@router.post("/documents", status_code=201)
async def upload_document(building_id: int, file: UploadFile = File(...), doc_type: str = Form(...),
                          unit_id: int | None = Form(None), debt_case_id: int | None = Form(None),
                          title: str | None = Form(None), notes: str | None = Form(None),
                          user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    _building_or_404(db, building_id)
    if doc_type not in {t.value for t in DocumentType}:
        raise HTTPException(status_code=422, detail="סוג מסמך לא מוכר")
    # A unit or debt case from another building must never be linked (building isolation).
    if unit_id is not None:
        unit = db.get(Unit, unit_id)
        if unit is None or unit.building_id != building_id:
            raise HTTPException(status_code=422, detail="הדירה אינה שייכת לבניין הזה")
    if debt_case_id is not None:
        case = db.get(DebtCase, debt_case_id)
        if case is None or case.building_id != building_id:
            raise HTTPException(status_code=422, detail="תיק החוב אינו שייך לבניין הזה")
        if unit_id is None:
            unit_id = case.unit_id
        elif case.unit_id != unit_id:
            raise HTTPException(status_code=422, detail="תיק החוב אינו שייך לדירה הזאת")
    data = await _read_upload(file, files.ALLOWED_UPLOAD_SUFFIXES)
    key = files.get_storage().save(files.building_key(building_id, "documents", file.filename or "document"), data)
    doc = Document(building_id=building_id, unit_id=unit_id, debt_case_id=debt_case_id, doc_type=doc_type,
                   title=title, file_path=key, original_filename=files.safe_filename(file.filename or "document"),
                   content_type=file.content_type, size_bytes=len(data), uploaded_by_person_id=user.person_id,
                   notes=notes)
    db.add(doc)
    db.commit()
    return _document_dict(doc)


def _document_or_404(db: Session, building_id: int, document_id: int) -> Document:
    doc = db.get(Document, document_id)
    if doc is None or doc.building_id != building_id:
        raise HTTPException(status_code=404, detail="המסמך לא נמצא")
    return doc


@router.get("/documents/{document_id}")
def get_document(building_id: int, document_id: int, db: Session = Depends(get_db)) -> dict:
    return _document_dict(_document_or_404(db, building_id, document_id))


@router.get("/documents/{document_id}/download")
def download_document(building_id: int, document_id: int, db: Session = Depends(get_db)) -> Response:
    doc = _document_or_404(db, building_id, document_id)
    storage = files.get_storage()
    if not storage.exists(doc.file_path):
        raise HTTPException(status_code=404, detail="הקובץ לא נמצא באחסון")
    audit.record(db, action="document_downloaded", entity="documents", entity_id=doc.id, building_id=building_id)
    db.commit()
    return Response(content=storage.read(doc.file_path), media_type=doc.content_type or "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="document-{doc.id}{Path(doc.file_path).suffix}"',
                             "X-Content-Type-Options": "nosniff"})


@router.delete("/documents/{document_id}")
def delete_document(building_id: int, document_id: int, db: Session = Depends(get_db)) -> dict:
    doc = _document_or_404(db, building_id, document_id)
    key = doc.file_path
    db.delete(doc)
    db.commit()
    files.get_storage().delete(key)
    return {"status": "ok"}
