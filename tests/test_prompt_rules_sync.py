"""Guards that keep the RUCAM scoring rules identical across prompt variants.

The strict and inferring prompts each embed the full scoring sheet so that a
single file is all an analyst ever receives. That duplication is only safe while
the shared region stays byte-identical, so these tests fail loudly when one copy
is edited on its own, and when the rules drift away from the output contract the
validators enforce.
"""

from __future__ import annotations

import json
import re
from typing import get_args

from dili_rucam_agents.contracts import (
    DEFAULT_RUCAM_INFERRING_PROMPT_PATH,
    DEFAULT_RUCAM_STRICT_PROMPT_PATH,
)
from dili_rucam_agents.hepatotoxicity.dailymed import DAILYMED_SECTION_SCORES
from dili_rucam_agents.hepatotoxicity.dilirank import DILIRANK_CONCERN_SCORES
from dili_rucam_agents.validators.rucam_assessment import (
    CauseStatus,
    DataStatus,
    EvidenceRef,
    ItemFiveCauses,
    ItemScore,
    PreFlight,
    RRatioBasis,
    RucamAssessment,
)
from dili_rucam_agents.validators.rucam_json import ITEM_LEGAL_SCORES, InjuryPattern

RULES_VERSION = "RUCAM_DananBenichou1993_modified_sheet_v4"
# A tag is retired, never reused: a score still carries the rules that produced
# it, so a report tagged with one of these predates a change in those rules.
RETIRED_RULES_VERSIONS = (
    "RUCAM_DananBenichou1993_modified_sheet_v1",
    "RUCAM_DananBenichou1993_modified_sheet_v2",
    "RUCAM_DananBenichou1993_modified_sheet_v3",
)
_SHARED_CORE_RE = re.compile(
    r"<!-- BEGIN SHARED RUCAM CORE .*?<!-- END SHARED RUCAM CORE -->",
    re.DOTALL,
)
_PROMPT_PATHS = (
    DEFAULT_RUCAM_STRICT_PROMPT_PATH,
    DEFAULT_RUCAM_INFERRING_PROMPT_PATH,
)


def _prompt_texts() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in _PROMPT_PATHS}


def _shared_cores() -> dict[str, str]:
    cores = {}
    for name, text in _prompt_texts().items():
        matches = _SHARED_CORE_RE.findall(text)
        assert len(matches) == 1, f"{name} must hold exactly one shared core region"
        cores[name] = matches[0]
    return cores


def test_shared_rules_core_is_byte_identical_across_prompt_variants():
    cores = _shared_cores()

    assert len(set(cores.values())) == 1, (
        "The shared RUCAM core drifted between prompt variants. Edit the region in "
        "every prompt together, not one file at a time."
    )


def test_both_prompts_pin_the_same_rules_version():
    for name, text in _prompt_texts().items():
        assert f"rules_version: **{RULES_VERSION}**" in text, name
        assert f'"rules_version": "{RULES_VERSION}"' in text, name
        # A second, competing version tag is what made v1 unreproducible.
        assert "RUCAM_ULN_LiverTox_v1" not in text, name
        for retired in RETIRED_RULES_VERSIONS:
            assert retired not in text, f"{name} still mentions {retired}"


def test_r_ratio_boundaries_are_stated_once_and_without_contradiction():
    """R = 2.00 and R = 5.00 must land in exactly one pattern per prompt."""
    for name, text in _prompt_texts().items():
        assert "| R >= 5.00 | Hepatocellular |" in text, name
        assert "| 2.00 < R < 5.00 | Mixed |" in text, name
        assert "| R <= 2.00 | Cholestatic |" in text, name
        for contradiction in (
            "Hepatocellular: R > 5.0",
            "Cholestatic: R < 2.0",
            "Mixed: R = 2.0",
            "**R ≥ 5** → Hepatocellular",
            "**R ≤ 2** → Cholestatic",
        ):
            assert contradiction not in text, f"{name} still states {contradiction!r}"


def _output_region(text: str) -> str:
    """Everything after the frozen core: the model-facing contract and workflow."""
    return text.split("<!-- END SHARED RUCAM CORE -->", 1)[1]


def _requested_object(text: str) -> dict:
    blocks = re.findall(r"```json\n(.*?)\n```", text, re.DOTALL)
    assert len(blocks) == 1, "exactly one requested-object template"
    return json.loads(blocks[0])


