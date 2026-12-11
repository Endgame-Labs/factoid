"""Tests for deterministic bug fixes: #64, #45, #46, #55, and #54."""

from __future__ import annotations

import json
import re

import pytest

from factoid import Entity, Fact, ProseDocument
from factoid.dates import DateError, parse_datetime, parse_query_datetime
from factoid.document import split_sentences

# -- #64: older document never supersedes, ends, or corrects a newer one ------------------------------------


@pytest.mark.parametrize("relation", ["supersedes", "ends", "corrects"])
def test_older_fact_cannot_retire_newer_fact(make_app, fake, relation):
    app = make_app(documents=[], entities=[], facts=[])
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "TURN recommends reducing SCE's STIP forecast by $46.958 million.",
        "passages": [1],
        "mentions": [{"name": "TURN", "role": "subject"}, {"name": "SCE", "role": "about"}],
    }]})
    r1 = app.ingest_text("TURN recommends $46.958M.", uri="errata-2",
                         metadata={"source_datetime": "2024-04-30T00:00:00Z"})
    newer_id = r1.facts[0].id

    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "TURN recommends reducing SCE's STIP forecast by $50.096 million.",
        "passages": [1],
        "mentions": [{"name": "TURN", "role": "subject"}, {"name": "SCE", "role": "about"}],
    }]})
    base_choice = fake._default_choice

    def older_answers(q, state, name):
        if re.fullmatch(r"F\d+", name):
            opts = [k for k, _ in q.options]
            return {k: (0.9 if k == relation else 0.02) for k in opts}
        return base_choice(q, state, name)

    fake.choice = older_answers
    app.ingest_text("TURN recommends $50.096M.", uri="errata-1",
                    metadata={"source_datetime": "2024-04-10T00:00:00Z"})

    newer = app.load_fact(newer_id)
    assert newer is not None
    assert newer.status == "current"
    assert newer.valid_until is None


# -- #45: bare YYYY-MM-DD accepted as end of day UTC in queries, strict on source_datetime ------------------


def test_bare_date_end_of_day_for_queries_and_strict_for_documents(make_app, fake):
    dt = parse_query_datetime("2026-10-30")
    assert dt.isoformat() == "2026-10-30T23:59:59+00:00"
    with pytest.raises(DateError):
        parse_datetime("2026-10-30")

    app = make_app(documents=[], entities=[], facts=[])
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Exa priced Monitors at $15 per 1,000 requests.",
        "passages": [1],
        "mentions": [{"name": "Exa", "role": "subject"}],
    }]})
    app.ingest_text("Exa Monitors costs $15 per 1,000 requests.", uri="pricing",
                    metadata={"source_datetime": "2026-10-30T15:00:00Z"})

    # Same-day fact at 15:00Z is valid when querying with bare date 2026-10-30 (end of day UTC).
    hits = app.search_facts("Exa Monitors price", as_of="2026-10-30")
    assert len(hits) == 1
    assert hits[0].validity > 0.5

    # Day before (2026-10-29T23:59:59Z) is before valid_from (2026-10-30T15:00:00Z).
    earlier = app.search_facts("Exa Monitors price", as_of="2026-10-29")
    assert len(earlier) == 1
    assert earlier[0].validity == 0.0
    assert hits[0].fact.valid_at("2026-10-30") > 0.5
    assert hits[0].fact.valid_at("2026-10-29") == 0.0


# -- #46: plain-text dot-leader tables are not split mid-row ------------------------------------------------


def test_split_sentences_preserves_dot_leader_table_rows():
    table = (
        "                                              1997      1996       1997      1996\n"
        "    Underwriting -- Other Reinsurance. . . .  (155.2)   (174.8)    (100.1)   (112.4)\n"
        "    Underwriting -- GEICO. . . . . . . . . .   280.7     171.4      181.1     110.2\n"
        "    Underwriting -- Other Primary. . . . . .    52.9      58.5       34.1      37.6\n"
        "    Interest Expense........................   (56.6)    (44.0)     (36.8)    (28.6)"
    )
    spans = split_sentences(table)
    pieces = [table[s:e] for s, e in spans]
    assert len(pieces) == 1
    assert "Underwriting -- GEICO. . . . . . . . . .   280.7" in pieces[0]
    assert "Interest Expense........................   (56.6)" in pieces[0]


