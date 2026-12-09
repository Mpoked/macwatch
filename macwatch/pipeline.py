"""Jeden průchod: sběr ze zdrojů, uložení, posouzení a upozornění."""

from __future__ import annotations

import dataclasses
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from macwatch import privacy
from macwatch.config import AppConfig
from macwatch.db import Database
from macwatch.geo import Gazetteer, Place, estimate_travel
from macwatch.market import ReferenceBook, reference_book
from macwatch.models import Assessment, RawListing, Specs, Verdict
from macwatch.notify import SOURCE_NAMES, build_embed, thumb_url
from macwatch.parsing import normalize, parse_price_czk, parse_specs, passes_prefilter
from macwatch.pricing import assess
from macwatch.sources.base import ListingGone, Source

log = logging.getLogger(__name__)


class Notifier(Protocol):
    def send(self, embed: dict[str, Any], content: str | None = None) -> bool: ...


@dataclass(slots=True)
class Finding:
    item: RawListing
    price_czk: int | None
    specs: Specs
    assessment: Assessment
    alerted: bool = False


@dataclass(slots=True)
class RunStats:
    items_seen: int = 0
    items_new: int = 0
    details_fetched: int = 0
    alerts_sent: int = 0
    errors: list[str] = field(default_factory=list)


def price_changed(old_czk: int | None, old_raw: str, new_czk: int | None, new_raw: str) -> bool:
    """RSS píše ``17 399``, detail ``17 399 Kč``. To není změna ceny."""
    if old_czk is not None or new_czk is not None:
        return old_czk != new_czk
    return normalize(old_raw) != normalize(new_raw)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def row_to_item(row: sqlite3.Row) -> RawListing:
    return RawListing(
        source=row["source"], source_id=row["source_id"], url=row["url"], title=row["title"],
        price_raw=row["price_raw"], body=row["body"], body_complete=bool(row["body_complete"]),
        fetched_at=datetime.fromisoformat(row["last_seen"]), category=row["category"],
        locality=row["locality"], postal_code=row["postal_code"],
        reserved=row["status"] == "reserved", image_url=row["image_url"])


def needs_check(item: RawListing, price: int | None, specs: Specs, assessment: Assessment, min_price: int) -> bool:
    """MacBook bez čipu v titulku a bez popisu: nevíme, jestli je to M1, nebo Intel. Ať se na něj člověk podívá.

    Levnější kus je skoro jistě příslušenství nebo díl.
    """
    return (assessment.verdict == Verdict.MIMO and specs.reason == "čip neuveden" and specs.family is not None
            and not item.body and (specs.year is None or specs.year >= 2020)
            and price is not None and price >= min_price)


