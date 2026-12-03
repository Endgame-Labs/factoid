from __future__ import annotations

import json
import re

import pytest

from factoid import Entity, Fact, Identity, Ignore, Mention, Property, StructuredDocument, Text
from factoid.document import Raw
from factoid.exports import changes
from factoid.structured import read_rows


class Agreement(Entity):
    """A contract between two or more parties."""

    governing_law: str


class Company(Entity):
    """A company."""


class ContractRegister(StructuredDocument):
    """The data room's list of the target's contracts."""

    row_entity = Agreement
    key = "contract_id"
    when = "updated_at"
    columns = {
        "contract_id": Identity(Agreement, "contract_id", name="Contract {contract_id}"),
        "counterparty": Identity(Company, "company_name"),
        "governing_law": Property(Agreement, "governing_law"),
        "annual_value": "Contract {contract_id} with {counterparty} is worth ${annual_value} a year.",
        "notes": Text(),
        "internal_ref": Ignore(),
    }


REGISTER = """contract_id,counterparty,governing_law,annual_value,notes,internal_ref,updated_at
C-1,Vega Corp,New York,50000,,x1,2026-01-05T00:00:00Z
C-2,Orion Inc,"Delaware",120000,,x2,2026-01-05T00:00:00Z
"""


def build(make_app, fake):
    return make_app(documents=[ContractRegister], entities=[Agreement, Company], facts=[Fact])


def test_read_rows_detects_csv_jsonl_and_json():
    csv_rows = read_rows("a,b\n1,\"two, too\"\n\n3,4\n")
    assert [r.values for r in csv_rows] == [{"a": "1", "b": "two, too"}, {"a": "3", "b": "4"}]
    text = "a,b\n1,2\n3,4\n"
    assert [text[r.start:r.end] for r in read_rows(text)] == ["1,2", "3,4"]
    assert [r.values for r in read_rows('{"a": 1}\n{"a": 2}\n')] == [{"a": 1}, {"a": 2}]
    assert [r.values for r in read_rows('[{"a": 1}, {"a": 2}]')] == [{"a": 1}, {"a": 2}]
    assert [r.values for r in read_rows("a\tb\n1\t2\n")] == [{"a": "1", "b": "2"}]


def test_columns_are_checked_when_the_class_is_defined():
    with pytest.raises(ValueError, match="unknown columns"):
        type("Bad", (StructuredDocument,), {"columns": {"a": "{b} is {a}"}})
    with pytest.raises(ValueError, match="needs an Identity column"):
        type("Bad", (StructuredDocument,), {"row_entity": Agreement, "columns": {"a": Ignore()}})
    with pytest.raises(TypeError):
        type("Bad", (StructuredDocument,), {"columns": {"a": 3}})


def test_rows_link_by_key_set_properties_and_cite_cells(make_app, fake):
    app = build(make_app, fake)
    result = app.ingest(Raw(REGISTER, uri="register.csv"))
    assert isinstance(result.document, ContractRegister)  # matched by header, not by the model
    assert not any("document_class" in q for _, q in fake.asked)
    texts = sorted(f.text for f in result.facts)
    assert texts == ["Contract C-1 with Vega Corp is worth $50000 a year.",
                     "Contract C-2 with Orion Inc is worth $120000 a year."]
    c1 = Agreement.find("Contract C-1")
    assert c1 is not None and c1.governing_law == "New York"
    fact = next(f for f in result.facts if "C-1" in f.text)
    assert {(m.role, m.entity_id) for m in fact.mentions} == {("subject", c1.id),
                                                               ("about", Company.find("Vega Corp").id)}
    quote = fact.quotes[0]
    assert (quote.passage_n, quote.section, quote.text) == (1, "annual_value", "50000")
    assert REGISTER[quote.start:quote.end].startswith("C-1,Vega Corp")
    assert fact.valid_from.year == 2026 and not fake.prompts  # no generation for templated cells


