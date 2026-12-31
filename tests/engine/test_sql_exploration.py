import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.explore import register_exploration
from app.engine.audit import AuditStore
from app.engine.chat import ChatStore
from app.engine.execution import QueryRows
from app.engine.explore_sql import ExploreDenied, validate_candidate
from app.engine.identity import LocalIdentityProvider
from app.engine.postgres_execution import PostgresExecutor
from app.engine.principals import chinook_principals
from app.engine.semantic.catalog_document import from_document, to_document
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
)
from app.engine.semantic.repository import PgSemanticRepository, catalog_content_hash
from app.llm.protocol import Completion
from app.platform_db.namespace import namespace_for_locator
from scripts.check_explore_peak_years import compare_result, expected_from_lines

SOURCE = "chinook-postgresql"
MANAGER = {"X-Principal": "chinook-manager"}


@pytest.fixture
def semantic():
    path = Path("fixtures/chinook/catalog_explore.yaml")
    return from_document(yaml.safe_load(path.read_text(encoding="utf-8"))).catalog


@pytest.fixture
def physical(semantic):
    catalog = semantic.exploration
    columns = {t.table: set() for t in catalog.tables}
    for c in (*catalog.columns, *(c for j in catalog.joins for c in (j.left, j.right))):
        columns[c.table].add(c.column)
    columns["artist"].add("name")
    columns["playlist"].add("name")
    return tuple(
        PhysicalTable("public", t, tuple(PhysicalColumn(c) for c in sorted(names)))
        for t, names in columns.items()
    )


@pytest.fixture
def keys(semantic):
    return tuple(
        PhysicalKey(t, c + "_key", "primary", (c,), "public")
        for t, c in sorted({(j.right.table, j.right.column) for j in semantic.exploration.joins})
    )


def test_exploration_snapshot_is_versioned(tmp_path, pg_platform_url, semantic, physical, keys):
    db = tmp_path / "catalog.sqlite"
    ns = namespace_for_locator(db)
    repo = PgSemanticRepository(pg_platform_url, namespace=ns)
    store = PgPhysicalRepository(pg_platform_url, namespace=ns)
    store.initialize()
    store.register_source(DataSource(SOURCE, "Chinook", "postgresql", "postgresql", "public"))
    store.save_tables(SOURCE, physical, keys=keys)
    governance = SemanticGovernance(repo, store, source_id=SOURCE)
    governance.initialize()
    # Verify the versioned extension without requiring unrelated governed compiler metrics.
    semantic = replace(semantic, relations=())
    governance.save_draft("initial", semantic)
    assert governance.validate_draft("initial").ok
    governance.publish_draft("initial", "old")
    note = semantic.exploration.tables[0].model_copy(update={"description": "New description"})
    updated = replace(
        semantic,
        exploration=semantic.exploration.model_copy(
            update={
                "tables": (note, *semantic.exploration.tables[1:]),
            }
        ),
    )
    assert catalog_content_hash(updated) != catalog_content_hash(semantic)
    governance.save_draft("changed", updated)
    assert governance.current_catalog().exploration == semantic.exploration
    governance.publish_draft("changed", "new")
    assert (
        repo.load("new").exploration
        == from_document(to_document(updated, revision="new")).catalog.exploration
    )
    governance.rollback("old")
    assert governance.current_catalog().exploration == semantic.exploration
    invalid = replace(updated, exploration=updated.exploration.model_copy(update={"source_id": "wrong"}))
    governance.save_draft("bad", invalid)
    assert not governance.validate_draft("bad").ok
    assert governance.current_revision() == "old"


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM public.customer",
        "SELECT COUNT(*) FROM public.customer; SELECT 1",
        "WITH gone AS (DELETE FROM public.customer RETURNING *) SELECT * FROM gone",
        "SELECT pg_sleep(3) FROM public.customer",
        "SELECT * FROM public.customer FOR UPDATE",
        "SELECT * FROM other_schema.customer",
        "SELECT c.nonexistent FROM public.customer c",
        "SELECT * FROM public.customer c JOIN public.track t ON c.customer_id=t.track_id",
        "SELECT * FROM public.customer c, public.track t",
    ],
)
def test_exploration_blocks_queries(sql, semantic, physical):
    with pytest.raises(ExploreDenied):
        validate_candidate(sql, physical, semantic.exploration)


