<?php

declare(strict_types=1);

final class FreshExtension_nogon_Controller extends Minz_ActionController {

    public function sendAction(): void {
        if (!FreshRSS_Auth::hasAccess()) {
            Minz_Error::error(403);
            return;
        }

        if (!Minz_Request::isPost() || !FreshRSS_Auth::isCsrfOk()) {
            Minz_Error::error(403);
            return;
        }

        $entryId = Minz_Request::param('id');
        $entryDAO = FreshRSS_Factory::createEntryDao();
        $entry = $entryDAO->searchById($entryId);

        if ($entry === null) {
            if (Minz_Request::isAjax()) {
                $this->view->_layout(false);
                header('Content-Type: application/json; charset=UTF-8', true, 404);
                echo json_encode(['status' => 'error', 'message' => 'Article introuvable'], JSON_UNESCAPED_UNICODE);
                exit;
            }
            Minz_Request::bad(_t('feedback.sub.error'), ['c' => 'index', 'a' => 'index']);
            return;
        }

        $ext = $this->nogonExtension();
        $success = false;

        if ($ext !== null) {
            $success = $ext->sendToNogon($entry, false, true, true);
        }

        if (Minz_Request::isAjax()) {
            $this->view->_layout(false);
            header('Content-Type: application/json; charset=UTF-8');
            echo json_encode([
                'status' => $success ? 'ok' : (($ext !== null && $ext->wasQueued()) ? 'queued' : 'error'),
                'entry_id' => $entryId,
                'message' => $success
                    ? _t('ext.nogon.success_notification')
                    : (($ext !== null && $ext->wasQueued())
                        ? _t('ext.nogon.queued_notification')
                        : _t('ext.nogon.error_notification')),
            ], JSON_UNESCAPED_UNICODE);
            exit;
        }

        if ($success) {
            Minz_Request::good(_t('ext.nogon.success_notification'), ['c' => 'index', 'a' => 'index']);
        } elseif ($ext !== null && $ext->wasQueued()) {
            Minz_Request::good(_t('ext.nogon.queued_notification'), ['c' => 'index', 'a' => 'index']);
        } else {
            Minz_Request::bad(_t('ext.nogon.error_notification'), ['c' => 'index', 'a' => 'index']);
        }
    }

    private function nogonExtension(): ?NogonExtension {
        $ext = Minz_ExtensionManager::findExtension('Nogon');
        return $ext instanceof NogonExtension ? $ext : null;
    }

    private function currentUsername(): string {
        $user = '';
        if (class_exists('Minz_User', false) && method_exists('Minz_User', 'name')) {
            $user = (string)Minz_User::name();
        }
        if ($user === '') {
            $user = Minz_Session::paramString('currentUser');
        }
        // Le worker a besoin du nom FreshRSS réel pour lire la configuration ;
        // l'assainissement des fichiers est fait côté Python.
        return $user !== '' ? $user : '_';
    }

    /**
     * Vérifie que le script de dépilage existe et possède les permissions d'exécution (+x).
     * Tente un chmod 0755 automatique si le processus PHP en a le droit.
     *
     * @return array{ok: bool, error: string}
     */
    private function checkDrainScript(): array {
        $targetScript = '/usr/local/bin/drain_nogon_queue.py';
        $repoScript = dirname(__DIR__) . '/bin/drain_nogon_queue.py';

        if (!file_exists($targetScript)) {
            return [
                'ok' => false,
                'error' => 'Script introuvable : ' . $targetScript . ' (vérifiez le lien symbolique vers ' . $repoScript . ').',
            ];
        }

        if (!is_executable($targetScript)) {
            @chmod($targetScript, 0755);
            if (file_exists($repoScript)) {
                @chmod($repoScript, 0755);
            }
            clearstatcache(true, $targetScript);
            clearstatcache(true, $repoScript);

            if (!is_executable($targetScript)) {
                return [
                    'ok' => false,
                    'error' => 'Permission refusée : ' . $targetScript . ' n\'est pas exécutable. Exécutez : chmod +x ' . $repoScript,
                ];
            }
        }

        return ['ok' => true, 'error' => ''];
    }

