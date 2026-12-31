<?php

declare(strict_types=1);

require_once __DIR__ . '/lib/NogonUrlCleaner.php';

final class NogonExtension extends Minz_Extension {

    private const DEFAULT_URL = 'http://127.0.0.1:4433';
    private const DEFAULT_ENDPOINT = '/api/add';
    private const MAX_TEXT_CHARS = 200000;
    private const MAX_QUEUE_BYTES = 500 * 1024 * 1024;
    private const MAX_HTML_BYTES = 4 * 1024 * 1024;
    private const MAX_RESPONSE_BYTES = 5 * 1024 * 1024;
    private const DEFAULT_FLARE_URL = 'http://127.0.0.1:8191';

    private static bool $circuitOpen = false;
    private bool $lastQueued = false;
    private static bool $flareDown = false;

    #[\Override]
    public function init(): void {
        // Ne pas tronquer des curseurs Google Reader : cela peut sauter des
        // articles. Convertir seulement les unités de timestamp reconnues et
        // neutraliser les valeurs longues non reconnues pour éviter le dépassement bigint.
        $isGoogleReader = isset($_SERVER['REQUEST_URI'])
            && strpos($_SERVER['REQUEST_URI'], '/api/greader.php/') !== false;
        if ($isGoogleReader) {
            foreach (['ot', 'nt'] as $param) {
                if (!isset($_GET[$param]) || !is_scalar($_GET[$param])) {
                    continue;
                }
                $value = (string)$_GET[$param];
                if (!ctype_digit($value) || strlen($value) <= 10) {
                    continue;
                }
                $length = strlen($value);
                if ($length === 13) {
                    $normalized = (string)intdiv((int)$value, 1000); // millisecondes
                } elseif ($length === 16) {
                    $normalized = (string)intdiv((int)$value, 1000000); // microsecondes
                } else {
                    $normalized = '0';
                }
                $_GET[$param] = $normalized;
                if (isset($_REQUEST[$param])) {
                    $_REQUEST[$param] = $normalized;
                }
            }
        }
        $this->registerTranslates();
        $this->registerController('nogon');

        Minz_View::appendStyle($this->getFileUrl('style.css', 'css'));
        Minz_View::appendScript($this->getFileUrl('script.js', 'js'));

        Minz_ExtensionManager::addHook('entry_before_display', [$this, 'addSendLink']);

        if ($this->isAutoSyncAll()) {
            Minz_ExtensionManager::addHook('entry_before_insert', [$this, 'hookEntryBeforeInsert']);
        }

        if ($this->isAutoSyncAll() || $this->isSyncStarred() || $this->isSyncLabeled()) {
            Minz_ExtensionManager::addHook('post_update', [$this, 'hookPostUpdate']);
        }
    }

    #[\Override]
    public function handleConfigureAction(): void {
        $this->registerTranslates();

        if (Minz_Request::isPost()) {
            if (!FreshRSS_Auth::hasAccess('admin') || !FreshRSS_Auth::isCsrfOk()) {
                Minz_Error::error(403);
                return;
            }
            $this->saveSettingsFromRequest();
        }
    }

    private static function normalizeHttpUrl(string $url, string $default): string {
        $url = rtrim(trim($url), '/');
        if ($url === '') {
            return $default;
        }
        $parts = parse_url($url);
        if (!is_array($parts) || !isset($parts['scheme'], $parts['host'])
            || !in_array(strtolower($parts['scheme']), ['http', 'https'], true)
            || isset($parts['user']) || isset($parts['pass'])
            || isset($parts['query']) || isset($parts['fragment'])
            || preg_match('/[\x00-\x20\x7F]/', $url)) {
            return $default;
        }
        return $url;
    }

    private static function normalizeOrigin(string $origin): string {
        $origin = rtrim(trim($origin), '/');
        if ($origin === '') {
            return '';
        }
        $parts = parse_url($origin);
        if (!is_array($parts) || !isset($parts['scheme'], $parts['host'])
            || !in_array(strtolower($parts['scheme']), ['http', 'https'], true)
            || isset($parts['query']) || isset($parts['fragment']) || isset($parts['user']) || isset($parts['pass'])
            || (isset($parts['path']) && $parts['path'] !== '' && $parts['path'] !== '/')) {
            return '';
        }
        return $origin;
    }

    public function saveSettingsFromRequest(): void {
        // Minz_Request::param() échappe le HTML par défaut. Les paramètres sont
        // stockés pour un usage HTTP/JSON, pas pour un rendu HTML.
        $apiUrl = self::normalizeHttpUrl((string)Minz_Request::param('api_url', '', true), self::DEFAULT_URL);
        $endpointPath = '/' . ltrim((string)Minz_Request::param('endpoint_path', '', true), '/');
        if (preg_match('/[\x00-\x20\x7F?#]/', $endpointPath) || str_contains($endpointPath, chr(92))) {
            $endpointPath = self::DEFAULT_ENDPOINT;
        }

        $this->setUserConfigurationValue('api_url', $apiUrl !== '' ? $apiUrl : self::DEFAULT_URL);
        $this->setUserConfigurationValue('api_origin', self::normalizeOrigin((string)Minz_Request::param('api_origin', '', true)));
        $this->setUserConfigurationValue('endpoint_path', $endpointPath !== '/' ? $endpointPath : self::DEFAULT_ENDPOINT);

        // Si le champ est laissé vide, on conserve le token précédemment enregistré
        $rawToken = trim((string)Minz_Request::param('api_token', '', true));
        if ($rawToken !== '') {
            if (preg_match('/[\x00-\x1F\x7F]/', $rawToken)) {
                Minz_Error::error(400);
                return;
            }
            $this->setUserConfigurationValue('api_token', $rawToken);
        }

        $this->setUserConfigurationValue('default_tags', (string)Minz_Request::param('default_tags', '', true));
        $this->setUserConfigurationValue('include_category_tag', !empty(Minz_Request::param('include_category_tag', '')));
        $this->setUserConfigurationValue('include_feed_tag', !empty(Minz_Request::param('include_feed_tag', '')));
        $this->setUserConfigurationValue('include_entry_tags', !empty(Minz_Request::param('include_entry_tags', '')));
        $this->setUserConfigurationValue('ignore_skip_rules', !empty(Minz_Request::param('ignore_skip_rules', '')));
        $this->setUserConfigurationValue('auto_sync_all', !empty(Minz_Request::param('auto_sync_all', '')));
        $this->setUserConfigurationValue('sync_starred', !empty(Minz_Request::param('sync_starred', '')));
        $this->setUserConfigurationValue('sync_labeled', !empty(Minz_Request::param('sync_labeled', '')));
        $this->setUserConfigurationValue('verify_ssl', !empty(Minz_Request::param('verify_ssl', '')));
        $this->setUserConfigurationValue('clean_tracking', !empty(Minz_Request::param('clean_tracking', '')));
        $this->setUserConfigurationValue('extra_tracking_params', trim((string)Minz_Request::param('extra_tracking_params', '', true)));
        $this->setUserConfigurationValue('flaresolverr_enabled', !empty(Minz_Request::param('flaresolverr_enabled', '')));

        $flareUrl = self::normalizeHttpUrl((string)Minz_Request::param('flaresolverr_url', '', true), self::DEFAULT_FLARE_URL);
        $this->setUserConfigurationValue('flaresolverr_url', $flareUrl !== '' ? $flareUrl : self::DEFAULT_FLARE_URL);
        $this->setUserConfigurationValue('flaresolverr_timeout', max(10, min(300, (int)Minz_Request::param('flaresolverr_timeout', '60'))));
        $this->setUserConfigurationValue('flush_seconds', max(10, min(600, (int)Minz_Request::param('flush_seconds', '40'))));
    }

