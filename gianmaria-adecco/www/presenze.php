<?php
/**
 * Backend della pagina presenze di Adecco BadgeBox.
 *
 * Tutto il backend è esposto come API JSON sotto api/ (percorso relativo alla pagina, quindi valido anche
 * sotto un Base URL); la vecchia forma presenze.php?a=<azione> funziona ancora.
 *   GET  api/dati?mese=YYYY-MM[&ferie=1]   dati del mese letti da BadgeBox (con ferie=1 anche le ferie dell'anno)
 *   POST api/timbra                        {"data","tipo","fasce","nota"}  crea il turno, sostituendo quelli del giorno
 *   POST api/ferie                         {"data","al","fasce","nota"}  richiesta di ferie per un giorno o un periodo (una per giorno lavorativo)
 *   POST api/elimina-giorno                {"data"}                        elimina tutti i turni del giorno
 *   POST api/timesheet                     {}                              invia il timesheet della settimana corrente
 *   GET  api/config                        {"configurata","username"} (la password non esce mai dal server)
 *   POST api/config-salva                  {"username","password"}         login di prova e salvataggio (password vuota = invariata)
 *   GET  api/impostazioni                  impostazioni generali + credenziali + esito dell'ultima esecuzione automatica
 *   POST api/impostazioni-salva            {"baseUrl","auto":{"attiva","ora","fasce","giorni":[1..7, al massimo 5]},"avviso":{"url","token"},"ferieOre"}
 *   GET  api/auto-stato                    esiti dell'ultima timbratura / timesheet automatici
 *   POST api/posizione                     {"citta"}  con Authorization: Bearer <chiave>: timbra (regolare se la città è di lavoro, altrimenti trasferta)
 *   POST api/posizione-chiave              {}         genera una nuova chiave per api/posizione
 *   POST api/auto-esegui                   {}                              esegue subito timbratura (e, a fine settimana, timesheet) come lo scheduler
 * Le modifiche manuali sono ammesse solo per la settimana corrente (lunedì-domenica); non si può timbrare dopo oggi.
 *
 * Impostazioni generali: settings.json nella cartella dati (DATA_DIR, di default ./data). Per ogni voce vale
 * il valore salvato dalla pagina, altrimenti la variabile d'ambiente (BASE_URL, AUTO_ATTIVA, AUTO_ORA, AUTO_FASCE, AUTO_GIORNI, AUTO_MODALITA, CITTA_LAVORO,
 * AVVISO_URL, AVVISO_TOKEN), altrimenti il predefinito. Le credenziali BadgeBox stanno in credentials.json.
 *
 * Base URL (come Jellyfin e Navidrome): se impostato (es. /adecco) l'app risponde su /adecco/ oltre che sulla
 * radice; /adecco viene reindirizzato a /adecco/. Serve il server con router.php: php -S 0.0.0.0:80 router.php
 *
 * Requisiti: PHP 7.4+ con l'estensione cURL oppure, in mancanza, allow_url_fopen attivo.
 * Variabile d'ambiente opzionale: BADGEBOX_URL.
 *
 * Timbratura automatica in background: servizio "scheduler" di docker-compose (php presenze.php auto), che
 * rilegge le impostazioni a ogni giro. Vedi la sezione "Timbratura automatica" più sotto.
 */

const BASE_URL_PREDEFINITA = 'https://adecco.badgebox.com';
const DEVICE_ID = '95a2d39d-0897-6f07-bb78-4fc383e4e44b';

const SESSIONE_TTL = 300;   // secondi in cui si riusa il login; 0 = nuovo login a ogni richiesta
const MAX_CORPO = 10000;    // byte massimi accettati nelle richieste POST

// Tipi di timbratura (campo id_track_voice): -1 normale, 251 smart working, 252 trasferta.
const TIPO_NORMALE = '-1';
const ID_VOCE_FERIE = '2555';   // sotto-tipologia "Ferie" delle richieste di assenza
const TIPI_VALIDI = ['-1', '251', '252'];
const ETICHETTE_TIPO = ['251' => 'smart working', '252' => 'trasferta'];

// Orari di default (08-13 14-20), usati se la richiesta non indica le fasce.
const ORARI_DEFAULT = [
    'CHECKIN_TIME' => '08:00',
    'PAUSE_IN_TIME' => '13:00',
    'PAUSE_OUT_TIME' => '14:00',
    'CHECKOUT_TIME' => '20:00',
];

if (!ini_get('date.timezone')) {
    date_default_timezone_set('Europe/Rome');
}

/** Errore da mostrare all'utente (nella pagina). */
class Errore extends Exception
{
}

function urlBase()
{
    return rtrim(getenv('BADGEBOX_URL') ?: BASE_URL_PREDEFINITA, '/');
}

function urlApi()
{
    return urlBase() . '/server/version_rc4_0';
}

// --- Parsing di date e orari ---------------------------------------------------

/** YYYY-MM-DD esistente a calendario (31 febbraio escluso). */
function dataValida($s)
{
    if (!preg_match('/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/', $s)) {
        return false;
    }
    list($anno, $mese, $giorno) = array_map('intval', explode('-', $s));
    return checkdate($mese, $giorno, $anno);
}

function fasciaValida($s)
{
    return (bool)preg_match('/^[0-9]{1,2}(:[0-9]{2})?-[0-9]{1,2}(:[0-9]{2})?$/', $s);
}

function tipoValido($s)
{
    return in_array($s, TIPI_VALIDI, true);
}

/** '8' o '08:30' -> '08:00' / '08:30'. null se non valido. */
function normalizzaOra($t)
{
    $parti = explode(':', $t, 2);
    $h = $parti[0];
    $m = isset($parti[1]) ? $parti[1] : '00';
    if (!preg_match('/^[0-9]{1,2}$/', $h) || !preg_match('/^[0-9]{2}$/', $m)) {
        return null;
    }
    if ((int)$h > 23 || (int)$m > 59) {
        return null;
    }
    return sprintf('%02d:%02d', (int)$h, (int)$m);
}

/** '08:30' -> minuti dalla mezzanotte. */
function inMinuti($t)
{
    return (int)substr($t, 0, 2) * 60 + (int)substr($t, 3, 2);
}

/** '08-13' o '08:30-13:00' -> ['08:00', '13:00']. */
function leggiFascia($r)
{
    $parti = explode('-', $r, 2);
    $inizio = normalizzaOra($parti[0]);
    $fine = normalizzaOra(isset($parti[1]) ? $parti[1] : '');
    if ($inizio === null || $fine === null) {
        throw new Errore("Fascia oraria non valida: '$r'.");
    }
    if (inMinuti($inizio) >= inMinuti($fine)) {
        throw new Errore("Fascia oraria non valida: '$r' (la fine deve seguire l'inizio).");
    }
    return [$inizio, $fine];
}

function nuovoTurno($ingresso, $uscita, $pausaDa = '', $pausaA = '')
{
    return ['time_in' => $ingresso, 'time_out' => $uscita, 'pause_in' => $pausaDa, 'pause_out' => $pausaA];
}

/** Una fascia = senza pausa; due fasce = la pausa è lo spazio tra le due. */
function turnoDaFasce(array $fasce)
{
    list($inizio, $fine) = leggiFascia($fasce[0]);
    $turno = nuovoTurno($inizio, $fine);
    if (count($fasce) === 2) {
        list($inizio2, $fine2) = leggiFascia($fasce[1]);
        if (!(inMinuti($turno['time_out']) < inMinuti($inizio2))) {
            throw new Errore('Le due fasce non devono sovrapporsi né toccarsi (serve una pausa).');
        }
        $turno['pause_in'] = $turno['time_out'];
        $turno['pause_out'] = $inizio2;
        $turno['time_out'] = $fine2;
    }
    return $turno;
}

/** Orari di default (08-13 14-20). */
function turnoDaEnv(array $env)
{
    $orari = [];
    foreach (['CHECKIN_TIME', 'PAUSE_IN_TIME', 'PAUSE_OUT_TIME', 'CHECKOUT_TIME'] as $nome) {
        $valore = isset($env[$nome]) && $env[$nome] !== '' ? $env[$nome] : ORARI_DEFAULT[$nome];
        $orari[$nome] = normalizzaOra($valore);
        if ($orari[$nome] === null) {
            throw new Errore('Errore: orari non validi (formato HH:MM).');
        }
    }
    $a = inMinuti($orari['CHECKIN_TIME']);
    $b = inMinuti($orari['PAUSE_IN_TIME']);
    $c = inMinuti($orari['PAUSE_OUT_TIME']);
    $d = inMinuti($orari['CHECKOUT_TIME']);
    if (!($a < $b && $b < $c && $c < $d)) {
        throw new Errore('Errore: gli orari devono essere in ordine (ingresso < pausa < uscita).');
    }
    return nuovoTurno($orari['CHECKIN_TIME'], $orari['CHECKOUT_TIME'], $orari['PAUSE_IN_TIME'], $orari['PAUSE_OUT_TIME']);
}

/** (lunedì, domenica) della settimana di oggi, come stringhe YYYY-MM-DD: i soli giorni modificabili. */
function settimanaCorrente()
{
    $oggi = new DateTimeImmutable('today');
    $lunedi = $oggi->modify('-' . ((int)$oggi->format('N') - 1) . ' days');
    $domenica = $lunedi->modify('+6 days');
    return [$lunedi, $domenica];
}

// --- Credenziali (credentials.json nella cartella dati) -------------------------

/** Credenziali non ancora salvate: la pagina mostra il form di configurazione. */
class CredenzialiMancanti extends Errore
{
}

function cartellaDati()
{
    $d = getenv('DATA_DIR');
    return rtrim($d !== false && $d !== '' ? $d : __DIR__ . '/data', '/');
}

function fileCredenziali()
{
    return cartellaDati() . '/credentials.json';
}

/** ['USERNAME' => ..., 'PASSWORD' => ...] oppure null se non sono salvate (o il file non è valido). */
function leggiCredenzialiSalvate()
{
    $file = fileCredenziali();
    if (!is_file($file)) {
        return null;
    }
    $d = json_decode((string)@file_get_contents($file), true);
    if (!is_array($d) || !isset($d['username'], $d['password'])
        || !is_string($d['username']) || !is_string($d['password'])
        || $d['username'] === '' || $d['password'] === '') {
        return null;
    }
    return ['USERNAME' => $d['username'], 'PASSWORD' => $d['password']];
}

function leggiCredenziali()
{
    $cred = leggiCredenzialiSalvate();
    if ($cred === null) {
        throw new CredenzialiMancanti('credenziali BadgeBox non configurate.');
    }
    return $cred;
}

/** Stato per la pagina: mai la password. */
function statoConfigurazione()
{
    $cred = leggiCredenzialiSalvate();
    return ['configurata' => $cred !== null, 'username' => $cred !== null ? $cred['USERNAME'] : ''];
}

/**
 * Salva le credenziali dopo un login di prova su BadgeBox (se fallisce non salva nulla).
 * Con la password vuota e credenziali già salvate si tiene la password attuale.
 */
