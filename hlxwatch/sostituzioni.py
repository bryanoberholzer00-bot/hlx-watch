"""Nomi HLX sostituiti o spariti: un avviso anche quando Valve toglie il nome, non solo quando lo aggiunge.

Il 3/12/2026, in Dota 2, alcune opzioni degli effetti riservate a HLX hanno cambiato espressione nello stesso punto del file:
  // MPropertySuppressExpr = "mod != hlx"   ->   "!gameinfofeature( 'GPUParticles' )"     bool m_bIsGPUParticleSystem;
Il nome del progetto lascia il posto a quello di una funzione. HLX Watch aveva registrato le righe tolte con 100 punti ma
senza avviso: una riga già vista non è "nuova", quindi la sparizione di un nome noto non avvisava mai.

Qui due controlli:
  - **sostituita** (a ogni commit): una riga HLX tolta e, nello stesso punto, una riga con la stessa chiave e un valore senza
    HLX. Vale per le espressioni degli schemi e per le coppie chiave-valore ("product" "HLX" del bug reporter). Se
    l'espressione sparisce ma il campo resta, l'opzione si è aperta a tutti i giochi;
  - **sparita** (a ogni giro): una traccia HLX che nessun gioco contiene più. Il primo giro impara senza avvisare.
Le coppie "espressione di prima -> funzione di adesso" di tutti i giochi restano nello stato `funzioni:prima`: dicono di
chi era una funzione prima che il nome del gioco sparisse (hlxwatch/funzioni.py).
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from pathlib import PurePosixPath
from typing import Any, Iterable

from hlxwatch.analyzers.diff_analyzer import parse_patch
from hlxwatch.models import Finding
from hlxwatch.opzioni import CLASS_RE, FIELD_RE, NAME_RE, SPIEGAZIONI, scope

log = logging.getLogger(__name__)

KEYWORD = "hlx_replaced"
STATE_BEFORE = "funzioni:prima"
STATE_GONE = "hlx_spariti:visti"
STATE_BACKFILL = "sostituzioni:recupero"
HLX = re.compile(r"hlx", re.I)
EXPR = re.compile(r'^\s*//\s*MPropertySuppressExpr\s*=\s*"(?P<v>.*)"\s*$')
KEY_VALUE = re.compile(r'^\s*(?P<k>"?[A-Za-z_][\w .]*?"?)\s*[=:]?\s+"(?P<v>[^"]+)"\s*(?://.*)?$')
FEATURE = re.compile(r"gameinfofeature\(\s*'([A-Za-z0-9_]+)'\s*\)")
OPEN_TO_ALL = "nessun limite: vale per tutti i giochi"
SMALL_FILE = 6000                # righe: oltre, il confronto riga per riga di un file senza patch costa troppo
RELEASED = {"csgo": "CS2", "dota": "Dota 2", "citadel": "Deadlock"}


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def hunks_of(old_text: str, new_text: str) -> list[list[tuple[str, str]]]:
    """I blocchi cambiati tra due versioni di un file, con le righe vicine (per i file senza patch)."""
    diff = "\n".join(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=8))
    return [[(d.op, d.text) for d in h] for h in parse_patch(diff)]


def _field_after(hunk: list[tuple[str, str]], i: int) -> tuple[str, bool] | None:
    """(campo, rimasto) della prima riga di campo dopo la posizione i; rimasto = il campo c'è ancora dopo il commit."""
    for op, text in hunk[i + 1:]:
        if FIELD_RE.match(text):
            name = FIELD_RE.match(text).group(1)
            return name, op != "-" or any(o == "+" and FIELD_RE.match(t) and FIELD_RE.match(t).group(1) == name
                                          for o, t in hunk)
    return None


def _name_before(hunk: list[tuple[str, str]], i: int) -> str:
    """Il nome dell'opzione nell'editor, dalle righe di commento appena sopra."""
    for _, text in reversed(hunk[:i]):
        m = NAME_RE.search(text)
        if m:
            return m.group(1)
        if not text.strip().startswith("//"):
            break
    return ""