    public function getApiUrl(): string {
        $val = (string)$this->getUserConfigurationValue('api_url');
        return self::normalizeHttpUrl($val, self::DEFAULT_URL);
    }

    public function getApiOrigin(): string {
        return trim((string)$this->getUserConfigurationValue('api_origin'));
    }

    public function getEndpointPath(): string {
        $val = (string)$this->getUserConfigurationValue('endpoint_path');
        return $val !== '' ? $val : self::DEFAULT_ENDPOINT;
    }

    public function getApiToken(): string {
        return (string)$this->getUserConfigurationValue('api_token');
    }

    public function getDefaultTags(): string {
        return (string)$this->getUserConfigurationValue('default_tags');
    }

    public function isIncludeCategoryTag(): bool {
        return (bool)$this->getUserConfigurationValue('include_category_tag');
    }

    public function isIncludeFeedTag(): bool {
        return (bool)$this->getUserConfigurationValue('include_feed_tag');
    }

    public function isIncludeEntryTags(): bool {
        return (bool)$this->getUserConfigurationValue('include_entry_tags');
    }

    public function isIgnoreSkipRules(): bool {
        return (bool)$this->getUserConfigurationValue('ignore_skip_rules');
    }

    public function isSyncStarred(): bool {
        return (bool)$this->getUserConfigurationValue('sync_starred');
    }

    public function isSyncLabeled(): bool {
        return (bool)$this->getUserConfigurationValue('sync_labeled');
    }

    public function isCleanTracking(): bool {
        $val = $this->getUserConfigurationValue('clean_tracking');
        return $val === null ? true : (bool)$val;
    }

    public function getExtraTrackingParams(): string {
        return (string)$this->getUserConfigurationValue('extra_tracking_params');
    }

    public function isFlareEnabled(): bool {
        return (bool)$this->getUserConfigurationValue('flaresolverr_enabled');
    }

    public function getFlareUrl(): string {
        $val = (string)$this->getUserConfigurationValue('flaresolverr_url');
        return self::normalizeHttpUrl($val, self::DEFAULT_FLARE_URL);
    }

    public function getFlareTimeout(): int {
        $val = (int)$this->getUserConfigurationValue('flaresolverr_timeout');
        return $val >= 10 ? $val : 60;
    }

    public function getFlushSeconds(): int {
        $val = (int)$this->getUserConfigurationValue('flush_seconds');
        return $val >= 10 ? $val : 40;
    }

    public function isAutoSyncAll(): bool {
        return (bool)$this->getUserConfigurationValue('auto_sync_all');
    }

    public function isVerifySsl(): bool {
        $val = $this->getUserConfigurationValue('verify_ssl');
        return $val === null ? true : (bool)$val;
    }

    public function addSendLink(FreshRSS_Entry $entry): FreshRSS_Entry {
        // _url() renvoie déjà une URL échappée pour le HTML : ne pas la
        // encoder une seconde fois dans data-action.
        $sendUrl = _url('nogon', 'send');
        $title = _t('ext.nogon.send_button_title');

        $entry->_content(
            $entry->content()
            . '<p class="nogon-action"><button type="button" class="nogon-send-btn"'
            . ' data-action="' . $sendUrl . '"'
            . ' data-id="' . htmlspecialchars((string)$entry->id(), ENT_QUOTES, 'UTF-8') . '"'
            . ' data-csrf="' . FreshRSS_Auth::csrfToken() . '"'
            . ' data-i18n-sending="' . htmlspecialchars(_t('ext.nogon.js_sending'), ENT_QUOTES, 'UTF-8') . '"'
            . ' data-i18n-success="' . htmlspecialchars(_t('ext.nogon.js_success'), ENT_QUOTES, 'UTF-8') . '"'
            . ' data-i18n-queued="' . htmlspecialchars(_t('ext.nogon.js_queued'), ENT_QUOTES, 'UTF-8') . '"'
            . ' data-i18n-failed="' . htmlspecialchars(_t('ext.nogon.js_failed'), ENT_QUOTES, 'UTF-8') . '"'
            . ' data-i18n-network="' . htmlspecialchars(_t('ext.nogon.js_network_error'), ENT_QUOTES, 'UTF-8') . '"'
            . ' title="' . htmlspecialchars($title, ENT_QUOTES, 'UTF-8') . '">'
            . '⚡ ' . htmlspecialchars($title, ENT_QUOTES, 'UTF-8') . '</button></p>'
        );

        return $entry;
    }

