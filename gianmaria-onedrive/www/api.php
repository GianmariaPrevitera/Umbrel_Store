<?php
// API della pagina: elenco cartelle, nuova cartella, collega/scollega
const ROOT = '/Onedrive';
const LINKS = '/conf/links.tsv';
header('Content-Type: application/json');
function fail($m) { http_response_code(400); exit(json_encode(['error' => $m])); }
function valid($p) {
    foreach (explode('/', $p) as $s)
        if ($s === '' || $s[0] === '.' || $s[0] === '!' || preg_match('/[\\\\*"\t\r\n]/', $s)) return false;
    return true;
}
function links() {
    if (is_file(LINKS)) return array_map(fn($l) => explode("\t", $l), file(LINKS, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES));
    // migrazione dalle spunte della 1.4.0
    $old = is_file('/conf/folders') ? file('/conf/folders', FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) : [];
    return array_map(fn($f) => [$f === 'Documenti' ? 'Documents' : $f, $f], $old);
}
function save($l) {
    file_put_contents(LINKS . '.tmp', implode('', array_map(fn($p) => implode("\t", $p) . "\n", $l)));
    rename(LINKS . '.tmp', LINKS);
}
function local($p) {
    $d = realpath(ROOT . ($p === '' ? '' : "/$p"));
    if ($d === false || ($d !== ROOT && !str_starts_with($d, ROOT . '/'))) fail('Cartella locale non trovata');
    return $d;
}
function http($url, $opt) {
    $r = @file_get_contents($url, false, stream_context_create(['http' => $opt + ['ignore_errors' => true]]));
    return json_decode($r ?: '', true) ?: [];
}
function graph($url, $body = null) {
    $t = http('https://login.microsoftonline.com/common/oauth2/v2.0/token', ['method' => 'POST',
        'header' => 'Content-Type: application/x-www-form-urlencoded',
        'content' => http_build_query(['client_id' => 'd50ca740-c83f-4d1b-b616-12c519384f0c', 'grant_type' => 'refresh_token',
            'refresh_token' => trim(@file_get_contents('/conf/refresh_token'))])]);
    if (empty($t['access_token'])) fail('Accesso a OneDrive non riuscito');
    $o = ['header' => "Authorization: Bearer {$t['access_token']}\r\nContent-Type: application/json"];
    if ($body !== null) $o += ['method' => 'POST', 'content' => json_encode($body)];
    $j = http($url, $o);
    if (!$j || isset($j['error'])) fail($j['error']['message'] ?? 'OneDrive non risponde');
    return $j;
}
function remote($p) {
    $b = 'https://graph.microsoft.com/v1.0/me/drive/root';
    return $p === '' ? "$b/children" : "$b:/" . implode('/', array_map('rawurlencode', explode('/', $p))) . ':/children';
}
function overlap($a, $b) { return str_starts_with("$a/", "$b/") || str_starts_with("$b/", "$a/"); }

// l'intestazione personalizzata blocca le richieste da altri siti
if (($_SERVER['HTTP_X_APP'] ?? '') !== '1') fail('Richiesta non valida');
$in = json_decode(file_get_contents('php://input'), true) ?: [];
$a = $in['a'] ?? ''; $side = $in['side'] ?? 'l';
$path = (string)($in['path'] ?? '');
if ($path !== '' && !valid($path)) fail('Percorso non valido');

if ($a === 'status') {
    $log = (string)@file_get_contents('/conf/t/log', false, null, max(0, (int)@filesize('/conf/t/log') - 60000));
    $done = strrpos($log, 'Sync with Microsoft OneDrive is complete');
    $start = strrpos($log, 'Starting a sync with Microsoft OneDrive');
    preg_match_all('/^.*(?:(?:Uploading|Downloading|Deleting|Creating) .*|ERROR.*|failed!)$/m', $log, $m);
    $recent = array_reverse(array_slice($m[0], -15));
    $state = !links() ? 'idle' : ($done !== false && ($start === false || $done > $start) ? 'ok' : 'busy');
    // errori dell'ultimo giro
    if ($state !== 'idle' && preg_match('/ERROR|failed!/', substr($log, (int)$start))) $state = 'error';
    exit(json_encode(['state' => $state, 'recent' => $recent]));
}
if ($a === 'list') {
    $items = [];
    if ($side === 'l') {
        $d = local($path);
        foreach (scandir($d) as $n) if ($n[0] !== '.') $items[] = ['name' => $n, 'dir' => is_dir("$d/$n")];
    } else {
        $url = remote($path) . '?$top=200&$select=name,folder';
        do {
            $j = graph($url);
            foreach ($j['value'] as $i) if ($i['name'][0] !== '.') $items[] = ['name' => $i['name'], 'dir' => isset($i['folder'])];
            $url = $j['@odata.nextLink'] ?? null;
        } while ($url);
    }
    usort($items, fn($x, $y) => [$y['dir'], 0] <=> [$x['dir'], 0] ?: strnatcasecmp($x['name'], $y['name']));
    exit(json_encode(['items' => $items, 'links' => links()]));
}
if ($a === 'mkdir') {
    $name = trim((string)($in['name'] ?? ''));
    if (str_contains($name, '/') || !valid($name)) fail('Nome non valido');
    if ($side === 'l') { if (!@mkdir(local($path) . "/$name")) fail('Impossibile creare (esiste già?)'); }
    else graph(remote($path), ['name' => $name, 'folder' => new stdClass, '@microsoft.graph.conflictBehavior' => 'fail']);
} elseif ($a === 'link') {
    $l = (string)($in['local'] ?? ''); $r = (string)($in['cloud'] ?? '');
    if (!valid($l) || !valid($r)) fail('Seleziona due cartelle');
    local($l);
    $all = links();
    foreach ($all as [$x, $y]) if (overlap($x, $l) || overlap($y, $r)) fail("Si sovrappone a $x ↔ $y");
    $all[] = [$l, $r];
    save($all);
} elseif ($a === 'unlink') {
    save(array_values(array_filter(links(), fn($p) => $p !== [(string)$in['local'], (string)$in['cloud']])));
} else fail('Azione sconosciuta');
echo json_encode(['ok' => true]);
