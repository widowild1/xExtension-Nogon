<?php

declare(strict_types=1);

/**
 * Nettoie les paramètres de tracking et déroule les redirections Google/Facebook.
 */
final class NogonUrlCleaner {

    private const TRACKING_PARAMS = [
        'fbclid', 'gclid', 'gclsrc', 'dclid', 'gbraid', 'wbraid', 'msclkid', 'yclid', 'twclid', 'ttclid',
        'li_fat_id', 'igshid', 'igsh', 'mc_cid', 'mc_eid', '_hsenc', '_hsmi', 'hsctatracking', 'mkt_tok',
        'vero_id', 'oly_enc_id', 'oly_anon_id', '__s', 'rb_clickid', 's_kwcid', 'ef_id', 'cmpid', 'ocid',
        'spm', 'wt_mc', 'xtor', 'ref_src', 'ref_url', 'trk', 'trkid', '_ga', '_gl', 'at_medium', 'at_campaign',
        'sr_share', 'soc_src', 'soc_trk', 'ncid', 'cid_source', 'feedburner', 'ito', 'sthash',
    ];

    private const TRACKING_PREFIXES = ['utm_', 'pk_', 'mtm_', 'matomo_', 'hmb_', 'trk_', 'pd_rd_', 'pf_rd_', 'itm_'];

    /** @var list<string> */
    private array $extraExact = [];

    /** @var list<string> */
    private array $extraPrefixes = [];

    public function __construct(string $extraTrackingParams = '') {
        foreach (explode(',', strtolower($extraTrackingParams)) as $extra) {
            $extra = trim($extra);
            if ($extra === '') {
                continue;
            }
            if (substr($extra, -1) === '*') {
                $prefix = rtrim($extra, '*');
                if ($prefix !== '') {
                    $this->extraPrefixes[] = $prefix;
                }
            } else {
                $this->extraExact[] = $extra;
            }
        }
    }

    private function isTrackingParam(string $key): bool {
        $key = strtolower($key);
        if (in_array($key, self::TRACKING_PARAMS, true) || in_array($key, $this->extraExact, true)) {
            return true;
        }

        foreach (self::TRACKING_PREFIXES as $prefix) {
            if (strncmp($key, $prefix, strlen($prefix)) === 0) {
                return true;
            }
        }

        foreach ($this->extraPrefixes as $prefix) {
            if (strncmp($key, $prefix, strlen($prefix)) === 0) {
                return true;
            }
        }

        return false;
    }

    public static function isPublicIp(string $ip): bool {
        $ip = trim($ip, '[]');
        if (!filter_var($ip, FILTER_VALIDATE_IP)) {
            return false;
        }

        // Contrôler explicitement les adresses IPv4 mappées en IPv6.
        if (filter_var($ip, FILTER_VALIDATE_IP, FILTER_FLAG_IPV6)) {
            $packed = @inet_pton($ip);
            $mappedPrefix = str_repeat("\x00", 10) . "\xff\xff";
            if ($packed !== false && strlen($packed) === 16 && substr($packed, 0, 12) === $mappedPrefix) {
                $ipv4 = @inet_ntop(substr($packed, 12, 4));
                return $ipv4 !== false && filter_var(
                    $ipv4,
                    FILTER_VALIDATE_IP,
                    FILTER_FLAG_NO_PRIV_RANGE | FILTER_FLAG_NO_RES_RANGE
                ) !== false;
            }
        }

        return filter_var(
            $ip,
            FILTER_VALIDATE_IP,
            FILTER_FLAG_NO_PRIV_RANGE | FILTER_FLAG_NO_RES_RANGE
        ) !== false;
    }

