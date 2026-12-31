<?php
// Router del server integrato di PHP: gestisce il Base URL e passa tutto a presenze.php.
//   php -S 0.0.0.0:80 -t /var/www/html /var/www/html/router.php
define('PRESENZE_ROUTER', true);
require __DIR__ . '/presenze.php';
