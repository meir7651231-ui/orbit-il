"""Package 8, item 4: production readiness that can be checked without a deployment."""
from __future__ import annotations

import fcntl
import re
import subprocess
from pathlib import Path

import pytest

from app.core import scheduler
from app.core.config import Settings, get_settings
from tests.conftest import REPO, auth_headers, make_user

SECRET = "0123456789abcdef0123456789abcdef-long-random"
LIVE = dict.fromkeys((name for name, _ in Settings.LIVE_REQUIRED), "configured")
PUBLIC = {"BASE_URL": "https://app.example.org", "PRIVACY_NOTICE_URL": "https://app.example.org/privacy"}


# ---- settings ---------------------------------------------------------------------------------
def test_production_needs_public_https_addresses_a_long_secret_and_every_live_credential():
    Settings(APP_ENV="production", SECRET_KEY=SECRET, PROVIDER_MODE="live", **PUBLIC, **LIVE).check_production_safety()
    with pytest.raises(RuntimeError, match="32"):
        Settings(APP_ENV="production", SECRET_KEY="short-secret", PROVIDER_MODE="live", **PUBLIC, **LIVE).check_production_safety()
    for name, bad in (("BASE_URL", "http://app.example.org"), ("BASE_URL", "https://localhost:8000"),
                      ("PRIVACY_NOTICE_URL", "http://localhost:8000/privacy")):
        with pytest.raises(RuntimeError, match=name):
            Settings(APP_ENV="production", SECRET_KEY=SECRET, PROVIDER_MODE="live", **{**PUBLIC, name: bad}, **LIVE).check_production_safety()
    for missing in LIVE:
        with pytest.raises(RuntimeError, match=missing):
            Settings(APP_ENV="production", SECRET_KEY=SECRET, PROVIDER_MODE="live", **PUBLIC,
                     **{**LIVE, missing: ""}).check_production_safety()


def test_mock_routes_do_not_exist_in_live_mode(monkeypatch):
    from app.core.config import reset_settings_cache
    from app.core.routing import list_routes
    from app.main import create_app

    monkeypatch.setenv("PROVIDER_MODE", "live")
    reset_settings_cache()
    live_paths = {path for path, _ in list_routes(create_app())}
    assert not any(path.startswith("/mock") for path in live_paths)
    assert {"/privacy", "/webhooks/whatsapp", "/webhooks/payments", "/webhooks/voice", "/leads", "/health"} <= live_paths
    monkeypatch.setenv("APP_ENV", "production")
    reset_settings_cache()
    production_paths = {path for path, _ in list_routes(create_app())}
    assert "/docs" not in production_paths and "/openapi.json" not in production_paths, "no API explorer in production"


# ---- "/" and the public pages --------------------------------------------------------------------
def test_root_serves_the_landing_page_to_visitors_and_the_dashboard_to_users(client, db, monkeypatch):
    assert client.get("/", follow_redirects=False).headers["location"] == "/landing/"
    page = client.get("/", follow_redirects=True)
    assert page.status_code == 200 and 'dir="rtl"' in page.text and "/leads" in page.text or "leads" in page.text
    admin = make_user(db, "admin", None, "בעל החברה")
    db.commit()
    assert client.get("/", headers=auth_headers(admin), follow_redirects=False).headers["location"] == "/admin"
    from app.dashboard import routes_leads

    monkeypatch.setattr(routes_leads, "LANDING_DIR", Path("/nonexistent"))      # an image built without 07-sales/landing
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_privacy_page_is_public_complete_and_carries_no_merge_field(client):
    answer = client.get("/privacy")
    assert answer.status_code == 200 and 'lang="he"' in answer.text and 'dir="rtl"' in answer.text
    text = re.sub(r"<[^>]+>", " ", answer.text)
    for needed in ("הודעת פרטיות", "בעל השליטה במאגר", "המענה אוטומטי", "למי נמסר המידע", "הזכויות שלך", "פרטי קשר", "תנאי"):
        assert needed in text, needed
    assert "{{" not in answer.text and "הערה למערכת" not in text, "merge fields are filled, instructions to the system removed"
    assert get_settings().BRAND_NAME in text
    assert "script" not in answer.headers["content-security-policy"] and answer.headers["x-frame-options"] == "DENY"
    assert get_settings().PRIVACY_NOTICE_URL.endswith("/privacy"), "PRIVACY_NOTICE_URL points at this route"
    for path in ("/pay/thanks", "/pay/cancelled"):
        assert client.get(path).status_code == 200


