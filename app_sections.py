"""Application areas, route boundaries, and a future access-policy entry point.

No users/roles are configured here. The current local app permits all actions
unless CAPABILITY_CHECKER is supplied by a future authentication integration.
"""
from dataclasses import dataclass

from flask import Blueprint, abort, request
from ap_views import public_ap_views


provisioning_views = Blueprint('provisioning', __name__, url_prefix='/provisioning')
wireless_views = Blueprint('wireless', __name__, url_prefix='/wireless')


@dataclass(frozen=True)
class Section:
    key: str
    label: str
    home: str
    view_capability: str


SECTIONS = (
    Section('provisioning', 'Provisioning', 'provisioning.index', 'provisioning.view'),
    Section('public_aps', 'Public APs', 'public_aps.index', 'public_aps.view'),
    Section('wireless', 'Wireless', 'wireless.wireless_page', 'wireless.view'),
)

PROVISIONING_ACTIONS = {
    'index': 'view', 'completed_summary': 'view',
    'check_omada': 'review', 'check_all_omada': 'review', 'check_ap_on_port': 'review',
    'check_all_aps': 'review', 'review_unit_setup': 'review', 'sync_switch_hostname': 'review',
    'start_provisioning': 'run', 'start_all_provisioning': 'run', 'stop_after_current': 'run',
    'resume_queue': 'run', 'cancel_queued_run': 'run',
    'queue_batch': 'edit', 'remove_job': 'edit', 'assign_site': 'edit', 'assign_ap_port': 'edit', 'clear_queue': 'edit',
    'confirm_ap_match': 'run',
}


def capability_for(section, view, methods=('POST',)):
    if section == 'wireless':
        reads = {'wireless_page', 'wireless_site_load', 'wireless_target_refresh', 'wireless_refresh','profile_compare'}
        return 'wireless.view' if view in reads or set(methods) - {'HEAD','OPTIONS'} <= {'GET'} else 'wireless.manage'
    if section == 'provisioning':
        return 'provisioning.' + PROVISIONING_ACTIONS.get(view, 'configure')
    if section=='public_aps':
        return 'public_aps.view' if view in ('index','summary','load','review') else 'public_aps.manage'
    # Future areas get their own permission namespace, never another area's.
    action = 'view' if set(methods) - {'HEAD','OPTIONS'} <= {'GET'} else 'manage'
    return f'{section}.{action}'


def install_sections(app):
    app.register_blueprint(provisioning_views)
    app.register_blueprint(wireless_views)
    app.register_blueprint(public_ap_views)
    policies = {}
    for rule in list(app.url_map.iter_rules()):
        if '.' not in rule.endpoint:
            continue
        section, view = rule.endpoint.split('.', 1)
        if section in {item.key for item in SECTIONS}:
            policies[rule.endpoint] = (section, capability_for(section, view, rule.methods))
    # Existing bookmarks/forms remain callable, but use exactly the same
    # capability checks as the canonical section routes. No POST is replayed.
    for rule in list(app.url_map.iter_rules()):
        if not rule.endpoint.startswith('provisioning.'):
            continue
        view = rule.endpoint.split('.', 1)[1]
        path = rule.rule.removeprefix('/provisioning') or '/'
        app.add_url_rule(path, endpoint=view, view_func=app.view_functions[rule.endpoint],
                         methods=sorted(rule.methods - {'HEAD','OPTIONS'}))
        policies[view] = policies[rule.endpoint]
    app.extensions['section_policies'] = policies

    def can(capability):
        checker = app.config.get('CAPABILITY_CHECKER')
        if checker is None:
            return True
        try:
            return bool(checker(capability))
        except Exception:
            return False

    def enforce_access():
        policy = policies.get(request.endpoint)
        if policy and not can(policy[1]):
            abort(403)
    # Deny before queue initialization or any controller/database operation.
    app.before_request_funcs.setdefault(None, []).insert(0, enforce_access)

    @app.context_processor
    def section_context():
        policy = policies.get(request.endpoint)
        section = next((item for item in SECTIONS if policy and item.key == policy[0]), None)
        return {'app_sections': [item for item in SECTIONS if can(item.view_capability)],
                'current_section': section, 'current_view': (request.endpoint or '').split('.')[-1], 'can': can}