def test_section_c_template_matches_the_assessment_schema():
    """The object the prompts request is the object RucamAssessment accepts."""
    item_fields = set(ItemScore.model_fields)
    for name, text in _prompt_texts().items():
        template = _requested_object(text)

        assert set(template) == set(RucamAssessment.model_fields), name
        # Enumerated placeholders must list exactly the values the schema accepts.
        def options(value: str) -> set[str]:
            return {part.strip() for part in value.split("|")}

        assert options(template["injury_pattern"]) == set(
            get_args(InjuryPattern)
        ), name
        for field, status in template["item_5_causes"].items():
            if field != "g1":
                assert options(status) == {s.value for s in CauseStatus}, name
        for item in ITEM_LEGAL_SCORES:
            assert options(template[item]["data_status"]) == {
                s.value for s in DataStatus
            }, name
        # Every placeholder number must itself satisfy the schema's bound for its
        # field (ALP and both ULNs are gt=0), or copying the shape is rejected.
        for field, value in template["r_ratio_basis"].items():
            bounds = {
                type(meta).__name__: getattr(meta, type(meta).__name__.lower())
                for meta in RRatioBasis.model_fields[field].metadata
            }
            if "Ge" in bounds:
                assert value >= bounds["Ge"], f"{name}: {field}"
            if "Gt" in bounds:
                assert value > bounds["Gt"], f"{name}: {field}"
            assert bounds, f"{name}: {field} has no declared bound"
        RRatioBasis.model_validate(template["r_ratio_basis"])
        assert set(template["pre_flight"]) == set(PreFlight.model_fields), name
        assert set(template["item_5_causes"]) == set(ItemFiveCauses.model_fields), name
        assert set(template["r_ratio_basis"]) == set(RRatioBasis.model_fields), name
        for item in ITEM_LEGAL_SCORES:
            assert set(template[item]) == item_fields, f"{name}: {item}"
            (quote,) = template[item]["evidence"]
            # The model never certifies a quote; code does.
            assert set(quote) == set(EvidenceRef.model_fields) - {"verified"}, name

        # The rules tag is a constant the renderer supplies, not a model field.
        assert f"rules_version: **{RULES_VERSION}**" in text, name
        assert "rules_version" not in template, name


def test_prompts_no_longer_ask_for_a_total_or_a_category():
    """Code sums the items and derives the category; the model supplies neither."""
    for name, text in _prompt_texts().items():
        region = _output_region(text)
        template = _requested_object(text)
        for computed in ("total_score", "category"):
            assert computed not in template, f"{name} requests {computed}"
        assert '"total_score"' not in region, name
        assert '"category"' not in region, name
        assert "## SECTION A" not in region, name
        assert "## SECTION B" not in region, name
        assert "## SECTION C" not in region, name
        assert "Produce **three sections**" not in region, name
        # The core still says the contract needs three sections; this sentence is
        # the only thing that supersedes it, so its absence must fail loudly.
        assert (
            "This section is the whole output contract. It supersedes every "
            "instruction above\nabout how to emit the report, including any "
            "statement that the contract requires\nthree sections: emit no "
            "headings, no table and no `notes` array."
        ) in region, name
        for bridge in (
            'Wherever the rules above say "SECTION A"',
            "put it in the `inference_note` of the item concerned",
            'they say "SECTION B" or "SECTION C"',
        ):
            assert bridge in region, f"{name} lost the mapping clause {bridge!r}"


def test_pre_flight_check_covers_the_item_6_source():
    for name, text in _prompt_texts().items():
        assert "answer all eleven lines" in text, name
        assert "ten-line" not in text, name
        assert "6. Item 6 `tier` and `score` as read from the evidence block" in text, name
        template = _requested_object(text)
        # One numbered line per structured pre-flight answer, item 6 included.
        assert len(template["pre_flight"]) == 11, name
        assert "item_6_source" in template["pre_flight"], name
        numbered = re.findall(
            r"^(\d+)\. ", text.split("## 4. Pre-flight check", 1)[1], re.MULTILINE
        )
        assert numbered == [str(n) for n in range(1, 12)], name


def test_every_scoring_item_declares_its_allowed_values():
    """D8 is what stops an analyst inventing an off-sheet score."""
    for name, text in _prompt_texts().items():
        for item in ITEM_LEGAL_SCORES:
            assert f"| {item} |" in text, f"{name} omits {item} from the D8 table"