def test_sales_cannot_fan_out_invoice(semantic, physical):
    with pytest.raises(ExploreDenied) as denied:
        validate_candidate(
            "SELECT SUM(i.total) FROM public.invoice i JOIN public.invoice_line l"
            " ON i.invoice_id=l.invoice_id",
            physical,
            semantic.exploration,
            metric="sales_amount",
        )

    assert denied.value.reason == "METRIC_JOIN_FANOUT"
    assert (denied.value.scope_index, denied.value.join_index) == (1, 1)


def test_exploration_chat_boundary(tmp_path, pg_platform_engine, semantic, physical, keys, caplog):
    repo = SimpleNamespace(load=lambda revision: semantic)
    store = SimpleNamespace(load_tables=lambda source: physical, load_keys=lambda source: keys)
    governance = SimpleNamespace(repository=repo, physical=store, source_id=SOURCE)
    chat = ChatStore(pg_platform_engine, namespace="explore-test")
    chat.initialize()
    audit = AuditStore(pg_platform_engine, namespace="explore-test")
    audit.initialize()
    calls = []

    class Model:
        async def complete(self, messages, **kwargs):
            if json.loads(messages[-1].content)["question"] == "decline":
                return Completion('{"kind":"rejection","message":"unsupported"}')
            if "blocked" in messages[-1].content:
                return Completion('{"kind":"query","message":"read","sql":"DELETE FROM public.customer"}')
            if "track_sales_amount" in messages[-1].content.partition('"catalog"')[0]:
                return Completion(
                    '{"kind":"query","message":"曲目销售额","sql":"SELECT SUM(unit_price*quantity) FROM public.invoice_line"}'
                )
            return Completion(
                '{"kind":"query","message":"count","sql":"SELECT COUNT(*) FROM public.customer"}'
            )

    class Executor:
        def execute(self, sql):
            calls.append(sql)
            return QueryRows(("count",), ((59,),), False)

    app = FastAPI()
    client = TestClient(app)
    assert client.post("/api/explore", json={"question": "disabled"}).status_code == 404
    app.state.active_query = (None, "v1")
    register_exploration(
        app, governance, chat, LocalIdentityProvider(chinook_principals()), Model(), Executor(), audit
    )
    assert (
        client.post(
            "/api/explore", json={"question": "count"}, headers={"X-Principal": "chinook-us"}
        ).status_code
        == 403
    )
    blocked = client.post("/api/explore", json={"question": "blocked"}, headers=MANAGER).json()
    assert blocked["kind"] == "rejection"
    diagnostic = blocked["diagnostic"]
    assert (diagnostic["stage"], diagnostic["reason"]) == ("validation", "REQUIRES_SINGLE_READ_QUERY")
    assert f"run #{diagnostic['run_id']}" in caplog.text
    assert "DELETE FROM" not in caplog.text
    assert "blocked" not in caplog.text
    history = client.get(f"/api/explore/threads/{blocked['thread_id']}/messages", headers=MANAGER).json()
    assert history["messages"][-1]["diagnostic"] == diagnostic
    saved = chat.messages("explore/chinook-manager", blocked["thread_id"])[-1]
    events = [json.loads(item["detail"]) for item in audit.runs(saved.session_id)[0].events]
    assert [item["stage"] for item in events] == ["routing", "model", "model_output", "validation"]
    assert "DELETE FROM" not in str(events)
    declined = client.post("/api/explore", json={"question": "decline"}, headers=MANAGER).json()
    assert declined["diagnostic"]["stage"] == "model_output"
    assert declined["diagnostic"]["code"] == "MODEL_DECLINED"
    assert not calls
    result = client.post("/api/explore", json={"question": "count"}, headers=MANAGER).json()
    assert result["result"]["rows"] == [[59]]
    assert not chat.threads("chinook-manager")
    pending = client.post("/api/explore", json={"question": "销售额"}, headers=MANAGER).json()
    assert pending["kind"] == "clarification"
    answered = client.post(
        "/api/explore",
        json={
            "question": "曲目销售额",
            "thread_id": pending["thread_id"],
            "reply_to": pending["pending"]["id"],
        },
        headers=MANAGER,
    ).json()
    assert answered["kind"] == "answer"
    assert "unit_price" in calls[-1]
    pending = client.post("/api/explore", json={"question": "销售额"}, headers=MANAGER).json()
    app.state.active_query = (None, "v2")
    response = client.post(
        "/api/explore",
        json={
            "question": "曲目销售额",
            "thread_id": pending["thread_id"],
            "reply_to": pending["pending"]["id"],
        },
        headers=MANAGER,
    )
    assert response.status_code == 409
    assert len(calls) == 2


