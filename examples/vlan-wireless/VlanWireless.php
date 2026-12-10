<?php
declare(strict_types=1);

namespace OmadaOneOff;
require_once __DIR__ . '/OmadaDirectClient.php';

/** Direct Omada logic; portal authorization, coordination and persistence are injected. */
final class VlanWireless
{
    public function __construct(
        private object $controller,
        private string $revisionKey,
        private ?\Closure $configurationWindow = null,
        private ?\Closure $onSubmit = null,
        private ?\Closure $onVerified = null,
        private ?\Closure $sleep = null,
        private ?\Closure $clock = null,
    ) {
        if ($revisionKey === '') { throw new OmadaError('A server-side revision key is required.'); }
    }

    private static function mac(string $mac): string { return strtoupper(str_replace(':', '-', $mac)); }
    private static function recordId(array $row): string { return (string)($row['ssidId'] ?? $row['wlanId'] ?? $row['id'] ?? ''); }
    private static function canonical(mixed $value): string
    {
        $sort = function (mixed $v) use (&$sort): mixed {
            if (!is_array($v)) { return $v; }
            if (!array_is_list($v)) { ksort($v); }
            foreach ($v as $k => $item) { $v[$k] = $sort($item); }
            return $v;
        };
        return json_encode($sort($value), JSON_THROW_ON_ERROR);
    }
    private static function same(mixed $a, mixed $b): bool { return self::canonical($a) === self::canonical($b); }
    private static function vlan(int $vlan): void
    {
        if ($vlan < 2 || $vlan > 4094 || in_array($vlan, [102, 112], true)) {
            throw new OmadaError('Resident VLAN must be 2..4094, excluding 102 and 112.');
        }
    }
    private static function name(mixed $name): string
    {
        if (!is_string($name) || trim($name) === '' || strlen($name) > 32 || !preg_match('//u', $name) || preg_match('/[\x00-\x1F\x7F]/', $name)) {
            throw new OmadaError('SSID must be 1..32 UTF-8 bytes without control characters.');
        }
        return $name;
    }
    private static function password(mixed $key): string
    {
        if (!is_string($key) || !preg_match('/^[\x20-\x7E]{8,63}$/D', $key) || preg_match('/^\*+$/D', $key)) {
            throw new OmadaError('A readable password of 8..63 printable ASCII characters is required.');
        }
        return $key;
    }
    private static function values(array $row): array
    {
        if (($row['vlanEnable'] ?? null) === false) { return []; }
        if (($row['vlanEnable'] ?? null) !== true) { throw new OmadaError('Effective VLAN inheritance is unavailable.'); }
        $value = !empty($row['vlanPoolIds']) ? $row['vlanPoolIds'] : ($row['vlanId'] ?? null);
        $values = is_array($value) ? $value : explode(',', (string)$value);
        $result = [];
        foreach ($values as $item) {
            if ((!is_int($item) && !is_string($item)) || !preg_match('/^[0-9]{1,4}$/D', (string)$item) || (int)$item < 1 || (int)$item > 4094) {
                throw new OmadaError('An active VLAN/pool cannot be resolved to numeric VLANs; lookup is incomplete.');
            }
            $result[(int)$item] = (int)$item;
        }
        if (!$result) { throw new OmadaError('An active VLAN/pool is empty.'); }
        sort($result);
        return array_values($result);
    }

    private static function payload(array $entries): array
    {
        $result = [];
        foreach ($entries as $entry) {
            $id = $entry['index'] ?? null;
            if (!is_int($id) || $id <= 0 || isset($result[$id])) { throw new OmadaError('AP override entry IDs are incomplete or ambiguous.'); }
            foreach (['enable', 'vlanEnable', 'ssidEnable'] as $flag) {
                if (!isset($entry[$flag]) || !is_bool($entry[$flag])) { throw new OmadaError('AP override flags are incomplete.'); }
            }
            $row = ['ssidEntryId' => $id, 'overrideSsidEnable' => $entry['enable'],
                'overrideVlanEnable' => $entry['vlanEnable'], 'ssidEnable' => $entry['ssidEnable']];
            if ($entry['enable']) {
                $row['overrideSsidName'] = self::name($entry['ssid'] ?? null);
                if (($entry['security'] ?? null) === 3) { $row['overrideSsidPassword'] = self::password($entry['psk'] ?? null); }
            }
            if ($entry['vlanEnable']) {
                self::values($entry);
                if (!empty($entry['vlanPoolIds'])) { $row['vlanPoolIds'] = $entry['vlanPoolIds']; }
                elseif (is_int($entry['vlanId'] ?? null)) { $row['vlanId'] = $entry['vlanId']; }
                else { throw new OmadaError('An explicit VLAN cannot be preserved safely.'); }
            }
            $result[$id] = $row;
        }
        ksort($result);
        return array_values($result);
    }

