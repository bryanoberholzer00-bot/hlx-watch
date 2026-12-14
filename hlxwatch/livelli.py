"""Tre livelli per gli avvisi: suona, riassunto del giorno, archivio. Niente si perde, cambia solo quando si legge.

Perché: tra novembre e il 14 dicembre 2026 su Telegram sono arrivate 63 righe di avviso, nessuna su HLX (testi di un evento di
Dota 2, librerie di altre aziende, file del motore). Il punteggio dice quanto una riga è insolita, non se riguarda HLX.

  - **suona**: riguarda HLX, Half-Life o un possibile annuncio, oppure è un progetto, un'app, un repository o un dominio di
    Valve mai visto. Messaggio subito, come prima;
  - **riassunto**: interessante ma senza legame con HLX (file del motore, hardware, build). Una volta al giorno, nel report
    del mattino;
  - **archivio**: si sa già di chi è, e non è di HLX. Nel report resta solo il conteggio, con il proprietario.

"Di chi è?" (owner) riconosce tre casi: una libreria di un'altra azienda (dal nome del file), un testo o una classe del gioco
in cui compare (Dota in Dota), una build di un gioco uscito. Vale solo per scendere da riassunto ad archivio: una voce che
suona non scende mai, e senza una risposta sicura si resta nel riassunto.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from typing import Any, Iterable

from hlxwatch import noise
from hlxwatch.models import Finding

log = logging.getLogger(__name__)

RINGS, DIGEST, ARCHIVE = "suona", "riassunto", "archivio"
STATE_LAST = "riassunto:ultimo_id"
MAX_LINES = 14
HALF_LIFE_KEYWORDS = {"hl_nomi_attaccati", "hl_universe", "half_life", "funzione_senza_gioco"}
HALF_LIFE_GAMES = {"hl1", "hl2", "hl2ep1", "hl2ep2", "alyx"}
NEW_THINGS = {"new_repo", "new_app", "domain"}           # cose nuove di Valve: rare, e un annuncio può cominciare da lì
# posti in cui Valve scrive il nome dei progetti (analyzers/codenames.py); quelli dell'hardware valgono meno di 100 punti
PROJECT_SCORE = 100
ROUTINE_POST = re.compile(r"\bupdate\b|\bpatch\b|hotfix|release notes|aggiornamento", re.I)

# librerie di altre aziende, dal nome del file (dump *_strings.txt) o della famiglia di classi
VENDOR = re.compile(
    r"^(ur_(win_proxy_)?(loader|adapter)|sycl\d|tbb|embree|openimagedenoise|oidn|lib(av|sw(scale|resample)|fbxsdk|freetype|"
    r"cef|crypto|ssl|opus|png|jpe?g|curl|webp)|qt\w*\d|qtadvanced|icu|nv(ngx|api|apex|rtx|toolsext)|sl\.|dlss|amd_|amdxc|ffx_|"
    r"dxcompiler|dxil|d3dcompiler|d3d12core|freetype|pango|cairo|glib|v8|chrome_|sdl\d|msvcp|vcruntime|ucrtbase|concrt|optix|"
    r"intel|igdext|ispc|zlib|crashpad|python\d|tinybvh|ctiny)", re.I)
OWN_DIR = {"cs2": re.compile(r"^game/(csgo|cs2)[^/]*/"), "dota2": re.compile(r"^game/dota[^/]*/"),
           "deadlock": re.compile(r"^game/citadel[^/]*/")}
TITLES = {"cs2": "CS2", "dota2": "Dota 2", "deadlock": "Deadlock"}
OWN_CLASS = {"cs2": re.compile(r"(?<![A-Za-z])(C_?CSGO|C_?CS|CCSGO|CCS)(?=[A-Z_])|(?<![a-z])(csgo|cs2)_", 0),
             "dota2": re.compile(r"(?<![A-Za-z])C_?DOTA|(?<![a-z])dota_|DarkCarnival", 0),
             "deadlock": re.compile(r"(?<![A-Za-z])C_?Citadel|(?<![a-z])citadel_", 0)}


def about_half_life(f: Finding) -> bool:
    kws = set(f.keywords or [])
    return noise.protected(f.keywords) or (f.game != "alyx" and bool(kws & HALF_LIFE_KEYWORDS))


def half_life_post(f: Finding) -> bool:
    """Un post ufficiale di Valve su un Half-Life che non sia una nota di aggiornamento (14/12/2026: «Raising The Bar»)."""
    return f.change_type == "news" and f.game in HALF_LIFE_GAMES and not ROUTINE_POST.search(f.text or "")


def owner(f: Finding) -> str | None:
    """Di chi è la voce, se si sa con certezza che non è di HLX; None se non si può dire."""
    name = (f.file_path or "").replace("\\", "/").rsplit("/", 1)[-1]
    family = (f.token or "").split(":", 1)[-1] if f.change_type == "class_family" else ""
    if VENDOR.match(name) or (family and VENDOR.match(family)):
        return "librerie di altre aziende"
    title = TITLES.get(f.game)
    if not title:
        return None
    if f.change_type == "build":
        return f"build di {title}"
    own_dir = bool(OWN_DIR[f.game].match(f.file_path or ""))
    if f.change_type == "localization":
        # un file di testi nuovo nella cartella del gioco è di quel gioco; una famiglia di nomi mai vista no, resta da
        # leggere: i nomi di un progetto nuovo possono comparire nei testi di un altro (Deadlock, 2024)
        return f"testi ed eventi di {title}" if own_dir and "loc_file_new" in (f.keywords or []) else None
    if OWN_CLASS[f.game].search(name) or OWN_CLASS[f.game].search(f.token or f.text or ""):
        return f"codice di {title}"
    return None


def classify(f: Finding) -> tuple[str, str]:
    """(livello, perché)."""
    if about_half_life(f):
        return RINGS, "riguarda HLX o Half-Life"
    if half_life_post(f):
        return RINGS, "post ufficiale su un Half-Life"
    if f.change_type in NEW_THINGS:
        return RINGS, "cosa nuova di Valve"
    if f.change_type == "codename" and int(f.score or 0) >= PROJECT_SCORE:
        return RINGS, "nome di progetto mai visto"
    if f.change_type == "orphan" and int(f.score or 0) >= PROJECT_SCORE:
        return RINGS, "entità che nessun gioco uscito usa"
    who = owner(f)
    return (ARCHIVE, who) if who else (DIGEST, "")


def enabled(cfg: Any) -> bool:
    return bool((cfg.get("livelli", {}) or {}).get("enabled", True))


def split(cfg: Any, alerts: Iterable[Finding]) -> tuple[list[Finding], list[Finding]]:
    """(da mandare subito, per dopo)."""
    alerts = list(alerts)
    if not enabled(cfg):
        return alerts, []
    now, later = [], []
    for f in alerts:
        level, why = classify(f)
        (now if level == RINGS else later).append(f)
        if level != RINGS:
            log.info("Non suona (%s%s): %s %s", level, f", {why}" if why else "", f.game, (f.token or f.text)[:80])
    return now, later


# ------------------------------------------------------------------ riassunto del giorno
def _rows(db: Any, after: int, min_score: int) -> list[Finding]:
    """Le voci arrivate dopo l'ultimo riassunto: quelle mai viste sopra soglia, le righe HLX tolte (non sono "mai viste") e
    i post ufficiali sugli Half-Life, qualunque punteggio abbiano."""
    from hlxwatch.revisione import _row_finding
    rows = db.conn.execute(
        "SELECT * FROM findings WHERE id > ? AND change_type NOT IN ('baseline', 'present', 'summary') "
        "AND ((is_new = 1 AND score >= ?) OR (change_type IN ('removed', 'file_removed') AND keywords LIKE '%hlx%' "
        "AND file_path NOT LIKE '%.stringsignore') OR change_type = 'news') ORDER BY score DESC, id", (after, min_score)).fetchall()
    out = []
    for r in rows:
        f = _row_finding(r)
        f.is_new, f.old_text, f.context = bool(r["is_new"]), r["old_text"], r["context"] or ""
        f.note = "mandata" if r["notified"] else ""
        out.append(f)
    # la riga HLX tolta e il nome che l'ha sostituita sono la stessa notizia: resta la seconda
    replaced = {(f.game, f.file_path) for f in out if f.change_type == "sostituita"}
    return [f for f in out if not ("removed" in f.change_type and (f.game, f.file_path) in replaced)]


def _line(items: list[Finding], cfg: Any) -> str:
    f = items[0]
    title = cfg.game_title(f.game)
    name = (f.file_path or "").rsplit("/", 1)[-1]
    if f.change_type == "sostituita":
        return f"• {title}: un nome HLX sostituito — {f.context}"
    if "rete_ai" in (f.keywords or []):                # trovata dall'AI: conta il sistema, la riga è la prova
        what = f.context.split(": ", 1)[-1].split(" — ")[0]
        more = f" e altre {len(items) - 1}" if len(items) > 1 else ""
        return f"• {title}: «{what}» ({name}), dalla riga «{' '.join(f.text.split())[:110]}»{more}"
    label = " ".join((f.text if f.change_type in ("localization", "structure", "class_family", "build", "news", "funzione")
                      else (f.token if (f.token or "").lower() not in ("", "hlx") else f.text) or "").split())[:90]
    verb = {"removed": "tolta", "file_removed": "file tolto"}.get(f.change_type, "")
    if len(items) > 1:
        return f"• {title}, {name}: {len(items)} righe {'tolte' if verb else 'nuove'}, per esempio «{label}»"
    return f"• {title}: {'tolta ' if verb else ''}«{label}»" + (f" ({name})" if name and name not in label else "")


def digest(cfg: Any, db: Any) -> tuple[str, int]:
    """(testo del riassunto, id dell'ultima voce letta). Non segna niente: lo fa `done` quando il messaggio è partito."""
    after = int(db.get_state(STATE_LAST) or 0)
    top = int(db.conn.execute("SELECT COALESCE(MAX(id), 0) FROM findings").fetchone()[0])
    if not after:                                  # prima volta: solo le voci delle ultime 24 ore
        from datetime import timedelta
        from hlxwatch.storage.db import iso, utcnow
        # la prima voce recente, non l'ultima vecchia: le voci recuperate dal passato hanno id alti e date vecchie
        first = db.conn.execute("SELECT MIN(id) FROM findings WHERE created_at >= ?",
                                (iso(utcnow() - timedelta(hours=24)),)).fetchone()[0]
        after = int(first) - 1 if first else top
    from hlxwatch.revisione import corrections
    active = {**noise.rules(db), **corrections(db)["silenzi"]}
    rings: list[Finding] = []
    groups: dict[tuple[str, str, str], list[Finding]] = {}
    archive: Counter[str] = Counter()
    for f in _rows(db, after, int(cfg.get("general.notify_min_score", 50))):
        if noise.muted(f, active):
            archive["tipi silenziati da te"] += 1
            continue
        level, who = classify(f)
        if level == RINGS and (f.note == "mandata" or f.is_new):
            rings.append(f)
        elif f.note == "mandata":
            continue                                   # già arrivata (seconda rete): non si ripete
        elif level == ARCHIVE:
            archive[who] += 1
        else:                                      # anche le righe HLX tolte: nessuna le aveva mai raccontate
            groups.setdefault((f.game, f.file_path, "tolta" if "removed" in f.change_type else "nuova"), []).append(f)
    lines = []
    if rings:
        lines.append(f"🔴 Su HLX, Half-Life o cose nuove di Valve ({len(rings)}):")
        lines += [_line([f], cfg) for f in rings[:MAX_LINES]]
        if len(rings) > MAX_LINES:
            lines.append(f"…e altre {len(rings) - MAX_LINES}")
    else:
        lines.append("🔴 Su HLX: niente di nuovo.")
    if groups:
        ordered = sorted(groups.values(), key=lambda g: (not noise.protected(g[0].keywords), -g[0].score, g[0].id or 0))
        lines += ["", f"🟡 Da leggere con calma ({sum(len(g) for g in groups.values())}):"]
        lines += [_line(g, cfg) for g in ordered[:MAX_LINES]]
        if len(ordered) > MAX_LINES:
            lines.append(f"…e altri {len(ordered) - MAX_LINES} gruppi, nella ricerca del sito")
    quiet = db.conn.execute(
        "SELECT game, file_path, COUNT(*) FROM findings WHERE id > ? AND change_type = 'added' AND keywords = '[\"watched_file\"]' "
        "AND score < ? GROUP BY game, file_path HAVING COUNT(*) >= 20 ORDER BY 3 DESC LIMIT 4",
        (after, int(cfg.get("general.notify_min_score", 50)))).fetchall()
    if quiet:                                      # aggiornamenti grossi del motore: si dice che ci sono, anche se nessuno li ha spiegati
        lines += ["", "🔧 Aggiornamento grosso del motore: " + ", ".join(
            f"{n} righe nuove in {path.rsplit('/', 1)[-1]} ({cfg.game_title(game)})" for game, path, n in quiet) + "."]
    if archive:
        lines += ["", "⚪ In archivio, si sa già di chi sono: " + ", ".join(f"{who} ({n})" for who, n in archive.most_common(8)) + "."]
    return "\n".join(lines), top


def done(db: Any, top: int) -> None:
    db.set_state(STATE_LAST, str(top))


def replay(cfg: Any, db: Any, since: str) -> dict[str, Any]:
    """Prova sull'archivio: che livello avrebbero oggi gli avvisi mandati da `since` in poi. Non scrive niente."""
    from hlxwatch.revisione import _row_finding
    out: dict[str, Any] = {RINGS: [], DIGEST: [], ARCHIVE: []}
    for r in db.conn.execute("SELECT * FROM findings WHERE notified = 1 AND created_at >= ? ORDER BY id", (since,)):
        f = _row_finding(r)
        level, why = classify(f)
        out[level].append({"giorno": str(r["created_at"])[:10], "gioco": f.game, "tipo": f.change_type,
                           "testo": " ".join((f.token or f.text or "").split())[:90], "perche": why})
    return out


def dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)
