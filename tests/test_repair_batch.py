"""Near misses close together in a document share one repair call (issue #38)."""

import json
import re

import pytest
from test_pipeline import Contract, SourceFact, build, extractor

from factoid.steps import current_step

META = {"signed_at": "2025-03-01T00:00:00Z"}
TEXT = ("This supply agreement binds Vega to Orion.\n\n"
        "Vega's liability is capped at $1M and Vega must deliver monthly.\n\n"
        "Orion may not assign the agreement and Orion must pay within 30 days.\n\n"
        "Either party may end the agreement and the notice period is 30 days.")


def _split(text):
    return [piece.strip().rstrip(".") + "." for piece in text.split(" and ")]


def _setup(make_app, fake, leave_out=()):
    app = build(make_app, fake)
    batched, alone = [], []
    steps = set()

    def generator(prompt):
        if "Each candidate fact below failed" in prompt:
            batched.append(prompt)
            steps.add(current_step())
            items = re.findall(r"^## (R\d+)\n.*?^Fact: ([^\n]+)$", prompt, re.M | re.S)
            return json.dumps({key: {"references": [], "facts": _split(fact)} for key, fact in items
                               if fact.split(" and ")[0] not in leave_out})
        if "failed these checks" in prompt:
            alone.append(prompt)
            return json.dumps({"facts": _split(re.search(r"^Fact: (.+)$", prompt, re.M).group(1))})
        return extractor(prompt)

    inner = fake.noul

    def noul(question, state):
        if "one claim" in question.instructions:
            return 0.15 if " and " in state["fact"] else 0.9
        return inner(question, state)

    fake.generator, fake.noul = generator, noul
    app.repair_steps = steps
    return app, batched, alone


def test_near_misses_close_together_share_one_repair_call(make_app, fake):
    app, batched, alone = _setup(make_app, fake)
    result = app.ingest_text(TEXT, document_type=Contract, metadata=META)
    assert len(batched) == 1 and alone == []
    prompt = batched[0]
    assert prompt.count("Split it into one sentence per claim") == 3 and prompt.count("Fact: ") == 3
    assert prompt.count("This supply agreement binds Vega to Orion.") == 1  # the text before, shown once
    texts = {f.text for f in result.facts}
    assert {"Vega's liability is capped at $1M.", "Vega must deliver monthly.", "Orion must pay within 30 days.",
            "The notice period is 30 days."} <= {t[0].upper() + t[1:] for t in texts}
    repaired = [f for f in result.facts if f.scores.get("repaired_from")]
    assert len(repaired) == 6 and all(f.quotes and " and " in f.scores["repaired_from"] for f in repaired)
    assert app.repair_steps == {"repair"}  # the call log counts it with the other repairs


def test_a_fact_the_shared_answer_leaves_out_is_repaired_alone(make_app, fake):
    app, batched, alone = _setup(make_app, fake, leave_out=("Orion may not assign the agreement",))
    result = app.ingest_text(TEXT, document_type=Contract, metadata=META)
    assert len(batched) == 1 and len(alone) == 1 and "Orion may not assign" in alone[0]
    assert sum(1 for f in result.facts if f.scores.get("repaired_from")) == 6


class Alone(SourceFact):
    """A contract term, repaired one at a time."""

    repair_batch = 1


class Spread(Contract):
    """A contract whose repairs see only a little text before each passage."""

    evidence_context = 20


@pytest.mark.parametrize("fact_class, document_class", [(Alone, Contract), (SourceFact, Spread)])
def test_repairs_go_alone_when_the_class_or_the_distance_says_so(make_app, fake, fact_class, document_class):
    app, batched, alone = _setup(make_app, fake)
    app.fact_classes = [fact_class]
    app.document_classes = [*app.document_classes, document_class]
    result = app.ingest_text(TEXT, document_type=document_class, metadata=META)
    assert batched == [] and len(alone) == 3
    assert sum(1 for f in result.facts if f.scores.get("repaired_from")) == 6


def test_a_class_that_overrides_repair_repairs_each_alone():
    class Own(SourceFact):
        """A contract term with its own repair."""

        def repair(self, result):
            return []

    class Hooked(SourceFact):
        """A contract term with a repair hook."""

        def after_repair(self, *args, **kwargs):  # only its presence matters
            return None

    assert SourceFact.repairs_together() and not Own.repairs_together() and not Hooked.repairs_together()
    assert not Alone.repairs_together()