    public function hookEntryBeforeInsert(FreshRSS_Entry $entry): FreshRSS_Entry {
        $this->sendToNogon($entry);
        return $entry;
    }

    /** @return list<string> */
    private function buildTags(FreshRSS_Entry $entry, bool $withLabels = false): array {
        $tags = [];
        foreach (explode(',', $this->getDefaultTags()) as $tag) {
            $clean = trim($tag);
            if ($clean !== '') {
                $tags[] = $clean;
            }
        }

        $feed = $entry->feed();
        if ($feed !== null) {
            if ($this->isIncludeCategoryTag()) {
                $cat = $feed->category();
                if ($cat !== null && trim($cat->name()) !== '') {
                    $tags[] = trim($cat->name());
                }
            }
            if ($this->isIncludeFeedTag() && trim($feed->name()) !== '') {
                $tags[] = trim($feed->name());
            }
        }

        if ($this->isIncludeEntryTags()) {
            foreach ($entry->tags() as $tag) {
                $clean = trim(ltrim((string)$tag, '#'));
                if ($clean !== '') {
                    $tags[] = $clean;
                }
            }
        }

        if ($withLabels || $this->isIncludeEntryTags()) {
            foreach ($this->getEntryLabels($entry) as $label) {
                $tags[] = $label;
            }
        }

        return array_values(array_unique(array_filter($tags, static fn($t) => $t !== '')));
    }

    /** @return list<string> */
    private function getEntryLabels(FreshRSS_Entry $entry): array {
        $names = [];
        $collect = static function ($item) use (&$names): void {
            $name = is_array($item) ? (string)($item['name'] ?? '') : (string)$item;
            $name = trim($name);
            if ($name !== '') {
                $names[] = $name;
            }
        };

        try {
            if (is_callable([$entry, 'labels'])) {
                $labels = $entry->labels();
                if (is_array($labels)) {
                    array_map($collect, $labels);
                }
            }
            if ($names === [] && (string)$entry->id() !== '' && (string)$entry->id() !== '0') {
                $tagDao = FreshRSS_Factory::createTagDao();
                if (method_exists($tagDao, 'getTagsForEntry')) {
                    $rows = $tagDao->getTagsForEntry((string)$entry->id());
                    if (is_iterable($rows)) {
                        foreach ($rows as $row) {
                            if (is_array($row) && array_key_exists('checked', $row) && !$row['checked']) {
                                continue;
                            }
                            $collect($row);
                        }
                    }
                }
            }
        } catch (\Throwable $e) {
            Minz_Log::warning('Nogon: lecture des labels impossible (' . $e->getMessage() . ')');
        }

        return array_values(array_unique($names));
    }

    public function hookPostUpdate(): void {
        $this->flushQueue(500, $this->getFlushSeconds());
        $this->syncMarkedEntries(50);
    }

    public static function sanitizeUsername(?string $user): string {
        $original = (string)($user ?? '_');
        $sanitized = preg_replace('/[^A-Za-z0-9_.-]/', '_', $original);
        if ($sanitized === null || $sanitized === '') {
            return '_';
        }
        if ($sanitized !== $original) {
            // '~' est interdit dans un nom FreshRSS : le suffixe ne peut donc
            // pas collisionner avec le nom assaini d'un autre compte.
            $sanitized .= '~' . substr(hash('sha256', $original), 0, 12);
        }
        return $sanitized;
    }

    public function drainStatusPath(): string {
        return DATA_PATH . '/nogon-drain-status-' . self::sanitizeUsername(Minz_User::name()) . '.json';
    }

    public function drainLogPath(): string {
        return DATA_PATH . '/nogon-drain-' . self::sanitizeUsername(Minz_User::name()) . '.log';
    }

    private function urlForLog(string $url): string {
        $parts = parse_url($url);
        if (!is_array($parts) || !isset($parts['scheme'], $parts['host'])) {
            return '[URL invalide]';
        }
        // Ne pas journaliser les identifiants, la query string ou le fragment,
        // qui peuvent contenir des tokens ou des informations personnelles.
        return $parts['scheme'] . '://' . $parts['host']
            . (isset($parts['port']) ? ':' . $parts['port'] : '');
    }

    private function buildOrigin(): string {
        $configured = self::normalizeOrigin($this->getApiOrigin());
        if ($configured !== '') {
            return $configured;
        }
        $parts = parse_url($this->getApiUrl());
        if (!is_array($parts) || !isset($parts['scheme'], $parts['host'])) {
            return '';
        }
        $origin = strtolower($parts['scheme']) . '://' . $parts['host'];
        if (isset($parts['port'])) {
            $origin .= ':' . $parts['port'];
        }
        return $origin;
    }

    private function stateFilePath(): string {
        return DATA_PATH . '/nogon-state-' . self::sanitizeUsername(Minz_User::name()) . '.json';
    }

    /** @return array<string,string> */
    private function getSentState(): array {
        $file = $this->stateFilePath();
        if (is_file($file)) {
            $data = json_decode((string)file_get_contents($file), true);
            if (is_array($data)) {
                return $data;
            }
        }
        $legacy = $this->getUserConfigurationValue('sent_state');
        return is_array($legacy) ? $legacy : [];
    }

    /** @param array<string,string> $state */
    private function saveSentState(array $state): void {
        if (count($state) > 3000) {
            $state = array_slice($state, -3000, null, true);
        }
        $file = $this->stateFilePath();
        $tmp = $file . '.tmp.' . getmypid();
        $encoded = json_encode($state, JSON_UNESCAPED_SLASHES);
        if ($encoded !== false && @file_put_contents($tmp, $encoded, LOCK_EX) !== false) {
            @chmod($tmp, 0600);
            if (!@rename($tmp, $file)) {
                @unlink($tmp);
            }
        }
    }

