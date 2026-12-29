#!/usr/bin/env python3
"""Bereikbaarheidsmeting van de officiele DIWASS-portalen voor /diwass-status/.

Lokaal concept, 21 december 2026. Alleen standaardbibliotheek.

Gebruik:
    python3 probe_diwass_status.py [pad/naar/status.json] [--embed pad/naar/index.html]

Zonder argumenten schrijft het script naar
../lokaal/nl/diwass-status/status.json (relatief aan deze map) en zet het
dezelfde JSON ook als reservekopie in ../lokaal/nl/diwass-status/index.html
(tussen de markers ds-fallback), zodat de pagina ook via file:// werkt.
Met --embed kiest u zelf welk HTML-bestand de reservekopie krijgt.

Het script leest eerst de bestaande status.json en houdt per portaal een
rolling "history" bij: maximaal 96 metingen (24 uur bij een meting per
15 minuten), elk {"t": ISO UTC, "status": "up"|"degraded"|"down", "ms": int|null}.
De algemene lijst "history" (een snapshot per meting) blijft ook bestaan.
Er wordt nooit historie verzonnen: een lege of ontbrekende status.json
begint met lege lijsten.
"""

import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

MONITORING_STARTED_AT = "2026-12-21"
CHECK_INTERVAL_MINUTES = 15
MAX_HISTORY = 96
TIMEOUT_S = 12.0
SLOW_MS = 2500
MAX_BODY_BYTES = 1_000_000
USER_AGENT = "Mozilla/5.0 (compatible; StatusProbe/1.0)"

PORTALS = [
    {"id": "eu-diwass", "name": "EU DIWASS (ENV-TRACES)", "country": "EU",
     "country_name": "Europese Unie", "category": "Europees portaal",
     "url": "https://webgate.ec.europa.eu/env-traces/"},
    {"id": "eu-login", "name": "EU Login (ECAS)", "country": "EU",
     "country_name": "Europese Unie", "category": "Authenticatie",
     "url": "https://ecas.ec.europa.eu/cas/login"},
    {"id": "nl-ilt", "name": "ILT (EVOA en DIWASS)", "country": "NL",
     "country_name": "Nederland", "category": "Nationaal portaal",
     "url": "https://www.ilent.nl/onderwerpen/afval/afvaltransport-evoa/regels-afvaltransport/herziene-evoa/diwass-voor-internationaal-afvaltransport"},
    {"id": "be-ovam", "name": "OVAM EVOA-loket", "country": "BE",
     "country_name": "België (Vlaanderen)", "category": "Nationaal portaal",
     "url": "https://evoa.ovam.be/"},
    {"id": "de-eregd", "name": "GADSYS / eREG-D", "country": "DE",
     "country_name": "Duitsland", "category": "Nationaal portaal",
     "url": "https://eaev.gadsys.de/intelliform/forms/GADSYS/IKA/eREG-D/index"},
    {"id": "fr-gistrid", "name": "GISTRID", "country": "FR",
     "country_name": "Frankrijk", "category": "Nationaal portaal",
     "url": "https://gistrid.din.developpement-durable.gouv.fr/"},
    {"id": "pl-bdo", "name": "BDO-register", "country": "PL",
     "country_name": "Polen", "category": "Nationaal portaal",
     "url": "https://rejestr-bdo.mos.gov.pl/"},
]

# Portalen waarvan een storing DIWASS zelf onbruikbaar maakt.
CENTRAL_IDS = {"eu-diwass", "eu-login"}

LABELS_NL = {
    "operational": "Bereikbaar",
    "degraded": "Vertraagd",
    "restricted": "Afgeschermd",
    "outage": "Storing",
}

MONTHS_NL = ["januari", "februari", "maart", "april", "mei", "juni", "juli",
             "augustus", "september", "oktober", "november", "december"]

# Eenvoudige status per portaal in de rolling history (voor de blokjes op de pagina).
# "restricted" telt als "up": het portaal antwoordt, het weigert alleen onze controle.
SIMPLE = {"operational": "up", "restricted": "up", "degraded": "degraded", "outage": "down"}

FALLBACK_START = '<script type="application/json" id="ds-fallback">'
FALLBACK_END = "</script><!-- /ds-fallback -->"

AMS = ZoneInfo("Europe/Amsterdam")


def iso_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def fmt_cet(dt):
    local = dt.astimezone(AMS)
    return f"{local.day} {MONTHS_NL[local.month - 1]} {local.year}, {local:%H:%M} {local.tzname()}"


