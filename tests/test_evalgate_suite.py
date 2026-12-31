"""The evalgate adapter, offline: real golden set, graph and runner; scripted model and tools."""

import json
from contextlib import asynccontextmanager

import httpx
from evalgate.runner import run
from evalgate.store import Store
from test_graph import FakeLLM, FakeRetriever, FakeTools, router

from rtc.evalgate_suite import ReformaSuite
from rtc.graph import Agent, RouterOut
from rtc.llm import CachedClient, GeminiClient, Message, ToolCall


def suite(ids, llm, tools=None):
    """The real suite restricted to `ids`, with everything outside the graph scripted."""
    s = ReformaSuite()
    s.golden = {i: s.golden[i] for i in ids}

    @asynccontextmanager
    async def agent(model_id):
        if isinstance(llm, Exception):
            raise llm
        yield Agent(llm, FakeRetriever([], []), tools or FakeTools())

    s.agent = agent
    return s


class Tools(FakeTools):
    async def call(self, name, args):
        r = await super().call(name, args)
        return r | {"dados": {"vCBS": "9.00", "vIBS": "1.00"}}


def test_amounts_must_come_from_the_tool_and_reach_the_answer(tmp_path):
    # q03: R$ 1.000 on 2026-06-15 -> CBS 9.00, IBS 1.00
    calls = [ToolCall(id="1", name="calcular_regime_geral", arguments={})]
    route = router("numerica", "2026-06-15", True, True)
    for text, ok in [("CBS de R$ 9,00 e IBS de R$ 1,00.", True), ("CBS de R$ 9,00.", False)]:
        synth = {"resposta": text, "citacoes": [], "desfecho": "resposta"}
        db = tmp_path / f"{ok}.sqlite"
        r = run(suite(["q03"], FakeLLM(route, synth, calls), Tools()), "mockllm/model", db=db)
        row = Store(db).results(r.run_id)["q03"]
        assert (row["correct"], row["error"]) == (int(ok), None), row["meta"]
        assert row["score"] == (1.0 if ok else 0.5) and row["latency_ms"] > 0
        assert json.loads(row["meta"])["ferramentas"] == ["calcular_regime_geral"]


def test_an_outage_is_an_error_not_a_wrong_answer(tmp_path):
    db = tmp_path / "runs.sqlite"
    r = run(suite(["q01"], httpx.ConnectError("calculator down")), "mockllm/model", db=db)
    assert (r.total, r.correct, r.errors) == (1, 0, 1)
    assert Store(db).results(r.run_id)["q01"]["correct"] is None


def test_every_golden_case_is_exposed():
    s = ReformaSuite()
    assert len({c.id for c in s.cases()}) == 62
    assert set(s.prompts()) == {"router", "tools", "synth", "judge"}


def test_gemini_client_sends_schema_and_tools_and_reads_tool_calls(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-value")
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        assert req.headers["authorization"] == "Bearer test-value"
        if "tools" in body:
            fn = {"name": "f", "arguments": '{"x": 1}'}
            msg = {"content": None, "tool_calls": [{"id": "1", "type": "function", "function": fn}]}
        else:
            msg = {"content": json.dumps(router("conceitual"))}
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    c = GeminiClient("gemini-x")
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    q = [Message(role="user", content="oi")]
    assert c.complete(q, schema=RouterOut).parsed["rota"] == "conceitual"
    assert c.complete(q, tools=FakeTools.specs).tool_calls[0].arguments == {"x": 1}
    assert [b["model"] for b in seen] == ["gemini-x"] * 2 and "response_format" in seen[0]


def test_asking_back_and_declining_are_critical():
    assert sum(c.critical for c in ReformaSuite().cases()) == 15


def test_a_second_attempt_bypasses_the_cache(monkeypatch):
    class Offline:
        provider, model = "databricks", "x"

        def __init__(self, model):
            pass

    monkeypatch.setattr("rtc.llm.DatabricksClient", Offline)
    s = ReformaSuite()
    assert isinstance(s.client("databricks/x"), CachedClient)
    s.fresh = True
    assert isinstance(s.client("databricks/x"), Offline)


def test_tools_are_resent_without_bounds_when_the_engine_rejects_them(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-value")
    sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req.content.decode())
        if "exclusiveMinimum" in sent[-1] or "minItems" in sent[-1]:
            return httpx.Response(400, json={"message": "Invalid JSON schema"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    c = GeminiClient("gemini-x")  # same request code as the Databricks client
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    items = {"type": "number", "exclusiveMinimum": 0}
    schema = {
        "type": "object",
        "properties": {"v": {"type": "array", "minItems": 1, "items": items}},
    }
    tools = [{"type": "function", "function": {"name": "f", "parameters": schema}}]
    assert c.complete([Message(role="user", content="oi")], tools=tools).text == "ok"
    assert len(sent) == 2 and '"number"' in sent[1]


def test_the_judge_reads_only_answers_about_the_law_with_their_articles():
    s = ReformaSuite()
    case = next(c for c in s.cases() if c.id == "q08")  # art. 169 starts in 2027
    detail = {"citation_ok": True, "values_ok": None, "cited": [], "resposta": "Ainda não."}
    item = s.judge_item(case, detail)
    assert item["answer"] == "Ainda não." and "23/11/2026" in item["question"]
    assert "art. 169 [produz efeitos a partir de 01/01/2027]" in item["reference"]
    assert s.judge_item(case, detail | {"values_ok": True}) is None  # amounts: already checked
    assert s.judge_item(case, detail | {"citation_ok": None}) is None