# ---- the scheduler runs in exactly one process ----------------------------------------------------
def test_scheduler_does_not_start_twice(tmp_root):
    try:
        first = scheduler.start_scheduler()
        assert first is not None and scheduler.start_scheduler() is first
    finally:
        scheduler.shutdown_scheduler()
    if scheduler.core_db.get_engine().dialect.name == "sqlite":
        # another PROCESS holds the lock: this one must not start a scheduler
        lock = (get_settings().var_path / "scheduler.lock").open("w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            holder = subprocess.run(
                [str(REPO / ".venv/bin/python"), "-c",
                 "from app.core import scheduler; print(scheduler.start_scheduler() is None); scheduler.shutdown_scheduler()"],
                cwd=REPO, capture_output=True, text=True, timeout=60,
                env={"PATH": "/usr/bin:/bin", "VAR_DIR": str(get_settings().var_path),
                     "DATABASE_URL": get_settings().DATABASE_URL, "APP_ENV": "test"})
            assert holder.stdout.strip() == "True", holder.stderr[-400:]
        finally:
            lock.close()


# ---- the files of the deployment ----------------------------------------------------------------
def test_dockerfile_copies_what_the_application_reads_and_starts_one_process_behind_the_proxy():
    docker = (REPO / "Dockerfile").read_text(encoding="utf-8")
    for needed in ("COPY 07-sales/landing ./07-sales/landing", "COPY 01-legal ./01-legal", "COPY app ./app", "COPY scripts ./scripts",
                   "libpango-1.0-0", "USER app", "HEALTHCHECK", 'CMD ["sh", "scripts/start.sh"]', 'pip install -e ".[prod]"'):
        assert needed in docker, needed
    start = (REPO / "scripts/start.sh").read_text(encoding="utf-8")
    assert "alembic upgrade head" in start and "--proxy-headers" in start and "--forwarded-allow-ips" in start
    assert "--workers 1" in start and "--reload" not in start
    ignore = (REPO / ".dockerignore").read_text(encoding="utf-8").split()
    assert ".env" in ignore and "var" in ignore and "07-sales/landing" not in ignore and "07-sales" not in ignore
    render = (REPO / "render.yaml").read_text(encoding="utf-8")
    assert "numInstances: 1" in render and "region: frankfurt" in render and "healthCheckPath: /health" in render
    assert re.search(r"key: SCHEDULER_ENABLED\s+value: \"true\"", render) and "fromDatabase" in render
    secrets_in_file = re.findall(r"key: (\w*(?:TOKEN|SECRET|API_KEY|API_ID|SID|PASSPHRASE|SECRET_KEY))\s+(value: \S+)", render)
    assert secrets_in_file == [], f"a secret has a literal value in render.yaml: {secrets_in_file}"


def test_no_secret_is_committed_and_env_example_documents_every_setting():
    """Acceptance criterion 7. The patterns are those of real credentials of the five providers."""
    patterns = {
        "Anthropic key": r"sk-ant-[A-Za-z0-9_-]{20,}", "Meta token": r"\bEAA[A-Za-z0-9]{100,}\b", "Twilio SID": r"\b(AC|SK)[0-9a-f]{32}\b",
        "private key": r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----", "JWT": r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.",
        "AWS key": r"AKIA[0-9A-Z]{16}", "password in URL": r"postgres(ql)?://[^:/\s]+:[^@\s<>{}$]{6,}@(?!host|localhost|127)",
    }
    skip_dirs = {".venv", "var", "vendor", ".git", "__pycache__", ".pytest_cache", ".ruff_cache", "building_mgmt.egg-info"}
    found = []
    for path in REPO.rglob("*"):
        if not path.is_file() or skip_dirs & set(path.relative_to(REPO).parts) or path.suffix in (".pyc", ".ttf", ".xlsx", ".mp3", ".png", ".jpg"):
            continue
        if path.name == ".env":
            found.append(f"{path}: a real .env file is in the repository")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for label, pattern in patterns.items():
            if re.search(pattern, text):
                found.append(f"{path.relative_to(REPO)}: looks like a {label}")
    assert found == []
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", example, re.M))
    assert documented == set(Settings.model_fields)
    for line in example.splitlines():
        if re.match(r"^[A-Z][A-Z0-9_]*=", line):
            assert "#" in line, f"{line.split('=')[0]} has no explanation in .env.example"
    assert ".env" in (REPO / ".gitignore").read_text(encoding="utf-8").split()