COMPLEX = """
WITH annual AS (
 SELECT c.country, i.invoice_date AS yr, SUM(l.unit_price*l.quantity) AS amount
 FROM public.invoice_line l
 JOIN public.invoice i ON l.invoice_id=i.invoice_id
 JOIN public.customer c ON i.customer_id=c.customer_id
 WHERE i.invoice_date BETWEEN 2010 AND 2013
 GROUP BY c.country, i.invoice_date
), winners AS (
 SELECT country, yr, amount, SUM(amount) OVER (PARTITION BY country) AS total,
 ROW_NUMBER() OVER (PARTITION BY country ORDER BY amount DESC, yr) AS rn
 FROM annual
), by_artist AS (
 SELECT c.country, i.invoice_date AS yr, a.artist_id, a.name AS artist_name, SUM(l.unit_price*l.quantity) AS amount
 FROM public.invoice_line l
 JOIN public.invoice i ON l.invoice_id=i.invoice_id
 JOIN public.customer c ON i.customer_id=c.customer_id
 JOIN public.track t ON l.track_id=t.track_id
 JOIN public.album b ON t.album_id=b.album_id
 JOIN public.artist a ON b.artist_id=a.artist_id
 WHERE i.invoice_date BETWEEN 2010 AND 2013
 GROUP BY c.country, i.invoice_date, a.artist_id, a.name
), artist_ranks AS (
 SELECT *, ROW_NUMBER() OVER (PARTITION BY country, yr ORDER BY amount DESC, artist_id) AS artist_rank
 FROM by_artist
), top_artists AS (
 SELECT * FROM artist_ranks WHERE artist_rank<=3
)
SELECT y.country, y.yr, y.amount AS annual_amount, w.yr AS peak_year, w.total, r.artist_id, r.artist_name, r.amount AS artist_amount
FROM annual y JOIN winners w ON y.country=w.country
LEFT JOIN top_artists r ON y.country=r.country AND y.yr=r.yr AND w.yr=r.yr
WHERE w.rn=1 AND w.total>50
ORDER BY w.total DESC, y.country, y.yr, r.artist_rank
"""


