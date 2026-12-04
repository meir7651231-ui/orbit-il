"""Acceptance criterion 3: every table and field of plan section 5.3 exists in the schema
that the Alembic migration creates."""
from __future__ import annotations

import re

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Integer, create_engine, inspect

from app.core import db as core_db
from app.core.config import reset_settings_cache
from app.core.db import Base
from tests.conftest import REPO

PLAN = REPO / "00-master-plan.md"
IMPLICIT = {"id", "created_at", "updated_at"}
# 5.3 describes the login mechanism of `users` in words rather than as column names.
PROSE_COLUMNS = {("users", "login"): ["otp_hash", "otp_expires_at"]}


def plan_data_model() -> dict[str, list[str]]:
    text = PLAN.read_text(encoding="utf-8")
    section = text[text.index("### 5.3"):text.index("### 5.4")]
    model: dict[str, list[str]] = {}
    for line in section.splitlines():
        match = re.match(r"^\|\s*`([a-z_]+)`\s*\|(.*)\|\s*$", line)
        if not match:
            continue
        cell = re.sub(r"\([^)]*\)", "", match.group(2))          # drop (enum values) and remarks
        columns = []
        for item in cell.split(","):
            item = item.strip()
            if re.fullmatch(r"[a-z][a-z0-9_]*", item):
                columns.append(item)
            elif item:
                first = re.match(r"[a-z][a-z0-9_]*", item)
                key = (match.group(1), first.group(0) if first else item)
                assert key in PROSE_COLUMNS, f"cannot interpret 5.3 entry {item!r} of table {match.group(1)}"
                columns.extend(PROSE_COLUMNS[key])
        model[match.group(1)] = columns
    return model


@pytest.fixture(scope="module")
def migrated_engine(tmp_path_factory):
    """A brand-new database built only by `alembic upgrade head`."""
    path = tmp_path_factory.mktemp("migrated") / "migrated.db"
    engine = create_engine(f"sqlite:///{path}")
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "app" / "core" / "migrations"))
    config.attributes["connection"] = engine
    config.attributes["configure_logging"] = False
    command.upgrade(config, "head")
    yield engine
    engine.dispose()
    reset_settings_cache()
    core_db.reset_engine()


def test_plan_lists_34_tables():
    model = plan_data_model()
    assert len(model) == 34
    assert {"buildings", "units", "charges", "payments", "audit_log", "jobs", "outbox"} <= set(model)


def test_every_table_and_field_of_5_3_exists(migrated_engine):
    inspector = inspect(migrated_engine)
    tables = set(inspector.get_table_names())
    missing = []
    for table, columns in plan_data_model().items():
        if table not in tables:
            missing.append(table)
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        missing += [f"{table}.{column}" for column in list(columns) + sorted(IMPLICIT) if column not in existing]
    assert not missing, f"missing from the schema: {missing}"


def test_migration_matches_models(migrated_engine):
    with migrated_engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), Base.metadata)
    assert diff == [], f"models and migration differ: {diff}"


def test_additions_from_package_1_exist(migrated_engine):
    inspector = inspect(migrated_engine)
    documents = {c["name"] for c in inspector.get_columns("documents")}
    assert {"building_id", "unit_id", "debt_case_id", "doc_type", "file_path", "uploaded_by_person_id", "uploaded_at"} <= documents
    assert "available_shabbat_holidays" in {c["name"] for c in inspector.get_columns("vendors")}


def test_money_columns_are_integer_agorot():
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.name.endswith("_agorot"):
                assert isinstance(column.type, Integer), f"{table.name}.{column.name} must be INTEGER"


def test_operational_tables_carry_building_id():
    for name in ("units", "charges", "payments", "receipts", "bank_transactions", "expenses", "payment_batches",
                 "tickets", "recurring_tasks", "debt_cases", "monthly_reports", "company_invoices", "documents",
                 "committee_members", "assembly_resolutions", "building_vendors"):
        assert "building_id" in Base.metadata.tables[name].columns, name