def test_prose_document_sentence_passages_keeps_table_intact():
    class Letter(ProseDocument):
        sentence_passages = True

    text = (
        "Operating results were strong in 1997. Insurance underwriting improved across the board.\n\n"
        "    Underwriting -- Other Reinsurance. . . .  (155.2)   (174.8)\n"
        "    Underwriting -- GEICO. . . . . . . . . .   280.7     171.4"
    )
    passages = Letter(text).segment()
    assert len(passages) == 3
    assert "GEICO. . . . . . . . . . 280.7" in passages[2].text


# -- #55: candidates over max_length go to repair(split=True) instead of silent drop at validate ------------


def test_over_max_length_candidate_goes_to_repair_split(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    long_candidate = (
        "As of December 31, 2025, Carvana Co. held Class A Non-Convertible Preferred Units of Carvana Group "
        "consisting of " + ", ".join(f"{i * 10} thousand units for the 20{25 + i} Senior Notes" for i in range(1, 14))
        + "."
    )
    assert len(long_candidate) > Fact.max_length
    assert len(long_candidate) < Fact.hard_max_length

    repaired_calls = []

    def generate(prompt: str) -> str:
        if "failed these checks" in prompt:
            repaired_calls.append(prompt)
            return json.dumps({"facts": [
                "As of December 31, 2025, Carvana Co. held 10 thousand units for the 2026 Senior Notes.",
                "As of December 31, 2025, Carvana Co. held 20 thousand units for the 2027 Senior Notes.",
            ]})
        return json.dumps({"facts": [{
            "text": long_candidate,
            "passages": [1],
            "mentions": [{"name": "Carvana Co.", "role": "subject"}],
        }]})

    fake.generator = generate
    result = app.ingest_text(long_candidate, uri="proxy")
    assert len(repaired_calls) == 1
    assert "Split it into one sentence per claim" in repaired_calls[0]
    assert len(result.facts) == 2
    assert result.rejected == []


def test_runaway_over_hard_max_length_still_rejected_at_validate(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    huge = "A " * (Fact.hard_max_length // 2 + 50)
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": huge,
        "passages": [1],
        "mentions": [{"name": "Acme", "role": "subject"}],
    }]})
    result = app.ingest_text("Acme reported results.", uri="huge")
    assert result.facts == []
    assert len(result.rejected) == 1
    assert result.rejected[0].reasons == ["validate: too long for one fact"]


# -- #54: failed split parts get one retry and any still-failing part is logged in rejected -----------------


