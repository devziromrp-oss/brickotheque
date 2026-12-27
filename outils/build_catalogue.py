#!/usr/bin/env python3
"""Génère le catalogue embarqué de Brickothèque.

Sources :
  - Rebrickable, exports CSV publics (sets, thèmes, inventaires, figurines).
    Licence : usage libre, y compris commercial, avec mention de la source (voir docs/01).
  - Brickset API v3 (facultatif, clé requise) : codes-barres EAN/UPC, prix de vente LEGO
    (US, UK, CA, DE), dates de sortie et de retrait.
  - L'échantillon assets/catalogue_sample.json sert de repli pour les prix des quelques sets
    qu'il contient, tant que Brickset n'est pas branché.

Sortie : app/assets/catalogue.sqlite.gz + app/assets/catalogue_version.txt
  et, avec --publish DOSSIER, DOSSIER/catalogue.sqlite.gz + DOSSIER/catalogue.json
  (catalogue téléchargé par l'app depuis le site, voir app/lib/services/catalogue_update.dart).

Copie dans le dépôt du site : brickotheque/outils/build_catalogue.py, lancée chaque mois par
.github/workflows/catalogue.yml. Garder les deux fichiers identiques.

Usage :
  python -I catalogue/build_catalogue.py                      # Rebrickable seul
  python -I catalogue/build_catalogue.py --brickset-key XXXX  # + enrichissement Brickset
  python -I catalogue/build_catalogue.py --offline            # réutilise les téléchargements
  python -I catalogue/build_catalogue.py --publish ../brickotheque/catalogue  # + fichiers du site
La clé Brickset peut aussi venir de la variable d'environnement BRICKSET_KEY.
"""
from __future__ import annotations

import argparse
import hashlib
import csv
import datetime as dt
import gzip
import io
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Chemins par défaut (projet AppLEgo) ; --work, --assets et --sample les changent (GitHub Actions).
DL = ROOT / "catalogue" / "telechargements"
OUT_DB = ROOT / "catalogue" / "catalogue.sqlite"
ASSETS: Path | None = ROOT / "app" / "assets"
SAMPLE = ROOT / "app" / "assets" / "catalogue_sample.json"
# Schéma de la table `sets` attendu par l'app : à augmenter si les colonnes changent.
SCHEMA = 1

REBRICKABLE = "https://cdn.rebrickable.com/media/downloads/"
FILES = ["sets.csv.gz", "themes.csv.gz", "inventories.csv.gz", "inventory_minifigs.csv.gz"]
USER_AGENT = "Brickotheque-catalogue/0.1 (+https://brickotheque.fr)"