function salvaCredenziali(array $corpo)
{
    $username = trim(isset($corpo['username']) && is_string($corpo['username']) ? $corpo['username'] : '');
    $password = isset($corpo['password']) && is_string($corpo['password']) ? $corpo['password'] : '';
    $attuali = leggiCredenzialiSalvate();
    if ($password === '' && $attuali !== null) {
        $password = $attuali['PASSWORD'];
    }
    if ($username === '' || $password === '') {
        throw new Errore('inserisci username e password.');
    }
    if (strlen($username) > 200 || strlen($password) > 200) {
        throw new Errore('username o password troppo lunghi.');
    }

    $bb = new BadgeBox($username, $password);
    $bb->connetti();

    $cartella = cartellaDati();
    if (!is_dir($cartella) && !@mkdir($cartella, 0700, true)) {
        throw new Errore('impossibile creare la cartella dati.');
    }
    $file = fileCredenziali();
    $tmp = $file . '.tmp';
    $json = json_encode(['username' => $username, 'password' => $password], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    if (@file_put_contents($tmp, $json, LOCK_EX) === false || !@chmod($tmp, 0600) || !@rename($tmp, $file)) {
        @unlink($tmp);
        throw new Errore('impossibile salvare le credenziali (cartella dati non scrivibile).');
    }

    if ($attuali !== null) {
        BadgeBox::dimenticaSessione($attuali);   // la sessione del vecchio utente non serve più
    }
    $bb->salvaSessione(['USERNAME' => $username, 'PASSWORD' => $password]);
    return ['ok' => true, 'username' => $username];
}

// --- Impostazioni generali -------------------------------------------------------

const FERIE_ORE_PREDEFINITE = 173;
const GIORNI_LAVORATIVI_MAX = 5;
const NOMI_GIORNI = [1 => 'lun', 2 => 'mar', 3 => 'mer', 4 => 'gio', 5 => 'ven', 6 => 'sab', 7 => 'dom'];

/** Giorni lavorativi come numeri ISO (1 = lunedì ... 7 = domenica), ordinati e senza doppioni. Accetta un array o "1,2,3". */
function normalizzaGiorni($valore)
{
    $lista = is_array($valore) ? $valore : explode(',', (string)$valore);
    $giorni = [];
    foreach ($lista as $g) {
        if (!is_numeric($g) || (int)$g != $g || $g < 1 || $g > 7) {
            throw new Errore('giorni lavorativi non validi (da 1 = lunedì a 7 = domenica).');
        }
        $giorni[(int)$g] = (int)$g;
    }
    sort($giorni);
    if (!$giorni || count($giorni) > GIORNI_LAVORATIVI_MAX) {
        throw new Errore('seleziona da 1 a ' . GIORNI_LAVORATIVI_MAX . ' giorni lavorativi.');
    }
    return $giorni;
}

function fileImpostazioni()
{
    return cartellaDati() . '/settings.json';
}

function leggiImpostazioniSalvate()
{
    $file = fileImpostazioni();
    $d = is_file($file) ? json_decode((string)@file_get_contents($file), true) : null;
    return is_array($d) ? $d : [];
}

function ambiente($nome, $predefinito)
{
    $v = getenv($nome);
    return $v === false || $v === '' ? $predefinito : $v;
}

/** '' (radice) oppure '/percorso' senza slash finale. Accetta anche un URL completo (ne usa il percorso). */
function normalizzaBaseUrl($valore)
{
    $v = trim((string)$valore);
    if ($v === '') {
        return '';
    }
    if (strpos($v, '://') !== false) {
        $v = (string)parse_url($v, PHP_URL_PATH);
    }
    $v = '/' . trim($v, '/');
    if ($v === '/') {
        return '';
    }
    if (strlen($v) > 100 || !preg_match('#^(/[A-Za-z0-9._~-]+)+$#', $v) || preg_match('#(^|/)\.+(/|$)#', $v)) {
        throw new Errore('Base URL non valido (esempio: /adecco).');
    }
    return $v;
}

/** Impostazioni in vigore: valore salvato, altrimenti variabile d'ambiente, altrimenti predefinito. */
function impostazioni()
{
    $s = leggiImpostazioniSalvate();
    $salvato = function ($gruppo, $chiave, $predefinito) use ($s) {
        $fonte = $gruppo === null ? $s : (isset($s[$gruppo]) && is_array($s[$gruppo]) ? $s[$gruppo] : []);
        return array_key_exists($chiave, $fonte) ? $fonte[$chiave] : $predefinito;
    };
    try {
        $base = normalizzaBaseUrl($salvato(null, 'baseUrl', ambiente('BASE_URL', '')));
    } catch (Errore $e) {
        $base = '';
    }
    try {
        $giorni = normalizzaGiorni($salvato('auto', 'giorni', ambiente('AUTO_GIORNI', '1,2,3,4,5')));
    } catch (Errore $e) {
        $giorni = [1, 2, 3, 4, 5];
    }
    $modalita = (string)$salvato('auto', 'modalita', ambiente('AUTO_MODALITA', 'orario'));
    if (!in_array($modalita, ['orario', 'posizione'], true)) {
        $modalita = 'orario';
    }
    $attivaEnv = !in_array(strtolower(trim((string)ambiente('AUTO_ATTIVA', '1'))), ['0', 'no', 'false', 'off'], true);
    return [
        'baseUrl' => $base,
        'auto' => [
            'attiva' => (bool)$salvato('auto', 'attiva', $attivaEnv),
            'ora' => (string)$salvato('auto', 'ora', ambiente('AUTO_ORA', '06:00')),
            'fasce' => (string)$salvato('auto', 'fasce', ambiente('AUTO_FASCE', '09-13 14-18')),
            'giorni' => $giorni,
            'modalita' => $modalita,
        ],
        'posizione' => [
            'cittaLavoro' => (string)$salvato('posizione', 'cittaLavoro', ambiente('CITTA_LAVORO', '')),
            'chiave' => (string)$salvato('posizione', 'chiave', ''),
        ],
        'avviso' => [
            'url' => (string)$salvato('avviso', 'url', ambiente('AVVISO_URL', '')),
            'token' => (string)$salvato('avviso', 'token', ambiente('AVVISO_TOKEN', '')),
        ],
        'ferieOre' => (float)$salvato(null, 'ferieOre', FERIE_ORE_PREDEFINITE),
    ];
}

/** Per la pagina: tutto tranne password e token, che non escono mai dal server. */
function statoImpostazioni()
{
    $i = impostazioni();
    $esiti = leggiStatoAuto();
    if (isset($esiti['giorno'])) {
        $esiti = ['timbratura' => $esiti];   // formato delle versioni 1.5.x
    }
    return [
        'baseUrl' => $i['baseUrl'],
        'auto' => $i['auto'],
        'avviso' => ['url' => $i['avviso']['url'], 'tokenImpostato' => $i['avviso']['token'] !== ''],
        'ferieOre' => $i['ferieOre'],
        'posizione' => ['cittaLavoro' => $i['posizione']['cittaLavoro'], 'chiaveImpostata' => $i['posizione']['chiave'] !== ''],
        'credenziali' => statoConfigurazione(),
        'autoStato' => $esiti ?: new stdClass(),
    ];
}

/** Scrive settings.json in modo atomico (permessi 0600: può contenere la chiave della posizione). */
function scriviFileImpostazioni(array $s)
{
    $cartella = cartellaDati();
    if (!is_dir($cartella) && !@mkdir($cartella, 0700, true)) {
        throw new Errore('impossibile creare la cartella dati.');
    }
    $file = fileImpostazioni();
    $tmp = $file . '.tmp';
    if (@file_put_contents($tmp, json_encode($s, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES), LOCK_EX) === false
        || !@chmod($tmp, 0600) || !@rename($tmp, $file)) {
        @unlink($tmp);
        throw new Errore('impossibile salvare le impostazioni (cartella dati non scrivibile).');
    }
}

/** Genera (e salva) una nuova chiave per l'endpoint della posizione; la vecchia smette di valere. */
function generaChiavePosizione()
{
    $s = leggiImpostazioniSalvate();
    $s['posizione'] = isset($s['posizione']) && is_array($s['posizione']) ? $s['posizione'] : [];
    $s['posizione']['chiave'] = bin2hex(random_bytes(16));
    scriviFileImpostazioni($s);
    return ['chiave' => $s['posizione']['chiave']];
}

/** Valida e salva le sole voci presenti nel corpo; le altre restano come sono. */
function salvaImpostazioni(array $corpo)
{
    $s = leggiImpostazioniSalvate();

    if (array_key_exists('baseUrl', $corpo)) {
        $s['baseUrl'] = normalizzaBaseUrl(is_string($corpo['baseUrl']) ? $corpo['baseUrl'] : '');
    }

    if (isset($corpo['auto']) && is_array($corpo['auto'])) {
        $a = $corpo['auto'];
        $ora = impostazioni()['auto'];
        $attiva = array_key_exists('attiva', $a) ? (bool)$a['attiva'] : $ora['attiva'];
        $orario = isset($a['ora']) && is_string($a['ora']) ? trim($a['ora']) : $ora['ora'];
        $fasce = isset($a['fasce']) && is_string($a['fasce']) ? preg_replace('/\s+/', ' ', trim($a['fasce'])) : $ora['fasce'];
        $giorni = array_key_exists('giorni', $a) ? $a['giorni'] : $ora['giorni'];
        $modalita = isset($a['modalita']) && is_string($a['modalita']) ? $a['modalita'] : $ora['modalita'];
        $conf = costruisciConfigAuto($attiva, $orario, $fasce, $giorni, $modalita);   // solleva Errore se non valide
        $s['auto'] = ['attiva' => $conf['attiva'], 'ora' => $conf['ora'], 'fasce' => $fasce, 'giorni' => $conf['giorni'], 'modalita' => $conf['modalita']];
    }

    if (isset($corpo['avviso']) && is_array($corpo['avviso'])) {
        $a = $corpo['avviso'];
        $s['avviso'] = isset($s['avviso']) && is_array($s['avviso']) ? $s['avviso'] : [];
        if (array_key_exists('url', $a)) {
            $url = trim(is_string($a['url']) ? $a['url'] : '');
            if ($url !== '' && (strlen($url) > 300 || !preg_match('#^https?://#i', $url) || !filter_var($url, FILTER_VALIDATE_URL))) {
                throw new Errore("URL dell'avviso non valido.");
            }
            $s['avviso']['url'] = $url;
        }
        if (isset($a['token']) && is_string($a['token']) && $a['token'] !== '') {
            if (strlen($a['token']) > 500) {
                throw new Errore("token dell'avviso troppo lungo.");
            }
            $s['avviso']['token'] = $a['token'];   // token vuoto = invariato
        }
    }

    if (array_key_exists('ferieOre', $corpo)) {
        if (!is_numeric($corpo['ferieOre']) || $corpo['ferieOre'] < 0 || $corpo['ferieOre'] > 1000) {
            throw new Errore('monte ore ferie non valido (da 0 a 1000).');
        }
        $s['ferieOre'] = round((float)$corpo['ferieOre'], 2);
    }

    if (isset($corpo['posizione']) && is_array($corpo['posizione']) && array_key_exists('cittaLavoro', $corpo['posizione'])) {
        $citta = is_string($corpo['posizione']['cittaLavoro']) ? trim($corpo['posizione']['cittaLavoro']) : '';
        if (strlen($citta) > 200) {
            throw new Errore('elenco delle città troppo lungo.');
        }
        $s['posizione'] = isset($s['posizione']) && is_array($s['posizione']) ? $s['posizione'] : [];
        $s['posizione']['cittaLavoro'] = $citta;
    }

    scriviFileImpostazioni($s);
    return statoImpostazioni();
}

// --- Client BadgeBox -----------------------------------------------------------

/** Messaggio d'errore se la risposta contiene un campo ERROR, altrimenti null. */
function messaggioErrore($risposta)
{
    if (is_array($risposta) && !empty($risposta['ERROR'])) {
        $errore = $risposta['ERROR'];
        if (is_array($errore)) {
            return isset($errore['MESSAGE']) ? (string)$errore['MESSAGE'] : 'errore sconosciuto';
        }
        return (string)$errore;
    }
    return null;
}

/** Legge un valore annidato (es. scava($r, 'user', 'session')); null se manca. */
function scava($oggetto, ...$chiavi)
{
    foreach ($chiavi as $chiave) {
        if (!is_array($oggetto) || !array_key_exists($chiave, $oggetto)) {
            return null;
        }
        $oggetto = $oggetto[$chiave];
    }
    return $oggetto;
}

class BadgeBox
{
    private $username;
    private $password;
    public $session = '';
    public $idEmpl = '';
    public $lang = '';
    public $timezone = '';
    public $csrf = '';

    public function __construct($username, $password)
    {
        $this->username = $username;
        $this->password = $password;
    }

    // -- trasporto --
    public static function http($url, $campi = null, array $intestazioni = [])
    {
        $intestazioni[] = 'User-Agent: Mozilla/5.0';
        $intestazioni[] = 'Expect:';
        $corpo = is_array($campi) ? http_build_query($campi, '', '&', PHP_QUERY_RFC3986) : $campi;   // array = form urlencoded, stringa = corpo già pronto

        if (function_exists('curl_init')) {
            $opzioni = [
                CURLOPT_RETURNTRANSFER => true,
                CURLOPT_FOLLOWLOCATION => true,
                CURLOPT_CONNECTTIMEOUT => 15,
                CURLOPT_TIMEOUT => 60,
                CURLOPT_HTTPHEADER => $intestazioni,
            ];
            if ($corpo !== null) {
                $opzioni[CURLOPT_POST] = true;
                $opzioni[CURLOPT_POSTFIELDS] = $corpo;
            }
            $ch = curl_init($url);
            curl_setopt_array($ch, $opzioni);
            $testo = curl_exec($ch);   // come curl -s: anche con errori HTTP si legge il corpo
            if ($testo === false) {
                $errore = curl_error($ch);
                curl_close($ch);
                throw new Errore("Errore di rete su $url: $errore");
            }
            curl_close($ch);
            return (string)$testo;
        }

        if (ini_get('allow_url_fopen')) {   // senza cURL: stream di PHP
            $http = ['method' => $corpo !== null ? 'POST' : 'GET', 'header' => implode("\r\n", $intestazioni),
                'timeout' => 60, 'ignore_errors' => true, 'follow_location' => 1];
            if ($corpo !== null) {
                $http['content'] = $corpo;
            }
            $testo = @file_get_contents($url, false, stream_context_create(['http' => $http]));
            if ($testo === false) {
                throw new Errore("Errore di rete su $url (estensione cURL non disponibile, provato con gli stream di PHP).");
            }
            return (string)$testo;
        }

        throw new Errore('serve l\'estensione PHP cURL (pacchetto php-curl) oppure allow_url_fopen attivo.');
    }

    private static function json($testo)
    {
        $dati = json_decode($testo, true);
        return json_last_error() === JSON_ERROR_NONE ? $dati : null;
    }

    // -- autenticazione --
    public function login()
    {
        $testo = self::http(urlApi() . '/user/login',
            ['username' => $this->username, 'password' => $this->password],
            ['Content-Type: application/x-www-form-urlencoded; charset=UTF-8']);
        $risposta = self::json($testo);
        $messaggio = messaggioErrore($risposta);
        if ($messaggio !== null) {
            throw new Errore("Login fallito: $messaggio");
        }
        $sessione = scava($risposta, 'user', 'session');
        if (!$sessione) {
            throw new Errore("Errore: sessione non ottenuta. Risposta: $testo");
        }
        $this->session = (string)$sessione;
        $this->idEmpl = (string)scava($risposta, 'user', 'id');
        $this->lang = (string)(scava($risposta, 'user', 'language') ?: 'it');
        $this->timezone = (string)(scava($risposta, 'agency', 'timezone') ?: 'Europe/Rome');
    }

    public function leggiCsrf()
    {
        $testo = self::http(urlBase() . '/app/javascript_1_9/CSFR.min.js.php');
        if (!preg_match('/CSFR_TOKEN="([^"]*)"/', $testo, $m) || $m[1] === '') {
            throw new Errore('Errore: CSFR_TOKEN non ottenuto.');
        }
        $this->csrf = $m[1];
    }

    public function connetti()
    {
        $this->login();
        $this->leggiCsrf();
    }

    // -- chiamate API --
    private function post($endpoint, array $extra, $cookie = true)
    {
        $campi = array_merge(
            ['session' => $this->session, 'id_empl' => $this->idEmpl],
            $extra,
            [
                'lang' => $this->lang,
                'device_id' => DEVICE_ID,
                'device_platform' => 'www',
                'device_name' => 'Web site 43',
                'app_version' => '1.0',
                'csfr_token' => $this->csrf,
                'timezone' => $this->timezone,
            ]
        );
        $intestazioni = [
            'Content-Type: application/x-www-form-urlencoded; charset=UTF-8',
            'X-Requested-With: XMLHttpRequest',
        ];
        if ($cookie) {   // il browser autentica anche via cookie "code"
            $intestazioni[] = 'Accept: application/json, text/javascript, */*; q=0.01';
            $intestazioni[] = 'Cookie: code=' . $this->session;
        }
        $testo = self::http(urlApi() . '/' . $endpoint, $campi, $intestazioni);
        return [$testo, self::json($testo)];
    }

    /** Risposta completa di record/all (records, requests, user...) tra due date YYYY-MM-DD. */
    public function leggiTurni($dal, $al)
    {
        list($testo, $risposta) = $this->post('record/all', [
            'from' => "$dal 00:00:00",
            'to' => "$al 23:59:00",
            'id_contract' => '',
        ]);
        $messaggio = messaggioErrore($risposta);
        if ($messaggio !== null) {
            throw new Errore("Lettura turni fallita: $messaggio");
        }
        if (!is_array(scava($risposta, 'records'))) {
            throw new Errore("Errore: risposta inattesa da record/all: $testo");
        }
        return $risposta;
    }

    /** Turni del giorno YYYY-MM-DD. */
    public function turniDelGiorno($giorno)
    {
        $turni = [];
        foreach ($this->leggiTurni($giorno, $giorno)['records'] as $t) {
            if (is_array($t) && isset($t['day']) && $t['day'] === $giorno) {
                $turni[] = $t;
            }
        }
        return $turni;
    }

    public function eliminaTurno($id)
    {
        if (!preg_match('/^[0-9]+$/', (string)$id)) {
            throw new Errore("Id non valido: '$id' (atteso numerico).");
        }
        list($testo, $risposta) = $this->post('record/delete', ['id' => (string)$id]);
        $messaggio = messaggioErrore($risposta);
        if ($messaggio !== null) {
            throw new Errore("Eliminazione turno $id fallita: $messaggio");
        }
        if (scava($risposta, 'MESSAGE') !== 'ok') {
            throw new Errore("Turno $id: risposta inattesa: $testo");
        }
    }

    /** Crea il turno del giorno YYYY-MM-DD. */
    public function creaTurno($giorno, array $turno, $tipo = TIPO_NORMALE, $nota = '')
    {
        list($anno, $mese, $gg) = explode('-', $giorno);
        $data = "$gg-$mese-$anno";
        $pausaDa = $pausaA = '';
        if ($turno['pause_in'] !== '') {
            $pausaDa = $data . ' ' . $turno['pause_in'];
            $pausaA = $data . ' ' . $turno['pause_out'];
        }
        $campi = [
            'checkbox' => '1',
            'date' => $data,
            'null' => '-1',
            'checkin_d' => $data,
            'fk-checkin_d' => "$gg/$mese/$anno",
            'adc_checkin_h' => $turno['time_in'],
            'checkout_d' => $data,
            'fk-checkout_d' => "$gg/$mese/$anno",
            'adc_checkout_h' => $turno['time_out'],
            'adc_pause_in_h' => $turno['pause_in'],
            'adc_pause_out_h' => $turno['pause_out'],
            'id_contract' => '-1',
            'place' => '56235',
            'id_track_voice' => $tipo,
        ];
        if ($nota !== '') {
            $campi['note'] = $nota;
        }
        $campi += [
            'day' => 'undefined',
            'fields' => '[]',
            'checkin' => $data . ' ' . $turno['time_in'],
            'checkout' => $data . ' ' . $turno['time_out'],
            'pausein' => $pausaDa,
            'pauseout' => $pausaA,
            'group_tags' => '[]',
        ];
        list($testo, $risposta) = $this->post('record/create', $campi, false);
        $messaggio = messaggioErrore($risposta);
        if ($messaggio !== null) {
            throw new Errore("Timbratura del $data fallita: $messaggio");
        }
        return $testo;
    }

    /**
     * Richiesta di ferie per il giorno YYYY-MM-DD (leave/create). Il modulo di BadgeBox è multipart e
     * autentica con il cookie "code"; le pause sono gli intervalli da togliere all'assenza.
     */
    public function creaRichiestaFerie($giorno, array $turno, $nota = '')
    {
        list($anno, $mese, $gg) = explode('-', $giorno);
        $oggi = date('Y-m-d');
        list($oa, $om, $og) = explode('-', $oggi);
        $pause = $turno['pause_in'] !== '' ? [['start' => $turno['pause_in'], 'end' => $turno['pause_out']]] : [];
        $data = "$gg/$mese/$anno";
        $coppie = [
            ['from_user', (string)$this->idEmpl],
            ['type', '1'],
            ['id_voice_1', ID_VOCE_FERIE],
            ['id_voice_3', '2558'],
            ['id_voice_4', '7587'],
            ['id_voice_5', '1:7583'],
            ['day', $giorno],
            ['fk-day', $data],
            ['from', $oggi],
            ['fk-ref_date', "$og/$om/$oa"],
            ['protocol', ''],
            ['from', $giorno],
            ['fk-from', $data],
            ['h_from', $turno['time_in']],
            ['h_to', $turno['time_out']],
            ['h_pause_from', $turno['pause_in']],
            ['h_pause_to', $turno['pause_out']],
            ['minutes', '0'],
            ['id_contract', '-1'],
            ['note', $nota],
            ['files', '', true],
            ['id_voice', ID_VOCE_FERIE],
            ['pauses', json_encode($pause)],
            ['acpt_0', '0'],
            ['approve', '0'],
        ];
        $confine = '----WebKitFormBoundary' . bin2hex(random_bytes(8));
        $corpo = '';
        foreach ($coppie as $c) {
            $corpo .= "--$confine\r\n";
            if (isset($c[2])) {   // campo file vuoto, come lo invia il browser
                $corpo .= 'Content-Disposition: form-data; name="' . $c[0] . "\"; filename=\"\"\r\nContent-Type: application/octet-stream\r\n\r\n\r\n";
            } else {
                $corpo .= 'Content-Disposition: form-data; name="' . $c[0] . "\"\r\n\r\n" . $c[1] . "\r\n";
            }
        }
        $corpo .= "--$confine--\r\n";
        $query = http_build_query([
            'lang' => $this->lang,
            'device_id' => DEVICE_ID,
            'device_platform' => 'www',
            'device_name' => 'Web site 43',
            'app_version' => '1.0',
            'csfr_token' => $this->csrf,
            'session' => $this->session,
        ], '', '&', PHP_QUERY_RFC3986);
        $testo = self::http(urlApi() . '/leave/create?' . $query, $corpo, [
            'Content-Type: multipart/form-data; boundary=' . $confine,
            'Accept: */*',
            'X-Requested-With: XMLHttpRequest',
            'Origin: ' . urlBase(),
            'Referer: ' . urlBase() . '/app/requests.php?param=',
            'Cookie: code=' . $this->session,
        ]);
        $messaggio = messaggioErrore(self::json($testo));
        if ($messaggio !== null) {
            throw new Errore("Richiesta ferie del $gg-$mese-$anno fallita: $messaggio");
        }
        return $testo;
    }

    /** Crea il timesheet (timesheet/create) per il periodo dal-al, date YYYY-MM-DD. */
    public function creaTimesheet($dal, $al)
    {
        list($testo, $risposta) = $this->post('timesheet/create', [
            'from_user' => $this->idEmpl,
            'from' => $dal,
            'to' => $al,
            'ref_to' => $al,
            'ref_from' => $dal,
            'id_contract' => '-1',
            'requests' => '',
        ]);
        $messaggio = messaggioErrore($risposta);
        if ($messaggio !== null) {
            throw new Errore("Invio timesheet fallito: $messaggio");
        }
        if (!is_array($risposta)) {
            throw new Errore('Invio timesheet: risposta inattesa: ' . substr(trim($testo), 0, 200));
        }
        return $risposta;
    }

    /** Elimina tutti i turni del giorno. Ritorna quanti ne ha eliminati. */
    public function eliminaGiorno($giorno)
    {
        $turni = $this->turniDelGiorno($giorno);
        foreach ($turni as $t) {
            $this->eliminaTurno($t['id']);
        }
        return count($turni);
    }

    /**
     * Timbratura manuale: elimina i turni già presenti e crea il nuovo. Se non riesce a leggerli
     * o a eliminarli non crea nulla (niente doppioni). Ritorna quanti turni ha sostituito.
     */
    public function sostituisciGiorno($giorno, array $turno, $tipo = TIPO_NORMALE, $nota = '')
    {
        try {
            $presenti = $this->turniDelGiorno($giorno);
        } catch (Errore $e) {
            throw new Errore("Impossibile leggere i turni esistenti del $giorno: non creo nulla. (" . $e->getMessage() . ')');
        }
        foreach ($presenti as $t) {
            try {
                $this->eliminaTurno($t['id']);
            } catch (Errore $e) {
                throw new Errore('Eliminazione dei turni esistenti non riuscita, non creo la nuova timbratura. (' . $e->getMessage() . ')');
            }
        }
        $this->creaTurno($giorno, $turno, $tipo, $nota);
        return count($presenti);
    }

    // -- sessione riusabile tra una richiesta e l'altra (PHP non ha memoria condivisa) --
    private static function fileSessione(array $cred)
    {
        return sys_get_temp_dir() . '/presenze_' . md5(urlBase() . '|' . $cred['USERNAME']) . '.json';
    }

    public static function daSessioneSalvata(array $cred)
    {
        $file = self::fileSessione($cred);
        if (SESSIONE_TTL <= 0 || !is_file($file)) {
            return null;
        }
        $d = json_decode((string)@file_get_contents($file), true);
        if (!is_array($d) || !isset($d['scade']) || $d['scade'] < time()) {
            return null;
        }
        foreach (['session', 'id_empl', 'lang', 'timezone', 'csrf'] as $campo) {
            if (!isset($d[$campo]) || $d[$campo] === '') {
                return null;
            }
        }
        $bb = new BadgeBox($cred['USERNAME'], $cred['PASSWORD']);
        $bb->session = (string)$d['session'];
        $bb->idEmpl = (string)$d['id_empl'];
        $bb->lang = (string)$d['lang'];
        $bb->timezone = (string)$d['timezone'];
        $bb->csrf = (string)$d['csrf'];
        return $bb;
    }

    public function salvaSessione(array $cred)
    {
        if (SESSIONE_TTL <= 0) {
            return;
        }
        $file = self::fileSessione($cred);
        $dati = json_encode([
            'session' => $this->session, 'id_empl' => $this->idEmpl, 'lang' => $this->lang,
            'timezone' => $this->timezone, 'csrf' => $this->csrf, 'scade' => time() + SESSIONE_TTL,
        ]);
        if (@file_put_contents($file, $dati, LOCK_EX) !== false) {
            @chmod($file, 0600);
        }
    }

    public static function dimenticaSessione(array $cred)
    {
        @unlink(self::fileSessione($cred));
    }
}

/**
 * Esegue $operazione($bb) con un client BadgeBox autenticato.
 *
 * Il login (con il token CSRF) si fa una volta ogni SESSIONE_TTL secondi e viene riusato dalle
 * richieste successive. Se con la sessione riusata l'operazione fallisce (per esempio perché è
 * scaduta) si rifà il login e si riprova una sola volta: le operazioni usate qui si possono
 * ripetere senza effetti doppi.
 */
function conClient(array $cred, callable $operazione)
{
    $bb = BadgeBox::daSessioneSalvata($cred);
    if ($bb !== null) {
        try {
            return $operazione($bb);
        } catch (Errore $e) {
            BadgeBox::dimenticaSessione($cred);   // sessione probabilmente scaduta
        }
    }
    $bb = new BadgeBox($cred['USERNAME'], $cred['PASSWORD']);
    $bb->connetti();
    $bb->salvaSessione($cred);
    return $operazione($bb);
}

// --- Dal formato BadgeBox al formato della pagina --------------------------------

/** Legge un campo che può arrivare già decodificato o come JSON in una stringa: ritorna un array. */
function comeArray($valore)
{
    if (is_string($valore) && trim($valore) !== '') {
        $letto = json_decode($valore, true);
        $valore = json_last_error() === JSON_ERROR_NONE ? $letto : null;
    }
    return is_array($valore) ? $valore : [];
}

function eLista(array $a)
{
    return $a === [] || array_keys($a) === range(0, count($a) - 1);
}

/** Toglie le pause (HH:MM) dall'intervallo inizio-fine e ritorna i tratti rimasti. */
function spezzaIntervallo($inizio, $fine, array $pause)
{
    usort($pause, function ($x, $y) {
        return strcmp($x['start'], $y['start']);
    });
    $tratti = [];
    $corrente = $inizio;
    foreach ($pause as $pausa) {
        if (strcmp($pausa['start'], $corrente) > 0) {
            $tratti[] = [$corrente, strcmp($pausa['start'], $fine) < 0 ? $pausa['start'] : $fine];
        }
        if (strcmp($pausa['end'], $corrente) > 0) {
            $corrente = $pausa['end'];
        }
    }
    if (strcmp($corrente, $fine) < 0) {
        $tratti[] = [$corrente, $fine];
    }
    return array_values(array_filter($tratti, function ($t) {
        return strcmp($t[0], $t[1]) < 0;
    }));
}

/**
 * Assenze approvate (state 1, voce di assenza) trasformate in tratti orari per giorno.
 * Ritorna [['day' => '2026-09-16', 'start' => '09:00', 'end' => '13:00', 'label' => 'ROL'], ...].
 */
function assenzeDalMese(array $richieste, $ym)
{
    $assenze = [];
    foreach ($richieste as $r) {
        if (!is_array($r)
            || (string)(isset($r['state']) ? $r['state'] : '') !== '1'
            || (string)(isset($r['voice_absence']) ? $r['voice_absence'] : '') !== '1') {
            continue;
        }
        $inizio = substr((string)(isset($r['h_start']) ? $r['h_start'] : ''), 0, 5);
        $fine = substr((string)(isset($r['h_end']) ? $r['h_end'] : ''), 0, 5);
        if ($inizio === '' || $fine === '' || strcmp($inizio, $fine) >= 0) {
            continue;
        }
        $pause = [];
        foreach (comeArray(isset($r['pauses']) ? $r['pauses'] : null) as $x) {
            if (is_array($x) && !empty($x['start']) && !empty($x['end'])) {
                $pause[] = ['start' => substr((string)$x['start'], 0, 5), 'end' => substr((string)$x['end'], 0, 5)];
            }
        }
        $nota = '';
        foreach (['note', 'notes', 'description'] as $chiave) {   // testo libero della richiesta, se presente
            if (isset($r[$chiave]) && is_string($r[$chiave]) && trim($r[$chiave]) !== '') {
                $nota = trim($r[$chiave]);
                break;
            }
        }
        $giorniSchema = comeArray(isset($r['value_schema_days']) ? $r['value_schema_days'] : null);
        $giorni = eLista($giorniSchema) ? [] : array_keys($giorniSchema);
        if (!$giorni) {
            $giorni = [isset($r['start']) ? $r['start'] : null];
        }
        foreach ($giorni as $giorno) {
            if (strpos((string)$giorno, $ym . '-') !== 0) {
                continue;
            }
            foreach (spezzaIntervallo($inizio, $fine, $pause) as $tratto) {
                $assenze[] = [
                    'day' => (string)$giorno,
                    'start' => $tratto[0],
                    'end' => $tratto[1],
                    'label' => (string)(isset($r['voice_name']) ? $r['voice_name'] : ''),
                    'note' => $nota,
                ];
            }
        }
    }
    return $assenze;
}

/**
 * Legge da BadgeBox turni e assenze del mese. Ritorna [turni, assenze, utente].
 */
function leggiMese($ym, array $cred)
{
    $ultimo = (new DateTimeImmutable("$ym-01"))->format('t');
    $risposta = conClient($cred, function ($bb) use ($ym, $ultimo) {
        return $bb->leggiTurni("$ym-01", "$ym-$ultimo");
    });

    $turni = [];
    foreach ($risposta['records'] as $t) {
        if (!is_array($t)) {
            continue;
        }
        $giorno = isset($t['day']) ? (string)$t['day'] : '';
        $entrata = isset($t['checkin']) ? (string)$t['checkin'] : '';
        $uscita = isset($t['checkout']) ? (string)$t['checkout'] : '';
        if ($giorno === '' || $entrata === '' || $uscita === '' || strpos($giorno, $ym . '-') !== 0) {
            continue;
        }
        $turni[] = [
            'day' => $giorno,
            'checkin' => $entrata,
            'checkout' => $uscita,
            'id_track_voice' => (string)(isset($t['id_track_voice']) ? $t['id_track_voice'] : '-1'),
            'notes' => [
                trim((string)(!empty($t['ckin_note']) ? $t['ckin_note'] : '')),
                trim((string)(!empty($t['ckout_note']) ? $t['ckout_note'] : '')),
            ],
        ];
    }
    usort($turni, function ($a, $b) {
        return strcmp($a['day'] . ' ' . $a['checkin'], $b['day'] . ' ' . $b['checkin']);
    });

    $richieste = isset($risposta['requests']) && is_array($risposta['requests']) ? $risposta['requests'] : [];
    $utente = isset($risposta['user']) && is_array($risposta['user']) ? $risposta['user'] : [];
    return [
        $turni,
        assenzeDalMese($richieste, $ym),
        [
            'name' => isset($utente['name']) ? $utente['name'] : '',
            'surname' => isset($utente['surname']) ? $utente['surname'] : '',
        ],
    ];
}

/**
 * {"2026-10-1": {"punches": [{"time": "09:00 - 13:00", "type": "-1"}], "note": "..."}}
 *
 * type = id_track_voice di BadgeBox (-1 regolare, 251 smart working, 252 trasferta);
 * le assenze (ferie, ROL, permessi...) hanno type "absence". Etichette e colori li decide la pagina.
 */
function costruisciAttendance(array $turni, array $assenze)
{
    $giorni = [];

    $chiaveGiorno = function ($giorno) {
        list($anno, $mese, $g) = array_map('intval', explode('-', $giorno));
        return "$anno-$mese-$g";
    };
    $voce = function ($giorno) use (&$giorni, $chiaveGiorno) {
        $k = $chiaveGiorno($giorno);
        if (!isset($giorni[$k])) {
            $giorni[$k] = ['punti' => [], 'note' => []];
        }
        return $k;
    };

    foreach ($turni as $t) {
        $k = $voce($t['day']);
        $inizio = substr($t['checkin'], 11, 5);
        $giorni[$k]['punti'][] = [$inizio, ['time' => $inizio . ' - ' . substr($t['checkout'], 11, 5), 'type' => $t['id_track_voice']]];
        foreach ($t['notes'] as $nota) {
            if ($nota !== '' && !in_array($nota, $giorni[$k]['note'], true)) {
                $giorni[$k]['note'][] = $nota;
            }
        }
    }

    foreach ($assenze as $a) {
        $k = $voce($a['day']);
        $giorni[$k]['punti'][] = [$a['start'], ['time' => $a['start'] . ' - ' . $a['end'], 'type' => 'absence', 'label' => $a['label']]];
        if ($a['note'] !== '' && !in_array($a['note'], $giorni[$k]['note'], true)) {
            $giorni[$k]['note'][] = $a['note'];
        }
    }

    $risultato = [];
    foreach ($giorni as $k => $v) {
        $punti = $v['punti'];
        usort($punti, function ($x, $y) {
            return strcmp($x[0], $y[0]);
        });
        $voceGiorno = ['punches' => array_map(function ($p) {
            return $p[1];
        }, $punti)];
        if ($v['note']) {
            $voceGiorno['note'] = implode(' · ', $v['note']);
        }
        $risultato[$k] = $voceGiorno;
    }
    return $risultato;
}

/**
 * Festività nazionali del mese, con il nome nelle note. Nei giorni lavorativi sono assenze "Festività" (orario del
 * turno automatico, es. 09-13 e 14-18); negli altri (domeniche, sabati...) solo il tag, senza ore.
 * Se BadgeBox ha già turni o assenze in quel giorno restano quelli; se ci sono turni lavorati si aggiungono i tag Festività e Lavorato.
 */
function aggiungiFestivita(array $attendance, $ym)
{
    list($anno, $mese) = array_map('intval', explode('-', $ym));
    $auto = impostazioni()['auto'];
    try {
        $turno = costruisciConfigAuto(true, '06:00', $auto['fasce'], $auto['giorni'])['turno'];
        $festivita = festivitaItalia($anno);
    } catch (Errore $e) {
        return $attendance;
    }
    $tratti = $turno['pause_in'] !== ''
        ? [[$turno['time_in'], $turno['pause_in']], [$turno['pause_out'], $turno['time_out']]]
        : [[$turno['time_in'], $turno['time_out']]];
    foreach ($festivita as $data => $nome) {
        $data = (string)$data;
        if (strpos($data, sprintf('%04d-%02d-', $anno, $mese)) !== 0) {
            continue;
        }
        $chiave = $anno . '-' . $mese . '-' . (int)substr($data, 8, 2);
        if (isset($attendance[$chiave])) {
            // Festività lavorata: restano i turni reali, con il tag rosso "Festività" e quello verde "Lavorato".
            // Smart working e trasferta implicano già il lavoro: in quel caso niente tag "Lavorato".
            $lavorato = false;
            $implicito = false;
            foreach ($attendance[$chiave]['punches'] as $punto) {
                if (!isset($punto['type']) || $punto['type'] !== 'absence') {
                    $lavorato = true;
                    if (isset($punto['type']) && in_array((string)$punto['type'], ['251', '252'], true)) {
                        $implicito = true;
                    }
                }
            }
            if ($lavorato) {
                $tag = [['label' => 'Festività', 'color' => 'red']];
                if (!$implicito) {
                    $tag[] = ['label' => 'Lavorato', 'color' => 'green'];
                }
                $attendance[$chiave]['tags'] = $tag;
                $nota = isset($attendance[$chiave]['note']) ? trim((string)$attendance[$chiave]['note']) : '';
                $attendance[$chiave]['note'] = $nota !== '' ? "$nome · $nota" : $nome;
            }
            continue;
        }
        if (in_array((int)date('N', strtotime($data)), $auto['giorni'], true)) {
            $voce = ['punches' => array_map(function ($t) {
                return ['time' => $t[0] . ' - ' . $t[1], 'type' => 'absence', 'label' => 'Festività'];
            }, $tratti)];
        } else {
            $voce = ['punches' => [], 'tags' => [['label' => 'Festività', 'color' => 'red']]];
        }
        $voce['note'] = $nome;
        $attendance[$chiave] = $voce;
    }
    return $attendance;
}

function datiDelMese($ym, array $cred, $conFerie = false)
{
    list($turni, $assenze, $utente) = leggiMese($ym, $cred);
    $attendance = aggiungiFestivita(costruisciAttendance($turni, $assenze), $ym);
    $dati = [
        'month' => $ym,
        'generated' => date('d/m/Y H:i'),
        'user' => $utente,
        'attendance' => $attendance ?: new stdClass(),
        'vacationBudgetMinutes' => (int)round(impostazioni()['ferieOre'] * 60),
    ];
    if ($conFerie) {
        $dati['vacationMinutes'] = minutiFerieAnno((int)substr($ym, 0, 4), $cred);
    }
    return $dati;
}

/**
 * Minuti di ferie approvate in tutto l'anno (assenze con "ferie" nel nome), per il monte ore annuale.
 * null se BadgeBox non risponde: la pagina mostra "—" e ci riprova al caricamento successivo.
 */
function minutiFerieAnno($anno, array $cred)
{
    try {
        $risposta = conClient($cred, function ($bb) use ($anno) {
            return $bb->leggiTurni("$anno-01-01", "$anno-12-31");
        });
    } catch (Errore $e) {
        return null;
    }
    $richieste = isset($risposta['requests']) && is_array($risposta['requests']) ? $risposta['requests'] : [];
    $minuti = function ($orario) {
        list($h, $m) = array_map('intval', explode(':', $orario));
        return $h * 60 + $m;
    };
    $totale = 0;
    for ($mese = 1; $mese <= 12; $mese++) {
        foreach (assenzeDalMese($richieste, sprintf('%04d-%02d', $anno, $mese)) as $a) {
            if (stripos($a['label'], 'ferie') !== false) {
                $totale += $minuti($a['end']) - $minuti($a['start']);
            }
        }
    }
    return $totale;
}

// --- Scritture (timbra / elimina) ----------------------------------------------

function giornoDellaRichiesta(array $corpo, $ancheFuturo = true)
{
    $giorno = isset($corpo['data']) ? (string)$corpo['data'] : '';
    if (!dataValida($giorno)) {
        throw new Errore('data non valida (atteso YYYY-MM-DD).');
    }
    list($lunedi, $domenica) = settimanaCorrente();
    if ($giorno < $lunedi->format('Y-m-d') || $giorno > $domenica->format('Y-m-d')) {
        throw new Errore(sprintf('modifiche consentite solo nella settimana corrente (%s - %s).',
            $lunedi->format('d/m'), $domenica->format('d/m')));
    }
    if (!$ancheFuturo && $giorno > date('Y-m-d')) {
        throw new Errore('non è possibile anticipare le timbrature: solo fino a oggi.');
    }
    return $giorno;
}

function descriviTimbratura($giorno, array $turno, $etichetta = '', $nota = '')
{
    list($anno, $mese, $gg) = explode('-', $giorno);
    $pausa = $turno['pause_in'] !== '' ? 'pausa ' . $turno['pause_in'] . '-' . $turno['pause_out'] : 'senza pausa';
    $extra = ($etichetta !== '' ? ", $etichetta" : '') . ($nota !== '' ? ", nota \"$nota\"" : '');
    return "Timbratura del $gg-$mese-$anno inviata ({$turno['time_in']}-{$turno['time_out']}, $pausa$extra).";
}

/** Timbratura manuale di un giorno: stesse regole di `timbratura.py [tipo] [DATA] [fasce] [nota]`. */
/** Fasce dal corpo della richiesta (al massimo due, formato 09-13); [] = orario predefinito. */
function fasceDalCorpo(array $corpo)
{
    $fasce = isset($corpo['fasce']) ? $corpo['fasce'] : [];
    $fasceOk = is_array($fasce) && count($fasce) <= 2;
    if ($fasceOk) {
        foreach ($fasce as $f) {
            if (!is_string($f) || !fasciaValida($f)) {
                $fasceOk = false;
            }
        }
    }
    if (!$fasceOk) {
        throw new Errore('fasce non valide (al massimo due, formato 08-13).');
    }
    return array_values($fasce);
}

/**
 * Richiesta di ferie per un giorno o un periodo (data, al facoltativo): una richiesta per ogni giorno
 * lavorativo (secondo le impostazioni), senza festivi nazionali. Si ferma al primo errore dicendo quanti giorni erano già partiti.
 */
function richiediFerie(array $corpo, array $cred)
{
    $dal = isset($corpo['data']) ? (string)$corpo['data'] : '';
    $al = isset($corpo['al']) && $corpo['al'] !== '' ? (string)$corpo['al'] : $dal;
    if (!dataValida($dal) || !dataValida($al)) {
        throw new Errore('date non valide (atteso YYYY-MM-DD).');
    }
    if ($al < $dal) {
        throw new Errore('la data finale precede quella iniziale.');
    }
    $inizio = new DateTimeImmutable($dal);
    $fine = new DateTimeImmutable($al);
    if ($inizio->diff($fine)->days > 30) {
        throw new Errore('periodo troppo lungo (massimo 31 giorni per richiesta).');
    }
    $fasce = fasceDalCorpo($corpo);
    $nota = trim(isset($corpo['nota']) ? (string)$corpo['nota'] : '');
    $turno = $fasce ? turnoDaFasce($fasce) : turnoDaEnv($cred);

    $giorni = [];
    $festivi = [];
    $lavorativi = impostazioni()['auto']['giorni'];
    for ($g = $inizio; $g <= $fine; $g = $g->modify('+1 day')) {
        $anno = (int)$g->format('Y');
        if (!isset($festivi[$anno])) {
            $festivi[$anno] = festiviItalia($anno);
        }
        if (in_array((int)$g->format('N'), $lavorativi, true) && !in_array($g->format('Y-m-d'), $festivi[$anno], true)) {
            $giorni[] = $g->format('Y-m-d');
        }
    }
    if (!$giorni) {
        throw new Errore('nel periodo non ci sono giorni lavorativi (giorni non lavorativi e festivi esclusi).');
    }

    $inviati = 0;
    foreach ($giorni as $giorno) {
        try {
            conClient($cred, function ($bb) use ($giorno, $turno, $nota) {
                return $bb->creaRichiestaFerie($giorno, $turno, $nota);
            });
        } catch (Errore $e) {
            throw new Errore($e->getMessage() . ($inviati ? " (richieste già inviate: $inviati)" : ''));
        }
        $inviati++;
    }

    $orario = $turno['time_in'] . '-' . $turno['time_out']
        . ($turno['pause_in'] !== '' ? ', pausa ' . $turno['pause_in'] . '-' . $turno['pause_out'] : ', senza pausa');
    $quando = $inviati === 1
        ? date('d/m/Y', strtotime($giorni[0]))
        : $inviati . ' giorni, dal ' . date('d/m', strtotime($giorni[0])) . ' al ' . date('d/m', strtotime($giorni[$inviati - 1]));
    return ['ok' => true, 'giorni' => $inviati, 'messaggio' => "Richiesta ferie inviata: $quando ($orario)."];
}

function timbra(array $corpo, array $cred)
{
    $giorno = giornoDellaRichiesta($corpo, false);
    $tipo = isset($corpo['tipo']) ? (string)$corpo['tipo'] : TIPO_NORMALE;
    if (!tipoValido($tipo)) {
        throw new Errore('tipo non valido (ammessi: -1, 251, 252).');
    }
    $fasce = fasceDalCorpo($corpo);
    $nota = trim(isset($corpo['nota']) ? (string)$corpo['nota'] : '');
    $turno = $fasce ? turnoDaFasce($fasce) : turnoDaEnv($cred);
    $sostituiti = conClient($cred, function ($bb) use ($giorno, $turno, $tipo, $nota) {
        return $bb->sostituisciGiorno($giorno, $turno, $tipo, $nota);
    });
    $etichetta = isset(ETICHETTE_TIPO[$tipo]) ? ETICHETTE_TIPO[$tipo] : '';
    return ['ok' => true, 'sostituiti' => $sostituiti, 'messaggio' => descriviTimbratura($giorno, $turno, $etichetta, $nota)];
}

function eliminaGiornoRichiesta(array $corpo, array $cred)
{
    $giorno = giornoDellaRichiesta($corpo);
    return ['ok' => true, 'eliminati' => conClient($cred, function ($bb) use ($giorno) {
        return $bb->eliminaGiorno($giorno);
    })];
}

/**
 * Periodo del timesheet: di norma lunedì-domenica della settimana di oggi, ma non esce dal mese di oggi.
 * Se il mese finisce a metà settimana (es. giovedì) il periodo va dal lunedì a quel giorno; il giorno
 * dopo, nel mese nuovo, parte dal giorno 1. Così il timesheet va inviato ogni domenica e a fine mese.
 */
function periodoTimesheet()
{
    $oggi = new DateTimeImmutable('today');
    list($lunedi, $domenica) = settimanaCorrente();
    $inizioMese = $oggi->modify('first day of this month');
    $fineMese = $oggi->modify('last day of this month');
    $dal = $lunedi > $inizioMese ? $lunedi : $inizioMese;
    $al = $domenica < $fineMese ? $domenica : $fineMese;
    return [$dal, $al];
}

/** Invia il timesheet del periodo corrente: il periodo lo decide il server, non la richiesta. */
function inviaTimesheet(array $cred)
{
    list($da, $a) = periodoTimesheet();
    $dal = $da->format('Y-m-d');
    $al = $a->format('Y-m-d');
    conClient($cred, function ($bb) use ($dal, $al) {
        return $bb->creaTimesheet($dal, $al);
    });
    return ['ok' => true, 'dal' => $dal, 'al' => $al,
        'messaggio' => 'Timesheet inviato (' . $da->format('d/m') . ' - ' . $a->format('d/m') . ').'];
}

// --- Timbratura automatica in background -------------------------------------------
// Avviata dal servizio "scheduler" di docker-compose:  php presenze.php auto
// Nei giorni lavorativi (default lunedì-venerdì), dall'ora indicata in poi, timbra il turno. Non timbra nei festivi
// nazionali, se il giorno ha già un turno o se c'è un'assenza (ferie, ROL...). Se BadgeBox non risponde non
// si riprova: l'errore va nei log e parte un avviso (AVVISO_URL / AVVISO_TOKEN). L'ultimo giorno lavorativo della settimana, dopo la timbratura, invia anche il
// timesheet della settimana (lunedì-domenica, diviso a fine mese). Esiti dell'ultimo giorno in auto-stato.json.
// Prova a mano (timbra e, a fine settimana, invia il timesheet, davvero):  php presenze.php auto-adesso

function logAuto($messaggio)
{
    if (defined('STDOUT')) {
        fwrite(STDOUT, '[' . date('Y-m-d H:i:s') . '] ' . $messaggio . "\n");
    }
}

/** Manda un avviso al webhook delle impostazioni (url, con il token come Bearer). Non solleva errori: se fallisce lo scrive nei log. */
function inviaAvviso($testo)
{
    $avviso = impostazioni()['avviso'];
    $url = $avviso['url'];
    if ($url === '') {
        return;
    }
    $intestazioni = ['Content-Type: application/json'];
    $token = $avviso['token'];
    if ($token !== '') {
        $intestazioni[] = 'Authorization: Bearer ' . $token;
    }
    $ch = curl_init($url);
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_POSTFIELDS => json_encode(['text' => $testo], JSON_UNESCAPED_UNICODE),
        CURLOPT_HTTPHEADER => $intestazioni,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_CONNECTTIMEOUT => 10,
        CURLOPT_TIMEOUT => 15,
    ]);
    $risposta = curl_exec($ch);
    $codice = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $errore = curl_error($ch);
    curl_close($ch);
    if ($risposta === false || $codice < 200 || $codice >= 300) {
        logAuto("avviso non inviato (HTTP $codice $errore)");
    } else {
        logAuto("avviso inviato: $testo");
    }
}

