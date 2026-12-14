"""Seconda rete con l'AI (rete_ai.py): scelta delle righe, risposta validata, voci, avvisi e tetti di spesa."""
import json
from datetime import timedelta
from types import SimpleNamespace

import yaml

from hlxwatch import archivio_righe as ar
from hlxwatch import rete_ai
from hlxwatch.config import PACKAGE_ROOT, Config
from hlxwatch.models import BuildInfo
from hlxwatch.storage import Database
from hlxwatch.storage.db import utcnow

CONVARS = "DumpSource2/convars.txt"


def make(tmp_path, **net):
    raw = yaml.safe_load((PACKAGE_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["general"]["data_dir"] = str(tmp_path / "data")
    raw.setdefault("rete_ai", {}).update(net)
    cfg = Config(raw, tmp_path / "config.yaml")
    return cfg, Database(cfg.db_path)


def build(db, game, sha, hours_ago):
    return db.upsert_build(BuildInfo(game=game, source="github", ref=sha * 40, date=utcnow() - timedelta(hours=hours_ago),
                                     message="x", url=f"https://github.com/SteamTracking/X/commit/{sha * 40}"))


STREAM = "save_streamed_out_level_async true (developmentonly gamedll clientdll replicated defensive)"
DESC = "A level streaming out encodes and writes its .hl1 (server) and .hl2 (client) on a save thread"
PLAIN = [("+", "companion_follow_distance 128 (gamedll cheat)"),
         ("+", "How far behind the player the companion walks when following"),
         ("+", "npc_cover_preview_radius 32 (cheat)"),
         ("+", "r_gpu_profiler_window 1 (developmentonly)"),
         ("+", "dota_hero_respawn_time 5 (cheat)"),                 # del gioco: fuori
         ("+", "Hero respawn time"),                                 # sua descrizione: fuori
         ("+", "sc_old_line 1 (developmentonly)")]                   # già vista in un altro gioco: fuori


class FakeClient:
    def __init__(self, voci, riassunto="streaming dei livelli"):
        self.voci, self.riassunto, self.calls = voci, riassunto, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        text = json.dumps({"voci": self.voci, "riassunto": self.riassunto})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=5000, output_tokens=300), model="claude-opus-5-5")


class FakeNotifier:
    name = "fake"

    def __init__(self):
        self.groups = []

    def send_groups(self, heading, groups):
        self.groups.append((heading, groups))
        return True

    def send_text(self, title, text):
        return True


def fill(db):
    old = build(db, "cs2", "a", 30)
    ar.store(db, old, {CONVARS: [("+", "sc_old_line 1 (developmentonly)")]})
    new = build(db, "dota2", "b", 2)
    ar.store(db, new, {CONVARS: PLAIN, "game/dota/bin/win64/server_strings.txt": [("+", "SaveStreamedOutLevel write")]})
    return new


def test_candidates_drop_game_lines_seen_lines_and_dumps(tmp_path):
    cfg, db = make(tmp_path)
    bid = fill(db)
    rows = [i["riga"] for i in rete_ai.candidates(db, bid, cfg)]
    assert rows[0].startswith("companion_follow_distance") and rows[1].startswith("How far behind")
    assert "npc_cover_preview_radius 32 (cheat)" in rows and "r_gpu_profiler_window 1 (developmentonly)" in rows
    assert not any("dota_hero" in r or "Hero respawn" in r or "sc_old_line" in r for r in rows)
    assert not any("SaveStreamedOutLevel" in r for r in rows)            # i dump non vanno a Claude
    db.close()


def test_candidates_skip_lines_already_alerting(tmp_path):
    cfg, db = make(tmp_path)
    bid = build(db, "dota2", "c", 1)
    ar.store(db, bid, {CONVARS: [("+", STREAM), ("+", DESC), ("+", "r_new_thing 1 (developmentonly)")]})
    rows = [i["riga"] for i in rete_ai.candidates(db, bid, cfg)]
    assert rows == ["r_new_thing 1 (developmentonly)"]                   # lo streaming è già un avviso (single_player)
    db.close()


