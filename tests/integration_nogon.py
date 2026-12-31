#!/usr/bin/env python3
"""Test opt-in du contrat /api/batch sur une instance de staging.

Aucun appel réseau n'est effectué sans --execute. Ne pas utiliser ce script
contre une instance de production sans autorisation.
"""

import argparse
import json
import os
import sys
import uuid
import urllib.error
import urllib.request


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Autoriser l’appel réseau")
    parser.add_argument("--url", default=os.getenv("NOGON_TEST_URL", ""))
    parser.add_argument("--token", default=os.getenv("NOGON_TEST_TOKEN", ""))
    parser.add_argument("--origin", default=os.getenv("NOGON_TEST_ORIGIN", ""))
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args()

    if not args.execute:
        print("Test non exécuté. Utiliser --execute avec NOGON_TEST_URL et NOGON_TEST_TOKEN sur un staging.")
        return 0
    if not args.url or not args.token:
        print("NOGON_TEST_URL et NOGON_TEST_TOKEN sont obligatoires avec --execute.", file=sys.stderr)
        return 2

    base = args.url.rstrip("/")
    batch_url = base[:-8] + "/api/batch" if base.endswith("/api/add") else base + "/api/batch"
    article_url = "https://example.com/nogon-integration-" + uuid.uuid4().hex
    payload = {
        "ops": [{
            "op": "add",
            "url": article_url,
            "title": "Test d’intégration Nogon",
            "text": "Article temporaire de validation du contrat API.",
            "label": "integration-test",
            "metadata": {"source": "xExtension-Nogon-tests"},
        }]
    }
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Accept": "application/json",
        "Authorization": "Bearer " + args.token,
    }
    if args.origin:
        headers["Origin"] = args.origin
    request = urllib.request.Request(
        batch_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=args.timeout) as response:
            status = response.getcode()
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        print(f"Échec HTTP {exc.code} sur {batch_url}", file=sys.stderr)
        exc.close()
        return 1
    except Exception as exc:
        print(f"Erreur réseau : {exc}", file=sys.stderr)
        return 1

    if not 200 <= status < 300:
        print(f"Statut inattendu : {status}", file=sys.stderr)
        return 1
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print("Réponse de lot non JSON ; le contrat n’est pas validé.", file=sys.stderr)
        return 1

    results = None
    if isinstance(data, dict):
        for key in ("results", "ops", "items"):
            if isinstance(data.get(key), list):
                results = data[key]
                break
    elif isinstance(data, list):
        results = data
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        print("Réponse de lot ambiguë ; le contrat n’est pas validé.", file=sys.stderr)
        return 1
    result = results[0]
    raw_code = result.get("status") or result.get("code") or (200 if result.get("ok") is True else 500)
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        print(f"Résultat de lot invalide : {result}", file=sys.stderr)
        return 1
    if not 200 <= code < 300 or result.get("error"):
        print(f"Résultat de lot refusé : {result}", file=sys.stderr)
        return 1

    print(f"Contrat /api/batch validé (HTTP {status}, article {article_url}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