/**
 * Valida e prepara la configurazione della timbratura automatica (ora HH:MM, fasce "09-13 14-18", giorni lavorativi).
 * Due fasce che si toccano ("09-13 13-18") diventano un turno unico senza pausa (09:00-18:00).
 */
function costruisciConfigAuto($attiva, $oraTesto, $fasceTesto, $giorniValore = [1, 2, 3, 4, 5], $modalita = 'orario')
{
    $giorni = normalizzaGiorni($giorniValore);
    if (!in_array($modalita, ['orario', 'posizione'], true)) {
        throw new Errore('modalità non valida (orario o posizione).');
    }
    $ora = normalizzaOra(trim((string)$oraTesto));
    if ($ora === null) {
        throw new Errore('ora della timbratura automatica non valida (formato HH:MM).');
    }
    $fasce = preg_split('/\s+/', trim((string)$fasceTesto));
    if (count($fasce) > 2) {
        throw new Errore('fasce non valide: al massimo due, per esempio "09-13 14-18".');
    }
    foreach ($fasce as $f) {
        if (!fasciaValida($f)) {
            throw new Errore("fascia non valida: '$f'.");
        }
    }
    if (count($fasce) === 2) {
        list($inizio1, $fine1) = leggiFascia($fasce[0]);
        list($inizio2, $fine2) = leggiFascia($fasce[1]);
        if ($fine1 === $inizio2) {
            $fasce = [$inizio1 . '-' . $fine2];
        }
    }
    return ['attiva' => (bool)$attiva, 'ora' => $ora, 'fasce' => implode(' ', $fasce), 'giorni' => $giorni, 'modalita' => $modalita, 'turno' => turnoDaFasce($fasce)];
}

