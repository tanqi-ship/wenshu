from scripts.demo_full import run


async def test_full_demo_covers_governance_chat_routes_audit_and_mcp(pg_platform_url):
    result = await run(database_url=pg_platform_url)

    assert result["mode"] == "replay"
    assert result["catalog"]["initial_revision"] == "bank-mini-v1"
    assert result["catalog"]["published_revision"] == "bank-mini-v2"
    assert result["catalog"]["validation"] == {"ok": True, "issue_count": 0}
    assert result["catalog"]["changed_fields"] == [
        {"namespace": "metrics", "key": "loan_balance", "kind": "changed", "fields": ["formula"]}
    ]

    compiler, agent, updated = result["queries"]
    assert compiler["result"]["rows"] == [[20210000.0]]
    assert agent["status"] == "awaiting_question"
    assert agent["result"] is None
    assert "分组维度" in agent["message"] and "完整问题" in agent["message"]
    assert updated["result"]["rows"] == [[40420000.0]]
    assert result["chat"]["thread_id"]
    assert result["chat"]["message_kinds"] == [
        "question",
        "answer",
        "question",
        "clarification",
        "question",
        "answer",
    ]
    assert len({query["session_id"] for query in result["queries"]}) == 3

    audit = [query["audit"] for query in result["queries"]]
    assert [entry["route"] for entry in audit] == ["compiler", "agent", "compiler"]
    assert [entry["catalog_revision"] for entry in audit] == ["bank-mini-v1", "bank-mini-v1", "bank-mini-v2"]
    assert [entry["row_count"] for entry in audit] == [1, 0, 1]
    assert [entry["status"] for entry in audit] == ["answered", "clarified", "answered"]
    assert [step["tool"] for step in agent["audit"]["steps"]] == [
        "lookup_semantics",
        "check_intent",
        "execute_intent",
    ]

    assert result["mcp"]["catalog_revision"] == "bank-mini-v2"
    assert result["mcp"]["result"] == updated["result"]
