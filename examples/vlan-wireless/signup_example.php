<?php
declare(strict_types=1);

namespace OmadaOneOff;
require_once __DIR__ . '/portal_example.php';

/** Read only a backend-owned path; never accept the settings path from a customer. */
function loadSignupSettings(string $path = __DIR__ . '/settings.local.json'): array
{
    $raw = @file_get_contents($path);
    if ($raw === false) { throw new OmadaError('Private signup settings could not be read.'); }
    try { $settings = json_decode($raw, true, 512, JSON_THROW_ON_ERROR); }
    catch (\JsonException $e) { throw new OmadaError('Private signup settings are not valid JSON.'); }
    if (!is_array($settings) || !is_array($settings['controller'] ?? null) || !is_array($settings['defaults'] ?? null)
        || array_diff(array_keys($settings), ['controller', 'defaults', 'database_path'])) {
        throw new OmadaError('Use the signup settings template.');
    }
    return $settings;
}

/** One backend call per customer. Success requires no manual review or target file. */
function signupWireless(
    array $customerRequest,
    array $settings,
    \Closure $authorize,
    \Closure $configurationWindow,
    \Closure $onSubmit,
    \Closure $onVerified,
): array {
    try {
        if (array_diff(array_keys($customerRequest), ['site_id', 'site_name', 'vlan', 'enabled', 'ssid_name', 'password'])) {
            throw new OmadaError('Unsupported signup fields.');
        }
        $request = array_replace($settings['defaults'], $customerRequest);
        if (!empty($customerRequest['site_id']) && !array_key_exists('site_name', $customerRequest)) { $request['site_name'] = ''; }
        if (!empty($customerRequest['site_name']) && !array_key_exists('site_id', $customerRequest)) { $request['site_id'] = ''; }
        // Null defaults retain the current setting; a non-null customer value replaces it.
        $request = array_filter($request, fn($value) => $value !== null);
        $request['action'] = 'configure';
        return portalWirelessOperation($request, $settings['controller'], $authorize, $configurationWindow, $onSubmit, $onVerified);
    } catch (\Throwable $e) {
        return ['status' => 'stopped', 'needs_attention' => true,
            'message' => 'Wireless signup failed. Operator attention is required; no automatic retry was sent.'];
    }
}
