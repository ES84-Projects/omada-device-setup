<?php
declare(strict_types=1);

namespace OmadaOneOff;
require_once __DIR__ . '/VlanWireless.php';
require_once __DIR__ . '/portal_example.php';
require_once __DIR__ . '/signup_example.php';

/** Offline only: this fake never constructs a cURL client or reads portal credentials. */
final class FakeController
{
    public const MAC = '11-22-33-44-55-66';
    public array $devices;
    public array $sites = [['siteId' => 'site', 'name' => 'Test'], ['siteId' => 'other', 'name' => 'Other']];
    public array $raws;
    public array $bases;
    public array $writes = [];
    public ?\Closure $afterWrite = null;
    public ?\Closure $onRead = null;
    public int $rawReads = 0;
    public int $readsAfterWrite = 0;
    public function __construct()
    {
        $this->devices = [['mac' => self::MAC, 'name' => 'Unrelated naming convention', 'type' => 'ap', 'status' => 1, 'detailStatus' => 14]];
        $this->bases = [
            'ssid-a' => ['ssidId' => 'ssid-a', 'name' => 'Inherited resident', 'security' => 3, 'vlanEnable' => true, 'vlanId' => 1043, 'pskSetting' => ['securityKey' => 'base-test-password']],
            'ssid-b' => ['ssidId' => 'ssid-b', 'name' => 'Guest', 'security' => 3, 'vlanEnable' => false, 'pskSetting' => ['securityKey' => 'guest-test-password']],
        ];
        $this->raws = [self::MAC => ['mac' => self::MAC, 'site' => 'site', 'wlanId' => 'group', 'mvlanEnable' => false, 'mvlanNetworkId' => null, 'ipSetting' => ['mode' => 'dhcp'],
            'ssidOverrides' => [
                ['index' => 7, 'enable' => false, 'ssid' => 'Ignored raw name', 'psk' => 'base-test-password', 'security' => 3, 'ssidEnable' => false, 'vlanEnable' => false, 'vlanPoolIds' => '3000'],
                ['index' => 8, 'enable' => true, 'ssid' => 'Guest custom', 'psk' => 'custom-guest-password', 'security' => 3, 'ssidEnable' => true, 'vlanEnable' => true, 'vlanPoolIds' => '2000,2001'],
            ]]];
    }
    public function listSites(): array { return $this->sites; }
    public function listDevices(string $site): array { return $site === 'site' ? $this->devices : []; }
    public function listGroups(string $site): array { return $site === 'site' ? [['wlanId' => 'group', 'name' => 'Arbitrary group']] : []; }
    public function listSsids(string $site, string $group): array { return array_map(fn($id) => ['ssidId' => $id], array_keys($this->bases)); }
    public function ssidDetail(string $site, string $group, string $ssid): array { return $this->bases[$ssid]; }
    public function rawAp(string $site, string $mac): array
    {
        $this->rawReads++;
        if ($this->writes) { $this->readsAfterWrite++; }
        if ($this->onRead) { ($this->onRead)($this, $mac); }
        if (!isset($this->raws[$mac])) { throw new OmadaError('Unreadable AP'); }
        return $this->raws[$mac];
    }
    public function overrideEntries(string $site, string $mac): array
    {
        $result = [];
        foreach ($this->raws[$mac]['ssidOverrides'] as $raw) {
            $ssid = $raw['index'] === 7 ? 'ssid-a' : 'ssid-b'; $base = $this->bases[$ssid];
            $result[] = ['ssidId' => $ssid, 'ssidEntryId' => $raw['index'], 'ssidName' => $raw['enable'] ? $raw['ssid'] : $base['name'],
                'ssidPassword' => $raw['enable'] ? $raw['psk'] : $base['pskSetting']['securityKey'],
                'ssidEnable' => $raw['ssidEnable'], 'security' => $base['security'], 'vlanEnable' => $raw['vlanEnable']];
        }
        return $result;
    }
    public function patchOverrides(string $site, string $mac, array $payload): void
    {
        $this->writes[] = [$site, $mac, $payload];
        foreach ($payload as $row) {
            foreach ($this->raws[$mac]['ssidOverrides'] as &$raw) {
                if ($row['ssidEntryId'] !== $raw['index']) { continue; }
                $raw['enable'] = $row['overrideSsidEnable']; $raw['vlanEnable'] = $row['overrideVlanEnable']; $raw['ssidEnable'] = $row['ssidEnable'];
                if ($raw['enable']) { $raw['ssid'] = $row['overrideSsidName']; $raw['psk'] = $row['overrideSsidPassword'] ?? $raw['psk']; }
                foreach (['vlanId', 'vlanPoolIds'] as $key) { if (isset($row[$key])) { $raw[$key] = $row[$key]; } }
            }
            unset($raw);
        }
        if ($this->afterWrite) { ($this->afterWrite)($this); }
    }
}