def test_d8_table_matches_the_code_constant():
    """D8 stays literal text; this fails when it and ITEM_LEGAL_SCORES drift."""
    row = re.compile(r"^\| (\w+) \| ([+\-\d, ]+) \|$", re.MULTILINE)
    for name, text in _prompt_texts().items():
        d8 = text.split("### D8 -- Allowed score per item", 1)[1].split("###", 1)[0]
        documented = {
            item: frozenset(int(v) for v in values.split(","))
            for item, values in row.findall(d8)
        }
        assert documented == ITEM_LEGAL_SCORES, name


def test_boundary_conventions_and_worked_cases_are_present():
    for name, text in _prompt_texts().items():
        for convention in (f"### D{index} --" for index in range(1, 9)):
            assert convention in text, f"{name} omits {convention}"
        assert "APPENDIX B -- WORKED BOUNDARY CASES" in text, name
        # The boundary case that motivated v2: a 50% fall on day 8 exactly.
        assert "day 8 <= 8 -> **+3**" in text, name
        assert "day 9 > 8 -> **+2**" in text, name


def test_latency_days_are_numbered_from_the_dose_day():
    """Day 1 is the day of the dose, so a same-day onset lands on a rung.

    Under the former day-0 anchor, an onset hours after the dose computed to
    day 0, which appears on no printed rung of item 1. Analysts split 0/+1/+2
    on one such case, and the ones scoring 0 said so: day 0 matched no row.
    Numbering latency from 1 closes that gap. The lowercase `days` durations of
    items 2 and 4 are anchored on the peak and on `onset_date`, not on a dose,
    so this rule deliberately leaves them alone.
    """

    for name, text in _prompt_texts().items():
        assert "is numbered from 1. The calendar day" in text, name
        assert "of the dose is Day 1**" in text, name
        assert "`Day = (later_date - earlier_date) + 1`" in text, name
        assert "There is no day 0" in text, name
        for rung in ("| Day 5-90 |", "| Day 1-15 |", "| Day 1-90 |"):
            assert rung in text, f"{name} omits the {rung} rung of item 1"
        # The same-day onset that motivated the change, on both treatment rows.
        assert "`onset_day` = 1, inside Day 1-4 -> **+1**" in text, name
        assert "`onset_day` = 1, inside Day 1-15 -> **+2**" in text, name
        # Item 2 keeps its elapsed clock from the peak.
        assert "`days(t) = t - t0`" in text, name
        # The Day number is printed, so a run can be audited for it.
        assert "`onset_day = N`" in text, name


def test_percentage_fall_formula_is_anchored_to_the_peak_to_uln_distance():
    for name, text in _prompt_texts().items():
        assert "percent_fall(t) = (peak - value(t)) / (peak - ULN) * 100" in text, name


def test_alt_has_a_default_uln_because_the_r_ratio_needs_one():
    """v1 forbade a guessed ALT ULN without ever supplying a default."""
    for name, text in _prompt_texts().items():
        assert "| ALT | 33 U/L | 25 U/L | 40 U/L |" in text, name


def test_strict_prompt_forbids_qualitative_inference():
    strict = DEFAULT_RUCAM_STRICT_PROMPT_PATH.read_text(encoding="utf-8")

    assert "# SCORING MODE -- STRICT (no qualitative inference)" in strict
    assert "Course inferred from qualitative description" not in strict


def test_inferring_prompt_bounds_its_inferences():
    inferring = DEFAULT_RUCAM_INFERRING_PROMPT_PATH.read_text(encoding="utf-8")

    assert "# SCORING MODE -- INFERRING (bounded qualitative inference)" in inferring
    assert "**Never** infer +3." in inferring
    assert "Course inferred from qualitative description" in inferring


def test_item_6_defers_to_the_evidence_cascade():
    """Item 6 was the one rung an analyst could answer from model memory."""

    for name, text in _prompt_texts().items():
        assert "## APPENDIX C -- THE ITEM 6 EVIDENCE BLOCK" in text, name
        for heading in (
            "### C.1 What the block is",
            "### C.2 Matching an entry to your suspect drug",
            "### C.3 How each source maps to points",
            "### C.4 Fallback rungs",
        ):
            assert heading in text, f"{name} omits {heading}"
        assert "**Do not answer this item from memory.**" in text, name
        assert "`case_bundle_json.hepatotoxicity_evidence`" in text, name
        for tier in (
            "dilirank_v2",
            "dailymed_label",
            "pubmed_case_reports",
            "unresolved",
        ):
            assert tier in text, f"{name} omits tier {tier}"
        # The retired rung let the analyst award +1 from recall alone.
        assert "established in the published literature to" not in text, name


