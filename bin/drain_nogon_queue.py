#!/usr/bin/env python3
import argparse
import os
import sys
import re
import json
import time
import glob
import fcntl
import hashlib
import ipaddress
import signal
import ssl
import subprocess
import urllib.request
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from threading import Lock, Event

DATA_DIR = os.getenv("FRESHRSS_DATA", "/opt/freshrss/data")
WORKERS = max(1, int(os.getenv("NOGON_WORKERS", "2")))
BATCH_SIZE = min(100, max(1, int(os.getenv("NOGON_BATCH_SIZE", "25"))))
MAX_BATCH_BYTES = 20 * 1024 * 1024  # 20 MiB par lot (limite serveur par défaut : 40 MiB)
REQUEST_DELAY = max(0.0, float(os.getenv("NOGON_DELAY", "0.5")))
USE_BATCH = os.getenv("NOGON_USE_BATCH", "1").strip().lower() not in ("0", "false", "no")
BACKOFF_THRESHOLD = 3
BACKOFF_SECONDS = 15
PERMANENT_HTTP_ERRORS = {400, 404, 410, 422}
AUTH_HTTP_ERRORS = {401, 403}
MEDIA_EXTS = (".mp4", ".wmv", ".mkv", ".avi", ".mov", ".webm", ".jpg", ".jpeg", ".png", ".gif", ".zip", ".rar")

stop_event = Event()


def handle_sigterm(signum, frame):
    stop_event.set()


signal.signal(signal.SIGTERM, handle_sigterm)
signal.signal(signal.SIGINT, handle_sigterm)


def status_file_for(username=None):
    if username:
        return os.path.join(DATA_DIR, f"nogon-drain-status-{username}.json")
    return os.path.join(DATA_DIR, "nogon-drain-status.json")


def write_status(data, status_file=None):
    target = status_file or status_file_for()
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, target)
        try:
            os.chmod(target, 0o660)
        except OSError:
            pass
    except Exception:
        pass


def legacy_sanitize_username(username):
    sanitized = re.sub(r"[^A-Za-z0-9_.-]", "_", username or "_")
    return sanitized or "_"


def sanitize_username(username):
    """Nom de fichier collision-free, identique à NogonExtension::sanitizeUsername."""
    original = username or "_"
    sanitized = legacy_sanitize_username(original)
    if sanitized != original:
        sanitized += "~" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:12]
    return sanitized


def discover_users(cli_user=None):
    """Retourne les noms FreshRSS réels à traiter, sans confondre les files."""
    target_user = (cli_user or os.getenv("NOGON_USER", "")).strip()
    if target_user:
        return [target_user]

    users_by_file = {}
    for user_dir in glob.glob(os.path.join(DATA_DIR, "users", "*")):
        if not os.path.isdir(user_dir):
            continue
        raw_user = os.path.basename(user_dir)
        for file_user in {sanitize_username(raw_user), legacy_sanitize_username(raw_user)}:
            users_by_file.setdefault(file_user, set()).add(raw_user)

    users = set()
    for path in glob.glob(os.path.join(DATA_DIR, "nogon-queue-*.jsonl*")):
        if path.endswith((".lock", ".consume.lock", ".tmp", ".retry")):
            continue
        basename = os.path.basename(path)
        m = re.match(r"^nogon-queue-(.+?)\.jsonl(?:\.(?:in|processing))?$", basename)
        if not m:
            continue
        file_user = m.group(1)
        raw_users = users_by_file.get(file_user)
        if raw_users and len(raw_users) == 1:
            users.update(raw_users)
        elif raw_users:
            # Une ancienne file peut avoir été partagée par deux assainissements.
            # Ne pas deviner son propriétaire : la migration explicite reste possible.
            print(f"[!] File ambiguë ignorée pour éviter un mélange de comptes : {basename}")
        else:
            # Compatibilité avec une file orpheline ou un compte sans répertoire.
            users.add(file_user)
    return sorted(users)


