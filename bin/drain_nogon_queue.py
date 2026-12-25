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
import shutil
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
NOGON_ORIGIN = os.getenv("NOGON_ORIGIN", "").strip()
BACKOFF_THRESHOLD = 3
BACKOFF_SECONDS = 15
PERMANENT_HTTP_ERRORS = {400, 404, 410, 422}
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
            os.chmod(target, 0o666)
        except OSError:
            pass
    except Exception:
        pass


def discover_users(cli_user=None):
    """Retourne la liste des utilisateurs à traiter (--user / NOGON_USER prioritaire, sinon découverte)."""
    target_user = (cli_user or os.getenv("NOGON_USER", "")).strip()
    if target_user:
        return [target_user]

    users = set()
    for path in glob.glob(os.path.join(DATA_DIR, "nogon-queue-*.jsonl*")):
        if path.endswith((".lock", ".consume.lock", ".tmp", ".retry")):
            continue
        basename = os.path.basename(path)
        m = re.match(r"^nogon-queue-(.+?)\.jsonl(?:\.(?:in|processing))?$", basename)
        if m:
            users.add(m.group(1))
    return sorted(users)


def count_lines_streaming(files):
    """Compte le nombre total de lignes non vides sans charger le fichier en RAM."""
    total = 0
    for qf in files:
        if not os.path.isfile(qf):
            continue
        try:
            with open(qf, "rb") as f:
                for line in f:
                    if line.strip():
                        total += 1
        except OSError:
            pass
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


