# v0.99.168 development validation, 17 December 2026

**Unpublished. No live grants activated.** Candidate 13edf013da5e4af2e7a38da1eadf9e5c08b522fd
follows the [Overview candidate](RELEASE_0_99_167.md). The [development contract](DEVELOPMENT.md)
describes the trust boundaries, prerequisites and live guest check.

## Windows evidence

- The in-progress isolated run on Python 3.14.7 passed 4,955 tests, skipped 7 and
  failed 7 in 917.27 seconds. The failure IDs exactly match the unchanged base and
  the Overview run. Four Windows AppContainer identities, two junction fixtures
  and a private desktop could not be created in this process. No checks were waived.
  The run overlapped final changes. A full green run against the exact release
  commit remains mandatory.
- A focused run passed 633 tests including documentation, golden pages, worker,
  execution contracts, release checks, usage and the development tests. A second
  overlapping selection passed 232 including the final settings, access-policy
  and steering checks. Do not add these counts.
- The synthetic provider exercised authenticated desktop HTTP and SSE, the coordinator,
  Codex argument construction, real managed stdio MCP discovery, and the absence of
  development tools on the next ordinary message. A separate simulated session
  exported a synthetic external Git checkout, ran Python, reviewed and committed
  changes, and invoked a publisher stand-in. Dialog answers and guest execution
  were simulated. No live credentials or provider sessions were used.
- WebView2 owner verification passed with 212 recorded checks and 33 screenshots.
  The appearance pass covered all six themes in light, dark and System modes.
  The first full run caught a selector targeting Review access instead of the
  actual Realm Save action. The final test also checks that project fields never
  mark unrelated realm settings dirty.
- The stabilization gate on the clean candidate stopped in its fault suite
  (284 passed, one junction failure). Separate diagnostics passed the three-realm
  30-round soak (360 reads and 90 writes, read p95 1,529.6 ms), all five history
  performance budgets, eight page checks and three thread-window cycles of
  277 checks each. Cycles two and three also logged disposed WebView2 and Form
  callbacks. Check these teardown races on the release host. These diagnostics
  do not satisfy the failed stabilization gate.

## Outstanding release work

The Windows Sandbox CLI returned WinError 1920 before the live guest check.
Verify offline and online isolation, actual worker/provider sessions, revocation
and a harmless private release rehearsal on a Windows machine with Sandbox support.
Configure the private publisher with the reviewed release interpreter, existing
FTPS helper and verified remote root. Refresh provider availability. Then follow
[the release procedure](RELEASING.md) in order, first for Overview and then for
this change. No push, exact-commit CI, installer build, signed upgrade, website or
public artifact verification was completed for either candidate.