/** Configurazione automatica in vigore (dalle impostazioni, riletta a ogni giro dello scheduler). */
function configAutomazione()
{
    $a = impostazioni()['auto'];
    return costruisciConfigAuto($a['attiva'], $a['ora'], $a['fasce'], $a['giorni'], $a['modalita']);
}

// -- festivi nazionali: API Nager.Date (con cache nella cartella dati), calendario interno se non risponde --

/** Lunedì dell'Angelo (giorno dopo la Pasqua gregoriana), YYYY-MM-DD. */
function pasquetta($anno)
{
    $a = $anno % 19;
    $b = intdiv($anno, 100);
    $c = $anno % 100;
    $d = intdiv($b, 4);
    $e = $b % 4;
    $f = intdiv($b + 8, 25);
    $g = intdiv($b - $f + 1, 3);
    $h = (19 * $a + $b - $d - $g + 15) % 30;
    $i = intdiv($c, 4);
    $k = $c % 4;
    $l = (32 + 2 * $e + 2 * $i - $h - $k) % 7;
    $m = intdiv($a + 11 * $h + 22 * $l, 451);
    $mese = intdiv($h + $l - 7 * $m + 114, 31);
    $giorno = (($h + $l - 7 * $m + 114) % 31) + 1;
    return (new DateTimeImmutable(sprintf('%04d-%02d-%02d', $anno, $mese, $giorno)))->modify('+1 day')->format('Y-m-d');
}