def test_failed_split_part_is_retried_and_recovered(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    compound = (
        "In 2025, Carvana made TRA payments of $17 million, of which $13 million was paid to related parties."
    )
    part1 = "In 2025, Carvana made TRA payments of $17 million."
    part2_bad = "Of those TRA payments, $13 million was paid to related parties."
    part2_fixed = "In 2025, Carvana paid $13 million of its TRA payments to related parties."

    def generate(prompt: str) -> str:
        if "failed these checks" in prompt:
            if part2_bad in prompt:
                return json.dumps({"facts": [part2_fixed]})
            return json.dumps({"facts": [part1, part2_bad]})
        return json.dumps({"facts": [{
            "text": compound,
            "passages": [1],
            "mentions": [{"name": "Carvana", "role": "subject"}],
        }]})

    def noul(q, state):
        text = state.get("fact", "") if isinstance(state, dict) else ""
        if text == compound and "one claim" in q.instructions:
            return 0.05
        if text == part2_bad and "understand the fact on its own" in q.instructions:
            return 0.02
        return 0.95

    fake.generator = generate
    fake.noul = noul
    result = app.ingest_text(compound, uri="tra")
    stored = {f.text for f in result.facts}
    assert stored == {part1, part2_fixed}
    assert result.rejected == []


def test_unrecoverable_split_part_is_recorded_in_rejected(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    compound = "In 2025, Carvana made TRA payments of $17 million, of which $13 million went to related parties."
    part1 = "In 2025, Carvana made TRA payments of $17 million."
    part2_bad = "Of those TRA payments, $13 million went to related parties."

    def generate(prompt: str) -> str:
        if "failed these checks" in prompt:
            return json.dumps({"facts": [part1, part2_bad]})
        return json.dumps({"facts": [{
            "text": compound,
            "passages": [1],
            "mentions": [{"name": "Carvana", "role": "subject"}],
        }]})

    def noul(q, state):
        text = state.get("fact", "") if isinstance(state, dict) else ""
        if text == compound and "one claim" in q.instructions:
            return 0.05
        if text == part2_bad and "understand the fact on its own" in q.instructions:
            return 0.02
        return 0.95

    fake.generator = generate
    fake.noul = noul
    result = app.ingest_text(compound, uri="tra-fail")
    assert [f.text for f in result.facts] == [part1]
    assert len(result.rejected) == 1
    assert result.rejected[0].text == part2_bad
    assert result.rejected[0].reasons == ["decision_floors.self_contained"]


# -- #39: extra HTTP headers on Model and <PROVIDER>_HEADERS ------------------------------------------------


def test_model_and_provider_extra_headers(monkeypatch):
    import httpx

    from factoid import CallLog, Model
    from factoid.models import Meter, ModelClient, ModelError

    monkeypatch.setenv("FIREWORKS_BASE_URL", "https://gateway.example/inference/v1")
    monkeypatch.setenv("FIREWORKS_HEADERS", json.dumps({
        "X-Endgame-Context": '{"service":"factoid","target":"https://api.fireworks.ai"}',
        "X-Trace": "from-env",
    }))
    monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)

    counter = {"n": 0}

    def dynamic_headers():
        counter["n"] += 1
        return {"X-Trace": f"req-{counter['n']}", "X-Extra": "from-model"}

    model = Model("fireworks/glm-5p3-flash", headers=dynamic_headers, temperature=0.2)
    assert "X-Extra" not in repr(model)
    assert "headers" not in model.params
    assert model.params == {"temperature": 0.2}

    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        })

    client = ModelClient({"generate": model}, CallLog(None), Meter(), replay=False)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert client.generate("hello") == "ok"
    assert client.generate("hello") == "ok"
    assert len(seen_headers) == 2
    assert seen_headers[0]["x-endgame-context"] == '{"service":"factoid","target":"https://api.fireworks.ai"}'
    assert seen_headers[0]["x-extra"] == "from-model"
    assert seen_headers[0]["x-trace"] == "req-1"
    assert seen_headers[1]["x-trace"] == "req-2"

    monkeypatch.setenv("FIREWORKS_HEADERS", "not-json")
    with pytest.raises(ModelError, match="FIREWORKS_HEADERS"):
        model.headers()


# -- #66: binary float32 packing and extensible CallLog -----------------------------------------------------


def test_call_log_packs_embeddings_as_float32_and_replays(tmp_path):
    import sqlite3

    from factoid import CallLog

    path = tmp_path / "calls.db"
    log = CallLog(path)
    vec = [0.125, -2.5, 3.0, 0.0] * 256  # 1024 dims
    resp = {"data": [{"index": 0, "object": "embedding", "embedding": vec}], "model": "test", "object": "list"}
    log.put("k1", "embed", "fireworks/qwen3-embedding-8b", {"input": ["hi"]}, resp, 5, 0, 0.1, step="embed")

    db = sqlite3.connect(path)
    row = db.execute("select response, response_blob from calls where key = 'k1'").fetchone()
    db.close()
    assert len(row[0]) < 300
    assert len(row[1]) == len(vec) * 4

    got = log.get("k1")
    assert got is not None
    assert len(got["data"][0]["embedding"]) == len(vec)
    assert got["data"][0]["embedding"][:4] == pytest.approx(vec[:4], rel=1e-6)