def test_a_reimport_that_fails_after_its_cells_keeps_the_values_they_change(make_app, fake):
    app = build(make_app, fake)
    app.ingest(Raw(REGISTER, uri="register.csv"))
    changed = REGISTER.replace("50000,,x1,2026-01-05", "65000,,x1,2026-03-01").replace(
        "120000,,x2", "120000,Renewal talks start in May.,x2")

    def broken(prompt):  # the notes column is read after the cells are saved
        raise RuntimeError("the model is down")

    fake.generator = broken
    with pytest.raises(RuntimeError):
        app.ingest(Raw(changed, uri="register.csv"))
    statuses = {f.text: f.status for f in app.list_facts()}
    assert statuses["Contract C-1 with Vega Corp is worth $50000 a year."] == "current"
    assert statuses["Contract C-1 with Vega Corp is worth $65000 a year."] == "replaced"

def test_reimport_supersedes_a_changed_value_by_rule(make_app, fake):
    app = build(make_app, fake)
    app.ingest(Raw(REGISTER, uri="register.csv"))
    changed = REGISTER.replace("50000,,x1,2026-01-05", "65000,,x1,2026-03-01")
    asked = len(fake.asked)
    second = app.ingest(Raw(changed, uri="register.csv"))
    assert [f.text for f in second.facts] == ["Contract C-1 with Vega Corp is worth $65000 a year."]
    assert second.duplicates == 1  # C-2 did not change
    old = next(f for f in app.list_facts() if "$50000" in f.text)
    assert old.status == "superseded" and old.valid_until.month == 3
    assert not any(re.fullmatch(r"F\d+", k) for _, q in fake.asked[asked:] for k in q)  # no resolve question


def test_a_save_embeds_its_new_cell_facts_in_one_call(make_app, fake):
    app = build(make_app, fake)
    embed, calls = fake.embed, []
    fake.embed = lambda texts: (calls.append(list(texts)), embed(texts))[1]
    rows = "".join(f"C-{n},Vega Corp,New York,{n}0000,,x{n},2026-01-05T00:00:00Z\n" for n in range(1, 6))
    result = app.ingest(Raw(REGISTER.splitlines(keepends=True)[0] + rows, uri="register.csv"))
    texts = [f.text for f in result.facts]
    assert len(texts) == 5 and [c for c in calls if set(c) & set(texts)] == [texts]
    stored = app.index.vectors(app.ns("facts"), [f.id for f in result.facts])
    assert [stored[f.id] for f in result.facts] == embed(texts)  # each fact keeps its own vector
    assert not any(hasattr(f, "vector") for f in result.facts)  # the index holds it, and the returned facts do not


def test_text_cells_go_through_extraction_with_the_row_entity_known(make_app, fake):
    def extractor(prompt):
        found = re.findall(r"^\[(\d+)\] (.+)$", prompt, re.M)
        return json.dumps({"facts": [{"text": f"Under contract C-1, {t}", "passages": [int(n)], "mentions": []}
                                     for n, t in found]})

    fake.generator = extractor
    app = build(make_app, fake)
    text = REGISTER.replace("50000,,x1", "50000,Vega may terminate on 30 days notice.,x1")
    result = app.ingest(Raw(text, uri="register.csv"))
    extracted = [f for f in result.facts if f.text.startswith("Under contract")]
    assert len(extracted) == 1
    assert "contract_id (already identified): Contract C-1" in fake.prompts[0]
    fact = extracted[0]
    assert fact.mentions[0].entity_id == Agreement.find("Contract C-1").id
    assert (fact.quotes[0].passage_n, fact.quotes[0].section) == (1, "notes")