/** Calendario interno (data => nome), usato se l'API dei festivi non risponde. */
function festivitaInterne($anno)
{
    $festivita = [
        "$anno-01-01" => 'Capodanno',
        "$anno-01-06" => 'Epifania',
        "$anno-04-25" => 'Festa della Liberazione',
        "$anno-05-01" => 'Festa dei Lavoratori',
        "$anno-06-02" => 'Festa della Repubblica',
        "$anno-08-15" => 'Assunzione di Maria Vergine',
        "$anno-11-01" => 'Ognissanti',
        "$anno-12-08" => 'Immacolata Concezione',
        "$anno-12-25" => 'Natale',
        "$anno-12-26" => 'Santo Stefano',
    ];
    $lunedi = pasquetta($anno);
    $festivita[(new DateTimeImmutable($lunedi))->modify('-1 day')->format('Y-m-d')] = 'Pasqua';
    $festivita[$lunedi] = "Lunedì dell'Angelo";
    ksort($festivita);
    return $festivita;
}

/** Festività nazionali dell'anno come data => nome: API Nager.Date (con cache nella cartella dati), calendario interno se non risponde. */
function festivitaItalia($anno)
{
    $file = cartellaDati() . "/festivita-$anno.json";
    if (is_file($file)) {
        $cache = json_decode((string)@file_get_contents($file), true);
        if (is_array($cache) && $cache) {
            return $cache;
        }
    }
    try {
        $lista = json_decode(BadgeBox::http("https://date.nager.at/api/v3/PublicHolidays/$anno/IT"), true);
        $festivita = [];
        if (is_array($lista)) {
            foreach ($lista as $x) {
                if (is_array($x) && isset($x['date']) && is_string($x['date']) && dataValida($x['date'])
                    && (!isset($x['global']) || $x['global'])) {
                    $nome = isset($x['localName']) && is_string($x['localName']) && trim($x['localName']) !== ''
                        ? trim($x['localName'])
                        : (isset($x['name']) && is_string($x['name']) ? trim($x['name']) : 'Festività');
                    $festivita[$x['date']] = $nome;
                }
            }
        }
        if (count($festivita) >= 8) {   // risposta plausibile: l'Italia ha 11-12 festività nazionali
            ksort($festivita);
            $cartella = cartellaDati();
            if (is_dir($cartella) || @mkdir($cartella, 0700, true)) {
                @file_put_contents($file, json_encode($festivita, JSON_UNESCAPED_UNICODE), LOCK_EX);
            }
            return $festivita;
        }
        logAuto('API festivi: risposta inattesa, uso il calendario interno.');
    } catch (Errore $e) {
        logAuto('API festivi non raggiungibile, uso il calendario interno. (' . $e->getMessage() . ')');
    }
    return festivitaInterne($anno);
}

