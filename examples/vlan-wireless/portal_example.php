<?php
declare(strict_types=1);

namespace OmadaOneOff;
require_once __DIR__ . '/VlanWireless.php';

/**
 * Call from your existing authenticated, CSRF-protected portal controller.
 * This file installs no route, session, login, CORS policy, or public endpoint.
 *
 * $authorize(capability, siteId, vlan, target|null): void -- throw on denial.
 *     Name-only input first passes siteId='' for the name-resolution permission
 *     gate; authorize the resolved canonical ID again before any AP reads/write.
 * $configurationWindow(siteId, apMac, work): mixed -- distributed lock, reject
 *     queued/running/conflicting AP assignments, recheck ownership, then work().
 *     It must coordinate with EVERY other configuration/provisioning writer.
 * $onSubmit(publicTarget): void -- durably mark known-unit wireless managed and
 *     needs_review BEFORE PATCH; invalidate AP peer revisions. Never save keys.
 * $onVerified(publicTarget): void -- save public IDs/status/HMAC; retain managed
 *     intent even for no-ops. External APs must not create provisioning history.
 */
function portalWirelessOperation(
    array $request,
    array $serverConfig,
    \Closure $authorize,
    \Closure $configurationWindow,
    \Closure $onSubmit,
    \Closure $onVerified,
): array {
    try {
        $site = $request['site_id'] ?? ''; $siteName = $request['site_name'] ?? ''; $vlan = $request['vlan'] ?? null;
        $action = $request['action'] ?? 'configure';
        if (!is_string($site) || !is_string($siteName) || ($site === '' && $siteName === '') || !is_int($vlan) || !in_array($action, ['configure', 'lookup', 'apply'], true)) {
            throw new OmadaError('Supply action, site_id or exact site_name, and an integer VLAN.');
        }
        $target = $request['target'] ?? null;
        // Authorization must come from the portal's authenticated actor, never request fields.
        $authorize($action === 'lookup' ? 'wireless.view' : 'wireless.manage', $site, $vlan, $target);
        $service = new VlanWireless(new OmadaDirectClient($serverConfig),
            ($serverConfig['revision_key'] ?? '') ?: bin2hex(random_bytes(32)), $configurationWindow, $onSubmit, $onVerified);
        if ($siteName !== '') {
            $site = $service->resolveSite($site, $siteName)['siteId'];
            $authorize($action === 'lookup' ? 'wireless.view' : 'wireless.manage', $site, $vlan, $target);
        }
        if ($action === 'lookup') {
            $result = $service->lookup($site, $vlan, $request['ap_mac'] ?? '', $request['ssid_id'] ?? '', $siteName);
            foreach ($result['matches'] as $match) { $authorize('wireless.view', $site, $vlan, $match); }
            return $result;
        }
        if ($action === 'configure') {
            $changes = $request['changes'] ?? array_intersect_key($request, array_flip(['enabled', 'ssid_name', 'password']));
            if (!is_array($changes)) { throw new OmadaError('Signup changes must be an object.'); }
            return $service->configure($site, $vlan, $changes, $siteName,
                fn($match) => $authorize('wireless.manage', $site, $vlan, $match));
        }
        if (!is_array($target) || !is_array($request['changes'] ?? null)) {
            throw new OmadaError('Apply requires a reviewed lookup target and changes.');
        }
        return $service->apply($site, $vlan, $target, $request['changes'], $siteName);
    } catch (\Throwable $e) {
        // Never return/log raw HTTP bodies, request data, credentials, or stack arguments.
        // Failure can follow an applied PATCH. Do not automatically retry this operation.
        $result = ['status' => 'stopped', 'needs_attention' => true,
            'message' => 'Wireless signup did not verify. Operator attention is required; do not automatically replay the request.'];
        if ($e instanceof ControllerRejected) {
            $result['http_status'] = $e->httpStatus; $result['error_code'] = $e->errorCode;
            $result['message'] = $e->getMessage();
        }
        return $result;
    }
}
