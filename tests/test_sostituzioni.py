"""Nomi HLX sostituiti o spariti, e funzioni del motore che nessun gioco uscito dichiara (caso vero: Dota 2, 3/12/2026)."""
import json
import subprocess

import yaml

from hlxwatch import bluesky, funzioni, sostituzioni
from hlxwatch.analyzers.diff_analyzer import parse_patch
from hlxwatch.config import PACKAGE_ROOT, Config
from hlxwatch.notifiers.base import Notifier, finding_line
from hlxwatch.storage import Database

SCHEMA = "DumpSource2/schemas/particles/CParticleSystemDefinition.h"
PATCH = '''@@ -110,7 +110,7 @@ class CParticleSystemDefinition : public IParticleSystemDefinition
 	// MPropertyFriendlyName = "minimum required rendered frames"
 	int32 m_nMinimumFrames;
 	// MPropertyFriendlyName = "simulated on the GPU"
-	// MPropertySuppressExpr = "mod != hlx"
+	// MPropertySuppressExpr = "!gameinfofeature( 'GPUParticles' )"
 	// MPropertyAutoRebuildOnChange
 	bool m_bIsGPUParticleSystem;
 	// MPropertyStartGroup = "Performance Options"
'''


def hunks(patch):
    return [[(d.op, d.text) for d in h] for h in parse_patch(patch)]


