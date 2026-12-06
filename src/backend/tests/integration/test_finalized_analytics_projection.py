"""Run against a disposable, migrated loopback PostGIS instance."""

from concurrent.futures import ThreadPoolExecutor
from os import environ
from queue import Queue
from threading import Barrier, Event
from time import monotonic
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import auth
from api.routes.regional import validator
from database import get_db
from services.regional_incidents import lifecycle

pytestmark = pytest.mark.integration


@pytest.fixture
def projection_harness(monkeypatch):
    urls = [environ.get(f"WIMS_TEST_PROJECTION_{name}_URL") for name in ("ADMIN", "APP")]
    if not all(urls):
        pytest.skip("Set WIMS_TEST_PROJECTION_ADMIN_URL and WIMS_TEST_PROJECTION_APP_URL")
    admin_url, app_url = map(make_url, urls)
    assert all(
        url.host == "127.0.0.1" and url.database.startswith("projection_test_")
        for url in (admin_url, app_url)
    )
    assert (admin_url.port, admin_url.database) == (app_url.port, app_url.database)
    engine = create_engine(admin_url)
    app_engine = create_engine(app_url)
    with app_engine.connect() as conn:
        assert conn.execute(
            text("""
            SELECT NOT (rolsuper OR rolbypassrls) AND pg_has_role(rolname, 'wims_app', 'USAGE')
            FROM pg_roles WHERE rolname = current_user
        """)
        ).scalar_one()
    actor, encoder = uuid4(), uuid4()
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL app.audit_source = 'app'"))
        home, incident_region = conn.execute(
            text("SELECT region_id FROM wims.ref_regions ORDER BY region_id LIMIT 2")
        ).scalars()
        for uid, role, region in (
            (actor, "NATIONAL_VALIDATOR", home),
            (encoder, "REGIONAL_ENCODER", incident_region),
        ):
            conn.execute(
                text("""
                INSERT INTO wims.users (user_id, keycloak_id, username, role, assigned_region_id)
                VALUES (:id, :subject, :name, :role, :region)
            """),
                {
                    "id": uid,
                    "subject": uuid4(),
                    "name": f"synthetic-{uid.hex}",
                    "role": role,
                    "region": region,
                },
            )
        incident = conn.execute(
            text("""
            INSERT INTO wims.fire_incidents (encoder_id, region_id, location, verification_status, data_hash)
            VALUES (:encoder, :region, ST_SetSRID(ST_MakePoint(121, 14), 4326)::geography, 'VERIFIED', repeat('a',64))
            RETURNING incident_id
        """),
            {"encoder": encoder, "region": incident_region},
        ).scalar_one()
        conn.execute(
            text("""
            INSERT INTO wims.incident_nonsensitive_details (incident_id, notification_dt, civilian_injured)
            VALUES (:id, '2025-11-20T06:30:00Z', 1)
        """),
            {"id": incident},
        )
        conn.execute(
            text("""
            INSERT INTO wims.analytics_incident_facts (incident_id, region_id, civilian_injured)
            VALUES (:id, :region, 1)
        """),
            {"id": incident, "region": incident_region},
        )

    def bootstrap_session():
        with Session(engine) as db:
            yield db

    app = FastAPI()
    app.include_router(validator.router, prefix="/api/regional")
    app.dependency_overrides[auth.get_current_wims_user] = lambda: {
        "user_id": actor,
        "role": "NATIONAL_VALIDATOR",
    }
    app.dependency_overrides[get_db] = bootstrap_session
    monkeypatch.setattr(auth, "_SessionLocal", lambda: Session(app_engine))
    monkeypatch.setattr(validator, "publish_incident_event_sync", lambda *a, **kw: None)

    async def ignore_event(*args, **kwargs):
        return None

    monkeypatch.setattr(validator, "publish_incident_event", ignore_event)
    with TestClient(app) as client:
        yield client, engine, app_engine, actor, incident
    app_engine.dispose()
    engine.dispose()


def test_out_of_region_validator_archival_correction_and_restore_sync_fact(projection_harness):
    client, engine, app_engine, actor, incident = projection_harness

    def fact():
        with engine.connect() as conn:
            return (
                conn.execute(
                    text("""
                SELECT civilian_injured FROM wims.analytics_incident_facts WHERE incident_id = :id
            """),
                    {"id": incident},
                )
                .scalars()
                .all()
            )

    def patch(path, **kwargs):
        response = client.patch(f"/api/regional/{path}", **kwargs)
        assert response.status_code == 200, response.text

    # The validator can review the official incident but the fact is not in their analytics scope.
    with app_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('wims.current_user_id', :actor, true)"), {"actor": str(actor)}
        )
        assert (
            conn.execute(
                text(
                    "SELECT incident_id FROM wims.analytics_incident_facts WHERE incident_id = :id"
                ),
                {"id": incident},
            ).first()
            is None
        )
    assert fact() == [1]

    path = f"validator/incidents/{incident}"
    patch(f"{path}/archive")
    assert fact() == []
    patch(f"{path}/unarchive")
    assert fact() == [1]
    patch(f"incidents/{incident}/correct", json={"corrections": {"civilian_injured": 2}})
    assert fact() == [2]

    # Access remains region-scoped after projection.
    with app_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('wims.current_user_id', :actor, true)"), {"actor": str(actor)}
        )
        assert (
            conn.execute(
                text(
                    "SELECT incident_id FROM wims.analytics_incident_facts WHERE incident_id = :id"
                ),
                {"id": incident},
            ).first()
            is None
        )


