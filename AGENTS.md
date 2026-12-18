# AGENTS.md

Current redesign work is tracked in [docs/exec-plans/active/agent-redesign.md](/Users/alexwu/Documents/GitHub/dili-rucam-agents/docs/exec-plans/active/agent-redesign.md).

# Production Agent Specification

**Project:** Multi-Analyst RUCAM Causality Assessment  
**Default topology:** one analyst, declared in `config/analysts.json`  
**Optional topology:** any analyst roster file, selected with `--analysts <path>`  
**Domain:** Drug-Induced Liver Injury (DILI), RUCAM  
**Input:** Clinical case report PDF (2–5 pages, 1–3 columns, tables, figures)  
**Python Package Manager:** uv

## 1. Purpose

This system performs production-grade RUCAM causality assessment from published clinical case report PDFs.

It guarantees:

- Deterministic, auditable PDF ingestion
- Optional deterministic masking of prior RUCAM scores and causality conclusions found in source text
- Deterministic resolution of prior-hepatotoxicity evidence for RUCAM item 6
- Independent multi-analyst RUCAM scoring
- Strict structured JSON outputs suitable for automation

## 2. Software Architecture

```text
PDF
 └─ Ingestion (deterministic, no LLM)
     ├─ unstructured
     ├─ pdfplumber
     └─ PyMuPDF fallback
          ↓
     case_bundle (canonical JSON)
          ↓
     optional score masking
          ↓
     item 6 evidence cascade (deterministic, no LLM)
          ↓
     analysts declared in the roster file (default: one)
          ↓
     independent reports + JSON
```

### Repository Layout

```text
config/
dilirank_v2/
docs/
src/dili_rucam_agents/
  ingestion/
  hepatotoxicity/
  masking.py
  pipeline.py
  prompts/
  validators/
  roster.py          who scores, on which vendor, and with what budget
  providers.py       one vendor SDK call each; the CompletionProvider protocol
  runner.py          render, call, parse, validate, retry; the four budgets
  contracts.py       the instruction contract an analyst is sent, and its hash
  analysts.py        run every roster analyst over one case bundle
  rendering.py       Sections A, B and C, written from the returned object
  ground_truth.py    the published RUCAM score, read in one free-text call
  checkpoints.py     the resume manifest, its fingerprints and its counters
  verify.py          the roster pre-flight: one real call per declared model
  diagnostics.py     the safe-diagnostic boundary: no provider text escapes
tests/
README.md
AGENTS.md
agent.md
```

## 3. Deterministic Ingestion Layer

All downstream agents must consume the same canonical `case_bundle_json`.

Rules:

- No LLM may invent information not present in the case bundle.
- Missing information must be labeled `Not reported`.
- Ingestion remains deterministic and auditable.

## 4. Optional Score Masking Step

The score masking step runs between ingestion and the analyst tier when enabled.

Responsibilities:

- Detect explicit RUCAM score mentions in extracted text
- Detect score tables and explicit causality-category statements tied to RUCAM
- Replace those references with a stable masking token
- Preserve the original case bundle schema and non-RUCAM clinical evidence

This step is heuristic and deterministic. It is intended to reduce leakage from source documents that already contain RUCAM judgments, and the same masked bundle is used both for analyst input and for persisted masked-output reporting.

## 5. Deterministic Item 6 Evidence Cascade

RUCAM item 6 (previous information on hepatotoxicity) is resolved between
masking and the analyst tier, never by an analyst from memory.

Sources are consulted in a fixed order and the cascade stops at the first one
that resolves the drug:

1. `dilirank_v2/DILIrank_v2.xlsx` (FDA DILIrank v2), offline and pinned.
   vMost- and vLess-DILI-concern score `+2`, Ambiguous-DILI-concern `+1`,
   vNo-DILI-concern `0`.
2. The current FDA label on DailyMed. Liver injury in a boxed warning or a
   warnings-and-precautions section scores `+2`, in adverse reactions `+1`.
3. PubMed case reports, with a fixed query bounded by an as-of publication date.
   One or more reports score `+1`, none scores `0`.