def test_prompt_score_tables_match_the_resolver_constants():
    """A mapping change in code must be mirrored in the prompt, and vice versa."""

    concern_row = re.compile(r"^\| (v\w+-DILI-concern|Ambiguous-DILI-concern) \| \*\*([+-]?\d)\*\* \|$", re.MULTILINE)
    section_row = re.compile(r"^\| (Boxed warning|Warnings & precautions|Adverse reactions) \| \*\*([+-]?\d)\*\* \|$", re.MULTILINE)
    section_keys = {
        "Boxed warning": "boxed_warning",
        "Warnings & precautions": "warnings_and_precautions",
        "Adverse reactions": "adverse_reactions",
    }

    for name, text in _prompt_texts().items():
        documented_concerns = {
            concern.lower(): int(points) for concern, points in concern_row.findall(text)
        }
        assert documented_concerns == dict(DILIRANK_CONCERN_SCORES), name

        documented_sections = {
            section_keys[label]: int(points) for label, points in section_row.findall(text)
        }
        assert documented_sections == dict(DAILYMED_SECTION_SCORES), name



def test_the_version_note_says_what_v4_moved():
    """A tag only buys attribution if the prompt says what changed under it."""
    for name, text in _prompt_texts().items():
        assert "v4 differs from v3 in four places" in text, name
        assert "is not comparable with a v4 score" in text, name


def test_item_4_states_the_whole_membership_test():
    """Two readings of one discontinued co-drug split five analysts 2-3.

    On case 27747729 the suspect drug was enoxaparin and the co-drug a heparin
    drip stopped when the enoxaparin began, four days before onset. Two analysts
    applied the printed window -- stopped well inside 15 days, so concomitant --
    and scored -2 for a known hepatotoxic co-drug. Two reasoned that heparin had
    been discontinued and was therefore not concomitant at all, and scored 0.
    Three of the five quoted "he had taken no medications" over a drip the same
    bundle describes being given, which is a statement about home medication
    before admission and not about the lookback window.

    The two dates were always the whole test. They were just not written as the
    whole test, and nothing in the sheet told an analyst which way either
    reading goes.
    """
    for name, text in _prompt_texts().items():
        assert "Those two dates are the whole membership test." in text, name
        assert "**Discontinuation before onset does not remove a co-drug.**" in text, name
        assert (
            "**A drug first started after `onset_date` is not a concomitant "
            "drug at all.**"
        ) in text, name
        assert "**A named drug outranks a blanket negative.**" in text, name
        # Continuation is not readministration, so it does not clear a co-drug.
        assert (
            "a co-drug that was never stopped has not been\n  readministered"
        ) in text, name


def test_appendix_b_resolves_the_item_4_boundaries():
    for name, text in _prompt_texts().items():
        appendix_b = text.split("## APPENDIX B", 1)[1].split("## APPENDIX C", 1)[0]
        for row in (
            "stopped 4 days before onset, <= 15 -> concomitant",
            "item 4 = **-2**, not 0",
            "the blanket statement does not remove it",
            "outside the window -> not concomitant",
            "not readministered -> stays in consideration",
        ):
            assert row in appendix_b, f"{name} omits the item 4 row {row!r}"


def test_item_5_excludes_a_cause_nothing_reports_as_present():
    """One principle, in place of a ruling per shape of sentence.

    v3 asked for a specific negative per cause and held that silence is not
    exclusion. That needed a fresh ruling for every way a case report can
    phrase the absence of a cause: "no history of alcohol abuse" with no intake
    figure, an abdominal ultrasound reporting vessel patency and steatosis but
    silent on the ducts, two of three herpesviruses tested. Each of those split
    the analysts on the run of 2026-11-12, and in every instance the analysts
    who disagreed had quoted the same sentence, so none of it was about
    reading the case. The item asks whether another explanation is in play, so
    only a positive answers it.
    """
    for name, text in _prompt_texts().items():
        assert (
            "**A cause is excluded unless the case bundle documents it as "
            "present.**"
        ) in text, name
        assert "Only a positive blocks exclusion." in text, name
        assert "| # | Cause | Counts as present when the bundle reports |" in text, name
        assert "Count one for each that is **not** present" in text, name
        assert (
            "`g2` be true when neither Group II category is\ndocumented present"
        ) in text, name
        # The retired rule must be gone from both prompts, not just one.
        assert (
            'A cause counts as "ruled out" only when the case bundle contains a '
            "specific"
        ) not in text, name
        assert "Counts as ruled out when the bundle reports" not in text, name


