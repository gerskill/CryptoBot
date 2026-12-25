"""Pipeline de scan : découverte -> enrichissement -> filtres -> scoring.

DEUX PHASES SÉPARÉES, et la séparation est structurante :

  `collect()`  — tout ce qui coûte un appel API. Une fois par cycle.
  `evaluate()` — filtres + scoring. CPU pur, aucune I/O, aucun effet de bord.

Le budget API est la contrainte du bot ; le filtrage de 25 candidats ne coûte
rien. Découpés ainsi, N stratégies peuvent juger le MÊME lot enrichi pour le
prix d'une seule collecte. `run_cycle()` reste le chemin mono-stratégie.

Corollaire à ne pas oublier : `evaluate()` ne touche plus au cache. Les effets
(surveiller, dé-surveiller, blacklister) sont retournés et appliqués par
l'appelant sur l'UNION des stratégies — sinon la dernière évaluée écrase les
décisions des autres.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional

from src.analysis.technical import PriceHistory
from src.apis.birdeye import BirdeyeAPI
from src.apis.dexscreener import DexScreenerAPI
from src.apis.gmgn import GmgnAPI
from src.apis.helius import HeliusAPI
from src.apis.rugcheck import RugCheckAPI
from src.apis.twitter import TwitterAPI
from src.core.cache import RUGPULL_BLACKLIST_HOURS, TokenCache
from src.core.journal import TradeJournal
from src.core.journal_rugcheck import JournalRejetsRugCheck
from src.core.models import Candidate, ScanResult
from src.core.params import ParamsStore
from src.core.scoring import score_candidates
from src.core.shadow import ShadowTracker
from src.core.wallet_scoreboard import score_wallets
from src.core.wallets import WalletRegistry

MAX_ENRICH_WORKERS = 5
AUDIT_TTL_SECONDS = 900  # un audit sécurité ne change pas toutes les 90s


@dataclass(frozen=True)
class CollectedBatch:
    """Le lot enrichi d'un cycle, partagé par toutes les stratégies."""

    enriched: tuple[Candidate, ...] = ()
    scanned_count: int = 0
    cached_skipped: int = 0
    duration_sec: float = 0.0
    # Verdicts de SÉCURITÉ (RugCheck), pas de stratégie : un honeypot l'est
    # pour tout le monde. À bannir une fois, sans qu'aucune stratégie ne
    # puisse débannir.
    blacklist: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ArmEvaluation:
    """Le verdict d'UNE stratégie sur un lot. Aucun effet de bord appliqué."""

    result: ScanResult
    kept_addresses: frozenset[str] = frozenset()
    rejected_addresses: frozenset[str] = frozenset()
    # Adresses méritant une mesure sociale, par ordre de préférence.
    wishlist: tuple[str, ...] = ()
    social_served: int = 0


def _opt_float(value: Any) -> Optional[float]:
    """None reste None : une donnée absente ne doit jamais rejeter."""
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _premier(row: dict[str, Any], *noms: str) -> Any:
    """Première valeur non `None` parmi plusieurs noms de champ (le CLI GMGN renomme ses champs)."""
    for nom in noms:
        if row.get(nom) is not None:
            return row[nom]
    return None


def _opt_int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _opt_bool(value: Any) -> Optional[bool]:
    return bool(value) if value is not None else None


def _duration(hours: float) -> str:
    """Durée pour GMGN : suffixe obligatoire, un nombre nu est refusé."""
    if hours < 1:
        return f"{max(1, int(round(hours * 60)))}m"
    return f"{hours:g}h"


def gmgn_to_candidate(
    row: dict[str, Any], interval: str = "1h", chain: str = "solana"
) -> Optional[Candidate]:
    """Une ligne de `market trending` -> Candidate, sans appel supplémentaire.

    Ce classement porte déjà liquidité, holders, concentration top-10, autorités
    révoquées et compte de smart money. Un token qui échoue ici est écarté sans
    avoir coûté un seul appel Birdeye ou RugCheck.

    `rugcheck_score` reste None : c'est RugCheck qui fait autorité, et laisser
    None fait que le filtre ne rejette pas (invariant du pipeline) au lieu
    d'inventer une note.
    """
    address = row.get("address")
    if not address:
        return None

    created = row.get("creation_timestamp") or row.get("open_timestamp") or 0
    age_hours = (time.time() - created) / 3600 if created else 999.0
    liquidity = float(row.get("liquidity") or 0)
    volume = float(row.get("volume") or 0)
    top10 = row.get("top_10_holder_rate")
    smart = row.get("smart_degen_count")

    # `volume` porte l'intervalle DEMANDÉ, pas une fenêtre fixe. Le ranger
    # dans `volume_1h` quel que soit l'intervalle ferait comparer un volume
    # 5 min à un seuil horaire. Exception assumée : pour un token plus jeune
    # qu'une heure, son volume 5 min EST sa vie entière, donc c'est une borne
    # inférieure légitime de son volume 1 h.
    volumes: dict[str, float] = {}
    if interval in ("1m", "5m"):
        volumes["volume_5m"] = volume
        if age_hours < 1:
            volumes["volume_1h"] = volume
    elif interval == "24h":
        volumes["volume_24h"] = volume
    else:
        volumes["volume_1h"] = volume

    return Candidate(
        token_address=address,
        symbol=row.get("symbol") or "?",
        name=row.get("name") or "",
        chain=chain,
        url=f"https://gmgn.ai/sol/token/{address}",
        price_usd=float(row.get("price") or 0),
        liquidity_usd=liquidity,
        market_cap=float(row.get("market_cap") or 0),
        **volumes,
        age_hours=age_hours,
        volume_liquidity_ratio=volume / liquidity if liquidity else 0.0,
        price_change_5m=float(row.get("price_change_percent5m") or 0),
        price_change_1h=float(row.get("price_change_percent1h") or 0),
        buys_5m=int(row.get("buys") or 0),
        sells_5m=int(row.get("sells") or 0),
        holders=int(row["holder_count"]) if row.get("holder_count") is not None else None,
        holders_is_exact=row.get("holder_count") is not None,
        top10_holder_pct=float(top10) * 100 if top10 is not None else None,
        mint_authority_revoked=bool(row["renounced_mint"])
        if row.get("renounced_mint") is not None
        else None,
        freeze_authority_revoked=bool(row["renounced_freeze_account"])
        if row.get("renounced_freeze_account") is not None
        else None,
        smart_money_buys_30m=int(smart) if smart is not None else None,
        # --- Manipulation et réputation : gratuits, ils viennent du même appel
        swaps=_opt_int(row.get("swaps")),
        sniper_count=_opt_int(row.get("sniper_count")),
        bot_degen_count=_opt_int(row.get("bot_degen_count")),
        renowned_count=_opt_int(row.get("renowned_count")),
        bundler_rate=_opt_float(row.get("bundler_rate")),
        # GMGN renvoie ce signal sous `rat_trader_amount_rate` (doc gmgn-market), pas `insider_rate` :
        # jusqu'au 2026-11-21 le champ était vide sur 100 % des entrées et `max_insider_rate` ne
        # filtrait rien. On lit les deux noms, l'ancien d'abord si une version du CLI le renvoie.
        insider_rate=_opt_float(_premier(row, "insider_rate", "rat_trader_amount_rate")),
        entrapment_ratio=_opt_float(row.get("entrapment_ratio")),
        rug_ratio=_opt_float(row.get("rug_ratio")),
        is_wash_trading=_opt_bool(row.get("is_wash_trading")),
        bluechip_owner_pct=_opt_float(row.get("bluechip_owner_percentage")),
        burn_ratio=_opt_float(row.get("burn_ratio")),
        dev_token_burn_ratio=_opt_float(row.get("dev_token_burn_ratio")),
        creator_token_status=row.get("creator_token_status") or None,
        twitter_rename_count=_opt_int(row.get("twitter_rename_count")),
        twitter_create_token_count=_opt_int(row.get("twitter_create_token_count")),
        has_social=bool(
            row.get("twitter_username") or row.get("website") or row.get("telegram")
        ),
        launchpad=row.get("launchpad_platform") or row.get("launchpad") or None,
        initial_liquidity=_opt_float(row.get("initial_liquidity")),
        history_highest_market_cap=_opt_float(row.get("history_highest_market_cap")),
        price_change_1m=_opt_float(row.get("price_change_percent1m")),
        dexscreener_paid=bool(row.get("dexscr_ad") or row.get("dexscr_boost_fee")),
        manipulation_source="gmgn_trending" if any(
            row.get(k) is not None
            for k in ("bundler_rate", "insider_rate", "rat_trader_amount_rate", "sniper_count",
                      "entrapment_ratio")
        ) else None,
        raw=row,
    )