/** Solo le date delle festività nazionali dell'anno. */
function festiviItalia($anno)
{
    return array_keys(festivitaItalia($anno));
}

// -- stato dell'ultima esecuzione --

function fileStatoAuto()
{
    return cartellaDati() . '/auto-stato.json';
}

function leggiStatoAuto()
{
    $d = is_file(fileStatoAuto()) ? json_decode((string)@file_get_contents(fileStatoAuto()), true) : null;
    return is_array($d) ? $d : [];
}

function scriviStatoAuto(array $stato)
{
    $cartella = cartellaDati();
    if (!is_dir($cartella) && !@mkdir($cartella, 0700, true)) {
        throw new Errore('impossibile creare la cartella dati.');
    }
    $tmp = fileStatoAuto() . '.tmp';
    if (@file_put_contents($tmp, json_encode($stato, JSON_UNESCAPED_UNICODE), LOCK_EX) === false || !@rename($tmp, fileStatoAuto())) {
        @unlink($tmp);
        throw new Errore('impossibile salvare lo stato della timbratura automatica.');
    }
}

/**
 * Timbra il giorno se serve. Ritorna ['esito' => 'timbrato'|'saltato', 'messaggio' => ...];
 * Errore se qualcosa non va (non si riprova: parte un avviso). Sicura da ripetere: se il turno esiste già non ne crea un altro.
 */