def test_call_log_per_workload_dict_and_subclass(tmp_path):
    from factoid import CallLog, Factoid, Settings

    class DictSettings(Settings):
        call_log = {"embed": "metadata"}

    app1 = Factoid(DictSettings, in_memory=True, documents=[], entities=[], facts=[])
    app1.calls.put("e1", "embed", "m", {"input": ["a"]}, {"data": [{"embedding": [1.0, 2.0]}]}, 3, 0, 0.1)
    app1.calls.put("g1", "generate", "m", {"p": "hi"}, {"choices": []}, 3, 1, 0.1)
    assert app1.calls.get("e1") is None  # metadata only: no body stored
    assert app1.calls.get("g1") == {"choices": []}

    class CustomLog(CallLog):
        def mode_for(self, workload: str, model: str, step: str | None = None) -> str:
            return "none" if workload == "embed" else "full"

    class SubclassSettings(Settings):
        call_log = CustomLog

    app2 = Factoid(SubclassSettings, in_memory=True, documents=[], entities=[], facts=[])
    assert isinstance(app2.calls, CustomLog)
    app2.calls.put("e1", "embed", "m", {"input": ["a"]}, {"data": []}, 3, 0, 0.1)
    app2.calls.put("c1", "choose", "m", {"q": 1}, {"answers": {}}, 3, 1, 0.1)
    assert app2.calls.recent(limit=10) and len(app2.calls.recent(limit=10)) == 1
    assert app2.calls.get("c1") == {"answers": {}}


# -- #50: duplicate confirmations record fact.confirmed events and IngestResult.confirmed -------------------


def test_duplicate_records_confirmed_event_and_ingest_result(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Vega's liability cap is $1 million.",
        "passages": [1],
        "mentions": [{"name": "Vega", "role": "subject"}],
    }]})
    first = app.ingest_text("Vega's liability cap is $1 million.", uri="doc1",
                            metadata={"source_datetime": "2026-01-01T00:00:00Z"})
    stored_id = first.facts[0].id

    base_choice = fake._default_choice

    def dup_choice(q, state, name):
        if re.fullmatch(r"F\d+", name):
            opts = [k for k, _ in q.options]
            return {k: (0.93 if k == "duplicate" else 0.014) for k in opts}
        return base_choice(q, state, name)

    fake.choice = dup_choice
    second = app.ingest_text("Vega's liability cap is $1 million.", uri="doc2",
                             metadata={"source_datetime": "2026-02-01T00:00:00Z"})
    assert second.facts == []
    assert second.duplicates == 1
    assert len(second.confirmed) == 1
    assert second.confirmed[0].fact_id == stored_id
    assert second.confirmed[0].text == "Vega's liability cap is $1 million."
    events = [e for e in app.store.events_for(stored_id) if e["type"] == "fact.confirmed"]
    assert len(events) == 1
    payload = json.loads(events[0]["data"])
    assert payload["document_id"] == second.document.id
    assert payload["text"] == "Vega's liability cap is $1 million."


# -- #44: selectable extract_prior_states option ------------------------------------------------------------


def test_extract_prior_states_option_adds_prompt_instruction(make_app, fake):
    class PricingNote(ProseDocument):
        extract_prior_states = True

    app = make_app(documents=[PricingNote], entities=[], facts=[])
    app.ingest_text("Exa cut the price of Monitors from $15 to $2 per 1,000 requests.",
                    document_type=PricingNote, uri="exa-cut",
                    metadata={"source_datetime": "2026-11-04T00:00:00Z"})
    assert any("separate fact stating the earlier value or state" in p for p in fake.prompts)

    fake.prompts.clear()
    app.ingest_text("Exa cut the price of Monitors from $15 to $2 per 1,000 requests.",
                    document_type=ProseDocument, uri="exa-cut-default",
                    metadata={"source_datetime": "2026-11-04T00:00:00Z"})
    assert not any("separate fact stating the earlier value or state" in p for p in fake.prompts)


# -- #50 / #51: duplicate_check stops richer facts or distinct amounts from collapsing ----------------------