    public function resolveSite(string $siteId = '', string $siteName = ''): array
    {
        if ($siteId === '' && $siteName === '') { throw new OmadaError('Supply a site ID or exact site name.'); }
        $inventory = $this->controller->listSites();
        $sites = array_values(array_filter($inventory, fn($s) => $siteId !== '' ? ($s['siteId'] ?? null) === $siteId : ($s['name'] ?? null) === $siteName));
        if (count($sites) !== 1 || !is_string($sites[0]['siteId'] ?? null) || $sites[0]['siteId'] === '') { throw new OmadaError('The selected site is missing or ambiguous.'); }
        if ($siteName !== '' && ($sites[0]['name'] ?? null) !== $siteName) { throw new OmadaError('Site name and site ID do not refer to the same site.'); }
        if (count(array_filter($inventory, fn($s) => ($s['siteId'] ?? null) === $sites[0]['siteId'])) !== 1) { throw new OmadaError('The resolved site ID is ambiguous.'); }
        return $sites[0];
    }
    private function context(string $siteId): array
    {
        return ['devices' => $this->controller->listDevices($siteId), 'groups' => $this->controller->listGroups($siteId), 'records' => [], 'details' => []];
    }
    private function readAp(array $site, string $mac, ?array &$context = null, bool $ready = false): array
    {
        if ($context === null) { $context = $this->context($site['siteId']); }
        $devices = array_values(array_filter($context['devices'], fn($d) => self::mac($d['mac'] ?? '') === $mac && str_contains(strtolower($d['type'] ?? ''), 'ap')));
        if (count($devices) !== 1) { throw new OmadaError('The selected AP is missing or ambiguous in this site.'); }
        $device = $devices[0];
        $raw = $this->controller->rawAp($site['siteId'], $mac);
        if (self::mac($raw['mac'] ?? '') !== $mac || ($raw['site'] ?? null) !== $site['siteId']) { throw new OmadaError('AP/site identity did not verify.'); }
        $group = (string)($raw['wlanId'] ?? '');
        if ($group === '' || count(array_filter($context['groups'], fn($g) => self::recordId($g) === $group)) !== 1) { throw new OmadaError('The AP WLAN group is missing or ambiguous.'); }
        $entries = $this->controller->overrideEntries($site['siteId'], $mac);
        $raws = $raw['ssidOverrides'] ?? null;
        if (!is_array($raws) || !$entries || count($raws) !== count($entries)) { throw new OmadaError('The AP override list is incomplete.'); }
        $byId = [];
        foreach ($raws as $row) {
            $id = $row['index'] ?? null;
            if (!is_int($id) || $id <= 0 || isset($byId[$id])) { throw new OmadaError('Ambiguous raw AP entry IDs.'); }
            $byId[$id] = $row;
        }
        $context['records'][$group] ??= $this->controller->listSsids($site['siteId'], $group);
        $bases = []; $used = [];
        foreach ($entries as $entry) {
            $id = $entry['ssidEntryId'] ?? null; $ssid = $entry['ssidId'] ?? null;
            if (!is_int($id) || !isset($byId[$id]) || isset($used[$id]) || !is_string($ssid) || $ssid === '' || isset($bases[$ssid])) { throw new OmadaError('AP SSID IDs are incomplete or ambiguous.'); }
            $used[$id] = true;
            if (!is_bool($entry['ssidEnable'] ?? null) || ($byId[$id]['ssidEnable'] ?? null) !== $entry['ssidEnable']) { throw new NotReady('Controller AP SSID views are still updating.'); }
            if (count(array_filter($context['records'][$group], fn($r) => self::recordId($r) === $ssid)) !== 1) { throw new OmadaError('An AP SSID could not be tied to its WLAN group.'); }
            $context['details'][$group][$ssid] ??= $this->controller->ssidDetail($site['siteId'], $group, $ssid);
            $bases[$ssid] = $context['details'][$group][$ssid];
        }
        $connected = ($device['status'] ?? null) === 1 && in_array($device['detailStatus'] ?? null, [14, 15], true);
        if ($ready && !$connected) { throw new NotReady('Wait until the AP is connected and finished configuring.'); }
        $management = [];
        foreach (['mac', 'site', 'wlanId', 'mvlanEnable', 'mvlanNetworkId', 'ipSetting', 'ipv6Setting'] as $key) { $management[$key] = $raw[$key] ?? null; }
        return compact('site', 'device', 'raw', 'entries', 'bases', 'connected', 'management');
    }
    private static function entry(array $ap, string $ssid): array
    {
        $rows = array_values(array_filter($ap['entries'], fn($e) => $e['ssidId'] === $ssid));
        if (count($rows) !== 1) { throw new OmadaError('Selected SSID is missing or ambiguous.'); }
        return $rows[0];
    }
    private static function rawEntry(array $ap, string $ssid): array
    {
        $id = self::entry($ap, $ssid)['ssidEntryId'];
        return array_values(array_filter($ap['raw']['ssidOverrides'], fn($r) => $r['index'] === $id))[0];
    }
    private static function effective(array $ap, string $ssid): array
    {
        $raw = self::rawEntry($ap, $ssid); $entry = self::entry($ap, $ssid);
        if (!is_bool($raw['enable'] ?? null)) { throw new OmadaError('SSID inheritance flags are unavailable.'); }
        return [$raw['enable'] ? ($raw['ssid'] ?? null) : ($entry['ssidName'] ?? null),
            $raw['enable'] ? ($raw['psk'] ?? null) : ($entry['ssidPassword'] ?? null), $entry['ssidEnable']];
    }
    private function revision(array $ap, string $ssid): string
    {
        return hash_hmac('sha256', self::canonical([$ap['site']['siteId'], self::mac($ap['device']['mac']), $ssid,
            $ap['management'], $ap['raw']['ssidOverrides'], $ap['entries'], $ap['bases']]), $this->revisionKey);
    }
    private function publicTarget(array $ap, string $ssid, int $vlan, bool $exact): array
    {
        [$name, $key, $enabled] = self::effective($ap, $ssid);
        $toggle = $ap['connected'] && $exact; $message = $toggle ? '' : 'AP is unavailable/configuring or VLAN is ambiguous.';
        try { self::payload($ap['raw']['ssidOverrides']); }
        catch (OmadaError $e) { $toggle = false; $message = 'Complete overrides cannot be preserved safely; read-only.'; }
        $edit = $toggle && ($ap['bases'][$ssid]['security'] ?? null) === 3;
        if ($edit) { try { self::password($key); } catch (OmadaError $e) { $edit = false; } }
        return ['site_id' => $ap['site']['siteId'], 'site_name' => $ap['site']['name'], 'ap_mac' => self::mac($ap['device']['mac']),
            'ap_name' => $ap['device']['name'] ?? $ap['device']['mac'], 'ap_state' => $ap['connected'] ? 'Connected' : 'Offline / configuring',
            'wlan_id' => $ap['raw']['wlanId'], 'ssid_id' => $ssid, 'entry_id' => self::entry($ap, $ssid)['ssidEntryId'],
            'ssid_name' => $name ?? '(unnamed SSID)', 'enabled' => (int)$enabled, 'vlan' => $vlan, 'exact_vlan' => $exact,
            'can_toggle' => (int)$toggle, 'can_edit' => (int)$edit, 'revision' => $this->revision($ap, $ssid), 'message' => $message];
    }