function eseguiAutomazione($giorno, array $conf, $tipo = TIPO_NORMALE)
{
    $data = new DateTimeImmutable($giorno);
    if (!in_array((int)$data->format('N'), $conf['giorni'], true)) {
        return ['esito' => 'saltato', 'messaggio' => 'giorno non lavorativo'];
    }
    if (in_array($giorno, festiviItalia((int)$data->format('Y')), true)) {
        return ['esito' => 'saltato', 'messaggio' => 'festivo nazionale'];
    }
    return conClient(leggiCredenziali(), function ($bb) use ($giorno, $conf, $tipo) {
        $risposta = $bb->leggiTurni($giorno, $giorno);
        foreach ($risposta['records'] as $t) {
            if (is_array($t) && isset($t['day']) && $t['day'] === $giorno) {
                return ['esito' => 'saltato', 'messaggio' => 'turno già presente'];
            }
        }
        $richieste = isset($risposta['requests']) && is_array($risposta['requests']) ? $risposta['requests'] : [];
        foreach (assenzeDalMese($richieste, substr($giorno, 0, 7)) as $a) {
            if ($a['day'] === $giorno) {
                return ['esito' => 'saltato', 'messaggio' => 'assenza' . ($a['label'] !== '' ? ' (' . $a['label'] . ')' : '')];
            }
        }
        $bb->creaTurno($giorno, $conf['turno'], $tipo);
        $etichetta = isset(ETICHETTE_TIPO[$tipo]) ? ETICHETTE_TIPO[$tipo] : '';
        return ['esito' => 'timbrato', 'messaggio' => descriviTimbratura($giorno, $conf['turno'], $etichetta)];
    });
}

/**
 * Periodi del timesheet dell'ultimo giorno lavorativo: la settimana lunedì-domenica, divisa a fine mese se lo attraversa.
 * Un periodo che inizia dopo oggi (mese nuovo non ancora iniziato) resta fuori: lo si invia a mano.
 */
function periodiTimesheetVenerdi(DateTimeImmutable $oggi)
{
    list($lunedi, $domenica) = settimanaCorrente();
    $fineMese = $lunedi->modify('last day of this month');
    $periodi = [[$lunedi, $domenica < $fineMese ? $domenica : $fineMese]];
    if ($domenica > $fineMese) {
        $periodi[] = [$fineMese->modify('+1 day'), $domenica];
    }
    return array_values(array_filter($periodi, function ($p) use ($oggi) {
        return $p[0] <= $oggi;
    }));
}

/**
 * Invia il timesheet della settimana (solo l'ultimo giorno lavorativo della settimana, a prescindere da festivi e assenze).
 * $fatti = periodi già inviati oggi: si aggiorna man mano, così un nuovo tentativo non li reinvia.
 */
function eseguiTimesheetAutomatico(array $conf, array &$fatti)
{
    $oggi = new DateTimeImmutable('today');
    if ((int)$oggi->format('N') !== max($conf['giorni'])) {
        return ['esito' => 'saltato', 'messaggio' => "oggi non è l'ultimo giorno lavorativo della settimana"];
    }
    $cred = leggiCredenziali();
    $inviati = [];
    foreach (periodiTimesheetVenerdi($oggi) as $periodo) {
        $dal = $periodo[0]->format('Y-m-d');
        $al = $periodo[1]->format('Y-m-d');
        if (in_array("$dal|$al", $fatti, true)) {
            continue;
        }
        conClient($cred, function ($bb) use ($dal, $al) {
            return $bb->creaTimesheet($dal, $al);
        });
        $fatti[] = "$dal|$al";
        $inviati[] = $periodo[0]->format('d/m') . ' - ' . $periodo[1]->format('d/m');
    }
    return $inviati
        ? ['esito' => 'inviato', 'messaggio' => 'timesheet inviato (' . implode(', ', $inviati) . ')']
        : ['esito' => 'saltato', 'messaggio' => 'timesheet già inviato'];
}

/** Il compito va eseguito una sola volta al giorno, dall'ora indicata: riuscito, saltato o fallito, non si riprova. */
function compitoDaEseguire(array $prec, $oggi, DateTimeImmutable $adesso, array $conf)
{
    if (isset($prec['giorno']) && $prec['giorno'] === $oggi) {
        return false;
    }
    return $adesso->format('H:i') >= $conf['ora'];
}

/**
 * Un giro di controllo: timbratura del giorno e, a fine settimana, timesheet. Ogni compito ha il suo stato
 * (auto-stato.json); un errore non si ritenta, manda un avviso. Ritorna gli esiti dei compiti eseguiti in questo giro.
 */
function passoAutomazione(array $conf, $forza = false, $posizione = null)
{
    $adesso = new DateTimeImmutable('now');
    $oggi = $adesso->format('Y-m-d');
    $stato = leggiStatoAuto();
    if (isset($stato['giorno'])) {
        $stato = ['timbratura' => $stato];   // formato delle versioni 1.5.x
    }
    $tipo = $posizione !== null ? $posizione['tipo'] : TIPO_NORMALE;
    $eseguiti = [];
    foreach (['timbratura', 'timesheet'] as $nome) {
        $prec = isset($stato[$nome]) && is_array($stato[$nome]) ? $stato[$nome] : [];
        if ($nome === 'timesheet' && !$forza && (int)$adesso->format('N') !== max($conf['giorni'])) {
            continue;
        }
        if (!$forza) {
            if ($posizione === null) {
                // Scheduler: in modalità posizione lavora solo chi manda la posizione.
                if ($conf['modalita'] === 'posizione' || !compitoDaEseguire($prec, $oggi, $adesso, $conf)) {
                    continue;
                }
            } elseif (isset($prec['giorno'], $prec['esito']) && $prec['giorno'] === $oggi && $prec['esito'] !== 'errore') {
                continue;   // già fatto (o saltato) oggi; un errore si può ritentare alla prossima posizione
            }
        }
        $fatti = isset($prec['giorno'], $prec['fatti']) && $prec['giorno'] === $oggi && is_array($prec['fatti'])
            ? $prec['fatti'] : [];
        try {
            $r = $nome === 'timbratura' ? eseguiAutomazione($oggi, $conf, $tipo) : eseguiTimesheetAutomatico($conf, $fatti);
        } catch (Errore $e) {
            $r = ['esito' => 'errore', 'messaggio' => $e->getMessage()];
        }
        $nuovo = ['giorno' => $oggi, 'esito' => $r['esito'], 'messaggio' => $r['messaggio'], 'aggiornato' => $adesso->format('c')];
        if ($nome === 'timesheet') {
            $nuovo['fatti'] = $fatti;
        } elseif ($posizione !== null) {
            $nuovo['citta'] = $posizione['citta'];
            $nuovo['tipo'] = $tipo;
        }
        $stato[$nome] = $nuovo;
        scriviStatoAuto($stato);
        logAuto("$nome - " . $r['esito'] . ': ' . $r['messaggio']);
        if ($r['esito'] === 'errore') {
            inviaAvviso($nome === 'timbratura' ? 'timbratura non effettuata in automatico' : 'timesheet non inviato in automatico');
        }
        $eseguiti[$nome] = $nuovo;
    }
    return $eseguiti;
}

// -- posizione dal telefono (Comandi rapidi dell'iPhone) --

/** Minuscolo, senza accenti né punteggiatura: "Milano", "milano " e "MILANO" sono la stessa città. */
function normalizzaCitta($testo)
{
    $t = function_exists('mb_strtolower') ? mb_strtolower(trim((string)$testo), 'UTF-8') : strtolower(trim((string)$testo));
    $t = strtr($t, ['à' => 'a', 'á' => 'a', 'è' => 'e', 'é' => 'e', 'ì' => 'i', 'í' => 'i', 'ò' => 'o', 'ó' => 'o', 'ù' => 'u', 'ú' => 'u']);
    return trim((string)preg_replace('/[^a-z0-9]+/', ' ', $t));
}

/** La città ricevuta è una delle città di lavoro (elenco separato da virgole)? */
function cittaDiLavoro($citta, $elenco)
{
    $cercata = normalizzaCitta($citta);
    foreach (preg_split('/[,;]/', (string)$elenco) as $voce) {
        if (normalizzaCitta($voce) !== '' && normalizzaCitta($voce) === $cercata) {
            return true;
        }
    }
    return false;
}

/**
 * Posizione ricevuta: in modalità "posizione" timbra il giorno (con le stesse regole dell'orario: giorni
 * lavorativi, festivi, turno già presente, assenze) come regolare se la città è di lavoro, altrimenti come
 * trasferta. L'ultimo giorno lavorativo della settimana invia anche il timesheet.
 */
function ricevutaPosizione(array $corpo)
{
    $conf = configAutomazione();
    if (!$conf['attiva']) {
        return ['esito' => 'saltato', 'messaggio' => 'timbratura automatica disattivata'];
    }
    if ($conf['modalita'] !== 'posizione') {
        return ['esito' => 'saltato', 'messaggio' => 'la timbratura è impostata a orario: posizione ignorata'];
    }
    $citta = '';
    foreach (['citta', 'città', 'city'] as $chiave) {
        if (isset($corpo[$chiave]) && is_string($corpo[$chiave]) && trim($corpo[$chiave]) !== '') {
            $citta = trim($corpo[$chiave]);
            break;
        }
    }
    if ($citta === '' || strlen($citta) > 100) {
        throw new Errore('città mancante o non valida (campo "citta").');
    }
    $elenco = impostazioni()['posizione']['cittaLavoro'];
    if (trim($elenco) === '') {
        throw new Errore('imposta la città di lavoro nelle Impostazioni.');
    }
    $tipo = cittaDiLavoro($citta, $elenco) ? TIPO_NORMALE : '252';
    $eseguiti = passoAutomazione($conf, false, ['citta' => $citta, 'tipo' => $tipo]);
    $tim = isset($eseguiti['timbratura']) ? $eseguiti['timbratura'] : null;
    return [
        'esito' => $tim ? $tim['esito'] : 'saltato',
        'messaggio' => $tim ? $tim['messaggio'] : 'oggi è già stato elaborato',
        'citta' => $citta,
        'tipo' => $tipo === '252' ? 'trasferta' : 'normale',
        'eseguiti' => $eseguiti ?: new stdClass(),
    ];
}

