#!/usr/bin/env python3
"""
tomatorr 2.0 - Radarr-Bibliothek aufräumen: Vorschlagsliste zum Löschen erzeugen.

Filter (beliebig kombinierbar):
  --unwatched              Noch nie geschaut (benötigt Plex oder Jellyfin)
  --added-older DAYS       Seit mindestens DAYS Tagen in Radarr
  --imdb-below X           IMDb-Score unter X (z.B. 6.0)
  --tomato-below X         Rotten-Tomatoes-Score unter X (z.B. 50)

Standardmäßig müssen ALLE angegebenen Filter zutreffen (--any = mindestens einer).
Das Script löscht nur, wenn du --delete angibst und die Sicherheitsabfrage bestätigst.

Beispiele:
  python tomatorr.py --unwatched --added-older 365
  python tomatorr.py --imdb-below 5.5 --tomato-below 40 --any
  python tomatorr.py --unwatched --added-older 180 --imdb-below 6 --csv /boot/config/custom/kandidaten.csv
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "tomatorr.json"
CACHE_FILE = SCRIPT_DIR / "tomatorr_cache.json"
CACHE_TTL_DAYS = 30
TIMEOUT = 30

CONFIG_TEMPLATE = {
    "radarr_url": "http://localhost:7878",
    "radarr_api_key": "",
    "omdb_api_key": "",
    "plex_url": "",
    "plex_token": "",
    "jellyfin_url": "",
    "jellyfin_api_key": "",
    "discord_webhook": "",
    "keep_tags": [],
}

ENV_MAP = {
    "radarr_url": "RADARR_URL",
    "radarr_api_key": "RADARR_API_KEY",
    "omdb_api_key": "OMDB_API_KEY",
    "plex_url": "PLEX_URL",
    "plex_token": "PLEX_TOKEN",
    "jellyfin_url": "JELLYFIN_URL",
    "jellyfin_api_key": "JELLYFIN_API_KEY",
    "discord_webhook": "DISCORD_WEBHOOK",
}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------
# Konfiguration
# ------------------------------------------------------------------
def load_config():
    cfg = dict(CONFIG_TEMPLATE)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            sys.exit(f"❌ {CONFIG_FILE} nicht lesbar: {e}")
    for key, env in ENV_MAP.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg["radarr_url"] = cfg["radarr_url"].rstrip("/")
    return cfg


def init_config():
    if CONFIG_FILE.exists():
        sys.exit(f"{CONFIG_FILE} existiert bereits - nichts überschrieben.")
    CONFIG_FILE.write_text(json.dumps(CONFIG_TEMPLATE, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass
    print(f"✅ Vorlage erstellt: {CONFIG_FILE}\nBitte API-Keys eintragen.")


# ------------------------------------------------------------------
# Radarr
# ------------------------------------------------------------------
class Radarr:
    def __init__(self, url, key):
        self.base = f"{url}/api/v3"
        self.s = requests.Session()
        self.s.headers["X-Api-Key"] = key

    def movies(self):
        r = self.s.get(f"{self.base}/movie", timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def tags(self):
        r = self.s.get(f"{self.base}/tag", timeout=TIMEOUT)
        r.raise_for_status()
        return {t["id"]: t["label"].lower() for t in r.json()}

    def delete(self, movie_id, exclusion):
        r = self.s.delete(
            f"{self.base}/movie/{movie_id}",
            params={"deleteFiles": "true", "addImportExclusion": str(exclusion).lower()},
            timeout=TIMEOUT,
        )
        r.raise_for_status()


def parse_date(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    # Immer timezone-aware -> kein "offset-naive vs. offset-aware" mehr
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def radarr_rating(movie, source):
    v = (movie.get("ratings") or {}).get(source, {}).get("value")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# ------------------------------------------------------------------
# Rotten Tomatoes via OMDb (mit Cache, Gratis-Limit: 1000 Abfragen/Tag)
# ------------------------------------------------------------------
class OmdbTomato:
    def __init__(self, api_key):
        self.key = api_key
        self.limit_hit = False
        self.cache = {}
        if CACHE_FILE.exists():
            try:
                self.cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.cache = {}
        self.dirty = False

    def get(self, imdb_id):
        if not imdb_id:
            return None
        entry = self.cache.get(imdb_id)
        if entry and (time.time() - entry["ts"]) < CACHE_TTL_DAYS * 86400:
            return entry["tomato"]
        if not self.key or self.limit_hit:
            return entry["tomato"] if entry else None
        try:
            r = requests.get(
                "https://www.omdbapi.com/",
                params={"apikey": self.key, "i": imdb_id},
                timeout=TIMEOUT,
            )
            data = r.json()
        except Exception:
            return None
        if data.get("Response") == "False":
            if "limit" in str(data.get("Error", "")).lower():
                self.limit_hit = True
                log("⚠️  OMDb-Tageslimit erreicht - restliche Filme ohne Tomato-Score.")
            return None
        tomato = None
        for rt in data.get("Ratings", []):
            if rt.get("Source") == "Rotten Tomatoes":
                try:
                    tomato = int(rt["Value"].replace("%", ""))
                except ValueError:
                    pass
        self.cache[imdb_id] = {"tomato": tomato, "ts": time.time()}
        self.dirty = True
        return tomato

    def save(self):
        if self.dirty:
            try:
                CACHE_FILE.write_text(json.dumps(self.cache), encoding="utf-8")
            except OSError as e:
                log(f"⚠️  Cache nicht speicherbar: {e}")


# ------------------------------------------------------------------
# Watch-Status (Plex / Jellyfin)
# Ergebnis: dict  "tmdb:123" / "imdb:tt123" -> {"views": int, "last": datetime|None}
# ------------------------------------------------------------------
def _merge(result, keys, views, last):
    for k in keys:
        cur = result.get(k)
        if not cur:
            result[k] = {"views": views, "last": last}
        else:
            cur["views"] = max(cur["views"], views)
            if last and (not cur["last"] or last > cur["last"]):
                cur["last"] = last


def plex_watch_map(url, token):
    h = {"X-Plex-Token": token, "Accept": "application/json"}
    url = url.rstrip("/")
    r = requests.get(f"{url}/library/sections", headers=h, timeout=TIMEOUT)
    r.raise_for_status()
    result = {}
    for sec in r.json()["MediaContainer"].get("Directory", []):
        if sec.get("type") != "movie":
            continue
        r = requests.get(
            f"{url}/library/sections/{sec['key']}/all",
            headers=h,
            params={"includeGuids": 1},
            timeout=120,
        )
        r.raise_for_status()
        for it in r.json()["MediaContainer"].get("Metadata", []):
            guids = [g.get("id", "") for g in it.get("Guid", [])]
            if it.get("guid"):
                guids.append(it["guid"])  # altes Agent-Format
            keys = []
            for g in guids:
                if "tmdb://" in g:
                    keys.append("tmdb:" + g.split("tmdb://")[1].split("?")[0])
                elif "imdb://" in g:
                    keys.append("imdb:" + g.split("imdb://")[1].split("?")[0])
            last = it.get("lastViewedAt")
            last = datetime.fromtimestamp(int(last), tz=timezone.utc) if last else None
            _merge(result, keys, int(it.get("viewCount", 0)), last)
    return result


def jf_get(url, headers, **kw):
    r = requests.get(url, headers=headers, timeout=kw.pop("timeout", TIMEOUT), **kw)
    if r.status_code in (401, 403):
        raise RuntimeError(
            f"Jellyfin lehnt den API-Key ab (HTTP {r.status_code}). Prüfe: Key vollständig und ohne "
            "Leerzeichen in tomatorr.json, erstellt unter Dashboard → API-Schlüssel."
        )
    if not r.ok:
        raise RuntimeError(f"Jellyfin-Fehler HTTP {r.status_code} bei {url}: {r.text[:200]}")
    return r


def jellyfin_watch_map(url, api_key):
    # Nur Authorization: seit Jellyfin 10.11+ wird X-Emby-Token abgelehnt;
    # beide Header zusammen liefern ebenfalls 401.
    h = {"Authorization": f'MediaBrowser Token="{api_key}"'}
    url = url.rstrip("/")
    r = jf_get(f"{url}/Users", h)
    result = {}
    for user in r.json():  # alle Benutzer: "gesehen" = mindestens einer hat geschaut
        r = jf_get(
            f"{url}/Users/{user['Id']}/Items",
            h,
            params={
                "IncludeItemTypes": "Movie",
                "Recursive": "true",
                "Fields": "ProviderIds",
                "EnableUserData": "true",
            },
            timeout=120,
        )
        for it in r.json().get("Items", []):
            ids = {k.lower(): v for k, v in (it.get("ProviderIds") or {}).items()}
            keys = [f"{k}:{ids[k]}" for k in ("tmdb", "imdb") if ids.get(k)]
            ud = it.get("UserData") or {}
            views = int(ud.get("PlayCount", 0)) or (1 if ud.get("Played") else 0)
            _merge(result, keys, views, parse_date(ud.get("LastPlayedDate")))
    return result


def load_watch_map(cfg):
    merged = {}
    sources = []
    if cfg["plex_url"] and cfg["plex_token"]:
        log("📺 Lese Watch-Status aus Plex ...")
        for k, v in plex_watch_map(cfg["plex_url"], cfg["plex_token"]).items():
            _merge(merged, [k], v["views"], v["last"])
        sources.append("Plex")
    if cfg["jellyfin_url"] and cfg["jellyfin_api_key"]:
        log("📺 Lese Watch-Status aus Jellyfin ...")
        for k, v in jellyfin_watch_map(cfg["jellyfin_url"], cfg["jellyfin_api_key"]).items():
            _merge(merged, [k], v["views"], v["last"])
        sources.append("Jellyfin")
    return merged, sources


def lookup_watch(watch_map, movie):
    """None = Film im Mediaserver nicht gefunden (Status unbekannt)."""
    hits = []
    if movie.get("tmdbId"):
        hits.append(watch_map.get(f"tmdb:{movie['tmdbId']}"))
    if movie.get("imdbId"):
        hits.append(watch_map.get(f"imdb:{movie['imdbId']}"))
    hits = [h for h in hits if h]
    if not hits:
        return None
    last = max((h["last"] for h in hits if h["last"]), default=None)
    return {"views": max(h["views"] for h in hits), "last": last}


# ------------------------------------------------------------------
# Auswertung
# ------------------------------------------------------------------
def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def build_candidates(movies, args, cfg, watch_map, omdb, keep_tag_ids, now):
    candidates = []
    stats = {"total": len(movies), "checked": 0, "protected": 0, "no_file": 0, "watch_unknown": 0}
    need_tomato = args.tomato_below is not None

    for m in movies:
        if not m.get("hasFile") and not args.include_missing:
            stats["no_file"] += 1
            continue
        if keep_tag_ids and set(m.get("tags", [])) & keep_tag_ids:
            stats["protected"] += 1
            continue
        stats["checked"] += 1

        added = parse_date(m.get("added"))
        age_days = (now - added).days if added else None
        imdb = radarr_rating(m, "imdb")
        tomato = radarr_rating(m, "rottenTomatoes")
        if tomato is None and need_tomato:
            tomato = omdb.get(m.get("imdbId")) if omdb else None
        watch = lookup_watch(watch_map, m) if watch_map is not None else None
        if args.unwatched and watch is None:
            stats["watch_unknown"] += 1

        hits, active = [], 0
        if args.unwatched:
            active += 1
            if watch is not None and watch["views"] == 0:
                hits.append("nie geschaut")
        if args.added_older is not None:
            active += 1
            if age_days is not None and age_days >= args.added_older:
                hits.append(f"seit {age_days} Tagen in Radarr")
        if args.imdb_below is not None:
            active += 1
            if (imdb is not None and imdb < args.imdb_below) or (imdb is None and args.include_unrated):
                hits.append(f"IMDb {imdb if imdb is not None else '?'}")
        if args.tomato_below is not None:
            active += 1
            if (tomato is not None and tomato < args.tomato_below) or (tomato is None and args.include_unrated):
                hits.append(f"Tomato {int(tomato) if tomato is not None else '?'}%")

        matched = bool(hits) if args.any else (active > 0 and len(hits) == active)
        if matched:
            candidates.append({
                "id": m["id"],
                "title": m.get("title", "?"),
                "year": m.get("year"),
                "size": m.get("sizeOnDisk", 0) or 0,
                "added": added.date().isoformat() if added else "",
                "age_days": age_days if age_days is not None else -1,
                "imdb": imdb,
                "tomato": tomato,
                "views": None if watch is None else watch["views"],
                "last_watched": watch["last"].date().isoformat() if watch and watch["last"] else "",
                "reasons": ", ".join(hits),
                "path": m.get("path", ""),
            })
    return candidates, stats


SORTS = {
    "size": (lambda c: c["size"], True),
    "age": (lambda c: c["age_days"], True),
    "imdb": (lambda c: c["imdb"] if c["imdb"] is not None else 99, False),
    "tomato": (lambda c: c["tomato"] if c["tomato"] is not None else 999, False),
    "title": (lambda c: c["title"].lower(), False),
}


def fmt_opt(v, suffix=""):
    return "-" if v is None else f"{v:g}{suffix}"


def print_table(cands):
    if not cands:
        print("\nKeine Kandidaten gefunden. 🎉")
        return
    rows = []
    for c in cands:
        rows.append((
            f"{c['title']} ({c['year']})"[:46],
            human_size(c["size"]),
            c["added"],
            fmt_opt(c["imdb"]),
            fmt_opt(c["tomato"], "%"),
            "?" if c["views"] is None else str(c["views"]),
            c["reasons"],
        ))
    head = ("Film", "Größe", "Hinzugefügt", "IMDb", "Tomato", "Views", "Grund")
    widths = [max(len(str(r[i])) for r in rows + [head]) for i in range(len(head))]
    line = "  ".join(h.ljust(w) for h, w in zip(head, widths))
    print("\n" + line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(str(v).ljust(w) for v, w in zip(r, widths)))


def print_summary(cands, stats, watch_sources, args):
    total = sum(c["size"] for c in cands)
    print("\n" + "=" * 60)
    print(f"📚 Filme in Radarr: {stats['total']}  |  geprüft: {stats['checked']}"
          f"  |  ohne Datei: {stats['no_file']}  |  geschützt (Tag): {stats['protected']}")
    if watch_sources:
        print(f"📺 Watch-Status aus: {', '.join(watch_sources)}")
    if args.unwatched and stats["watch_unknown"]:
        print(f"⚠️  {stats['watch_unknown']} Filme im Mediaserver nicht gefunden (Status unbekannt, nicht vorgeschlagen)")
    print(f"🗑️  Löschkandidaten: {len(cands)}  ->  {human_size(total)} frei")
    print("=" * 60)


def export_csv(path, cands):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Titel", "Jahr", "Größe_Bytes", "Hinzugefügt", "Tage_in_Radarr", "IMDb", "Tomato",
                    "Views", "Zuletzt_geschaut", "Grund", "Pfad", "RadarrID"])
        for c in cands:
            w.writerow([c["title"], c["year"], c["size"], c["added"], c["age_days"], c["imdb"], c["tomato"],
                        c["views"], c["last_watched"], c["reasons"], c["path"], c["id"]])
    print(f"💾 CSV gespeichert: {path}")


def export_json(path, cands):
    Path(path).write_text(json.dumps(cands, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"💾 JSON gespeichert: {path}")


def send_discord(webhook, cands, stats, limit=25):
    total = sum(c["size"] for c in cands)
    lines = [f"**🗑️ Radarr-Aufräumvorschlag** - {len(cands)} Filme, {human_size(total)}"]
    for c in cands[:limit]:
        lines.append(f"• {c['title']} ({c['year']}) - {human_size(c['size'])} - {c['reasons']}")
    if len(cands) > limit:
        lines.append(f"... und {len(cands) - limit} weitere")
    msg = "\n".join(lines)
    try:
        requests.post(webhook, json={"content": msg[:1990]}, timeout=TIMEOUT).raise_for_status()
        print("📤 Discord-Nachricht gesendet.")
    except Exception as e:
        print(f"⚠️  Discord fehlgeschlagen: {e}")


def do_delete(radarr, cands, exclusion):
    total = sum(c["size"] for c in cands)
    print(f"\n⚠️  {len(cands)} Filme ({human_size(total)}) werden UNWIDERRUFLICH inkl. Dateien gelöscht.")
    if input("Zum Bestätigen LÖSCHEN eintippen: ").strip() != "LÖSCHEN":
        print("Abgebrochen. Nichts gelöscht.")
        return
    ok = 0
    for c in cands:
        try:
            radarr.delete(c["id"], exclusion)
            ok += 1
            print(f"   🗑️  {c['title']} ({c['year']})")
        except Exception as e:
            print(f"   ❌ {c['title']}: {e}")
    print(f"✅ {ok}/{len(cands)} gelöscht.")


# ------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="Radarr-Bibliothek: Vorschlagsliste zum Löschen erzeugen",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    g = p.add_argument_group("Filter")
    g.add_argument("--unwatched", action="store_true", help="noch nie geschaut (Plex/Jellyfin nötig)")
    g.add_argument("--added-older", type=int, metavar="TAGE", help="mindestens TAGE Tage in Radarr")
    g.add_argument("--imdb-below", type=float, metavar="X", help="IMDb-Score unter X")
    g.add_argument("--tomato-below", type=float, metavar="X", help="Rotten-Tomatoes-Score unter X (0-100)")
    g.add_argument("--any", action="store_true", help="mindestens EIN Filter reicht (Standard: alle)")
    g.add_argument("--include-unrated", action="store_true",
                   help="Filme ohne Score bei Score-Filtern ebenfalls vorschlagen")
    g.add_argument("--include-missing", action="store_true", help="auch Filme ohne Datei berücksichtigen")
    g.add_argument("--keep-tag", action="append", default=[], metavar="TAG",
                   help="Filme mit diesem Radarr-Tag nie vorschlagen (mehrfach möglich)")
    o = p.add_argument_group("Ausgabe")
    o.add_argument("--sort", choices=SORTS.keys(), default="size", help="Sortierung (Standard: size)")
    o.add_argument("--limit", type=int, help="nur die ersten N Kandidaten")
    o.add_argument("--csv", metavar="DATEI", help="Liste als CSV speichern")
    o.add_argument("--json", metavar="DATEI", help="Liste als JSON speichern")
    o.add_argument("--discord", nargs="?", const="CONFIG", metavar="WEBHOOK",
                   help="Zusammenfassung an Discord (ohne Wert: Webhook aus Config)")
    d = p.add_argument_group("Löschen")
    d.add_argument("--delete", action="store_true", help="Kandidaten nach Bestätigung inkl. Dateien löschen")
    d.add_argument("--exclusion", action="store_true",
                   help="beim Löschen auf Radarrs Import-Ausschlussliste setzen (kein Wieder-Hinzufügen)")
    p.add_argument("--init-config", action="store_true", help="tomatorr.json Vorlage anlegen")
    return p.parse_args()


def main():
    args = parse_args()
    if args.init_config:
        return init_config()

    if not any([args.unwatched, args.added_older is not None, args.imdb_below is not None,
                args.tomato_below is not None]):
        sys.exit("❌ Bitte mindestens einen Filter angeben (--help zeigt alle).")

    cfg = load_config()
    if not cfg["radarr_api_key"]:
        sys.exit(f"❌ Kein Radarr-API-Key. Trage ihn in {CONFIG_FILE} ein (python tomatorr.py --init-config) "
                 "oder setze RADARR_API_KEY.")

    watch_map, watch_sources = None, []
    if args.unwatched:
        try:
            watch_map, watch_sources = load_watch_map(cfg)
        except RuntimeError as e:
            sys.exit(f"❌ {e}")
        except requests.RequestException as e:
            sys.exit(f"❌ Mediaserver nicht erreichbar: {e}")
        if not watch_sources:
            sys.exit("❌ --unwatched braucht Plex (plex_url + plex_token) oder Jellyfin "
                     "(jellyfin_url + jellyfin_api_key) in der Config.")

    radarr = Radarr(cfg["radarr_url"], cfg["radarr_api_key"])
    log("📀 Lade Filme aus Radarr ...")
    try:
        movies = radarr.movies()
        tag_map = radarr.tags()
    except requests.RequestException as e:
        sys.exit(f"❌ Radarr nicht erreichbar: {e}")

    keep = {t.lower() for t in (cfg.get("keep_tags") or []) + args.keep_tag}
    keep_ids = {tid for tid, label in tag_map.items() if label in keep}

    omdb = None
    if args.tomato_below is not None:
        omdb = OmdbTomato(cfg["omdb_api_key"])
        if not cfg["omdb_api_key"]:
            log("ℹ️  Kein OMDb-Key: nutze nur Tomato-Scores, die Radarr selbst liefert.")

    now = datetime.now(timezone.utc)
    cands, stats = build_candidates(movies, args, cfg, watch_map, omdb, keep_ids, now)
    if omdb:
        omdb.save()

    key, rev = SORTS[args.sort]
    cands.sort(key=key, reverse=rev)
    if args.limit:
        cands = cands[:args.limit]

    print_table(cands)
    print_summary(cands, stats, watch_sources, args)

    if args.csv:
        export_csv(args.csv, cands)
    if args.json:
        export_json(args.json, cands)
    if args.discord:
        hook = cfg["discord_webhook"] if args.discord == "CONFIG" else args.discord
        if hook:
            send_discord(hook, cands, stats)
        else:
            print("⚠️  Kein Discord-Webhook konfiguriert.")
    if args.delete and cands:
        do_delete(radarr, cands, args.exclusion)


if __name__ == "__main__":
    main()