def test_complex_query_on_independent_synthetic_rows(semantic, physical):
    sql = validate_candidate(COMPLEX, physical, semantic.exploration, metric="track_sales_amount")
    # Portable subset of PostgreSQL used here with a synthetic year-valued date field.
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS public;
            CREATE TABLE public.customer(customer_id, country);
            CREATE TABLE public.invoice(invoice_id, invoice_date, customer_id);
            CREATE TABLE public.invoice_line(invoice_id, track_id, unit_price, quantity);
            CREATE TABLE public.track(track_id, album_id);
            CREATE TABLE public.album(album_id, artist_id);
            CREATE TABLE public.artist(artist_id, name);
            INSERT INTO public.customer VALUES (1,'A'),(2,'B'),(3,'C');
            INSERT INTO public.invoice VALUES (1,2010,1),(2,2011,1),(3,2010,2),(4,2011,2),(5,2010,3);
            INSERT INTO public.track VALUES (1,1),(2,2),(3,3),(4,4);
            INSERT INTO public.album VALUES (1,1),(2,2),(3,3),(4,4);
            INSERT INTO public.artist VALUES (1,'A1'),(2,'A2'),(3,'A3'),(4,'A4');
            INSERT INTO public.invoice_line VALUES
                (1,1,20,1),(1,2,20,1),(1,3,15,1),(1,4,5,1),(2,3,20,1),
                (3,4,5,1),(4,3,35,2),(5,2,50,1);
        """)
        result = db.execute(sql)
        columns = [desc[0] for desc in result.description]
        rows = result.fetchall()
        # The user's first SQL limited the final output to peak years even though
        # annual data had already been calculated. It is safe SQL, not a complete answer.
        incomplete_sql = COMPLEX.replace(
            "WHERE w.rn=1 AND w.total>50", "WHERE w.rn=1 AND w.total>50 AND y.yr=w.yr"
        )
        incomplete = db.execute(
            validate_candidate(incomplete_sql, physical, semantic.exploration, metric="track_sales_amount")
        ).fetchall()
        lines = db.execute("""
            SELECT c.country, i.invoice_date, a.artist_id, a.name, l.unit_price, l.quantity
            FROM public.invoice_line l JOIN public.invoice i USING (invoice_id)
            JOIN public.customer c USING (customer_id) JOIN public.track t USING (track_id)
            JOIN public.album b USING (album_id) JOIN public.artist a USING (artist_id)
        """).fetchall()
    expected = expected_from_lines(lines)
    assert expected == [
        ("A", 2010, 60, 2010, 80, 1, "A1", 20),
        ("A", 2010, 60, 2010, 80, 2, "A2", 20),
        ("A", 2010, 60, 2010, 80, 3, "A3", 15),
        ("A", 2011, 20, 2010, 80, None, None, None),
        ("B", 2010, 5, 2011, 75, None, None, None),
        ("B", 2011, 70, 2011, 75, 3, "A3", 70),
    ]
    assert compare_result(columns, rows, expected) == []
    alias_columns = ["cumulative_track_sales_amount" if name == "total" else name for name in columns]
    assert compare_result(alias_columns, rows, expected) == []
    assert (
        compare_result(["cumulative_track_sales_amount", *columns], [(0, *row) for row in rows], expected)
        == []
    )
    assert compare_result(columns, incomplete, expected) == ["missing_country_years:2"]
    assert compare_result(columns, rows, expected, truncated=True) == ["truncated"]
    running_totals = [(*row[:4], 60, *row[5:]) if row[0:2] == ("A", 2010) else row for row in rows]
    assert compare_result(columns, running_totals, expected) == [
        "period_total_mismatch",
        "country_total_order",
    ]
    omit_annual = {"yr", "annual_amount"}
    assert compare_result([name for name in columns if name not in omit_annual], [], expected) == [
        "missing_columns:year,annual"
    ]
    assert "artist_identity_amount_or_order_mismatch" in compare_result(
        columns, [rows[1], rows[0], *rows[2:]], expected
    )
    assert "annual_amount_mismatch" in compare_result(
        columns, [(*rows[0][:2], 0, *rows[0][3:]), *rows[1:]], expected
    )


def test_rank_filter_in_join_on_is_rejected(semantic, physical):
    invalid = COMPLEX.replace(
        "SELECT * FROM artist_ranks WHERE artist_rank<=3",
        "SELECT * FROM artist_ranks",
    ).replace("AND w.yr=r.yr", "AND w.yr=r.yr AND r.artist_rank<=3")

    with pytest.raises(ExploreDenied) as denied:
        validate_candidate(invalid, physical, semantic.exploration, metric="track_sales_amount")

    assert denied.value.reason == "JOIN_ON_NOT_EQUALITY_ONLY"


@pytest.mark.parametrize(
    ("invalid_on_predicate", "expected_reason"),
    [
        ("r.artist_rank<=3", "JOIN_ON_NOT_EQUALITY_ONLY"),
        ("r.artist_rank+0=3", "JOIN_OPERAND_NOT_COLUMN"),
    ],
)
@pytest.mark.parametrize("retry_with_valid_sql", [True, False])
def test_join_validation_gets_one_bounded_repair_attempt(
    invalid_on_predicate,
    expected_reason,
    retry_with_valid_sql,
    tmp_path,
    pg_platform_engine,
    semantic,
    physical,
    keys,
):
    repo = SimpleNamespace(load=lambda revision: semantic)
    store = SimpleNamespace(load_tables=lambda source: physical, load_keys=lambda source: keys)
    governance = SimpleNamespace(repository=repo, physical=store, source_id=SOURCE)
    chat = ChatStore(pg_platform_engine, namespace="explore-test")
    chat.initialize()
    audit = AuditStore(pg_platform_engine, namespace="explore-test")
    audit.initialize()
    invalid_sql = COMPLEX.replace(
        "SELECT * FROM artist_ranks WHERE artist_rank<=3",
        "SELECT * FROM artist_ranks",
    ).replace("AND w.yr=r.yr", f"AND w.yr=r.yr AND {invalid_on_predicate}")
    retry_sql = COMPLEX if retry_with_valid_sql else invalid_sql
    responses = [invalid_sql, retry_sql]
    model_turns = []
    executed = []

    class Model:
        async def complete(self, messages, **kwargs):
            model_turns.append(tuple(messages))
            sql = responses[len(model_turns) - 1]
            return Completion(json.dumps({"kind": "query", "message": "read", "sql": sql}))

    class Executor:
        def execute(self, sql):
            executed.append(sql)
            return QueryRows(("country",), (("USA",),), False)

    app = FastAPI()
    app.state.active_query = (None, "v1")
    register_exploration(
        app, governance, chat, LocalIdentityProvider(chinook_principals()), Model(), Executor(), audit
    )
    response = (
        TestClient(app).post("/api/explore", json={"question": "track_sales_amount"}, headers=MANAGER).json()
    )

    assert len(model_turns) == 2
    assert model_turns[1][-2].role == "assistant"
    assert model_turns[1][-1].role == "user"
    assert expected_reason in model_turns[1][-1].content
    messages = chat.messages("explore/chinook-manager", response["thread_id"])
    record = audit.runs(messages[-1].session_id)[0]
    events = [json.loads(item["detail"]) for item in record.events]
    validation = [item for item in events if item["stage"] == "validation"]
    assert [item["status"] for item in validation] == ["retry", "ok" if retry_with_valid_sql else "failed"]
    assert invalid_sql not in str(events)
    assert invalid_sql not in str(messages)

    if retry_with_valid_sql:
        assert response["kind"] == "answer"
        assert response["result"]["rows"] == [["USA"]]
        assert len(executed) == 1
        assert executed[0] != invalid_sql
    else:
        assert response["kind"] == "rejection"
        assert response["diagnostic"]["reason"] == expected_reason
        assert response["diagnostic"]["attempt"] == 2
        assert executed == []


def test_playlist_candidate(semantic, physical):
    sql = """SELECT DISTINCT p.name FROM public.playlist_track l
    JOIN public.playlist p ON l.playlist_id=p.playlist_id
    JOIN public.track t ON l.track_id=t.track_id
    JOIN public.album b ON t.album_id=b.album_id
    JOIN public.artist a ON b.artist_id=a.artist_id WHERE a.name='Example'"""
    assert validate_candidate(sql, physical, semantic.exploration)


@pytest.mark.db
def test_exploration_sql_executes_in_real_postgres(semantic, physical):
    dsn = os.environ.get("WENSHU_CHINOOK_DATABASE_URL", "").strip()
    if not dsn:
        pytest.skip("requires local Chinook PostgreSQL")
    sql = validate_candidate(
        "SELECT COUNT(*) AS customers FROM public.customer WHERE country = 'USA'",
        physical,
        semantic.exploration,
    )
    postgres = PostgresExecutor(dsn, isolated_search_path=True)
    assert postgres.execute(sql).rows == ((13,),)
    raw = COMPLEX.replace("i.invoice_date", "EXTRACT(YEAR FROM i.invoice_date)")
    result = postgres.execute(
        validate_candidate(raw, physical, semantic.exploration, metric="track_sales_amount")
    )
    assert result.columns == (
        "country",
        "yr",
        "annual_amount",
        "peak_year",
        "total",
        "artist_id",
        "artist_name",
        "artist_amount",
    )


def test_qualified_annotations_distinguish_same_named_tables(semantic, physical, keys):
    catalog = semantic.exploration
    clone = catalog.tables[0].model_copy(update={"schema_name": "archive"})
    archive = PhysicalTable("archive", clone.table, (PhysicalColumn("archived_on"),))
    notes = catalog.model_copy(update={"tables": (*catalog.tables, clone)})
    assert not list(
        notes.issues(
            metrics=semantic.metrics,
            dimensions=semantic.dimensions,
            tables=(*physical, archive),
            keys=keys,
            source_id=SOURCE,
        )
    )
    wrong_col = catalog.columns[0].model_copy(update={"schema_name": "archive"})
    invalid = notes.model_copy(update={"columns": (*notes.columns, wrong_col)})
    assert list(
        invalid.issues(
            metrics=semantic.metrics,
            dimensions=semantic.dimensions,
            tables=(*physical, archive),
            keys=keys,
            source_id=SOURCE,
        )
    )