Responsibilities:

- Resolve every DILIrank compound name occurring in the case bundle text, and
  any drug name supplied explicitly by the caller.
- Match names through one deterministic normaliser covering salt, hydrate and
  formulation suffixes, British spellings, INN/USAN aliases and salt-first word
  order, trying the exact name before any variant. The networked tiers search
  those variants in order and record which one matched.
- Attach the result to the case bundle as `hepatotoxicity_evidence`, with the
  deciding tier, the score and the provenance behind it.
- Persist a markdown artifact for the resolution when an output directory is
  supplied.
- Cache every networked answer on disk so a score never depends on the day the
  pipeline ran.

The analyst prompt reads item 6 off this block (Appendix C) and may not move a
resolved score. Where the cascade resolved nothing, the prompt falls back to
rungs that require a labelling quote or a citation in the case text.

## 6. RUCAM Analyst Agents

### Declared roster

Analysts come from a roster file, never from environment variables and never
from a fixed tuple in code. `--analysts <path>` selects a roster; omitting it
uses `config/analysts.json`. Three roster files ship:

- `config/analysts.json` - **one** analyst. This is the default, so a caller who
  passes no roster gets one analyst.
- `config/analysts.study.json` - seven analysts, the condition the measured
  retry baseline was taken in.
- `config/analysts.smoke.json` - five analysts, one per provider adapter, for the
  cheapest run that touches every transport.

Each entry declares a `key`, a `label`, a `provider`, a `model`, a
`max_output_tokens` budget (default 32000) and an optional `api_version`. The
provider is declared explicitly and is one of `openai`, `anthropic`, `google`,
`openrouter` or `deepseek`; it is never inferred from the model string. The
model name is passed to the vendor SDK as written.