    public function lookupByName(string $siteName, int $vlan, string $apMac = '', string $ssidId = ''): array
    {
        return $this->lookup('', $vlan, $apMac, $ssidId, $siteName);
    }

    public function lookup(string $siteId, int $vlan, string $apMac = '', string $ssidId = '', string $siteName = ''): array
    {
        self::vlan($vlan); $site = $this->resolveSite($siteId, $siteName); $siteId = $site['siteId']; $context = $this->context($siteId);
        $apMac = self::mac($apMac);
        if ($apMac !== '' && !preg_match('/^(?:[0-9A-F]{2}-){5}[0-9A-F]{2}$/D', $apMac)) { throw new OmadaError('Invalid AP MAC selector.'); }
        $seen = []; $matches = [];
        foreach ($context['devices'] as $device) {
            if (!str_contains(strtolower($device['type'] ?? ''), 'ap')) { continue; }
            $mac = self::mac($device['mac'] ?? '');
            if (!preg_match('/^(?:[0-9A-F]{2}-){5}[0-9A-F]{2}$/D', $mac) || isset($seen[$mac])) { throw new OmadaError('AP inventory identity is incomplete or ambiguous.'); }
            $seen[$mac] = true;
            if ($apMac !== '' && $apMac !== $mac) { continue; }
            $ap = $this->readAp($site, $mac, $context);
            foreach ($ap['bases'] as $ssid => $base) {
                if ($ssidId !== '' && $ssidId !== $ssid) { continue; }
                $raw = self::rawEntry($ap, $ssid);
                if (!is_bool($raw['vlanEnable'] ?? null)) { throw new OmadaError('AP VLAN flags are unavailable.'); }
                $values = self::values($raw['vlanEnable'] ? $raw : $base);
                if (in_array($vlan, $values, true)) { $matches[] = $this->publicTarget($ap, $ssid, $vlan, $values === [$vlan]); }
            }
        }
        $status = !$matches ? 'not_found' : (count($matches) === 1 && $matches[0]['exact_vlan'] ? 'resolved' : 'ambiguous');
        return ['status' => $status, 'site_id' => $siteId, 'site_name' => $site['name'], 'vlan' => $vlan, 'matches' => $matches];
    }