def test_run_makes_findings_validates_answer_and_alerts_once(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path)
    fill(db)
    client = FakeClient([
        {"riga": "companion_follow_distance 128 (gamedll cheat)", "file": CONVARS,
         "sistema": "personaggio che accompagna", "perche": "un compagno che segue il giocatore", "fiducia": "alta"},
        {"riga": "npc_cover_preview_radius 32 (cheat)", "file": "sbagliato.txt",
         "sistema": "coperture dei nemici", "perche": "nemici che usano i ripari", "fiducia": "media"},
        {"riga": "una riga inventata", "file": CONVARS, "sistema": "x", "perche": "y", "fiducia": "alta"},
    ])
    n = FakeNotifier()
    res = rete_ai.run(cfg, db, [n], client=client)
    assert res["chiamate"] == 1 and res["voci"] == 2                      # la riga inventata è scartata
    prompt = client.calls[0]["messages"][0]["content"]
    assert "<dati>" in prompt and "dota_hero" not in prompt and client.calls[0]["system"] == rete_ai.SYSTEM
    rows = db.conn.execute("SELECT file_path, score, source, context FROM findings WHERE source = 'rete_ai' "
                           "ORDER BY score DESC").fetchall()
    assert [(r["score"], r["file_path"]) for r in rows] == [(60, CONVARS), (45, CONVARS)]   # file corretto
    assert "personaggio che accompagna" in rows[0]["context"]
    assert len(n.groups) == 1 and "seconda rete" in n.groups[0][0]        # solo la fiducia alta fa avviso
    assert rete_ai.run(cfg, db, [n], client=client)["chiamate"] == 0      # un commit si guarda una volta
    db.close()


def test_run_respects_daily_cap_and_skips_old_and_alyx(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path, chiamate_al_giorno=1)
    for sha, game, hours in (("d", "dota2", 1), ("e", "cs2", 2), ("f", "alyx", 3), ("g", "deadlock", 24 * 20)):
        ar.store(db, build(db, game, sha, hours), {CONVARS: [("+", f"r_new_{sha}_{i} 1 (developmentonly)") for i in range(5)]})
    client = FakeClient([])
    res = rete_ai.run(cfg, db, [], client=client)
    assert res["chiamate"] == 1 and len(client.calls) == 1               # tetto di una chiamata al giorno
    pend = [r["game"] for r in rete_ai.pending(cfg, db)]
    assert pend == ["dota2"] or pend == ["cs2"]                           # né Alyx né il commit di 20 giorni fa
    db.close()


def test_run_without_key_does_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg, db = make(tmp_path)
    fill(db)
    assert rete_ai.run(cfg, db, [])["chiamate"] == 0
    db.close()


def test_preview_all_lines_includes_alerting_ones(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg, db = make(tmp_path)
    bid = build(db, "dota2", "h", 1)
    ar.store(db, bid, {CONVARS: [("+", STREAM), ("+", DESC), ("+", "r_new_thing 1 (developmentonly)")]})
    out = rete_ai.preview(cfg, db, "h" * 10, all_lines=True)
    assert out["righe"] == 3 and out["esempi"][0]["riga"] == STREAM and "risposta" not in out   # senza chiave: niente AI
    assert rete_ai.preview(cfg, db, "h" * 10)["righe"] == 1
    assert "errore" in rete_ai.preview(cfg, db, "zzzz")
    db.close()


def test_reevaluate_keeps_second_net_findings(tmp_path, monkeypatch):
    from hlxwatch.reevaluate import reevaluate
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path)
    fill(db)
    client = FakeClient([{"riga": "companion_follow_distance 128 (gamedll cheat)", "file": CONVARS,
                          "sistema": "compagno", "perche": "segue il giocatore", "fiducia": "alta"}])
    rete_ai.run(cfg, db, [], client=client)
    reevaluate(cfg, db)
    assert db.conn.execute("SELECT COUNT(*) FROM findings WHERE source = 'rete_ai'").fetchone()[0] == 1
    db.close()