    public static function isValidHttpUrl(string $url): bool {
        $url = trim($url);
        if ($url === '' || preg_match('/[\x00-\x20\x7F]/', $url)) {
            return false;
        }
        $parts = parse_url($url);
        if (!is_array($parts) || !isset($parts['scheme'], $parts['host'])
            || isset($parts['user']) || isset($parts['pass'])
            || !in_array(strtolower($parts['scheme']), ['http', 'https'], true)) {
            return false;
        }
        $host = trim((string)$parts['host'], '[]');
        if ($host === '' || str_contains($host, '%') || preg_match('/\s/', $host)
            || str_contains($host, chr(92)) || str_contains($host, '/') || str_contains($host, '@')
            || str_contains($host, '?') || str_contains($host, '#')) {
            return false;
        }
        if (isset($parts['port']) && ($parts['port'] < 1 || $parts['port'] > 65535)) {
            return false;
        }
        if (filter_var($host, FILTER_VALIDATE_IP)) {
            return self::isPublicIp($host);
        }
        if (function_exists('idn_to_ascii')) {
            $asciiHost = idn_to_ascii($host);
            if ($asciiHost === false) {
                return false;
            }
            $host = $asciiHost;
        }
        if (!preg_match('/^[A-Za-z0-9.-]+$/', $host) || preg_match('/^[0-9.]+$/', $host)) {
            return false;
        }
        $labels = explode('.', rtrim($host, '.'));
        if (count($labels) < 2) {
            return false;
        }
        foreach ($labels as $label) {
            if ($label === '' || strlen($label) > 63 || str_starts_with($label, '-') || str_ends_with($label, '-')) {
                return false;
            }
        }
        return true;
    }

    /**
     * Valide la destination d'un article, y compris les réponses DNS.
     * Le filtrage réseau de sortie reste indispensable pour les rebinding DNS.
     */
    public static function isSafeHttpUrl(string $url): ?bool {
        if (!self::isValidHttpUrl($url)) {
            return false;
        }
        $parts = parse_url($url);
        $host = trim(strtolower((string)$parts['host']), '[]');
        if (filter_var($host, FILTER_VALIDATE_IP)) {
            return true;
        }
        $host = rtrim($host, '.');
        if ($host === 'localhost' || str_ends_with($host, '.local')
            || str_ends_with($host, '.lan') || str_ends_with($host, '.internal')) {
            return false;
        }
        if (function_exists('idn_to_ascii')) {
            $asciiHost = idn_to_ascii($host);
            if ($asciiHost === false) {
                return false;
            }
            $host = $asciiHost;
        }

        $ips = [];
        $records = @dns_get_record($host, DNS_A | DNS_AAAA);
        if (is_array($records)) {
            foreach ($records as $record) {
                if (isset($record['ip'])) {
                    $ips[] = $record['ip'];
                } elseif (isset($record['ipv6'])) {
                    $ips[] = $record['ipv6'];
                }
            }
        }
        if ($ips === []) {
            $ipv4Records = @gethostbynamel($host);
            if (is_array($ipv4Records)) {
                $ips = $ipv4Records;
            }
        }
        if ($ips === []) {
            return null;
        }
        foreach ($ips as $ip) {
            if (!self::isPublicIp($ip)) {
                return false;
            }
        }
        return true;
    }

    public function cleanUrl(string $url, int $depth = 0): string {
        $parts = parse_url($url);
        if ($parts === false || !isset($parts['scheme'], $parts['host']) || !in_array(strtolower($parts['scheme']), ['http', 'https'], true)) {
            return $url;
        }
        if (isset($parts['user']) || isset($parts['pass'])) {
            return '';
        }

        $host = strtolower($parts['host']);
        $path = $parts['path'] ?? '';
        $query = $parts['query'] ?? '';

        if ($depth < 2 && $query !== '') {
            $target = null;
            parse_str($query, $q);
            if (in_array($host, ['www.google.com', 'google.com'], true) && $path === '/url') {
                $target = $q['url'] ?? ($q['q'] ?? null);
            } elseif (in_array($host, ['l.facebook.com', 'lm.facebook.com'], true) && $path === '/l.php') {
                $target = $q['u'] ?? null;
            }
            if (is_string($target) && preg_match('~^https?://~i', $target) === 1) {
                return $this->cleanUrl($target, $depth + 1);
            }
        }

        if ($query !== '') {
            $kept = [];
            foreach (explode('&', $query) as $pair) {
                if ($pair === '') {
                    continue;
                }
                $key = urldecode(explode('=', $pair, 2)[0]);
                if (!$this->isTrackingParam($key)) {
                    $kept[] = $pair;
                }
            }
            $query = implode('&', $kept);
        }

        $fragment = $parts['fragment'] ?? '';
        if ($fragment !== '' && preg_match('/^(xtor|utm_|ref=|ito=|xt=)/i', $fragment) === 1) {
            $fragment = '';
        }

        $clean = $parts['scheme'] . '://';
        $clean .= $parts['host'] . (isset($parts['port']) ? ':' . $parts['port'] : '') . $path;
        if ($query !== '') {
            $clean .= '?' . $query;
        }
        if ($fragment !== '') {
            $clean .= '#' . $fragment;
        }

        return $clean;
    }
}