    /** @return array{sent:int,failed:int} */
    public function syncMarkedEntries(int $limit = 50): array {
        $result = ['sent' => 0, 'failed' => 0];
        $types = [];

        if ($this->isSyncStarred()) {
            $types[] = 's';
        }
        if ($this->isSyncLabeled()) {
            $types[] = 'T';
        }

        if ($types === []) {
            return $result;
        }

        $state = $this->getSentState();
        $entryDAO = FreshRSS_Factory::createEntryDao();
        $seen = [];

        foreach ($types as $type) {
            try {
                $rows = $entryDAO->listWhere($type, 0, FreshRSS_Entry::STATE_ALL, order: 'DESC', limit: 200);
                $entries = $rows instanceof \Traversable ? iterator_to_array($rows, false) : $rows;
            } catch (\Throwable $e) {
                Minz_Log::error('Nogon: lecture des articles impossible (' . $e->getMessage() . ')');
                continue;
            }

            foreach ($entries as $entry) {
                if (!$entry instanceof FreshRSS_Entry) {
                    continue;
                }

                $id = (string)$entry->id();
                if (isset($seen[$id])) {
                    continue;
                }
                $seen[$id] = true;

                $payload = $this->buildPayload($entry, true);
                if ($payload === null) {
                    $result['failed']++;
                    continue;
                }
                $signature = md5(serialize($payload));
                if (($state[$id] ?? '') === $signature) {
                    continue;
                }

                if ($result['sent'] + $result['failed'] >= $limit || self::$circuitOpen) {
                    break 2;
                }

                // Une synchronisation marquée doit aboutir à un envoi confirmé ;
                // elle ne doit pas créer une file silencieuse ni valider un queued.
                $status = $this->submit($entry, true, false, true);
                if ($status === 'sent') {
                    $state[$id] = $signature;
                    $result['sent']++;
                } else {
                    $result['failed']++;
                }
            }
        }

        $this->saveSentState($state);
        return $result;
    }

    public function wasQueued(): bool {
        return $this->lastQueued;
    }

    public function sendToNogon(FreshRSS_Entry $entry, bool $withLabels = false, bool $queue = true, bool $fetchNow = false): bool {
        $status = $this->submit($entry, $withLabels, $queue, $fetchNow);
        $this->lastQueued = ($status === 'queued');
        return $status === 'sent';
    }

    /** @return 'sent'|'queued'|'failed'|'drop' */
    private function submit(FreshRSS_Entry $entry, bool $withLabels, bool $allowQueue, bool $fetchNow): string {
        $payload = $this->buildPayload($entry, $withLabels);
        if ($payload === null) {
            return 'failed';
        }

        if ($this->isFlareEnabled()) {
            if (!$fetchNow) {
                return $this->queueOrArchive($payload, true, 'queue_failed');
            }
            $page = $this->fetchHtml((string)$payload['url']);
            if ($page['status'] === 'ok') {
                $payload['html'] = $page['html'];
                unset($payload['text']);
            } elseif ($page['status'] === 'invalid') {
                if ($this->archiveQueuePayload($payload, 'invalid_url')) {
                    return 'drop';
                }
                return $allowQueue ? $this->queueOrArchive($payload, true, 'invalid_url') : 'failed';
            } elseif ($page['status'] === 'down' || $page['status'] === 'fail') {
                return $allowQueue ? $this->queueOrArchive($payload, true, 'fetch_failed') : 'failed';
            }
        }

        if (self::$circuitOpen) {
            $status = 'retry';
        } else {
            $status = $this->postPayload($payload);
            if ($status === 'ok') {
                return 'sent';
            }
        }

        if ($status === 'retry' && $allowQueue) {
            return $this->queueOrArchive($payload, false, 'queue_retry_failed');
        }

        return 'failed';
    }

    /** @return array<string,mixed>|null */
    private function buildPayload(FreshRSS_Entry $entry, bool $withLabels): ?array {
        $url = (string)$entry->link();
        if ($url === '') {
            return null;
        }

        if ($this->isCleanTracking()) {
            $url = $this->cleanUrl($url);
        }
        if (NogonUrlCleaner::isSafeHttpUrl($url) === false) {
            return null;
        }

        $tags = $this->buildTags($entry, $withLabels);
        $text = trim(html_entity_decode(strip_tags((string)$entry->content()), ENT_QUOTES | ENT_HTML5, 'UTF-8'));
        $text = mb_substr($text, 0, self::MAX_TEXT_CHARS, 'UTF-8');

        $feed = $entry->feed();
        $metadata = [
            'source' => 'freshrss',
            'tags' => $tags,
            'published' => $entry->date(true),
        ];

        if ($feed !== null) {
            $metadata['feed'] = $feed->name();
        }
        if ($this->isIgnoreSkipRules()) {
            $metadata['ignore_skip_rules'] = true;
        }

        return [
            'url' => $url,
            'title' => html_entity_decode($entry->title(), ENT_QUOTES | ENT_HTML5, 'UTF-8'),
            'text' => $text,
            'label' => implode(', ', $tags),
            'metadata' => $metadata,
        ];
    }

    private function limitResponse($ch, string &$response, bool &$tooLarge): void {
        $response = '';
        $tooLarge = false;
        curl_setopt($ch, CURLOPT_WRITEFUNCTION, static function ($ch, string $chunk) use (&$response, &$tooLarge): int {
            $length = strlen($chunk);
            if ($tooLarge || strlen($response) + $length > self::MAX_RESPONSE_BYTES) {
                $tooLarge = true;
                return 0;
            }
            $response .= $chunk;
            return $length;
        });
    }

