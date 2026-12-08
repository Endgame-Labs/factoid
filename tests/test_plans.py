"""`claude-code/...` models run Claude Code's `claude -p` on a plan, and `local/...` embeds on this machine."""

import pytest

from factoid import Model, plans
from factoid.judge import Choice, Noul
from factoid.models import CallLog, ModelClient, ModelError, check_models


def _judging(monkeypatch, reply):
    seen = []

    def judge(model, state, questions, effort=None):
        seen.append({"model": model, "state": state, "questions": questions, "effort": effort})
        return {"structured_output": {"answers": reply(questions)}, "total_cost_usd": 0.002,
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 0,
                          "output_tokens": 20}}

    monkeypatch.setattr(plans, "judge", judge)
    monkeypatch.setattr(plans, "installed", lambda: True)
    return seen


def test_a_plan_model_states_its_probabilities(monkeypatch):
    seen = _judging(monkeypatch, lambda qs: [{"id": "q1", "probabilities": [3, 1]},
                                             {"id": "q2", "probabilities": [0.2, 0.8]}])
    client = ModelClient({"choose": Model("claude-code/claude-haiku-5-5", effort="low")}, CallLog(None))
    got = client.ask({"text": "The cap is $1M."}, {
        "number": Noul("Does the text state a number?"),
        "currency": Choice("Which currency?", {"eur": "euros", "usd": "US dollars"})})
    assert got["number"] == pytest.approx(0.75)  # scaled to sum to 1
    assert got["currency"] == pytest.approx({"eur": 0.2, "usd": 0.8})
    asked = seen[0]
    assert asked["model"] == "claude-haiku-5-5" and asked["effort"] == "low"
    assert [q["options"] for q in asked["questions"]] == [["yes", "no"], ["eur: euros", "usd: US dollars"]]
    row = client.meter.rows["choose"]
    assert row["cost"] == 0.0 and row["full_cost"] == pytest.approx(0.002)  # the plan pays; list price is shown
    assert row["input_tokens"] == 100 and row["output_tokens"] == 20


def test_a_judge_reply_missing_an_answer_is_asked_again(monkeypatch):
    replies = iter([[{"id": "q1", "probabilities": [1, 0]}],  # q2 left out
                    [{"id": "q1", "probabilities": [1, 0]}, {"id": "q2", "probabilities": [0, 1]}]])
    seen = _judging(monkeypatch, lambda qs: next(replies))
    client = ModelClient({"choose": Model("claude-code/claude-haiku-5-5")}, CallLog(None))
    got = client.ask("text", {"a": Noul("A?"), "b": Noul("B?")})
    assert (got["a"], got["b"]) == (1.0, 0.0) and len(seen) == 2


def test_a_call_never_carries_a_key_or_a_base_url(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-for-a-plan")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "a-token")
    monkeypatch.setenv("CLAUDECODE", "1")
    program = tmp_path / "claude"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    env = plans.environment(str(program))
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE"} & set(env)
    assert env["PATH"].split(":")[0] == str(tmp_path) and env["HOME"]


def test_a_sign_in_by_api_key_is_refused(monkeypatch, tmp_path):
    program = tmp_path / "claude"
    program.write_text('#!/bin/sh\necho \'{"loggedIn": true, "authMethod": "api_key"}\'\n')
    program.chmod(0o755)
    with pytest.raises(plans.PlanError, match="API key"):
        plans.signed_in(str(program))


def test_generation_on_a_plan_drops_a_code_fence(monkeypatch):
    calls = []

    def ask(model, system, prompt, schema=None, effort=None):
        calls.append((system, prompt))
        return {"result": '```json\n{"facts": []}\n```', "usage": {"input_tokens": 5, "output_tokens": 7}}

    monkeypatch.setattr(plans, "ask", ask)
    monkeypatch.setattr(plans, "installed", lambda: True)
    client = ModelClient({"generate": Model("claude-code/claude-sonnet-5-5")}, CallLog(None))
    assert client.generate("Extract.", json_mode=True, system="You extract.") == '{"facts": []}'
    assert calls[0][0] == "You extract." and "JSON object only" in calls[0][1]


def test_local_embeddings_need_no_key(monkeypatch):
    from factoid import local

    monkeypatch.setattr(local, "installed", lambda: True)
    monkeypatch.setattr(local, "embed", lambda name, texts: [[float(len(t)), 1.0] for t in texts])
    client = ModelClient({"embed": Model("local/BAAI/bge-small-en-v1.5")}, CallLog(None))
    assert client.embed(["ab", "abcd"]) == [[2.0, 1.0], [4.0, 1.0]]
    assert client.meter.rows["embed"]["cost"] == 0.0


def test_plan_and_local_providers_serve_their_workloads():
    assert check_models({"choose": Model("claude-code/claude-haiku-5-5"),
                         "generate": Model("claude-code/claude-sonnet-5-5"),
                         "embed": Model("local/BAAI/bge-small-en-v1.5")}) == []
    assert check_models({"embed": Model("claude-code/claude-haiku-5-5")})  # Claude has no embedding model
    with pytest.raises(ModelError, match="unknown provider"):
        Model("anthropic/claude-haiku-5-5").provider  # noqa: B018