def log(msg: str) -> None:
    sys.stdout.reconfigure(errors="replace")
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def download(name: str, offline: bool) -> Path:
    DL.mkdir(parents=True, exist_ok=True)
    target = DL / name
    if offline and target.exists():
        return target
    req = urllib.request.Request(REBRICKABLE + name, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r, open(target, "wb") as f:
        shutil.copyfileobj(r, f)
    log(f"téléchargé {name} ({target.stat().st_size // 1024} Ko)")
    return target


def read_csv(path: Path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def root_theme(themes: dict[int, tuple[str, int | None]], theme_id: int) -> tuple[str, str]:
    """Retourne (thème racine, sous-thème) : 'Star Wars', 'Ultimate Collector Series'."""
    name, parent = themes[theme_id]
    chain = [name]
    seen = {theme_id}
    while parent is not None and parent in themes and parent not in seen:
        seen.add(parent)
        name, parent = themes[parent]
        chain.append(name)
    chain.reverse()
    return chain[0], " > ".join(chain[1:])


def build(offline: bool) -> sqlite3.Connection:
    for name in FILES:
        download(name, offline)

    themes: dict[int, tuple[str, int | None]] = {}
    for row in read_csv(DL / "themes.csv.gz"):
        themes[int(row["id"])] = (row["name"], int(row["parent_id"]) if row["parent_id"] else None)
    log(f"{len(themes)} thèmes")

    # Figurines par set : inventaire version 1 de chaque set.
    inv_by_set: dict[str, int] = {}
    for row in read_csv(DL / "inventories.csv.gz"):
        if row["version"] == "1":
            inv_by_set[row["set_num"]] = int(row["id"])
    inv_to_set = {v: k for k, v in inv_by_set.items()}
    minifigs: dict[str, int] = {}
    for row in read_csv(DL / "inventory_minifigs.csv.gz"):
        s = inv_to_set.get(int(row["inventory_id"]))
        if s:
            minifigs[s] = minifigs.get(s, 0) + int(row["quantity"])
    log(f"figurines comptées pour {len(minifigs)} sets")

    if OUT_DB.exists():
        OUT_DB.unlink()
    con = sqlite3.connect(OUT_DB)
    con.executescript(
        """
        CREATE TABLE sets (
          set_num TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          year INTEGER,
          theme TEXT,
          subtheme TEXT,
          pieces INTEGER,
          minifigs INTEGER,
          img_url TEXT,
          ean TEXT, upc TEXT,
          price_eur REAL, price_usd REAL, price_gbp REAL, price_cad REAL,
          launch_date TEXT, exit_date TEXT,
          retired INTEGER NOT NULL DEFAULT 0,
          value_eur REAL
        );
        CREATE INDEX idx_sets_ean ON sets(ean);
        CREATE INDEX idx_sets_upc ON sets(upc);
        CREATE INDEX idx_sets_name ON sets(name);
        CREATE INDEX idx_sets_year ON sets(year);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    n = 0
    for row in read_csv(DL / "sets.csv.gz"):
        theme, subtheme = root_theme(themes, int(row["theme_id"]))
        con.execute(
            "INSERT INTO sets (set_num, name, year, theme, subtheme, pieces, minifigs, img_url) VALUES (?,?,?,?,?,?,?,?)",
            (
                row["set_num"],
                row["name"],
                int(row["year"]) if row["year"] else None,
                theme,
                subtheme,
                int(row["num_parts"]) if row["num_parts"] else 0,
                minifigs.get(row["set_num"], 0),
                row["img_url"] or None,
            ),
        )
        n += 1
    con.commit()
    log(f"{n} sets insérés depuis Rebrickable")
    return con


def apply_sample_prices(con: sqlite3.Connection) -> None:
    """Repli : prix indicatifs de l'échantillon pour les sets qu'il contient, si Brickset n'a rien fourni."""
    if not SAMPLE.exists():
        return
    data = json.loads(SAMPLE.read_text(encoding="utf-8"))
    k = 0
    for s in data["sets"]:
        cur = con.execute(
            """UPDATE sets SET ean = COALESCE(ean, ?), price_eur = COALESCE(price_eur, ?), price_usd = COALESCE(price_usd, ?),
               price_gbp = COALESCE(price_gbp, ?), price_cad = COALESCE(price_cad, ?), retired = MAX(retired, ?)
               WHERE set_num = ?""",
            (s.get("ean"), s.get("price_eur"), s.get("price_usd"), s.get("price_gbp"), s.get("price_cad"), s.get("retired", 0), s["set_num"]),
        )
        k += cur.rowcount
    con.commit()
    log(f"prix de repli appliqués à {k} sets de l'échantillon")


def enrich_brickset(con: sqlite3.Connection, api_key: str) -> None:
    """Brickset API v3 : parcourt tout le catalogue par pages de 500 (100 appels/jour sans accord).

    Champs utilisés : number + numberVariant, barcode.EAN/UPC, LEGOCom.{US,UK,CA,DE}.retailPrice,
    launchDate, exitDate, minifigs, pieces. Le prix DE (euros) sert de prix EUR.
    """
    # Depuis décembre 2026, Brickset ne pagine plus au-delà de 2 500 résultats par requête
    # (« matches » annonce tout, mais la page 6 revient vide). On interroge donc par groupes d'années,
    # chacun sous ~2 000 sets d'après Rebrickable, et on signale tout groupe tronqué.
    counts = con.execute("SELECT year, COUNT(*) FROM sets WHERE year > 0 GROUP BY year ORDER BY year").fetchall()
    groups, cur, n = [], [], 0
    for year, c in counts:
        if cur and n + c > 2000:
            groups.append(cur)
            cur, n = [], 0
        cur.append(str(year))
        n += c
    if cur:
        groups.append(cur)
    total = 0
    for years in groups:
        total += _brickset_group(con, api_key, ",".join(years))
    log(f"Brickset : {total} sets traités ({len(groups)} groupes d'années)")


def _brickset_group(con: sqlite3.Connection, api_key: str, years: str) -> int:
    base = "https://brickset.com/api/v3.asmx/getSets"
    page = 1
    total = 0
    while True:
        params = {"year": years, "pageSize": 500, "pageNumber": page}
        qs = urllib.parse.urlencode({"apiKey": api_key, "userHash": "", "params": json.dumps(params)})
        req = urllib.request.Request(f"{base}?{qs}", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=120) as r:
            payload = json.load(r)
        if payload.get("status") != "success":
            raise SystemExit(f"Brickset : échec années {years[:9]}… page {page} : {payload.get('message')}")
        matches = payload.get("matches", 0)
        if page == 1 and matches > 2500:
            log(f"ATTENTION Brickset : {matches} sets pour {years[:9]}…, au-delà de 2 500 ils seront perdus")
        sets = payload.get("sets", [])
        if not sets:
            break
        for s in sets:
            set_num = f"{s['number']}-{s.get('numberVariant', 1)}"
            lego = s.get("LEGOCom", {})
            price = lambda zone: (lego.get(zone) or {}).get("retailPrice")  # noqa: E731
            barcode = s.get("barcode") or {}
            exit_date = s.get("exitDate")
            con.execute(
                """UPDATE sets SET ean = COALESCE(?, ean), upc = COALESCE(?, upc),
                   price_eur = COALESCE(?, price_eur), price_usd = COALESCE(?, price_usd),
                   price_gbp = COALESCE(?, price_gbp), price_cad = COALESCE(?, price_cad),
                   launch_date = COALESCE(?, launch_date), exit_date = COALESCE(?, exit_date),
                   minifigs = CASE WHEN minifigs = 0 AND ? IS NOT NULL THEN ? ELSE minifigs END,
                   retired = CASE WHEN ? IS NOT NULL AND ? < ? THEN 1 ELSE retired END
                   WHERE set_num = ?""",
                (
                    barcode.get("EAN"), barcode.get("UPC"),
                    price("DE"), price("US"), price("UK"), price("CA"),
                    s.get("launchDate"), exit_date,
                    s.get("minifigs"), s.get("minifigs"),
                    exit_date, exit_date, dt.date.today().isoformat(),
                    set_num,
                ),
            )
        total += len(sets)
        con.commit()
        log(f"Brickset {years[:4]}-{years[-4:]} page {page} : {len(sets)} sets ({total}/{matches})")
        if len(sets) < 500:
            break
        page += 1
        time.sleep(1)
    return total


def finalize(con: sqlite3.Connection, version: str, publish: Path | None) -> None:
    con.execute("INSERT OR REPLACE INTO meta VALUES ('catalogue_version', ?)", (version,))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('built_at', ?)", (dt.datetime.now(dt.UTC).isoformat(timespec='seconds'),))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('sources', 'Rebrickable (CSV), Brickset (API, si clé), échantillon')")
    con.commit()
    con.execute("VACUUM")
    con.close()
    gz_path = OUT_DB.with_suffix(".sqlite.gz")
    # mtime=0 : même contenu = même fichier, pour ne pas republier un catalogue identique.
    with open(OUT_DB, "rb") as src, open(gz_path, "wb") as raw, \
            gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=9, mtime=0) as dst:
        shutil.copyfileobj(src, dst)
    log(f"catalogue {version} : {OUT_DB.stat().st_size // 1024} Ko, compressé {gz_path.stat().st_size // 1024} Ko")
    if ASSETS is not None:
        ASSETS.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(gz_path, ASSETS / "catalogue.sqlite.gz")
        (ASSETS / "catalogue_version.txt").write_text(version, encoding="utf-8")
        log(f"-> {ASSETS / 'catalogue.sqlite.gz'}")
    if publish is not None:
        publish.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(gz_path, publish / "catalogue.sqlite.gz")
        data = gz_path.read_bytes()
        manifest = {
            "version": version,
            "schema": SCHEMA,
            "file": "catalogue.sqlite.gz",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            **STATS,
            **DATA_HASH,
        }
        (publish / "catalogue.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        log(f"-> {publish / 'catalogue.json'}")


STATS: dict[str, int] = {}
DATA_HASH: dict[str, str] = {}


def check_against_previous(publish: Path | None) -> None:
    """Refuse un catalogue nettement plus pauvre que celui déjà publié (panne d'une source, limite d'API...)."""
    if publish is None or not (publish / "catalogue.json").exists():
        return
    old = json.loads((publish / "catalogue.json").read_text(encoding="utf-8"))
    for key in ("sets", "ean", "price_eur"):
        before, now = old.get(key, 0), STATS[key]
        if before and now < before * 0.95:
            raise SystemExit(f"catalogue refusé : {key} = {now}, contre {before} dans le catalogue publié")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--brickset-key", help="clé API Brickset v3 (facultatif)")
    ap.add_argument("--offline", action="store_true", help="ne pas retélécharger les CSV déjà présents")
    ap.add_argument("--version", default=dt.date.today().strftime("%Y.%m.%d"), help="étiquette de version du catalogue")
    ap.add_argument("--work", type=Path, help="dossier de travail (téléchargements, catalogue.sqlite)")
    ap.add_argument("--assets", help="dossier des assets de l'app, ou « none » pour ne pas y écrire")
    ap.add_argument("--sample", type=Path, help="échantillon de prix de repli (catalogue_sample.json)")
    ap.add_argument("--publish", type=Path, help="dossier du site où écrire catalogue.sqlite.gz et catalogue.json")
    args = ap.parse_args()

    global DL, OUT_DB, ASSETS, SAMPLE
    if args.work:
        DL, OUT_DB = args.work / "telechargements", args.work / "catalogue.sqlite"
        args.work.mkdir(parents=True, exist_ok=True)
    if args.assets:
        ASSETS = None if args.assets.lower() == "none" else Path(args.assets)
    if args.sample:
        SAMPLE = args.sample

    con = build(args.offline)
    key = args.brickset_key or os.environ.get("BRICKSET_KEY", "").strip()
    if not key and (ROOT / "catalogue" / "brickset.key").exists():
        key = (ROOT / "catalogue" / "brickset.key").read_text(encoding="utf-8").strip()
    if key:
        enrich_brickset(con, key)
    else:
        log("pas de clé Brickset : codes-barres et prix limités à l'échantillon de repli")
        apply_sample_prices(con)
    stats = con.execute("SELECT COUNT(*), SUM(ean IS NOT NULL), SUM(price_eur IS NOT NULL) FROM sets").fetchone()
    log(f"sets : {stats[0]}, avec EAN : {stats[1]}, avec prix EUR : {stats[2]}")
    STATS.update(sets=stats[0], ean=stats[1] or 0, price_eur=stats[2] or 0)
    digest = hashlib.sha256()
    for row in con.execute("SELECT * FROM sets ORDER BY set_num"):
        digest.update(repr(row).encode("utf-8"))
    DATA_HASH["data"] = digest.hexdigest()  # empreinte des sets seuls (sans la date de génération)
    check_against_previous(args.publish)
    finalize(con, args.version, args.publish)
    return 0


if __name__ == "__main__":
    sys.exit(main())
