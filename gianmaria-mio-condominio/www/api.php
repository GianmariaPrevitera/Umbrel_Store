<?php
date_default_timezone_set('Europe/Rome');
header('Content-Type: application/json; charset=utf-8');

$dir     = '/data';
$dbFile  = "$dir/Condominio.db";
$cfgFile = "$dir/config.json";

function out($data, $code = 200) {
    http_response_code($code);
    echo json_encode($data, JSON_UNESCAPED_UNICODE);
    exit;
}

function loadCfg($f) {
    return is_file($f) ? (json_decode(file_get_contents($f), true) ?: []) : [];
}

try {
    $db = new PDO("sqlite:$dbFile");
    $db->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
    $db->exec("CREATE TABLE IF NOT EXISTS rate (
        id INTEGER PRIMARY KEY AUTOINCREMENT, num INTEGER, data TEXT, descrizione TEXT,
        dovuto REAL, saldo REAL, scaduta INTEGER, stato TEXT, tipo TEXT)");
    @chmod($dbFile, 0666);
} catch (Throwable $e) {
    out(['error' => 'Database non accessibile'], 500);
}

$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

if ($method === 'GET') {
    $cfg = loadCfg($cfgFile);

    if (($_GET['action'] ?? '') === 'config') {
        out([
            'chat_id'      => $cfg['chat_id']  ?? '',
            'base_url'     => $cfg['base_url'] ?? '',
            'db_id'        => $cfg['db_id']    ?? '',
            'username'     => $cfg['username'] ?? '',
            'bot_token_set' => !empty($cfg['bot_token']),
            'password_set'  => !empty($cfg['password']),
        ]);
    }

    $rows = $db->query("SELECT * FROM rate ORDER BY tipo, data ASC")->fetchAll(PDO::FETCH_ASSOC);
    $last = is_file("$dir/last_sync") ? trim(file_get_contents("$dir/last_sync")) : null;
    out([
        'rows'       => $rows,
        'last_sync'  => $last,
        'configured' => !empty($cfg['db_id']) && !empty($cfg['username']) && !empty($cfg['password']),
    ]);
}

if ($method === 'POST') {
    $action = $_POST['action'] ?? '';

    if ($action === 'update') {                // segna come pagata
        $id = intval($_POST['id'] ?? 0);
        if ($id > 0) {
            $db->prepare("UPDATE rate SET stato = :s WHERE id = :id")
               ->execute([':s' => date('Y-m-d'), ':id' => $id]);
            out(['status' => 'ok']);
        }
        out(['error' => 'id non valido'], 400);
    }

    if ($action === 'undo') {                  // annulla pagamento manuale: il prossimo sync ricalcola lo stato
        $id = intval($_POST['id'] ?? 0);
        if ($id > 0) {
            $db->prepare("UPDATE rate SET stato = '' WHERE id = :id AND stato GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'")
               ->execute([':id' => $id]);
            @touch("$dir/sync.now");
            out(['status' => 'ok']);
        }
        out(['error' => 'id non valido'], 400);
    }

    if ($action === 'sync') {
        @touch("$dir/sync.now");
        @chmod("$dir/sync.now", 0666);
        out(['status' => 'ok']);
    }

    if ($action === 'config') {
        $old = loadCfg($cfgFile);
        $new = [
            'bot_token' => trim($_POST['bot_token'] ?? '') ?: ($old['bot_token'] ?? ''),
            'chat_id'   => trim($_POST['chat_id']   ?? ''),
            'base_url'  => rtrim(trim($_POST['base_url'] ?? ''), '/'),
            'db_id'     => trim($_POST['db_id']     ?? ''),
            'username'  => trim($_POST['username']  ?? ''),
            'password'  => ($_POST['password'] ?? '') !== '' ? $_POST['password'] : ($old['password'] ?? ''),
        ];

        // login di prova prima di salvare
        if ($new['db_id'] && $new['username'] && $new['password']) {
            $ch = curl_init('https://identity.cloud.danea.it/api/login/miocondominio');
            curl_setopt_array($ch, [
                CURLOPT_RETURNTRANSFER => true,
                CURLOPT_POST           => true,
                CURLOPT_TIMEOUT        => 20,
                CURLOPT_HTTPHEADER     => ['Content-Type: application/json'],
                CURLOPT_POSTFIELDS     => json_encode([
                    'dbId' => $new['db_id'], 'isAdmin' => false,
                    'username' => $new['username'], 'password' => $new['password'],
                ]),
            ]);
            $r = json_decode((string)curl_exec($ch), true);
            curl_close($ch);
            if (empty($r['access_token'])) {
                out(['error' => 'Login Danea non riuscito: controlla credenziali e ID database'], 400);
            }
        }

        file_put_contents($cfgFile, json_encode($new, JSON_PRETTY_PRINT));
        @chmod($cfgFile, 0666);
        @touch("$dir/sync.now");
        @chmod("$dir/sync.now", 0666);
        out(['status' => 'ok']);
    }
}

out(['error' => 'Richiesta non valida'], 400);