def count_lines_streaming(files):
    """Compte les lignes sans charger le fichier en RAM.

    Les erreurs de lecture sont volontairement propagées : une file illisible
    ne doit jamais être confondue avec une file vide puis supprimée.
    """
    total = 0
    for qf in files:
        if not os.path.isfile(qf):
            continue
        with open(qf, "rb") as f:
            for line in f:
                if line.strip():
                    total += 1
    return total


def detect_username(queue_files):
    username = os.getenv("NOGON_USER", "").strip()
    if not username and queue_files:
        basename = os.path.basename(queue_files[0])
        m = re.match(r"^nogon-queue-(.+?)\.jsonl", basename)
        if m:
            username = m.group(1)

    if not username:
        user_dirs = [d for d in glob.glob(os.path.join(DATA_DIR, "users", "*")) if os.path.isdir(d)]
        username = os.path.basename(user_dirs[0]) if user_dirs else "_"

    return username


def resolve_nogon_credentials(username, allow_env=False):
    # Les identifiants globaux ne sont utilisables que pour un seul utilisateur
    # explicitement ciblé ; ils ne doivent jamais être appliqués à tout un parc.
    env_url = os.getenv("NOGON_URL", "").strip() if allow_env else ""
    env_token = os.getenv("NOGON_TOKEN", "").strip() if allow_env else ""
    env_verify_ssl = os.getenv("NOGON_VERIFY_SSL", "").strip().lower() if allow_env else ""
    env_origin = os.getenv("NOGON_ORIGIN", "").strip() if allow_env else ""
    verify_override = None
    if env_verify_ssl in ("0", "false", "no"):
        verify_override = False
    elif env_verify_ssl in ("1", "true", "yes"):
        verify_override = True

    if env_url and env_token:
        return env_url, env_token, (True if verify_override is None else verify_override), env_origin

    php_code = """
    $user = $argv[1] ?? '_';
    $dataDir = $argv[2] ?? '/opt/freshrss/data';
    $paths = [$dataDir . '/users/' . $user . '/config.php'];
    // Seule la configuration legacy du compte interne peut utiliser le fichier global.
    if ($user === '_') {
        $paths[] = $dataDir . '/config.php';
    }
    $res = ['api_url' => '', 'endpoint_path' => '/api/add', 'api_token' => '', 'api_origin' => '', 'verify_ssl' => true];
    foreach ($paths as $p) {
        if (file_exists($p)) {
            $c = @include $p;
            if (is_array($c)) {
                $ext = $c['extensions']['Nogon'] ?? $c['extensions']['xExtension-Nogon'] ?? [];
                if (!empty($ext['api_url'])) $res['api_url'] = $ext['api_url'];
                if (!empty($ext['endpoint_path'])) $res['endpoint_path'] = $ext['endpoint_path'];
                if (!empty($ext['api_token'])) $res['api_token'] = $ext['api_token'];
                if (!empty($ext['api_origin'])) $res['api_origin'] = $ext['api_origin'];
                if (array_key_exists('verify_ssl', $ext)) $res['verify_ssl'] = (bool)$ext['verify_ssl'];
            }
        }
    }
    echo json_encode($res);
    """
    try:
        out = subprocess.check_output(
            ["php", "-r", php_code, "--", username, DATA_DIR],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        data = json.loads(out)
        base_url = env_url or data.get("api_url", "")
        endpoint = data.get("endpoint_path", "/api/add")
        if base_url:
            resolved_url = base_url.rstrip("/") + ("/" + endpoint.lstrip("/") if endpoint else "/api/add")
        else:
            resolved_url = ""
        resolved_token = env_token or data.get("api_token", "")
        resolved_origin = env_origin or data.get("api_origin", "")
        verify_ssl = bool(data.get("verify_ssl", True)) if verify_override is None else verify_override
        return resolved_url, resolved_token, verify_ssl, resolved_origin
    except Exception:
        return env_url, env_token, (True if verify_override is None else verify_override), env_origin


def build_batch_url(add_url):
    if add_url.endswith("/api/add"):
        return add_url[:-8] + "/api/batch"
    return add_url.rstrip("/") + "/api/batch"


def acquire_lock(lock_path, max_wait=60):
    f = open(lock_path, "a+")
    start = time.time()
    while time.time() - start < max_wait:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if stop_event.is_set():
                f.close()
                sys.exit(0)
            print("[*] Verrou occupé par FreshRSS. Attente (2s)...")
            stop_event.wait(2)
    f.close()
    print(f"[-] Impossible d'acquérir le verrou après {max_wait}s ({lock_path}).")
    sys.exit(1)


def rotate_incoming_to_processing(base_queue_file, write_lock_file, in_file, proc_file):
    """Déplace atomiquement une file vers .processing, sans copie ni suppression.

    Si .processing existe déjà, les fichiers .in et .jsonl sont conservés pour
    les passages suivants. Cela évite les doublons et les lignes mélangées après
    une interruption. Les producteurs continuent d'écrire dans .jsonl sous le
    verrou d'écriture pendant le renommage.
    """
    if os.path.exists(proc_file):
        return

    if os.path.exists(in_file):
        os.replace(in_file, proc_file)
        return

    if not os.path.exists(base_queue_file):
        return

    wlock_fd = acquire_lock(write_lock_file, max_wait=15)
    try:
        if (
            not os.path.exists(proc_file)
            and not os.path.exists(in_file)
            and os.path.exists(base_queue_file)
        ):
            os.replace(base_queue_file, proc_file)
    finally:
        fcntl.flock(wlock_fd, fcntl.LOCK_UN)
        wlock_fd.close()



def recover_interrupted_queue(proc_file, retry_tmp_file):
    """Récupère un retry orphelin sans jamais écraser un processing existant."""
    if not os.path.exists(retry_tmp_file):
        return
    if os.path.exists(proc_file):
        raise RuntimeError(
            ".processing et .processing.tmp existent tous les deux ; "
            "les fichiers sont conservés pour récupération manuelle."
        )
    os.replace(retry_tmp_file, proc_file)


def is_valid_http_url(url):
    try:
        raw = str(url).strip()
        if not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
            return False
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        host = parsed.hostname
        if not host or "%" in host or any(char.isspace() for char in host):
            return False
        host = host.rstrip(".")
        if not host:
            return False
        try:
            _ = parsed.port
        except ValueError:
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return True
        if re.fullmatch(r"[0-9.]+", host):
            return False
        ascii_host = host.encode("idna").decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", ascii_host):
            return False
        labels = ascii_host.split(".")
        if len(labels) < 2:
            return False
        return all(
            label and len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
            for label in labels
        )
    except (ValueError, UnicodeError):
        return False

def post_json(url, api_token, body_obj, timeout=60, verify_ssl=True, origin=None):
    parsed_u = urllib.parse.urlsplit(url)
    origin = origin or (f"{parsed_u.scheme}://{parsed_u.netloc}" if parsed_u.scheme and parsed_u.netloc else "")
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Accept": "application/json",
        "Authorization": f"Bearer {api_token}",
        "User-Agent": "FreshRSS-Nogon-Bulk/2.2-stream",
        "Origin": origin,
    }
    data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    ssl_ctx = None if verify_ssl else ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.getcode(), raw


