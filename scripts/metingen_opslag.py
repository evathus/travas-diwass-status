#!/usr/bin/env python3
"""Bewaart de metingen in de losse branch 'metingen'. Alleen standaardbibliotheek en git.

De branch bevat altijd precies één commit zonder voorganger. Elke run vervangt
die commit, zodat de repo niet groeit met 96 commits per dag.

Gebruik:
    metingen_opslag.py ophalen  --status site/status.json --toestand meldingen-status.json
    metingen_opslag.py bewaren  --status site/status.json --toestand meldingen-status.json
    metingen_opslag.py leeftijd --status site/status.json --min-minuten 10

ophalen   Haalt beide bestanden uit de branch. Bestaat de branch aantoonbaar niet,
          dan blijft site/status.json van main het startpunt. Bij elke andere fout
          stopt het script met een foutcode, zodat de historiek nooit door een
          lege of oude versie wordt overschreven.
bewaren   Controleert de bestanden en vervangt de branch. De push slaagt alleen als
          de branch sinds het ophalen niet is veranderd (force-with-lease).
leeftijd  Zet meten=ja of meten=nee in GITHUB_OUTPUT.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BRANCH = "metingen"
REF = f"refs/heads/{BRANCH}"
LEASE_BESTAND = "metingen-lease"
POGINGEN = 3


class OpslagFout(Exception):
    """Fout waarbij de run moet stoppen om de historiek te beschermen."""


def git(*args, invoer=None):
    return subprocess.run(["git", *args], input=invoer, capture_output=True, check=False)


def git_ok(*args, invoer=None):
    r = git(*args, invoer=invoer)
    if r.returncode != 0:
        raise OpslagFout(f"git {args[0]} mislukt: {r.stderr.decode(errors='replace').strip()[:400]}")
    return r.stdout


def lease_pad():
    return Path(git_ok("rev-parse", "--git-dir").decode().strip()) / LEASE_BESTAND


def controleer_status(ruw, bron):
    """Geeft de JSON terug, of stopt als het geen bruikbare status.json is."""
    try:
        data = json.loads(ruw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OpslagFout(f"{bron} bevat geen geldige JSON: {exc}") from exc
    if not isinstance(data, dict) or not data.get("portals") or not isinstance(data.get("history"), list):
        raise OpslagFout(f"{bron} mist portals of history")
    return data


def branch_sha(wacht=5):
    """SHA van de branch, of None als de server bevestigt dat hij niet bestaat."""
    fout = ""
    for poging in range(POGINGEN):
        r = git("ls-remote", "--exit-code", "origin", REF)
        if r.returncode == 0:
            return r.stdout.decode().split()[0]
        if r.returncode == 2:  # verbinding gelukt, ref bestaat niet
            return None
        fout = r.stderr.decode(errors="replace").strip()[:400]
        if poging < POGINGEN - 1:
            time.sleep(wacht)
    raise OpslagFout(f"Branch {BRANCH} niet te controleren: {fout}")


def ophalen(status, toestand, wacht=5):
    sha = branch_sha(wacht)
    if sha is None:
        controleer_status(status.read_bytes(), str(status))
        lease_pad().write_text("")
        print(f"Branch {BRANCH} bestaat nog niet: {status} van main is het startpunt.")
        return
    for poging in range(POGINGEN):
        r = git("fetch", "--no-tags", "--depth=1", "origin", sha)
        if r.returncode == 0:
            break
        if poging == POGINGEN - 1:
            raise OpslagFout(f"Branch {BRANCH} niet op te halen: {r.stderr.decode(errors='replace').strip()[:400]}")
        time.sleep(wacht)
    ruw = git_ok("show", f"{sha}:status.json")
    data = controleer_status(ruw, f"status.json in branch {BRANCH}")
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_bytes(ruw)
    r = git("show", f"{sha}:meldingen-status.json")
    if r.returncode == 0:
        toestand.parent.mkdir(parents=True, exist_ok=True)
        toestand.write_bytes(r.stdout)
    else:
        print("Geen meldingen-status.json in de branch: de detectie begint opnieuw.")
    lease_pad().write_text(sha)
    print(f"Opgehaald uit {BRANCH}: {len(data['history'])} meting(en), laatste {data.get('generated_at_iso')}.")


def bewaren(status, toestand, wacht=5):
    try:
        verwacht = lease_pad().read_text().strip()
    except FileNotFoundError as exc:
        raise OpslagFout("Eerst 'ophalen' draaien: de vorige stand van de branch is onbekend") from exc
    ruw = status.read_bytes()
    data = controleer_status(ruw, str(status))
    regels = [("status.json", ruw)]
    if toestand.exists():
        t = toestand.read_bytes()
        try:
            json.loads(t)
            regels.append(("meldingen-status.json", t))
        except (UnicodeDecodeError, json.JSONDecodeError):
            print("::warning::meldingen-status.json is ongeldig en wordt niet bewaard.")
    boom = b""
    for naam, inhoud in sorted(regels):
        blob = git_ok("hash-object", "-w", "--stdin", invoer=inhoud).decode().strip()
        boom += f"100644 blob {blob}\t{naam}\n".encode()
    tree = git_ok("mktree", invoer=boom).decode().strip()
    commit = git_ok("commit-tree", tree, "-m", f"Meting {data.get('generated_at_iso')}").decode().strip()
    fout = ""
    for poging in range(POGINGEN):
        r = git("push", f"--force-with-lease={REF}:{verwacht}", "origin", f"{commit}:{REF}")
        if r.returncode == 0:
            lease_pad().write_text(commit)
            print(f"Bewaard in {BRANCH}: {commit[:10]}")
            return
        fout = r.stderr.decode(errors="replace").strip()[:400]
        # Kwam de push toch aan terwijl het antwoord wegviel, dan is het werk gedaan.
        if poging < POGINGEN - 1:
            time.sleep(wacht)
            if branch_sha(wacht) == commit:
                lease_pad().write_text(commit)
                return
    raise OpslagFout(f"Pushen naar {BRANCH} mislukt: {fout}")


def moet_meten(data, min_minuten, nu=None):
    """False als de vorige meting jonger is dan min_minuten."""
    nu = nu or datetime.now(timezone.utc)
    try:
        vorige = datetime.fromisoformat(str(data.get("generated_at_iso")).replace("Z", "+00:00"))
        minuten = (nu - vorige).total_seconds() / 60
    except (TypeError, ValueError):
        return True
    return not 0 <= minuten < min_minuten


def leeftijd(status, min_minuten):
    data = controleer_status(status.read_bytes(), str(status))
    meten = moet_meten(data, min_minuten)
    print(f"Vorige meting: {data.get('generated_at_iso')}. Nu meten: {'ja' if meten else 'nee'}.")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"meten={'ja' if meten else 'nee'}\n")


def main(argv=None):
    p = argparse.ArgumentParser(description="Metingen bewaren in een losse branch")
    p.add_argument("actie", choices=["ophalen", "bewaren", "leeftijd"])
    p.add_argument("--status", type=Path, required=True)
    p.add_argument("--toestand", type=Path, default=Path("meldingen-status.json"))
    p.add_argument("--min-minuten", type=float, default=10)
    a = p.parse_args(argv)
    try:
        if a.actie == "ophalen":
            ophalen(a.status, a.toestand)
        elif a.actie == "bewaren":
            bewaren(a.status, a.toestand)
        else:
            leeftijd(a.status, a.min_minuten)
    except (OpslagFout, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