/** Chiave dell'endpoint: Authorization: Bearer <chiave>, oppure X-Api-Key, oppure il campo "chiave". */
function chiaveRichiesta(array $corpo)
{
    $h = isset($_SERVER['HTTP_AUTHORIZATION']) ? trim((string)$_SERVER['HTTP_AUTHORIZATION']) : '';
    if (stripos($h, 'Bearer ') === 0) {
        return trim(substr($h, 7));
    }
    if (!empty($_SERVER['HTTP_X_API_KEY'])) {
        return trim((string)$_SERVER['HTTP_X_API_KEY']);
    }
    return isset($corpo['chiave']) && is_string($corpo['chiave']) ? trim($corpo['chiave']) : '';
}

/** Corpo della richiesta della posizione: JSON oppure modulo (i Comandi rapidi possono mandare entrambi). */
function leggiCorpoPosizione()
{
    if (!isset($_SERVER['REQUEST_METHOD']) || $_SERVER['REQUEST_METHOD'] !== 'POST') {
        rispondiJson(405, ['error' => 'serve una richiesta POST']);
    }
    $tipo = isset($_SERVER['CONTENT_TYPE']) ? $_SERVER['CONTENT_TYPE'] : (isset($_SERVER['HTTP_CONTENT_TYPE']) ? $_SERVER['HTTP_CONTENT_TYPE'] : '');
    if (stripos($tipo, 'application/json') === 0) {
        $testo = (string)file_get_contents('php://input', false, null, 0, MAX_CORPO + 1);
        $corpo = $testo === '' || strlen($testo) > MAX_CORPO ? null : json_decode($testo, true);
        if (!is_array($corpo)) {
            rispondiJson(400, ['error' => 'richiesta non valida']);
        }
        return $corpo;
    }
    return $_POST;
}

/** Ciclo infinito del servizio scheduler: a ogni giro rilegge le impostazioni, quindi non serve riavviarlo. */
function automazione()
{
    logAuto('scheduler avviato: le impostazioni (settings.json) sono lette a ogni giro.');
    $ultimoErrore = '';
    $ultimoStato = '';
    while (true) {
        try {
            $conf = configAutomazione();
            $nomi = implode('-', array_map(function ($g) {
                return NOMI_GIORNI[$g];
            }, $conf['giorni']));
            $quando = $conf['modalita'] === 'posizione' ? 'alla ricezione della posizione' : "dalle {$conf['ora']}";
            $stato = $conf['attiva'] ? "attiva: $nomi $quando, turno {$conf['fasce']}." : 'disattivata.';
            if ($stato !== $ultimoStato) {
                logAuto("timbratura automatica $stato");
                $ultimoStato = $stato;
            }
            $ultimoErrore = '';
            if ($conf['attiva']) {
                passoAutomazione($conf);
            }
        } catch (Throwable $e) {
            if ($e->getMessage() !== $ultimoErrore) {   // un errore uguale non si ripete nei log a ogni giro
                logAuto('errore: ' . $e->getMessage());
                $ultimoErrore = $e->getMessage();
            }
        }
        sleep(30);
    }
}

// --- Richieste HTTP --------------------------------------------------------------

function rispondiJson($codice, $dati)
{
    http_response_code($codice);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($dati, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE);
    exit;
}

/** Corpo JSON di una richiesta POST (solo application/json, al massimo MAX_CORPO byte). */
function leggiCorpoJson()
{
    if (!isset($_SERVER['REQUEST_METHOD']) || $_SERVER['REQUEST_METHOD'] !== 'POST') {
        rispondiJson(405, ['error' => 'serve una richiesta POST']);
    }
    // Solo JSON: un form di un altro sito non può inviare questo Content-Type senza preflight.
    $tipo = isset($_SERVER['CONTENT_TYPE']) ? $_SERVER['CONTENT_TYPE'] : (isset($_SERVER['HTTP_CONTENT_TYPE']) ? $_SERVER['HTTP_CONTENT_TYPE'] : '');
    if (stripos($tipo, 'application/json') !== 0) {
        rispondiJson(415, ['error' => 'serve Content-Type: application/json']);
    }
    $testo = (string)file_get_contents('php://input', false, null, 0, MAX_CORPO + 1);
    $corpo = $testo === '' || strlen($testo) > MAX_CORPO ? null : json_decode($testo, true);
    if (!is_array($corpo)) {
        rispondiJson(400, ['error' => 'richiesta non valida']);
    }
    return $corpo;
}

/** Azione richiesta: percorso api/<azione> (es. api/dati) oppure, in forma storica, ?a=<azione>. */
function azioneRichiesta()
{
    if (isset($_GET['a']) && is_string($_GET['a'])) {
        return $_GET['a'];
    }
    $percorso = parse_url(isset($_SERVER['REQUEST_URI']) ? $_SERVER['REQUEST_URI'] : '/', PHP_URL_PATH);
    $nome = basename(is_string($percorso) ? $percorso : '/');
    return in_array($nome, ['dati', 'timbra', 'elimina-giorno', 'timesheet', 'config', 'config-salva', 'impostazioni', 'impostazioni-salva', 'auto-stato', 'auto-esegui', 'ferie', 'posizione', 'posizione-chiave'], true) ? $nome : '';
}

/** Serve la pagina index.html (o presenze.html), riletta a ogni richiesta. */
function serviPagina()
{
    $percorso = parse_url(isset($_SERVER['REQUEST_URI']) ? $_SERVER['REQUEST_URI'] : '/', PHP_URL_PATH);
    $nome = basename(is_string($percorso) ? $percorso : '/');
    if (!in_array($nome, ['', 'index.html', 'presenze.html', basename(__FILE__)], true)) {
        http_response_code(404);
        header('Content-Type: text/plain; charset=utf-8');
        echo 'Non trovato';
        return;
    }
    foreach (['index.html', 'presenze.html'] as $file) {
        if (is_file(__DIR__ . '/' . $file)) {
            header('Content-Type: text/html; charset=utf-8');
            header('Cache-Control: no-store');
            readfile(__DIR__ . '/' . $file);
            return;
        }
    }
    http_response_code(500);
    header('Content-Type: text/plain; charset=utf-8');
    echo 'File index.html non trovato: mettilo accanto a presenze.php.';
}

/** Punto d'ingresso con router.php: toglie il Base URL dal percorso (se presente) e serve pagina o API. */
function instradaRichiesta()
{
    $uri = isset($_SERVER['REQUEST_URI']) ? $_SERVER['REQUEST_URI'] : '/';
    $percorso = parse_url($uri, PHP_URL_PATH);
    $percorso = is_string($percorso) && $percorso !== '' ? $percorso : '/';
    $query = parse_url($uri, PHP_URL_QUERY);
    $coda = is_string($query) && $query !== '' ? '?' . $query : '';

    $base = impostazioni()['baseUrl'];
    if ($base !== '') {
        if ($percorso === $base) {
            header('Location: ' . $base . '/' . $coda, true, 302);
            exit;
        }
        if (strpos($percorso, $base . '/') === 0) {
            $percorso = substr($percorso, strlen($base));
        }
        // Senza prefisso (es. dall'app proxy di Umbrel) si serve comunque: l'app risponde su entrambi.
    }
    $_SERVER['REQUEST_URI'] = $percorso . $coda;
    principale();
}

function principale()
{
    $azione = azioneRichiesta();
    if ($azione === '') {
        serviPagina();
        return;
    }
    try {
        if ($azione === 'dati') {
            $mese = isset($_GET['mese']) && is_string($_GET['mese']) ? $_GET['mese'] : '';
            if (!preg_match('/^[0-9]{4}-(0[1-9]|1[0-2])$/', $mese)) {
                rispondiJson(400, ['error' => 'mese non valido']);
            }
            rispondiJson(200, datiDelMese($mese, leggiCredenziali(), isset($_GET['ferie']) && $_GET['ferie'] === '1'));
        } elseif ($azione === 'config') {
            rispondiJson(200, statoConfigurazione());
        } elseif ($azione === 'config-salva') {
            rispondiJson(200, salvaCredenziali(leggiCorpoJson()));
        } elseif ($azione === 'impostazioni') {
            rispondiJson(200, statoImpostazioni());
        } elseif ($azione === 'impostazioni-salva') {
            rispondiJson(200, salvaImpostazioni(leggiCorpoJson()));
        } elseif ($azione === 'posizione-chiave') {
            leggiCorpoJson();
            rispondiJson(200, generaChiavePosizione());
        } elseif ($azione === 'posizione') {
            // Senza login di Umbrel: si autentica con la chiave generata dalle Impostazioni.
            $corpo = leggiCorpoPosizione();
            $attesa = impostazioni()['posizione']['chiave'];
            $fornita = chiaveRichiesta($corpo);
            if ($attesa === '' || $fornita === '' || !hash_equals($attesa, $fornita)) {
                usleep(400000);   // rallenta i tentativi a caso
                rispondiJson($attesa === '' ? 403 : 401, ['error' => $attesa === '' ? 'chiave non ancora generata (Impostazioni)' : 'chiave non valida']);
            }
            rispondiJson(200, ricevutaPosizione($corpo));
        } elseif ($azione === 'auto-stato') {
            rispondiJson(200, statoImpostazioni()['autoStato']);
        } elseif ($azione === 'auto-esegui') {
            leggiCorpoJson();
            rispondiJson(200, ['eseguiti' => passoAutomazione(configAutomazione(), true) ?: new stdClass()]);
        } elseif ($azione === 'timbra' || $azione === 'elimina-giorno' || $azione === 'timesheet' || $azione === 'ferie') {
            $corpo = leggiCorpoJson();
            $cred = leggiCredenziali();
            if ($azione === 'timbra') {
                rispondiJson(200, timbra($corpo, $cred));
            } elseif ($azione === 'timesheet') {
                rispondiJson(200, inviaTimesheet($cred));
            } elseif ($azione === 'ferie') {
                rispondiJson(200, richiediFerie($corpo, $cred));
            }
            rispondiJson(200, eliminaGiornoRichiesta($corpo, $cred));
        } else {
            rispondiJson(404, ['error' => 'azione sconosciuta']);
        }
    } catch (CredenzialiMancanti $e) {
        rispondiJson(409, ['error' => $e->getMessage(), 'config' => true]);
    } catch (Errore $e) {
        rispondiJson($azione === 'dati' ? 502 : 400, ['error' => $e->getMessage()]);
    } catch (Throwable $e) {
        rispondiJson(500, ['error' => 'errore interno: ' . $e->getMessage()]);
    }
}

if (PHP_SAPI === 'cli') {
    $comando = isset($argv[1]) ? $argv[1] : '';
    if ($comando === 'auto') {
        automazione();
    } elseif ($comando === 'auto-adesso') {
        try {
            foreach (passoAutomazione(configAutomazione(), true) as $nome => $esito) {
                echo $nome . ' - ' . $esito['esito'] . ': ' . $esito['messaggio'] . "\n";
            }
        } catch (Throwable $e) {
            fwrite(STDERR, 'errore: ' . $e->getMessage() . "\n");
            exit(1);
        }
    } else {
        fwrite(STDERR, "Uso: php presenze.php auto | auto-adesso\n");
        exit(2);
    }
} elseif (defined('PRESENZE_ROUTER')) {
    instradaRichiesta();
} else {
    principale();
}
