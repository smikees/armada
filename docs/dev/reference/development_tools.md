# `armada/development_tools.py`

Turn-scoped managed development, with separate local commit and release approvals.

### `review(repo, patch)`

—

### class `DevelopmentTools`

—

- `DevelopmentTools.__init__(self, request, cancelled)` — —
- `DevelopmentTools._authorize(self)` — —
- `DevelopmentTools.__enter__(self)` — —
- `DevelopmentTools.seal(self)` — —
- `DevelopmentTools.instructions(self)` — —
- `DevelopmentTools.tools(self)` — —
- `DevelopmentTools.call(self, name, arguments)` — —
- `DevelopmentTools._commit(self, summary)` — —
- `DevelopmentTools._release(self, version, commit, *, queued=False)` — —