def test_cell_facts_carry_what_their_document_is_about(make_app, fake):
    class TargetRegister(ContractRegister):
        """One company's list of contracts."""

        def context_entities(self):
            owner = self.metadata.get("owner")
            return [Mention(owner, kind="Company", keys={"company_id": self.metadata["owner_id"]})] if owner else []

    app = make_app(documents=[TargetRegister], entities=[Agreement, Company], facts=[Fact])

    def about(key):
        return {h.fact.id for h in app.search_facts("contract", about=Company.get(app.store.entity_by_key(
            "company_id", key)))}

    result = app.ingest(Raw(REGISTER, {"owner": "Lyra Holdings", "owner_id": "L-7"}, uri="register.csv"),
                        document_type=TargetRegister)
    ids = {f.id for f in result.facts}
    assert len(ids) == 2 and about("L-7") == ids
    for again in (False, True):  # the same rows under a new owner keep their facts, which move to the owner once
        app.ingest(Raw(REGISTER, {"owner": "Mira Partners", "owner_id": "M-2"}, uri="register.csv"),
                   document_type=TargetRegister, again=again)
    assert about("L-7") == set() and about("M-2") == ids
    mira = app.store.entity_by_key("company_id", "M-2")
    for fact in result.facts:
        assert [m.entity_id for m in Fact.get(fact.id).mentions if m.role == "context"] == [mira]
    since = app.store.last_event()
    app.ingest(Raw(REGISTER, {}, uri="register.csv"), document_type=TargetRegister, again=True)
    exported = changes(app, since, app.store.last_event()).facts
    assert about("M-2") == set() and {r["id"] for r in exported} == ids
    assert not any(m["role"] == "context" for r in exported for m in r["mentions"])


def test_records_and_a_header_that_matches_no_class(make_app, fake):
    app = build(make_app, fake)
    doc = ContractRegister.from_records([{"contract_id": "C-9", "counterparty": "Lyra", "governing_law": "Texas",
                                          "annual_value": 7, "notes": None, "internal_ref": "", "updated_at": ""}],
                                        uri="api:contracts")
    result = app.ingest(doc)
    assert [f.text for f in result.facts] == ["Contract C-9 with Lyra is worth $7 a year."]
    with pytest.raises(ValueError, match="no document class"):
        fake.choice = lambda q, s, n: {k: (0.9 if k == "_other" else 0.1) for k, _ in q.options}
        fake.noul = lambda q, s: 0.1
        app.ingest(Raw("name,age\nAda,36\n", uri="people.csv"))


def test_struct_commands_inspect_prompt_and_try(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from factoid.cli import cli

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["init", "--package", "regdeal"]).exit_code == 0
    (tmp_path / "register.csv").write_text(
        "deal_id,email,amount,signed,notes\n"
        "D-1,ana@vega.com,100,2026-01-05T00:00:00Z,Renews every year unless either side gives notice.\n"
        "D-2,bo@orion.com,250,2026-02-01T00:00:00Z,\n")
    with (tmp_path / "regdeal" / "documents.py").open("a") as f:
        f.write(PARSER)

    inspected = runner.invoke(cli, ["struct", "inspect", "register.csv"])
    assert inspected.exit_code == 0, inspected.output
    assert 'Identity(Entity, "email")' in inspected.output and "class Register(StructuredDocument)" in inspected.output
    assert 'when = "signed"' in inspected.output and "class DealRegister: matches the header" in inspected.output

    prompt = runner.invoke(cli, ["struct", "parser", "register.csv", "--prompt", "--name", "DealRegister"])
    assert prompt.exit_code == 0, prompt.output
    assert "named DealRegister" in prompt.output and "Company" in prompt.output and "ana@vega.com" in prompt.output

    tried = runner.invoke(cli, ["struct", "try", "register.csv", "--rows", "1"])
    assert tried.exit_code == 0, tried.output
    assert "DealRegister, 2 rows; showing 1" in tried.output
    assert "+ Deal D-1 with ana@vega.com is worth $100.  [register.csv, row 1, amount]" in tried.output
    assert "email -> Company 'ana@vega.com'" in tried.output and "~ notes: text" in tried.output


PARSER = """

from factoid import Identity, Ignore, StructuredDocument, Text

from .entities import Company


class DealRegister(StructuredDocument):
    \"\"\"One deal per row.\"\"\"

    key = "deal_id"
    when = "signed"
    columns = {
        "deal_id": Ignore(),
        "email": Identity(Company, "email"),
        "amount": "Deal {deal_id} with {email} is worth ${amount}.",
        "notes": Text(),
    }
"""


def test_an_identity_named_through_its_name_template_is_mentioned(make_app, fake):
    class Deals(StructuredDocument):
        """One deal per row."""

        row_entity = Agreement
        columns = {
            "deal_id": Identity(Agreement, "deal_id"),
            "counterparty": Ignore(),
            "email": Identity(Company, "email", name="{counterparty}"),
            "amount": "Deal {deal_id} with {counterparty} is worth ${amount}.",
        }

    app = make_app(documents=[Deals], entities=[Agreement, Company], facts=[Fact])
    result = app.ingest(Raw("deal_id,counterparty,email,amount\nD-1,Vega Corp,ana@vega.com,5\n", uri="d.csv"))
    fact = result.facts[0]
    assert [(m.role, m.text) for m in fact.mentions] == [("subject", "D-1"), ("about", "Vega Corp")]