def discovery_envelope(filter_sets: list[dict[str, Any]]) -> dict[str, Any]:
    """Filtres de DÉCOUVERTE couvrant toutes les stratégies.

    `scan_new_meme_coins` filtre côté DexScreener : ce qu'il ne renvoie pas
    n'existe pour personne. L'enveloppe prend donc le plus laxiste de chaque
    borne — sauf `min_holders`, qui n'est PAS un filtre mais la profondeur de
    pagination Helius (`_enrich_one`). Une valeur trop basse rend un compte de
    holders sous-évalué, qu'une stratégie stricte rejetterait à tort : il faut
    le MAXIMUM. L'inversion est le piège de cette fonction.
    """
    sets = [f for f in filter_sets if f] or [{}]

    def loosest(key: str, default: Any, mode: str) -> Any:
        values = [f[key] for f in sets if f.get(key) is not None]
        if not values:
            return default
        return min(values) if mode == "min" else max(values)

    return {
        "min_liquidity_usd": min(f.get("min_liquidity_usd", 15000) for f in sets),
        "min_volume_1h": min(f.get("min_volume_1h", 8000) for f in sets),
        "max_age_hours": max(f.get("max_age_hours", 6) for f in sets),
        "min_age_hours": min(f.get("min_age_hours", 0.5) for f in sets),
        "min_holders": max(f.get("min_holders", 75) for f in sets),
        # Bornes envoyées au filtrage SERVEUR de GMGN. Toujours la plus lâche :
        # ce que le service ne renvoie pas n'existe pour aucun bras. Un `None`
        # partout signifie « aucun bras ne filtre là-dessus », donc pas de
        # contrainte envoyée.
        "min_swaps": loosest("min_swaps", None, "min"),
        "min_market_cap": loosest("min_market_cap", None, "min"),
        "max_bundler_rate": loosest("max_bundler_rate", None, "max"),
        "max_insider_rate": loosest("max_insider_rate", None, "max"),
        "max_top10_holder_rate": (
            max(f["max_top_wallet_concentration"] for f in sets
                if f.get("max_top_wallet_concentration") is not None) / 100
            if any(f.get("max_top_wallet_concentration") is not None for f in sets)
            else None
        ),
    }


# Champs que GMGN connaît et que DexScreener ne donne pas : sur un doublon, `_merge` les greffe sur la
# fiche DexScreener. Avant le 2026-11-21 seuls holders/concentration/smart money l'étaient, et les
# signaux de manipulation, déjà payés par l'appel de découverte, étaient jetés.
CHAMPS_GMGN_GREFFES = (
    "holders", "holders_is_exact", "top10_holder_pct",
    "mint_authority_revoked", "freeze_authority_revoked", "smart_money_buys_30m",
    "swaps", "sniper_count", "bot_degen_count", "renowned_count", "bundler_rate",
    "insider_rate", "entrapment_ratio", "rug_ratio", "is_wash_trading", "bluechip_owner_pct",
    "burn_ratio", "dev_token_burn_ratio", "creator_token_status", "twitter_rename_count",
    "twitter_create_token_count", "launchpad", "initial_liquidity",
    "history_highest_market_cap", "price_change_1m", "manipulation_source",
)
# Signaux de manipulation : un candidat qui n'en a AUCUN passe les filtres correspondants sans contrôle.
SIGNAUX_MANIPULATION = ("bundler_rate", "insider_rate", "sniper_count", "entrapment_ratio")
# Repli `gmgn token info` : 1 appel par token (cache 300 s). GMGN tient ~60 appels/min et sert
# déjà la découverte, le smart money et la concentration : 10 par cycle de 90 s laisse de la marge.
REPLI_MANIPULATION_MAX_PAR_CYCLE = 4  # réduit le 2026-11-22 : GMGN saturait (2 206 refus 429 au journal)


def manipulation_depuis_token_info(info: Any) -> dict[str, Any]:
    """Champs de `gmgn token info` qui correspondent aux signaux du classement `market trending`.

    Correspondance d'après la documentation GMGN (skill gmgn-token) : `stat.top_bundler_trader_percentage`
    ↔ `bundler_rate`, `stat.top_rat_trader_percentage` ↔ `insider_rate`,
    `stat.top_entrapment_trader_percentage` ↔ `entrapment_ratio`, `wallet_tags_stat.sniper_wallets`
    ↔ `sniper_count`. Même échelle 0-1 annoncée [À VÉRIFIER sur données réelles : la colonne
    `entry_manipulation_source` du journal permet de comparer les deux sources]. Réponse illisible :
    `{}`, jamais d'exception."""
    if not isinstance(info, dict):
        return {}
    stat = info.get("stat") if isinstance(info.get("stat"), dict) else {}
    tags = info.get("wallet_tags_stat") if isinstance(info.get("wallet_tags_stat"), dict) else {}
    brut = {
        "bundler_rate": _opt_float(stat.get("top_bundler_trader_percentage")),
        "insider_rate": _opt_float(stat.get("top_rat_trader_percentage")),
        "entrapment_ratio": _opt_float(stat.get("top_entrapment_trader_percentage")),
        "sniper_count": _opt_int(tags.get("sniper_wallets")),
        "bot_degen_count": _opt_int(stat.get("bot_degen_count")),
        "holders": _opt_int(info.get("holder_count", stat.get("holder_count"))),
    }
    return {k: v for k, v in brut.items() if v is not None}


# Données qu'un bras peut EXIGER (`filters.require_data`, ADR 022) : nom affiché → attribut de
# `Candidate`. Ce sont les mêmes noms que ceux mesurés par `src/core/sante_donnees.py`.
DONNEES_EXIGIBLES = {
    "holders": "holders",
    "bundlers": "bundler_rate",
    "insiders": "insider_rate",
    "snipers": "sniper_count",
    "entrapment": "entrapment_ratio",
    "smart_money": "smart_money_buys_30m",
}
# Noms inconnus déjà signalés : une faute de frappe dans une config ne doit pas inonder le journal.
_DONNEES_INCONNUES_SIGNALEES: set[str] = set()


