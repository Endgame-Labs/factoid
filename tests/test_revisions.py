import json

import pytest
from test_pipeline import Company, Contract, _answer, build, extractor

from factoid import Fact, Mention, api, exports
from factoid.fact_evals import QUESTIONS

META = {"signed_at": "2025-03-01T00:00:00Z"}
CAP = "Vega's liability to Orion is capped at $1M under the supply agreement."
ASSIGN = "Orion may not assign the supply agreement to anyone without Vega's written consent."


def _ingest(app, text, signed=META["signed_at"]):
    return app.ingest_text(text, document_type=Contract, metadata={"signed_at": signed}, uri="supply.txt")


def test_a_failed_resave_keeps_the_old_facts(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN, "2026-11-01T00:00:00Z")
    good = fake.generator

    def broken(prompt):
        raise RuntimeError("the model is down")

    fake.generator = broken
    with pytest.raises(RuntimeError):
        _ingest(app, CAP + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion.", "2026-11-10T00:00:00Z")
    assert {Fact.get(f.id).status for f in first.facts} == {"current"}
    fake.generator = good
    again = _ingest(app, CAP + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion.", "2026-11-10T00:00:00Z")
    assert {f.id for f in first.facts} <= {f.id for f in again.facts}
    _ingest(app, CAP, "2026-11-20T00:00:00Z")  # the third version drops the assignment clause
    assign = next(f for f in first.facts if f.text == ASSIGN)
    replaced = [json.loads(e["data"]) for e in app.store.events_for(assign.id) if e["type"] == "fact.replaced"]
    assert [e["replaced_at"][:10] for e in replaced] == ["2026-11-20"]  # the version's own date, not the clock's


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
    second = _ingest(app, raised + "\n\n" + reworded, "2025-06-01T00:00:00Z")
    by_text = {f.text: f for f in second.facts}
    assert Fact.get(old_cap.id).status == "replaced"
    assert by_text[raised].id != old_cap.id
    assert {"fact_id": by_text[raised].id, "relation": "replaces"}.items() <= dict(
        next(r for r in app.store.relations(old_cap.id) if r["relation"] == "replaces")).items()
    replaced = next(json.loads(e["data"]) for e in app.store.events_for(old_cap.id) if e["type"] == "fact.replaced")
    assert replaced["by"] == by_text[raised].id and replaced["replaced_at"][:10] == "2025-06-01"
    assert by_text[reworded].id == old_assign.id and Fact.get(old_assign.id).text == reworded
    assert app.store.events_for(old_assign.id)[-1]["type"] == "fact.restated"


def test_a_piece_of_a_split_fact_does_not_take_its_id(make_app, fake):
    app = build(make_app, fake)
    share = "Vega handled 80 of 118 orders for Orion in October."
    old = _ingest(app, share + "\n\n" + ASSIGN).facts
    old_share = next(f for f in old if f.text == share)

    def split(prompt):  # the new version reads the share as two facts, each citing its sentence
        facts = json.loads(extractor(prompt))["facts"]
        whole = next(f for f in facts if f["text"] == share)
        pieces = [{**whole, "text": share.replace("80 of 118", n)} for n in ("80", "118")]
        return json.dumps({"facts": [f for f in facts if f is not whole] + pieces})

    fake.generator = split
    new = _ingest(app, share + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion.", "2025-06-01T00:00:00Z")
    assert old_share.id not in {f.id for f in new.facts if "orders" in f.text}
    assert Fact.get(old_share.id).text == share and Fact.get(old_share.id).status == "replaced"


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
    b = Company.get(app.store.entity_by_key("crm_id", "B"))
    assert {app.store.document_row(h["document_id"])["uri"] for h in app.search_chunks("pilot", about=b)} == \
        {"email.txt"}  # only the email gave B
    [exported] = [f for f in exports.changes(app, 0, app.store.last_event()).facts if f["id"] == fact.id]
    given = {("A", "call.txt"), ("C", "call.txt"), ("A", "email.txt"), ("B", "email.txt")}
    for mentions in (api.fact(app, fact.id)["mentions"], exported["mentions"]):  # each says which document gave it
        assert {(m["text"], app.store.document_row(m["document_id"])["uri"]) for m in mentions
                if m["role"] == "context"} == given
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
    _note(app, PLAN, "email.txt", ["B", "Vega"])  # Vega, which the plan names itself, adds no link
    seen = len(app.store.events_for(fact.id))
    _note(app, PLAN + "\n\n" + CAP, "email.txt", ["B", "Vega"])  # it states the plan as before: nothing changes
    assert len(app.store.events_for(fact.id)) == seen
    _note(app, PLAN + "\n\n" + CAP, "email.txt", ["D"])  # the same quote, about another account
    assert (_about(app, "B", fact.id), _about(app, "D", fact.id)) == ((False, False), (True, True))
    _note(app, CAP + "\n\n" + PLAN, "email.txt", ["B"])
    assert sorted(_witnesses(app, fact.id)) == ["call.txt", "email.txt"]  # one quote each, not a pile
    _note(app, CAP, "email.txt", ["B"])
    assert Fact.get(fact.id).status == "current" and _witnesses(app, fact.id) == ["call.txt"]
    assert _about(app, "B", fact.id) == (False, False)


@pytest.mark.parametrize("email_states_it", [False, True])
def test_a_fact_is_replaced_only_when_its_witnesses_drop_it_at_once(make_app, fake, email_states_it):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    email = _note(app, PLAN, "email.txt", ["B"]).document
    app.begin_revision(email)  # the email's new version is read while the call's is saved
    _note(app, CAP, "call.txt", ["A"])
    _note(app, CAP + ("\n\n" + PLAN if email_states_it else ""), "email.txt", ["B"])
    assert (Fact.get(fact.id).status, _witnesses(app, fact.id)) == (
        ("current", ["email.txt"]) if email_states_it else ("replaced", []))


def test_a_fact_both_witnesses_drop_while_one_finishes_is_replaced(make_app, fake, monkeypatch):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    _note(app, PLAN, "email.txt", ["B"])
    inner = app._quoted_elsewhere

    def quoted_elsewhere(fact_ids, document_id):  # the call has seen the email's quote when the email drops it
        out = inner(fact_ids, document_id)
        if fact.id in out:
            monkeypatch.setattr(app, "_quoted_elsewhere", inner)
            _note(app, CAP, "email.txt", ["B"])
        return out

    monkeypatch.setattr(app, "_quoted_elsewhere", quoted_elsewhere)
    _note(app, CAP, "call.txt", ["A"])
    assert (Fact.get(fact.id).status, _witnesses(app, fact.id)) == ("replaced", [])


@pytest.mark.parametrize("withdrawn_last", [True, False])
def test_a_superseded_fact_no_document_states_stays_retired(make_app, fake, withdrawn_last):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    _note(app, PLAN, "email.txt", ["B"])
    _answer(fake, "supersedes", "20 November", "10 November")
    newer = _note(app, PLAN.replace("10 November", "20 November"), "memo.txt", ["C"]).facts[0]
    _note(app, CAP, "email.txt", ["B"])  # the email's new version no longer states it
    steps = [lambda: Fact.get(newer.id).retract("the memo was wrong"), lambda: app.withdraw_document(fact.document_id)]
    for step in steps if withdrawn_last else steps[::-1]:
        step()
    assert (Fact.get(fact.id).status, _witnesses(app, fact.id)) == ("replaced", [])


def test_the_witness_read_first_owns_the_fact_when_its_document_leaves(make_app, fake):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    _note(app, PLAN, "email.txt", ["B"])
    _note(app, PLAN, "memo.txt", ["C"])
    _note(app, CAP + "\n\n" + PLAN, "email.txt", ["B"])  # a new version of the email states it in a new place
    app.withdraw_document(fact.document_id)
    assert app.store.document_row(Fact.get(fact.id).document_id)["uri"] == "email.txt"


def test_withdrawing_the_documents_of_a_retracted_fact_leaves_it_retracted(make_app, fake):
    app = build(make_app, fake)
    app.document_classes.append(Note)
    _answer(fake, "duplicate", "pilot plan", "pilot plan")
    fact = _note(app, PLAN, "call.txt", ["A"]).facts[0]
    email = _note(app, PLAN, "email.txt", ["B"]).document
    Fact.get(fact.id).retract("not true")
    assert sorted(_witnesses(app, fact.id)) == ["call.txt", "email.txt"]
    for document_id, left in ((fact.document_id, ["email.txt"]), (email.id, [])):
        app.withdraw_document(document_id)
        assert (Fact.get(fact.id).status, _witnesses(app, fact.id)) == ("retracted", left)


def test_a_repeat_that_links_no_entity_confirms_the_stored_fact(make_app, fake):
    app = build(make_app, fake)
    fake.generator = lambda prompt: json.dumps(
        {"facts": [{**f, "mentions": []} for f in json.loads(extractor(prompt))["facts"]]})
    _answer(fake, "duplicate", "renews", "renews")
    renews = "The supply agreement renews every year on the first of March."
    fact = app.ingest_text(renews, document_type=Contract, metadata=META, uri="a.txt").facts[0]
    app.ingest_text(renews, document_type=Contract, metadata=META, uri="b.txt")
    assert sorted(_witnesses(app, fact.id)) == ["a.txt", "b.txt"] and app.stats()["facts"] == {"current": 1}


def _fail_once_a_fact_is_saved(app, fake):
    """Make the decision model fail at the first resolve question asked once this ingest has saved a fact."""
    inner = fake.choice
    before = app.store.one("select count(*) as n from facts")["n"]

    def choice(question, state, name):
        if name.startswith("F") and app.store.one("select count(*) as n from facts")["n"] > before:
            raise RuntimeError("the decision model is down")
        return inner(question, state, name)

    fake.choice = choice
    return inner


def test_an_ingest_that_fails_part_way_leaves_none_of_its_facts_current(make_app, fake):
    app = build(make_app, fake)
    inner = _fail_once_a_fact_is_saved(app, fake)
    with pytest.raises(RuntimeError):
        _ingest(app, CAP + "\n\n" + ASSIGN)
    rows = app.store.query("select status from facts")
    assert rows and {r["status"] for r in rows} == {"replaced"}  # one was saved before the failure, and rolled back
    assert not app.search_facts("liability cap")
    fake.choice = inner
    again = _ingest(app, CAP + "\n\n" + ASSIGN)
    assert not again.unchanged and {Fact.get(f.id).status for f in again.facts} == {"current"}


def test_a_document_read_again_keeps_its_facts_when_the_new_ingest_fails(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    inner = _fail_once_a_fact_is_saved(app, fake)
    second = CAP.replace("$1M", "$3M") + "\n\n" + ASSIGN + "\n\nVega will deliver monthly to Orion."
    with pytest.raises(RuntimeError):
        _ingest(app, second)
    assert {Fact.get(f.id).status for f in first.facts} == {"current"}
    assert {f.id for f in app.list_facts()} - {f.id for f in first.facts} <= {
        r["id"] for r in app.store.query("select id from facts where status = 'replaced'")}
    fake.choice = inner
    again = _ingest(app, second)  # the next read starts afresh
    assert {Fact.get(f.id).status for f in again.facts} == {"current"}
    assert {h.fact.text for h in app.search_facts("Vega Orion", top_k=20)} == {f.text for f in again.facts}


def test_a_failed_ingest_changes_no_other_documents_facts(make_app, fake):
    from test_pipeline import _answer, _cap

    app = build(make_app, fake)
    _answer(fake, "supersedes", "$2M", "$1M")
    old = _cap(app, "Vega's liability to Orion is capped at $1M.", "2025-03-01T00:00:00Z", "a.txt").facts[0]
    inner = fake.choice

    def choice(question, state, name):  # the second fact's resolve fails, after the first superseded `old`
        if name.startswith("F") and "monthly" in state["new_fact"]["text"]:
            raise RuntimeError("the decision model is down")
        return inner(question, state, name)

    fake.choice = choice
    with pytest.raises(RuntimeError):
        _cap(app, "Vega's liability to Orion is capped at $2M.\n\nVega will deliver monthly to Orion.",
             "2026-10-03T00:00:00Z", "b.txt")
    assert Fact.get(old.id).status == "current" and not app.store.relations(old.id)


def test_facts_an_interrupted_ingest_left_pending_are_replaced_when_the_document_is_read_again(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    left = first.facts[0].id
    app.store.set_fields(left, status="pending")  # as a process killed before its ingest ended leaves it
    app.store.finish_document(first.document.id, None)
    app.ingest_text(CAP + "\n\n" + ASSIGN, document_type=Contract, metadata=META, uri="supply.txt")
    assert app.store.fact_row(left)["status"] != "pending"


def test_a_failed_ingest_adds_no_quotes_to_a_fact_it_repeated(make_app, fake):
    from test_pipeline import _answer, _cap

    app = build(make_app, fake)
    _answer(fake, "duplicate", "$1M", "$1M")
    old = _cap(app, "Vega's liability to Orion is capped at $1M.", "2025-03-01T00:00:00Z", "a.txt").facts[0]
    inner = fake.choice

    def choice(question, state, name):  # the second fact's resolve fails, after the first confirmed `old`
        if name.startswith("F") and "monthly" in state["new_fact"]["text"]:
            raise RuntimeError("the decision model is down")
        return inner(question, state, name)

    fake.choice = choice
    with pytest.raises(RuntimeError):
        _cap(app, "Vega's liability to Orion is capped at $1M.\n\nVega will deliver monthly to Orion.",
             "2025-06-01T00:00:00Z", "b.txt")
    assert {q["document_id"] for q in app.store.quotes(old.id)} == {old.document_id}


def test_a_fact_reads_its_document_text_at_the_revision_it_came_from(make_app, fake):
    app = build(make_app, fake)
    first = _ingest(app, CAP + "\n\n" + ASSIGN)
    old = next(f for f in first.facts if f.text == ASSIGN)
    _ingest(app, CAP)  # the new version drops the assignment clause
    read = api.fact(app, old.id)
    assert read["revision"] == 0
    then = api.document_text(app, old.document_id, read["revision"])
    quote = read["quotes"][0]
    assert then["text"][quote["start"]:quote["end"]] == quote["text"] and then["current"] is False
    assert app.document_text(old.document_id, 0) == then["text"]
    now = api.document_text(app, old.document_id)
    assert now["revision"] == 1 and now["current"] is True and ASSIGN not in now["text"]
    assert api.document_text(app, old.document_id, 1) == now
    assert app.document_text(old.document_id, 2) is None and app.document_text("nope") is None
    with pytest.raises(api.NotFound):
        api.document_text(app, old.document_id, 2)
    with pytest.raises(api.NotFound):
        api.document_text(app, "nope")