def clean_url(url):
    """Zonder querystring en fragment: inlogpagina's zetten daar sessie- en tokenwaarden in."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.port and not (parts.scheme == "https" and parts.port == 443) \
            and not (parts.scheme == "http" and parts.port == 80):
        host = f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path or "/", "", ""))


def classify(http_status, ms, error_kind):
    """Statusregels uit de opdracht. error_kind: None, 'timeout', 'dns', 'tls', 'net'."""
    if error_kind:
        return "outage"
    if ms is not None and ms > TIMEOUT_S * 1000:
        return "outage"
    if 200 <= http_status <= 399:
        return "operational" if ms <= SLOW_MS else "degraded"
    if http_status == 429:
        return "degraded"
    if http_status in (401, 403):
        return "restricted"
    if http_status >= 500:
        return "outage"
    # Overige 4xx (bijv. 404): de server antwoordt, maar niet met de verwachte pagina.
    return "degraded"


def note_for(status, http_status, ms, error_kind, error_text):
    if error_kind == "timeout":
        return f"Geen antwoord binnen {int(TIMEOUT_S)} seconden."
    if error_kind == "dns":
        return "De domeinnaam kon niet worden opgezocht (DNS-fout)."
    if error_kind == "tls":
        return "De beveiligde verbinding (TLS) kon niet worden opgezet."
    if error_kind == "net":
        return f"Geen verbinding mogelijk ({error_text})."
    if status == "operational":
        return f"Antwoord in {ms_nl(ms)} (HTTP {http_status})."
    if status == "restricted":
        return (f"Bereikbaar, maar het portaal weigert geautomatiseerde controle (HTTP {http_status}). "
                "Dat zegt niets over de werking voor ingelogde gebruikers.")
    if status == "outage":
        return f"De server meldt een fout (HTTP {http_status})."
    if http_status == 429:
        return "Bereikbaar, maar het portaal beperkt het aantal verzoeken (HTTP 429)."
    if 200 <= http_status <= 399:
        return f"Bereikbaar, maar traag: antwoord in {ms_nl(ms)} (HTTP {http_status})."
    return f"Onverwacht antwoord (HTTP {http_status}). Mogelijk is de pagina verplaatst."


def error_kind_of(exc):
    """Herleidt een netwerkfout tot timeout, dns, tls of net."""
    reason = getattr(exc, "reason", exc)
    if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
        return "timeout"
    if isinstance(reason, ssl.SSLError) or isinstance(exc, ssl.SSLError):
        return "tls"
    text = str(reason).lower()
    if "timed out" in text:
        return "timeout"
    if "name or service not known" in text or "getaddrinfo" in text or "nodename" in text \
            or "temporary failure in name resolution" in text or "no address associated" in text:
        return "dns"
    if "certificate" in text or "ssl" in text or "tls" in text:
        return "tls"
    return "net"


def probe(portal, ctx):
    req = urllib.request.Request(portal["url"], method="GET", headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "nl,en;q=0.8",
        "Cache-Control": "no-cache",
    })
    http_status = None
    final_url = portal["url"]
    error_kind = None
    error_text = ""
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=ctx) as resp:
            http_status = resp.status
            final_url = resp.geturl()
            resp.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        final_url = exc.geturl() or final_url
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, ConnectionError, OSError) as exc:
        error_kind = error_kind_of(exc)
        error_text = type(getattr(exc, "reason", exc)).__name__
    ms = int(round((time.perf_counter() - start) * 1000))
    if error_kind is None and ms > TIMEOUT_S * 1000:
        error_kind = "timeout"
    status = classify(http_status or 0, ms, error_kind)
    return {
        **portal,
        "final_url": clean_url(final_url),
        "status": status,
        "status_label_nl": LABELS_NL[status],
        "http_status": http_status,
        "response_time_ms": None if error_kind else ms,
        "checked_at_iso": iso_utc(datetime.now(timezone.utc)),
        "note_nl": note_for(status, http_status, ms, error_kind, error_text),
    }


def overall_of(results):
    statuses = {r["id"]: r["status"] for r in results}
    if any(statuses[i] == "outage" for i in CENTRAL_IDS if i in statuses):
        return "outage"
    if any(s in ("outage", "degraded") for s in statuses.values()):
        return "degraded"
    return "operational"


def ms_nl(ms):
    """5005 -> '5.005 ms', met een harde spatie zodat 'ms' niet los op een regel komt."""
    return f"{ms:,}".replace(",", ".") + "\u00a0ms"


def join_nl(names):
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " en " + names[-1]


def summary_of(results):
    n = len(results)
    by = {k: [r["name"] for r in results if r["status"] == k] for k in LABELS_NL}
    reachable = len(by["operational"]) + len(by["restricted"]) + len(by["degraded"])
    parts = []
    if reachable == n:
        parts.append(f"Alle {n} gemeten portalen zijn bereikbaar.")
    else:
        parts.append(f"{reachable} van de {n} gemeten portalen zijn bereikbaar.")
    if by["outage"]:
        parts.append(f"Storing gemeten bij {join_nl(by['outage'])}.")
    if by["degraded"]:
        slow = [f"{r['name']} ({ms_nl(r['response_time_ms'])})" if r["http_status"] and 200 <= r["http_status"] <= 399
                else f"{r['name']} (HTTP {r['http_status']})" for r in results if r["status"] == "degraded"]
        parts.append(f"Vertraagd: {join_nl(slow)}.")
    if by["restricted"]:
        k = len(by["restricted"])
        wie = "portaal schermt" if k == 1 else "portalen schermen"
        parts.append(f"{k} {wie} geautomatiseerde controle af: {join_nl(by['restricted'])}.")
    return " ".join(parts)


def load_previous(path):
    """Bestaande status.json, of een lege dict als die er (nog) niet is."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def previous_portal_history(prev, pid):
    """Rolling history van een portaal uit de vorige status.json.

    Bestaat die nog niet (status.json van voor deze versie), dan wordt hij
    eenmalig afgeleid uit de echte snapshots in de algemene "history".
    """
    for p in prev.get("portals") or []:
        if isinstance(p, dict) and p.get("id") == pid and isinstance(p.get("history"), list):
            return [h for h in p["history"] if isinstance(h, dict) and h.get("t")]
    out = []
    for snap in prev.get("history") or []:
        r = (snap.get("results") or {}).get(pid) if isinstance(snap, dict) else None
        if r and snap.get("checked_at_iso") and r.get("status") in SIMPLE:
            ms = r.get("response_time_ms")
            out.append({"t": snap["checked_at_iso"], "status": SIMPLE[r["status"]],
                        "ms": ms if isinstance(ms, int) and r["status"] != "outage" else None})
    return out


