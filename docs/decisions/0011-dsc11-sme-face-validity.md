# DR-0011: DSC-11 SME face validity for the MVP

| Field | Value |
|---|---|
| Spec references | §12.4 DSC-11; §12.5 (M3 exit: "DSC-11 judged or recorded as a deviation"); §2.4 C-14; §2.5 A-05; §15 OD-05; REC-12 |
| Issues | #241 (this record). Origin: DR-0010 M3-08 |
| Date | 2026-12-08 |
| Status | **Proposed** (accepted when the PR that adds it is merged; the product owner decides between the options below) |
| Supersedes | Nothing. It closes DR-0010's "DSC-11 not run" |

## Context

DSC-11 asks for face validity by people who know the work: **at least 2 of 3 SMEs judge at least 4 of 5 charts
plausible** (spec §12.4, [SA], R05 §7.5.3). The five charts are the time-distance exports of the web app (`whatif`
and `replay`).

The project has no SME panel and cannot get one by the usual route. C-14 forbids requests to Indian Railways, CRIS
or the division; A-05 says an informal SME (for example a retired controller) *may* be available, and OD-05 was
decided without a rule owner (DR-0003). At M2 the criterion was therefore **not run** (DR-0010), and the evidence
is two internal reviews by the project team: [M1 round 1](../review/m1-face-validity.md) (findings FV-01 to FV-06)
and [M2 round 2](../review/m2-face-validity.md) (five charts: three real days and two disruption scenarios, FV-01 to
FV-06 re-checked, #171). Spec §12.5 lets M3 close the criterion either by judging it or by recording it as an MVP
deviation.

## Options

### (a) An SME panel

Two or three serving or retired controllers judge five charts (the `whatif` and `replay` exports) as plausible or not.

- **For:** it is the criterion as written, and the only evidence that the DSS reads as a controller would expect.
- **Against:** the project has no named panel, no channel to one that respects C-14, and no budget or date for the
  sessions. The result would depend on people the project cannot yet reach. It would delay the M3 exit review.
- **What it needs:** the product owner (or the course supervisor) names the panel; the project prepares the five
  charts as a packet (SVG + one page of context each, no departmental data beyond the public dataset) and a one-page
  answer sheet (plausible / not plausible, and why); the answers are recorded in a review note next to the M2 one.

### (b) A product-owner decision: DSC-11 is an MVP deviation

DSC-11 is recorded as **not run, an accepted MVP deviation**, with the internal reviews as the evidence, and moves to
M5 (the controller user study) where real controllers are in scope.

- **For:** it matches the project's situation (a learning prototype with the public KTV-PSA dataset and no access to
  controllers) and keeps the M3 exit review on the DSS-benefit work that M3 exists for. The spec already allows it
  (§12.5).
- **Against:** the claim "the charts are plausible" rests on the team's own judgement, which is weaker than an outside
  one. The deviation must be reported wherever the demo is presented.
- **What it needs:** this record accepted; the DSC report states DSC-11 accordingly; the M5 user-study plan lists a
  face-validity round with controllers.

## Recommendation

**Option (b).** The criterion needs people the project cannot reach under C-14, and there is no date or named panel
to schedule. The internal reviews (M1, M2 round 2) already found and tracked the face-validity problems (FV-01 to
FV-06), and the charts of the M3 scenarios can be reviewed the same way. Option (a) stays open: if the product
owner names a panel at any time, run it and supersede this record with the result.

## Decision

**To be given by the product owner.** If (b) is chosen, accepting this record is the decision, and
`raildss_orchestrator.dsc.DEVIATIONS` gains a `DSC-11` entry that points here (the report then lists it as a
deviation accepted). Until then the DSC report states DSC-11 as **not run, with the deviation proposed in DR-0011**.

## Consequences

- With (b): the M3 exit criterion "DSC-11 judged or recorded as a deviation" is met by this record. M5 carries the
  face-validity round with controllers.
- With (a): the M3 exit review waits for the panel's answers, or records the criterion as not run again if they
  do not arrive.
- Either way the evidence on file stays the two internal reviews, which are not an SME panel and are not reported
  as one.
