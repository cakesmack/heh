"""Organizer pagination and request-scoped state on an isolated test database."""
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine

from app.api.organizers import list_organizers
from app.core import database
from app.main import app
from app.models.event import Event
from app.models.group_member import GroupMember
from app.models.organizer import Organizer
from app.models.user import User


pytestmark = pytest.mark.filterwarnings("error:SELECT statement has a cartesian product:sqlalchemy.exc.SAWarning")


@pytest.fixture
def directory(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'directory.db').as_posix()}")
    monkeypatch.setattr(database, "engine", engine)
    SQLModel.metadata.create_all(engine)
    owner, other = uuid4().hex, uuid4().hex
    with Session(engine) as session:
        session.add_all([
            User(id=owner, username="owner", email="owner@example.com"),
            User(id=other, username="other", email="other@example.com"),
        ])
        first = Organizer(name="Alpha", slug="alpha", user_id=owner, city="Inverness", group_type="Club")
        second = Organizer(name="Beta", slug="beta", user_id=other, city="Nairn", group_type="Group")
        session.add_all([first, second, Organizer(name="Gamma", slug="gamma", user_id=other)])
        for group in (first, second):
            session.add(GroupMember(group_id=group.id, user_id=owner))
        now = datetime.utcnow()
        for title, days, status, cancelled in [
            ("Show", 1, "published", False), ("Show", 2, "published", False),
            ("Past", -1, "published", False), ("Hidden", 3, "pending_review", False),
            ("Cancelled", 4, "published", True),
        ]:
            start = now + timedelta(days=days)
            session.add(Event(title=title, organizer_profile_id=second.id, status=status,
                              is_cancelled=cancelled, date_start=start, date_end=start + timedelta(hours=1)))
        session.commit()
    try:
        yield engine, owner
    finally:
        engine.dispose()


def test_filtered_directory_counts_only_matches_without_cartesian_product(directory):
    engine, owner = directory
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    client = TestClient(app)
    def page(**params):
        response = client.get("/api/organizers", params={"user_id": str(UUID(owner)), **params})
        assert response.status_code == 200, response.text
        assert engine.pool.checkedout() == 0
        data = response.json()
        return data["total"], [(org["name"], org["upcoming_events_count"]) for org in data["organizers"]]

    assert page(limit=1) == (2, [("Beta", 1)])
    assert len(statements) == 2
    assert "from organizers" in statements[0] and "join events" not in statements[0]
    assert "anon_1" not in statements[0] and "order by" not in statements[0]
    assert page(skip=1) == (2, [("Alpha", 0)])
    assert page(city="Nairn") == (1, [("Beta", 1)])
    assert page(group_type="Club") == (1, [("Alpha", 0)])
    assert page(city="Nairn", group_type="Club") == (0, [])
    assert page(skip=5) == (2, [])


def test_repeated_directory_queries_release_sessions_and_reuse_compiled_statements(directory):
    engine, owner = directory
    for index in range(100):
        dependency = database.get_session()
        session = next(dependency)
        try:
            user_id = owner if index % 2 == 0 else uuid4().hex
            result = list_organizers(skip=0, limit=index + 2, user_id=user_id, session=session)
            assert result.total == (2 if user_id == owner else 0)
            assert not session.dirty and not session.new
            assert len(session.identity_map) <= result.total
        finally:
            dependency.close()
        assert not session.identity_map and not session.in_transaction()
        assert engine.pool.checkedout() == 0
        # The first compilation can use different ORM compile options on the
        # nested membership SELECT. Both page keys must generate identical SQL.
        if index == 1:
            warmed_size = len(engine._compiled_cache)
            assert warmed_size <= 3
        if index >= 1:
            assert len(engine._compiled_cache) == warmed_size
        assert len({compiled.string for compiled in engine._compiled_cache.values()}) == 2
