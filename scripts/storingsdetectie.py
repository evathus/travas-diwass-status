#!/usr/bin/env python3
"""Leidt uit status.json af wanneer een portaal een storing heeft en weer herstelt.

Alleen standaardbibliotheek. De kern is de pure functie verwerk(): die krijgt de
nieuwe status.json en de vorige toestand, en geeft de nieuwe toestand en de nieuwe
events terug. Er staan geen persoonsgegevens in de toestand, de events of de logs.

Gebruik:
    storingsdetectie.py detecteer --status site/status.json --toestand meldingen-status.json
    storingsdetectie.py verstuur  --toestand meldingen-status.json

verstuur gebruikt MELDINGEN_URL en MELDINGEN_SECRET. Ontbreekt een van beide, dan
worden de events alleen gelogd (dry-run).

Regels
- Alleen 'outage' in status.json (op de pagina: storing) telt als down.
- Storing: 2 opeenvolgende down-metingen met maximaal 40 minuten ertussen.
- Herstel: 2 opeenvolgende metingen die niet down zijn.
- Eén storingsmelding en één herstelmelding per incident.
- 2 uur afkoeltijd per portaal na een herstel. Is het portaal daarna nog weg, dan
  volgt alsnog een melding.
- 5 of meer portalen tegelijk down is een meetprobleem aan onze kant: die meting
  geeft geen events en onderbreekt elke lopende telling.
"""

import argparse
import copy
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSIE = 1
BEVESTIG_METINGEN = 2
HERSTEL_METINGEN = 2
MAX_GAT = timedelta(minutes=40)
AFKOELTIJD = timedelta(hours=2)
MEETPROBLEEM_VANAF = 5
WACHTRIJ_MAX = timedelta(hours=3)
MAX_RONDES = 6           # aanroepen per run zolang het endpoint voortgang meldt
VERZOEK_TIMEOUT_S = 75   # langer dan de functielimiet van 60 s bij Netlify


