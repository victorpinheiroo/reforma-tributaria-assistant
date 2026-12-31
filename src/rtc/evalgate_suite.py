"""The golden set as an evalgate suite (https://github.com/victorpinheiroo/evalgate-br).

    uv run evalgate run --suite rtc.evalgate_suite:ReformaSuite \
        --model databricks/databricks-qwen35-122b-a10b        (calculator on :8080)

Each question goes through the whole agent: retrieval, the official calculator over MCP and the
verifier. evalgate owns models, records and statistics. It is a dev dependency: nothing the app
runs imports this module.
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from datetime import date
from functools import cache

import httpx
from evalgate.suite import Case, Verdict, fingerprint

from rtc.calculadora import DEFAULT_URL
from rtc.graph import PROMPTS, Agent, Answer, Toolbox, load_prompt
from rtc.llm import LLMClient, make_client
from rtc.qa_eval import GOLDEN, check
from rtc.retrieve import Retriever

PROVISIONS = GOLDEN.parents[1] / "corpus" / "processed" / "provisions.jsonl"
CHECKS = ("outcome_ok", "citation_ok", "values_ok")


@cache
def articles(today: date) -> dict[str, str]:
    """Full text of every article; provisions not in effect yet on `today` say when they start."""
    out: dict[str, list[str]] = {}
    for line in PROVISIONS.read_text(encoding="utf-8").splitlines():
        p = json.loads(line)
        if p["revogado"]:
            continue
        place = p["citacao"].partition(", art. ")[2]
        start = date.fromisoformat(p["vigencia_inicio"]) if p["vigencia_inicio"] else today
        when = f" [produz efeitos a partir de {start:%d/%m/%Y}]" if start > today else ""
        out.setdefault(f"{p['lei']}, art. {p['artigo']}", []).append(
            f"art. {place}{when}: {p['texto']}"
        )
    return {art: f"{art.partition(',')[0]}\n" + "\n".join(t) for art, t in out.items()}


class SharedRetriever:
    """One index for every case: loaded on first use, one search at a time (CPU models)."""

    def __init__(self):
        self._lock, self._inner = threading.Lock(), None

    def search(self, *args, **kw):
        with self._lock:
            if self._inner is None:
                self._inner = Retriever.load("dispositivo")
            return self._inner.search(*args, **kw)


class Metered:
    """Sums model time over one case, as first measured (cached responses keep their latency)."""

    def __init__(self, inner):
        self.inner, self.provider, self.model = inner, inner.provider, inner.model
        self.ms: list[int] = []

    def complete(self, *args, **kw):
        r = self.inner.complete(*args, **kw)
        self.ms.append(r.latency_ms)
        return r


class ReformaSuite:
    name = "reforma-tributaria"
    scoring = "1"  # bump when `score` changes; the golden set's content is hashed

    def __init__(self):
        self.version = f"{self.scoring}-{fingerprint(GOLDEN)}"
        lines = GOLDEN.read_text(encoding="utf-8").splitlines()
        self.golden = {c["id"]: c for c in map(json.loads, filter(None, lines))}
        self.retriever = SharedRetriever()
        self.fresh = False  # evalgate sets it to skip the cache
        self._clients: dict[tuple[str, bool], LLMClient] = {}

    def prompts(self) -> dict[str, str]:
        return {
            n: f"{load_prompt(n).version}-{fingerprint(PROMPTS / f'{n}.yml')}"
            for n in ("router", "tools", "synth", "judge")
        }

    def cases(self) -> list[Case]:
        return [
            Case(
                id=c["id"],
                input=c["pergunta"],
                target={k: c.get(k) for k in ("desfecho", "artigos", "valores")},
                meta={"rota": c["rota"]},
                # Asking back, declining, "not in effect yet", "no official number": few cases
                # each, so the gate checks them one by one.
                critical=c["desfecho"] != "resposta",
            )
            for c in self.golden.values()
        ]

    def client(self, model_id: str) -> LLMClient:
        """One client per model: signing in to Databricks takes seconds."""
        key = (model_id, self.fresh)
        if key not in self._clients:
            provider, _, model = model_id.partition("/")
            name = model if provider == "databricks" else f"{provider}:{model}"
            self._clients[key] = make_client(name, cache=not self.fresh)
        return self._clients[key]

    @asynccontextmanager
    async def agent(self, model_id: str):
        """A tool session per case (cases run in parallel); the index and client are shared."""
        async with httpx.AsyncClient(timeout=10) as http:
            # Without this, a calculator that is down would look like a model that fails.
            (await http.get(f"{DEFAULT_URL}/dados-abertos/versao")).raise_for_status()
        llm = await asyncio.to_thread(self.client, model_id)
        async with Toolbox.open() as tools:
            yield Agent(llm, self.retriever, tools)

    async def solve(self, case: Case, model_id: str) -> dict:
        c = self.golden[case.id]
        async with self.agent(model_id) as agent:
            agent.llm = meter = Metered(agent.llm)
            a = await agent.ask(c["pergunta"], date.fromisoformat(c["hoje"]))
        return {"answer": a.model_dump(mode="json"), "llm_ms": sum(meter.ms)}

    def score(self, case: Case, output: dict) -> Verdict:
        a = Answer.model_validate(output["answer"])
        r = check(self.golden[case.id], a)
        applied = [r[k] for k in CHECKS if r[k] is not None]
        return Verdict(
            correct=r["passed"],
            score=sum(applied) / len(applied),
            answer=a.desfecho,
            detail={
                **r,
                "expected": case.target,
                "resposta": a.resposta,
                "ferramentas": [x["ferramenta"] for x in a.calculos],
            },
            latency_ms=output["llm_ms"] or None,
        )

    def judge_item(self, case: Case, detail: dict) -> dict | None:
        """For evalgate's judge: answers about the law that passed because they cite an expected
        article. Nothing else reads what they say. Amounts are already checked.
        """
        if not detail.get("citation_ok") or detail.get("values_ok") is not None:
            return None
        c = self.golden[case.id]
        today = date.fromisoformat(c["hoje"])
        texts = articles(today)
        cited = [a for a in c["artigos"] + detail["cited"] if a in texts]
        return {
            "question": f"{c['pergunta']} (pergunta feita em {today:%d/%m/%Y})",
            "reference": "\n\n".join(texts[a] for a in dict.fromkeys(cited)),
            "answer": detail["resposta"],
        }
