# Omada Device Setup

A local Flask application for guarded TP-Link Omada provisioning and wireless management.

- **Provisioning:** CSV resident intake, switch/AP adoption, resident VLAN reuse/creation, switch port planning, AP discovery, naming, wireless setup and final verification.
- **Public APs:** CSV naming with a six-character MAC suffix, factory Pending adoption and existing wireless profile assignment. Verified APs automatically leave Work and appear in a read-only Summary, with saved names, profiles and verification times.
- **Wireless:** site/AP discovery, AP-specific SSID changes and profile comparisons with per-SSID Keep/Discard choices.
- Durable progress supports explicit continuation from the first incomplete stage. Configuration writes are never blindly replayed after uncertain outcomes.

## Run locally

Tested with Python 3.14. Install the dependencies in a virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Populate `.env` with your controller address/ID, read credentials, separate provisioning credentials and the required local read-only controller account. Set a persistent `FLASK_SECRET_KEY` for this installation. If your controller uses a private CA, set `OMADA_CA_BUNDLE` to your locally installed CA bundle; TLS verification stays enabled.

```powershell
python app.py
```

Open `http://127.0.0.1:5000`. Run one server process only. Normal startup disables the debugger/reloader and refuses an occupied port. The app is intended for a trusted local operator; its capability hook is an integration boundary, not a complete authentication or multi-user authorization system. Add authentication and appropriate resource authorization before exposing it outside that environment.

## Intake

The [sanitized resident example](../examples/resident-intake.csv) has these columns:

```csv
Site,Location,Apartment,ResidentVLAN,UplinkPort,OptionalMAC,OptionalAPName,OptionalAPPort
ExampleSite,BLDG-2,APT-101,1402,1,,,8
```

Location and Apartment are literal trimmed values joined with `_`. Optional AP port defaults to 8. VLANs 102 and 112 cannot be used as resident VLANs. VLAN 102 on switch uplinks must be preserved throughout provisioning.

Public APs accepts:

```csv
Site,APName,MAC,Profile
ExampleSite,1st_Floor_HW,AA-BB-CC-DD-EE-FF,
```

This generates `1st_Floor_HW_ddeeff`. Blank Profile uses the chosen dropdown or that site's uniquely identified default profile. Profile may also be an exact name or ID. Import saves local rows only. Review Pending APs, adopt them, then review their actual wireless configuration before applying a profile. Discard clears AP-specific name/key/VLAN overrides and enables destination SSIDs on that AP; Keep retains compatible overrides and the AP enable state. The wired VLAN path must already be ready. No automatic PoE cycle is used.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Tests use isolated SQLite databases and fake controllers. Never point automated tests at a production queue or live controller. See [architecture and data handling](../docs/architecture.md) and [contribution guidance](CONTRIBUTING.md).

## Local data

Credentials, certificates, customer inventories, runtime databases, journals, deployment artifacts and private operational notes are intentionally excluded from this repository. The public project README lives in `.github/README.md`, allowing an existing installation to retain its private root-level runbook locally.

Back up the entire local `instance` directory securely, including durable action history and binary state keys. Do not delete action journals to force retries. Historical one-off maintenance helpers are included for reference and tests; they are not automatic startup actions and require review of their explicit scope before use.
