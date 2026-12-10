# Architecture and data handling

The app has three Flask blueprints: resident Provisioning, Public APs and Wireless. `app.py` composes routes, controllers, local persistence and the optional capability policy. Controller access lives in `omada_api.py`; domain modules implement VLAN planning, provisioning stages, AP discovery and wireless/profile operations.

Resident provisioning uses a durable FIFO worker pool with explicit pause/drain controls and per-run stage checkpoints. The app supports one server process. A per-site reentrant thread/OS configuration gate coordinates local Python writers; it does not coordinate other hosts or independently deployed portal writers.

Public AP batches are explicit sequential browser actions. Profile comparisons are single-use, expire after 30 minutes, and are checked against fresh configuration before writes. Public and resident AP assignments exclude one another. Profile customization bindings prevent later resident provisioning from replacing deliberately selected profiles.

## Persistent local state

`instance/omada_setup.sqlite3` is the default local database. It holds intake/jobs, runs/events, queue controls, wireless snapshots, AP-port metadata, action journals and profile bindings. `.env` supplies controller credentials and installation settings. A binary state key beside the database protects durable keyed revisions/digests. None of these installation-specific files belongs in source control.

Preserve the database, action journals and state keys together during backup/restore. A restart does not automatically replay interrupted writes. Never reset journals to retry an uncertain controller action.

## Controller changes

The app uses separate read and provisioning credentials. Pending inventory can require read access through the provisioning app even when ordinary viewer inventory is readable. TLS verification stays enabled; private CA bundles are supplied locally.

Shared planners/read-back guards protect resident network creation and switch ports. Profile assignment and AP override application are sequential controller operations, so destination defaults may briefly apply before explicit AP overrides. These paths do not configure the physical switch VLAN path merely by selecting a wireless profile.

The capability hook can deny actions by application area. It does not provide sign-in, per-user identity, resource-scoped authorization or a remote technician portal. Treat the default deployment as a trusted local operator tool.


Verified public AP rows are filtered into `/public-aps/summary` without deleting or migrating records. Summary is local historical verification, not a live controller check. Archived APs still block duplicate imports, and stale review/adopt/apply/remove requests cannot unarchive or delete them. Successful action responses carry an explicit completion receipt so browser batches can remove a row immediately, update Work/Summary counts and continue safely. No schema or controller change is needed for this archive.