class FlakyClient(FakeClient):
    def create(self, **kw):
        if len(self.calls) >= 1:
            self.calls.append(kw)
            raise RuntimeError("API sovraccarica")
        return super().create(**kw)


def test_error_mid_run_keeps_done_and_sends_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path)
    first, second = build(db, "dota2", "i", 3), build(db, "cs2", "j", 2)
    for bid, sha in ((first, "i"), (second, "j")):
        ar.store(db, bid, {CONVARS: [("+", f"r_new_{sha}_{k} 1 (developmentonly)") for k in range(4)]})
    client = FlakyClient([{"riga": "r_new_i_0 1 (developmentonly)", "file": CONVARS, "sistema": "x",
                           "perche": "y", "fiducia": "alta"}])
    n = FakeNotifier()
    res = rete_ai.run(cfg, db, [n], client=client)
    assert res["voci"] == 1 and len(n.groups) == 1                       # l'avviso del primo commit parte lo stesso
    assert first in rete_ai._done(db) and second not in rete_ai._done(db)  # il secondo si riprova al giro dopo
    db.close()


# ------------------------------------------------------------------ a blocchi (il caso del 3/12/2026)
FGD = "game/core/base.fgd"


class BlockClient(FakeClient):
    """Trova la riga insolita solo se il blocco che la contiene arriva davvero, come farebbe il modello."""

    def create(self, **kw):
        self.calls.append(kw)
        prompt = kw["messages"][0]["content"]
        voci = [{"blocco": 1, "riga": "gravity_flip(boolean) : \"Player walks on walls\"", "sistema": "gravità", "perche": "x",
                 "fiducia": "alta"}] if "gravity_flip" in prompt else []
        text = json.dumps({"blocchi": [{"numero": 1, "contiene": "x", "insolito": "no"}], "voci": voci, "riassunto": "r"})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=5000, output_tokens=300), model="claude-opus-5-5")


def big_update(db, sha="k", n=900, at=700):
    bid = build(db, "dota2", sha, 2)
    lines = [("+", f"r_new_{sha}_{i}(float) : \"Opzione {i}\"") for i in range(n)]
    lines[at] = ("+", "gravity_flip(boolean) : \"Player walks on walls\"")
    ar.store(db, bid, {FGD: lines})
    return bid


def test_blocks_keep_neighbours_together_and_lose_nothing():
    items = [{"file": FGD, "riga": f"a{i}"} for i in range(70)]
    items[20] = {"file": FGD, "riga": "@PointClass = func_nuova"}
    items += [{"file": f"DumpSource2/schemas/client/C{i}.h", "riga": f"class C{i}"} for i in range(5)]
    found = rete_ai.blocks(items)
    assert [i for b in found for i in b["righe"]] == items and [b["numero"] for b in found] == list(range(1, len(found) + 1))
    assert all(len(b["righe"]) <= rete_ai.BLOCK_LINES for b in found)
    assert found[1]["righe"][0]["riga"].startswith("@PointClass")          # un'entità nuova comincia un blocco
    assert len(found[-1]["righe"]) == 5                                    # i piccoli file di schema stanno insieme
    groups = rete_ai.lots(found * 10)
    assert [b for g in groups for b in g] == found * 10 and all(sum(len(b["righe"]) for b in g) <= rete_ai.LOT_LINES for g in groups)


def test_a_line_deep_inside_a_big_update_reaches_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path)
    big_update(db)
    client, n = BlockClient([]), FakeNotifier()
    res = rete_ai.run(cfg, db, [n], client=client)
    assert res["chiamate"] == len(client.calls) == 6 and res["voci"] == 1    # 900 righe, circa 170 per chiamata
    assert len(n.groups) == 1
    db.close()