def resolve_nogon_credentials(username):
    env_url = os.getenv("NOGON_URL", "").strip()
    env_token = os.getenv("NOGON_TOKEN", "").strip()
    env_verify_ssl = os.getenv("NOGON_VERIFY_SSL", "").strip().lower()
    verify_override = None
    if env_verify_ssl in ("0", "false", "no"):
        verify_override = False
    elif env_verify_ssl in ("1", "true", "yes"):
        verify_override = True

    if env_url and env_token:
        return env_url, env_token, (True if verify_override is None else verify_override)

    php_code = """
    $user = $argv[1] ?? '_';
    $dataDir = $argv[2] ?? '/opt/freshrss/data';
    $paths = [
        $dataDir . '/users/' . $user . '/config.php',
        $dataDir . '/config.php'
    ];
    $res = ['api_url' => '', 'endpoint_path' => '/api/add', 'api_token' => '', 'verify_ssl' => true];
    foreach ($paths as $p) {
        if (file_exists($p)) {
            $c = @include $p;
            if (is_array($c)) {
                $ext = $c['extensions']['Nogon'] ?? $c['extensions']['xExtension-Nogon'] ?? [];
                if (!empty($ext['api_url'])) $res['api_url'] = $ext['api_url'];
                if (!empty($ext['endpoint_path'])) $res['endpoint_path'] = $ext['endpoint_path'];
                if (!empty($ext['api_token'])) $res['api_token'] = $ext['api_token'];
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
        verify_ssl = bool(data.get("verify_ssl", True)) if verify_override is None else verify_override
        return resolved_url, resolved_token, verify_ssl
    except Exception:
        return env_url, env_token, (True if verify_override is None else verify_override)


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
    """
    Renomme atomiquement la file active (.jsonl -> .in) sous verrou d'écriture court,
    puis l'ajoute à .processing. FreshRSS peut ainsi continuer à écrire dans .jsonl sans blocage.
    """
    if os.path.isfile(base_queue_file) and not os.path.isfile(in_file):
        wlock_fd = acquire_lock(write_lock_file, max_wait=15)
        try:
            if os.path.isfile(base_queue_file):
                os.replace(base_queue_file, in_file)
        finally:
            fcntl.flock(wlock_fd, fcntl.LOCK_UN)
            wlock_fd.close()

    if os.path.isfile(in_file):
        with open(in_file, "rb") as src, open(proc_file, "ab") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        try:
            os.unlink(in_file)
        except OSError:
            pass



def is_valid_http_url(url):
    try:
        u = urllib.parse.urlsplit(str(url).strip())
    except Exception:
        return False
    return u.scheme in ("http", "https") and bool(u.netloc) and "." in u.netloc

def url_digest(url):
    """Empreinte compacte (8 octets) pour dédoublonner en RAM sans garder les URLs."""
    return hashlib.blake2b(url.encode("utf-8", errors="ignore"), digest_size=8).digest()


def post_json(url, api_token, body_obj, timeout=60, verify_ssl=True):
    parsed_u = urllib.parse.urlsplit(url)
    origin = NOGON_ORIGIN or (f"{parsed_u.scheme}://{parsed_u.netloc}" if parsed_u.scheme and parsed_u.netloc else "")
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


def send_single_to_nogon(add_url, api_token, payload, verify_ssl=True):
    try:
        code, _ = post_json(add_url, api_token, payload, timeout=30, verify_ssl=verify_ssl)
        return ("sent", code) if 200 <= code < 300 else ("retry", code)
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return ("conflict", 409)
        if e.code in PERMANENT_HTTP_ERRORS:
            return ("dead", e.code)
        return ("retry", e.code)
    except Exception:
        return ("retry", 0)


def send_batch_to_nogon(batch_url, add_url, api_token, payloads, verify_ssl=True):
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
        code, raw = post_json(batch_url, api_token, {"ops": ops}, timeout=90, verify_ssl=verify_ssl)
        if 200 <= code < 300:
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {}

            results_list = None
            if isinstance(parsed, dict):
                for key in ("results", "ops", "items"):
                    if isinstance(parsed.get(key), list):
                        results_list = parsed[key]
                        break
            elif isinstance(parsed, list):
                results_list = parsed

            if results_list is not None and len(results_list) == len(payloads):
                outcomes = []
                for item_res, p in zip(results_list, payloads):
                    if not isinstance(item_res, dict):
                        outcomes.append(("sent", code, p))
                        continue
                    item_code = int(
                        item_res.get("status")
                        or item_res.get("code")
                        or (200 if item_res.get("ok", True) else 500)
                    )
                    err_msg = str(item_res.get("error") or "").lower()
                    if 200 <= item_code < 300 and not err_msg:
                        outcomes.append(("sent", item_code, p))
                    elif item_code == 409 or "exist" in err_msg or "duplicate" in err_msg or "conflict" in err_msg:
                        outcomes.append(("conflict", 409, p))
                    elif item_code in PERMANENT_HTTP_ERRORS:
                        outcomes.append(("dead", item_code, p))
                    else:
                        outcomes.append(("retry", item_code, p))
                return outcomes

            return [("sent", code, p) for p in payloads]

        return [("retry", code, p) for p in payloads]

    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 405, 413, 422):
            return [(out, c, p) for p in payloads for out, c in [send_single_to_nogon(add_url, api_token, p, verify_ssl=verify_ssl)]]
        return [("retry", e.code, p) for p in payloads]
    except Exception:
        return [("retry", 0, p) for p in payloads]


def iter_stream_batches(queue_files, max_items, max_bytes):
    """
    Générateur streaming : lit les fichiers JSONL ligne par ligne,
    filtre les médias, dédoublonne via un set d'empreintes blake2b (8 octets),
    et émet des lots bornés en nombre d'éléments et en octets.
    """
    seen_hashes = set()
    cur_chunk = []
    cur_bytes = 32
    skipped_dups = 0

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
                    continue

                payload = item.get("payload")
                if not isinstance(payload, dict):
                    continue
                url = payload.get("url")
                if not url or not is_valid_http_url(url):
                    skipped_dups += 1
                    continue
                if url.lower().split("?")[0].endswith(MEDIA_EXTS):
                    skipped_dups += 1
                    continue

                digest = url_digest(url)
                if digest in seen_hashes:
                    skipped_dups += 1
                    continue
                seen_hashes.add(digest)

                p_bytes = len(line.encode("utf-8", errors="ignore")) + 16
                if cur_chunk and (len(cur_chunk) >= max_items or cur_bytes + p_bytes > max_bytes):
                    yield cur_chunk
                    cur_chunk = []
                    cur_bytes = 32

                cur_chunk.append(payload)
                cur_bytes += p_bytes

    if cur_chunk:
        yield cur_chunk


def drain_user(username):
    status_file = status_file_for(username)
    add_url, api_token, verify_ssl = resolve_nogon_credentials(username)
    if not add_url or not api_token:
        err = f"Erreur critique ({username}) : URL ou Jeton Nogon introuvable dans la configuration FreshRSS."
        print(f"[-] {err}")
        write_status({"running": False, "processed": 0, "total": 0, "pct": 0.0, "message": err}, status_file)
        return False

    batch_url = build_batch_url(add_url)
    base_queue_file = os.path.join(DATA_DIR, f"nogon-queue-{username}.jsonl")
    write_lock_file = base_queue_file + ".lock"
    consume_lock_file = base_queue_file + ".consume.lock"
    in_file = base_queue_file + ".in"
    proc_file = base_queue_file + ".processing"
    retry_tmp_file = proc_file + ".tmp"
    dead_letter_file = os.path.join(DATA_DIR, f"nogon-dead-{username}.jsonl")

    mode_str = f"batch={batch_url} (lot={BATCH_SIZE})" if USE_BATCH else f"unitaire={add_url}"
    print(f"[*] Utilisateur={username} | Mode streaming | Cible : {mode_str} | workers={WORKERS}, delay={REQUEST_DELAY}s, verify_ssl={verify_ssl}")
    print(f"[*] Verrou consommateur : {consume_lock_file}")
    consume_lock_fd = acquire_lock(consume_lock_file, max_wait=60)

    try:
        rotate_incoming_to_processing(base_queue_file, write_lock_file, in_file, proc_file)

        if not os.path.isfile(proc_file):
            print(f"[+] Aucune file d'attente à traiter pour {username}.")
            write_status({"running": False, "processed": 0, "total": 0, "pct": 100.0, "message": "File d'attente vide"}, status_file)
            return True

        queue_files = [proc_file]
        total = count_lines_streaming(queue_files)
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
            "sent": 0, "conflict": 0, "failed": 0, "dead": 0,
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
                results = send_batch_to_nogon(batch_url, add_url, api_token, batch, verify_ssl=verify_ssl)
            else:
                results = [(out, c, p) for p in batch for out, c in [send_single_to_nogon(add_url, api_token, p, verify_ssl=verify_ssl)]]

            should_backoff = False

            with stats_lock:
                for outcome, code, payload in results:
                    stats["processed"] += 1
                    if outcome == "sent":
                        stats["sent"] += 1
                        stats["consecutive_errors"] = 0
                    elif outcome == "conflict":
                        stats["conflict"] += 1
                        stats["consecutive_errors"] = 0
                    elif outcome == "dead":
                        stats["dead"] += 1
                        stats["consecutive_errors"] = 0
                        dead_fh.write(
                            json.dumps({"failed_at": int(time.time()), "http_code": code, "payload": payload}, ensure_ascii=False) + "\n"
                        )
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
        batch_iter = iter_stream_batches(queue_files, BATCH_SIZE if USE_BATCH else 1, MAX_BATCH_BYTES)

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

        if stop_event.is_set():
            summary = f"Interrompu : {stats['sent']} indexés, {stats['remaining']} conservés en file."
        else:
            summary = (
                f"Terminé : {stats['sent']} indexés, {stats['conflict']} déjà présents, "
                f"{stats['failed']} à retenter, {stats['dead']} ignorés (404/410)."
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
    for username in users:
        if stop_event.is_set():
            break
        if not drain_user(username):
            all_ok = False

    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