def find(path: str, hunks: Iterable[list[tuple[str, str]]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(sostituzioni di righe HLX, {funzione: espressione di prima} per qualunque gioco) in un file cambiato."""
    hunks = [list(h) for h in hunks]
    if path.endswith(".stringsignore"):
        return [], {}
    added = {_clean(t) for h in hunks for op, t in h if op == "+"}
    out: list[dict[str, Any]] = []
    before: dict[str, str] = {}
    cls = PurePosixPath(path).stem
    for hunk in hunks:
        used: set[int] = set()
        for i, (op, text) in enumerate(hunk):
            c = CLASS_RE.match(text)
            if c and op != "-":
                cls = c.group(1)
            if op != "-":
                continue
            # il tratto cambiato in cui sta la riga: le righe tolte e aggiunte senza righe uguali in mezzo
            end = i
            while end + 1 < len(hunk) and hunk[end + 1][0] != " ":
                end += 1
            expr = EXPR.match(text)
            if expr:
                new_i = next((j for j in range(i + 1, end + 1) if j not in used and hunk[j][0] == "+"
                              and EXPR.match(hunk[j][1])), None)
                new = EXPR.match(hunk[new_i][1]).group("v") if new_i is not None else None
                if new_i is not None:
                    used.add(new_i)
                    for name in FEATURE.findall(new):
                        if re.search(r"\bmod\s*[!=]=", expr.group("v")):
                            before.setdefault(name, _clean(expr.group("v")))
                if not HLX.search(expr.group("v")) or (new is not None and HLX.search(new)):
                    continue
                fld = _field_after(hunk, new_i if new_i is not None else i)
                if new is None and (fld is None or not fld[1]):
                    continue                       # tolta tutta l'opzione, o campo non visibile: non è una sostituzione
                campo = fld[0] if fld else ""
                out.append({"file": path, "classe": cls, "campo": campo, "nome": _name_before(hunk, i),
                            "prima": _clean(expr.group("v")), "adesso": _clean(new) if new is not None else OPEN_TO_ALL,
                            "chiave": campo or cls, "opzione": True})
                continue
            kv = KEY_VALUE.match(text)
            if not kv or not HLX.search(kv.group("v")) or HLX.search(kv.group("k")) or _clean(text) in added:
                continue                           # la stessa riga è ancora nel file, solo spostata
            for j in range(i + 1, end + 1):
                m = KEY_VALUE.match(hunk[j][1]) if hunk[j][0] == "+" and j not in used else None
                if m and _clean(m.group("k")).lower() == _clean(kv.group("k")).lower() and not HLX.search(m.group("v")):
                    used.add(j)
                    out.append({"file": path, "classe": "", "campo": "", "nome": "", "prima": _clean(kv.group("v")),
                                "adesso": _clean(m.group("v")), "chiave": _clean(kv.group("k")).strip('"'), "opzione": False})
                    break
    return out, before


def explain(s: dict[str, Any]) -> str:
    """La riga in italiano sotto l'avviso: che cosa fa, di chi era, di chi è adesso."""
    if not s["opzione"]:
        return f"al posto di «{s['prima']}» nella voce {s['chiave']} adesso c'è «{s['adesso']}»"
    what = SPIEGAZIONI.get(s["campo"]) or s["nome"] or s["campo"] or "un'opzione degli effetti"
    names = FEATURE.findall(s["adesso"])
    now = ("la funzione " + ", ".join(f"«{n}»" for n in names)) if names else s["adesso"]
    return f"{what}. Prima: {scope(s['prima'])}. Adesso: {now}"


def to_finding(game: str, s: dict[str, Any], score: int) -> Finding:
    f = Finding(game=game, source="github", file_path=s["file"], change_type="sostituita", text=s["adesso"][:500],
                old_text=s["prima"][:500], score=score, keywords=[KEYWORD],
                token=f"sostituita:{s['chiave'].lower()}:{s['prima'].lower()}"[:200], context=explain(s))
    f.note = explain(s)
    return f


def remember_before(db: Any, before: dict[str, str]) -> None:
    if not before:
        return
    known = load_before(db)
    new = {**before, **known}                      # la prima espressione vista resta: è quella con i nomi dei giochi
    if new != known:
        db.set_state(STATE_BEFORE, json.dumps(new, ensure_ascii=False, sort_keys=True))


def load_before(db: Any) -> dict[str, str]:
    try:
        data = json.loads(db.get_state(STATE_BEFORE) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def check(db: Any, game: str, path: str, hunks: Iterable[list[tuple[str, str]]], score: int = 100) -> list[Finding]:
    """Per ogni file di un commit: le sostituzioni come voci, e le funzioni con l'espressione di prima nello stato."""
    found, before = find(path, hunks)
    remember_before(db, before)
    for s in found:
        log.warning("[%s] NOME HLX SOSTITUITO in %s: %s -> %s", game, path, s["prima"][:80], s["adesso"][:80])
    return [to_finding(game, s, score) for s in found]


# ------------------------------------------------------------------ recupero dei commit passati
def backfill(db: Any, client: Any, repos: dict[str, str], score: int = 100, max_files: int = 40) -> int:
    """Una volta sola: le sostituzioni nei commit già letti, con la data del commit e senza avvisi."""
    if db.get_state(STATE_BACKFILL):
        return 0
    rows = db.conn.execute(
        "SELECT f.game, f.file_path, b.ref, b.date, b.id AS build_id FROM findings f JOIN builds b ON b.id = f.build_id "
        "WHERE f.change_type = 'removed' AND b.source = 'github' AND length(b.ref) = 40 AND lower(f.text) LIKE '%hlx%' "
        "AND (f.file_path LIKE 'DumpSource2/schemas/%' OR f.file_path LIKE '%bugreporter/config.txt') "
        "GROUP BY f.game, f.file_path, b.ref ORDER BY b.date DESC LIMIT ?", (max_files,)).fetchall()
    from hlxwatch.storage.db import parse_iso
    n = 0
    for r in rows:
        repo = repos.get(r["game"])
        if not repo:
            continue
        history = client.get_json(f"/repos/{repo}/commits", {"sha": r["ref"], "path": r["file_path"], "per_page": 2}) or []
        if len(history) < 2 or history[0].get("sha") != r["ref"]:
            continue
        new = client.raw_file(repo, r["ref"], r["file_path"], 2_000_000)
        old = client.raw_file(repo, history[1]["sha"], r["file_path"], 2_000_000)
        if new is None or old is None:
            continue
        for f in check(db, r["game"], r["file_path"], hunks_of(old, new), score):
            db.add_finding(f, r["build_id"], created_at=parse_iso(r["date"]))
            n += 1
    db.set_state(STATE_BACKFILL, "fatto")
    log.info("Nomi HLX sostituiti nei commit passati: %d, su %d file riletti", n, len(rows))
    return n


# ------------------------------------------------------------------ tracce sparite da tutti i giochi
def watch_gone(cfg: Any, db: Any, notifiers: list, reg: dict[str, Any] | None = None) -> list[str]:
    """Avviso quando una traccia HLX non è più in nessun gioco. Ritorna i nomi segnalati."""
    from hlxwatch.notifiers import notify_text
    if reg is None:
        from hlxwatch.outcomes import outcome_register
        reg = outcome_register(cfg, db)
    gone = {t["key"]: t for t in reg.get("traces") or [] if t.get("status") == "sparita"}
    raw = db.get_state(STATE_GONE)
    if raw is None:                                # primo giro: si impara che cosa è già sparito
        db.set_state(STATE_GONE, json.dumps(sorted(gone), ensure_ascii=False))
        return []
    try:
        known = set(json.loads(raw))
    except ValueError:
        known = set()
    new = [t for k, t in gone.items() if k not in known]
    if new:
        lines = [f"• «{t['label'][:80]}» — visto dal {t['first']}, {t.get('detail') or 'tolto'}" for t in new[:8]]
        if len(new) > 8:
            lines.append(f"…e altri {len(new) - 8}")
        site = str(cfg.get("general.site_url", "https://bryanoberholzer00-bot.github.io/hlx-watch/")).rstrip("/")
        text = ("\n".join(lines) + "\nNessun gioco di Valve li contiene più. Di solito la tecnologia resta con un altro nome: "
                f"non vuol dire che HLX si è fermato.\n{site}/esiti.html")
        if notifiers and not notify_text(notifiers, "HLX Watch: un nome HLX è sparito da tutti i giochi", text):
            return []                              # non inviato: si riprova al giro dopo
    # un nome che torna nei file esce dall'elenco, così una nuova sparizione avvisa di nuovo
    if set(gone) != known:
        db.set_state(STATE_GONE, json.dumps(sorted(gone), ensure_ascii=False))
    return [t["label"] for t in new]


def summary(db: Any) -> list[dict[str, Any]]:
    """Le sostituzioni per la pagina dei sistemi, dalla più recente."""
    rows = db.conn.execute(
        "SELECT f.game, f.file_path, f.text, f.old_text, f.context, COALESCE(b.date, f.created_at) AS d, b.url AS url "
        "FROM findings f LEFT JOIN builds b ON b.id = f.build_id WHERE f.change_type = 'sostituita' ORDER BY d DESC, f.id").fetchall()
    out, seen = [], set()
    for r in rows:
        key = (r["context"], r["game"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"gioco": r["game"], "prima": r["old_text"], "adesso": r["text"],
                    "che_cosa": (r["context"] or "").split(". Prima:")[0], "giorno": (r["d"] or "")[:10], "url": r["url"]})
    return out
