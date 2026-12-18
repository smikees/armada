# Owner-directed development (candidate)

Only the authenticated desktop streaming handler parses **/develop project request**.
It snapshots a machine grant generation before admission. The coordinator rechecks
it after admission and uses ManagedTools in place of native tools. Jobs retain their
existing sealed job policy. A coordinator receives no implicit grant. File-scoped agents
are ineligible. Ending a turn closes its guest and synchronous publisher. An explicitly
approved independent release survives that turn. Revoking the grant stops either mode.

Settings stores grants in development.json under the private machine data directory.
The last 2,000 events are retained globally and Settings displays the latest 50 for the
current realm. Command bodies are hashed. Do not put credentials in requests, Git
history, scripts, tracked files or guest commands. The Windows worker and its private
station are required for separation of the owner dialogs. Keep the host checkout
private to the owner and outside agent-accessible folders. This assumes trusted
owner processes, local Git configuration and installed runtimes.

The broker exports tracked files from clean main into a fresh ZIP. Windows Sandbox
receives only that input, read-only tool installations and an empty writable exchange.
The guest initializes its own Git history. Host remotes, hooks, untracked files and
signing credentials stay out. Network access is all or none for the guest, including
the LAN. Commands use Windows PowerShell, with a 120-second limit. Install project
dependencies inside the guest. The update publisher uses the owner environment.

Each command gets a fresh read-only mapping after the broker finishes writing its
script and wrapper. Existing mapped folders can retain a stale directory listing.
Only the guest PowerShell process selects RemoteSigned for local scripts. The host
keeps its policy. The broker checks both the Sandbox CLI response and the exit
status recorded by the guest. A failed launch closes the guest.

The broker checks the binary patch against the original index. A native prompt
identifies the checkout, base, file list and review file. The owner should inspect the
whole file before accepting. A commit can contain executable changes. Inspect the
exact resulting commit before authorizing a release. A separate dialog binds a
version and SHA to a preselected private publisher. This step explicitly runs
reviewed code as the owner. Never approve a commit based only on the agent's summary.

## Release integration

On the Windows owner desktop, review the [maintenance publisher](../../tools/maintenance_publisher.ps1)
and install from a trusted clean source tree with a separate pinned Python environment.
Use **python tools/configure_release_host.py --checkout CLONE --credential FILE --host HOST --remote ROOT**.
CLONE is a different owner-only standalone main checkout. FILE is a Windows account-bound
PSCredential export. Use the certificate hostname and a verified existing site root.
The installer creates a new private publisher folder per reviewed source revision. It never
sets grants. Keep the environment, signing key, publisher directory and machine state
outside all agent shares. Use the default machine data directory for both processes.
Run the generated publish.ps1 with -Repository, -Version, -Commit and -Preflight first.
Preflight checks the existing remote site without writing to it. Verify the helper hash.
Re-grant through Settings after changing the script. Other projects may use a private PowerShell entry point accepting Repository,
Version and Commit, with a nonzero exit status on any incomplete step.
Use only signed scripts where required by local policy. For ARMADA, review the
[release procedure](RELEASING.md) and complete the release evidence after verification.

To provision the service before credentials are available, use
**python tools/configure_release_host.py --worker-only** from the clean trusted
snapshot. This creates a separate versioned worker without a publishing script.
Use one worker installation at a time. This does not enable the isolated provider
account, sign-in startup, grants or publication.

Start **python -I worker.py serve** with that interpreter from the private folder at
owner sign-in. Use **status** for sanitized receipts or **once** for one polling cycle.
Run only the trusted copy. A direct development turn can call **queue_release** to
request a separate native approval. Save its id. **release_status** and **cancel_release**
are limited to that same grant. A waiting ticket expires after one hour. Recheck
the release tag, asset hashes, website and backups after failures or interrupted
publication. Never issue a blind retry. Incomplete work is not success. The private
worker serializes imports and releases. An interrupted ticket cannot be replayed.
Website rollback restores changed files only, and never retracts GitHub assets.

Codex and Claude use the managed server with extended tool timeouts. Gemini uses
its existing managed ACP transport. External CLI deadlines may interrupt long
builds. Verify remote state before retrying any interrupted publication.

## Release order

The queued publisher requires the development probe and packaged owner workflow
in the target source. Use the existing 0.99.167 release procedure for Overview
first. Do not send that earlier source to this worker. For 0.99.168 the publisher
checks the previous GitHub release and the website version and links before
pushing. Both CI paths require the two Python jobs and the relay. The installer
and three update assets are the only permitted uploads. The signed package hash
must match the actual packaged upgrade rehearsal.

## Open acceptance checks

A synthetic provider and guest exercise real Git and Python, with the publisher
simulated. The native Settings probe exercises light, dark and System across six
themes. Live worker, Sandbox CLI, networking, authenticated provider, release and
upgrade checks are still required before shipping. Never downgrade to a host shell
when isolation is unavailable.

For a synthetic check on the release host, run the pinned Python interpreter with
**tools/development_probe.py --online --output build/guest.json**. It first verifies
an offline guest and then uses a public unauthenticated GitHub endpoint from an
online guest. Both tests require a new sandbox, a working Git installation, and
Python 3.14 in its standard per-user folder. No host repository or service account
is used. The injected-provider chat test runs separately in the isolated suite.

The publisher now requires a fresh owner-workflow result from the staged interpreter
and checks its imported application location and version before publishing assets.
The guest check does not replace the installer, signed upgrade, website or CI checks.
