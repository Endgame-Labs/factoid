import json

import pytest
from test_pipeline import Company, Contract, _answer, build

from factoid import Fact, Mention
from factoid.fact_evals import QUESTIONS

META = {"signed_at": "2025-03-01T00:00:00Z"}
CAP = "Vega's liability to Orion is capped at $1M under the supply agreement."
ASSIGN = "Orion may not assign the supply agreement to anyone without Vega's written consent."


def _ingest(app, text):
    return app.ingest_text(text, document_type=Contract, metadata=META, uri="supply.txt")


def test_a_failed_resave_keeps_the_old_facts(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    good = fake.generator

    def broken(prompt):
        raise RuntimeError("the model is down")

    fake.generator = broken
    with pytest.raises(RuntimeError):
        _ingest(app, CAP + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion.")
    assert {Fact.get(f.id).status for f in first.facts} == {"current"}
    fake.generator = good
    again = _ingest(app, CAP + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion.")
    assert {f.id for f in first.facts} <= {f.id for f in again.facts}


def test_a_dropped_fact_is_replaced_and_keeps_its_old_text(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    old = next(f for f in first.facts if f.text == ASSIGN)
    _ingest(app, CAP)
    stored = Fact.get(old.id)
    assert stored.status == "replaced" and stored.valid_at() == 0.0
    event = app.store.events_for(old.id)[-1]
    assert event["type"] == "fact.replaced" and "by" not in json.loads(event["data"])
    revision = app.store.one("select revision from facts where id = ?", (old.id,))["revision"]
    quote = stored.quotes[0]
    assert app.store.document_text(old.document_id, revision)[quote.start:quote.end] == quote.text
    assert CAP in app.store.document_text(old.document_id) and ASSIGN not in app.store.document_text(old.document_id)
    assert old.id not in {h.fact.id for h in app.search_facts("assign")}


def test_an_unchanged_sentence_keeps_its_fact_when_another_is_edited(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    old_cap = next(f for f in first.facts if f.text == CAP)
    inner = fake.noul
    fake.noul = lambda q, s: (0.02 if q is QUESTIONS["distinct"] and s["fact"] in
                              {f["text"] for f in s["similar_stored_facts"]} else inner(q, s))
    _ingest(app, CAP + "\n\n" + ASSIGN.replace("written consent", "signed consent"))
    assert Fact.get(old_cap.id).status == "current"


def test_the_judge_says_what_changed_and_what_is_restated(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    old_cap = next(f for f in first.facts if f.text == CAP)
    old_assign = next(f for f in first.facts if f.text == ASSIGN)
    inner = fake.choice

    def choice(question, state, name):
        if name.startswith("F"):
            new, stored = state["new_fact"]["text"], state["stored_facts"][name]["text"]
            if "$3M" in new and stored == CAP:
                return {k: (0.9 if k == "supersedes" else 0.02) for k, _ in question.options}
            if "written approval" in new and stored == ASSIGN:  # reworded, same claim
                return {k: (0.95 if k == "duplicate" else 0.01) for k, _ in question.options}
        return inner(question, state, name)

    fake.choice = choice
    raised = CAP.replace("$1M", "$3M")
    reworded = "Orion may not assign the supply agreement to anyone without Vega's written approval."
    second = _ingest(app, raised + "\n\n" + reworded)
    by_text = {f.text: f for f in second.facts}
    assert Fact.get(old_cap.id).status == "replaced"
    assert by_text[raised].id != old_cap.id
    assert {"fact_id": by_text[raised].id, "relation": "replaces"}.items() <= dict(
        next(r for r in app.store.relations(old_cap.id) if r["relation"] == "replaces")).items()
    assert by_text[reworded].id == old_assign.id and Fact.get(old_assign.id).text == reworded
    assert app.store.events_for(old_assign.id)[-1]["type"] == "fact.restated"


class Note(Contract):
    """A note about one or more accounts, named in its metadata."""

    def context_entities(self):
        return [Mention(name, kind="Company", keys={"crm_id": name}) for name in self.metadata["about"]]


PLAN = "Vega will send Orion a pilot plan by 10 November 2026."


def _note(app, text, uri, about):
    return app.ingest_text(text, document_type=Note, uri=uri, metadata={**META, "about": about})


def _about(app, name, fact_id):
    """Whether the fact reaches the account through its links and through search."""
    account = Company.get(app.store.entity_by_key("crm_id", name))
    return (fact_id in {f.id for f in account.facts()},
            fact_id in {h.fact.id for h in app.search_facts("pilot plan", about=account)})


def _witnesses(app, fact_id):
    return [app.store.document_row(q["document_id"])["uri"] for q in app.store.quotes(fact_id)]


def test_a_fact_stands_while_another_document_states_it(make_app, fake):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN + "\n\n" + ASSIGN, "call.txt", ["A", "C"]).facts[0]
    _note(app, PLAN, "email.txt", ["A", "B"])
    _note(app, PLAN + "\n\n" + CAP, "call.txt", ["A", "C"])  # restated: the email's quote and links stay
    assert sorted(_witnesses(app, fact.id)) == ["call.txt", "email.txt"] and _about(app, "B", fact.id) == (True, True)
    _note(app, CAP, "call.txt", ["A", "C"])  # the call no longer states it, and the email still does
    stored = Fact.get(fact.id)
    assert stored.status == "current" and app.store.document_row(stored.document_id)["uri"] == "email.txt"
    assert _witnesses(app, fact.id) == ["email.txt"]
    assert [_about(app, name, fact.id) for name in "ABC"] == [(True, True), (True, True), (False, False)]


def test_a_new_version_supersedes_a_fact_another_document_still_states(make_app, fake):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    _note(app, PLAN, "email.txt", ["B"])
    _answer(fake, "supersedes", "20 November", "10 November")
    _note(app, PLAN.replace("10 November", "20 November"), "call.txt", ["A"])
    assert Fact.get(fact.id).status == "superseded" and _witnesses(app, fact.id) == ["email.txt"]


def test_a_documents_new_version_replaces_its_own_quotes_on_a_fact_it_confirmed(make_app, fake):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    _note(app, PLAN, "email.txt", ["B"])
    _note(app, PLAN + "\n\n" + CAP, "email.txt", ["B"])
    assert sorted(_witnesses(app, fact.id)) == ["call.txt", "email.txt"]  # one quote each, not a pile
    _note(app, CAP, "email.txt", ["B"])
    assert Fact.get(fact.id).status == "current" and _witnesses(app, fact.id) == ["call.txt"]
    assert _about(app, "B", fact.id) == (False, False)