`api_version` names the API surface the model is served on. Only the google
client accepts one, so declaring it on any other provider is refused rather than
ignored; unset, the vendor SDK's own default applies. It is not cosmetic: a
model can be absent from one API version and served on another, so the study
and smoke rosters both declare `api_version: "v1alpha"` on the google entry
because `gemini-3.1-pro-preview` is `404 not found for API version v1` on the
google SDK's default. Measured 2026-11-11, and again by the roster pre-flight
on 2026-11-12 under a rotated key: the same 404 both times, so it belongs to
the model rather than to a key. Clients are cached per `(provider, api_version)`, so two
google analysts on different surfaces cannot be served one another's client.
The surface belongs in the roster rather than the adapter because it is part of
the condition a score was measured in. API keys come from the environment
(`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`,
`DEEPSEEK_API_KEY`); the CLIs read a `.env` file from the directory the command
was run in, and values already exported win.
Before ingestion or any model call, every provider the run will use (the
roster's analysts, plus the ground-truth provider when masking is on) is key-
checked, and a failure names every missing variable at once.

### Per-analyst contract

The model returns one JSON object; Python renders Sections A, B and C. The
model supplies neither `total_score` nor `category`: code computes both from
the seven item scores.

**Item 5 excludes a cause unless the bundle documents it as present.** The
item asks whether another explanation is in play, not whether a test was run,
so a cause the case says nothing about is excluded. The retired rule asked for
a specific negative per cause and held that silence is not exclusion, which
needed a fresh ruling for every way a report can phrase an absence --
unquantified alcohol, an ultrasound silent on the ducts, two of three
herpesviruses tested -- and each of those split the analysts on one case while
every analyst quoted the same sentence. One principle replaced the rulings.
`CauseStatus` still records `ruled_out` apart from `not_documented` even though
the counting treats them alike: a finished run therefore stays re-scorable
under the stricter reading without calling any model again, because the
per-cause statuses carry more than the counting rule consumes.

**Item 5's score is derived**, from the Group I / Group II checklist the same
reply carries, because steps 2-5 of its printed procedure are arithmetic over
that checklist and nothing else. `g1` counts the Group I causes not documented
present and `g2` is true while neither Group II category is: `g1 = 6` with
`g2` is +2, `g1 = 6` alone is +1, 5 or 4 is 0, and 3 or fewer is -2. The
judgement stays the model's -- it decides each cause's status. Step 1's -3 rung
needs a cause to be *a highly probable explanation* of the injury, which the
eight statuses cannot express, so a claimed -3 stands wherever some cause is
documented `present` and falls through to the arithmetic when none is. A
derived score that differs from the stated one is printed beside it in Section
A, the way an R-ratio disagreement is; Sections B and C carry the derived one,
since Section C's items must sum to its total.

Each analyst must:

1. Extract clinical facts strictly from `case_bundle_json`.
2. Compute the R-ratio.
3. Determine injury pattern.
4. Apply the correct RUCAM scoring table.
5. Score all 7 RUCAM items.
6. Return the assessment as a single JSON object.

Each analyst writes two artifacts, `<key>_report.md` and
`<key>_assessment.json` (the key with `_` written as `-`). A checkpoint counts
complete only when both are present and valid. `CHECKPOINT_SCHEMA_VERSION` is 4;
a version-3 manifest is discarded rather than migrated, so every manifest
written before that version is invalidated.

### Retry budgets

Four budgets are separate and are never pooled:

- validation retries, for a reply that parsed but broke the schema (default 2);
- transient transport retries, for provider errors worth retrying (4, with
  backoff of 0.5/1/2/4 seconds plus jitter, reset by any successful call);
- one truncation escalation, which widens the output budget up to a ceiling of
  64000;
- structured-output mode downgrades along a `json_schema` -> `json_object` ->
  `text` ladder that starts at the highest mode each provider actually supports
  (`deepseek` starts at `json_object`).

The manifest records `validation_retries`, `transient_retries`,
`truncation_escalations` and `mode_downgrades` per analyst, plus the final mode.
The four counts are **cumulative across invocations**: a resumed run adds its
spend to what the earlier invocation recorded, so a retry an analyst spent before
a failure is not erased by the resume that the failure message recommends. Each
failed invocation's own block is also kept in that analyst's `attempt_history`.

## 7. Required Output Format

### SECTION A

Human-readable report with case summary, timeline, injury pattern, and scoring rationale, rendered by Python from the model's JSON object.

### SECTION B

RUCAM scoring table.

### SECTION C

Strict JSON with injury pattern, R-ratio, itemized scores, total score, and category. `total_score` and `category` are computed by code from the seven items, not supplied by the model, and item 5's score is itself derived from the Group I / Group II checklist.

## 8. Engineering Standards

- Temperature remains 0 for all configured models when supported; models that reject explicit temperature use the provider-required default.
- The analyst output budget (`max_output_tokens` in the roster) must leave room
  for the whole report on a reasoning model, where it also covers hidden
  reasoning tokens. A cut-off reply is reported as a truncation, not as a missing
  section, and the one escalation that follows it runs with a wider budget.
- `rules_version` is `RUCAM_DananBenichou1993_modified_sheet_v4`. A tag is
  retired, never reused, and the prompt itself records what each bump moved, so
  a score always carries the rules that produced it. v4 covers four changes,
  each of which can move a score: item 5's exclusion principle and its
  derivation above, and item 4's membership test and item 1's day scales
  below. Item 5's raises the item wherever the cause workup is incomplete and
  item 4's lowers it wherever a co-drug sits in the window, so a v4 total does
  **not** move one way against the published RUCAM score the ground-truth step
  reads for the same case; which of the two dominates is a property of the case.
  Projecting all four changes onto the v3 replies for the two reproducibility
  cases, 18955802 rises and 27747729 falls, so the published score bounds a v4
  total in neither direction. The frozen core is delimited by `<!-- BEGIN SHARED RUCAM CORE -->`
  and `<!-- END SHARED RUCAM CORE -->`, whose labels no longer carry a version
  suffix -- a region label that has to be bumped in lockstep with the rules tag
  buys nothing a diff of the region does not already show.
- **Item 4's membership test is the two dates and nothing else.** A co-drug is
  concomitant when it started on or before `onset_date` and was not stopped more
  than 15 days (hepatocellular) / 30 days (cholestatic/mixed) before it. Three
  readings that split the analysts are now written out: discontinuation before
  onset does not remove a co-drug, however it came to be stopped; a drug first
  started after onset is excluded on the window rather than on the
  readministration rule; and a drug the bundle names outranks a blanket "no
  medications" statement, which is evidence about home medication and not about
  the window. Readministration means stopped and then given again, so a co-drug
  continued throughout has not been readministered. Item 4's score is **not**
  derived the way item 5's is: the reply carries no structured co-drug
  checklist, only prose, so there is nothing to compute a rung from.
- **The two dates cannot see drug class, and on a same-class predecessor they
  over-penalise.** Case 27747729 is the worked instance: the patient was started
  on a heparin drip and "soon converted" to enoxaparin, the suspect drug.
  Heparin therefore started before `onset_date` and stopped well inside the
  15-day window, so it is concomitant, and the cascade scores Heparin sodium
  (DILIrank LT01426, vLess-DILI-concern) `+2`, which lands item 4 on the *known
  hepatotoxin with compatible time to onset* rung at `-2`. Two points leave the
  total for the predecessor of the same pharmacologic class and the same
  mechanism as the suspect drug -- one continuous anticoagulant exposure rather
  than a competing explanation that would exonerate enoxaparin, which is what
  item 4's penalty is for. v4 keeps the rung anyway: it is what the printed sheet
  says for those dates and that DILIrank class, and a class carve-out is not
  something a two-date test can express. It is recorded because it is systematic
  and not a one-case artifact -- any case whose suspect drug replaced a
  same-class predecessor inside the window loses the same two points. On this
  case the published score is out of reach regardless: item 3 is 0 (the patient
  is 45 with no alcohol history) and item 7 is 0 (no readministration), while
  items 1, 2, 5 and 6 are already at their maxima, so 9 is the documented
  ceiling against a published 10 that the paper asserts without an itemisation.
- Latency from a dose of the suspect drug is numbered from 1: the calendar day of
  the dose is Day 1, so an onset on the day of the dose lands on a printed rung
  of item 1 instead of falling off the sheet as day 0. Elapsed-day durations that
  are not anchored on a dose -- item 2's clock from the peak, item 4's lookback
  window -- stay elapsed and are not renumbered.
- **Three day scales meet in item 1 and none of them is the others.** A stated
  duration converts as `Day N = stated_days + 1`, so "four days after the first
  dose" is Day 5. A case bundle's own narrated day numbers count from its own
  reference, usually admission, so they convert as
  `Day N = (onset's own day - the dose's own day) + 1` and coincide with `Day N`
  only when the dose fell on the bundle's own day 1. Both appear in Appendix B
  as worked rows, because the conversion rule being correct and stated twice was
  not enough on its own: one analyst of five read "four days after initiation"
  as Day 4 while its own rationale said Day 5, and since each rung was right for
  the `onset_day` its author declared, nothing downstream could catch it. Item
  1's rung is **not** derived for the same reason -- the disagreement lives in
  `onset_day`, upstream of every field code could check it against.
- Ingestion, masking and the item 6 evidence cascade must be testable without
  live API calls.
- The DILIrank tier stays offline. The DailyMed and PubMed tiers are consulted
  only for explicitly supplied drug names, are cached on disk, and are bounded by
  an as-of date.
- The analyst set is whatever the declared roster lists; a larger roster is activated only by passing `--analysts`.
- Persist `<key>_report.md` and `<key>_assessment.json` per analyst when an output directory is supplied.
- When masking is enabled, persist a markdown artifact for the masked case bundle with a stable section layout.

## 9. Definition Of Done

A run is valid if:

- `case_bundle_json` is generated successfully
- the optional masking step preserves schema and redacts targeted RUCAM content when enabled
- `hepatotoxicity_evidence` resolves every drug it can and records the deciding
  source for each score
- every analyst in the declared roster completes Sections A, B, and C and has a
  valid `<key>_report.md` and `<key>_assessment.json`; a one-analyst roster is a
  valid run
- final JSON validates against schema
- no invented data appears in outputs