def json_for_html(data):
    """JSON die veilig binnen een <script>-blok staat."""
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            .replace("</", "<\\/").replace("<!--", "<\\u0021--"))


def embed_fallback(html_path, data):
    """Zet de JSON als reservekopie in de pagina, tussen de ds-fallback-markers."""
    try:
        src = html_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"Reservekopie overgeslagen: {html_path} bestaat niet")
        return False
    pat = re.compile(re.escape(FALLBACK_START) + r".*?" + re.escape(FALLBACK_END), re.S)
    if not pat.search(src):
        print(f"Reservekopie overgeslagen: geen ds-fallback-markers in {html_path}")
        return False
    block = FALLBACK_START + json_for_html(data) + FALLBACK_END
    html_path.write_text(pat.sub(lambda _m: block, src, count=1), encoding="utf-8")
    print(f"Reservekopie bijgewerkt in: {html_path}")
    return True


def parse_args(argv):
    here = Path(__file__).resolve().parent.parent / "lokaal" / "nl" / "diwass-status"
    args = list(argv)
    embed = None
    if "--embed" in args:
        i = args.index("--embed")
        embed = Path(args[i + 1])
        del args[i:i + 2]
    if args:
        return Path(args[0]), embed
    return here / "status.json", embed or here / "index.html"


def main():
    out, embed = parse_args(sys.argv[1:])
    out.parent.mkdir(parents=True, exist_ok=True)
    ctx = ssl.create_default_context()
    prev = load_previous(out)

    # Gelijktijdig meten houdt een run kort, ook als portalen niet antwoorden.
    # map() bewaart de volgorde van PORTALS, dus de uitvoer verandert niet.
    with ThreadPoolExecutor(max_workers=len(PORTALS)) as pool:
        results = list(pool.map(lambda portal: probe(portal, ctx), PORTALS))
    for r in results:
        print(f"{r['id']:<11} {r['status']:<12} HTTP {r['http_status']!s:<5} {r['response_time_ms']!s:>6} ms  {r['final_url']}", flush=True)

    now = datetime.now(timezone.utc)
    overall = overall_of(results)
    for r in results:
        entry = {"t": r["checked_at_iso"], "status": SIMPLE[r["status"]], "ms": r["response_time_ms"]}
        r["history"] = (previous_portal_history(prev, r["id"]) + [entry])[-MAX_HISTORY:]
    snapshot = {
        "checked_at_iso": iso_utc(now),
        "overall_status": overall,
        "results": {r["id"]: {"status": r["status"], "http_status": r["http_status"],
                              "response_time_ms": r["response_time_ms"]} for r in results},
    }
    prev_hist = prev.get("history") if isinstance(prev.get("history"), list) else []
    history = (prev_hist + [snapshot])[-MAX_HISTORY:]

    data = {
        "generated_at_iso": iso_utc(now),
        "generated_at_cet": fmt_cet(now),
        "monitoring_started_at": MONITORING_STARTED_AT,
        "check_interval_minutes": CHECK_INTERVAL_MINUTES,
        "overall_status": overall,
        "summary_nl": summary_of(results),
        "portals": results,
        "history": history,
    }
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out)
    print(f"\n{data['generated_at_cet']}: {overall}. {data['summary_nl']}")
    print(f"Geschreven: {out} ({len(history)} meting(en) in history, "
          f"{len(results[0]['history'])} per portaal)")
    if embed:
        embed_fallback(embed, data)


if __name__ == "__main__":
    main()
