<?php
declare(strict_types=1);

namespace OmadaOneOff;

class OmadaError extends \RuntimeException {}
class TransportUncertain extends OmadaError {}
class NotReady extends OmadaError {}
class ControllerRejected extends OmadaError
{
    public ?int $httpStatus;
    public ?int $errorCode;
    public function __construct(mixed $status = null, mixed $code = null)
    {
        $this->httpStatus = is_int($status) && $status >= 100 && $status <= 599 ? $status : null;
        $this->errorCode = is_int($code) ? $code : null;
        $parts = [];
        if ($this->httpStatus !== null) { $parts[] = 'HTTP ' . $this->httpStatus; }
        if ($this->errorCode !== null) { $parts[] = 'Omada code ' . $this->errorCode; }
        parent::__construct('Controller rejected the request' . ($parts ? ' (' . implode(', ', $parts) . ')' : '') . '. No write was replayed.');
    }
}

/** Server-side only. Requires PHP 8.1+ and ext-curl; no browser endpoint is installed. */
final class OmadaDirectClient
{
    private $web;
    private $api;
    private array $tokens = [];
    private ?string $csrf = null;
    private string $base;
    private string $controller;
    private array $config;

    public function __construct(array $config)
    {
        foreach (['base_url', 'controller_id', 'read_client_id', 'read_client_secret', 'viewer_username', 'viewer_password'] as $key) {
            if (empty($config[$key])) {
                throw new OmadaError('Missing server-side Omada configuration: ' . $key);
            }
        }
        $url = parse_url($config['base_url']);
        if (($url['scheme'] ?? '') !== 'https' || empty($url['host']) || isset($url['user']) || isset($url['pass']) || isset($url['query']) || isset($url['fragment'])) {
            throw new OmadaError('Configure a trusted HTTPS controller base URL.');
        }
        $this->config = $config;
        $this->base = rtrim($config['base_url'], '/');
        $this->controller = rawurlencode($config['controller_id']);
        $this->api = curl_init();
        $this->web = curl_init();
        curl_setopt($this->web, CURLOPT_COOKIEFILE, ''); // In-memory cookie engine; no cookie file.
    }

    private function request(string $method, string $path, ?array $body = null, array $headers = [], bool $web = false): array
    {
        $handle = $web ? $this->web : $this->api;
        $timeout = $this->config[$method === 'GET' ? 'read_timeout' : 'write_timeout'] ?? ($method === 'GET' ? 30 : 60);
        if (!is_int($timeout) || $timeout < 1) {
            throw new OmadaError('Controller timeouts must be positive integer seconds.');
        }
        $options = [CURLOPT_URL => $this->base . $path, CURLOPT_CUSTOMREQUEST => $method,
            CURLOPT_RETURNTRANSFER => true, CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_SSL_VERIFYPEER => true, CURLOPT_SSL_VERIFYHOST => 2,
            CURLOPT_CONNECTTIMEOUT => min(10, $timeout), CURLOPT_TIMEOUT => $timeout,
            CURLOPT_HTTPHEADER => array_merge(['Content-Type: application/json'], $headers),
            CURLOPT_POSTFIELDS => $body === null ? null : json_encode($body, JSON_THROW_ON_ERROR)];
        if (!empty($this->config['ca_bundle'])) {
            $options[CURLOPT_CAINFO] = $this->config['ca_bundle'];
        }
        curl_setopt_array($handle, $options);
        // Only GET transport failures may retry. Never replay auth POSTs or PATCHes.
        for ($attempt = 0; $attempt < ($method === 'GET' ? 2 : 1); $attempt++) {
            $response = curl_exec($handle);
            if ($response !== false) {
                break;
            }
        }
        if ($response === false) {
            throw new TransportUncertain('Controller transport failed; no mutation was replayed.');
        }
        $status = curl_getinfo($handle, CURLINFO_RESPONSE_CODE);
        if ($status < 200 || $status >= 300) {
            $errorPayload = json_decode($response, true);
            $errorCode = is_array($errorPayload) ? ($errorPayload['errorCode'] ?? null) : null;
            if (is_int($errorCode) && $errorCode !== 0) { throw new ControllerRejected($status, $errorCode); }
            // A failed mutation response may still follow an applied write.
            if ($method === 'PATCH') {
                throw new TransportUncertain('Controller write response is uncertain; read back before retrying.');
            }
            throw new ControllerRejected($status);
        }
        try {
            $payload = json_decode($response, true, 512, JSON_THROW_ON_ERROR);
        } catch (\JsonException $e) {
            if ($method === 'PATCH') {
                throw new TransportUncertain('Controller write response was unreadable; verify without replay.');
            }
            throw new OmadaError('Controller returned unreadable JSON.');
        }
        if (!is_array($payload) || ($payload['errorCode'] ?? 0) !== 0) {
            throw new ControllerRejected($status, is_array($payload) ? ($payload['errorCode'] ?? null) : null);
        }
        return $payload;
    }

