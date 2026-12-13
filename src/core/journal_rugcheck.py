"""Une ligne par rejet RugCheck dans logs/bot.log, lisible par un script.

POURQUOI (mesure du 2026-11-28) : le repli GMGN laissait une trace par entrée
(90/513 en 24 h), mais RugCheck n'écrivait presque aucun de ses rejets. Le
pipeline n'affichait que les 5 premiers rejets d'un bras, et seulement en mode
verbeux ; un rejet « risque critique » venu du cache d'audit ne s'affichait
jamais. Un « 0 rejet RugCheck » compté dans bot.log ne prouvait donc rien.

Format, une ligne par rejet :

    [RugCheck] REJET {"ts": "...", "token": "...", "type": "critique", ...}

Préfixe fixe + objet JSON sur une ligne : `lire_ligne` le relit sans regex
fragile, et le préfixe `[RugCheck]` suit la convention des autres sources.

Champs : `ts` (UTC ISO 8601), `token` (adresse du mint), `symbole`,
`type` (`critique` = risque critique/rugged, `score` = sous
`filters.min_rugcheck_score`), `score` (safety_score 0-100, plus haut = plus
sûr ; null si inconnu), `seuil` (null pour `critique`), `bras` (`*` pour un
rejet critique, commun à tous les bras), `raison` (texte du pipeline).

DÉDOUBLONNAGE : un token surveillé repasse toutes les 90 s et son audit est
mis en cache `AUDIT_TTL_SECONDS`. Sans garde, un même rejet s'écrirait à chaque
cycle et pour chaque bras. On écrit donc une ligne par (token, bras, type) et
par fenêtre de cache : un compte de lignes = un compte d'audits rejetés.

Ce module JOURNALISE seulement : il ne décide d'aucun rejet.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

PREFIXE = "[RugCheck] REJET "


def _ecrire_stdout(ligne: str) -> None:
    """Une seule écriture, retour à la ligne compris.

    `print` écrit le texte PUIS le `\n` en deux appels : deux threads de
    `_enrich_one` pouvaient entremêler leurs lignes dans bot.log.
    """
    sys.stdout.write(ligne + "\n")
    sys.stdout.flush()


def type_rejet(raison: Any) -> str | None:
    """`critique`, `score` ou None — même lecture que `scripts/analyse_rugcheck.py`."""
    texte = str(raison or "")
    if texte.startswith("risque critique RugCheck"):
        return "critique"
    if texte.startswith("rugcheck "):
        return "score"
    return None


def formater(
    *, token: str, symbole: str, type_: str, score: float | None,
    seuil: float | None, bras: str, raison: str, ts: float | None = None,
) -> str:
    instant = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    champs = {
        "ts": instant.isoformat(timespec="seconds"),
        "token": token,
        "symbole": symbole,
        "type": type_,
        "score": score,
        "seuil": seuil,
        "bras": bras,
        "raison": raison,
    }
    return PREFIXE + json.dumps(champs, ensure_ascii=False)


def lire_ligne(ligne: str) -> dict[str, Any] | None:
    """Relit une ligne de bot.log ; None si ce n'est pas un rejet RugCheck."""
    debut = ligne.find(PREFIXE)
    if debut < 0:
        return None
    try:
        champs = json.loads(ligne[debut + len(PREFIXE):].strip())
    except ValueError:
        return None
    return champs if isinstance(champs, dict) else None


class JournalRejetsRugCheck:
    """Écrit chaque rejet RugCheck une fois par (token, bras, type) et par fenêtre."""

    def __init__(
        self, fenetre_s: float, ecrire: Callable[[str], None] = _ecrire_stdout,
        horloge: Callable[[], float] = time.time,
    ):
        self.fenetre_s = fenetre_s
        self._ecrire = ecrire
        self._horloge = horloge
        self._vus: dict[tuple[str, str, str], float] = {}
        # `_enrich_one` tourne dans un pool de threads.
        self._verrou = threading.Lock()

    def noter(
        self, *, token: str, symbole: str, raison: str, score: float | None,
        seuil: float | None = None, bras: str = "*",
    ) -> bool:
        """Écrit la ligne si c'est un rejet RugCheck pas encore noté. Rend True si écrite."""
        type_ = type_rejet(raison)
        if type_ is None:
            return False
        maintenant = self._horloge()
        cle = (token, bras, type_)
        with self._verrou:
            vu = self._vus.get(cle)
            if vu is not None and maintenant - vu < self.fenetre_s:
                return False
            self._vus[cle] = maintenant
            if len(self._vus) > 5000:
                self._purger(maintenant)
            # Sous le verrou : deux rejets simultanés ne s'entremêlent pas.
            self._ecrire(formater(
                token=token, symbole=symbole, type_=type_, score=score,
                seuil=None if type_ == "critique" else seuil,
                bras=bras, raison=raison, ts=maintenant,
            ))
        return True

    def _purger(self, maintenant: float) -> None:
        for cle in [c for c, t in self._vus.items() if maintenant - t >= self.fenetre_s]:
            del self._vus[cle]
