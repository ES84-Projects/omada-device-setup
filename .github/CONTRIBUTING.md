# Contributing

Use isolated databases and fake controllers for development and automated tests. Run `python -m unittest discover -s tests -v` before proposing changes.

Preserve these invariants:

- Keep switch uplink native/untagged VLAN 102 and existing unrelated tags intact. Never convert a port carrying VLAN 102 into resident access.
- Use the shared switch VLAN planner for preview, apply and final verification. Stop on drift or unreadable identity/configuration.
- Coordinate writes with the single-process queue lock and per-site configuration gate. Do not restart a live installation while units are running.
- Keep credentials and Wi-Fi passwords server-side. Never log raw controller responses or copy populated local settings into tests or documentation.
- Persist action intent before submission. Reconcile uncertain results by strict reads without automatically repeating the mutation.
- Preserve completed history, explicit customizations, retained AP trunks and queue pause state.

The public source deliberately omits local operational notes, pilot scripts, controller exports, certificates, customer CSVs, databases, keys and deployment directories. Review `git diff --cached` before every commit; `.gitignore` cannot remove secrets embedded in tracked files or earlier commits. Use sanitized examples rather than live inventory as test fixtures.
