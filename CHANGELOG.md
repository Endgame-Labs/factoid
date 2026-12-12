# Changelog

Features and fixes that change what Factoid does, by version. `SPEC.md` has the reasons behind each one.

## 0.1.41 (2026-12-11)

- **Postgres works through a pooler in transaction mode (#75).** A pooled connection string, such as PgBouncer's in
  transaction mode or a hosted database's pooled address, works for the Postgres store and `PostgresIndex`, where a
  later read or write could fail with `relation "facts" does not exist` or a missing prepared statement. Each
  transaction now sets the schema it searches, in the round trip it already makes, and prepared statements are off. Two
  runs of one export still take turns, and an export makes one more round trip.
- **Read what orders and counts facts, without loading them (#74).** `app.store.fact_keys(ids)` gives each fact's id,
  class, status, document, source and extraction times, and its newest quote time, in one query. An app that counts and
  orders many facts but shows a few can load whole only those it shows. On 1,500 facts it took 17 ms, where
  `load_facts` took 46.

## 0.1.40 (2026-12-11)

- **Postgres reads run side by side (#70).** A Postgres store reads on its own connection while no write holds it or
  waits for it, and otherwise on up to four more, so reads in one process no longer take turns, and a search no longer
  waits for a write in another thread. One thread alone opens no other connection. Behind a proxy adding 18 ms each way,
  ten searches made at once took 0.60 seconds for the slowest, where they took 2.85. After a server restart, reads work
  again once one has failed. Writes still do not, as before.
- **Faster ingest on a remote Postgres (#71).** A new fact took about 92 statements and 90 round trips; it now takes
  about 48 and 20. Resolve and the evals load the stored facts they compare together, not one at a time, and read their
  documents' titles in one query (`app.document_titles(ids)`). A Postgres write sends its statements together and waits
  once, a document's new facts take their statuses in one write, and a `PostgresIndex` on the store's connection writes
  as part of the store's write. Behind a proxy adding 18 ms each way, 20 made-up documents of 5 facts took 2.9 seconds a
  document, where they took 12.8. What is stored is the same. A Postgres write opened inside another is now part of it,
  not a savepoint, so a failure inside it fails the whole write, and a statement's error shows at the write's next read
  or at its end. A shared `PostgresIndex` sets up when the app opens, and its writes take the schema's write lock.
- **Loading facts on Postgres is one round trip (#73).** `app.load_facts(ids)` reads the facts' rows, quotes, and
  mentions together via `Store.fact_parts(ids)`, in one round trip however many ids it is given, where 1,500 ids took
  nine. `load_fact` takes one where it took three. Behind a proxy adding 18 ms each way, loading 1,500 facts took
  104 ms, where it took 387.
- **A faster start (#72).** `import factoid` no longer loads numpy or jinja2, so a script or tool that only reads facts
  starts about 130 ms sooner. Each loads the first time it is needed: numpy for a vector, and jinja2 for a template.

## 0.1.39 (2026-12-10)

- **Local ONNX NLI grounding check (#52).** `Nli` is now wired to local ONNX cross-encoders via `local/<model>` (for
  example `Model("local/Xenova/nli-deberta-v3-base")`), with no new dependencies beyond `factoid[local]`. Calls run on
  CPU (~8.3 ms/pair), cache in `CallLog` at zero API cost, and remain opt-in when `models["nli"]` is unset. Failed
  entailment checks trigger repair with `trim=True`, dropping `slip_notes` padded claims from 3 to 0 while keeping 5/5
  real notes and reaching 16/16 on `grounded_cases` alongside OpenAI.
- **Native server-side embeddings on `Turbopuffer` search and export.** `Turbopuffer(..., embed=...)` delegates
  embedding on both writes and queries to Blowfish or turbopuffer without sending vectors over the wire (sending
  `schema["text"]["embed"]` on writes and `["Embed", query]` on vector queries). `Settings.models["embed"]` is optional
  when `search.server_embeds` is true.
- **Calibrated OpenAI `gpt-6-luna` fact-eval floors (#63).** Added per-model `MODEL_FLOORS` and `MODEL_TARGETS` for
  `openai/gpt-6-luna` because its Decisions API scores are tighter than Jev's, eliminating excessive near-miss repairs
  (cutting `mediasum heldout` wall time from 18m50s to 6m06s while raising `facts@256` from 0.733 to 0.933, and raising
  CUAD 10-contract F1 from 0.674 to 0.729).
- **Load many facts by id.** `app.load_facts(ids)` returns the stored facts with those ids, in their order, in three
  queries for up to 500 facts, where `load_fact` for each makes three per fact. An id with no fact is left out.
- **Fewer round trips on a remote Postgres.** Opening the Postgres store sends its setup in one round trip instead of
  28, and the Postgres index's first use in one instead of 8. `search_facts`, `list_facts`, `entity_facts`,
  `unlinked_facts`, and `related_entities` load their facts in three queries, not three per fact. A `PostgresIndex` with
  the store's URL and schema uses the store's connection instead of opening a second one. Behind a proxy adding 18 ms
  each way, an open fell from about 1.24 seconds to 0.17, and a 36-hit search from 5.8 seconds to 0.28.

## 0.1.38 (2026-12-10)

- **Sentence passages and repair split fixes (#68, #69).** `split_sentences` no longer splits on semicolons or after
  all-caps dotted initialisms such as `T.O.`, and splits `Key: value` and bullet blocks on line boundaries while
  keeping wrapped prose and dot-leader tables intact (#68). `Store.entities_named` now returns alias matches alongside
  exact-name matches so ambiguous short names go to disambiguation (#68). `Fact.repair` and `Fact.repair_together` no
  longer silently drop split sentences past six (#69).
- **Extra HTTP request headers (#39).** `Model(..., headers=...)` accepts a mapping or callable, and each provider
  reads `<PROVIDER>_HEADERS` (a JSON object in the environment or `.env`), so header-routed gateways work without a
  local proxy.
- **Compact, extensible `CallLog` (#66).** Embedding responses are stored as binary float32 blobs (about 16.4 KB per
  4,096-dim vector instead of 45 KB of JSON text), with old JSON rows still replaying. `Settings.call_log` now also
  accepts a per-workload dict (such as `{"embed": "metadata"}`) or a `CallLog` subclass overriding `mode_for`,
  `pack_response`, or `unpack_response`.
- **Bare dates in `--as-of` and `valid_at` (#45, #44).** `YYYY-MM-DD` is accepted as end of day UTC (`23:59:59Z`)
  across CLI, HTTP, MCP, and Python queries, while `source_datetime` stays strict. `ProseDocument.extract_prior_states`
  adds a selectable option to emit prior states from change sentences for historical `--as-of` evals.
- **Duplicate audit events and coverage check (#50, #51).** Duplicate confirmations write a `fact.confirmed` event and
  appear on `IngestResult.confirmed`. When a candidate judged `duplicate` introduces numeric tokens not in the stored
  fact, `duplicate_check_question` confirms the stored fact covers them before dropping the candidate.
- **Resolve, validation, repair, and table-splitting fixes (#64, #46, #55, #54, #37, #65, #53, #42, #43, #36, #52).**
  Older facts never supersede, end, or correct newer ones (#64). Plain-text dot-leader tables stay intact in
  `split_sentences` (#46). Candidates over `max_length` (up to `hard_max_length`) route to split repair (#55), and
  failed split parts get one retry and are logged in `rejected` (#54). Rune resolves in batches of 4 (#53) and checks
  item identity on contradictions (#37) and supersessions (#65). Ongoing states verify before superseding `expires:
  never` past events (#42), `corrects` requires an explicit correction (#43), Markdown headings propagate into
  extraction (#36), and extraction avoids inferring actions from table column headers (#52).
- **Claude on your plan, and local embeddings.** `claude-code/<model>` runs decisions and generation through Claude
  Code's `claude -p` on the plan it is signed in on, with no API key. Decisions ask for a stated probability per option.
  Each call starts `claude -p` and takes about 4 to 5 seconds, so it is slow and meant for small ingests.
  `local/<model>` embeds on this machine with fastembed (`pip install "factoid[local]"`).
- **A long OpenAI reply gets more room.** A reasoning model's thinking counts against its output limit, so a long
  extraction could run out and fail. That one request is now sent again with four times the room.
- **Gateway errors are retried.** A 520 to 524 from a gateway in front of a provider is retried like a 503, instead of
  ending the ingest.
- **Rune checks each contradiction.** With `fireworks/rune` as the decision model, the contradiction bar is 0.4
  instead of 0.85, and each pair it calls a contradiction is checked with four yes-or-no questions: same occasion, a
  value both facts state, a different value, and whether one covers only part of the other. On 739 labeled NBA pairs it
  scores about as well as Jev (F1 0.35 against 0.36, up from 0.29 at 0.85 alone), where 0.85 flagged games against other
  games and schedules against results. Jev asks no check, and its answers do not change.

## 0.1.37 (2026-12-05)

- **Rune flags contradictions again.** With `fireworks/rune` as the decision model, the contradiction bar is 0.85
  instead of 0.95, where Rune flagged almost none. On a long call transcript it now marks about as many as Jev, and 27
  of the 34 pairs it marked in three tries give two values for one thing. Jev's bar does not change.
- **Rune's atomic floor is 0.03 instead of 0.08,** where its decisions agree best with Jev's on the same requests. No
  suite score moves.
- **Read a document's text at any revision.** `app.document_text(id, revision)` and `GET /documents/<id>/text` return
  the current text or an earlier version's, and a fact's JSON now says which `revision` it was read from, so an app
  can check a fact against the paragraph its quote came from.
- **Repairs share calls.** Near misses whose passages are close together go to the repair model in one call, with the
  text before them shown once (issue #38). On 30 NBA documents, repair calls fell from about 355 to 121 and repair model
  time by about a third, with 1.4% fewer facts kept, from slightly fewer splits. `repair_batch` on a fact class sets the most per
  call; 1 repairs each fact alone.
- **A repair keeps a part with its whole.** A fact that failed the atomic check was told to split into at least two
  sentences, so "handled 80 of 118 requests" became "handled 80 requests" and a second sentence, and a third of the
  time the part lost its whole. Now a part of a whole, a ratio, or a change from one value to another is one claim and
  keeps both values in one sentence. With every candidate sent to the split repair, on 10 short notes, 3 runs each,
  the part kept its whole in 30 of 30 cases on Jev 1.13.0 and 1.14.0, up from 20 of 30, and facts that state two
  claims were still split.
- **A fact's id keeps its numbers.** When a document was saved again, a piece of a split fact could take the old
  fact's id, so "handled 80 of 118 requests" read as "handled 118 requests" under the same id. Now the embedding
  match gives a new fact an old fact's id only if it states every number the old one states. A rewording that drops a
  number, such as a date, gets a new id, and the old fact is replaced. A "duplicate" verdict from the resolve judge
  can still hand the id over whatever the numbers.

## 0.1.36 (2026-12-03)

- **An ingest lands whole.** A document whose ingest failed part-way left the facts saved so far current, so readers
  used part of a document as if it were whole until the next run finished it. Now an ingest's facts are `pending`
  until it ends, and what they change in stored facts (supersede, end, correct, contradict, a duplicate's
  confirmation, and a new version's replacements) waits with them. When it ends, the changes are made in order and
  the facts become current together. When it fails or is stopped, its facts are replaced with a `fact.replaced` event
  that says it did not finish, none of their changes is made, and a document read again keeps its earlier facts. A
  process killed mid-ingest leaves its facts `pending`, out of every read, and the next ingest of the document
  replaces them. Hooks on those changes now run when the ingest ends. Issue #47.

## 0.1.35 (2026-12-02)

- **A structured save embeds its new cell facts in one call.** Saving 100 new cell facts makes 2 embedding requests,
  not 100, and on a 20-row table it took 2.1 s instead of 24.5 s. The stored facts are the same. A call cache made by
  an older Factoid misses once on these requests, since a batch is a new request. An embedding reply with fewer vectors
  than texts now raises `ModelError` instead of dropping facts or failing with an `IndexError`, and is not cached.
- **The local index stays fast as it grows.** A save no longer reads every full-text row: at 150,000 facts it takes
  0.5 ms instead of 26 ms. A search filtered to a few rows scores only those, and one filtered to one document took
  0.15 s instead of 0.60 s. BM25 filters before it ranks, so a filter no longer returns fewer than `top_k` results
  when the matches that pass rank low. A reload after another process writes holds about half the memory at its peak.
  An index file from an older version is indexed again once, when it is opened, and so is one an older version writes
  to: about 2 s at 150,000 facts. Opening an indexed file costs about 0.4 ms. An older file opened where it cannot be
  written raises `PermissionError`, which says to open it once where it can be.

## 0.1.34 (2026-11-30)

- **A fact stands while any document states it.** Each document that states a fact is a witness, with its own quotes and
  `context` links. A document's new version takes off only its own quotes and links, and a fact is `replaced` only when
  no document quotes it. If its own document leaves, the witness Factoid read first owns it, with that document's date.
  A re-save keeps other documents' quotes, and a confirming document's new version no longer piles up quotes. The
  `distinct` fact eval no longer lists other documents' facts, so a repeat goes to resolve and confirms the stored fact
  instead of being dropped, at one resolve request per repeat. `distinct` is not asked when it has nothing to list,
  which is most of the time. A fact that links no entity is compared with the stored facts most like it. New
  `app.withdraw_document(document_id, reason="")` takes a document back, replaces each fact only it stated, a superseded
  one too, and undoes what such a fact did, at once or when what retired it is retracted. Reading it again makes new
  facts, with new ids. It raises `LookupError` for a document that is not stored. Its chunks leave chunk search until it
  is ingested again with `again=True`. Chunk search about an entity also finds a document that gave it as `context` to a
  fact it confirmed. Stores gain a `mentions.document_id` column on open, and the API and exports give it for each
  `context` mention. A retract brings back a fact from an older version of its document while another document still
  states it. A cell that is the same on a keyed re-import loses the context its document no longer gives, as a
  restated fact does, with a `fact.updated` event that exports pick up.
- **A replaced fact says when.** A `fact.replaced` event records `replaced_at`. For a fact a new version changed, it
  is the `source_datetime` of the fact that replaced it: the version's date, or for a table's cell, its row's date. For
  a fact a new version dropped, it is the version's `source_datetime`, and for a withdrawal, the time of the
  withdrawal. Without a date, it is the time Factoid read the document. An app can show when a fact was replaced from
  the event alone.

## 0.1.33 (2026-11-30)

- **Context reaches every fact a document gives.** `context_entities()` links every fact from a document to what the
  document is about, but two kinds of fact missed the `context` link. Facts made from a structured document's cells
  got none, and a fact that resolve merged into a stored one as a duplicate added only its quotes. Both now get the
  links, and so does a cell that is the same on a keyed re-import. The stored fact is indexed again with the vector it
  has, so `entity.facts()` and `search_facts(about=...)` find it under each confirming document's context. A cell of
  a `resolve_cells` class gets the links after resolve, so it is not compared with every fact of the same context.
- **A context entity with keys joins only an entity with no value for them.** A `context_entities()` mention whose
  keys matched no entity was linked to any entity with the same name, so a second record called "Acme" took the first
  one's facts. Now it joins an entity of that name only when that entity has no value for those keys, which then gets
  them, and makes a new entity otherwise. A structured `Identity` cell follows the same rule. A mention with no keys is
  still linked by exact name. A name in a document's facts links to that document's own context entity.
- **An unchanged cell keeps an old owner's context.** A mention does not record which document gave it, so a cell that
  is the same on a keyed re-import under a new owner keeps the old owner's link and gains the new one.
- **A restated prose fact loses a confirming note's context.** When a prose fact's own document is read again, the fact
  loses the `context` links that confirming notes gave, as it already loses their quotes.

## 0.1.32 (2026-11-30)

- **A retract undoes what the fact did.** Retracting a fact that had superseded, ended, or corrected another left the
  older fact retired, so nothing current was left. Now `fact.retract(reason)` and `--keep` bring back each fact that
  the retracted one changed, with the end date it had. A fact stays retired while a fact that is not retracted still
  holds it. A fact from an older version of its document stays retired too. The retracted fact's open contradictions
  are settled, with `fact.settled` events that say `how: retracted`. When a fact comes back, a contradiction that the
  fact which retired it settled as new evidence is open again, with a `fact.contradicted` event on each side. One a
  person settled stays settled. The retract and its undo are one transaction. The undo calls `restore`, so a
  project's override and its hooks hear each fact that comes back, and `restore` takes an optional `reason`.
  `fact.superseded` and `fact.ended` events gain `previous_valid_until`, and a restore writes `fact.restored` and
  `fact.updated` events, which exports pick up. A fact retired before this version comes back with the end date the
  retracted fact gave it, so it can come back already past its end. A retract made before the upgrade is not undone.

## 0.1.31 (2026-11-27)

- **`ModelError` carries the HTTP status.** `status` is the status of the last response, or `None` when there was
  none (no key, a host that never answered, or a missing model). `model` and `url` name the model and the endpoint
  that was called. Code can now tell a refused key from a bad request without reading the message.
- **A 400 no longer blames the key.** The hint to check or replace a key now shows only on 401 and 403. A 400 is a
  bad request, so the key that sent it works.

## 0.1.30 (2026-11-27)

- **A new version of a document keeps the facts of its unchanged sentences.** While a document was read again, the
  distinct check compared each new fact with the document's own old facts, which are still current at that point, and
  dropped every new fact that restated one. Nothing then claimed the old fact, so it was replaced. Editing one sentence
  lost the facts of the sentences nobody touched. The distinct check now leaves out a revised document's old facts, and
  resolve still judges what the new version restates and what it changes. On the demo call with one sentence edited,
  9 to 11 of the untouched facts kept their ids, against 0 to 1 before. The check also asks for more neighbours while
  revising, so it still sees three facts from other documents. Thanks to Dustin Larimer (PR #31).
- **Website:** https://open.endgame.io/factoid, and the README links blowfish as a turbopuffer-compatible endpoint.

## 0.1.29 (2026-11-25)

- **One decision request fewer per fact (issue #7).** `assess_with_evaluate` is now on by default: the trait and time
  questions ride in the fact evals' request, for about 20% fewer decision calls. Replays showed that the as-of answers
  that kept it off were mostly noise, and CUAD F1 held. `assess_with_evaluate = False` on a fact class restores the
  separate request.
- **A store that keeps no document text (issue #22).** `keep_document_text = False` in settings stores documents,
  chunks, revisions, and quotes with no text. Offsets, vectors, facts, and entities are kept, and each quote keeps a
  sha256 of its text in a new `text_hash` column, written in both modes. Chunk search is by vector only. Re-ingest
  matches old facts' quotes by hash, so old ids are kept either way. On a read, `Document.fetch_text(uri)` can supply
  the text again: quotes are filled from it when its hash matches, and are null otherwise. API and MCP quotes now
  include `start` and `end`, and a document read includes its `content_hash`. The setting applies to what is saved
  after it changes. With `call_log = "full"`, the app warns at start that the call log still keeps request text.
- **A document's facts are saved as they are checked.** Inside one document, Factoid used to check every fact
  (evaluate, repair, and assess) before it linked, resolved, and saved the first one. Now each fact is linked,
  resolved, and saved in document order as soon as it and every fact before it is checked, while the rest are still
  being checked. The requests and the stored facts are the same. On two real-length synthetic sales calls, replayed
  with each request's recorded latency, a call took 99 s and 101 s instead of 137 s and 136 s. A document being revised
  still checks every fact first. If a check fails partway through a document, the facts saved before it stay saved.
  Thanks to Dustin Larimer (PR #28).
- **Postgres as a store (issue #21).** `store = Postgres()` from `factoid.stores` keeps a project's facts in Postgres,
  with `factoid[postgres]`, for many processes writing at once. The URL comes from `FACTOID_POSTGRES_URL`. Writes take
  turns under a lock, so events are numbered in commit order and exports never skip one. Every read and write the
  framework makes is now a named `Store` method, and a contract suite runs each one against SQLite and, when
  `FACTOID_TEST_POSTGRES_URL` is set, Postgres. SQLite writes now take the write lock when they start, so two processes
  cannot lose each other's aliases, and an export's cursor only moves forward.
- **Search in Postgres.** `search = PostgresIndex()` from `factoid.postgres` keeps the index in Postgres: pgvector for
  exact cosine search, and full text search ranked with `ts_rank` for keywords. It passes the same index contract as
  the local index.

## 0.1.28 (2026-11-25)

- **A save no longer slows down as the store grows.** The local index keeps its vectors in memory and updates them on
  each save or delete, where it used to load every stored vector again on the next search. At 77,000 facts stored,
  each fact took 0.35 s instead of 3.4 s. Replaying 17 real-length records took 97 s in total instead of 1,404 s, with
  the same 3,062 facts. A save, delete, or load that fails drops the copy in memory, so the next search loads from
  disk. Thanks to Dustin Larimer (PR #27).

## 0.1.27 (2026-11-24)

- **A repeat no longer drops the change it carries (issue #25).** When a new fact repeats one stored fact and
  supersedes, ends, or corrects another, those changes now apply (`duplicate_applies_changes`). Supersedes and
  corrects that together reach the bar now count as a change (`pool_changes`), and resolve compares what reports
  said, not whether both were said. The demo passes 5 of 5; legal supersede recall went from 0.50 to 0.75, with no
  more false changes.

- **A RAG example.** `examples/rag` answers questions about Python's standard library from its "What's New" pages,
  with facts, chunks, or both as the retriever. Facts answered all 45 eval questions from about 470 tokens of
  sources; chunks needed about 7,700 for the same score.
- **Rune tags clauses more carefully.** With Rune as the decision model, a trait needs 0.85 instead of 0.5
  (`MODEL_TRAIT`). CUAD F1 on held-out contracts went from 0.80 to 0.83, level with Jev 1.14. A trait's own
  `threshold` still wins; `FactTrait.threshold` is now None by default, and `FactTrait.bar()` gives the value in use.
- **`redaction_markers`**, off by default: resolve shows markers such as `[*]` to the decision model as "[redacted]"
  (issue #26).
- **`generate_field`** in `factoid.evals` asks a model for JSON and returns one field, with a fallback: what an
  eval's reader or judge needs. The legal, MediaSum, and RAG evals use it, with the same requests as before.

## 0.1.26 (2026-11-23)

- **Rune links and flags contradictions more carefully.** With Rune as the decision model (the `fireworks` preset), a
  mention links to an entity only at 0.975 and a contradiction needs 0.95, set in `MODEL_LINK` and `MODEL_RESOLVE`.
  On the example evals, false links went from 2 to 0 and false contradictions mostly went away. A project's own
  `link_threshold` or `contradiction_threshold` still wins.

## 0.1.25 (2026-11-23)

- **Jev 1.14 is the default decision model.** New projects and the `jev` preset use `typesafe/jev-1.14.0`. It
  scores about the same as 1.13 on the example evals, with fewer calls. Existing projects keep the model in their
  `settings.py`.
- **A demo app.** `examples/demo` is a sales call and two emails, with a five-check eval. It runs in a minute for
  under a cent.
- **Eval cost.** Each suite's summary line gives what its calls cost at list prices, replayed or not.

## 0.1.24 (2026-11-23)

- **`factoid init` puts the code in `app/`.** A new project gets `app/settings.py`, `app/documents.py`, and the rest,
  the same layout as the example apps, and `pyproject.toml` and the project's id are named after the folder.
  `--package` still picks another name. Existing projects are unchanged.
- **Small costs show.** A run under a cent shows its cost to four places instead of $0.00.

## 0.1.23 (2026-11-23)

- **Costs at list prices.** `prices.json` holds list prices for Jev, Rune, GLM 5.3 Flash, and the Fireworks embedders
  and reranker, so runs show dollars without setting `price_in` and `price_out`. A replayed call still counts at list
  price in `full_cost`, so an eval on the cache shows what it would cost fresh, and the scorecards break cost down by
  step. A mediasum dev run costs about $2.70, of which Jev's decisions are $1.60.

## 0.1.22 (2026-11-23)

- **Grounded repair is on by default.** A fact that fails `grounded` is trimmed to what its passages say instead of
  being dropped. The evals showed fewer rejected facts and better as-of answers on the legal suites, with QA on iscrag
  holding (issue #6). `DecisionFloors(repair_grounded=False)` turns it off.
- **Looser entity linking.** `Entity.link_threshold` is 0.6 by default, down from 0.8. The linking suite's accuracy
  went from 0.79 to 0.92 with no new false links (issue #23).

## 0.1.21 (2026-11-23)

- **Rules for the repair.** `repair_guidance` on a document or fact class adds rules to the repair prompt, such as
  keeping a reference the passage leaves open as worded. `repair.md.j2` has `guidance` and `references` blocks that a
  project template can replace. Nothing changes for an app that sets neither.

## 0.1.20 (2026-11-23)

- **An overloaded model is retried.** HTTP 529 ("overloaded") now waits and tries again, like 429 and 503. Before,
  one 529 ended the whole run.

## 0.1.19 (2026-11-19)

- **Fewer decision requests, as an experiment.** `assess_with_evaluate = True` on a fact class asks the trait and time
  questions in the fact evals' request, one request per fact instead of two. Off by default until the evals decide
  (issue #7).

## 0.1.18 (2026-11-19)

- **Steadier decisions.** A decision request asks its questions in the order the code lists them, not by a hash of
  their wording, so rewording one question no longer moves the others. The call cache keys on that order (issue #8).
- **Speakers.** Extraction marks who says or reports a claim as its `speaker`, and what the claim is about as its
  `subject` (issue #12).

## 0.1.17 (2026-11-19)

- **Grounded repair, as an experiment.** `DecisionFloors(repair_grounded=True)` trims a fact that fails `grounded` to
  what its passages say, instead of dropping it. Off by default until the evals decide (issue #6).

## 0.1.16 (2026-11-19)

- **Keys in code.** `Model(..., api_key=..., base_url=...)` takes a key, or a function that returns one, for apps that
  keep keys in a secrets store. It never enters a request body, the call cache, or a repr (issue #14).
- **Passage attrs.** A `segment` override can set `passage.attrs`, such as which side of a call spoke, and each quote
  keeps a copy (issue #18).

## 0.1.15 (2026-11-19)

- **Reads for apps.** A fact's document comes with its uri, date, and metadata, and `GET /documents/<id>` reads one
  (issue #15). `min_score` leaves out facts the reranker scores low, in Python, HTTP, and MCP (issue #16).
  `Factoid.events`, `GET /events?after=`, and the MCP tool `read_events` read what changed from a cursor (issue #17).

## 0.1.14 (2026-11-19)

- **Following another system's records.** `Entity.upsert(name, keys=...)` finds an entity by key and renames or
  updates it, or creates it, with no model call. `entity.merge(other)` and `entity.split(facts, name)`, and
  `factoid entities merge` and `split`, move facts' links and keep search right. Factoid's entities stay optional: an
  app with its own linking can ignore them (issue #11).

## 0.1.13 (2026-11-19)

- **What a document is about.** A document class can return `context_entities()`: the account, deal, or case it is
  about, with keys. Each is linked by key or exact name, or created, with no model call, and every fact from the
  document gets it as a `context` mention, so a fact that never names the account still reaches it. The extractor is
  asked to name it in facts about it (issue #9).

## 0.1.12 (2026-11-19)

- **A call log with no text.** `Settings.call_log = "metadata"` keeps each model call's model, step, and tokens but no
  request or answer text, and `"none"` keeps nothing. Both turn off replay (issue #10).

## 0.1.11 (2026-11-19)

- **Class names.** An app refuses two document, entity, or fact classes with the same name, where one used to replace
  the other without a word. `class_name = "..."` stores a class under another name, and a stored class an app does not
  list loads as the base class, never as another project's class of the same name (issue #13).

## 0.1.10 (2026-11-19)

- **Model calls by step.** Each model call is labelled with the step that made it (`evaluate`, `assess`, `link`,
  `resolve`, and so on). `ingest` prints calls and tokens by step, eval scorecards add `usage.by_step`, and
  `factoid calls` lists recent calls with their step, tokens, and the questions a decision call asked (issue #7).

## 0.1.9 (2026-11-19)

- **Bounds on model calls.** `Settings.model_attempts` (12 by default), `model_timeout` (180 seconds per response),
  and `model_deadline` (seconds for one call in all, tries and waits included) let an app that answers people fail a
  stuck call in seconds instead of minutes (issue #5).

## 0.1.8 (2026-11-19)

- **Saving a changed document again.** Old facts stay current until the new version's facts are saved, so a failed
  run loses nothing. The old text is kept as a revision, and each fact records its revision, so old quotes still
  point at the text they quote. A new fact that says what an old one said keeps its id, judged by an exact match, a
  close match, or the decision model's "duplicate" (event `fact.restated`). An old fact the new version changes or
  drops becomes `replaced`, apart from a person's `retracted` (issue #3).

## 0.1.7 (2026-11-19)

- **Many apps in one process.** Worker threads now use the app that started the work, not the last one made, so two
  apps in one process no longer write into each other's stores (issue #2). `app.active()` makes an app active for class
  reads such as `Fact.get` in a block. `factoid serve` no longer makes reads wait for an ingest.

## 0.1.6 (2026-11-19)

- **Resolve fix.** A later restatement of a fact no longer supersedes it when the decision model gives a change no
  weight. Resolve's split rule now needs `resolve_split_floor` (0.2) on "supersedes" (issue #4).
- **Eval rerun.** Every example suite was run again. The legal as-of questions add a reranked-chunks arm. Amendment
  recall counts only facts quoting the labeled new clause, and false changes cover every document. iscrag scores its
  tuning and unseen transcripts apart. Scorecards are committed under each example's `scorecards/`.

## 0.1.5 (2026-11-19)

- **Eval fixes.** AUPR and precision at recall treat tied scores as one threshold, so they no longer depend on input
  order or overstate the area. A `DecisionFloors` subclass that changes one floor keeps each decision model's other
  floors. The sample eval checks each of the three facts on its own and counts extra facts against precision.
- **Fixes.** `stats` no longer counts a contradiction whose side was retracted, and turbopuffer filters traits with its
  array operator.
- **Example evals.** `cuad_heldout` and `cuad_fresh` score 20 contracts each without `--limit`, and two diligence
  checks no longer pass when the email extracted nothing.
- **Tests.** Duplicates, corrections, ends, contradictions settled by evidence, and checks that the reranker and the
  resolve check run.

## 0.1.4 (2026-11-19)

- **Settling contradictions.** `factoid contradictions` lists pairs of facts that disagree, and `factoid contradictions
  settle` keeps one side (retracting the other) or both, with a reason. New evidence settles a pair too: when a newer
  fact supersedes, ends, or corrects one side, the other stands. Every settlement is a `fact.settled` event. The HTTP
  API (`GET /contradictions`, `POST /contradictions/settle`) and the MCP server (`list_contradictions`,
  `settle_contradiction`) do the same.

## 0.1.3 (2026-11-19)

- **MCP server.** `factoid mcp` gives an agent the project's facts as MCP tools over stdio: search, read a fact, list
  facts, find and read entities, stats, and ingest. `--read-only` leaves out ingest. Add it to Claude Code with
  `claude mcp add factoid -- factoid mcp`.

## 0.1.2 (2026-11-19)

- **HTTP API.** `factoid serve` serves search, facts, entities, stats, and ingest as JSON. It listens on 127.0.0.1
  by default, and `FACTOID_API_TOKEN` guards it when it serves other machines.
- **Exports.** `factoid export` sends facts, entities, documents, and events to Parquet files (a local folder, S3, or
  R2) and to a turbopuffer namespace. Each export sends only what changed since its last run, and
  `export_after_ingest` runs them after each ingest.
- **First-run fixes.** `factoid keys set` works without a terminal, `factoid init` switches an existing project's
  preset and writes back deleted sample files, and the sample eval scores all three sample facts.
- **Releases.** Package metadata, CI, and a trusted-publishing workflow for PyPI.
- **Resolve with Rune.** Decision models that need it get a yes-or-no check on each change, which cuts false
  supersessions.

## 0.1.1 (2026-11-17)

- **Onboarding.** One-provider presets, guided `factoid keys set`, per-project keys in `~/.factoid/projects/`, and
  clear errors for missing keys.
- **Structured documents.** `StructuredDocument` reads rows from CSV, JSONL, JSON, or records, and `factoid struct`
  inspects a file, writes a parser, and dry-runs it.
- **Fact evals.** `DecisionFloors` with floors per decision model, fact evals per document class, and repair that
  splits a fact with several claims and names unclear references.
- **Reading facts.** `factoid stats` and `factoid facts list`. A re-ingest skips unchanged documents and keeps fact
  ids.
- **Models.** Generation models per step, and calls that ride out rate limits.

## 0.1.0 (2026-11-15)

- The first package: ingest documents into facts and entities, link and resolve them, search with as-of dates, and
  measure everything with `factoid eval`.
- Example apps: `legal` (contracts and amendments) and `iscrag` (the ISC-RAG benchmark).
