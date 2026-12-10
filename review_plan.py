"""Compact presentation of saved preflight reports; never changes provisioning decisions."""

import re


def _port_label(numbers):
    groups = []
    for number in sorted(set(numbers)):
        if groups and number == groups[-1][-1] + 1:
            groups[-1].append(number)
        else:
            groups.append([number])
    return ", ".join(str(group[0]) if len(group) == 1 else f"{group[0]}-{group[-1]}" for group in groups)


def _compact_change(text, job):
    match = re.fullmatch(r'Create resident network (.+) with VLAN (\d+) and no port bindings\.', text)
    if match:
        return ('Resident network', 'Create', f'{match[1]} (VLAN {match[2]})')
    match = re.fullmatch(r'Reuse resident network (.+) for VLAN (\d+); preserve its name and settings\.', text)
    if match:
        return ('Resident network', 'Reuse', f'{match[1]} (VLAN {match[2]})')
    match = re.fullmatch(r"Rename (switch|ap) .*? to (.+)\.", text)
    if match:
        return ("Switch name" if match[1] == "switch" else "AP name", "Rename", match[2])
    match = re.fullmatch(r"Rename resident network .*? to (.+?) while keeping VLAN (\d+) and its other settings\.", text)
    if match:
        return ("Resident network", "Rename", f"{match[1]} (VLAN {match[2]})")
    match = re.fullmatch(r"Create WLAN group (.+) with no cloned SSIDs\.", text)
    if match:
        return ("WLAN group", "Create", match[1])
    match = re.match(r"Create SSID (.+?) in (?:that group|WLAN group .+?) with ", text)
    if not match:
        match = re.match(r"Update the existing (.+?) SSID to ", text)
    if match:
        vlan = re.search(r"\bVLAN (\d+)", text)
        # Only shorten recognized SSID actions; keep unknown text verbatim below.
        if vlan:
            return ("Resident SSID", "Create" if text.startswith("Create") else "Update", f"{match[1]} (VLAN {vlan[1]})")
    if "assign AP " in text or text.startswith("Assign AP "):
        match = re.search(r"to WLAN group (.+)\.$", text)
        return ("AP WLAN group", "Assign", match[1] if match else job["unit"])
    if "ssidEnable: false" in text:
        return ("AP SSID", "Disable", job["unit"])
    match = re.match(r"Update port (\d+) \((uplink|AP|resident access)\):", text)
    if match:
        number, role = match[1], match[2]
        if role == "uplink":
            return (f"Port {number} / uplink", "Set required tags", f"VLANs 112 + {job['resident_vlan']}; native 102 unchanged")
        if role == "AP":
            if int(number) == int(job.get('ap_port', 8)) and int(number) != 8:
                return (f"Port {number} / AP override", "Set native / resident tag", f"Native 112; tagged VLAN {job['resident_vlan']}")
            return (f"Port {number} / AP", "Add resident tag", f"VLAN {job['resident_vlan']}; native 112 unchanged")
        return ("Resident ports", "Set native / untagged", f"VLAN {job['resident_vlan']}", int(number))
    # An unfamiliar action must remain visible rather than be guessed or dropped.
    return ("Other change", "Review", text)


def _compact_blocker(text):
    match = re.fullmatch(r"The controller write path for renaming the (switch|ap) is not yet validated\.", text)
    if match:
        return f"{'Switch' if match[1] == 'switch' else 'AP'} rename: awaiting validation."
    if text.startswith("The target AP override entry must be read after group assignment"):
        return "AP SSID: resolve its entry after group assignment."
    if text == "Switch port membership comparison is not complete enough for a port-change plan.":
        return "Switch VLANs: preflight incomplete."
    if text.startswith("AP group assignment could not be read"):
        return "AP WLAN group: assignment not verified."
    if text.startswith("The AP is already assigned to the target WLAN group;"):
        return "SSID creation: verify the AP disable setting first."
    return text


def present_review_plan(job):
    report = job.get("review_summary") or ""
    _, marker, plan = report.partition("\nProposed change plan")
    if not marker:
        return {"plan_rows": None, "plan_warnings": []}
    rows, warnings, access_ports = [], [], []
    section = None
    for line in plan.splitlines():
        text = line.strip()
        if text == "Device naming checks:":
            section = "names"
        elif text == "Plan blockers:":
            section = "blockers"
        elif match := re.match(r"\d+\. (.+)", text):
            section = "changes"
            row = _compact_change(match[1], job)
            if len(row) == 4:
                access_ports.append(row[3])
            elif row not in rows:
                rows.append(row)
        elif text.startswith("- ") and section == "names":
            match = re.fullmatch(r"(Switch|AP) already uses (.+); no rename needed\.", text[2:])
            if match:
                rows.append((f"{match[1]} name", "Keep", match[2]))
        elif text.startswith("- ") and section == "blockers":
            warning = _compact_blocker(text[2:])
            if warning not in warnings:
                warnings.append(warning)
        elif text:
            section = None
    if access_ports:
        rows.append((f"Port{'s' if len(access_ports) > 1 else ''} {_port_label(access_ports)} / resident", "Set native / untagged", f"VLAN {job['resident_vlan']}"))
    return {"plan_rows": rows, "plan_warnings": warnings}