def test_a_new_key_joins_the_entity_with_that_exact_name_and_no_value_for_it(make_app, fake):
    app = build(make_app, fake)
    vega = Company.create("Vega Corp")
    orion = Company.create("Orion Inc", keys={"company_name": "Orion Holdings"})  # another value: another company
    result = app.ingest(Raw(REGISTER, uri="register.csv"))
    linked = {m.entity_id for f in result.facts for m in f.mentions if m.role == "about"}
    assert vega.id in linked and Company.find("Vega Corp").id == vega.id
    assert app.store.entity_by_key("company_name", "Vega Corp") == vega.id
    assert app.store.entity_by_key("company_name", "Orion Inc") not in (None, orion.id)


def test_a_new_key_joins_no_entity_when_two_have_that_name(make_app, fake):
    class Domains(StructuredDocument):
        """One company per row, by its web domain."""

        row_entity = Company
        columns = {"domain": Identity(Company, "domain", name="{name}"), "name": Ignore(),
                   "tier": "{name} is tier {tier}."}

    app = make_app(documents=[Domains], entities=[Company], facts=[Fact])
    acmes = {Company.create("Acme", keys={"crm_id": crm_id}).id for crm_id in ("001A", "009Z")}
    app.ingest(Raw("domain,name,tier\nacme.com,Acme,gold\n", uri="domains.csv"))
    assert app.store.entity_by_key("domain", "acme.com") not in {None, *acmes}  # which one it is, no name says


def test_resolve_cells_lets_a_later_row_supersede_an_earlier_one(make_app, fake):
    class Series(Entity):
        """A playoff series."""

    class Games(StructuredDocument):
        """One game per row."""

        key = "game"
        when = "date"
        resolve_cells = True
        columns = {
            "game": Ignore(),
            "series": Identity(Series, "series"),
            "status": "In the {series} series, {status}.",
        }

        def context_entities(self):  # every row shares it, so it must not decide what a row is compared with
            return [Mention("Celtics", keys={"team": "Celtics"})]

    class Recaps(Games):
        """One game per row, from another feed."""

        def context_entities(self):
            return [Mention("Warriors", keys={"team": "Warriors"})]

    def choice(question, state, name):
        options = [k for k, _ in question.options]
        if name.startswith("F"):
            same = state["new_fact"]["text"] == state["stored_facts"][name]["text"]
            return {k: (0.9 if k == ("duplicate" if same else "supersedes") else 0.02) for k in options}
        return fake._default_choice(question, state, name)

    fake.choice = choice
    app = make_app(documents=[Games, Recaps], entities=[Series], facts=[Fact])
    result = app.ingest(Raw("game,date,series,status\n"
                            "E7,2022-05-29T01:00:00Z,East,the Celtics win 4-3\n"
                            "G1,2022-06-03T01:00:00Z,Finals,the Celtics lead 1-0\n"
                            "G2,2022-06-06T00:00:00Z,Finals,the series is tied 1-1\n", uri="games.csv"),
                        document_type=Games)
    rows = sorted(result.facts, key=lambda f: f.valid_from)
    assert [app.load_fact(f.id).status for f in rows] == ["current", "superseded", "current"]
    g2 = "game,date,series,status\nG2,2022-06-06T00:00:00Z,Finals,the series is tied 1-1\n"
    recap = app.ingest(Raw(g2, uri="recaps.csv"), document_type=Recaps)
    app.ingest(Raw(g2, uri="games.csv"), document_type=Games, again=True)  # the other feed's context stays
    warriors = Entity.get(app.store.entity_by_key("team", "Warriors"))
    assert recap.facts == [] and rows[-1].id in {f.id for f in warriors.facts()}
    assert rows[-1].id in {h.fact.id for h in app.search_facts("series", about=warriors)}