    /** Automatic signup: resolve/select/apply/verify in one call, without a human review step. */
    public function configure(string $siteId, int $vlan, array $changes, string $siteName = '', ?\Closure $authorizeTarget = null): array
    {
        $lookup = $this->lookup($siteId, $vlan, siteName: $siteName);
        if ($lookup['status'] !== 'resolved') { throw new OmadaError('Wireless target is missing or ambiguous; operator attention is required.'); }
        $target = $lookup['matches'][0];
        if ($authorizeTarget) { $authorizeTarget($target); }
        return $this->apply($target['site_id'], $vlan, $target, $changes, $siteName, true);
    }

    public function configureByName(string $siteName, int $vlan, array $changes, ?\Closure $authorizeTarget = null): array
    {
        return $this->configure('', $vlan, $changes, $siteName, $authorizeTarget);
    }

    /** Changes: optional enabled(bool), ssid_name(string), password(string); omitted values are preserved. */
    public function applyByName(string $siteName, int $vlan, array $target, array $changes): array
    {
        return $this->apply('', $vlan, $target, $changes, $siteName);
    }

    public function apply(string $siteId, int $vlan, array $target, array $changes, string $siteName = '', bool $requireUniqueVlan = false): array
    {
        self::vlan($vlan);
        $requestedId = $siteId;
        if ($siteName !== '') { $siteId = $this->resolveSite($siteId, $siteName)['siteId']; }
        if (($target['site_id'] ?? null) !== $siteId || ($target['vlan'] ?? null) !== $vlan) { throw new OmadaError('Use the reviewed lookup target for this site and VLAN.'); }
        if (!$changes || array_diff(array_keys($changes), ['enabled', 'ssid_name', 'password'])) { throw new OmadaError('Supply only enabled, ssid_name, and/or password.'); }
        if (array_key_exists('enabled', $changes) && !is_bool($changes['enabled'])) { throw new OmadaError('Enabled must be a boolean.'); }
        if (array_key_exists('ssid_name', $changes)) { self::name($changes['ssid_name']); }
        if (array_key_exists('password', $changes)) { self::password($changes['password']); }
        if (!$this->configurationWindow || !$this->onSubmit || !$this->onVerified) { throw new OmadaError('Portal coordination and customization persistence hooks are required before writes.'); }
        return ($this->configurationWindow)($siteId, $target['ap_mac'], function () use ($siteId, $siteName, $requestedId, $vlan, $target, $changes, $requireUniqueVlan): array {
            if ($siteName !== '' && $this->resolveSite($requestedId, $siteName)['siteId'] !== $siteId) { throw new OmadaError('Site name now resolves to another site; perform a new lookup.'); }
            $lookup = $requireUniqueVlan ? $this->lookup($siteId, $vlan) : $this->lookup($siteId, $vlan, $target['ap_mac'], $target['ssid_id']);
            if ($lookup['status'] !== 'resolved') { throw new OmadaError('AP/SSID no longer has this unique effective VLAN.'); }
            $binding = $lookup['matches'][0];
            foreach (['site_id', 'ap_mac', 'wlan_id', 'ssid_id', 'entry_id', 'revision'] as $key) {
                if (($target[$key] ?? null) !== $binding[$key]) { throw new OmadaError('Wireless identity or configuration changed; perform a new lookup.'); }
            }
            $site = $this->resolveSite($siteId); $ssid = $binding['ssid_id'];
            $read = function () use ($site, $binding, $ssid): array {
                $context = null; $ap = $this->readAp($site, $binding['ap_mac'], $context, true);
                if ($ap['raw']['wlanId'] !== $binding['wlan_id'] || self::entry($ap, $ssid)['ssidEntryId'] !== $binding['entry_id']) { throw new OmadaError('AP/group/SSID binding changed.'); }
                return $ap;
            };
            $before = $read();
            if (!hash_equals($binding['revision'], $this->revision($before, $ssid))) { throw new OmadaError('Wireless settings changed since lookup.'); }
            $old = self::effective($before, $ssid); $desired = $old;
            $settings = array_key_exists('ssid_name', $changes) || array_key_exists('password', $changes);
            if ($settings) {
                if (!$binding['can_edit']) { throw new OmadaError('SSID/password editing requires readable WPA-Personal settings.'); }
                $desired[0] = $changes['ssid_name'] ?? $old[0]; $desired[1] = $changes['password'] ?? $old[1];
            }
            if (array_key_exists('enabled', $changes)) { $desired[2] = $changes['enabled']; }
            $base = $before['bases'][$ssid];
            $inheritSettings = $settings && ($base['security'] ?? null) === 3
                && $desired[0] === ($base['name'] ?? null) && $desired[1] === ($base['pskSetting']['securityKey'] ?? null);
            $resetOverride = $inheritSettings && self::rawEntry($before, $ssid)['enable'];
            if (self::same($desired, $old) && !$resetOverride) {
                $public = $this->publicTarget($before, $ssid, $vlan, true); ($this->onVerified)($public);
                return ['status' => 'verified', 'target' => $public, 'message' => 'Already matches; no configuration write was needed.'];
            }
            $payload = self::payload($before['raw']['ssidOverrides']);
            foreach ($payload as &$row) {
                if ($row['ssidEntryId'] !== $binding['entry_id']) { continue; }
                if ($settings) {
                    $row['overrideSsidEnable'] = !$inheritSettings;
                    if ($inheritSettings) { unset($row['overrideSsidName'], $row['overrideSsidPassword']); }
                    else { $row['overrideSsidName'] = $desired[0]; $row['overrideSsidPassword'] = $desired[1]; }
                }
                $row['ssidEnable'] = $desired[2];
            }
            unset($row);
            $fresh = $read();
            if (!hash_equals($this->revision($before, $ssid), $this->revision($fresh, $ssid))) { throw new OmadaError('Settings changed during preflight; no write was sent.'); }
            ($this->onSubmit)($binding); // Durable managed/review marker BEFORE a possibly uncertain write.
            try { $this->controller->patchOverrides($siteId, $binding['ap_mac'], $payload); }
            catch (TransportUncertain $e) { /* Reconcile strictly by reads; never replay PATCH. */ }
            $now = $this->clock ?? fn() => hrtime(true) / 1e9;
            $sleep = $this->sleep ?? fn(float $seconds) => usleep((int)($seconds * 1e6));
            $deadline = $now() + 45; $consecutive = 0;
            $peers = fn($rows) => array_values(array_filter($rows, fn($r) => $r['ssidEntryId'] !== $binding['entry_id']));
            while (true) {
                try {
                    $after = $read();
                    if (!self::same($before['management'], $after['management']) || !self::same($before['bases'], $after['bases'])) { throw new OmadaError('AP management/shared WLAN changed; stop and review.'); }
                    $actual = self::payload($after['raw']['ssidOverrides']);
                    if (!self::same($peers($actual), $peers($payload))) { throw new OmadaError('Another SSID changed; stop and review.'); }
                    $matches = self::same($actual, $payload) && self::same(self::effective($after, $ssid), $desired);
                    $consecutive = $matches ? $consecutive + 1 : 0;
                    if ($consecutive >= 2) {
                        $public = $this->publicTarget($after, $ssid, $vlan, true); ($this->onVerified)($public);
                        return ['status' => 'verified', 'target' => $public, 'message' => 'Verified twice; other SSIDs, VLANs and AP management were preserved.'];
                    }
                } catch (TransportUncertain | NotReady $e) { $consecutive = 0; }
                $remaining = $deadline - $now();
                if ($remaining <= 0) { throw new OmadaError('Write may have applied but did not verify. Look up again; no mutation was replayed.'); }
                $sleep(min(2, $remaining));
            }
        });
    }

    public function __debugInfo(): array { return ['revision_key' => '[server-side]']; }
}
