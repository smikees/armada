# v0.99.167 Overview validation, 17 December 2026

**Unpublished.** Source candidate 9fa4492c4125b52cabafa367d9590121db42880f.
Verified the incoming SHA-256
27a475a4c5eb4cfc8c596a8f77af3a74725aae7eefdbec09ba7a710f0d235097
against base 5e00b6656335df55053da367c976f3779045c360. The application diff is
unchanged. The native harness now checks the actual em dash and supports WebView2
capture of an authenticated frozen DOM at the same logical viewport when a Chrome
child cannot run. Set ARMADA_NATIVE_CAPTURE=1 to select this renderer.

The supplied candidate evidence covered 171 focused tests and 192 browser layouts.
An independent Windows run used Python 3.14.7 and the pinned dependencies in a
temporary folder outside any realm. This was separate from the packaged runtime.
The complete native owner journey passed, with 31 screenshots and 188 entries in
the checks list (including screenshot readiness and viewport checks). The mixed
provider example showed weekly usage of 40% after 25% of the week and 160% pace.

The isolated suite passed 4,941, skipped 7 and failed 7 in 884.58 seconds. All
seven failures reproduced on the unchanged base in this restricted environment.
The isolation tests fail at CreateAppContainerProfile (0x80070057), two link tests
cannot create their junction fixtures and one stacking test cannot create a desktop.
The run overlapped harness-only fixes. Repeat on the exact final commit outside the
restricted process. No failing test has been waived.

Provider catalogue refresh, clean Windows validation, exact-commit CI, packaged
UI checks, signed upgrade rehearsal, publication and public verification remain open.
The maintenance installer remains unsigned. Do not mark this candidate published.