def test_duplicate_check_keeps_fact_with_new_numbers_when_not_covered(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Carvana's 10-K lists Exhibit 10.30, the Sixth Amendment dated January 3, 2025.",
        "passages": [1],
        "mentions": [{"name": "Carvana", "role": "subject"}],
    }]})
    app.ingest_text("10-K exhibit list.", uri="10k", metadata={"source_datetime": "2026-02-18T00:00:00Z"})

    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": ("The Sixth Amendment reestablished a $4.0 billion commitment between "
                 "January 3, 2025 and January 2, 2026."),
        "passages": [1],
        "mentions": [{"name": "Carvana", "role": "subject"}],
    }]})
    base_choice = fake._default_choice

    def dup_choice(q, state, name):
        if re.fullmatch(r"F\d+", name):
            opts = [k for k, _ in q.options]
            return {k: (0.95 if k == "duplicate" else 0.01) for k in opts}
        return base_choice(q, state, name)

    inner_noul = fake.noul
    fake.choice = dup_choice
    fake.noul = lambda q, s: 0.02 if "already state every specific amount" in q.instructions else inner_noul(q, s)

    res = app.ingest_text("8-K commitment.", uri="8k", metadata={"source_datetime": "2025-01-06T00:00:00Z"})
    assert len(res.facts) == 1
    assert "$4.0 billion" in res.facts[0].text
    assert res.duplicates == 0


# -- #42: ongoing state cannot silently supersede an `expires: never` past event ----------------------------


def test_state_fact_checks_before_superseding_never_expiring_event(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    base_choice = fake._default_choice

    def never_expires(q, state, name):
        if name == "expires":
            opts = [k for k, _ in q.options]
            return {k: (0.95 if k == "never" else 0.025) for k in opts}
        return base_choice(q, state, name)

    fake.choice = never_expires
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Clay raised $115 million, bringing its valuation to $7.1 billion.",
        "passages": [1],
        "mentions": [{"name": "Clay", "role": "subject"}],
    }]})
    r1 = app.ingest_text("Clay raised $115M.", uri="round", metadata={"source_datetime": "2026-09-15T00:00:00Z"})
    round_id = r1.facts[0].id
    assert app.load_fact(round_id).expires == "never"

    def state_supersedes(q, state, name):
        if name == "expires":
            opts = [k for k, _ in q.options]
            return {k: (0.95 if k == "estimated" else 0.025) for k in opts}
        if re.fullmatch(r"F\d+", name):
            opts = [k for k, _ in q.options]
            return {k: (0.9 if k == "supersedes" else 0.02) for k in opts}
        return base_choice(q, state, name)

    inner_noul = fake.noul
    fake.choice = state_supersedes
    fake.noul = lambda q, s: 0.3 if "past event that still happened" in q.instructions else inner_noul(q, s)
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Clay's latest valuation is about $3.1 billion.",
        "passages": [1],
        "mentions": [{"name": "Clay", "role": "subject"}],
    }]})
    app.ingest_text("Clay PVT ~$3.1B.", uri="sidebar", metadata={"source_datetime": "2026-11-02T00:00:00Z"})

    assert app.load_fact(round_id).status == "current"


# -- #65: resolve_verify_same_item stops a different row or activity from superseding -----------------------


def test_resolve_verify_same_item_blocks_different_activity_supersession(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    fake.models["choose"] = type("M", (), {"name": "fireworks/rune"})()
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Cal Advocates recommends $16.431 million for SCE's Training Seat Time activities.",
        "passages": [1],
        "mentions": [{"name": "SCE", "role": "subject"}],
    }]})
    r1 = app.ingest_text("Training Seat Time.", uri="doc1", metadata={"source_datetime": "2024-02-29T00:00:00Z"})
    seat_id = r1.facts[0].id

    base_choice = fake._default_choice

    def supersedes_choice(q, state, name):
        if re.fullmatch(r"F\d+", name):
            opts = [k for k, _ in q.options]
            return {k: (0.85 if k == "supersedes" else 0.03) for k in opts}
        return base_choice(q, state, name)

    inner_noul = fake.noul
    fake.choice = supersedes_choice
    fake.noul = lambda q, s: 0.05 if "exact same specific item" in q.instructions else inner_noul(q, s)
    fake.generator = lambda prompt: json.dumps({"facts": [{
        "text": "Cal Advocates recommends $16.432 million for SCE's Training Delivery and Development activities.",
        "passages": [1],
        "mentions": [{"name": "SCE", "role": "subject"}],
    }]})
    app.ingest_text("Training Delivery.", uri="doc2", metadata={"source_datetime": "2024-07-15T00:00:00Z"})

    assert app.load_fact(seat_id).status == "current"


