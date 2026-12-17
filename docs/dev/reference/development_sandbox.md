# `armada/development_sandbox.py`

Disposable Windows Sandbox. Only the exchange directory is writable from the guest.

### `configuration(mounts, network)`

—

### `git(repo, *args, data=None)`

No shell interpolation, prompts or local hooks for the broker's fixed Git verbs.

### `head(repo)`

—

### `output(folder, name, maximum)`

—

### class `Sandbox`

—

- `Sandbox.__init__(self, repo, base, network)` — —
- `Sandbox._wsb(self, verb, *args)` — —
- `Sandbox.run(self, command, *, setup=False)` — —
- `Sandbox.patch(self)` — —
- `Sandbox.close(self)` — —