class Pipeline:
    def __init__(self, cfg: AppConfig, db: Database, notifier: Notifier | None, *,
                 clock: Callable[[], datetime] = _utcnow, max_details: int | None = None,
                 gazetteer: Gazetteer | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self._now = clock
        self.max_details = max_details
        self.gazetteer = gazetteer
        self.book: ReferenceBook | None = None
        self.home: Place | None = None
        self._notices: dict[str, str | None] = {}  # poslední ohlášený problém zdroje
        self.refresh()

    def refresh(self, cfg: AppConfig | None = None) -> None:
        """Načte nové nastavení, spočítá referenční ceny z dat a domovské místo."""
        if cfg is not None:
            self.cfg = cfg
        self.book = reference_book(self.db.conn, self.cfg.market, self.cfg.pricing, self._now())
        self.home = None
        if self.gazetteer and self.cfg.travel.enabled and self.cfg.travel.home_psc:
            self.home = self.gazetteer.by_postal_code(self.cfg.travel.home_psc)
            if self.home is None:
                log.warning("domovské PSČ %s nenalezeno, vzdálenost se nepočítá",
                            self.cfg.travel.home_psc)

    def evaluate(self, item: RawListing, price: int | None) -> tuple[Specs, Assessment]:
        specs = parse_specs(item.title, item.body, self.cfg.parsing)
        travel = None
        if self.home and self.gazetteer:
            place = self.gazetteer.locate(item.postal_code, item.locality)
            travel = estimate_travel(self.cfg.travel, self.home, place)
        assessment = assess(item.source, price, specs, self.cfg.pricing, self.book, travel)
        if needs_check(item, price, specs, assessment, self.cfg.pricing.suspicious_below_czk):
            assessment = dataclasses.replace(
                assessment, verdict=Verdict.OVERIT, notes=("čip neuveden, inzerát má jen titulek",))
        if self.home and travel is None and assessment.should_alert:
            # obec mimo český seznam je skoro vždy zahraničí (Vídeň, Bratislava), tam se nejezdí
            assessment = dataclasses.replace(
                assessment, should_alert=False, notes=(*assessment.notes, "poloha nenalezena, nejspíš zahraničí"))
        return specs, assessment

    def run_source(self, source: Source) -> tuple[list[Finding], RunStats]:
        stats = RunStats()
        findings: list[Finding] = []
        run_id = self.db.start_run(source.name, self._now())
        budget = self.max_details if self.max_details is not None else \
            getattr(getattr(source, "cfg", None), "max_details_per_poll", 25)
        try:
            for item in source.poll():
                stats.items_seen += 1
                if not passes_prefilter(item.title, self.cfg.parsing):
                    continue
                try:
                    finding = self._process(source, item, stats, budget)
                except ListingGone:
                    log.info("inzerát zmizel dřív, než jsme stáhli detail: %s", item.url)
                    continue
                except Exception as exc:  # jeden vadný inzerát nesmí shodit celý průchod
                    log.exception("chyba při zpracování %s", item.url)
                    stats.errors.append(f"{item.url}: {exc}")
                    continue
                if finding:
                    findings.append(finding)
            self._report_health(source)
        except Exception as exc:
            log.exception("zdroj %s selhal", source.name)
            stats.errors.append(f"{source.name}: {exc}")
        finally:
            self.db.finish_run(
                run_id, self._now(), items_seen=stats.items_seen, items_new=stats.items_new,
                details_fetched=stats.details_fetched, alerts_sent=stats.alerts_sent,
                errors=len(stats.errors), error_text="\n".join(stats.errors)[:4000] or None)
        log.info("%s: %d položek, %d nových, %d detailů, %d upozornění, %d chyb",
                 source.name, stats.items_seen, stats.items_new, stats.details_fetched,
                 stats.alerts_sent, len(stats.errors))
        return findings, stats

    def _process(self, source: Source, item: RawListing, stats: RunStats,
                 budget: int) -> Finding | None:
        now = self._now()
        item = privacy.redact(item)
        row = self.db.get_listing(item.key)
        price = parse_price_czk(item.price_raw)

        if row is None:
            stats.items_new += 1
            self.db.insert_listing(item, price, now)
            complete = item.body_complete
            alerted = False
        else:
            if price_changed(row["price_czk"], row["price_raw"], price, item.price_raw):
                log.info("změna ceny %s: %s -> %s", item.url, row["price_raw"], item.price_raw)
                self.db.update_price(item.key, price, item.price_raw, now)
            else:
                self.db.touch(item.key, now)
                price = row["price_czk"]
            complete = bool(row["body_complete"])
            alerted = row["alerted_at"] is not None
            # RSS nese zkrácený text, uložený plný text z detailu je lepší
            item = dataclasses.replace(item, title=row["title"], body=row["body"],
                                       body_complete=complete, locality=row["locality"] or item.locality,
                                       postal_code=row["postal_code"])

        if source.supports_enrich and not complete:
            if stats.details_fetched < budget:
                stats.details_fetched += 1
                try:
                    item = privacy.redact(source.enrich(item))
                except ListingGone:
                    self.db.mark_gone(item.key, now, "smazán před stažením detailu")
                    raise
                self.db.update_content(item, now)
                detail_price = parse_price_czk(item.price_raw)
                stored = self.db.get_listing(item.key)
                if price_changed(stored["price_czk"], stored["price_raw"],
                                 detail_price, item.price_raw):
                    self.db.update_price(item.key, detail_price, item.price_raw, now)
                price = detail_price
            else:
                log.debug("rozpočet detailů vyčerpán, %s počká na další průchod", item.url)

        self.db.set_status(item.key, "reserved" if item.reserved else None, item.published_at, item.image_url)
        if item.sold:
            # prodaný kus je nejlepší tržní vzorek: zmizel s touto cenou
            self.db.mark_gone(item.key, now, "prodáno")
        finding = self._assess_and_alert(item, price, source.supports_enrich, alerted, stats, now)
        verdict, blocked = finding.assessment.verdict, not finding.assessment.should_alert
        if row is None and blocked and verdict in (Verdict.KOUPIT, Verdict.KOUPIT_S_RIZIKEM):
            log.info("výhodný, ale nepingám (%s): %s", ", ".join(finding.assessment.notes), item.url)
        return finding

    def _assess_and_alert(self, item: RawListing, price: int | None, supports_enrich: bool,
                          alerted: bool, stats: RunStats, now: datetime) -> Finding:
        specs, assessment = self.evaluate(item, price)
        fresh_since, dropped = self.db.freshness(item.key)
        assessment = self._demote_stale(assessment, fresh_since, now)
        self.db.save_assessment(item.key, specs, assessment, now)
        assessment = dataclasses.replace(assessment, fresh_since=fresh_since, price_dropped=dropped)
        finding = Finding(item, price, specs, assessment)
        # bez plného textu nevíme o červených vlajkách, s upozorněním se počká
        ready = item.body_complete or not supports_enrich
        if item.sold or item.reserved:
            ready = False  # prodaný nebo rezervovaný kus nemá smysl pingat
        if assessment.should_alert and ready and not alerted and price is not None:
            if not dropped and self.db.get_listing(item.key)["published_at"] is None:
                # Facebook u karet donačtených scrollem datum neposílá. Bez něj by se jako čerstvý
                # tvářil každý starý inzerát, který jsme právě poprvé uviděli.
                log.info("výhodný, ale neznámé datum vložení, nepingám: %s", item.url)
            elif self._too_old(fresh_since, now):
                log.info("výhodný, ale starší než %s h, nepingám: %s", self.cfg.pricing.alert_max_age_hours,
                         item.url)
            else:
                finding.alerted = self._alert(finding, stats)
        return finding

    def _demote_stale(self, assessment: Assessment, fresh_since: datetime | None, now: datetime) -> Assessment:
        """Výhodný kus, který se za tu cenu dlouho neprodal, nejspíš výhodný není: jen SLEDOVAT."""
        limit = self.cfg.pricing.stale_after_days
        if not limit or fresh_since is None or assessment.verdict not in (Verdict.KOUPIT, Verdict.KOUPIT_S_RIZIKEM):
            return assessment
        if fresh_since.tzinfo is None:
            fresh_since = fresh_since.replace(tzinfo=timezone.utc)
        days = (now - fresh_since).days
        if days < limit:
            return assessment
        return dataclasses.replace(assessment, verdict=Verdict.SLEDOVAT, should_alert=False,
                                   notes=(*assessment.notes, f"visí {days} dní bez prodeje"))

    def _too_old(self, fresh_since: datetime | None, now: datetime) -> bool:
        limit = self.cfg.pricing.alert_max_age_hours
        if not limit or fresh_since is None:
            return False
        if fresh_since.tzinfo is None:
            fresh_since = fresh_since.replace(tzinfo=timezone.utc)
        return (now - fresh_since).total_seconds() > limit * 3600

    def reassess(self, key: tuple[str, str], supports_enrich: bool, stats: RunStats) -> Finding | None:
        """Znovu posoudí uložený inzerát, třeba po zlevnění zjištěném při kontrole cyklu."""
        row = self.db.get_listing(key)
        if row is None:
            return None
        return self._assess_and_alert(row_to_item(row), row["price_czk"], supports_enrich,
                                      row["alerted_at"] is not None, stats, self._now())

    def enrich_backlog(self, source: Source, budget: int) -> RunStats:
        """Postupně stáhne detaily inzerátů přidaných z výpisu hledání, nejnovější první."""
        stats = RunStats()
        if budget <= 0 or not source.supports_enrich:
            return stats
        for row in self.db.detail_backlog(source.name, budget):
            item = row_to_item(row)
            now = self._now()
            stats.details_fetched += 1
            try:
                item = privacy.redact(source.enrich(item))
            except ListingGone:
                self.db.mark_gone(item.key, now, "zmizel")
                continue
            except Exception as exc:
                log.warning("detail %s nešel přečíst: %s", item.url, exc)
                self.db.set_detail_status(item.key, "error")
                stats.errors.append(f"{item.url}: {exc}")
                continue
            self.db.update_content(item, now)
            price = parse_price_czk(item.price_raw)
            if price_changed(row["price_czk"], row["price_raw"], price, item.price_raw):
                self.db.update_price(item.key, price, item.price_raw, now)
            self._assess_and_alert(item, price, True, row["alerted_at"] is not None, stats, now)
        if stats.details_fetched:
            log.info("%s: dostaženo %d detailů z výpisu hledání", source.name, stats.details_fetched)
        return stats

    def reassess_active(self, enrich_sources: set[str]) -> RunStats:
        """Přepočítá posouzení všech aktivních inzerátů.

        Projeví se tak nové nastavení, nová referenční cena i naměřené ceny z trhu.
        Kus, který se díky tomu nově vyplatí, dostane upozornění.
        """
        stats = RunStats()
        rows = self.db.conn.execute("SELECT * FROM listings WHERE gone_at IS NULL").fetchall()
        for row in rows:
            try:
                self._assess_and_alert(row_to_item(row), row["price_czk"], row["source"] in enrich_sources,
                                       row["alerted_at"] is not None, stats, self._now())
            except Exception as exc:
                log.exception("přepočet %s selhal", row["url"])
                stats.errors.append(f"{row['url']}: {exc}")
        log.debug("přepočteno %d aktivních inzerátů, %d upozornění", len(rows), stats.alerts_sent)
        return stats

    def _report_health(self, source: Source) -> None:
        """Problém zdroje (třeba vypršelé přihlášení) pošle na Discord jednou, znovu až po nápravě."""
        check = getattr(source, "health_notice", None)
        notice = check() if check else None
        if notice == self._notices.get(source.name):
            return
        if notice is None:
            log.info("%s: problém se zdrojem pominul", source.name)
        else:
            log.warning("%s: %s", source.name, notice)
            embed = {"title": f"{SOURCE_NAMES.get(source.name, source.name)}: potřebuje zásah",
                     "description": notice, "color": 0xE67E22}
            if self.notifier is not None and not self.notifier.send(embed):
                return  # zkusí se znovu při dalším průchodu
        self._notices[source.name] = notice

    def _alert(self, finding: Finding, stats: RunStats) -> bool:
        if self.notifier is None:
            return False
        hot_limit = self.cfg.pricing.hot_profit_czk
        hot = bool(hot_limit) and (finding.assessment.est_profit_czk or 0) >= hot_limit
        embed = build_embed(source=finding.item.source, url=finding.item.url,
                            price_czk=finding.price_czk or 0, specs=finding.specs,
                            assessment=finding.assessment, now=self._now(), hot=hot,
                            # Discordu původní odkaz, zmenšovací adresa Sbazaru má v URL znak |
                            thumbnail=finding.item.image_url or thumb_url(
                                finding.item.source, finding.item.source_id, None))
        if self.notifier.send(embed, "@here 🔥" if hot else None):
            self.db.mark_alerted(finding.item.key, self._now())
            stats.alerts_sent += 1
            return True
        stats.errors.append(f"upozornění se nepodařilo odeslat: {finding.item.url}")
        return False