function check(bool $condition, string $message = 'Assertion failed'): void { if (!$condition) { throw new \RuntimeException($message); } }
function stopped(\Closure $work): void
{
    try { $work(); } catch (OmadaError $e) { return; }
    throw new \RuntimeException('Expected a guarded stop');
}
function fixture(): array
{
    $c = new FakeController(); $marks = (object)['submitted' => 0, 'verified' => 0, 'locked' => false, 'time' => 0.0];
    $window = function ($site, $mac, $work) use ($marks) {
        check($site === 'site' && $mac === FakeController::MAC); $marks->locked = true;
        try { return $work(); } finally { $marks->locked = false; }
    };
    $s = new VlanWireless($c, 'test-key', $window,
        function ($b) use ($marks) { check($marks->locked); $marks->submitted++; },
        function ($b) use ($marks) { check($marks->locked); $marks->verified++; },
        function ($seconds) use ($marks) { $marks->time += $seconds; }, fn() => $marks->time);
    return [$c, $s, $marks];
}
function target(VlanWireless $s): array { return $s->lookup('site', 1043)['matches'][0]; }

$tests = [];
$tests['customize then restore shared name and password returns to inheritance'] = function () {
    [$c, $s] = fixture(); $peer = $c->raws[FakeController::MAC]['ssidOverrides'][1]; $bases = $c->bases;
    $s->configure('site', 1043, ['enabled' => true, 'ssid_name' => 'Signup custom', 'password' => 'custom-signup-password']);
    $result = $s->configure('site', 1043, ['ssid_name' => 'Inherited resident', 'password' => 'base-test-password']);
    $row = $c->writes[1][2][0];
    check($row['overrideSsidEnable'] === false && !isset($row['overrideSsidName']) && !isset($row['overrideSsidPassword']));
    check($row['overrideVlanEnable'] === false && $result['target']['ssid_name'] === 'Inherited resident' && $result['target']['enabled'] === 1);
    check($c->raws[FakeController::MAC]['ssidOverrides'][1] === $peer && $c->bases === $bases);
    $s->configure('site', 1043, ['ssid_name' => 'Inherited resident', 'password' => 'base-test-password']);
    check(count($c->writes) === 2);
};
$tests['restoring only name preserves a different custom key'] = function () {
    [$c, $s] = fixture();
    $s->configure('site', 1043, ['ssid_name' => 'Signup custom', 'password' => 'custom-signup-password']);
    $s->configure('site', 1043, ['ssid_name' => 'Inherited resident']);
    check($c->writes[1][2][0]['overrideSsidEnable'] === true && $c->writes[1][2][0]['overrideSsidPassword'] === 'custom-signup-password');
};
$tests['settings normalize matching override while toggles preserve it'] = function () {
    [$c, $s] = fixture();
    $c->raws[FakeController::MAC]['ssidOverrides'][0]['enable'] = true;
    $c->raws[FakeController::MAC]['ssidOverrides'][0]['ssid'] = 'Inherited resident';
    $s->configure('site', 1043, ['enabled' => true]);
    check($c->writes[0][2][0]['overrideSsidEnable'] === true);
    $s->configure('site', 1043, ['ssid_name' => 'Inherited resident']);
    check($c->writes[1][2][0]['overrideSsidEnable'] === false);
};
$tests['numeric rejection diagnostics cannot echo controller text or secrets'] = function () {
    $error = new ControllerRejected(200, -1001);
    check($error->httpStatus === 200 && $error->errorCode === -1001 && str_contains($error->getMessage(), 'Omada code -1001'));
    $unsafe = new ControllerRejected('custom-signup-password', 'custom-signup-password');
    check($unsafe->httpStatus === null && $unsafe->errorCode === null && !str_contains($unsafe->getMessage(), 'custom-signup-password'));
    $result = portalWirelessOperation(['action' => 'configure', 'site_id' => 'site', 'vlan' => 1043, 'enabled' => true], [],
        fn() => throw new ControllerRejected(403, -1001), fn() => null, fn() => null, fn() => null);
    check($result['http_status'] === 403 && $result['error_code'] === -1001 && $result['needs_attention'] === true);
};
$tests['automatic signup resolves and applies without a manual target'] = function () {
    [$c, $s, $marks] = fixture();
    $result = $s->configureByName('Test', 1043, ['enabled' => true, 'ssid_name' => 'Signup resident', 'password' => 'signup-test-password']);
    check($result['status'] === 'verified' && $result['target']['ssid_name'] === 'Signup resident' && count($c->writes) === 1);
    check(!str_contains(json_encode($result), 'signup-test-password'));
    $s->configure('site', 1043, ['enabled' => true, 'ssid_name' => 'Signup resident', 'password' => 'signup-test-password']);
    check(count($c->writes) === 1 && $marks->verified === 2);
};
$tests['automatic signup ambiguity and missing target stop without write'] = function () {
    [$c, $s, $marks] = fixture();
    $c->raws[FakeController::MAC]['ssidOverrides'][1]['vlanPoolIds'] = '1043,1044';
    stopped(fn() => $s->configure('site', 1043, ['enabled' => true]));
    stopped(fn() => $s->configure('site', 2050, ['enabled' => true]));
    check(!$c->writes && $marks->submitted === 0);
};
$tests['automatic signup authorizes resolved AP before writing'] = function () {
    [$c, $s] = fixture();
    stopped(fn() => $s->configure('site', 1043, ['enabled' => true], authorizeTarget: fn($target) => throw new OmadaError('Denied')));
    check(!$c->writes);
};
$tests['automatic signup uncertain PATCH is reconciled without replay'] = function () {
    [$c, $s] = fixture(); $c->afterWrite = fn($c) => throw new TransportUncertain('lost');
    check($s->configure('site', 1043, ['enabled' => true])['status'] === 'verified' && count($c->writes) === 1);
};
$tests['automatic signup rechecks VLAN uniqueness inside configuration window'] = function () {
    [$c, $s, $marks] = fixture();
    $service = new VlanWireless($c, 'test-key', function ($site, $ap, $work) use ($c) {
        $second = '11-22-33-44-55-77';
        $c->devices[] = array_merge($c->devices[0], ['mac' => $second]);
        $c->raws[$second] = $c->raws[FakeController::MAC]; $c->raws[$second]['mac'] = $second;
        return $work();
    }, function ($b) use ($marks) { $marks->submitted++; }, fn($b) => null);
    stopped(fn() => $service->configure('site', 1043, ['enabled' => true]));
    check(!$c->writes && $marks->submitted === 0);
};
$tests['signup settings template loads without credentials or a target file'] = function () {
    $settings = loadSignupSettings(__DIR__ . '/settings.example.json');
    check($settings['defaults']['site_name'] === 'Bayswater' && $settings['defaults']['enabled'] === true);
    check($settings['controller']['read_client_secret'] === '' && $settings['defaults']['password'] === null);
};
$tests['signup defaults merge and canonical ID replaces default name before auth'] = function () {
    $seen = false;
    $settings = ['controller' => [], 'defaults' => ['site_name' => 'Other default', 'vlan' => null, 'enabled' => true, 'password' => null]];
    $result = signupWireless(['site_id' => 'site', 'vlan' => 1043, 'password' => 'signup-test-password'], $settings,
        function ($cap, $site, $vlan, $target) use (&$seen) {
            check($cap === 'wireless.manage' && $site === 'site' && $vlan === 1043 && $target === null);
            $seen = true; throw new OmadaError('Denied');
        }, fn() => null, fn() => null, fn() => null);
    check($seen && $result['needs_attention'] === true && !str_contains(json_encode($result), 'signup-test-password'));
};
$tests['site name resolves same target as ID, both selectors agree'] = function () {
    [$c, $s] = fixture();
    check($s->lookupByName('Test', 1043) === $s->lookup('site', 1043));
    check($s->resolveSite('', 'Test')['siteId'] === 'site');
    check($s->lookup('site', 1043, siteName: 'Test') === $s->lookup('site', 1043));
};
$tests['site name apply keeps canonical ID and lock'] = function () {
    [$c, $s] = fixture();
    $result = $s->applyByName('Test', 1043, target($s), ['enabled' => true]);
    check($result['target']['site_id'] === 'site' && $c->writes[0][0] === 'site');
};
$tests['missing duplicate and inexact site names stop'] = function () {
    [$c, $s] = fixture();
    foreach (['Missing', 'test', 'Tes', 'Test '] as $name) { stopped(fn() => $s->lookupByName($name, 1043)); }
    $c->sites[] = ['siteId' => 'duplicate', 'name' => 'Test'];
    stopped(fn() => $s->lookupByName('Test', 1043));
    check($s->lookup('site', 1043)['status'] === 'resolved' && !$c->writes);
};
$tests['conflicting name and ID or duplicate IDs stop'] = function () {
    [$c, $s] = fixture();
    stopped(fn() => $s->lookup('other', 1043, siteName: 'Test'));
    stopped(fn() => $s->lookup('missing', 1043, siteName: 'Test'));
    $c->sites[] = ['siteId' => 'site', 'name' => 'Another label'];
    stopped(fn() => $s->lookupByName('Test', 1043)); check(!$c->writes);
};
$tests['reassigned site name cannot retarget reviewed apply'] = function () {
    [$c, $s, $marks] = fixture(); $t = target($s);
    $c->sites[0]['name'] = 'Renamed'; $c->sites[1]['name'] = 'Test';
    stopped(fn() => $s->applyByName('Test', 1043, $t, ['enabled' => true]));
    check(!$c->writes && $marks->submitted === 0);
};
$tests['name remapping while waiting for lock stops apply'] = function () {
    [$c, $s, $marks] = fixture(); $t = target($s);
    $service = new VlanWireless($c, 'test-key', function ($site, $ap, $work) use ($c) {
        $c->sites[0]['name'] = 'Renamed'; $c->sites[1]['name'] = 'Test'; return $work();
    }, function ($b) use ($marks) { $marks->submitted++; }, fn($b) => null);
    stopped(fn() => $service->applyByName('Test', 1043, $t, ['enabled' => true]));
    check(!$c->writes && $marks->submitted === 0);
};
$tests['name-only portal request requires permission before resolution'] = function () {
    $checked = false;
    $result = portalWirelessOperation(['action' => 'lookup', 'site_name' => 'Test', 'vlan' => 1043], [],
        function ($capability, $site, $vlan, $target) use (&$checked) {
            check($capability === 'wireless.view' && $site === '' && $vlan === 1043);
            $checked = true; throw new OmadaError('Denied');
        }, fn() => throw new \RuntimeException('Must not lock'), fn() => null, fn() => null);
    check($checked && $result['status'] === 'stopped');
};
$tests['lookup ignores names and inactive pool, no secrets'] = function () {
    [$c, $s] = fixture(); $result = $s->lookup('site', 1043);
    check($result['status'] === 'resolved' && $result['matches'][0]['ssid_name'] === 'Inherited resident');
    check(!str_contains(json_encode($result), 'test-password') && !$c->writes);
};
$tests['combined update uses one PATCH, two reads, preserves peer and VLAN'] = function () {
    [$c, $s, $marks] = fixture(); $peer = $c->raws[FakeController::MAC]['ssidOverrides'][1]; $bases = $c->bases;
    $result = $s->apply('site', 1043, target($s), ['ssid_name' => 'Portal resident', 'password' => 'new-test-password', 'enabled' => true]);
    check($result['status'] === 'verified' && count($c->writes) === 1 && $c->readsAfterWrite === 2);
    check($c->raws[FakeController::MAC]['ssidOverrides'][1] === $peer && $c->bases === $bases);
    check($c->raws[FakeController::MAC]['ssidOverrides'][0]['vlanEnable'] === false);
    check($marks->submitted === 1 && $marks->verified === 1 && !str_contains(json_encode($result), 'new-test-password'));
};
$tests['toggle retains inheritance and no-op has zero extra writes'] = function () {
    [$c, $s, $marks] = fixture(); $result = $s->apply('site', 1043, target($s), ['enabled' => true]);
    check($c->writes[0][2][0]['overrideSsidEnable'] === false);
    $s->apply('site', 1043, $result['target'], ['enabled' => true]);
    check(count($c->writes) === 1 && $marks->verified === 2);
};
$tests['password-only retains name and state'] = function () {
    [$c, $s] = fixture(); $before = target($s); $after = $s->apply('site', 1043, $before, ['password' => 'new-test-password']);
    check($after['target']['ssid_name'] === $before['ssid_name'] && $after['target']['enabled'] === $before['enabled']);
};
$tests['explicit VLAN takes precedence over shared VLAN'] = function () {
    [$c, $s] = fixture(); $raw = &$c->raws[FakeController::MAC]['ssidOverrides'][0];
    $raw['vlanEnable'] = true; $raw['vlanId'] = 2050; $raw['vlanPoolIds'] = '';
    check($s->lookup('site', 1043)['status'] === 'not_found' && $s->lookup('site', 2050)['status'] === 'resolved');
};
$tests['multiple APs never select first'] = function () {
    [$c, $s] = fixture(); $second = '11-22-33-44-55-77'; $c->devices[] = array_merge($c->devices[0], ['mac' => $second]);
    $c->raws[$second] = $c->raws[FakeController::MAC]; $c->raws[$second]['mac'] = $second;
    check($s->lookup('site', 1043)['status'] === 'ambiguous');
    check($s->lookup('site', 1043, FakeController::MAC)['status'] === 'resolved');
};
$tests['pool matching and explicit SSID narrowing'] = function () {
    [$c, $s] = fixture(); $c->raws[FakeController::MAC]['ssidOverrides'][1]['vlanPoolIds'] = '1043,1044';
    check($s->lookup('site', 1043)['status'] === 'ambiguous');
    check($s->lookup('site', 1043, FakeController::MAC, 'ssid-b')['status'] === 'ambiguous');
    check($s->lookup('site', 1043, FakeController::MAC, 'ssid-a')['status'] === 'resolved');
};
$tests['opaque active pool blocks lookup'] = function () {
    [$c, $s] = fixture(); $c->raws[FakeController::MAC]['ssidOverrides'][1]['vlanPoolIds'] = 'opaque-pool-id';
    stopped(fn() => $s->lookup('site', 1043));
};
$tests['unreadable AP blocks uniqueness'] = function () {
    [$c, $s] = fixture(); $c->devices[] = array_merge($c->devices[0], ['mac' => '11-22-33-44-55-77']);
    stopped(fn() => $s->lookup('site', 1043));
    check($s->lookup('site', 1043, FakeController::MAC)['status'] === 'resolved');
};
$tests['site isolation and management VLAN rejection'] = function () {
    [$c, $s] = fixture(); check($s->lookup('other', 1043)['status'] === 'not_found');
    foreach ([0, 1, 102, 112, 4095] as $vlan) { stopped(fn() => $s->lookup('site', $vlan)); }
    stopped(fn() => $s->lookup('missing', 1043));
};
$tests['forged and stale bindings block PATCH'] = function () {
    [$c, $s] = fixture(); $t = target($s);
    foreach (['revision' => 'forged', 'entry_id' => 999, 'wlan_id' => 'wrong'] as $key => $value) {
        $bad = array_merge($t, [$key => $value]); stopped(fn() => $s->apply('site', 1043, $bad, ['enabled' => true]));
    }
    $c->bases['ssid-a']['vlanId'] = 2050;
    stopped(fn() => $s->apply('site', 1043, $t, ['enabled' => true])); check(!$c->writes);
};
$tests['second preflight drift blocks PATCH'] = function () {
    [$c, $s] = fixture(); $t = target($s); $start = $c->rawReads;
    $c->onRead = function ($c, $mac) use ($start) { if ($c->rawReads === $start + 3) { $c->raws[$mac]['ssidOverrides'][1]['ssidEnable'] = false; } };
    stopped(fn() => $s->apply('site', 1043, $t, ['enabled' => true])); check(!$c->writes);
};
$tests['uncertain PATCH reads back without replay'] = function () {
    [$c, $s] = fixture(); $c->afterWrite = fn($c) => throw new TransportUncertain('lost');
    check($s->apply('site', 1043, target($s), ['enabled' => true])['status'] === 'verified'); check(count($c->writes) === 1);
};
$tests['peer drift after write stops, leaves managed intent'] = function () {
    [$c, $s, $marks] = fixture(); $c->afterWrite = function ($c) { $c->raws[FakeController::MAC]['ssidOverrides'][1]['ssidEnable'] = false; };
    stopped(fn() => $s->apply('site', 1043, target($s), ['enabled' => true]));
    check(count($c->writes) === 1 && $marks->submitted === 1 && $marks->verified === 0);
};
$tests['unverified write times out without replay'] = function () {
    [$c, $s, $marks] = fixture(); $c->afterWrite = function ($c) { $c->raws[FakeController::MAC]['ssidOverrides'][0]['ssidEnable'] = false; };
    stopped(fn() => $s->apply('site', 1043, target($s), ['enabled' => true]));
    check(count($c->writes) === 1 && $marks->time === 45.0 && $marks->verified === 0);
};
$tests['offline, invalid settings and missing hooks block writes'] = function () {
    [$c, $s] = fixture(); $t = target($s);
    foreach ([[], ['enabled' => 'false'], ['password' => ''], ['ssid_name' => str_repeat('x', 33)], ['unexpected' => true]] as $changes) {
        stopped(fn() => $s->apply('site', 1043, $t, $changes));
    }
    $bare = new VlanWireless($c, 'test-key'); stopped(fn() => $bare->apply('site', 1043, $t, ['enabled' => true]));
    $c->devices[0]['status'] = 0; $c->devices[0]['detailStatus'] = 0;
    stopped(fn() => $s->apply('site', 1043, $t, ['enabled' => true])); check(!$c->writes);
};
$tests['durable marker failure prevents PATCH'] = function () {
    [$c, $s] = fixture(); $t = target($s);
    $blocked = new VlanWireless($c, 'test-key', fn($site, $mac, $work) => $work(),
        fn($b) => throw new OmadaError('Persistence unavailable'), fn($b) => null);
    stopped(fn() => $blocked->apply('site', 1043, $t, ['enabled' => true])); check(!$c->writes);
};
$tests['portal authorization denies before controller configuration or access'] = function () {
    $checked = false;
    $result = portalWirelessOperation(['action' => 'lookup', 'site_id' => 'site', 'vlan' => 1043], [],
        function ($capability, $site, $vlan, $target) use (&$checked) {
            check($capability === 'wireless.view' && $site === 'site' && $vlan === 1043);
            $checked = true; throw new OmadaError('Denied');
        }, fn() => throw new \RuntimeException('Must not lock'), fn() => null, fn() => null);
    check($checked && $result['status'] === 'stopped');
};
$tests['non-PSK SSID toggles but cannot edit'] = function () {
    [$c, $s] = fixture(); $c->bases['ssid-a']['security'] = 2; $c->raws[FakeController::MAC]['ssidOverrides'][0]['security'] = 2;
    $t = target($s); check($t['can_toggle'] === 1 && $t['can_edit'] === 0);
    stopped(fn() => $s->apply('site', 1043, $t, ['ssid_name' => 'No change']));
    check($s->apply('site', 1043, $t, ['enabled' => true])['status'] === 'verified');
};

$failed = 0;
foreach ($tests as $name => $test) {
    try { $test(); echo "PASS: $name\n"; }
    catch (\Throwable $e) { $failed++; echo "FAIL: $name (" . get_class($e) . ': ' . $e->getMessage() . ")\n"; }
}
echo count($tests) . ' tests, ' . $failed . " failures\n";
exit($failed ? 1 : 0);