    private function drainProcessPattern(string $user): string {
        return 'drain_nogon_queue\\.py.*--user ' . preg_quote($user, '/') . '([[:space:]]|$)';
    }

    private function isDrainRunning(string $user): bool {
        $pattern = escapeshellarg($this->drainProcessPattern($user));
        $output = @shell_exec('/usr/bin/pgrep -f ' . $pattern);
        return is_string($output) && trim($output) !== '';
    }

    private function backToConfiguration(string $message, bool $ok): void {
        // Les réponses distantes peuvent contenir du HTML ; les notifications
        // FreshRSS sont affichées sans échappement, on les traite comme du texte.
        $message = htmlspecialchars($message, ENT_QUOTES, 'UTF-8');
        $url = ['c' => 'extension', 'a' => 'configure', 'params' => ['e' => urlencode('Nogon')]];
        if ($ok) {
            Minz_Request::good($message, $url);
        } else {
            Minz_Request::bad($message, $url);
        }
    }

    private function runConfigurationTask(callable $task): void {
        if (!FreshRSS_Auth::hasAccess('admin')) {
            Minz_Error::error(403);
            return;
        }

        if (!Minz_Request::isPost() || !FreshRSS_Auth::isCsrfOk()) {
            Minz_Error::error(403);
            return;
        }

        $ext = $this->nogonExtension();
        if ($ext === null) {
            Minz_Error::error(404);
            return;
        }

        try {
            $ext->saveSettingsFromRequest();
            [$ok, $message] = $task($ext);
        } catch (\Throwable $e) {
            Minz_Log::error('Nogon: ' . $e->getMessage() . ' (' . $e->getFile() . ':' . $e->getLine() . ')');
            $ok = false;
            $message = 'Erreur : ' . $e->getMessage();
        }

        $this->backToConfiguration($message, $ok);
    }

    public function testNogonAction(): void {
        $this->runConfigurationTask(static function (NogonExtension $ext): array {
            $message = $ext->testNogonInstance();
            return [strpos($message, 'succès') !== false, $message];
        });
    }

    public function flareAction(): void {
        $this->runConfigurationTask(static function (NogonExtension $ext): array {
            $message = $ext->testFlareSolverr();
            return [strpos($message, 'FlareSolverr répond') === 0, $message];
        });
    }

    public function bulkAction(): void {
        $this->runConfigurationTask(static function (NogonExtension $ext): array {
            $r = $ext->enqueueAllExisting(20);
            return [true, $r['queued'] . ' article(s) mis en file d\'attente, '
                . ($r['done'] ? 'terminé.' : 'cliquez à nouveau pour continuer.')];
        });
    }

    public function flushAction(): void {
        $this->runConfigurationTask(static function (NogonExtension $ext): array {
            $q = $ext->flushQueue(1000, 20);
            $r = $ext->syncMarkedEntries(200);
            return [true, ($q['sent'] + $r['sent']) . ' envoyé(s), ' . $r['failed'] . ' échec(s), '
                . $q['remaining'] . ' en file d\'attente.'];
        });
    }

