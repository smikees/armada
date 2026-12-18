# `armada/release_jobs.py`

Owner-approved release tickets stored outside realms, consumed by a separate host process.

### `_path()`

—

### `_read()`

—

### `_public(job)`

—

### `_set(job, state)`

—

### `_check(grant, version, commit)`

—

### `check_available(grant, version=None, *, data=None)`

Prevent a synchronous request or another import from overtaking a queued release.

### `submit(context, grant, version, commit, authorize)`

Only call after a separate desktop approval for this exact queued release.

### `inspect_job(grant, ticket, *, cancel=False)`

Expose only this grant generation's receipt. Never return private paths or process output.

### `_execute(job)`

—

### `consume()`

Claim at most one job. A lost process may have published already. Never replay it.

### `main()`

The host starts this from a trusted installation, never the project checkout.
