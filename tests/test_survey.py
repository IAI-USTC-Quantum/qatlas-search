from qatlas_search.survey import Rules, SurveyRequest, survey_search
from qatlas_search.models import Paper
from qatlas_search.config import Settings
from qatlas_search.backends.base import RequestSlots
from qatlas_search.engine import MultiOutcome
import pytest


def test_rules_require_reported_metadata():
    rules = Rules(authors=["Jinpeng Liu"], year_from=2025, sort="newest")
    assert rules.matches(Paper(title="x", authors=["Jin-Peng Liu"], year=2026))
    assert not rules.matches(Paper(title="x", authors=["J. Liu"], year=2026))
    assert not rules.matches(Paper(title="x", authors=["Jin-Peng Liu"]))
    with pytest.raises(ValueError):
        Rules(year_from=2026, year_to=2025)


def test_query_set_dynamic_scoring_and_explicit_coverage(monkeypatch):
    from qatlas_search import survey

    monkeypatch.setattr(survey, "select_backends", lambda *a, **k: [])
    monkeypatch.setattr(
        survey,
        "run_multi",
        lambda *a: MultiOutcome(
            results={
                "s2": [
                    Paper(
                        title="quantum old", year=2020, citations=1000, doi="10.1/old"
                    ),
                    Paper(title="quantum new", year=2026, citations=2, doi="10.1/new"),
                ]
            }
        ),
    )
    result = survey_search(
        SurveyRequest(
            goal="quantum",
            queries=["quantum", "quantum algorithms"],
            rules=Rules(year_from=2025, sort="citations"),
        ),
        Settings(),
    )
    assert [p["title"] for p in result["hits"]] == ["quantum new"]
    assert result["coverage"]["exhaustive"] is False
    assert len(result["queries"]) == 2
    assert "api_keys" not in result["plan"]


def test_rate_limit_shared_by_key_and_distinguishes_keys():
    time = [0.0]
    waits = []

    def sleep(n):
        waits.append(n)
        time[0] += n

    slots = RequestSlots(clock=lambda: time[0], sleep=sleep)
    slots.wait("one")
    slots.wait("one")
    slots.wait("two")
    slots.wait("one")
    assert waits == [1.0, 1.0]


def test_agentic_plan_keeps_hard_rules_and_reports_tokens(monkeypatch):
    from types import SimpleNamespace
    from qatlas_search import survey
    import json

    response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "queries": ["quantum differential equations"],
                            "rules": {"authors": ["Wrong Person"]},
                            "weights": {
                                "weight_lexical": -100,
                                "weight_citation": 99,
                                "weight_recency": 1,
                            },
                        }
                    )
                }
            }
        ],
        "usage": {"total_tokens": 17},
    }
    monkeypatch.setattr(
        survey.requests,
        "post",
        lambda *a, **k: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: response
        ),
    )
    settings = Settings(
        agent_enabled=True,
        agent_base_url="https://model.invalid/v1",
        agent_api_key="fixture",
        agent_model="fixture",
    )
    plan = survey.make_plan(
        SurveyRequest(goal="quantum", agentic=True, rules=Rules(authors=["Dong An"])),
        settings,
    )
    assert plan["queries"] == [
        "quantum",
        "Dong An quantum",
        "quantum differential equations",
    ]
    assert plan["rules"]["authors"] == ["Dong An"]
    assert (
        plan["weights"]["weight_lexical"] == 0.3
        and plan["weights"]["weight_citation"] == 2
    )
    assert plan["llm_tokens"] == 17


def test_semantic_scholar_retries_use_the_same_rate_gate(monkeypatch):
    from types import SimpleNamespace
    from qatlas_search.backends import base

    calls = []
    monkeypatch.setattr(
        base, "_S2_SLOTS", SimpleNamespace(wait=lambda key, timeout: calls.append((key, timeout)))
    )
    monkeypatch.setattr(base.time, "sleep", lambda n: None)
    responses = [
        SimpleNamespace(status_code=429, headers={"Retry-After": "1"}),
        SimpleNamespace(status_code=200, headers={}, raise_for_status=lambda: None),
    ]
    monkeypatch.setattr(base.requests, "request", lambda *a, **k: responses.pop(0))
    base.request_with_retry(
        "GET",
        "https://api.semanticscholar.org/graph/v1/paper/search",
        settings=Settings(),
        headers={"x-api-key": "fixture"},
    )
    assert calls == [("fixture", 20.0), ("fixture", 20.0)]
