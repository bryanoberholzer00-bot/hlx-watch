"""Di chi sono le funzioni del motore: quelle che nessun gioco uscito dichiara possono essere di un gioco non annunciato.

Da dicembre 2026 il motore non chiede più "che gioco è?" (mod != hlx) ma "questo gioco ha la funzione X?":
  // MPropertySuppressExpr = "!gameinfofeature( 'GPUParticles' )"
e ogni gioco elenca le sue nel blocco Features di gameinfo.gi. Il nome del progetto sparisce, ma resta una domanda a cui i
file rispondono: chi dichiara quella funzione? Se non la dichiara nessuno dei giochi usciti, serve a qualcos'altro.

A ogni scansione completa si leggono, per ogni gioco:
  - le funzioni citate negli schemi (`gameinfofeature('X')`) e nei programmi del motore (stringa `Features/X`);
  - quelle dichiarate nel blocco Features di game/<gioco>/gameinfo.gi, se il gioco ha già quel blocco.
La risposta per ogni funzione ("di chi è"):
  - dichiarata da un gioco uscito;
  - di HLX, se prima della sostituzione l'espressione nominava solo HLX (stato `funzioni:prima`, hlxwatch/sostituzioni.py);
  - di altri giochi, se l'espressione di prima li nominava (CS2 può usarla senza averla ancora dichiarata);
  - **di nessun gioco uscito**: solo quando tutti e tre hanno il blocco Features e nessuno la dichiara. È un avviso;
  - non si sa ancora: manca l'elenco di qualche gioco. Nel riassunto del giorno, non un avviso.
La prima scansione impara in silenzio le funzioni che ci sono già.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from hlxwatch.models import BuildInfo, Finding
from hlxwatch.opzioni import SPIEGAZIONI, parse
from hlxwatch.sostituzioni import FEATURE, load_before

log = logging.getLogger(__name__)

STATE = "funzioni:gioco:"
STATE_SEEN = "funzioni:viste"
GAMES = {"cs2": "CS2", "dota2": "Dota 2", "deadlock": "Deadlock"}
MOD_NAMES = {"csgo": "CS2", "dota": "Dota 2", "citadel": "Deadlock", "hlx": "HLX", "hlvr": "Half-Life: Alyx"}
SCHEMAS = "DumpSource2/schemas"
FEATURE_EXPR = re.compile(r'MPropertySuppressExpr\s*=\s*"([^"]*gameinfofeature\([^"]*)"', re.I)
DLL = re.compile(r"^Features/([A-Za-z0-9_]+)$")
# che cosa fa, in italiano, per le funzioni il cui campo non è già spiegato in opzioni.SPIEGAZIONI
CHE_COSA = {
    "ParticleSpritesCastShadows": "le particelle fanno ombra",
    "RTGI": "luce che rimbalza sulle superfici, calcolata con il ray tracing",
    "ParticleEffectsGameOverlayRenderPass": "effetti disegnati sopra la scena di gioco",
    "ParticleFogOfWarTint": "la nebbia di guerra scurisce gli effetti",
    "ParticleGlobalLightTint": "la luce della mappa colora gli effetti",
    "ParticleModelActivityNames": "animazioni dei modelli negli effetti, scelte per nome",
    "ParticleProjectedSurfaceFilter": "filtro per le superfici su cui si proiettano gli effetti",
}
KW_NEW, KW_NOBODY = "funzione_nuova", "funzione_senza_gioco"


def declared(text: str) -> set[str] | None:
    """Le funzioni accese nel blocco Features di un gameinfo.gi; None se il gioco non ha ancora quel blocco."""
    m = re.search(r'^[ \t]*"?Features"?[ \t]*(?://[^\n]*)?\r?\n[ \t]*\{(?P<b>[^{}]*)\}', text or "", re.M)
    if not m:
        return None
    body = re.sub(r"//[^\n]*", "", m.group("b"))
    return {k for k, v in re.findall(r'"?([A-Za-z0-9_]+)"?[ \t]+"?([^"\s]+)"?', body) if v.lower() not in ("0", "false")}


def collect(db: Any, game: str, gamedir: str, git: Callable[[list[str]], Any]) -> dict[str, Any] | None:
    """Funzioni citate e dichiarate da un gioco, dalla copia del repository. Salvate nello stato."""
    if game not in GAMES or not gamedir:
        return None

    def out(args: list[str]) -> str | None:
        proc = git(args)
        return proc.stdout.decode("utf-8", "replace") if getattr(proc, "returncode", 1) in (0, 1) else None

    files = out(["grep", "-l", "-I", "-E", "-e", r"gameinfofeature\(", "HEAD", "--", SCHEMAS])
    if files is None:
        return None
    cited: dict[str, dict[str, Any]] = {}
    for path in sorted({ln.split(":", 1)[-1] for ln in files.splitlines() if ln.strip()}):
        text = out(["show", f"HEAD:{path}"]) or ""
        for o in parse(text, path, FEATURE_EXPR):
            for name in FEATURE.findall(o["espressione"]):
                c = cited.setdefault(name, {"campi": [], "nome": "", "file": path})
                if o["campo"] not in c["campi"]:
                    c["campi"].append(o["campo"])
                c["nome"] = c["nome"] or o["nome"]
    for line in (out(["grep", "-h", "-I", "-E", "-e", r"^Features/[A-Za-z0-9_]+$", "HEAD", "--", "game/bin/win64"]) or "").splitlines():
        m = DLL.match(line.strip())
        if m:
            cited.setdefault(m.group(1), {"campi": [], "nome": "", "file": "game/bin/win64"})
    mine = declared(out(["show", f"HEAD:game/{gamedir}/gameinfo.gi"]) or "")
    data = {"citate": cited, "dichiarate": sorted(mine) if mine is not None else None}
    value = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if db.get_state(STATE + game) != value:
        db.set_state(STATE + game, value)
    return data


def _load(db: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for g in GAMES:
        try:
            data = json.loads(db.get_state(STATE + g) or "null")
        except ValueError:
            data = None
        if isinstance(data, dict):
            out[g] = data
    return out


def owners(db: Any) -> list[dict[str, Any]]:
    """Ogni funzione con la risposta alla domanda "di chi è?"."""
    data, before = _load(db), load_before(db)
    with_list = {g for g, d in data.items() if d.get("dichiarate") is not None}
    names = sorted({n for d in data.values() for n in d.get("citate") or {}} | {n for d in data.values() for n in d.get("dichiarate") or []})
    out = []
    for n in names:
        info = next((d["citate"][n] for d in data.values() if n in (d.get("citate") or {})), {"campi": [], "nome": "", "file": ""})
        who = [GAMES[g] for g in GAMES if n in ((data.get(g) or {}).get("dichiarate") or [])]
        old = before.get(n, "")
        mods = re.findall(r"\bmod\s*!=\s*(\w+)", old.lower())
        if who:
            kind, text = "dichiarata", "dichiarata da " + ", ".join(who)
        elif mods and set(mods) == {"hlx"}:
            kind, text = "hlx", "prima era solo di HLX"
        elif mods:
            kind = "hlx_e_altri" if "hlx" in mods else "altri"
            text = "prima era di " + " e ".join(MOD_NAMES.get(m, m) for m in mods)
        elif with_list == set(GAMES):
            kind, text = "nessuno", "nessun gioco uscito la dichiara"
        else:
            kind, text = "da_capire", "non si sa ancora: manca l'elenco di " + ", ".join(GAMES[g] for g in GAMES if g not in with_list)
        what = next((SPIEGAZIONI[c] for c in info["campi"] if c in SPIEGAZIONI), "") or CHE_COSA.get(n) or info.get("nome") or ""
        out.append({"nome": n, "tipo": kind, "testo": text, "che_cosa": what, "campi": info["campi"], "file": info["file"],
                    "giochi": [GAMES[g] for g in GAMES if n in ((data.get(g) or {}).get("citate") or {})], "prima": old})
    order = {"hlx": 0, "nessuno": 1, "hlx_e_altri": 2, "da_capire": 3, "altri": 4, "dichiarata": 5}
    out.sort(key=lambda o: (order[o["tipo"]], o["nome"]))
    return out


def finish(cfg: Any, db: Any) -> list[Finding]:
    """Dopo la scansione di tutti i giochi: una voce per ogni funzione mai vista, o che adesso risulta di nessuno."""
    now = {o["nome"]: o for o in owners(db)}
    if not now:
        return []
    raw = db.get_state(STATE_SEEN)
    value = json.dumps({n: o["tipo"] for n, o in now.items()}, ensure_ascii=False, sort_keys=True)
    if raw is None:
        db.set_state(STATE_SEEN, value)
        log.info("Funzioni del motore: %d imparate, senza avvisi", len(now))
        return []
    try:
        seen = json.loads(raw)
    except ValueError:
        seen = {}
    from hlxwatch.storage.db import iso, utcnow
    out: list[Finding] = []
    for n, o in now.items():
        nobody = o["tipo"] == "nessuno" and seen.get(n) != "nessuno"
        if n in seen and not nobody:
            continue
        if n not in seen and o["tipo"] in ("dichiarata", "hlx", "hlx_e_altri", "altri"):
            continue                               # di un gioco uscito, oppure già segnalata come nome HLX sostituito
        game = next((g for g, title in GAMES.items() if title in o["giochi"]), "dota2")
        f = Finding(game=game, source="fullscan", file_path=o["file"], change_type="funzione", score=100 if nobody else 50,
                    text=f"funzione del motore «{n}»: {o['testo']}" + (f" ({o['che_cosa']})" if o["che_cosa"] else ""),
                    keywords=[KW_NOBODY if nobody else KW_NEW], token=f"funzione:{n.lower()}:{'nessuno' if nobody else 'nuova'}",
                    context="funzioni dichiarate in gameinfo.gi dai giochi usciti")
        build = BuildInfo(game=game, source="fullscan", ref=f"funzioni:{game}:{iso(utcnow())[:10]}", date=utcnow(),
                          message="funzioni del motore e giochi che le dichiarano")
        f.build = build
        db.add_finding(f, db.upsert_build(build))
        log.warning("%s", f.text)
        out.append(f)
    # si ricordano anche quelle sparite: se tornano non sono nuove
    merged = json.dumps({**seen, **json.loads(value)}, ensure_ascii=False, sort_keys=True)
    if merged != raw:
        db.set_state(STATE_SEEN, merged)
    return out