def parse_t(tekst):
    return datetime.fromisoformat(tekst.replace("Z", "+00:00")).astimezone(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def lege_toestand():
    return {"versie": VERSIE, "laatst_verwerkt": None, "portalen": {}, "wachtrij": []}


def leeg_portaal():
    return {"down_reeks": 0, "eerste_down": None, "laatste_down": None,
            "op_reeks": 0, "eerste_op": None, "incident": None, "afkoelen_tot": None}


def nieuwe_metingen(status, laatst_verwerkt):
    """Snapshots uit status.json die nog niet zijn verwerkt, oud naar nieuw.

    Zonder eerdere toestand telt alleen de laatste meting: oude storingen uit de
    historiek mogen bij de eerste run geen meldingen geven.
    """
    metingen = []
    for snap in status.get("history") or []:
        try:
            t = parse_t(snap["checked_at_iso"])
            down = {pid: r["status"] == "outage" for pid, r in snap["results"].items()}
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        metingen.append((t, down))
    metingen.sort(key=lambda m: m[0])
    if laatst_verwerkt is None:
        return metingen[-1:]
    grens = parse_t(laatst_verwerkt)
    return [m for m in metingen if m[0] > grens]


def maak_event(soort, pid, incident, t, hersteld_op=None):
    return {"id": f"{soort}:{incident['id']}", "type": soort, "portaal": pid,
            "incident": incident["id"], "sinds": incident["sinds"],
            "hersteld_op": hersteld_op, "aangemaakt_op": iso(t)}


def verwerk_portaal(p, pid, t, is_down):
    """Verwerkt één meting van één portaal; past p aan en geeft een event of None."""
    if is_down:
        aansluitend = p["down_reeks"] > 0 and t - parse_t(p["laatste_down"]) <= MAX_GAT
        if aansluitend:
            p["down_reeks"] += 1
        else:
            p["down_reeks"], p["eerste_down"] = 1, iso(t)
        p["laatste_down"] = iso(t)
        p["op_reeks"], p["eerste_op"] = 0, None
        afgekoeld = p["afkoelen_tot"] is None or t >= parse_t(p["afkoelen_tot"])
        if p["incident"] is None and p["down_reeks"] >= BEVESTIG_METINGEN and afgekoeld:
            sinds = p["eerste_down"]
            p["incident"] = {"id": f"{pid}-{parse_t(sinds):%Y%m%dT%H%MZ}", "sinds": sinds}
            return maak_event("storing", pid, p["incident"], t)
        return None

    p["down_reeks"], p["eerste_down"], p["laatste_down"] = 0, None, None
    if p["incident"] is None:
        return None
    if p["op_reeks"] == 0:
        p["eerste_op"] = iso(t)
    p["op_reeks"] += 1
    if p["op_reeks"] < HERSTEL_METINGEN:
        return None
    event = maak_event("herstel", pid, p["incident"], t, hersteld_op=p["eerste_op"])
    p["incident"], p["op_reeks"], p["eerste_op"] = None, 0, None
    p["afkoelen_tot"] = iso(t + AFKOELTIJD)
    return event


def onderbreek(p):
    """Meetprobleem: lopende tellingen beginnen opnieuw, een open incident blijft open."""
    p["down_reeks"], p["eerste_down"], p["laatste_down"] = 0, None, None
    p["op_reeks"], p["eerste_op"] = 0, None


def verwerk(status, vorige):
    """Pure functie: (status.json, vorige toestand of None) -> (toestand, events)."""
    geldig = isinstance(vorige, dict) and vorige.get("versie") == VERSIE
    toestand = copy.deepcopy(vorige) if geldig else lege_toestand()
    events = []
    for t, down in nieuwe_metingen(status, toestand["laatst_verwerkt"]):
        toestand["laatst_verwerkt"] = iso(t)
        meetprobleem = sum(down.values()) >= MEETPROBLEEM_VANAF
        for pid, is_down in down.items():
            p = toestand["portalen"].setdefault(pid, leeg_portaal())
            if meetprobleem:
                onderbreek(p)
                continue
            event = verwerk_portaal(p, pid, t, is_down)
            if event:
                events.append(event)
    bekend = {e["id"] for e in toestand["wachtrij"]}
    toestand["wachtrij"] += [copy.deepcopy(e) for e in events if e["id"] not in bekend]
    return toestand, events


def verval(toestand, nu):
    """Haalt events die te lang wachten uit de wachtrij. Geeft (toestand, vervallen)."""
    toestand = copy.deepcopy(toestand)
    blijft, vervallen = [], []
    for e in toestand["wachtrij"]:
        (vervallen if nu - parse_t(e["aangemaakt_op"]) > WACHTRIJ_MAX else blijft).append(e)
    toestand["wachtrij"] = blijft
    return toestand, vervallen


# --- Verzenden -------------------------------------------------------------

def onderteken(secret, tijdstempel, body):
    """HMAC-SHA256 over 'v1:<tijdstempel>:<body>'. Zelfde formaat als beveiliging.mjs."""
    bericht = b"v1:" + str(tijdstempel).encode() + b":" + body
    return "v1=" + hmac.new(secret.encode(), bericht, hashlib.sha256).hexdigest()


class GeenRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def veilige_url(url):
    d = urllib.parse.urlsplit(url)
    return d.scheme == "https" or (d.scheme == "http" and d.hostname in ("127.0.0.1", "localhost"))


def post(url, secret, events, nu=None):
    """Eén ondertekende aanroep. Geeft (http-status of None, antwoord-dict)."""
    body = json.dumps({"events": events}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = int(nu if nu is not None else time.time())
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "travas-diwass-status/1.0",
        "X-Travas-Tijdstempel": str(ts),
        "X-Travas-Handtekening": onderteken(secret, ts, body),
    })
    opener = urllib.request.build_opener(GeenRedirect)
    try:
        with opener.open(req, timeout=VERZOEK_TIMEOUT_S) as resp:
            code, ruw = resp.status, resp.read(100_000)
    except urllib.error.HTTPError as exc:
        code, ruw = exc.code, exc.read(100_000)
    except (urllib.error.URLError, OSError) as exc:
        print(f"::warning::Endpoint niet bereikt ({type(exc).__name__})")
        return None, {}
    try:
        antwoord = json.loads(ruw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        antwoord = {}
    return code, antwoord if isinstance(antwoord, dict) else {}


def verstuur(toestand, url, secret, nu=None, verzend=post):
    """Verstuurt de wachtrij en geeft de nieuwe toestand terug.

    Alleen events die het endpoint bevestigt, verdwijnen uit de wachtrij.
    """
    nu = nu or datetime.now(timezone.utc)
    toestand, vervallen = verval(toestand, nu)
    for e in vervallen:
        print(f"::warning::Vervallen zonder aflevering: {e['id']}")
    if not toestand["wachtrij"]:
        print("Geen events om te versturen.")
        return toestand
    if not url or not secret:
        for e in toestand["wachtrij"]:
            print(f"Dry-run (MELDINGEN_URL of MELDINGEN_SECRET ontbreekt): {e['id']}")
        toestand["wachtrij"] = []
        return toestand
    if not veilige_url(url):
        print("::warning::MELDINGEN_URL is geen https-adres, er is niets verstuurd.")
        return toestand
    for _ in range(MAX_RONDES):
        code, antwoord = verzend(url, secret, toestand["wachtrij"])
        klaar = set(antwoord.get("verwerkt") or []) if code == 200 else set()
        toestand["wachtrij"] = [e for e in toestand["wachtrij"] if e["id"] not in klaar]
        # Geen aantallen loggen: de logs van een openbare repo zijn openbaar.
        print(f"Endpoint antwoordt HTTP {code}; {len(toestand['wachtrij'])} event(s) blijven in de wachtrij.")
        if not toestand["wachtrij"] or antwoord.get("voortgang") is not True:
            break
    return toestand


# --- Opdrachtregel ---------------------------------------------------------

def lees_toestand(pad):
    try:
        data = json.loads(pad.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("::warning::Toestand onleesbaar, de detectie begint opnieuw.")
        return None
    return data if isinstance(data, dict) else None


def schrijf_toestand(pad, toestand):
    tmp = pad.with_suffix(".tmp")
    tmp.write_text(json.dumps(toestand, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(pad)


def main(argv=None):
    p = argparse.ArgumentParser(description="Storingsdetectie DIWASS-status")
    p.add_argument("actie", choices=["detecteer", "verstuur"])
    p.add_argument("--status", type=Path, default=Path("site/status.json"))
    p.add_argument("--toestand", type=Path, default=Path("meldingen-status.json"))
    a = p.parse_args(argv)
    vorige = lees_toestand(a.toestand)
    if a.actie == "detecteer":
        status = json.loads(a.status.read_text(encoding="utf-8"))
        toestand, events = verwerk(status, vorige)
        for e in events:
            print(f"Nieuw event: {e['id']}")
        if not events:
            print("Geen nieuwe events.")
    else:
        toestand = verstuur(vorige or lege_toestand(), os.environ.get("MELDINGEN_URL", "").strip(),
                            os.environ.get("MELDINGEN_SECRET", "").strip())
    schrijf_toestand(a.toestand, toestand)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"wachtrij={len(toestand['wachtrij'])}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
