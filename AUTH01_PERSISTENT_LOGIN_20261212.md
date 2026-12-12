# AUTH-01 persistent login — 12 December 2026

Branch: `codex/areti-persistent-login-20261212`  
Baseline: `4f5775213559e922e3142b98a047c02f94f656a3`  
Disposition: implemented, verified locally, ready for supervisor review. Feature push only; main and production must remain unchanged pending GO.

## Confirmed root cause

Both login gates trusted only independent Streamlit session_state booleans. Successful authentication established no browser credential, and logout cleared only session fields. Refresh, a fresh WebSocket session, discarded tabs and server replacement therefore lost login authority. This was characterised before implementation: five original-policy/logout tests passed, while fresh-session restoration reproduced the defect.

## Design

A password-validated login now issues a server-verified HMAC-SHA256 token containing version, username, scope, issued-at and expiry. Expiry is exactly 43,200 seconds after issue and never slides. Strict canonical claims, bounded input, constant-time MAC comparison and the original username policy reject malformed, tampered, future, expired and wrong-scope tokens. Bare authenticated flags and mutable display identities cannot establish authority.

Main and third use separate host-only cookies, session fields, domain-separated signing keys and logout channels. Keys are deterministically derived with PBKDF2-HMAC-SHA256 from each scope's existing configured username/password/hash/salt; public fallback constants never supply signing secrets. Changing any configured credential input invalidates that scope's tokens, including tokens cached in active sessions. The other scope remains independent. Existing password validators, hashing, normalisation, retired-candidate policy and constants are unchanged.

Cookies use `__Host-` names, Secure, SameSite=Strict, Path=/, no Domain, and Max-Age equal to remaining absolute lifetime. The server reads st.context.cookies. Because this snapshot is read-only, JavaScript writes/deletes the cookie and reloads; pending operations stop before protected content. Sign-out immediately clears scoped server authority, deletes the scoped browser cookie and signals other tabs to reload. Timers, focus/pageshow and cookie-presence checks cover idle expiry and cross-tab logout. Tokens never enter URLs, visible page text or application logs; password/hash/key material never enters browser scripts.

A names-only Render audit confirmed the existing main hash/salt and third password configuration. No secret values were read, no new environment variable is required and no production configuration changed.

## Changed files

- `auth.py`: narrow integration at the two successful-login branches, gates and sign-out functions.
- `persistent_login.py`: signed-token validation and scoped cookie lifecycle.
- `_qa_auth01_characterisation.py`: five original-policy/logout and protected-source characterisation tests, established before implementation.
- `_qa_auth01_persistence.py`: seventeen persistence/security tests.
- `_qa_auth01_support.py`: isolated, password-verified synthetic fixtures; requires the QA isolation guard.
- `_qa_post_import_message.py`, `_qa_balance_cnb_report.py`, `_qa_sapphire_association.py`: replace obsolete bare-flag/display-identity fixture injection with signed synthetic identities. All existing financial, consent and read-only assertions remain.
- This report.

No app.py, parser, financial, report, categorisation, database/schema, Setup, requirements or Render source/configuration changes. Protected-source fingerprints and original credential-policy AST checks passed.

## Verification versus fresh baseline

| Gate | Baseline | Final |
| --- | --- | --- |
| Executed test methods | 159 | 181 |
| Passed methods | 154 | 176 |
| Existing failed methods | 5 | 5, identical names |
| New AUTH-01 tests | — | 22/22 PASS |
| Standalone scripts | 3 PASS / 4 FAIL | 3 PASS / 4 unchanged FAIL |
| New regressions | — | 0 |

The full baseline matrix includes the master _qa set, MemoryTests, EM-02/03/04/05/06/07/08/09/10 and C-01/02/03. Counts retain inherited/repeated methods consistently. The five existing failures are historical import-branch AST guards in LatestFlows (two), CompletionTests, ButtonTests and the inherited EM-05 case. Existing standalone failures remain the old latest-balances Mockexpander mismatch, CNB E-drive TEMP guard, Revolut historical source guard and analytical-width reduced-source guard. No failing assertion was weakened.

New tests cover fresh-session restoration, exact expiry, malformed/tampered/future/expired tokens, signed malformed claims, bidirectional scope isolation, scoped logout with stale cookie snapshots, password/hash/salt/username rotation, independent scope keys, restart stability, no sliding expiry, cookie attributes, fail-closed missing secrets/context, invalid credentials, signed identity integrity, and absence of secrets in URLs, visible messages and logs. Syntax/source checks and git diff --check passed.

Actual Chrome browser acceptance against an isolated localhost Streamlit 1.61.1 process with random synthetic credentials passed: refresh, URL/page change, fresh replacement tab, both scope boundaries, separate third login, main logout preserving third, cross-tab logout, both scopes surviving a backend restart, main password rotation invalidating main while preserving third, and final logout/cleanup. No production login or financial import was performed. Tab discard was represented by replacing the tab with a fresh session; no browser discard API was available. Redeploy persistence was represented by a full backend process restart with identical secret configuration. Absolute expiry was tested with controlled time rather than waiting twelve hours.

Anti-loop: attempt one passed all initial 21 new tests but exposed one obsolete Sapphire fixture that changed only login_user. Attempt two changed that fixture to a genuinely different verified synthetic identity and added an identity-tampering test; production implementation remained unchanged. Final gate has zero new regressions. No third attempt.

Evidence retained outside the repository in the chat workspace: `areti-persistent-login-20261212/results/baseline.json`, `final_gate.json`, `final_gate-comparison.json`, per-module logs and `browser-acceptance.json`. Test servers stopped, synthetic browser cookies cleared and owned test tabs closed.

## Limitations

Streamlit's supported server API exposes cookies read-only. The cookie writer therefore uses st.html JavaScript and cannot set HttpOnly. The signed bearer is opaque to the UI but its base64 claims are not encrypted; same-origin malicious JavaScript could steal it. HMAC prevents forgery, not bearer theft. JavaScript and first-party cookies are required; blocked writes fail closed with a generic message. A successful old in-memory session requires one fresh sign-in after upgrade.

Tokens are stateless: browser logout clears that browser's persistence and other tabs; it cannot revoke an already copied bearer in another browser. Password rotation revokes all tokens for the scope. A server-side revocation store would require scope beyond this no-schema change. Production HTTPS deployment acceptance remains pending review/release.

References: [Streamlit context](https://docs.streamlit.io/1.61.0/develop/api-reference/caching-and-state/st.context), [Streamlit HTML](https://docs.streamlit.io/1.61.0/develop/api-reference/text/st.html), [cookie attributes and HttpOnly](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie).

## Release boundary

Push this focused feature branch for review, then WAIT for explicit GO. Do not fast-forward main, deploy, alter authentication/environment settings or touch production data during this batch's review stage.
