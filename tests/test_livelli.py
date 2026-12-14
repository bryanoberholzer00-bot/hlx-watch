"""Tre livelli per gli avvisi: suona ciò che riguarda HLX, il resto nel riassunto del mattino, il rumore in archivio."""
from datetime import timedelta

import pytest
import yaml

from hlxwatch import livelli
from hlxwatch.config import PACKAGE_ROOT, Config
from hlxwatch.core import Pipeline
from hlxwatch.models import BuildInfo, Finding
from hlxwatch.notifiers.base import Notifier
from hlxwatch.storage import Database
from hlxwatch.storage.db import utcnow


def make(tmp_path):
    raw = yaml.safe_load((PACKAGE_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["general"]["data_dir"] = str(tmp_path / "data")
    raw["general"]["db_path"] = str(tmp_path / "data" / "hlxwatch.sqlite")
    raw["general"]["reports_dir"] = str(tmp_path / "data" / "reports")
    cfg = Config(raw, tmp_path / "config.yaml")
    return cfg, Database(cfg.db_path)


def v(game, kind, text, path, score, *keywords, token=None):
    return Finding(game=game, source="github", file_path=path, change_type=kind, text=text, score=score,
                   keywords=list(keywords), token=token)


# gli avvisi veri mandati tra ottobre e dicembre 2026, e casi che non devono mai scendere
RINGS = [
    v("cs2", "added", "CHLXCoverPreviewHelper", "game/bin/win64/tools/hammer_strings.txt", 115, "hlx_class"),
    v("dota2", "added", "info_combine_gunship_bomb_target", "DumpSource2/entities/server.fgd", 91, "hl_nomi_attaccati", "hl_universe"),
    v("dota2", "sostituita", "!gameinfofeature( 'GPUParticles' )", "DumpSource2/schemas/particles/A.h", 100, "hlx_replaced"),
    v("dota2", "funzione", "funzione «X»", "DumpSource2/schemas/particles/A.h", 100, "funzione_senza_gioco"),
    v("steam", "new_app", "Nuova app", "app/1", 80, "valve_app"),
    v("valve", "new_repo", "ValveSoftware/zeta", "ValveSoftware/zeta", 60, "new_repo"),
    v("cs2", "codename", "mod != zeta", "a.h", 120, "codename_new", token="codename:zeta"),
    v("hl2", "news", "Half-Life 2: Raising The Bar Returns to Print", "Annunci di Steam: Half-Life 2", 40, "steam_news"),
    # HLX dentro un file di Dota o di una libreria: la parola vince sul proprietario
    v("dota2", "added", "dota_hlx_test", "game/dota/pak01_dir/resource/dota_english.txt", 110, "hlx"),
    v("dota2", "added", "hlx_denoise", "game/bin/win64/sycl8_strings.txt", 110, "hlx_prefix"),
]
DIGEST = [
    v("dota2", "added", "stance(intchoices) : \"Stance\"", "game/core/ai_basenpc.fgd", 55, "watched_file"),
    v("steamvr", "codename", "playstation", "drivers/x.json", 60, "codename_new", token="codename:playstation_vr2_sense"),
    v("alyx", "build", "build", "depots/branches/public", 55, "steam_build"),
    v("dota2", "localization", "famiglia mai vista: zeta_*", "game/dota/pak01_dir/resource/localization/a_english.txt", 60, "loc_prefix_new"),
    v("hl2", "news", "July 23, 2025 Update", "Annunci di Steam: Half-Life 2", 40, "steam_news"),
    v("dota2", "structure", "programma nuovo", "game/bin/win64/zeta_strings.txt", 100, "structure_new"),
]
ARCHIVE = [
    (v("dota2", "structure", "dll", "game/bin/win64/ur_loader_strings.txt", 100, "structure_new"), "librerie di altre aziende"),
    (v("dota2", "class_family", "CTiny", "classi CTiny*", 55, "class_family", token="classfam:ctiny"), "librerie di altre aziende"),
    (v("dota2", "localization", "file nuovo", "game/dota_addons/dark_carnival/resource/addon_english.txt", 100, "loc_file_new"), "testi ed eventi di Dota 2"),
    (v("dota2", "added", "m_bRequiresAct2Chapter2", "DumpSource2/schemas/client/CDOTADarkCarnivalAchievementDefinition.h", 60, "single_player"), "codice di Dota 2"),
    (v("cs2", "build", "build", "depots/branches/public", 55, "steam_build"), "build di CS2"),
]


@pytest.mark.parametrize("f", RINGS, ids=lambda f: f.text[:30])
def test_rings(f):
    assert livelli.classify(f)[0] == livelli.RINGS


@pytest.mark.parametrize("f", DIGEST, ids=lambda f: f.text[:30])
def test_digest(f):
    assert livelli.classify(f) == (livelli.DIGEST, "")


@pytest.mark.parametrize("f,who", ARCHIVE, ids=lambda x: getattr(x, "text", x)[:30])
def test_archive(f, who):
    assert livelli.classify(f) == (livelli.ARCHIVE, who)


def test_half_life_names_are_normal_in_alyx():
    f = v("alyx", "added", "npc_antlion", "game/hlvr/a.txt", 60, "hl_universe")
    assert livelli.classify(f)[0] == livelli.DIGEST


def test_official_half_life_post_is_selected_even_with_few_points(tmp_path):
    cfg, db = make(tmp_path)
    post, patch = RINGS[7], DIGEST[4]
    for f in (post, patch):
        db.add_finding(f, None)
    assert Pipeline(cfg, db).select_alerts([post, patch]) == [post]
    cfg.raw["livelli"] = {"enabled": False}
    assert livelli.split(cfg, [post, patch]) == ([post, patch], [])
    db.close()


def test_daily_digest_tells_everything_once(tmp_path):
    cfg, db = make(tmp_path)
    old = db.add_finding(v("dota2", "added", "vecchia", "game/core/base.fgd", 55, "watched_file"), None,
                         created_at=utcnow() - timedelta(days=3))
    b = db.upsert_build(BuildInfo(game="dota2", source="github", ref="x", date=utcnow()))
    for f in (*RINGS[:3], *DIGEST[:1], *[a for a, _ in ARCHIVE]):
        db.add_finding(f, b)
    db.add_finding(v("dota2", "added", "seconda riga", "game/core/ai_basenpc.fgd", 55, "watched_file"), b)
    # una riga HLX tolta, già vista: nessun avviso, ma nel riassunto c'è
    for kind in ("added", "removed"):
        db.add_finding(v("cs2", kind, "Thumper (HLX): causes antlions", "game/core/ai_basenpc.fgd", 100, "hlx", token="hlx"), b)
    # una voce recuperata dal passato ha l'id più alto e una data vecchia: non deve nascondere le altre
    db.add_finding(v("dota2", "added", "recuperata", "game/core/base.fgd", 55, "watched_file"), b, created_at=utcnow() - timedelta(days=9))
    text, top = livelli.digest(cfg, db)
    assert "CHLXCoverPreviewHelper" in text and "un nome HLX sostituito" in text
    assert "ai_basenpc.fgd: 2 righe nuove" in text and "tolta «Thumper (HLX)" in text
    assert "librerie di altre aziende (2)" in text and "testi ed eventi di Dota 2 (1)" in text
    assert old.text not in text
    assert livelli.digest(cfg, db)[0] == text                  # finché il messaggio non parte le voci restano
    livelli.done(db, top)
    assert livelli.digest(cfg, db)[0] == "🔴 Su HLX: niente di nuovo."
    db.close()


class Rec(Notifier):
    name = "prova"

    def __init__(self):
        self.sent, self.ok = [], True

    def send_text(self, title, text):
        self.sent.append((title, text))
        return self.ok

    def send_groups(self, heading, groups):
        self.sent.append((heading, groups))
        return True


def test_morning_report_keeps_the_items_if_the_message_fails(tmp_path):
    from hlxwatch.scheduler import maybe_daily_report
    cfg, db = make(tmp_path)
    db.add_finding(DIGEST[0], None)
    p = Pipeline(cfg, db)
    n = Rec()
    p.notifiers, n.ok = [n], False
    assert maybe_daily_report(cfg, db, p, "00:00")
    assert "stance(intchoices)" in n.sent[0][1] and not db.get_state(livelli.STATE_LAST)
    db.set_state("daemon:last_report_day", "")
    n.ok = True
    maybe_daily_report(cfg, db, p, "00:00")
    assert "stance(intchoices)" in n.sent[1][1] and db.get_state(livelli.STATE_LAST)
    db.close()


def test_big_engine_update_is_told_even_if_nothing_is_explained(tmp_path):
    cfg, db = make(tmp_path)
    for i in range(25):
        db.add_finding(v("dota2", "added", f"opzione_{i}", "game/core/base.fgd", 40, "watched_file"), None)
    sent = db.add_finding(v("dota2", "added", "gia arrivata", "game/core/base.fgd", 60, "rete_ai"), None)
    db.mark_notified([sent.id])
    text = livelli.digest(cfg, db)[0]
    assert "🔧 Aggiornamento grosso del motore: 25 righe nuove in base.fgd (Dota 2)." in text and "gia arrivata" not in text
    db.close()


def test_a_removed_hlx_line_is_not_the_latest_trace(tmp_path):
    from hlxwatch.reports.termometro import compute
    cfg, db = make(tmp_path)
    for ref, days, f in (("a", 9, v("cs2", "added", "CHLXNuovo", "a_strings.txt", 115, "hlx_class", token="CHLXNuovo")),
                         ("b", 2, v("dota2", "removed", "mod != hlx", "a.h", 100, "hlx", token="hlx"))):
        db.add_finding(f, db.upsert_build(BuildInfo(game=f.game, source="github", ref=ref, date=utcnow() - timedelta(days=days))))
    assert compute(cfg, db)["ultima_traccia"]["testo"] == "CHLXNuovo"
    db.close()