def test_a_big_update_waits_for_tomorrow_instead_of_being_cut(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path, chiamate_al_giorno=6)
    small = build(db, "cs2", "m", 5)
    ar.store(db, small, {CONVARS: [("+", f"r_m_{i} 1 (developmentonly)") for i in range(5)]})
    big = big_update(db)
    res = rete_ai.run(cfg, db, [], client=BlockClient([]))
    assert res["chiamate"] == 1 and small in rete_ai._done(db) and big not in rete_ai._done(db)
    db.close()


def test_no_credit_is_reported_and_does_not_use_up_the_day(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cfg, db = make(tmp_path)
    big = big_update(db)

    class Broke(BlockClient):
        def create(self, **kw):
            raise RuntimeError("Your credit balance is too low to access the Anthropic API")
    res = rete_ai.run(cfg, db, [], client=Broke([]))
    assert "credit balance" in res["errore"] and big not in rete_ai._done(db)
    assert json.loads(db.get_state(rete_ai.STATE_DAY))["n"] == 0
    assert rete_ai.run(cfg, db, [], client=BlockClient([]))["voci"] == 1     # tornato il credito, lo stesso giorno
    db.close()


def test_recovered_lines_enter_once_with_the_date_of_the_update(tmp_path):
    cfg, db = make(tmp_path)
    ref = json.loads(rete_ai.RECOVER.read_text(encoding="utf-8"))["commit"][0]["ref"]
    db.upsert_build(BuildInfo(game="dota2", source="github", ref=ref, date=utcnow() - timedelta(days=11)))
    assert rete_ai.recover(db) == 7 and rete_ai.recover(db) == 0
    rows = db.conn.execute("SELECT text, notified, created_at FROM findings WHERE source = 'rete_ai'").fetchall()
    assert any("timespace" in r["text"] for r in rows) and not any(r["notified"] for r in rows)
    assert all(r["created_at"][:10] == (utcnow() - timedelta(days=11)).date().isoformat() for r in rows)
    db.close()


def test_stopped_time_is_seen_without_ai():
    from hlxwatch.analyzers import KeywordMatcher
    raw = yaml.safe_load((PACKAGE_ROOT / "config.actions.yaml").read_text(encoding="utf-8"))
    m = KeywordMatcher(raw["keywords"])
    assert m.prefilter is not None
    for line in ('lock_delay(float) : "Lock Delay" : 0 : "Custom delay when locking this entity in a timespace volume."',
                 'output OnTimeUnlocked(void) : "Time has restarted for this entity."'):
        assert m.analyze_line(line, file_path=FGD).score >= 50
    for line in ("@PointClass = faceless_void_time_lock", 'output OnStopped(void) : "Fired when func_mover comes to a complete stop."'):
        assert m.analyze_line(line, file_path=FGD) is None


def test_messages_show_the_line_and_the_reason_not_the_inner_key(tmp_path):
    from hlxwatch import livelli
    from hlxwatch.notifiers.base import finding_line
    cfg, db = make(tmp_path)
    bid = build(db, "dota2", "q", 1)
    answer = {"voci": [{"riga": "gravity_flip(boolean)", "file": FGD, "sistema": "Gravità", "perche": "si cammina sui muri", "fiducia": "alta"}]}
    f = rete_ai.to_findings({"game": "dota2"}, answer)[0]
    line = finding_line(f, "html")
    assert "gravity_flip(boolean)" in line and "si cammina sui muri" in line and "rete_ai:" not in line
    db.add_finding(f, bid)
    text = livelli.digest(cfg, db)[0]
    assert "«Gravità» (base.fgd), dalla riga «gravity_flip(boolean)»" in text and "rete_ai:" not in text
    db.close()