def test_projection_failure_rolls_back_archive_and_history(projection_harness, monkeypatch):
    client, engine, _, _, incident = projection_harness

    def fail(_db, _incident_id, *, strict):
        assert strict
        raise RuntimeError("Synthetic projection failure")

    monkeypatch.setattr(lifecycle, "sync_incident_to_analytics", fail)
    response = client.patch(f"/api/regional/validator/incidents/{incident}/archive")
    assert response.status_code == 500, response.text
    with engine.connect() as conn:
        assert conn.execute(
            text("""
            SELECT i.is_archived, f.incident_id, (SELECT count(*) FROM wims.incident_verification_history h
                WHERE h.target_type = 'OFFICIAL' AND h.target_id = :id AND h.action_label = 'ARCHIVED')
            FROM wims.fire_incidents i JOIN wims.analytics_incident_facts f USING (incident_id)
            WHERE i.incident_id = :id
        """),
            {"id": incident},
        ).one() == (False, incident, 0)


@pytest.mark.parametrize("action", ["archive", "unarchive"])
def test_concurrent_same_client_id_is_acknowledged(projection_harness, monkeypatch, action):
    client, engine, _, _, incident = projection_harness
    path = f"/api/regional/validator/incidents/{incident}"
    if action == "unarchive":
        assert client.patch(f"{path}/archive").status_code == 200
    command = (
        "archive_finalized_incident" if action == "archive" else "unarchive_finalized_incident"
    )
    original = getattr(validator, command)
    before_lock = Barrier(2, timeout=6)

    def overlap(*args, **kwargs):
        # Both independent requests already passed the route's cheap replay check.
        before_lock.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(validator, command, overlap)
    client_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(
            pool.map(
                lambda _: client.patch(f"{path}/{action}", json={"client_id": client_id}), range(2)
            )
        )
    assert [result.status_code for result in attempts] == [200, 200], [r.text for r in attempts]
    assert {result.json()["status"] for result in attempts} == {f"{action}d", "already_applied"}
    with engine.connect() as conn:
        assert (
            conn.execute(
                text("""
            SELECT count(*) FROM wims.incident_verification_history WHERE client_id = :id
        """),
                {"id": client_id},
            ).scalar_one()
            == 1
        )


def test_projection_waiter_cannot_restore_an_archived_fact(projection_harness, monkeypatch):
    client, engine, app_engine, actor, incident = projection_harness
    original = lifecycle.sync_incident_to_analytics
    projected, release_archive = Event(), Event()
    waiting_pid: Queue[int] = Queue()

    def pause_after_pruning(db, incident_id, *, strict):
        original(db, incident_id, strict=strict)
        projected.set()
        assert release_archive.wait(timeout=8)

    def replay():
        with app_engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('wims.current_user_id', :actor, true)"),
                {"actor": str(actor)},
            )
            waiting_pid.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
            return conn.execute(
                text("SELECT wims.project_analytics_incident(:id)"), {"id": incident}
            ).scalar_one()

    monkeypatch.setattr(lifecycle, "sync_incident_to_analytics", pause_after_pruning)
    with ThreadPoolExecutor(max_workers=2) as pool:
        archive = pool.submit(client.patch, f"/api/regional/validator/incidents/{incident}/archive")
        try:
            assert projected.wait(timeout=5), "archive did not reach the projection"
            waiter = pool.submit(replay)
            pid = waiting_pid.get(timeout=5)
            deadline = monotonic() + 5
            with engine.connect() as conn:
                while not conn.execute(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                ).scalar_one():
                    assert monotonic() < deadline, (
                        "projection did not wait for the archive transaction"
                    )
                    release_archive.wait(0.01)
        finally:
            release_archive.set()
        assert archive.result(timeout=8).status_code == 200
        assert waiter.result(timeout=8) is True

    with engine.connect() as conn:
        assert (
            conn.execute(
                text(
                    "SELECT incident_id FROM wims.analytics_incident_facts WHERE incident_id = :id"
                ),
                {"id": incident},
            ).first()
            is None
        )


def test_invisible_source_does_not_authorize_projection(projection_harness):
    _, engine, app_engine, _, incident = projection_harness
    unrelated = uuid4()
    with engine.begin() as conn:
        conn.execute(
            text("""
            INSERT INTO wims.users (user_id, keycloak_id, username, role, assigned_region_id)
            VALUES (:id, :subject, :name, 'REGIONAL_ENCODER', (SELECT min(region_id) FROM wims.ref_regions))
        """),
            {"id": unrelated, "subject": uuid4(), "name": f"synthetic-{unrelated.hex}"},
        )
    with app_engine.begin() as conn:
        projection = text("SELECT wims.project_analytics_incident(:id)")
        assert conn.execute(projection, {"id": incident}).scalar_one() is False
        conn.execute(
            text("SELECT set_config('wims.current_user_id', :actor, true)"),
            {"actor": str(unrelated)},
        )
        assert conn.execute(projection, {"id": incident}).scalar_one() is False
        assert conn.execute(
            text("SELECT NOT pg_has_role(current_user, 'wims_analytics_projector', 'MEMBER')")
        ).scalar_one()
    with engine.connect() as conn:
        assert (
            conn.execute(
                text(
                    "SELECT civilian_injured FROM wims.analytics_incident_facts WHERE incident_id = :id"
                ),
                {"id": incident},
            ).scalar_one()
            == 1
        )