    private function token(bool $write): string
    {
        $kind = $write ? 'write' : 'read';
        if (isset($this->tokens[$kind])) {
            return $this->tokens[$kind];
        }
        $id = $this->config[$kind . '_client_id'] ?? '';
        $secret = $this->config[$kind . '_client_secret'] ?? '';
        if (!$id || !$secret || ($write && ($id === $this->config['read_client_id'] || $secret === $this->config['read_client_secret']))) {
            throw new OmadaError('Configure distinct server-side read and write API credentials.');
        }
        $payload = $this->request('POST', '/openapi/authorize/token?grant_type=client_credentials',
            ['omadacId' => $this->config['controller_id'], 'client_id' => $id, 'client_secret' => $secret]);
        $token = $payload['result']['accessToken'] ?? null;
        if (!is_string($token) || $token === '') {
            throw new OmadaError('Controller did not return an access token.');
        }
        return $this->tokens[$kind] = $token;
    }

    private function get(string $path): mixed
    {
        return $this->request('GET', $path, null, ['Authorization: AccessToken=' . $this->token(false)])['result'] ?? null;
    }

    private function pages(string $path): array
    {
        $items = []; $previous = null; $expected = null;
        for ($page = 1; $page <= 100; $page++) {
            $result = $this->get($path . '?page=' . $page . '&pageSize=100');
            $rows = $result['data'] ?? null; $total = $result['totalRows'] ?? null;
            if (!is_array($rows) || !array_is_list($rows) || !is_int($total) || $total < 0 || ($expected !== null && $expected !== $total)) {
                throw new OmadaError('Inventory completeness could not be verified.');
            }
            foreach ($rows as $row) {
                if (!is_array($row)) { throw new OmadaError('Invalid inventory record.'); }
            }
            if ($rows && $rows === $previous) { throw new OmadaError('Inventory paging did not advance.'); }
            $expected = $total;
            array_push($items, ...$rows);
            if (count($items) === $total) { return $items; }
            if (!$rows || count($items) > $total) { throw new OmadaError('Inventory ended before its reported count.'); }
            $previous = $rows;
        }
        throw new OmadaError('Inventory exceeds the bounded page limit.');
    }

    private function sitePath(string $site): string { return '/openapi/v1/' . $this->controller . '/sites/' . rawurlencode($site); }
    public function listSites(): array { return $this->pages('/openapi/v1/' . $this->controller . '/sites'); }
    public function listDevices(string $site): array { return $this->pages($this->sitePath($site) . '/devices'); }
    public function listGroups(string $site): array
    {
        $rows = $this->get($this->sitePath($site) . '/wireless-network/wlans');
        if (!is_array($rows) || !array_is_list($rows)) { throw new OmadaError('WLAN groups are unavailable.'); }
        return $rows;
    }
    public function listSsids(string $site, string $group): array
    {
        return $this->pages($this->sitePath($site) . '/wireless-network/wlans/' . rawurlencode($group) . '/ssids');
    }
    public function ssidDetail(string $site, string $group, string $ssid): array
    {
        $result = $this->get($this->sitePath($site) . '/wireless-network/wlans/' . rawurlencode($group) . '/ssids/' . rawurlencode($ssid));
        if (!is_array($result)) { throw new OmadaError('Shared SSID details are unavailable.'); }
        return $result;
    }
    public function overrideEntries(string $site, string $mac): array
    {
        $result = $this->get('/openapi/v2/' . $this->controller . '/sites/' . rawurlencode($site) . '/aps/' . rawurlencode($mac) . '/override');
        if (is_array($result) && array_is_list($result)) { return $result; }
        foreach (['ssidOverrides', 'ssidOverrideList', 'overrideList', 'data', 'list'] as $key) {
            if (isset($result[$key]) && is_array($result[$key]) && array_is_list($result[$key])) { return $result[$key]; }
        }
        throw new OmadaError('AP override entries are unavailable.');
    }
    public function rawAp(string $site, string $mac): array
    {
        if ($this->csrf === null) {
            $login = $this->request('POST', '/' . $this->controller . '/api/v2/login',
                ['username' => $this->config['viewer_username'], 'password' => $this->config['viewer_password']], [], true);
            $this->csrf = $login['result']['token'] ?? null;
            if (!$this->csrf) { throw new OmadaError('Viewer web login did not return a token.'); }
        }
        $result = $this->request('GET', '/' . $this->controller . '/api/v2/sites/' . rawurlencode($site) . '/eaps/' . rawurlencode($mac),
            null, ['Csrf-Token: ' . $this->csrf], true)['result'] ?? null;
        if (!is_array($result)) { throw new OmadaError('Raw AP settings are unavailable.'); }
        return array_intersect_key($result, array_flip(['mac', 'site', 'wlanId', 'ssidOverrides', 'mvlanEnable', 'mvlanNetworkId', 'ipSetting', 'ipv6Setting']));
    }
    public function patchOverrides(string $site, string $mac, array $overrides): void
    {
        $this->request('PATCH', '/openapi/v2/' . $this->controller . '/sites/' . rawurlencode($site) . '/aps/' . rawurlencode($mac) . '/override',
            ['ssidOverrides' => $overrides], ['Authorization: AccessToken=' . $this->token(true)]);
    }

    public function __debugInfo(): array { return ['credentials' => '[server-side]']; }
}