def test_appendix_b_resolves_the_item_5_sentence_shapes():
    for name, text in _prompt_texts().items():
        appendix_b = text.split("## APPENDIX B", 1)[1].split("## APPENDIX C", 1)[0]
        for row in (
            "row 5 not present -> excluded (item 3 still scores 0)",
            "nothing reports obstruction -> row 4 excluded",
            "neither present -> II(b) excluded",
            "considered is not present -> excluded",
            "II(a) present -> `g2` false",
            "none reported present -> g1 = 6",
        ):
            assert row in appendix_b, f"{name} omits the item 5 row {row!r}"
        # The rows that stated the retired counting are gone.
        assert "g1 = 3 -> **-2**" not in appendix_b, name
        assert "g1 = 6, g2 false -> **+1**" not in appendix_b, name


def test_item_3_still_wants_a_quantified_alcohol_intake():
    """The two items read one sentence in opposite directions, deliberately.

    "No history of alcohol abuse" excludes item 5's Group I row 5, because
    nothing reports alcohol as present. It still scores 0 on item 3's alcohol
    sub-item, because that rung needs intake at or above a threshold and this
    sentence gives no figure. A reader who harmonises the two has broken one
    of them.
    """
    for name, text in _prompt_texts().items():
        assert (
            '| "Moderate social drinking", unquantified | threshold not shown '
            "-> **0** for the alcohol sub-item |"
        ) in text, name
        assert (
            "| Alcoholism | intake at or above the item-3 threshold, or "
            "alcoholic liver disease diagnosed |"
        ) in text, name


def test_a_stated_latency_duration_converts_to_the_next_day_number():
    """Day N = stated_days + 1, in the phrasing a case report actually uses.

    The conversion rule was already in D2 and already correct. On case
    27747729 one analyst of five still read "four days after initiation of
    enoxaparin" as Day 4 and scored +1, where the other four read Day 5 and
    scored +2 -- and both rungs are right for the `onset_day` each declared,
    so nothing downstream could have caught it. Its own rationale had said
    Day 5 one sentence earlier.

    What was missing was a worked row. Appendix B covered two dates, a sub-day
    interval and bare Day numbers, but not a stated whole-day interval, which
    is how most case reports give latency.
    """
    for name, text in _prompt_texts().items():
        assert "`Day N = stated_days + 1`" in text, name
        assert 'is **Day 5, not Day 4**' in text, name
        assert "always one higher" in text, name


def test_the_bundles_own_day_numbers_are_not_latency_day_numbers():
    """The scale the analysts actually reasoned on, and never declared.

    Every analyst on case 27747729 wrote its anchor in the bundle's own terms
    ("first enoxaparin dose on case report day 1"). The two scales coincided
    there, because the dose fell on the bundle's day 1, so nothing in the run
    exposed the conflation -- but it is one rung wide as soon as a dose lands
    on any later narrated day.
    """
    for name, text in _prompt_texts().items():
        assert (
            "**The case bundle's own day numbers are not `Day N`.**" in text
        ), name
        assert "`Day N = (onset's own day - the dose's own day) + 1`" in text, name
        assert "coincide only when the dose fell on the bundle's own day 1" in text, name


def test_appendix_b_resolves_the_stated_interval_boundary():
    for name, text in _prompt_texts().items():
        appendix_b = text.split("## APPENDIX B", 1)[1].split("## APPENDIX C", 1)[0]
        for row in (
            "`onset_day` = 4 + 1 = 5, inside Day 5-90 -> **+2**",
            "`onset_day` = 3 + 1 = 4, inside Day 1-4 -> **+1**",
            "`onset_day` = (6 - 3) + 1 = 4, never Day 6",
        ):
            assert row in appendix_b, f"{name} omits the item 1 row {row!r}"