    public function drainAction(): void {
        if (!FreshRSS_Auth::hasAccess('admin') || !Minz_Request::isPost() || !FreshRSS_Auth::isCsrfOk()) {
            Minz_Error::error(403);
            return;
        }

        $ext = $this->nogonExtension();
        if ($ext === null) {
            Minz_Error::error(404);
            return;
        }

        try {
            $ext->saveSettingsFromRequest();
        } catch (\Throwable $e) {
            Minz_Log::error('Nogon: ' . $e->getMessage() . ' (' . $e->getFile() . ':' . $e->getLine() . ')');
            $this->backToConfiguration('Erreur lors de la sauvegarde des paramètres : ' . $e->getMessage(), false);
            return;
        }

        $scriptCheck = $this->checkDrainScript();
        if (!$scriptCheck['ok']) {
            Minz_Log::error('Nogon: ' . $scriptCheck['error']);
            $this->backToConfiguration('⚠️ ' . $scriptCheck['error'], false);
            return;
        }

        $user = $this->currentUsername();
        if ($this->isDrainRunning($user)) {
            $this->backToConfiguration(_t('ext.nogon.drain_already_running'), true);
            return;
        }

        $statusFile = $ext->drainStatusPath();
        @file_put_contents($statusFile, json_encode([
            'running' => true,
            'processed' => 0,
            'total' => 0,
            'pct' => 0.0,
            'sent' => 0,
            'conflict' => 0,
            'failed' => 0,
            'dead' => 0,
            'rate' => 0.0,
            'eta_min' => 0.0,
            'message' => _t('ext.nogon.drain_init'),
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
        @chmod($statusFile, 0600);

        $envVars = sprintf(
            'FRESHRSS_DATA=%s NOGON_USER=%s',
            escapeshellarg(DATA_PATH),
            escapeshellarg($user)
        );

        $logFile = escapeshellarg($ext->drainLogPath());
        $userArg = escapeshellarg($user);
        $cmd = "umask 077; {$envVars} /usr/bin/nohup /usr/bin/python3 -u /usr/local/bin/drain_nogon_queue.py --user {$userArg} </dev/null > {$logFile} 2>&1 &";
        exec($cmd);
        usleep(400000);

        $this->backToConfiguration(_t('ext.nogon.drain_started'), true);
    }

    public function drainStopAction(): void {
        if (!FreshRSS_Auth::hasAccess('admin') || !Minz_Request::isPost() || !FreshRSS_Auth::isCsrfOk()) {
            Minz_Error::error(403);
            return;
        }

        $user = $this->currentUsername();
        $pattern = escapeshellarg($this->drainProcessPattern($user));
        exec('/usr/bin/pkill -f ' . $pattern);

        $ext = $this->nogonExtension();
        $statusFile = $ext !== null ? $ext->drainStatusPath() : (DATA_PATH . '/nogon-drain-status-' . NogonExtension::sanitizeUsername($user) . '.json');
        if (is_file($statusFile)) {
            $data = json_decode((string)file_get_contents($statusFile), true);
            if (is_array($data)) {
                $data['running'] = false;
                $data['message'] = _t('ext.nogon.drain_stopped_msg');
                @file_put_contents($statusFile, json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
                @chmod($statusFile, 0600);
            }
        }

        $this->backToConfiguration(_t('ext.nogon.drain_stop_requested'), true);
    }

    public function drainStatusAction(): void {
        if (!FreshRSS_Auth::hasAccess()) {
            Minz_Error::error(403);
            return;
        }

        $this->view->_layout(false);
        header('Content-Type: application/json; charset=UTF-8');

        $user = $this->currentUsername();
        $running = $this->isDrainRunning($user);
        $scriptPath = '/usr/local/bin/drain_nogon_queue.py';
        $scriptReady = is_file($scriptPath) && is_executable($scriptPath);
        $ext = $this->nogonExtension();
        $statusFile = $ext !== null ? $ext->drainStatusPath() : (DATA_PATH . '/nogon-drain-status-' . NogonExtension::sanitizeUsername($user) . '.json');
        $data = [
            'running' => $running,
            'script_ok' => $scriptReady,
            'script_error' => $scriptReady ? '' : 'Script absent ou non exécutable : ' . $scriptPath,
        ];

        if (is_file($statusFile)) {
            $fileData = json_decode((string)file_get_contents($statusFile), true);
            if (is_array($fileData)) {
                $data = array_merge($fileData, $data);
            }
        }

        $data['queue_size'] = $ext !== null ? $ext->queueSize() : 0;

        echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        exit;
    }
}
