# AretiApp cosmetic batch - 12 December 2026

BRANCH: `codex/areti-cosmetic-20261212`
BASELINE: live main `f0db492062783996cd0fe237837d62a13b506378`.

BASELINE TESTS: **145 PASS / 5 FAIL**, 150 executed unittest methods.
FINAL TESTS: **154 PASS / 5 unchanged FAIL**, 159 executed unittest methods.
Standalone scripts: unchanged **3 PASS / 4 FAIL**.
New cosmetic tests: **9 PASS**. Existing EM-04/09/10: **9 PASS**.
Automatic comparison: **no new regressions**. Syntax checks for all five changed Python files and diff checks passed.

The supervisor explicitly allowed unchanged baseline failures and prohibited every new failure. This fresh matrix loads the complete `_qa_em05_feedback` module, repeating eleven existing CompletionTests methods including one already-failing AST guard. Batch 1 loaded only FeedbackTests. The additional repeated legacy failure is not a new product regression; baseline and final counts use the same loader and include repetitions.

| Item | Status | Attempts | Application file | New tests | Commit |
| --- | --- | --- | --- | --- | --- |
| C-01 | DONE | 1 | latest_import_balances.py | 3 in _qa_c01_verification_colour.py | b250911 |
| C-02 | DONE, local rendered geometry verified | 1 | analytical_layout.py | 3 in _qa_c02_income_label_width.py | 71c3961 |
| C-03 | DONE | 1 | latest_import_balances.py | 3 in _qa_c03_incomplete_summary.py | HEAD (C-03 commit) |

## C-01 diagnosis and verification
- `print_document` coloured Status and unavailable financial cells, but omitted exact missing labels in the separate Verification column; screen rendering preserves those cell attributes.
- Before the edit, preservation characterisations passed and both NO IMPORT and INCOMPLETE Verification labels reproduced the missing red class.
- One presentation predicate now gives those exact Verification values the existing red attention class. Other verification values keep their existing colour.
- Compact has nine existing columns and no Verification field. Tests verify unchanged compact output, columns, eligibility-dependent values, totals and inputs; no column or label was added.
- Three new tests passed. Per-item full gate: 148 PASS / 5 unchanged FAIL, plus the same standalone results.

## C-02 diagnosis and verification
- `analytical_layout.columns` gave Reporting Groups boxes a width of 2*label, category boxes 1.5*label and subcategories label-width.
- Top-level `executive_income_charity_N` boxes lacked the matching group-width rule, so they filled the wider first track and extended into reserved AI space.
- The full-Analytical selector now shares the existing group-width block. Explicit category/subcategory exclusions retain their widths; reduced mode is unchanged.
- Both Executive Summary and TB & NF routes call the shared renderer. App, reporting and balance-section bytes are protected and unchanged; EM-09 minimum AI width/nowrap and EM-10 numeric grid are retained.
- Three new tests and EM-09/10 passed. Per-item full gate: 151 PASS / 5 unchanged FAIL, plus unchanged standalone results.

Local browser proof uses synthetic DOM fixtures with the actual emitted production CSS, not production business data. Chrome measured both report layouts at 1000px and 1400px: original Income label 256px; corrected Income label 200px, equal to Reporting Groups 200px. All corresponding numeric-column x deltas were zero; numeric positions before/after were unchanged; Income had no AI control. Four geometry cases passed. This is local rendered-CSS acceptance, not live financial UAT.

## C-03 diagnosis and verification
- `screen_document` replaces the initial Grand Total summary when report rows are supplied.
- Its replacement coloured NOT AVAILABLE only when the NO IMPORT count was nonzero. An INCOMPLETE-only excluded set had count zero and lost the red span.
- One display condition now recognises either exact missing Status among the unchanged excluded rows. Counts, notes, value selection, totals and eligibility are unchanged.
- Characterisations for NO IMPORT, available totals, existing print/compact handling and unrelated unavailable causes passed before editing. The missing sticky colour reproduced for one and multiple INCOMPLETE accounts.
- Three new tests passed. This item's full gate is the final cumulative gate: 154 PASS / 5 unchanged FAIL, with no new regression. No separate identical broad rerun was performed.

## Baseline failures retained

Five executed unittest failures remain the same:
- Latest Balance Flows: inherited BalanceTests and FlowDisplayTests `test_only_import_ui_branch_changed` (two failures).
- Post Import Message: CompletionTests `test_only_import_ui_branch_changed`.
- Import Button State: ButtonTests `test_only_import_ui_branch_changed`.
- The complete EM-05 feedback module repeats the same CompletionTests failure once.

Four standalone failures remain unchanged: Latest Import Balances stale Mock expander; CNB import TEMP-drive-E guard; Revolut Business protected-source hash guard; Analytical Widths protected-app hash guard. Their blocked later coverage is not claimed passed. Standalone PASS: Memory Subcategory, Income/Charity, Report Formatting. No existing guard was weakened.

Existing Sapphire, CNB, Fifth Third, memory, identity, duplicate and report tests retained their baseline outcomes. The three original CNB files still satisfy the eighteen-row contract. Private originals were not copied into Git.

## Attempts and evidence

Each application item used one implementation attempt. New test construction issues were corrected before behavior edits: C-01 compact comparisons now preserve each distinct verification-dependent input; C-02 newline escaping was syntax-checked. An initial browser reset/timeout was resolved by reconnecting to the already-created local fixture tab, without an application variant. The temporary browser tab and local-only static server were closed.

Private QA matrices/logs and browser proof are retained in the chat workspace `areti-cosmetic-20261212/results/`: baseline.json, c01_gate-comparison.json, c02_gate-comparison.json, final_gate-comparison.json and c02-browser-geometry.json. Each item was characterised and reproduced before its targeted edit; its full baseline gate completed before the next item started.

## Safety and release boundary

Only two product modules changed: two HTML colour predicates in latest_import_balances.py and the scoped full-Analytical selector in analytical_layout.py. Three new test files and this report complete the batch. No existing signatures, functions, columns, labels or calculations were deleted or renamed.

DATA SAFETY: production financial data modified NO | imports NO | SQL writes NO | schema changes NO | Setup changes NO | authentication changes NO | environment/configuration changes NO | reviewed/SPLIT touched NO. QA used the existing network/database isolation guard and disposable local fixtures only. Old work and Sapphire evidence were not written.

Natalia, Tengri, incomplete Eurasian totals and Trend items remain untouched. App, DB persistence, parsers, classification, financial conversion, reporting calculations and render.yaml have no batch diff.

Release is authorised after this clean comparison: publish the feature branch, fast-forward main to its exact HEAD, and monitor the resulting automatic deploy. Preflight confirmed main/live f0db492 and Auto-Deploy ON. Do not change that setting or trigger another deploy. Actual post-publication SHA, deploy ID/time, live/build identity and HTTP/health results will be recorded outside Git in the chat workspace `areti-cosmetic-20261212/deployment-receipt.json`; this pre-publication report alone does not claim LIVE status.
