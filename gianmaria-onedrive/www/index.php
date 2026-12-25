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
$auth = is_file('/conf/auth_url') ? trim(file_get_contents('/conf/auth_url')) : '';
?><!doctype html><html lang="it"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OneDrive</title>
<style>body{font:16px system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem;color-scheme:light dark}input{width:100%;box-sizing:border-box;padding:.5rem;margin:.5rem 0}</style>
<h1>OneDrive</h1>
<p><?= htmlspecialchars($msg) ?></p>
<?php if ($linked): ?>
<?php readfile(__DIR__ . '/app.html'); ?>
<?php elseif ($auth): ?>
<ol><li><a href="<?= htmlspecialchars($auth) ?>" target="_blank" rel="noopener">Accedi a Microsoft</a></li>
<li>Quando compare la pagina bianca, copia l’indirizzo e incollalo qui.</li></ol>
<form method="post"><input name="url" required autocomplete="off"><button>Collega</button></form>
<?php else: ?>
<p>Avvio in corso: ricarica tra poco.</p>
<?php endif ?>
</html>
