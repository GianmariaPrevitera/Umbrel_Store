<?php
$linked = is_file('/conf/refresh_token');
$msg = '';
if ($_SERVER['REQUEST_METHOD'] === 'POST' && ($_SERVER['HTTP_SEC_FETCH_SITE'] ?? 'same-origin') === 'same-origin') {
    $r = trim($_POST['url'] ?? '');
    if (str_starts_with($r, 'https://login.microsoftonline.com/') && str_contains($r, 'code=')) {
        file_put_contents('/conf/response_url', $r);
        $msg = 'Inviato. Attendi qualche secondo e ricarica la pagina.';
    } else {
        $msg = 'URL non valido: copia tutto l’indirizzo della pagina bianca.';
    }
}
$map = '/conf/mappings.tsv';
$rows = is_file($map) ? file($map, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) : [];
function clean($p) {
    $p = trim(str_replace('\\', '/', $p), "/ \t\r\n");
    return preg_match('#[\t\r\n]|(^|/)\.\.?(/|$)#', $p) ? '' : $p;
}
$same = ($_SERVER['HTTP_SEC_FETCH_SITE'] ?? 'same-origin') === 'same-origin';
if ($_SERVER['REQUEST_METHOD'] === 'POST' && $same && isset($_POST['src'])) {
    $src = clean($_POST['src']); $dst = clean($_POST['dst']);
    if ($src && $dst) { $rows[] = "$src\t$dst"; file_put_contents($map, implode("\n", array_unique($rows)) . "\n"); }
    else $msg = 'Percorso non valido.';
}
if ($_SERVER['REQUEST_METHOD'] === 'POST' && $same && isset($_POST['del'])) {
    array_splice($rows, (int)$_POST['del'], 1);
    file_put_contents($map, $rows ? implode("\n", $rows) . "\n" : '');
}
function http($url, $opt) { return json_decode(@file_get_contents($url, false, stream_context_create(['http' => $opt])) ?: '', true); }
function folders() {
    $t = http('https://login.microsoftonline.com/common/oauth2/v2.0/token', ['method' => 'POST',
        'header' => 'Content-Type: application/x-www-form-urlencoded',
        'content' => http_build_query(['client_id' => 'd50ca740-c83f-4d1b-b616-12c519384f0c', 'grant_type' => 'refresh_token',
            'refresh_token' => trim(file_get_contents('/conf/refresh_token'))])]);
    if (empty($t['access_token'])) return [];
    $j = http('https://graph.microsoft.com/v1.0/me/drive/root/children?$top=200&$select=name,folder', ['header' => 'Authorization: Bearer ' . $t['access_token']]);
    return array_column(array_filter($j['value'] ?? [], fn($i) => isset($i['folder'])), 'name');
}
$auth = is_file('/conf/auth_url') ? trim(file_get_contents('/conf/auth_url')) : '';
?><!doctype html><html lang="it"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OneDrive</title>
<style>body{font:16px system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem;color-scheme:light dark}input{width:100%;box-sizing:border-box;padding:.5rem;margin:.5rem 0}</style>
<h1>OneDrive</h1>
<p><?= htmlspecialchars($msg) ?></p>
<?php if ($linked): ?>
<p>✅ Account collegato.</p>
<?php foreach ($rows as $i => $r): [$a, $b] = explode("\t", $r); ?>
<form method="post"><?= htmlspecialchars("$a → $b/$a") ?> <button name="del" value="<?= $i ?>">Rimuovi</button></form>
<?php endforeach ?>
<h2>Aggiungi cartella</h2>
<form method="post">
<label>Cartella OneDrive<input name="src" list="od" required placeholder="Documenti o Documenti/Lavoro"></label>
<datalist id="od"><?php foreach (folders() as $f) echo '<option value="' . htmlspecialchars($f) . '">'; ?></datalist>
<label>Cartella Umbrel di destinazione<input name="dst" list="um" required value="downloads/OneDrive"></label>
<datalist id="um"><?php foreach (array_merge(glob('/umbrel/*', GLOB_ONLYDIR), glob('/umbrel/*/*', GLOB_ONLYDIR)) as $d) echo '<option value="' . htmlspecialchars(substr($d, 8)) . '">'; ?></datalist>
<button>Aggiungi</button></form>
<?php elseif ($auth): ?>
<ol><li><a href="<?= htmlspecialchars($auth) ?>" target="_blank" rel="noopener">Accedi a Microsoft</a></li>
<li>Quando compare la pagina bianca, copia l’indirizzo e incollalo qui.</li></ol>
<form method="post"><input name="url" required autocomplete="off"><button>Collega</button></form>
<?php else: ?>
<p>Avvio in corso: ricarica tra poco.</p>
<?php endif ?>
</html>
