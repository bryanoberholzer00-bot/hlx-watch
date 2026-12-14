"""Orchestrazione: sorgenti -> analisi -> storage -> deduplica -> notifiche."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

from hlxwatch.config import Config
from hlxwatch.models import Finding
from hlxwatch.notifiers import load_notifiers, notify_findings
from hlxwatch.sources import (FullScanSource, GitHubTrackingSource, LocalFilesSource, SteamNewAppsSource,
                              SteamPicsSource)
from hlxwatch.storage import Database
from hlxwatch.storage.db import iso, utcnow

log = logging.getLogger(__name__)
ALL_SOURCES = ("discovery", "valve", "certs", "domains", "hardware", "achievements", "structure", "github", "summaries", "news", "steam", "local", "fullscan")
SILENT_CHANGE_TYPES = ("baseline", "present")   # registrati senza avvisi (stato iniziale)


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    alerts: list[Finding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    status: dict = field(default_factory=dict)       # fonte -> None se ok, altrimenti l'errore

    @property
    def all_failed(self) -> bool:
        """Vero solo se ogni fonte provata è fallita: è il caso in cui il run va segnato come fallito."""
        return bool(self.status) and all(v is not None for v in self.status.values())


class Pipeline:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.github = GitHubTrackingSource(cfg, db)
        self.steam = SteamPicsSource(cfg, db)
        self.steam_apps = SteamNewAppsSource(cfg, db, self.steam)
        self.local = LocalFilesSource(cfg, db)
        self.full = FullScanSource(cfg, db)
        from hlxwatch.sources.discovery import RepoDiscovery
        self.discovery = RepoDiscovery(cfg, db, self.github.client)
        from hlxwatch.sources.valve_github import ValveGitHubSource
        self.valve = ValveGitHubSource(cfg, db, self.github.client)
        from hlxwatch.sources.valve_certs import ValveCertsSource
        self.certs = ValveCertsSource(cfg, db)
        from hlxwatch.sources.domains import DomainsSource
        self.domains = DomainsSource(cfg, db)
        from hlxwatch.sources.hardware_ids import HardwareIdsSource
        self.hardware = HardwareIdsSource(cfg, db, self.github.client)
        from hlxwatch.sources.hardware_valve import FccIdsSource, SteamOSPackagesSource, SteamworksDocsSource
        self.steamos = SteamOSPackagesSource(cfg, db)
        self.fcc = FccIdsSource(cfg, db)
        self.steamworks = SteamworksDocsSource(cfg, db)
        from hlxwatch.sources.achievements import AchievementsSource
        self.achievements = AchievementsSource(cfg, db)
        from hlxwatch.sources.structure import StructureWatch
        self.structure = StructureWatch(cfg, db, self.github.client)
        from hlxwatch.sources.summaries import CommitSummaries
        self.summaries = CommitSummaries(cfg, db, self.github.client)
        from hlxwatch.sources.steam_news import SteamNewsSource
        self.news = SteamNewsSource(cfg, db)
        self.notifiers = load_notifiers(cfg)
        from hlxwatch.health import Health
        self.health = Health(cfg, db, self.notifiers)
        from hlxwatch.revisione import load
        load(db)                                       # correzioni approvate dalla revisione settimanale

    def select_alerts(self, findings: Iterable[Finding]) -> list[Finding]:
        from hlxwatch import noise
        min_score = int(self.cfg.get("general.notify_min_score", 50))
        active = noise.rules(self.db)                  # tipi di voce silenziati con il pulsante 👎 su Telegram
        from hlxwatch.revisione import corrections
        active = {**active, **corrections(self.db)["silenzi"]}   # e quelli approvati nella revisione settimanale
        from hlxwatch.livelli import half_life_post
        out: list[Finding] = []
        for f in findings:
            # un post ufficiale su un Half-Life passa anche con pochi punti (hlxwatch/livelli.py)
            if not (f.is_new and (f.score >= min_score or half_life_post(f)) and f.change_type not in SILENT_CHANGE_TYPES):
                continue
            if noise.muted(f, active):
                log.info("Avviso non mandato (tipo silenziato con 👎): %s %s", f.game, (f.token or f.text)[:80])
                continue
            out.append(f)
        return out

    def run_scan(self, *, sources: Iterable[str] = ALL_SOURCES, notify: bool = True,
                 github_since: datetime | None = None, repos: list[str] | None = None,
                 max_commits: int | None = None, heading: str | None = None,
                 force_full: bool = False) -> ScanResult:
        sources = tuple(sources)
        started = time.time()
        result = ScanResult()
        log.info("=== Scansione avviata (sorgenti: %s) ===", ", ".join(sources))
        if notify:
            from hlxwatch import noise
            noise.refresh(self.cfg, self.db)            # voti 👎 dal bot: quali tipi di voce non avvisano più
            try:                                        # proposte della revisione approvate con ✅ su Telegram
                from hlxwatch.revisione import apply_decisions, undo_silences
                undo_silences(self.cfg, self.db)       # silenzi approvati e poi tolti a mano nel config
                apply_decisions(self.cfg, self.db, self.notifiers)
            except Exception:
                log.exception("Proposte della revisione: scelte non applicate")

        status: dict[str, str | None] = result.status      # fonte -> None se ok, altrimenti il primo errore

        if "discovery" in sources:
            try:
                result.findings += self.discovery.run()
                status["discovery"] = None
            except Exception as exc:
                log.exception("Scoperta dei repository fallita")
                result.errors.append(f"discovery: {exc}")
                status["discovery"] = str(exc)

        if "valve" in sources and self.valve.enabled:
            try:
                result.findings += self.valve.run()
                status["valve_github"] = self.valve.errors[0] if self.valve.errors else None
                result.errors += [f"valve_github: {e}" for e in self.valve.errors]
            except Exception as exc:
                log.exception("Lettura dei repository di Valve fallita")
                result.errors.append(f"valve_github: {exc}")
                status["valve_github"] = str(exc)

        if "certs" in sources and self.certs.enabled:
            try:
                result.findings += self.certs.run()
                status["valve_certs"] = self.certs.errors[0] if self.certs.errors else None
                result.errors += [f"valve_certs: {e}" for e in self.certs.errors]
            except Exception as exc:
                log.exception("Lettura dei certificati di Valve fallita")
                result.errors.append(f"valve_certs: {exc}")
                status["valve_certs"] = str(exc)

        # fonti piccole con lo stesso schema: run() con il loro intervallo, errori parziali in .errors
        for key, label, src in (("domains", "domains", self.domains), ("hardware", "hardware_ids", self.hardware),
                                ("hardware", "steamos_packages", self.steamos), ("hardware", "fcc", self.fcc),
                                ("hardware", "steamworks_docs", self.steamworks),
                                ("achievements", "achievements", self.achievements)):
            if key not in sources or not src.enabled:
                continue
            try:
                result.findings += src.run()
                status[label] = src.errors[0] if src.errors else None
                result.errors += [f"{label}: {e}" for e in src.errors]
            except Exception as exc:
                log.exception("Fonte %s fallita", label)
                result.errors.append(f"{label}: {exc}")
                status[label] = str(exc)

        if "structure" in sources:
            try:
                result.findings += self.structure.run()
                status["structure"] = None
            except Exception as exc:
                log.exception("Controllo della struttura dei repository fallito")
                result.errors.append(f"structure: {exc}")
                status["structure"] = str(exc)

        if "github" in sources:
            try:
                result.findings += self.github.run(since=github_since, repos=repos, max_commits=max_commits)
                try:
                    self.github.backfill_renames()      # una volta sola; le voci sono retrodatate, niente notifiche
                    from hlxwatch import sostituzioni
                    from hlxwatch.repos import tracked_repos
                    sostituzioni.backfill(self.db, self.github.client,
                                          {r["name"]: r["repo"] for r in tracked_repos(self.cfg, self.db)}, self.github.rename_score)
                except Exception:
                    log.exception("Recupero delle rinomine passate fallito, si riprova al prossimo run")
                errs = getattr(self.github, "errors", [])
                result.errors += [f"github: {e}" for e in errs]
                status["github"] = errs[0] if errs else None
            except Exception as exc:
                log.exception("Sorgente GitHub fallita")
                result.errors.append(f"github: {exc}")
                status["github"] = str(exc)

        if "summaries" in sources:
            try:
                result.findings += self.summaries.run()
                status["summaries"] = None
            except Exception as exc:
                log.exception("Lettura dei riassunti di SteamTracking fallita")
                result.errors.append(f"summaries: {exc}")
                status["summaries"] = str(exc)

        if "news" in sources:
            try:
                result.findings += self.news.run()
                status["steam_news"] = self.news.errors[0] if self.news.errors else None
                result.errors += [f"steam_news: {e}" for e in self.news.errors]
            except Exception as exc:
                log.exception("Lettura dei post ufficiali di Steam fallita")
                result.errors.append(f"steam_news: {exc}")
                status["steam_news"] = str(exc)

        if "steam" in sources and self.cfg.get("steam.enabled", True):
            changed: list[int] = []
            try:
                steam_findings, changed = self.steam.run()
                result.findings += steam_findings
                status["steam_pics"] = getattr(self.steam, "last_error", None)
                if status["steam_pics"]:
                    result.errors.append(f"steam_pics: {status['steam_pics']}")
            except Exception as exc:
                log.exception("Sorgente Steam PICS fallita")
                result.errors.append(f"steam_pics: {exc}")
                status["steam_pics"] = str(exc)
            try:
                result.findings += self.steam_apps.run(changed)
                status["steam_apps"] = None
            except Exception as exc:
                log.exception("Rilevamento nuove app Steam fallito")
                result.errors.append(f"steam_apps: {exc}")
                status["steam_apps"] = str(exc)

        if "local" in sources:
            try:
                result.findings += self.local.run()
            except Exception as exc:
                log.exception("Sorgente file locali fallita")
                result.errors.append(f"local: {exc}")

        if "fullscan" in sources:
            try:
                result.findings += self.full.run(force=force_full, repos=repos)
                errs = getattr(self.full, "errors", [])
                result.errors += [f"fullscan: {e}" for e in errs]
                status["fullscan"] = errs[0] if errs else None
            except Exception as exc:
                log.exception("Scansione completa fallita")
                result.errors.append(f"fullscan: {exc}")
                status["fullscan"] = str(exc)
            try:
                from hlxwatch.sources.first_seen import FirstSeenResolver
                FirstSeenResolver(self.cfg, self.db, client=self.github.client).run()
                status["first_seen"] = None
            except Exception as exc:
                log.exception("Ricerca della prima comparsa fallita")
                result.errors.append(f"first_seen: {exc}")
                status["first_seen"] = str(exc)

        # tre livelli (hlxwatch/livelli.py): subito solo ciò che riguarda HLX o è una cosa nuova di Valve; il resto va nel
        # report del mattino (da leggere con calma, o solo contato se si sa già di chi è)
        from hlxwatch import livelli
        result.alerts, later = livelli.split(self.cfg, self.select_alerts(result.findings))
        if later:
            log.info("%d voci nel riassunto del giorno invece che in un avviso", len(later))
        if notify and self.notifiers:
            # build: una riga "cosa cambia" dal commit di SteamTracking (o un messaggio dopo, se il commit è in ritardo)
            try:
                from hlxwatch.build_notes import BuildNotes
                notes = BuildNotes(self.cfg, self.db, self.github.client)
                notes.annotate(result.alerts)
                notes.followups(self.notifiers)
            except Exception:
                log.exception("Spiegazione delle build non riuscita")
            try:                           # tracce HLX: il link alla loro scheda sul sito
                from hlxwatch.reports.schede import annotate_cards
                annotate_cards(self.cfg, self.db, result.alerts)
            except Exception:
                log.exception("Link alle schede negli avvisi non riusciti")
            try:                           # tracce HLX: la prima in un sistema nuovo (interfaccia, testi...) lo dice
                from hlxwatch.sistemi import annotate_new_systems
                annotate_new_systems(self.cfg, self.db, result.alerts)
            except Exception:
                log.exception("Controllo dei sistemi nuovi negli avvisi non riuscito")
        sent = False
        if result.alerts:
            if notify and self.notifiers:
                from hlxwatch.announcement import announcement_heading
                sent = notify_findings(self.notifiers, result.alerts, self.cfg,
                                       heading or announcement_heading(result.alerts)
                                       or f"HLX Watch: {len(result.alerts)} novità da controllare")
                if sent:
                    self.db.mark_notified(f.id for f in result.alerts if f.id is not None)
                    try:                   # pagella degli avvisi: ogni avviso mandato si annota e si giudica dopo
                        from hlxwatch.pagella_avvisi import record
                        record(self.db, result.alerts)
                    except Exception:
                        log.exception("Pagella degli avvisi: annotazione non riuscita")
                status["notify"] = None if sent else "invio a Telegram/Discord non riuscito"
            elif notify:
                log.info("%d voci supererebbero la soglia ma nessun notificatore è configurato", len(result.alerts))
            for finding in sorted(result.alerts, key=lambda f: f.score, reverse=True)[:15]:
                log.info("  [%3d] %-9s %-12s %s  (%s)", finding.score, finding.game, finding.change_type,
                         (finding.token or finding.text)[:70], finding.file_path[:60])
        # Bluesky: solo nei giri normali (non backfill o scansione completa), solo voci già mandate su Telegram e la
        # serata vera di un evento. Separato dai notificatori: un errore qui non tocca gli avvisi né il giro.
        if notify and heading is None:
            try:
                from hlxwatch import bluesky
                out = bluesky.publish(self.cfg, self.db, result.alerts if sent else [])
                if out.get("tentato"):
                    self.health.record("bluesky", not out.get("errore"), str(out.get("errore") or ""))
            except Exception:
                log.exception("Bluesky: pubblicazione non riuscita")

        self.db.set_state("last_scan_at", iso(utcnow()))
        # controllo di salute: un avviso dopo più fallimenti di fila, uno quando la fonte riparte
        if notify:
            try:
                for source, error in status.items():
                    self.health.record(source, error is None, error or "")
                if "github" in sources:
                    self.health.check_upstream()
                    self.health.check_format()
            except Exception:
                log.exception("Controllo di salute fallito")
        log.info("=== Scansione completata in %.0fs: %d voci, %d nuove sopra soglia, %d errori ===",
                 time.time() - started, len(result.findings), len(result.alerts), len(result.errors))
        return result