def sanitize_error_message(value):
    """Produit un message court sans URL susceptible de contenir un secret."""
    if not isinstance(value, str):
        value = str(value or "")
    value = re.sub(r"https?://\S+", "[URL expurgée]", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value).strip()[:300]


def error_message(raw):
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return sanitize_error_message(data.get("error") or data.get("message") or data.get("detail") or "")


def http_error_message(exc):
    try:
        raw = exc.read()
    except Exception:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return error_message(raw)


def send_single_to_nogon(add_url, api_token, payload, verify_ssl=True, origin=None):
    try:
        code, raw = post_json(add_url, api_token, payload, timeout=30, verify_ssl=verify_ssl, origin=origin)
        if 200 <= code < 300:
            return ("sent", code, "")
        return ("retry", code, error_message(raw))
    except urllib.error.HTTPError as e:
        detail = http_error_message(e)
        if e.code == 409:
            return ("conflict", 409, detail)
        if e.code in AUTH_HTTP_ERRORS:
            return ("auth", e.code, detail)
        if e.code in PERMANENT_HTTP_ERRORS:
            return ("dead", e.code, detail)
        return ("retry", e.code, detail)
    except Exception:
        return ("retry", 0, "")


def send_batch_to_nogon(batch_url, add_url, api_token, payloads, verify_ssl=True, origin=None):
    """
    Envoie un lot via POST /api/batch ({"ops": [{"op": "add", ...}, ...]}).
    En cas de repli (endpoint absent ou erreur globale sur le lot), bascule sur /api/add.
    """
    ops = []
    for p in payloads:
        op = dict(p)
        op["op"] = "add"
        ops.append(op)

    try:
        code, raw = post_json(batch_url, api_token, {"ops": ops}, timeout=90, verify_ssl=verify_ssl, origin=origin)
        if 200 <= code < 300:
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                # Un 2xx sans résultats exploitables ne prouve pas l'indexation.
                detail = error_message(raw)
                return [("retry", code, p, detail) for p in payloads]

            results_list = None
            if isinstance(parsed, dict):
                for key in ("results", "ops", "items"):
                    if isinstance(parsed.get(key), list):
                        results_list = parsed[key]
                        break
            elif isinstance(parsed, list):
                results_list = parsed

            if not isinstance(results_list, list) or len(results_list) != len(payloads):
                detail = error_message(raw)
                return [("retry", code, p, detail) for p in payloads]

            outcomes = []
            for item_res, p in zip(results_list, payloads):
                if not isinstance(item_res, dict):
                    outcomes.append(("retry", code, p, ""))
                    continue

                raw_status = item_res.get("status") or item_res.get("code")
                if raw_status is None:
                    raw_status = 200 if item_res.get("ok") is True else 500
                try:
                    item_code = int(raw_status)
                except (TypeError, ValueError):
                    outcomes.append(("retry", code, p, ""))
                    continue

                err_msg = str(item_res.get("error") or "").lower()
                detail = sanitize_error_message(item_res.get("error") or item_res.get("message") or "")
                if 200 <= item_code < 300 and not err_msg:
                    outcomes.append(("sent", item_code, p, ""))
                elif item_code == 409 or "exist" in err_msg or "duplicate" in err_msg or "conflict" in err_msg:
                    outcomes.append(("conflict", 409, p, detail))
                elif item_code in AUTH_HTTP_ERRORS:
                    outcomes.append(("auth", item_code, p, detail))
                elif item_code in PERMANENT_HTTP_ERRORS:
                    outcomes.append(("dead", item_code, p, detail))
                else:
                    outcomes.append(("retry", item_code, p, detail))
            return outcomes

        detail = error_message(raw)
        return [("retry", code, p, detail) for p in payloads]

    except urllib.error.HTTPError as e:
        detail = http_error_message(e)
        if e.code in AUTH_HTTP_ERRORS:
            return [("auth", e.code, p, detail) for p in payloads]
        if e.code in (400, 404, 405, 413, 422):
            return [
                (out, c, p, error)
                for p in payloads
                for out, c, error in [send_single_to_nogon(add_url, api_token, p, verify_ssl=verify_ssl, origin=origin)]
            ]
        return [("retry", e.code, p, detail) for p in payloads]
    except Exception:
        return [("retry", 0, p, "") for p in payloads]