    /**
     * @param array<string,mixed> $payload
     * @return 'ok'|'retry'|'drop'
     */
    private function postPayload(array $payload): string {
        $url = (string)($payload['url'] ?? '');
        $urlSafety = NogonUrlCleaner::isSafeHttpUrl($url);
        if ($urlSafety === false) {
            return $this->archiveQueuePayload($payload, 'invalid_url') ? 'drop' : 'retry';
        }
        if ($urlSafety === null) {
            return 'retry';
        }

        $headers = [
            'Content-Type: application/json; charset=UTF-8',
            'Accept: application/json',
            'User-Agent: FreshRSS-Nogon-Client/2.6.0',
        ];
        $origin = $this->buildOrigin();
        if ($origin !== '') {
            $headers[] = 'Origin: ' . $origin;
        }

        $token = $this->getApiToken();
        if ($token !== '') {
            $headers[] = 'Authorization: Bearer ' . $token;
        }

        $targetUrl = rtrim($this->getApiUrl(), '/') . '/' . ltrim($this->getEndpointPath(), '/');
        $jsonPayload = json_encode($payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        if ($jsonPayload === false) {
            Minz_Log::error('Nogon: payload JSON invalide pour ' . $this->urlForLog((string)($payload['url'] ?? '')));
            return $this->archiveQueuePayload($payload, 'json_encode_failed') ? 'drop' : 'retry';
        }

        $ch = curl_init();
        $response = '';
        $responseTooLarge = false;
        $this->limitResponse($ch, $response, $responseTooLarge);
        curl_setopt_array($ch, [
            CURLOPT_URL => $targetUrl,
            CURLOPT_POST => true,
            CURLOPT_POSTFIELDS => $jsonPayload,
            CURLOPT_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_REDIR_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_CONNECTTIMEOUT => 2,
            CURLOPT_TIMEOUT => isset($payload['html']) ? 30 : 25,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_SSL_VERIFYPEER => $this->isVerifySsl(),
            CURLOPT_SSL_VERIFYHOST => $this->isVerifySsl() ? 2 : 0,
        ]);

        curl_exec($ch);
        $httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
        $curlError = $responseTooLarge ? 'Réponse trop volumineuse' : curl_error($ch);
        curl_close($ch);

        if ($curlError !== '') {
            self::$circuitOpen = true;
            Minz_Log::warning('Nogon: instance injoignable (' . $curlError . '), mise en file.');
            return 'retry';
        }

        if ($httpCode >= 200 && $httpCode < 300) {
            Minz_Log::debug('Nogon: envoyé ' . $this->urlForLog($url) . ' (HTTP ' . $httpCode . ')');
            return 'ok';
        }

        if ($httpCode === 409) {
            Minz_Log::debug('Nogon: conflit archivé ' . $this->urlForLog($url) . ' (HTTP 409)');
            return $this->archiveQueuePayload($payload, 'conflict', $httpCode) ? 'drop' : 'retry';
        }

        if ($httpCode === 401 || $httpCode === 403) {
            self::$circuitOpen = true;
            Minz_Log::error('Nogon: authentification refusée (HTTP ' . $httpCode . '), payload conservé pour retry');
            return 'retry';
        }

        if ($httpCode === 0 || ($httpCode >= 300 && $httpCode < 400) || $httpCode === 408 || $httpCode === 429 || $httpCode >= 500) {
            self::$circuitOpen = true;
            Minz_Log::warning('Nogon: HTTP ' . $httpCode . ', envois suspendus.');
            return 'retry';
        }

        Minz_Log::error('Nogon: refus HTTP ' . $httpCode . ' pour ' . $this->urlForLog($url));
        return $this->archiveQueuePayload($payload, 'http_' . $httpCode, $httpCode) ? 'drop' : 'retry';
    }

    private function queuePath(): string {
        $user = (string)Minz_User::name();

        // Ne jamais renommer automatiquement une ancienne file legacy. Deux
        // noms FreshRSS valides peuvent avoir le même assainissage legacy et
        // appartener à des comptes différents. Les fichiers legacy sont
        // conservés pour une migration manuelle explicitement vérifiée.
        return DATA_PATH . '/nogon-queue-' . self::sanitizeUsername($user) . '.jsonl';
    }

    private function archiveInvalidQueueLine(string $raw): bool {
        $path = DATA_PATH . '/nogon-dead-' . self::sanitizeUsername(Minz_User::name()) . '.jsonl';
        $line = json_encode([
            'failed_at' => time(),
            'reason' => 'invalid_queue_line',
            'raw' => $raw,
        ], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        if ($line === false) {
            return false;
        }
        $result = @file_put_contents($path, $line . "\n", FILE_APPEND | LOCK_EX);
        if ($result !== false) {
            @chmod($path, 0600);
        }
        return $result !== false;
    }

    /** @param array<string,mixed> $payload */
    private function archiveQueuePayload(array $payload, string $reason, int $httpCode = 0): bool {
        $path = DATA_PATH . '/nogon-dead-' . self::sanitizeUsername(Minz_User::name()) . '.jsonl';
        $line = json_encode([
            'failed_at' => time(),
            'reason' => $reason,
            'http_code' => $httpCode,
            'payload' => $payload,
        ], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        if ($line === false) {
            return false;
        }
        $result = @file_put_contents($path, $line . "\n", FILE_APPEND | LOCK_EX);
        if ($result !== false) {
            @chmod($path, 0600);
        }
        return $result !== false;
    }

    /** @param array<string,mixed> $payload */
    private function queueOrArchive(array $payload, bool $fetch, string $reason): string {
        if ($this->enqueue($payload, $fetch)) {
            return 'queued';
        }
        return $this->archiveQueuePayload($payload, $reason) ? 'drop' : 'failed';
    }

    /** @param array<string,mixed> $payload */
    private function enqueue(array $payload, bool $fetch = false): bool {
        $path = $this->queuePath();
        $line = json_encode(['queued_at' => time(), 'fetch' => $fetch, 'payload' => $payload], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        if ($line === false) {
            Minz_Log::error('Nogon: sérialisation JSON impossible pour la file ' . $path);
            return false;
        }

        $lock = @fopen($path . '.lock', 'c');
        if (is_resource($lock)) {
            @chmod($path . '.lock', 0600);
        }
        if ($lock === false || !flock($lock, LOCK_EX)) {
            if (is_resource($lock)) {
                fclose($lock);
            }
            Minz_Log::error('Nogon: verrouillage impossible pour la file ' . $path);
            return false;
        }

        try {
            clearstatcache(true, $path);
            if (is_file($path) && (int)filesize($path) > self::MAX_QUEUE_BYTES) {
                Minz_Log::error('Nogon: file pleine (' . self::MAX_QUEUE_BYTES . ' octets). Rejet : ' . $this->urlForLog((string)$payload['url']));
                return false;
            }

            if (@file_put_contents($path, $line . "\n", FILE_APPEND | LOCK_EX) === false) {
                Minz_Log::error('Nogon: écriture impossible dans la file ' . $path);
                return false;
            }
            @chmod($path, 0600);

            return true;
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    public function queueSize(): int {
        $path = $this->queuePath();
        $count = 0;
        foreach ([$path . '.processing', $path . '.in', $path] as $file) {
            if (is_file($file)) {
                $fh = @fopen($file, 'rb');
                if ($fh !== false) {
                    while (fgets($fh) !== false) {
                        $count++;
                    }
                    fclose($fh);
                }
            }
        }
        return $count;
    }

    /**
     * Traitement en streaming de la file d'attente avec verrouillage producteur/consommateur séparé.
     * @return array{sent:int,dropped:int,remaining:int}
     */
    public function flushQueue(int $limit = 100, int $maxSeconds = 40): array {
        $result = ['sent' => 0, 'dropped' => 0, 'remaining' => 0];
        $path = $this->queuePath();
        $incoming = $path . '.in';
        $proc = $path . '.processing';

        if (!is_file($path) && !is_file($incoming) && !is_file($proc)) {
            return $result;
        }

        $consumeLock = @fopen($path . '.consume.lock', 'c');
        if (is_resource($consumeLock)) {
            @chmod($path . '.consume.lock', 0600);
        }
        if ($consumeLock === false || !flock($consumeLock, LOCK_EX | LOCK_NB)) {
            if (is_resource($consumeLock)) {
                fclose($consumeLock);
            }
            $result['remaining'] = $this->queueSize();
            return $result;
        }

        try {
            // Rotation atomique : aucune copie puis suppression. Si une file de
            // traitement existe déjà, on la conserve et on traitera les autres
            // fichiers aux passages suivants.
            if (!is_file($proc)) {
                if (is_file($incoming)) {
                    @rename($incoming, $proc);
                } elseif (is_file($path)) {
                    $writeLock = @fopen($path . '.lock', 'c');
                    if ($writeLock !== false && flock($writeLock, LOCK_EX)) {
                        try {
                            if (is_file($path) && !is_file($proc) && !is_file($incoming)) {
                                @rename($path, $proc);
                            }
                        } finally {
                            flock($writeLock, LOCK_UN);
                            fclose($writeLock);
                        }
                    } elseif (is_resource($writeLock)) {
                        fclose($writeLock);
                    }
                }
            }

            if (!is_file($proc)) {
                return $result;
            }

            $readFh = @fopen($proc, 'rb');
            if ($readFh === false) {
                $result['remaining'] = $this->queueSize();
                return $result;
            }

            $procTmp = $proc . '.tmp.' . getmypid();
            $outFh = @fopen($procTmp, 'wb');
            if (is_resource($outFh)) {
                @chmod($procTmp, 0600);
            }
            if ($outFh === false) {
                fclose($readFh);
                $result['remaining'] = $this->queueSize();
                return $result;
            }

            $deadline = time() + max(5, $maxSeconds);
            $processed = 0;
            $remaining = 0;
            $writeLine = static function ($fh, string $line): void {
                if (fputs($fh, $line . "\n") === false) {
                    throw new \RuntimeException('Échec d’écriture de la file de traitement');
                }
            };

            try {
                while (($rawLine = fgets($readFh)) !== false) {
                    $trimmed = trim($rawLine);
                    if ($trimmed === '') {
                        continue;
                    }

                    if ($processed >= $limit || self::$circuitOpen || time() >= $deadline) {
                        $writeLine($outFh, $trimmed);
                        $remaining++;
                        continue;
                    }

                    $item = json_decode($trimmed, true);
                    if (!is_array($item) || !isset($item['payload']['url'])) {
                        if ($this->archiveInvalidQueueLine($trimmed)) {
                            $result['dropped']++;
                        } else {
                            // Si la dead-letter est indisponible, conserver la
                            // ligne plutôt que de la perdre.
                            $writeLine($outFh, $trimmed);
                            $remaining++;
                        }
                        continue;
                    }

                    $url = (string)$item['payload']['url'];
                    $payload = $item['payload'];

                    if (!empty($item['fetch']) && $this->isFlareEnabled()) {
                        if (self::$flareDown) {
                            $writeLine($outFh, $trimmed);
                            $remaining++;
                            continue;
                        }

                        $processed++;
                        $page = $this->fetchHtml($url);
                        if ($page['status'] === 'ok') {
                            $payload['html'] = $page['html'];
                            unset($payload['text']);
                            $item['fetch'] = false;
                        } elseif ($page['status'] === 'invalid') {
                            if ($this->archiveQueuePayload($payload, 'invalid_url')) {
                                $result['dropped']++;
                            } else {
                                $writeLine($outFh, $trimmed);
                                $remaining++;
                            }
                            continue;
                        } elseif ($page['status'] === 'down') {
                            $writeLine($outFh, $trimmed);
                            $remaining++;
                            continue;
                        } else {
                            $item['fetch_attempts'] = (int)($item['fetch_attempts'] ?? 0) + 1;
                            if ($item['fetch_attempts'] < 3) {
                                $writeLine($outFh, json_encode($item, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE));
                                $remaining++;
                                continue;
                            }
                            if ($this->archiveQueuePayload($payload, 'fetch_failed')) {
                                $result['dropped']++;
                            } else {
                                $writeLine($outFh, $trimmed);
                                $remaining++;
                            }
                            continue;
                        }
                    } else {
                        $processed++;
                    }

                    $status = $this->postPayload($payload);
                    if ($status === 'ok') {
                        $result['sent']++;
                    } elseif ($status === 'retry') {
                        $item['payload'] = $payload;
                        $writeLine($outFh, json_encode($item, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE));
                        $remaining++;
                    } else {
                        $result['dropped']++;
                    }
                }
            } catch (\Throwable $e) {
                Minz_Log::error('Nogon: traitement de file interrompu (' . $e->getMessage() . ')');
                $result['remaining'] = $this->queueSize();
                return $result;
            } finally {
                fclose($readFh);
                fclose($outFh);
            }

            if ($remaining === 0) {
                @unlink($procTmp);
                if (is_file($proc) && !@unlink($proc)) {
                    Minz_Log::error('Nogon: suppression de la file traitée impossible');
                    $result['remaining'] = $this->queueSize();
                    return $result;
                }
            } elseif (!@rename($procTmp, $proc)) {
                Minz_Log::error('Nogon: remplacement de la file traitée impossible');
                $result['remaining'] = $this->queueSize();
                return $result;
            }

            $result['remaining'] = $remaining;
        } finally {
            flock($consumeLock, LOCK_UN);
            fclose($consumeLock);
        }

        return $result;
    }

    // ---------------------------------------------------------------------
    // FlareSolverr & Sécurité Anti-SSRF
    // ---------------------------------------------------------------------

    /**
     * Valide qu'une URL ne cible pas une ressource locale ou un réseau privé (Anti-SSRF).
     */
    private function isSafeUrlForScraping(string $url): ?bool {
        return NogonUrlCleaner::isSafeHttpUrl($url);
    }

    private function isSafeRedirectChain(string $url): ?bool {
        $current = $url;
        for ($i = 0; $i < 5; $i++) {
            $currentSafety = $this->isSafeUrlForScraping($current);
            if ($currentSafety === false) {
                return false;
            }
            if ($currentSafety === null) {
                return null;
            }
            $ch = curl_init($current);
            $response = '';
            $tooLarge = false;
            $location = '';
            $this->limitResponse($ch, $response, $tooLarge);
            curl_setopt($ch, CURLOPT_HEADERFUNCTION, static function ($ch, string $header) use (&$location): int {
                if (stripos($header, 'Location:') === 0) {
                    $location = trim(substr($header, 9));
                }
                return strlen($header);
            });
            curl_setopt_array($ch, [
                CURLOPT_FOLLOWLOCATION => false,
                CURLOPT_CONNECTTIMEOUT => 3,
                CURLOPT_TIMEOUT => 8,
                CURLOPT_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
                CURLOPT_REDIR_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            ]);
            curl_exec($ch);
            $code = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
            $error = curl_error($ch);
            $redirectUrl = (string)curl_getinfo($ch, CURLINFO_REDIRECT_URL);
            curl_close($ch);
            if ($tooLarge || $error !== '') {
                return null;
            }
            if ($code >= 300 && $code < 400) {
                $location = $redirectUrl !== '' ? $redirectUrl : $location;
                if ($location === '') {
                    return false;
                }
                $current = $location;
                continue;
            }
            return true;
        }
        return false;
    }

    /** @return array{status:'ok'|'down'|'fail'|'invalid',html:?string} */
    private function fetchHtml(string $url): array {
        if (self::$flareDown) {
            return ['status' => 'down', 'html' => null];
        }

        // Blocage SSRF avant tout appel à FlareSolverr
        $urlSafety = $this->isSafeUrlForScraping($url);
        if ($urlSafety === false) {
            Minz_Log::warning('Nogon Anti-SSRF: tentative de scraping bloquée pour ' . $this->urlForLog($url));
            return ['status' => 'invalid', 'html' => null];
        }
        if ($urlSafety === null) {
            self::$flareDown = true;
            return ['status' => 'down', 'html' => null];
        }
        $redirectSafety = $this->isSafeRedirectChain($url);
        if ($redirectSafety === false) {
            Minz_Log::warning('Nogon Anti-SSRF: redirection bloquée pour ' . $this->urlForLog($url));
            return ['status' => 'invalid', 'html' => null];
        }
        if ($redirectSafety === null) {
            self::$flareDown = true;
            return ['status' => 'down', 'html' => null];
        }

        $timeout = $this->getFlareTimeout();
        $ch = curl_init();
        $response = '';
        $responseTooLarge = false;
        $this->limitResponse($ch, $response, $responseTooLarge);
        curl_setopt_array($ch, [
            CURLOPT_URL => $this->getFlareUrl() . '/v1',
            CURLOPT_POST => true,
            CURLOPT_POSTFIELDS => json_encode([
                'cmd' => 'request.get',
                'url' => $url,
                'maxTimeout' => $timeout * 1000,
            ], JSON_UNESCAPED_SLASHES),
            CURLOPT_HTTPHEADER => ['Content-Type: application/json'],
            CURLOPT_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_REDIR_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_TIMEOUT => $timeout + 15,
        ]);

        curl_exec($ch);
        $httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
        $curlError = $responseTooLarge ? 'Réponse trop volumineuse' : curl_error($ch);
        curl_close($ch);

        if ($curlError !== '' || $httpCode === 0 || $httpCode >= 502) {
            self::$flareDown = true;
            Minz_Log::warning('Nogon: FlareSolverr injoignable (' . ($curlError !== '' ? $curlError : 'HTTP ' . $httpCode) . ').');
            return ['status' => 'down', 'html' => null];
        }

        $data = json_decode((string)$response, true);
        $solution = is_array($data) ? ($data['solution'] ?? null) : null;

        if (!is_array($data) || ($data['status'] ?? '') !== 'ok' || !is_array($solution)) {
            Minz_Log::warning('Nogon: FlareSolverr n\'a pas pu charger ' . $this->urlForLog($url));
            return ['status' => 'fail', 'html' => null];
        }

        $pageStatus = (int)($solution['status'] ?? 0);
        $html = (string)($solution['response'] ?? '');
        $finalUrl = trim((string)($solution['url'] ?? ''));
        if ($finalUrl === '') {
            $finalUrl = $url;
        }
        // FlareSolverr peut suivre une redirection : valider aussi l'URL finale
        // lorsqu'elle est fournie dans sa réponse.
        $finalSafety = $this->isSafeUrlForScraping($finalUrl);
        if ($finalSafety === false) {
            Minz_Log::warning('Nogon Anti-SSRF: URL finale bloquée pour ' . $this->urlForLog($finalUrl));
            return ['status' => 'invalid', 'html' => null];
        }
        if ($finalSafety === null) {
            self::$flareDown = true;
            return ['status' => 'down', 'html' => null];
        }

        if ($pageStatus < 200 || $pageStatus >= 300 || trim($html) === '' || strlen($html) > self::MAX_HTML_BYTES) {
            Minz_Log::warning('Nogon: page invalide via FlareSolverr (' . $this->urlForLog($url) . ', statut ' . $pageStatus . ').');
            return ['status' => 'fail', 'html' => null];
        }

        return ['status' => 'ok', 'html' => $html];
    }

    public function testFlareSolverr(): string {
        $ch = curl_init();
        $response = '';
        $responseTooLarge = false;
        $this->limitResponse($ch, $response, $responseTooLarge);
        curl_setopt_array($ch, [
            CURLOPT_URL => $this->getFlareUrl() . '/',
            CURLOPT_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_REDIR_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_TIMEOUT => 8,
        ]);

        curl_exec($ch);
        $httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
        $curlError = $responseTooLarge ? 'Réponse trop volumineuse' : curl_error($ch);
        curl_close($ch);

        if ($curlError !== '') {
            return 'FlareSolverr injoignable : ' . $curlError;
        }

        $data = json_decode((string)$response, true);
        if ($httpCode === 200 && is_array($data) && isset($data['msg'])) {
            return 'FlareSolverr répond : ' . $data['msg'] . (isset($data['version']) ? ' (v' . $data['version'] . ')' : '');
        }

        return 'Réponse inattendue de ' . $this->getFlareUrl() . ' (HTTP ' . $httpCode . ').';
    }

    /**
     * Valide l'URL et le Token auprès d'un endpoint authentifié (/api/profile).
     */
    public function testNogonInstance(): string {
        $ch = curl_init();
        $response = '';
        $responseTooLarge = false;
        $this->limitResponse($ch, $response, $responseTooLarge);
        $targetUrl = rtrim($this->getApiUrl(), '/') . '/api/profile';
        $headers = ['Accept: application/json'];

        $token = $this->getApiToken();
        if ($token !== '') {
            $headers[] = 'Authorization: Bearer ' . $token;
            $origin = $this->buildOrigin();
            if ($origin !== '') {
                $headers[] = 'Origin: ' . $origin;
            }
        }

        curl_setopt_array($ch, [
            CURLOPT_URL => $targetUrl,
            CURLOPT_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_REDIR_PROTOCOLS => CURLPROTO_HTTP | CURLPROTO_HTTPS,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_TIMEOUT => 8,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_SSL_VERIFYPEER => $this->isVerifySsl(),
            CURLOPT_SSL_VERIFYHOST => $this->isVerifySsl() ? 2 : 0,
        ]);

        curl_exec($ch);
        $httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
        $curlError = $responseTooLarge ? 'Réponse trop volumineuse' : curl_error($ch);
        curl_close($ch);

        if ($curlError !== '') {
            return 'Nogon injoignable : ' . $curlError;
        }

        if ($httpCode >= 200 && $httpCode < 300) {
            return 'Nogon connecté et authentifié avec succès (HTTP ' . $httpCode . ').';
        }

        if ($httpCode === 401 || $httpCode === 403) {
            return 'Nogon est joignable mais le Token API est refusé (HTTP ' . $httpCode . ').';
        }

        // Si l'API renvoie 404 sur /api/profile, tester le endpoint configuré (/api/add)
        if ($httpCode === 404) {
            return 'Nogon est joignable (HTTP 404 sur /api/profile). Vérifiez votre endpoint.';
        }

        return 'Nogon a répondu avec le statut HTTP ' . $httpCode . '.';
    }

    // ---------------------------------------------------------------------
    // Nettoyage des liens de tracking (délégué à NogonUrlCleaner)
    // ---------------------------------------------------------------------

    public function cleanUrl(string $url, int $depth = 0): string {
        return (new NogonUrlCleaner($this->getExtraTrackingParams()))->cleanUrl($url, $depth);
    }

    /** @return array{queued:int,done:bool} */
    public function enqueueAllExisting(int $maxSeconds = 20): array {
        $cursor = (string)$this->getUserConfigurationValue('bulk_cursor');
        $deadline = time() + max(5, $maxSeconds);
        $queued = 0;
        $done = false;
        $seen = [];
        $entryDAO = FreshRSS_Factory::createEntryDao();
        $fetch = $this->isFlareEnabled();

        while (time() < $deadline) {
            try {
                $rows = $entryDAO->listWhere('a', 0, FreshRSS_Entry::STATE_ALL, order: 'DESC', id_max: (string)$cursor, limit: 300);
                $entries = $rows instanceof \Traversable ? iterator_to_array($rows, false) : $rows;
            } catch (\Throwable $e) {
                Minz_Log::error('Nogon: lecture impossible (' . $e->getMessage() . ')');
                break;
            }

            $new = 0;
            $last = $cursor;
            foreach ($entries as $entry) {
                if (!$entry instanceof FreshRSS_Entry) {
                    continue;
                }

                $id = (string)$entry->id();
                if ($cursor !== '' && $id === $cursor) {
                    continue;
                }
                if (isset($seen[$id])) {
                    continue;
                }
                $seen[$id] = true;
                $new++;

                $payload = $this->buildPayload($entry, false);
                if ($payload === null) {
                    // Article sans lien : impossible à envoyer, mais ne pas bloquer
                    // définitivement le curseur sur cet article.
                    $last = $id;
                    continue;
                }
                if (!$this->enqueue($payload, $fetch)) {
                    // Ne pas avancer au-delà d'un article non stocké : il sera
                    // retenté au prochain appel.
                    break;
                }
                $queued++;
                $last = $id;
            }

            if ($new === 0) {
                $done = true;
                break;
            }
            $cursor = $last;
        }

        $this->setUserConfigurationValue('bulk_cursor', $done ? '' : $cursor);
        return ['queued' => $queued, 'done' => $done];
    }
}