class ScanPipeline:
    def __init__(
        self,
        params: ParamsStore,
        cache: TokenCache,
        dex: DexScreenerAPI,
        helius: HeliusAPI,
        rugcheck: RugCheckAPI,
        birdeye: Optional[BirdeyeAPI] = None,
        twitter: Optional[TwitterAPI] = None,
        gmgn: Optional[GmgnAPI] = None,
        history: Optional[PriceHistory] = None,
        wallets: Optional[WalletRegistry] = None,
        journal: Optional[TradeJournal] = None,
        shadow: Optional[ShadowTracker] = None,
    ):
        self.params = params
        self.cache = cache
        self.dex = dex
        self.helius = helius
        self.rugcheck = rugcheck
        self.birdeye = birdeye
        self.twitter = twitter
        self.gmgn = gmgn
        self.history = history or PriceHistory()
        self.wallets = wallets
        self.journal = journal
        self.shadow = shadow
        self._audit_cache: dict[str, tuple[float, dict]] = {}
        # Une ligne `[RugCheck] REJET {json}` par rejet, quel que soit `verbose`
        # (voir src/core/journal_rugcheck.py). Fenêtre = durée du cache d'audit.
        self.journal_rugcheck = JournalRejetsRugCheck(AUDIT_TTL_SECONDS)
        # Source `mature` (opt-in) : adresses issues du classement GMGN 24 h,
        # rafraîchies tous les `refresh_cycles` cycles seulement.
        self._mature_addresses: list[str] = []
        self._mature_calls = 0
        self._mature_cycles = 0

    # ------------------------------------------------------------ collecte

    def collect(self, envelope: Optional[dict[str, Any]] = None) -> CollectedBatch:
        """Découverte + enrichissement. TOUT le coût API du cycle est ici."""
        started = time.time()
        if envelope is None:
            envelope = discovery_envelope([self.params.get("filters", {})])
        scan_cfg = self.params.get("scan", {})
        watched = set(self.cache.watched())

        raw: list[Candidate] = []
        skipped_total = 0
        for chain in scan_cfg.get("chains", ["solana"]):
            candidates, skipped = self.dex.scan_new_meme_coins(
                chain=chain,
                min_liquidity=envelope["min_liquidity_usd"],
                min_volume_1h=envelope["min_volume_1h"],
                max_age_hours=envelope["max_age_hours"],
                min_age_hours=envelope["min_age_hours"],
                always_include=watched,
            )
            raw.extend(candidates)
            skipped_total += skipped

        raw = self._merge(raw, self._discover_gmgn(envelope, scan_cfg))

        scanned_count = len(raw)
        raw = self._trim(raw, watched, scan_cfg.get("max_candidates_enriched", 25))

        enriched = self._enrich_wallet_reliability(
            self._enrich_smart_money(self._repli_manipulation(self._enrich_all(raw, envelope)))
        )

        # Historique de prix sur TOUS les enrichis, pas seulement les retenus :
        # ça ne coûte rien, et une stratégie qui relâche un filtre trouve son
        # historique déjà chaud au lieu d'attendre trois cycles.
        self.history.record_all(enriched)
        self._purge_audit_cache()

        blacklist = tuple(
            (c.token_address, c.rejected_reason)
            for c in enriched
            if c.rejected_reason and "risque critique" in c.rejected_reason
        )

        return CollectedBatch(
            enriched=tuple(enriched),
            scanned_count=scanned_count,
            cached_skipped=skipped_total,
            duration_sec=round(time.time() - started, 2),
            blacklist=blacklist,
        )

    # ------------------------------------------------- collecte « mature »

    def collect_mature(self, filters: dict[str, Any], cfg: Optional[dict] = None) -> CollectedBatch:
        """Lot SÉPARÉ de tokens vieux et liquides (bras `mature_liquid`, 2026-10-11).

        POURQUOI. L'enveloppe de découverte plafonne l'âge à 24 h (bras le plus
        large : runner) et DexScreener /token-profiles ne liste que des tokens
        récents : aucun token de 24 h+ n'atteint le pipeline principal.
        L'élargir changerait le lot (25 enrichis max) de TOUS les bras.

        COÛT. 1 appel GMGN `market trending` (24 h, filtré serveur sur
        âge/liquidité) tous les `refresh_cycles` cycles, 1 appel DexScreener
        groupé par cycle pour les prix, enrichissement RugCheck/Helius en
        cache 15 min, au plus `max_candidates` tokens. Ne touche ni au cache
        de découverte, ni à la watchlist, ni à la blacklist partagés.
        """
        started = time.time()
        cfg = cfg or {}
        self._mature_cycles += 1
        refresh = max(1, int(cfg.get("refresh_cycles", 10)))
        limit = max(1, int(cfg.get("max_candidates", 15)))
        min_age = float(filters.get("min_age_hours") or 24)
        max_age = float(filters.get("max_age_hours") or 720)
        min_liq = float(filters.get("min_liquidity_usd") or 0)
        min_vol = float(filters.get("min_volume_1h") or 0)

        if (self._mature_cycles - 1) % refresh == 0 or not self._mature_addresses:
            if self.gmgn and self.gmgn.enabled:
                try:
                    rows = self.gmgn.market_trending(
                        interval=cfg.get("gmgn_interval", "24h"),
                        limit=int(cfg.get("gmgn_limit", 50)),
                        order_by=cfg.get("gmgn_order_by", "volume"),
                        min_liquidity=min_liq,
                        min_created=_duration(min_age),
                        max_created=_duration(max_age),
                        filters=cfg.get("gmgn_filters") or ["not_wash_trading"],
                    )
                    self._mature_calls += 1
                    addresses = []
                    for row in rows or []:
                        address = row.get("address") or row.get("token_address")
                        if address:
                            addresses.append(address)
                    if addresses:
                        self._mature_addresses = addresses
                except Exception as exc:  # une source opt-in ne casse jamais le cycle
                    print(f"[Mature] ⚠️ GMGN — {type(exc).__name__}")

        addresses = self._mature_addresses[:limit]
        raw = self.dex.candidates_for_tokens(
            addresses, min_liquidity=min_liq, min_volume_1h=min_vol,
            min_age_hours=min_age, max_age_hours=max_age,
        ) if addresses else []
        enriched = self._enrich_wallet_reliability(
            self._enrich_smart_money(self._enrich_all(raw, filters))
        )
        if self.history is not None:
            self.history.record_all(enriched)
        print(
            f"[Mature] {len(addresses)} adresses suivies | {len(raw)} passent âge "
            f"{min_age:g}-{max_age:g} h, liq ≥ {min_liq:.0f}$, vol 1h ≥ {min_vol:.0f}$ "
            f"| {time.time() - started:.1f}s"
        )
        return CollectedBatch(
            enriched=tuple(enriched),
            scanned_count=len(addresses),
            cached_skipped=0,
            duration_sec=round(time.time() - started, 2),
            blacklist=(),
        )

    # ---------------------------------------------------------- évaluation

    def evaluate(
        self,
        batch: CollectedBatch,
        params: Optional[ParamsStore] = None,
        social: Optional[dict[str, Any]] = None,
        label: str = "",
        verbose: bool = False,
    ) -> ArmEvaluation:
        """Filtres + scoring pour UNE stratégie. Idempotent, sans effet de bord.

        Appelée deux fois par cycle et par stratégie : une fois sans social
        pour produire la liste de souhaits, une fois avec. Le scoring de 25
        candidats est gratuit, et ça évite d'entrelacer l'arbitrage du quota
        Twitter avec le calcul des scores.
        """
        params = params or self.params
        filters = params.get("filters", {})
        weights = params.get("scoring_weights", {})

        candidates = list(batch.enriched)
        if social:
            candidates = [self._with_social(c, social.get(c.token_address)) for c in candidates]

        kept, rejected = self._apply_security_filters(
            candidates, filters, label=label, verbose=verbose
        )

        min_social = filters.get("min_social_mentions_1h", 0)
        social_kept = []
        for candidate in score_candidates(kept, weights):
            if (
                candidate.social_mentions_1h is not None
                and candidate.social_mentions_1h < min_social
            ):
                reason = f"mentions sociales {candidate.social_mentions_1h} < {min_social}"
                rejected.append(candidate.with_fields(rejected_reason=reason))
                if verbose:
                    print(f"    ❌{label} {candidate.symbol:>10} — {reason}")
                continue
            social_kept.append(candidate)
        scored = score_candidates(social_kept, weights)
        scored = self._apply_opt_in_gates(scored, params, filters, rejected, label, verbose)

        min_alpha = params.get("scan.social_lookup_min_alpha", 70)
        wishlist = tuple(
            c.token_address for c in scored if c.alpha_score_absolute >= min_alpha
        )
        served = sum(1 for c in scored if c.social_mentions_1h is not None)

        return ArmEvaluation(
            result=ScanResult(
                candidates=tuple(scored),
                rejected=tuple(rejected),
                scanned_count=batch.scanned_count,
                cached_skipped=batch.cached_skipped,
                duration_sec=batch.duration_sec,
            ),
            kept_addresses=frozenset(c.token_address for c in scored),
            rejected_addresses=frozenset(c.token_address for c in rejected),
            wishlist=wishlist,
            social_served=served,
        )

    def _apply_opt_in_gates(self, scored, params, filters, rejected, label, verbose):
        """Réglages opt-in 2026-11-02 (désactivés par défaut) :
        `entry_rules.top_signal_pct` et `filters.onchain_antirug`."""
        top_pct = params.get("entry_rules.top_signal_pct", None)
        use_ar = bool(filters.get("onchain_antirug", False))
        if not top_pct and not use_ar:
            return scored
        from src.core.onchain_antirug import OnchainAntiRug, TopSignalGate
        out = []
        threshold = params.get("scan.alpha_score_entry_threshold", 75)
        key = label or "default"
        if top_pct:
            gate = getattr(self, "_top_gate", None) or TopSignalGate()
            self._top_gate = gate
            for c in scored:
                if c.alpha_score_absolute >= threshold:
                    gate.observe(key, c.token_address, c.alpha_score_absolute)
            cut = gate.cutoff(key, float(top_pct))
        for c in scored:
            reason = None
            if top_pct and cut is not None and c.alpha_score_absolute >= threshold \
                    and c.alpha_score_absolute < cut:
                reason = f"hors top {top_pct}% des signaux (score {c.alpha_score_absolute:.1f} < {cut:.1f})"
            if reason is None and use_ar and c.alpha_score_absolute >= threshold:
                ar = getattr(self, "onchain_antirug", None)
                if ar is None:
                    from src import settings as _settings
                    ar = self.onchain_antirug = OnchainAntiRug()
                try:
                    reason, note = ar.reason(
                        c.token_address,
                        float(filters.get("onchain_max_wallet_pct", 50)),
                        int(filters.get("onchain_max_shared_funder", 3)))
                except Exception as exc:
                    reason, note = None, f"anti-rug on-chain indisponible ({str(exc)[:60]}), token accepté"
                if note:
                    print(f"    ⚠️{label} {c.symbol:>10} — {note}")
            if reason:
                rejected.append(c.with_fields(rejected_reason=reason))
                if verbose:
                    print(f"    ❌{label} {c.symbol:>10} — {reason}")
                continue
            out.append(c)
        return out

    @staticmethod
    def _with_social(candidate: Candidate, stats: Any) -> Candidate:
        if stats is None:
            return candidate
        return candidate.with_fields(
            social_mentions_1h=stats.mentions_1h,
            social_unique_authors=stats.unique_authors,
            social_engagement=stats.engagement,
            social_velocity_15m=stats.velocity_15m,
            social_sample_size=stats.sample_size,
        )

    def apply_cache_effects(
        self, kept: set[str], rejected: set[str], blacklist: tuple[tuple[str, str], ...] = ()
    ) -> None:
        """Effets de bord du cache, sur l'UNION des stratégies.

        Surveillé dès qu'UNE stratégie garde le token ; dé-surveillé seulement
        si AUCUNE ne le garde. Sans cette union, une stratégie qui rejette
        sortirait de la watchlist un token qu'une autre détient, l'historique
        de prix cesserait de se remplir et son analyse technique casserait en
        silence.
        """
        for address, reason in blacklist:
            self.cache.blacklist(address, reason, RUGPULL_BLACKLIST_HOURS)
        for address in kept:
            self.cache.watch(address)
        for address in rejected - kept:
            self.cache.unwatch(address)

    # -------------------------------------------------------- chemin simple

    def run_cycle(self) -> ScanResult:
        """Cycle complet mono-stratégie : collecte, social, évaluation."""
        batch = self.collect()
        pre = self.evaluate(batch)
        social = self.enrich_social(batch.enriched, pre.wishlist)
        evaluation = self.evaluate(batch, social=social, verbose=True)
        self.apply_cache_effects(
            set(evaluation.kept_addresses), set(evaluation.rejected_addresses), batch.blacklist
        )
        return evaluation.result

    def _discover_gmgn(self, envelope: dict[str, Any], scan_cfg: dict) -> list[Candidate]:
        """Découverte GMGN, filtrée côté serveur sur la fenêtre de l'enveloppe.

        Un seul appel par intervalle demandé. Les intervalles viennent de
        `scan.gmgn_intervals` : chaque bras a sa propre fenêtre d'âge, et un
        bras qui regarde les 5 dernières minutes n'a rien à faire du classement
        sur 6 h. L'union couvre tous les bras à la fois.
        """
        if not (self.gmgn and self.gmgn.enabled):
            return []

        intervals = scan_cfg.get("gmgn_intervals") or ["5m", "1h"]
        tags = scan_cfg.get("gmgn_filters") or ["not_wash_trading"]
        seen: dict[str, Candidate] = {}
        for interval in intervals:
            for row in self.gmgn.market_trending(
                interval=interval,
                limit=scan_cfg.get("gmgn_limit", 100),
                order_by=scan_cfg.get("gmgn_order_by", "volume"),
                min_liquidity=envelope["min_liquidity_usd"],
                min_created=_duration(envelope["min_age_hours"]),
                max_created=_duration(envelope["max_age_hours"]),
                min_swaps=envelope.get("min_swaps"),
                min_marketcap=envelope.get("min_market_cap"),
                max_bundler_rate=envelope.get("max_bundler_rate"),
                max_insider_rate=envelope.get("max_insider_rate"),
                max_top10_holder_rate=envelope.get("max_top10_holder_rate"),
                filters=tags,
            ):
                candidate = gmgn_to_candidate(row, interval=interval)
                if candidate is None:
                    continue
                # Un même token peut sortir sur plusieurs intervalles : on
                # fusionne pour cumuler volume_5m / volume_1h / volume_24h.
                existing = seen.get(candidate.token_address)
                if existing is None:
                    seen[candidate.token_address] = candidate
                    continue
                updates = {
                    field: getattr(candidate, field)
                    for field in ("volume_5m", "volume_1h", "volume_24h")
                    if getattr(candidate, field) and not getattr(existing, field)
                }
                if updates:
                    seen[candidate.token_address] = existing.with_fields(**updates)

        candidates = list(seen.values())
        if candidates:
            print(
                f"[GMGN] {len(candidates)} tokens depuis market trending "
                f"({'/'.join(intervals)}, liq ≥ {envelope['min_liquidity_usd']:.0f}$, "
                f"âge {_duration(envelope['min_age_hours'])}-"
                f"{_duration(envelope['max_age_hours'])})"
            )
        return candidates

    def _merge(self, primary: list[Candidate], extra: list[Candidate]) -> list[Candidate]:
        """Union par adresse. La source la plus riche gagne sur les doublons.

        DexScreener porte `pair_address`, indispensable au monitoring de prix ;
        GMGN porte holders, concentration et smart money. Sur un doublon on
        garde DexScreener et on lui greffe ce que GMGN sait en plus.
        """
        by_address = {c.token_address: c for c in primary}
        for candidate in extra:
            existing = by_address.get(candidate.token_address)
            if existing is None:
                by_address[candidate.token_address] = candidate
                continue
            updates = {
                field: getattr(candidate, field)
                for field in CHAMPS_GMGN_GREFFES
                if getattr(existing, field) is None
                and getattr(candidate, field) is not None
            }
            if updates:
                by_address[candidate.token_address] = existing.with_fields(**updates)
        return list(by_address.values())

    def _purge_audit_cache(self) -> None:
        """Évite la croissance mémoire du cache d'audit sur un run long."""
        now = time.time()
        for address in [
            a for a, (ts, _) in self._audit_cache.items() if now - ts >= AUDIT_TTL_SECONDS
        ]:
            del self._audit_cache[address]

    @staticmethod
    def _trim(candidates: list[Candidate], watched: set[str], limit: int) -> list[Candidate]:
        """Limite le nombre d'enrichissements sans jamais lâcher un token suivi."""
        kept = [c for c in candidates if c.token_address in watched]
        for candidate in candidates:
            if len(kept) >= limit:
                break
            if candidate.token_address not in watched:
                kept.append(candidate)
        return kept

    def _enrich_all(self, candidates: list[Candidate], filters: dict) -> list[Candidate]:
        if not candidates:
            return []
        with ThreadPoolExecutor(max_workers=MAX_ENRICH_WORKERS) as pool:
            return list(pool.map(lambda c: self._enrich_one(c, filters), candidates))

    def _enrich_one(self, candidate: Candidate, filters: dict) -> Candidate:
        """RugCheck d'abord (léger) : si risque critique, on épargne les autres.

        Les résultats d'audit sont mémorisés `AUDIT_TTL_SECONDS` : un token
        surveillé est re-scanné toutes les 90s pour son PRIX, pas pour son
        audit sécurité qui, lui, bouge lentement.
        """
        cached = self._audit_cache.get(candidate.token_address)
        if cached and time.time() - cached[0] < AUDIT_TTL_SECONDS:
            return candidate.with_fields(**cached[1])

        updates: dict = {}

        report = self.rugcheck.get_report(candidate.token_address)
        if report is not None:
            updates.update(
                rugcheck_score=report.safety_score,
                rugcheck_risks=report.risks,
                lp_locked_pct=report.lp_locked_pct,
                mint_authority_revoked=report.mint_authority_revoked,
                freeze_authority_revoked=report.freeze_authority_revoked,
            )
            if report.top_holder_pct is not None:
                updates["top_holder_pct"] = report.top_holder_pct
            if report.dev_wallet_pct is not None:
                updates["dev_wallet_pct"] = report.dev_wallet_pct
            if report.has_critical_risk:
                updates["rejected_reason"] = f"risque critique RugCheck : {report.risks}"
                # Ici, et pas seulement à l'évaluation : c'est le seul endroit
                # qui voit l'audit FRAIS. Le cache le rejoue ensuite sans trace.
                self.journal_rugcheck.noter(
                    token=candidate.token_address, symbole=candidate.symbol,
                    raison=updates["rejected_reason"], score=report.safety_score,
                )
                self._audit_cache[candidate.token_address] = (time.time(), updates)
                return candidate.with_fields(**updates)

        # `HeliusAPI.get_dev_wallet_pct` existait sans aucun appelant :
        # RugCheck était la SEULE source de `dev_wallet_pct`, alors que
        # `max_dev_wallet_pct` en dépend pour filtrer. Hors du bloc
        # `if report is not None`, à dessein : un RugCheck INJOIGNABLE
        # (429, timeout) laissait `report` à None et sautait tout le bloc —
        # exactement le cas où un repli compte le plus.
        #
        # Limite assumée : ne voit le dev que s'il figure dans le top 20 des
        # comptes (docstring de la méthode). Un dev réparti sur plusieurs
        # wallets passe sous le radar des deux sources.
        if (
            updates.get("dev_wallet_pct") is None
            and candidate.dev_wallet_pct is None
            and self.helius.enabled
        ):
            dev_pct = self.helius.get_dev_wallet_pct(candidate.token_address)
            if dev_pct is not None:
                updates["dev_wallet_pct"] = dev_pct

        # Birdeye donne le compte EXACT en 1 appel ; Helius demande jusqu'à
        # 3 appels et ne rend qu'une borne inférieure. Helius reste le repli.
        holders_done = False
        if self.birdeye and self.birdeye.enabled:
            overview = self.birdeye.get_overview(candidate.token_address)
            if overview and overview.holder_count is not None:
                updates["holders"] = overview.holder_count
                updates["holders_is_exact"] = True
                holders_done = True

        if not holders_done and self.helius.enabled:
            stats = self.helius.get_holder_stats(
                candidate.token_address, min_required=filters.get("min_holders", 75)
            )
            if stats is not None:
                updates["holders"] = stats.holder_count
                updates["holders_is_exact"] = stats.is_exact
                if stats.top_holder_pct is not None:
                    updates["top_holder_pct"] = stats.top_holder_pct
                updates["top10_holder_pct"] = stats.top10_holder_pct

        # Dernier maillon : GMGN. Il ne remplit JAMAIS `holders` — son top est
        # plafonné à `--limit`, donc il ne connaît pas le nombre de porteurs et
        # écrire `len(liste)` ferait passer 20 pour un total. Il ne rend qu'une
        # CONCENTRATION, et seulement si personne ne l'a déjà fournie : sans
        # lui, Birdeye et Helius morts laissaient `max_top_wallet_concentration`
        # sans source, donc un filtre de sécurité silencieusement inactif.
        #
        # Coût : 1 requête PAR TOKEN, contre 1 pour tout le lot sur le flux
        # smart money. D'où la garde stricte — il ne se déclenche que sur un
        # candidat dont la concentration est réellement inconnue.
        if (
            self.gmgn
            and self.gmgn.enabled
            and updates.get("top_holder_pct") is None
            and candidate.top_holder_pct is None
        ):
            concentration = self.gmgn.holder_concentration(candidate.token_address)
            if concentration is not None:
                updates["top_holder_pct"] = concentration.top_holder_pct
                if (
                    updates.get("top10_holder_pct") is None
                    and candidate.top10_holder_pct is None
                ):
                    updates["top10_holder_pct"] = concentration.top10_holder_pct

        # TOUT DERNIER recours : Birdeye. `get_concentration` existait sans
        # appelant, alors que le module est déjà sollicité plus haut pour
        # `holders` — mais jamais pour la CONCENTRATION, une donnée distincte
        # que `get_overview` ne rend pas (voir `OverviewStats`, sans champ
        # top_holder_pct).
        #
        # Placé APRÈS GMGN et non avant : Birdeye est le goulot documenté du
        # bot (1 req/s, quota mensuel qui s'épuise), GMGN rend la même
        # information sans plafond connu. Ce maillon ne se déclenche donc que
        # si GMGN est absent ou n'a rien trouvé — sur cette instance, GMGN est
        # actif, il ne devrait presque jamais s'exécuter.
        if (
            self.birdeye
            and self.birdeye.enabled
            and self.helius.enabled
            and updates.get("top_holder_pct") is None
            and candidate.top_holder_pct is None
        ):
            supply = self.helius.get_supply(candidate.token_address)
            if supply:
                pct = self.birdeye.get_concentration(candidate.token_address, supply)
                if pct is not None:
                    updates["top_holder_pct"] = pct

        if report is not None:
            self._audit_cache[candidate.token_address] = (time.time(), updates)
        return candidate.with_fields(**updates)

    def _repli_manipulation(self, candidates: list[Candidate]) -> list[Candidate]:
        """Signaux de manipulation pour les candidats qui n'en ont AUCUN (vus par DexScreener, absents
        du classement GMGN — qui filtre justement côté serveur sur `max_bundler_rate`).

        Sans ça, un tel candidat passait `max_bundler_rate`, `max_insider_rate`, `max_sniper_count` et
        `max_entrapment_ratio` sans contrôle (donnée absente = pas de rejet). Un appel `gmgn token info`
        par token, plafonné à `REPLI_MANIPULATION_MAX_PAR_CYCLE`, séquentiel ; rien si GMGN est coupé ou
        en pause de quota, ni pour un candidat déjà rejeté. Une valeur déjà connue n'est jamais
        écrasée. Une erreur du CLI laisse le candidat tel quel : le cycle continue."""
        gmgn = getattr(self, "gmgn", None)
        if not (gmgn and gmgn.enabled) or not candidates:
            return candidates
        # `blocked_seconds_remaining` est une PROPRIÉTÉ de GmgnAPI (un nombre). L'appeler comme une
        # fonction levait un TypeError, avalé ici : le repli était sauté à chaque cycle sans un mot
        # (mesuré le 2026-11-22 sur le Mac : 0 entrée sur 246 complétée par token info).
        bloque = getattr(gmgn, "blocked_seconds_remaining", 0)
        if callable(bloque):
            bloque = bloque()
        try:
            if float(bloque or 0) > 0:
                return candidates
        except (TypeError, ValueError):
            return candidates
        restant = REPLI_MANIPULATION_MAX_PAR_CYCLE
        sortie = []
        for c in candidates:
            if (
                restant <= 0
                or c.rejected_reason
                or any(getattr(c, champ) is not None for champ in SIGNAUX_MANIPULATION)
            ):
                sortie.append(c)
                continue
            restant -= 1
            try:
                champs = manipulation_depuis_token_info(gmgn.token_info(c.token_address))
            except Exception as exc:  # noqa: BLE001
                print(f"[Pipeline] repli GMGN token info {c.symbol} : {type(exc).__name__}")
                champs = {}
            mises_a_jour = {k: v for k, v in champs.items() if getattr(c, k) is None}
            if "holders" in mises_a_jour:
                mises_a_jour["holders_is_exact"] = True
            if any(k in mises_a_jour for k in SIGNAUX_MANIPULATION):
                mises_a_jour["manipulation_source"] = "gmgn_token_info"
            sortie.append(c.with_fields(**mises_a_jour) if mises_a_jour else c)
        return sortie

    def _enrich_smart_money(self, candidates: list[Candidate]) -> list[Candidate]:
        """Achats smart money par token — UN seul appel couvre tout le lot.

        Le flux GMGN est global à la chaîne : on le récupère une fois et on
        l'indexe. Interroger token par token gaspillerait le quota.
        """
        if not (self.gmgn and self.gmgn.enabled) or not candidates:
            return candidates

        activity = self.gmgn.activity_by_token(
            **self._gmgn_activity_kwargs(),
        )
        if not activity:
            return candidates

        enriched = []
        touched = 0
        for candidate in candidates:
            stats = activity.get(candidate.token_address)
            if stats is None:
                # Absent du flux = zéro achat smart money observé, pas
                # « donnée manquante » : le filtre doit pouvoir s'appliquer.
                enriched.append(candidate.with_fields(smart_money_buys_30m=0))
                continue
            touched += 1
            enriched.append(
                candidate.with_fields(
                    smart_money_buys_30m=stats.buys,
                    smart_money_sells_30m=stats.sells,
                    smart_money_wallets_30m=stats.unique_wallets,
                    smart_money_volume_usd=stats.volume_usd,
                    smart_money_weighted_buys=stats.weighted_buys,
                    smart_money_newest_age_min=stats.newest_buy_age_minutes,
                )
            )
        if touched:
            print(f"[GMGN] {touched}/{len(candidates)} candidats avec activité smart money")
        return enriched

    def _enrich_wallet_reliability(self, candidates: list[Candidate]) -> list[Candidate]:
        """Meilleur wallet PROUVÉ fiable en avance sur chaque candidat.

        Recalculé à chaque cycle, sans appel API (voir wallet_scoreboard.py,
        coût zéro documenté dans wallets.py) : le journal et le shadow log
        s'enrichissent en continu, un wallet pas encore jugeable hier peut
        l'être aujourd'hui.
        """
        if not (self.wallets and self.journal and self.shadow) or not candidates:
            return candidates

        scores = {
            s.wallet: s
            for s in score_wallets(self.wallets, self.journal, self.shadow)
            if s.actionable
        }
        if not scores:
            return candidates

        enriched = []
        for candidate in candidates:
            best = None
            for row in self.wallets.wallets_for(candidate.token_address):
                score = scores.get(row.get("wallet"))
                if score is None:
                    continue
                if best is None or (score.hit_rate or 0) > (best.hit_rate or 0):
                    best = score
            if best is None:
                enriched.append(candidate)
            else:
                enriched.append(candidate.with_fields(wallet_reliability_score=best.hit_rate))
        return enriched

    def _gmgn_activity_kwargs(self) -> dict:
        """Paramètres de filtrage smart money depuis params.json."""
        cfg = self.params.get("gmgn", {})
        kwargs: dict = {}
        if "exclude_wallet_tags" in cfg:
            kwargs["exclude_wallet_tags"] = cfg["exclude_wallet_tags"]
        if "require_wallet_tags" in cfg:
            kwargs["require_wallet_tags"] = cfg["require_wallet_tags"]
        if "min_trade_usd" in cfg:
            kwargs["min_trade_usd"] = cfg["min_trade_usd"]
        if cfg.get("buys_only"):
            kwargs["buys_only"] = True
        return kwargs

    def enrich_social(
        self, candidates: tuple[Candidate, ...], addresses: tuple[str, ...]
    ) -> dict[str, Any]:
        """Mesure sociale des adresses demandées. Ne décide plus de la liste.

        Le quota Twitter est MENSUEL et partagé : l'arbitrage entre stratégies
        se fait chez l'appelant, qui passe ici une liste déjà ordonnée par
        priorité. `TwitterAPI.enrich` applique le plafond par cycle.
        """
        if not (self.twitter and self.twitter.enabled) or not addresses:
            return {}
        by_address = {c.token_address: c for c in candidates}
        worth_it = [by_address[a] for a in addresses if a in by_address]
        if not worth_it:
            return {}
        return self.twitter.enrich(worth_it)

    def _enrich_social(self, candidates: list[Candidate]) -> list[Candidate]:
        """Ancien chemin, conservé pour les appelants existants et les tests."""
        min_alpha = self.params.get("scan.social_lookup_min_alpha", 70)
        addresses = tuple(
            c.token_address for c in candidates if c.alpha_score_absolute >= min_alpha
        )
        stats = self.enrich_social(tuple(candidates), addresses)
        return [self._with_social(c, stats.get(c.token_address)) for c in candidates]

    def _apply_security_filters(
        self, candidates: list[Candidate], filters: dict, label: str = "", verbose: bool = True
    ) -> tuple[list[Candidate], list[Candidate]]:
        """Tri accepté / rejeté. AUCUN effet de bord : voir `apply_cache_effects`."""
        kept: list[Candidate] = []
        rejected: list[Candidate] = []

        for candidate in candidates:
            reason = candidate.rejected_reason or self._rejection_reason(candidate, filters)
            if reason:
                rejected.append(candidate.with_fields(rejected_reason=reason))
                self._journaliser_rejet_rugcheck(candidate, reason, filters, label)
                continue
            kept.append(candidate)

        if verbose:
            print(
                f"[Pipeline]{label} {len(kept)} retenus / {len(rejected)} rejetés "
                f"après filtres sécurité"
            )
            for candidate in rejected[:5]:
                print(f"    ❌{label} {candidate.symbol:>10} — {candidate.rejected_reason}")
        return kept, rejected

    def _journaliser_rejet_rugcheck(
        self, candidate: Candidate, reason: str, filters: dict, label: str
    ) -> None:
        """Seul effet de bord des filtres : une ligne de journal, dédoublonnée.

        Avant, seuls les 5 premiers rejets d'un bras s'affichaient, et
        seulement en mode verbeux : un rejet RugCheck ne laissait presque
        jamais de trace dans logs/bot.log (mesure du 2026-11-28). Un rejet
        critique vaut pour tous les bras (`*`) ; un rejet de score dépend du
        seuil du bras.
        """
        critique = reason.startswith("risque critique RugCheck")
        bras = "*" if critique else (label.strip(" []") or "temoin")
        self.journal_rugcheck.noter(
            token=candidate.token_address, symbole=candidate.symbol, raison=reason,
            score=candidate.rugcheck_score, seuil=filters.get("min_rugcheck_score", 70),
            bras=bras,
        )

    def _rejection_reason(self, c: Candidate, f: dict) -> Optional[str]:
        """None = candidat accepté. Les données absentes ne rejettent pas.

        Liquidité, volume et âge sont RÉAPPLIQUÉS ici alors que la découverte
        les filtre déjà. Ce n'est pas redondant : avec plusieurs stratégies,
        l'enveloppe de découverte prend le seuil le plus laxiste, et sans ce
        contrôle une stratégie stricte hériterait silencieusement du seuil
        d'une autre — y compris celui que son propre apprentissage ajuste.
        """
        min_liq = f.get("min_liquidity_usd")
        if min_liq is not None and c.liquidity_usd is not None and c.liquidity_usd < min_liq:
            return f"liquidité {c.liquidity_usd:.0f}$ < {min_liq}$"

        min_vol = f.get("min_volume_1h")
        if min_vol is not None and c.volume_1h is not None and c.volume_1h < min_vol:
            return f"volume 1h {c.volume_1h:.0f}$ < {min_vol}$"

        if c.age_hours is not None:
            min_age = f.get("min_age_hours")
            if min_age is not None and c.age_hours < min_age:
                return f"âge {c.age_hours:.1f}h < {min_age}h"
            max_age = f.get("max_age_hours")
            if max_age is not None and c.age_hours > max_age:
                return f"âge {c.age_hours:.1f}h > {max_age}h"

        min_rc = f.get("min_rugcheck_score", 70)
        if min_rc is not None and min_rc > 0:
            if c.rugcheck_score is None:
                return "rugcheck indisponible (fail-closed)"
            if c.rugcheck_score < min_rc:
                return f"rugcheck {c.rugcheck_score} < {min_rc}"

        if c.holders is not None and c.holders < f.get("min_holders", 75):
            return f"holders {c.holders} < {f.get('min_holders')}"

        max_conc = f.get("max_top_wallet_concentration", 20)
        if c.top_holder_pct is not None and c.top_holder_pct > max_conc:
            return f"top wallet {c.top_holder_pct:.1f}% > {max_conc}%"

        max_dev = f.get("max_dev_wallet_pct", 10)
        if c.dev_wallet_pct is not None and c.dev_wallet_pct > max_dev:
            return f"dev wallet {c.dev_wallet_pct}% > {max_dev}%"

        # LP non verrouillée = le dev peut retirer la liquidité à tout
        # moment, effondrant le prix en un tick. Récupéré depuis RugCheck
        # depuis le début mais jamais comparé à rien : rugcheck_score,
        # top_holder_pct et dev_wallet_pct filtraient déjà, pas ce vecteur-là
        # — le plus classique du rug pull. Repéré en creusant pourquoi 37%
        # des stops tombent en moins de 5 min (2026-08-17).
        min_lp_locked = f.get("min_lp_locked_pct", 50)
        if c.lp_locked_pct is not None and c.lp_locked_pct < min_lp_locked:
            return f"LP verrouillée {c.lp_locked_pct:.0f}% < {min_lp_locked}%"

        if f.get("require_authorities_revoked", True):
            if c.mint_authority_revoked is False:
                return "mint authority active"
            if c.mint_authority_revoked is not True:
                return "mint authority inconnue (fail-closed)"
            if c.freeze_authority_revoked is False:
                return "freeze authority active"
            if c.freeze_authority_revoked is not True:
                return "freeze authority inconnue (fail-closed)"

        min_smart = f.get("min_smart_money_buys_30min", 0)
        if c.smart_money_buys_30m is not None and c.smart_money_buys_30m < min_smart:
            return f"smart money {c.smart_money_buys_30m} < {min_smart}"

        return self._manipulation_reason(c, f) or self._context_reason(c, f)

    @staticmethod
    def _donnee_requise_reason(c: Candidate, f: dict) -> Optional[str]:
        """EXCEPTION OPT-IN à « une donnée absente ne rejette jamais » (ADR 022).

        `filters.require_data` : liste de noms de `DONNEES_EXIGIBLES`. Absent ou vide (cas de
        TOUS les bras aujourd'hui), cette fonction ne fait rien. Quand un bras la demande, une
        donnée `None` rejette avec « donnée manquante : <nom> » (famille `donnee_requise`, jamais
        relâchée). 0 est une valeur présente. Une config illisible ne fait jamais lever : la boucle
        ne meurt pas, le nom inconnu est ignoré et signalé une fois."""
        exigees = f.get("require_data")
        if not isinstance(exigees, (list, tuple)):
            return None
        for nom in exigees:
            attribut = DONNEES_EXIGIBLES.get(nom) if isinstance(nom, str) else None
            if attribut is None:
                cle = str(nom)
                if cle not in _DONNEES_INCONNUES_SIGNALEES:
                    _DONNEES_INCONNUES_SIGNALEES.add(cle)
                    print(f"[Pipeline] require_data : « {cle} » inconnu, ignoré "
                          f"(valeurs : {', '.join(DONNEES_EXIGIBLES)})")
                continue
            if getattr(c, attribut, None) is None:
                return f"donnée manquante : {nom}"
        return None

    @staticmethod
    def _manipulation_reason(c: Candidate, f: dict) -> Optional[str]:
        """Signaux de manipulation, tous rendus par l'appel de découverte.

        Les filtrer ne coûte aucune requête : c'est le meilleur rapport
        qualité/prix du pipeline. Chaque seuil est facultatif — absent du
        document d'un bras, il ne s'applique pas.
        """
        manquante = ScanPipeline._donnee_requise_reason(c, f)
        if manquante:
            return manquante

        if f.get("reject_wash_trading") and c.is_wash_trading:
            return "wash trading détecté"

        checks_max = (
            ("max_bundler_rate", c.bundler_rate, "bundlers", 100),
            ("max_insider_rate", c.insider_rate, "insiders", 100),
            ("max_entrapment_ratio", c.entrapment_ratio, "entrapment", 100),
            ("max_rug_ratio", c.rug_ratio, "rug ratio", 100),
        )
        for key, value, label, scale in checks_max:
            limit = f.get(key)
            if limit is not None and value is not None and value > limit:
                return f"{label} {value * scale:.0f}% > {limit * scale:.0f}%"

        limit = f.get("max_sniper_count")
        if limit is not None and c.sniper_count is not None and c.sniper_count > limit:
            return f"snipers {c.sniper_count} > {limit}"

        limit = f.get("max_bot_degen_count")
        if limit is not None and c.bot_degen_count is not None and c.bot_degen_count > limit:
            return f"bots degen {c.bot_degen_count} > {limit}"

        floor = f.get("min_renowned_count")
        if floor is not None and c.renowned_count is not None and c.renowned_count < floor:
            return f"KOL {c.renowned_count} < {floor}"

        floor = f.get("min_bluechip_owner_pct")
        if (
            floor is not None
            and c.bluechip_owner_pct is not None
            and c.bluechip_owner_pct < floor
        ):
            return f"bluechip {c.bluechip_owner_pct:.1f}% < {floor}%"

        return None

    @staticmethod
    def _context_reason(c: Candidate, f: dict) -> Optional[str]:
        """Contexte de marché, réputation du créateur, momentum."""
        floor = f.get("min_swaps")
        if floor is not None and c.swaps is not None and c.swaps < floor:
            return f"swaps {c.swaps} < {floor}"

        floor = f.get("min_market_cap")
        if floor is not None and c.market_cap and c.market_cap < floor:
            return f"market cap {c.market_cap:.0f}$ < {floor}$"
        ceiling = f.get("max_market_cap")
        if ceiling is not None and c.market_cap and c.market_cap > ceiling:
            return f"market cap {c.market_cap:.0f}$ > {ceiling}$"

        floor = f.get("min_volume_liquidity_ratio")
        if (
            floor is not None
            and c.volume_liquidity_ratio
            and c.volume_liquidity_ratio < floor
        ):
            return f"volume/liquidité {c.volume_liquidity_ratio:.2f} < {floor}"

        floor = f.get("min_buy_sell_ratio")
        if floor is not None and (c.buys_5m or c.sells_5m) and c.buy_sell_ratio_5m < floor:
            return f"pression acheteuse {c.buy_sell_ratio_5m:.2f} < {floor}"

        # « Le score achète le haut de la bougie » : plafonner la hausse déjà
        # faite est le seul garde-fou direct contre cette hypothèse.
        ceiling = f.get("max_price_change_1h")
        if ceiling is not None and c.price_change_1h is not None and c.price_change_1h > ceiling:
            return f"déjà {c.price_change_1h:+.0f}% sur 1h > {ceiling}%"
        # Anti-chasse 5 min (bras `fixes3`, 2026-11-02) : sur 12 275 trades
        # PAPER, une hausse 5m >= 10% avant l'entrée fait passer les stops
        # touchés en <= 10 min de ~11% à 18-38%. Absent = désactivé.
        ceiling = f.get("max_price_change_5m")
        if ceiling is not None and c.price_change_5m is not None and c.price_change_5m > ceiling:
            return f"déjà {c.price_change_5m:+.1f}% sur 5m > {ceiling}%"
        floor = f.get("min_price_change_5m")
        if floor is not None and c.price_change_5m is not None and c.price_change_5m < floor:
            return f"momentum 5m {c.price_change_5m:+.1f}% < {floor}%"

        ceiling = f.get("max_drawdown_from_ath_pct")
        drawdown = c.drawdown_from_ath_pct
        if ceiling is not None and drawdown is not None and drawdown > ceiling:
            return f"{drawdown:.0f}% sous son plus haut > {ceiling}%"

        floor = f.get("min_liquidity_growth_ratio")
        growth = c.liquidity_growth_ratio
        if floor is not None and growth is not None and growth < floor:
            return f"liquidité {growth:.2f}x l'initiale < {floor}x"

        if f.get("require_social") and c.has_social is False:
            return "aucun réseau social"

        ceiling = f.get("max_dev_tokens_launched")
        launched = c.twitter_create_token_count
        if ceiling is not None and launched is not None and launched > ceiling:
            return f"le compte a lancé {launched} tokens > {ceiling}"

        ceiling = f.get("max_twitter_renames")
        renames = c.twitter_rename_count
        if ceiling is not None and renames is not None and renames > ceiling:
            return f"compte X renommé {renames} fois > {ceiling}"

        if f.get("reject_creator_sold") and c.creator_token_status == "creator_sell":
            return "le créateur a vendu"

        if f.get("reject_dexscreener_paid") and c.dexscreener_paid:
            return "promotion DexScreener payée"

        return None