def iter_stream_batches(queue_files, max_items, max_bytes, skipped_items=None):
    """Lit le JSONL sans charger les articles en mémoire.

    Les éléments non envoyables sont signalés dans ``skipped_items`` afin d'être
    archivés dans une dead-letter, jamais supprimés silencieusement. Les URLs
    dupliquées sont envoyées séparément : Nogon pourra répondre 409, mais une
    version plus récente d'un article ne sera pas perdue par dédoublonnage.
    """
    cur_chunk = []
    cur_bytes = 32

    def skip(reason, item, raw):
        if skipped_items is not None:
            skipped_items.append({
                "reason": reason,
                "payload": item.get("payload") if isinstance(item, dict) else None,
                "raw": raw,
            })

    for qf in queue_files:
        if not os.path.isfile(qf):
            continue
        with open(qf, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    skip("invalid_json", None, line)
                    continue

                if not isinstance(item, dict):
                    skip("invalid_payload", item, line)
                    continue
                payload = item.get("payload")
                if not isinstance(payload, dict):
                    skip("invalid_payload", item, line)
                    continue
                url = payload.get("url")
                if not url or not is_valid_http_url(url):
                    skip("invalid_url", item, line)
                    continue
                if urllib.parse.urlsplit(str(url)).path.lower().endswith(MEDIA_EXTS):
                    skip("media_excluded", item, line)
                    continue

                p_bytes = len(line.encode("utf-8", errors="ignore")) + 16
                if cur_chunk and (len(cur_chunk) >= max_items or cur_bytes + p_bytes > max_bytes):
                    yield cur_chunk
                    cur_chunk = []
                    cur_bytes = 32

                cur_chunk.append(payload)
                cur_bytes += p_bytes

    if cur_chunk:
        yield cur_chunk


def migrate_legacy_queue(base_queue_file, legacy_base_file, write_lock_file):
    """Migre les anciens noms de files par renommage, jamais par suppression."""
    if base_queue_file == legacy_base_file:
        return
    lock_fd = acquire_lock(write_lock_file, max_wait=15)
    try:
        for suffix in ("", ".in", ".processing"):
            source = legacy_base_file + suffix
            target = base_queue_file + suffix
            if os.path.exists(source) and not os.path.exists(target):
                os.replace(source, target)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


def drain_user(username, allow_env=False):
    file_username = sanitize_username(username)
    status_file = status_file_for(file_username)
    add_url, api_token, verify_ssl, api_origin = resolve_nogon_credentials(username, allow_env=allow_env)
    if not add_url or not api_token:
        err = f"Erreur critique ({username}) : URL ou Jeton Nogon introuvable dans la configuration FreshRSS."
        print(f"[-] {err}")
        write_status({"running": False, "processed": 0, "total": 0, "pct": 0.0, "message": err}, status_file)
        return False

    batch_url = build_batch_url(add_url)
    base_queue_file = os.path.join(DATA_DIR, f"nogon-queue-{file_username}.jsonl")
    write_lock_file = base_queue_file + ".lock"
    consume_lock_file = base_queue_file + ".consume.lock"
    in_file = base_queue_file + ".in"
    proc_file = base_queue_file + ".processing"
    retry_tmp_file = proc_file + ".tmp"
    dead_letter_file = os.path.join(DATA_DIR, f"nogon-dead-{file_username}.jsonl")

    mode_str = f"batch={batch_url} (lot={BATCH_SIZE})" if USE_BATCH else f"unitaire={add_url}"
    print(f"[*] Utilisateur={username} | Mode streaming | Cible : {mode_str} | workers={WORKERS}, delay={REQUEST_DELAY}s, verify_ssl={verify_ssl}")
    print(f"[*] Verrou consommateur : {consume_lock_file}")
    consume_lock_fd = acquire_lock(consume_lock_file, max_wait=60)

    try:
        try:
            recover_interrupted_queue(proc_file, retry_tmp_file)
        except (OSError, RuntimeError) as exc:
            message = f"File interrompue à récupérer pour {username} : {exc}"
            print(f"[-] {message}")
            write_status({
                "running": False,
                "processed": 0,
                "total": 0,
                "pct": 0.0,
                "message": message,
            }, status_file)
            return False

        legacy_base_file = os.path.join(DATA_DIR, f"nogon-queue-{legacy_sanitize_username(username)}.jsonl")
        migrate_legacy_queue(base_queue_file, legacy_base_file, write_lock_file)
        rotate_incoming_to_processing(base_queue_file, write_lock_file, in_file, proc_file)

        if not os.path.isfile(proc_file):
            print(f"[+] Aucune file d'attente à traiter pour {username}.")
            write_status({"running": False, "processed": 0, "total": 0, "pct": 100.0, "message": "File d'attente vide"}, status_file)
            return True

        queue_files = [proc_file]
        try:
            total = count_lines_streaming(queue_files)
        except OSError as exc:
            message = f"Lecture impossible de la file pour {username} : {exc}"
            print(f"[-] {message}")
            write_status({
                "running": False, "processed": 0, "total": 0, "pct": 0.0,
                "message": message,
            }, status_file)
            return False
        if total == 0:
            try:
                os.unlink(proc_file)
            except OSError:
                pass
            write_status({"running": False, "processed": 0, "total": 0, "pct": 100.0, "message": "Aucun article à traiter"}, status_file)
            return True

        write_status({
            "running": True, "processed": 0, "total": total, "pct": 0.0,
            "sent": 0, "conflict": 0, "failed": 0, "dead": 0, "rate": 0.0, "eta_min": 0.0,
        }, status_file)

        start_time = time.time()
        stats = {
            "sent": 0, "conflict": 0, "failed": 0, "dead": 0, "auth": 0,
            "processed": 0, "remaining": 0, "consecutive_errors": 0,
        }
        stats_lock = Lock()

        retry_fh = open(retry_tmp_file, "w", encoding="utf-8")
        dead_fh = open(dead_letter_file, "a", encoding="utf-8")

        def write_retry(payloads):
            now_ts = int(time.time())
            for rp in payloads:
                retry_fh.write(json.dumps({"queued_at": now_ts, "fetch": False, "payload": rp}, ensure_ascii=False) + "\n")
                stats["remaining"] += 1
            retry_fh.flush()

        def worker(batch):
            if stop_event.is_set():
                with stats_lock:
                    write_retry(batch)
                return

            if USE_BATCH and len(batch) > 1:
                results = send_batch_to_nogon(batch_url, add_url, api_token, batch, verify_ssl=verify_ssl, origin=api_origin)
            else:
                results = [
                    (out, c, p, error)
                    for p in batch
                    for out, c, error in [send_single_to_nogon(add_url, api_token, p, verify_ssl=verify_ssl, origin=api_origin)]
                ]

            should_backoff = False

            with stats_lock:
                for outcome, code, payload, error in results:
                    stats["processed"] += 1
                    if outcome == "sent":
                        stats["sent"] += 1
                        stats["consecutive_errors"] = 0
                    elif outcome == "conflict":
                        stats["conflict"] += 1
                        stats["consecutive_errors"] = 0
                    elif outcome == "auth":
                        stats["auth"] += 1
                        write_retry([payload])
                        stop_event.set()
                    elif outcome == "dead":
                        stats["dead"] += 1
                        stats["consecutive_errors"] = 0
                        dead_fh.write(json.dumps({
                            "failed_at": int(time.time()),
                            "reason": f"http_{code}",
                            "http_code": code,
                            "error": error,
                            "payload": payload,
                        }, ensure_ascii=False) + "\n")
                        dead_fh.flush()
                    else:
                        stats["failed"] += 1
                        stats["consecutive_errors"] += 1
                        write_retry([payload])
                        if stats["consecutive_errors"] >= BACKOFF_THRESHOLD:
                            stats["consecutive_errors"] = 0
                            should_backoff = True

                p = stats["processed"]
                elapsed = time.time() - start_time
                rate = p / elapsed if elapsed > 0 else 0
                pct = round(min(100.0, (p / total) * 100), 1)
                eta = round(((total - p) / rate) / 60, 1) if rate > 0 and total > p else 0.0
                write_status({
                    "running": True, "processed": p, "total": total, "pct": pct,
                    "sent": stats["sent"], "conflict": stats["conflict"],
                    "failed": stats["failed"], "dead": stats["dead"],
                    "rate": round(rate, 1), "eta_min": eta,
                }, status_file)
                print(
                    f"\r[{pct}%] {p}/{total} | +{stats['sent']} ok | {stats['conflict']} vus | "
                    f"{stats['failed']} retry | {stats['dead']} morts | {rate:.1f} art/s",
                    end="",
                )
                sys.stdout.flush()

            if should_backoff and not stop_event.is_set():
                print(f"\n[!] Nogon saturé/injoignable : pause de récupération ({BACKOFF_SECONDS}s)...")
                stop_event.wait(BACKOFF_SECONDS)
            elif REQUEST_DELAY > 0 and not stop_event.is_set():
                stop_event.wait(REQUEST_DELAY)

        # Backpressure : au maximum WORKERS lots en vol simultanément en mémoire
        max_in_flight = max(1, WORKERS * 2)
        in_flight = set()
        skipped_items = []
        batch_iter = iter_stream_batches(
            queue_files,
            BATCH_SIZE if USE_BATCH else 1,
            MAX_BATCH_BYTES,
            skipped_items,
        )

        try:
            with ThreadPoolExecutor(max_workers=WORKERS) as executor:
                for batch in batch_iter:
                    if stop_event.is_set():
                        with stats_lock:
                            write_retry(batch)
                        continue

                    while len(in_flight) >= max_in_flight:
                        done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                        for fut in done:
                            fut.result()

                    in_flight.add(executor.submit(worker, batch))

                while in_flight:
                    done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                    for fut in done:
                        fut.result()

            for skipped in skipped_items:
                dead_fh.write(json.dumps({
                    "failed_at": int(time.time()),
                    "reason": skipped["reason"],
                    "payload": skipped["payload"],
                    "raw": skipped["raw"],
                }, ensure_ascii=False) + "\n")
                stats["processed"] += 1
                stats["dead"] += 1
            dead_fh.flush()
        finally:
            retry_fh.close()
            dead_fh.close()

        # Remplacement atomique de .processing uniquement (jamais de suppression de .jsonl)
        if os.path.isfile(retry_tmp_file) and os.path.getsize(retry_tmp_file) > 0:
            os.replace(retry_tmp_file, proc_file)
        else:
            for tmp_path in (retry_tmp_file, proc_file):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        if stats["auth"]:
            summary = f"Erreur d'authentification Nogon : {stats['remaining']} article(s) conservés en file."
        elif stop_event.is_set():
            summary = f"Interrompu : {stats['sent']} indexés, {stats['remaining']} conservés en file."
        else:
            summary = (
                f"Terminé : {stats['sent']} indexés, {stats['conflict']} déjà présents, "
                f"{stats['failed']} à retenter, {stats['dead']} archivés en dead-letter."
            )

        pct_final = round(min(100.0, (stats["processed"] / total) * 100), 1) if total > 0 else 100.0
        write_status({
            "running": False, "processed": stats["processed"], "total": total, "pct": pct_final,
            "sent": stats["sent"], "conflict": stats["conflict"],
            "failed": stats["failed"], "dead": stats["dead"],
            "message": summary,
        }, status_file)
        print(f"\n[+] {summary}")
        return True

    finally:
        fcntl.flock(consume_lock_fd, fcntl.LOCK_UN)
        consume_lock_fd.close()


def main():
    parser = argparse.ArgumentParser(description="Dépilage streaming de la file Nogon")
    parser.add_argument("--user", default=None, help="Nom d'utilisateur FreshRSS cible")
    args, _ = parser.parse_known_args()

    users = discover_users(args.user)
    if not users:
        print("[+] Aucune file d'attente trouvée.")
        write_status({"running": False, "processed": 0, "total": 0, "pct": 100.0, "message": "File d'attente vide"}, status_file_for(args.user))
        return

    all_ok = True
    # Les variables d'environnement ne sont acceptées que si un seul compte est
    # concerné. Avec plusieurs files, chaque compte utilise sa configuration.
    allow_env = len(users) == 1
    for username in users:
        if stop_event.is_set():
            break
        if not drain_user(username, allow_env=allow_env):
            all_ok = False

    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