# -- #36: Markdown headings propagate to passages and appear in extraction prompts --------------------------


def test_markdown_headings_attach_to_passages_and_extract_prompt(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    doc = ProseDocument(
        "## 2011 Season\n\n"
        "The team opened with a win at home.\n\n"
        "They later lost 10-7 to Penn State in a close road game."
    )
    passages = doc.segment()
    assert passages[1].attrs.get("heading") == "2011 Season"
    assert passages[2].attrs.get("heading") == "2011 Season"
    assert passages[1].section is None  # numbered sections stay untouched

    app.ingest_text(doc.text, uri="history.md")
    assert any("Section heading: 2011 Season" in p for p in fake.prompts)


# -- #68: sentence passages keep abbreviations, semicolon lists, and separate Key: value lines --------------


def test_sentence_passages_keeps_abbreviations_semicolons_and_key_value_lines():
    class Record(ProseDocument):
        sentence_passages = True

    text = (
        "Incident ID: -27025\n"
        "Date: 2023-04-19\n"
        "Operator: Shell Offshore Inc.\n"
        "Rig: T.O. DEEPWATER PROTEUS\n"
        "Categories: Major Collision; Development Production; Production\n"
        "District investigation: Y\n\n"
        "- Equipment failure\n"
        "- Equipment failure"
    )
    passages = Record(text).segment()
    assert [p.text for p in passages] == [
        "Incident ID: -27025",
        "Date: 2023-04-19",
        "Operator: Shell Offshore Inc.",
        "Rig: T.O. DEEPWATER PROTEUS",
        "Categories: Major Collision; Development Production; Production",
        "District investigation: Y",
        "- Equipment failure",
        "- Equipment failure",
    ]
    assert passages[-2].start != passages[-1].start


def test_split_sentences_does_not_split_on_semicolon_or_initialism():
    text = "The rig T.O. DEEPWATER THALASSA reported categories: Development Production; Human Error. Normal end."
    spans = split_sentences(text)
    assert [text[s:e] for s, e in spans] == [
        "The rig T.O. DEEPWATER THALASSA reported categories: Development Production; Human Error.",
        "Normal end.",
    ]


def test_entities_named_includes_alias_matches_alongside_exact_name(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    e1 = Entity("T.O.", kind="Rig", aliases=["T.O. DEEPWATER INVICTUS"])
    e2 = Entity("T.O. DEEPWATER PROTEUS", kind="Rig", aliases=["T.O."])
    app.save_entity(e1, {})
    app.save_entity(e2, {})
    found = [r["id"] for r in app.store.entities_named("T.O.")]
    assert found == [e1.id, e2.id]


# -- #69: repair and repair_together keep all sentences of a split past 6 -----------------------------------


def test_repair_and_repair_together_keep_more_than_six_split_sentences(make_app, fake):
    app = make_app(documents=[], entities=[], facts=[])
    eleven = [f"BSEE incident -27025 field {i} was value {i}." for i in range(1, 12)]

    # Single repair path: Fact.repair returns all 11 sentences.
    fake.generator = lambda prompt: json.dumps({"facts": eleven})
    with app.active():
        fact = Fact("A compound fact with eleven claims.")
        from factoid.fact_evals import EvalResult
        parts = fact.repair(EvalResult(passed=False, failed=["decision_floors.atomic"]))
    assert len(parts) == 11
    assert parts[-1] == eleven[-1]

    # Batched repair_together path: returns all 11 sentences for each item.
    fake.generator = lambda prompt: json.dumps({"R1": {"facts": eleven}, "R2": {"facts": eleven[:8]}})
    with app.active():
        f1, f2 = Fact("Compound one."), Fact("Compound two.")
        res = EvalResult(passed=False, failed=["decision_floors.atomic"])
        batched = Fact.repair_together([f1, f2], [res, res])
    assert len(batched[0]) == 11
    assert len(batched[1]) == 8


# -- #63: calibrated per-model floors and targets for openai/gpt-6-luna -------------------------------------


def test_openai_gpt_6_luna_has_calibrated_floors_and_targets():
    from factoid.fact_evals import DecisionFloors

    floors, targets = DecisionFloors().floors_for("openai/gpt-6-luna")
    assert floors["grounded"] == 0.45
    assert floors["attribution"] == 0.05
    assert floors["self_contained"] == 0.02
    assert floors["atomic"] == 0.05
    assert floors["useful"] == 0.10
    assert targets["self_contained"] == 0.15

    # Project overrides still win over per-model defaults.
    custom_floors, custom_targets = DecisionFloors(atomic=0.3, targets={"self_contained": 0.4}).floors_for(
        "openai/gpt-6-luna")
    assert custom_floors["atomic"] == 0.3
    assert custom_targets["self_contained"] == 0.4


# -- #52: local ONNX Nli grounding step ---------------------------------------------------------------------


def test_nli_fact_eval_pass_fail_repair_and_skip(make_app, fake):
    from factoid.fact import Quote
    from factoid.fact_evals import Nli
    from factoid.models import Model, check_models

    # Provider validation allows local/<model> for nli and rejects providers that cannot serve it.
    assert check_models({"nli": Model("local/Xenova/nli-deberta-v3-base")}) == []
    assert check_models({"nli": Model("openai/gpt-6-luna")})

    app = make_app(documents=[], entities=[], facts=[])
    with app.active():
        fact = Fact("Coinmara Inc was sold.", quotes=[Quote("d1", 0, 0, 20, "Coinmara Inc | $15k | None")])

        # Without an nli model configured, Nli skips cleanly.
        skipped = Nli().check(fact)
        assert skipped.passed and skipped.skipped

        # With an nli model configured, low entailment fails and triggers trim repair (near_miss=True).
        fake.models["nli"] = Model("local/Xenova/nli-deberta-v3-base")
        seen: list[tuple[str, str]] = []

        def fake_nli(premise: str, hypothesis: str) -> dict[str, float]:
            seen.append((premise, hypothesis))
            if "sold" in hypothesis:
                return {"entailment": 0.01, "neutral": 0.09, "contradiction": 0.90}
            return {"entailment": 0.98, "neutral": 0.01, "contradiction": 0.01}

        fake.nli = fake_nli  # type: ignore[attr-defined]
        failed = Nli().check(fact)
        assert not failed.passed and failed.failed == ["entailment"] and failed.near_miss is True
        assert failed.scores["entailment"] == 0.01
        assert seen[-1][0] == "Coinmara Inc | $15k | None"

        hard_fail = Nli(repair=False).check(fact)
        assert not hard_fail.passed and hard_fail.near_miss is False

        ok_fact = Fact("Coinmara Inc was valued at $15k.", quotes=[Quote("d1", 0, 0, 20, "Coinmara Inc | $15k | None")])
        passed = Nli().check(ok_fact)
        assert passed.passed and passed.scores["entailment"] == 0.98


def test_model_client_nli_routes_to_local_and_caches(monkeypatch):
    from factoid import CallLog, Model
    from factoid.models import Meter, ModelClient

    calls: list[tuple[str, str, str]] = []

    def stub_nli(name: str, premise: str, hypothesis: str) -> dict[str, float]:
        calls.append((name, premise, hypothesis))
        return {"entailment": 0.95, "neutral": 0.04, "contradiction": 0.01}

    import factoid.local as local_mod

    monkeypatch.setattr(local_mod, "installed", lambda: True)
    monkeypatch.setattr(local_mod, "nli", stub_nli)
    client = ModelClient({"nli": Model("local/Xenova/nli-deberta-v3-base")}, CallLog(None), Meter(), replay=True)
    first = client.nli("The sky is blue.", "The sky is blue.")
    second = client.nli("The sky is blue.", "The sky is blue.")
    assert first == second == {"entailment": 0.95, "neutral": 0.04, "contradiction": 0.01}
    assert len(calls) == 1  # second call replayed from CallLog
    assert calls[0] == ("Xenova/nli-deberta-v3-base", "The sky is blue.", "The sky is blue.")