def make(tmp_path):
    raw = yaml.safe_load((PACKAGE_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["general"]["data_dir"] = str(tmp_path / "data")
    raw["general"]["db_path"] = str(tmp_path / "data" / "hlxwatch.sqlite")
    cfg = Config(raw, tmp_path / "config.yaml")
    return cfg, Database(cfg.db_path)


class Rec(Notifier):
    name = "prova"

    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def send_text(self, title, text):
        self.sent.append((title, text))
        return self.ok

    def send_groups(self, heading, groups):
        return True


def test_the_real_case_of_december(tmp_path):
    cfg, db = make(tmp_path)
    out = sostituzioni.check(db, "dota2", SCHEMA, hunks(PATCH))
    assert len(out) == 1
    f = out[0]
    assert (f.change_type, f.old_text, f.text, f.score) == ("sostituita", "mod != hlx", "!gameinfofeature( 'GPUParticles' )", 100)
    assert "particelle calcolate dalla scheda video" in f.note and "solo HLX" in f.note and "«GPUParticles»" in f.note
    assert sostituzioni.load_before(db) == {"GPUParticles": "mod != hlx"}
    line = finding_line(f, "html")
    assert "mod != hlx → " in line and "GPUParticles" in line
    # una riga già vista mille volte: la sostituzione è comunque una voce nuova, e la stessa in un altro gioco no
    db.add_finding(f, None)
    assert f.is_new
    again = sostituzioni.check(db, "cs2", SCHEMA, hunks(PATCH))[0]
    db.add_finding(again, None)
    assert not again.is_new
    assert not bluesky.about_half_life(f)                    # non si pubblica da sola
    db.close()


def test_what_is_not_a_replacement():
    def found(patch, path=SCHEMA):
        return sostituzioni.find(path, hunks(patch))[0]
    # un altro gioco: nessuna voce, ma l'espressione di prima si ricorda
    out, before = sostituzioni.find(SCHEMA, hunks(PATCH.replace("mod != hlx", "mod != dota")))
    assert out == [] and before == {"GPUParticles": "mod != dota"}
    # HLX resta nella riga nuova
    assert found('''@@ -1,2 +1,2 @@
-	// MPropertySuppressExpr = "mod != hlx"
+	// MPropertySuppressExpr = "mod != hlx || !m_bRefract"
 	bool m_bX;
''') == []
    # tolta tutta l'opzione, campo compreso
    assert found('''@@ -1,4 +1,2 @@
 	int32 m_nA;
-	// MPropertySuppressExpr = "mod != hlx"
-	bool m_bX;
 	int32 m_nB;
''') == []
    # l'elenco di servizio di SteamTracking non conta
    assert found(PATCH, "DumpSource2/.stringsignore") == []


def test_option_open_to_every_game_and_key_values():
    out = sostituzioni.find(SCHEMA, hunks('''@@ -1,3 +1,2 @@
 	// MPropertyFriendlyName = "Fog Scale"
-	// MPropertySuppressExpr = "mod != hlx"
 	float m_flFogAmount;
'''))[0]
    assert out[0]["adesso"] == sostituzioni.OPEN_TO_ALL and out[0]["campo"] == "m_flFogAmount"
    bug = "game/core/tools/bugreporter/config.txt"
    out = sostituzioni.find(bug, hunks('''@@ -1,3 +1,3 @@
 	{
-		"product"		"HLX"
+		"product"		"Zeta"
 	}
'''))[0]
    assert (out[0]["prima"], out[0]["adesso"], out[0]["chiave"]) == ("HLX", "Zeta", "product")
    # la stessa riga solo spostata più in basso
    assert sostituzioni.find(bug, hunks('''@@ -1,4 +1,4 @@
-		"component"		"hlx"
+		"component"		"zeta"
 		"component"		"other"
+		"component"		"hlx"
'''))[0] == []


def test_gone_from_every_game_warns_once(tmp_path):
    cfg, db = make(tmp_path)
    t = lambda key, status: {"key": key, "label": key, "first": "2026-01-01", "status": status, "detail": "tolta il 2026-12-03"}
    n = Rec()
    assert sostituzioni.watch_gone(cfg, db, [n], {"traces": [t("hlx_a", "sparita"), t("hlx_b", "presente")]}) == []   # impara
    reg = {"traces": [t("hlx_a", "sparita"), t("hlx_b", "sparita")]}
    assert sostituzioni.watch_gone(cfg, db, [Rec(ok=False)], reg) == []             # non inviato: si riprova
    assert sostituzioni.watch_gone(cfg, db, [n], reg) == ["hlx_b"]
    assert len(n.sent) == 1 and "hlx_b" in n.sent[0][1] and "hlx_a" not in n.sent[0][1]
    assert sostituzioni.watch_gone(cfg, db, [n], reg) == []
    db.close()


GAMEINFO = '''"GameInfo"
{
	ToolsEnvironment
	{
		"features"	"animgraph"
	}

	Features
	{
		"ParticleFogOfWarTint" "1" // solo Dota
		"Spenta" "0"
		// "Commentata" "1"
	}
}
'''


def test_declared_features():
    assert funzioni.declared(GAMEINFO) == {"ParticleFogOfWarTint"}
    assert funzioni.declared('ToolsEnvironment\n{\n\t"features"\t"cs2;modelconfig"\n}\n') is None


def repo(root, gamedir, schema, gameinfo, dll=""):
    for path, text in ((f"DumpSource2/schemas/particles/A.h", schema), (f"game/{gamedir}/gameinfo.gi", gameinfo),
                       ("game/bin/win64/particles_strings.txt", dll)):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")

    def git(args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, capture_output=True)
    if not (root / ".git").exists():
        git(["init", "-q"])
    git(["add", "-A"])
    git(["commit", "-qm", "x"])
    return git


def field(feature, name):
    return f"\t// MPropertySuppressExpr = \"!gameinfofeature( '{feature}' )\"\n\tbool {name};\n"


def test_who_owns_a_feature(tmp_path):
    cfg, db = make(tmp_path)
    sostituzioni.remember_before(db, {"GPUParticles": "mod != hlx", "Water": "mod != csgo && mod != hlx"})
    schema = "class A\n{\n" + field("GPUParticles", "m_bGpu") + field("Water", "m_bWater") + field("Fog", "m_bFog") + "};\n"
    features = lambda *names: "Features\n{\n" + "".join(f'\t"{n}" "1"\n' for n in names) + "}\n"
    old = 'ToolsEnvironment\n{\n\t"features"\t"cs2"\n}\n'

    def scan(cs2, dota, deadlock, extra=""):
        for g, d, gi in (("cs2", "csgo", cs2), ("dota2", "dota", dota), ("deadlock", "citadel", deadlock)):
            funzioni.collect(db, g, d, repo(tmp_path / g, d, schema + extra, gi, "Features/SoloNelProgramma\nfeatures\n"))
        return {o["nome"]: o["tipo"] for o in funzioni.owners(db)}
    kinds = scan(old, features("Fog"), old)
    assert kinds == {"GPUParticles": "hlx", "Water": "hlx_e_altri", "Fog": "dichiarata", "SoloNelProgramma": "da_capire"}
    assert funzioni.finish(cfg, db) == []                       # la prima volta impara
    # una funzione mai vista, con gli elenchi di CS2 e Deadlock che mancano: si dice, ma non è un avviso forte
    scan(old, features("Fog"), old, "class B\n{\n" + field("Nebbia", "m_bN") + "};\n")
    out = funzioni.finish(cfg, db)
    assert [(f.keywords, f.score) for f in out] == [(["funzione_nuova"], 50)] and "«Nebbia»" in out[0].text
    # tutti e tre hanno l'elenco e nessuno la dichiara: avviso, una volta sola. CS2 dichiara Water
    kinds = scan(features("Water"), features("Fog"), features("Altro"), "class B\n{\n" + field("Nebbia", "m_bN") + "};\n")
    assert kinds["Nebbia"] == "nessuno" and kinds["Water"] == "dichiarata" and kinds["GPUParticles"] == "hlx"
    out = funzioni.finish(cfg, db)
    assert {f.text.split("»")[0].split("«")[1] for f in out} == {"Nebbia", "SoloNelProgramma"}
    assert all(f.keywords == ["funzione_senza_gioco"] and f.score == 100 and f.is_new for f in out)
    assert funzioni.finish(cfg, db) == []
    assert json.loads(db.get_state(funzioni.STATE_SEEN))["Nebbia"] == "nessuno"
    db.close()
