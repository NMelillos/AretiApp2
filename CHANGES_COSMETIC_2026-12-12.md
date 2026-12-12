# AretiApp cosmetic batch - 12 December 2026

BRANCH: codex/areti-cosmetic-20261212
BASELINE: live main f0db492062783996cd0fe237837d62a13b506378.

Fresh baseline: 150 executed unittest methods, 145 PASS / 5 existing FAIL; standalone scripts 3 PASS / 4 FAIL. This matrix loads the complete _qa_em05_feedback module, which repeats 11 existing CompletionTests methods including one already-failing AST guard. Batch 1 loaded only FeedbackTests. Counts therefore include that duplicate and are compared consistently within this batch.
The unchanged failures are historical Import-UI AST guards (LatestFlows twice, CompletionTests, ButtonTests, and repeated CompletionTests); standalone failures are stale LatestBalances Mock, CNB TEMP-drive guard, Revolut protected-source hash, and Analytical protected-app hash. No baseline guard was weakened.
Supervisor clarified: unchanged baseline failures are allowed; every new failure blocks release. QA uses the existing clean environment/network/DB isolation guard and disposable local fixtures. Private evidence is outside Git at the chat workspace areti-cosmetic-20261212/results.

| Item | Status | Attempts | Files | Tests | Commit |
| --- | --- | --- | --- | --- | --- |
| C-01 | DONE | 1 | latest_import_balances.py | _qa_c01_verification_colour.py (3 PASS) | b250911 |
| C-02 | DONE | 1 | analytical_layout.py | _qa_c02_income_label_width.py (3 PASS) | C-02 commit |
| C-03 | Pending | 0 | | | |

## C-01 diagnosis before implementation
- latest_import_balances.print_document lines579-580 colours the Status cell and unavailable financial cells only when row Status is NO IMPORT/INCOMPLETE.
- The separate Verification column can contain those exact missing labels but is outside that predicate; screen_document preserves its cell attributes.
- Extend only that presentation predicate for exact Verification values NO IMPORT and INCOMPLETE; other verification values keep existing colours.
- Compact has nine existing columns and no Verification field. Characterise its unchanged output; do not invent columns or labels.

DATA SAFETY: data/schema/Setup/authentication/environment changes NO. Natalia/Tengri/Eurasian/Trend logic unchanged. No publication or deployment yet.

C-01 pre-change harness correction: compact eligibility already depends on Verification. Compare each unchanged input before/after presentation rather than incorrectly expecting identical compact financial output across different verification inputs. No application behavior changed. Exact missing Verification colour defect reproduced for both labels.

C-01 attempt 1: extended only the exact Verification label predicate. Characterisation passed before edit; both missing labels reproduced. Full baseline plus new tests gate pending.

C-01 final gate: 153 executed methods, 148 PASS / 5 unchanged legacy FAIL; standalone 3 PASS / 4 unchanged FAIL. New colour/preservation tests 3 PASS. Automatic baseline comparison: no new regression. One application predicate changed; other Verification values and compact output preserved.

## C-02 diagnosis before implementation
- analytical_layout.columns gives executive_group_ boxes width 2*label, category boxes 1.5*label and subcategories label-width.
- The top-level executive_income_charity_N boxes have no matching width rule, so they fill the wider first track and extend into reserved AI space.
- Add only that top-level selector to the existing full-Analytical group-width rule, explicitly excluding income category/subcategory boxes; leave reduced mode unchanged.
- Both Executive Summary and TB & NF report routes call the same Income/Charity renderer and layout. The app/reporting/section modules are hash-protected; no numbers, labels, callbacks or calculations change.

C-02 pre-change test construction: corrected escaped newline literals in the new test file and syntax-checked it. No application behavior had changed.

C-02 attempt 1: full-Analytical top-level Income/Charity selector added to the existing group-width block. Category/subcategory selectors excluded; reduced mode, AI reserve, monetary tracks and all app/reporting bytes remain unchanged. Two characterisations passed and missing width rule reproduced before edit.

C-02 final gate: 156 executed methods, 151 PASS / 5 unchanged FAIL; standalone 3 PASS / 4 unchanged FAIL; automatic comparison has no new regression. New C-02 tests3 PASS; EM-09/10 all5 PASS. Local Chrome fixtures using emitted production CSS independently measured both report layouts at1000/1400px: original Income label256px, corrected200px equal to group200px; all numeric x deltas0, before/after numeric x deltas0, no Income AI button. Category/subcategory and reduced mode preserved. This is local synthetic rendered CSS evidence, not production business UAT. Browser reset/timeout resolved by reconnecting to the already-created tab; no product variant. Temporary tab/server closed. Private geometry receipt: results/c02-browser-geometry.json.
