"""Riapplica le regole attuali a tutto l'archivio: utile dopo aver cambiato parole chiave o filtri.

Le voci che non nascono da una parola chiave (build, app e repository nuovi, nomi di progetto, file
sorvegliati) non vengono toccate: rianalizzarle con il KeywordMatcher le cancellerebbe.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from hlxwatch.analyzers import KeywordMatcher
from hlxwatch.config import Config
from hlxwatch.models import NON_KEYWORD_KEYWORDS, NON_KEYWORD_TYPES
from hlxwatch.storage import Database

log = logging.getLogger(__name__)


def false_removals(db: Database) -> list[int]:
    """Voci "removed" della scansione completa con una "added" della stessa riga nella stessa build."""
    added: set[tuple[int, str, str]] = set()
    removed: list[tuple[int, tuple[int, str, str]]] = []
    for r in db.conn.execute("SELECT id, build_id, file_path, text, change_type FROM findings "
                             "WHERE source = 'fullscan' AND change_type IN ('added', 'removed')"):
        key = (r["build_id"], r["file_path"], " ".join((r["text"] or "").split()))
        if r["change_type"] == "added":
            added.add(key)
        else:
            removed.append((r["id"], key))
    return [i for i, key in removed if key in added]


def reevaluate(cfg: Config, db: Database) -> dict[str, int]:
    ignore = {r["name"]: r.get("ignore_keywords", []) or [] for r in cfg.get("github.repos", []) or []}
    ignore.update({a["name"]: a.get("ignore_keywords", []) or [] for a in cfg.steam_watch_apps})
    ignore.update({r["name"]: r.get("ignore_keywords", []) or [] for r in cfg.get("archaeology.extra_repos", []) or []})
    matchers = {g: KeywordMatcher(cfg.keywords, ignore_ids=ids) for g, ids in ignore.items()}
    default = KeywordMatcher(cfg.keywords)
    types = ", ".join("?" for _ in NON_KEYWORD_TYPES)
    kw_cond = " AND ".join("keywords NOT LIKE ?" for _ in NON_KEYWORD_KEYWORDS)
    params: list[Any] = [*NON_KEYWORD_TYPES, *(f'%"{k}"%' for k in NON_KEYWORD_KEYWORDS)]
    rows = db.conn.execute(
        "SELECT id, game, text, file_path, change_type, score, keywords FROM findings "
        f"WHERE change_type NOT IN ({types}) AND {kw_cond}", params).fetchall()
    drop: list[int] = []
    rescored = 0
    for r in rows:
        change_type = "added" if r["change_type"] in ("baseline", "present") else r["change_type"]
        res = matchers.get(r["game"], default).analyze_line(r["text"], file_path=r["file_path"], change_type=change_type)
        if res is None:
            drop.append(r["id"])
        elif res.score != r["score"]:
            db.conn.execute("UPDATE findings SET score = ?, keywords = ?, token = ? WHERE id = ?",
                            (res.score, json.dumps(res.keywords), res.token, r["id"]))
            rescored += 1
    db.conn.executemany("DELETE FROM findings WHERE id = ?", [(i,) for i in drop])
    # app private senza altri segnali, registrate come voci dalle versioni precedenti
    private = db.conn.execute(
        "SELECT id, build_id FROM findings WHERE change_type = 'new_app' AND keywords = '[\"private_app\"]'").fetchall()
    db.conn.executemany("DELETE FROM findings WHERE id = ?", [(r["id"],) for r in private])
    db.conn.executemany("DELETE FROM builds WHERE id = ? AND NOT EXISTS (SELECT 1 FROM findings WHERE build_id = ?)",
                        [(r["build_id"], r["build_id"]) for r in private if r["build_id"]])
    # scansione completa: nella stessa versione dei file (stessa build) una riga non può essere sia aggiunta sia
    # tolta. Succedeva quando una modifica al config portava una riga sotto soglia: la "tolta" è falsa
    contradictions = false_removals(db)
    db.conn.executemany("DELETE FROM findings WHERE id = ?", [(i,) for i in contradictions])
    # build Steam registrate con il vecchio link alla pagina del negozio
    db.conn.execute("UPDATE builds SET url = 'https://steamdb.info/patchnotes/' || steam_buildid || '/' "
                    "WHERE source = 'steam' AND steam_buildid IS NOT NULL AND url LIKE 'https://store.steampowered.com/%'")
    db.conn.execute("UPDATE builds SET url = replace(url, 'https://store.steampowered.com/app/', "
                    "'https://steamdb.info/app/') || 'history/' "
                    "WHERE source = 'steam' AND ref LIKE 'pics:%' AND url LIKE 'https://store.steampowered.com/app/%'")
    # voci senza parole chiave con un punteggio deciso dal config (posto della struttura, file di traduzione):
    # dopo una modifica al config valgono anche per quelle già registrate
    from hlxwatch.analyzers.localization import LocalizationTracker
    from hlxwatch.sources.structure import StructureWatch
    from hlxwatch.sources.github_tracking import rescore_watched
    from hlxwatch.sources.hardware_ids import HardwareIdsSource
    from hlxwatch.sources.steam_pics import SteamPicsSource
    from hlxwatch.sources.steam_webapi import rescore_name_findings
    rules = (StructureWatch(cfg, db, None).rescore_existing() + LocalizationTracker(cfg, db).rescore_existing()
             + rescore_name_findings(cfg, db) + rescore_watched(cfg, db)
             + HardwareIdsSource(cfg, db, None).rescore_existing() + SteamPicsSource(cfg, db).rescore_builds())
    from hlxwatch.analyzers.codenames import drop_routine_branches
    routine = drop_routine_branches(db)
    db.conn.commit()
    stats = {"esaminate": len(rows), "eliminate": len(drop) + routine, "aggiornate": rescored + rules, "private": len(private),
             "tolte_false": len(contradictions)}
    log.info("Rivalutazione: %d voci esaminate, %d eliminate, %d con punteggio aggiornato, %d app private rimosse, "
             "%d righe tolte per sbaglio", stats["esaminate"], stats["eliminate"], stats["aggiornate"], stats["private"],
             stats["tolte_false"])
    return stats
