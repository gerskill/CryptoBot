"""Module Telegram — alertes push et commandes de contrôle.

Aucune notification ne doit pouvoir casser la boucle : toute erreur réseau est
avalée et logguée. Le trading ne dépend jamais de la disponibilité de Telegram.
"""

import html
import re
from typing import Any, Optional

import requests

from src.core.masque_secrets import masquer

BASE_URL = "https://api.telegram.org"
REQUEST_TIMEOUT = 10

# Réponse de Telegram quand le HTML du message est invalide (`<`, `>` ou `&` nu
# dans un symbole de memecoin, un texte d'erreur...). Le message est alors
# REFUSÉ en entier : sans repli, il disparaît sans bruit.
ERREUR_HTML = "can't parse entities"


def esc(valeur: Any) -> str:
    """Échappe une valeur dynamique avant de l'insérer dans un message HTML.

    LE BUG ÉVITÉ (2026-12-13) : aucun symbole n'était échappé. `A&W` ou `<3`
    faisait refuser le message par Telegram, et dans le lot « 📋 Activité » un
    seul symbole fautif faisait perdre les 25 lignes.
    """
    return html.escape(str(valeur), quote=False)


def texte_brut(message: str) -> str:
    """Version sans balises d'un message HTML, pour le repli sans `parse_mode`."""
    return html.unescape(re.sub(r"</?(b|i|u|s|code|pre|a)(\s[^>]*)?>", "", message))


class TelegramNotifier:
    """Client Telegram. Sans token/chat_id, toutes les méthodes sont neutres."""

    def __init__(self, bot_token: Optional[str], chat_id: Optional[str]):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.enabled = bool(bot_token and chat_id)
        self.session = requests.Session()
        self._update_offset: Optional[int] = None
        # Dernière description d'erreur renvoyée par Telegram (None si succès).
        self.derniere_erreur: Optional[str] = None

    def _api(
        self, method: str, params: dict[str, Any], timeout: int = REQUEST_TIMEOUT
    ) -> Optional[dict]:
        if not self.enabled:
            return None
        self.derniere_erreur = None
        try:
            response = self.session.get(
                f"{BASE_URL}/bot{self.bot_token}/{method}", params=params, timeout=timeout
            )
            body = response.json()
            if not body.get("ok"):
                self.derniere_erreur = str(body.get("description") or "")
                print(masquer(f"[Telegram] {method} : {body.get('description')}"))
                return None
            return body.get("result")
        except requests.exceptions.RequestException as exc:
            # L'erreur recopie l'URL, qui contient le jeton : masquée AVANT d'être écrite.
            print(masquer(f"[Telegram] {method} erreur réseau : {exc}"))
        except ValueError as exc:
            print(masquer(f"[Telegram] {method} JSON invalide : {exc}"))
        return None

    def send(self, text: str, silent: bool = False) -> bool:
        """Envoie en HTML ; si Telegram refuse le HTML, renvoie en texte brut.

        Le repli rattrape ce qu'un appelant aurait oublié d'échapper : mieux
        vaut un message sans gras qu'un message perdu.
        """
        params = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": silent,
        }
        result = self._api("sendMessage", params)
        if result is None and ERREUR_HTML in (self.derniere_erreur or "").lower():
            params.pop("parse_mode")
            params["text"] = texte_brut(text)
            result = self._api("sendMessage", params)
        return result is not None

    def send_entry(self, position: Any) -> bool:
        return self.send(
            f"🟢 <b>ENTRY [{position.mode}]</b> | ${esc(position.symbol)}\n"
            f"Score alpha : <b>{position.alpha_score}</b>\n"
            f"Taille : {position.size_usd:.2f} $ | Prix : ${position.entry_price:.8f}\n"
            f"SL : {position.stop_loss_pct}% | TP1 : +{position.take_profit_1}% "
            f"| TP2 : +{position.take_profit_2}%\n"
            f"Liq : ${position.liquidity_at_entry:,.0f} | Holders : {position.holders_at_entry}"
        )

    def send_exit(self, position: Any, pnl_pct: float, reason: str, duration_min: float) -> bool:
        icon = "🔴" if pnl_pct < 0 else "🟢"
        return self.send(
            f"{icon} <b>EXIT [{position.mode}]</b> | ${esc(position.symbol)}\n"
            f"P&L : <b>{pnl_pct:+.1f}%</b> ({position.realized_pnl_usd:+.2f} $)\n"
            f"Raison : {esc(reason)} | Durée : {duration_min:.0f} min\n"
            f"Score entrée : {position.alpha_score}"
        )

    def send_summary(self, stats: dict[str, Any]) -> bool:
        return self.send(
            f"📊 <b>RÉSUMÉ [{stats.get('mode')}]</b>\n"
            f"Capital : {stats.get('capital', 0):.2f} $ | "
            f"P&L total : {stats.get('total_pnl_usd', 0):+.2f} $\n"
            f"Positions ouvertes : {stats.get('open_positions', 0)}\n"
            f"Trades : {stats.get('total_trades', 0)} | "
            f"Win rate : {stats.get('win_rate', 0):.0f}% | "
            f"Profit factor : {stats.get('profit_factor', 0):.2f}\n"
            f"Max drawdown : {stats.get('max_drawdown_pct', 0):.1f}%",
            silent=True,
        )

    def poll_commands(self) -> list[str]:
        """Récupère les commandes reçues depuis le dernier appel.

        Seuls les messages du `chat_id` configuré sont pris en compte : un
        inconnu qui trouve le bot ne peut pas piloter le trading.
        """
        params: dict[str, Any] = {"timeout": 0, "allowed_updates": '["message"]'}
        if self._update_offset is not None:
            params["offset"] = self._update_offset

        updates = self._api("getUpdates", params)
        if not updates:
            return []

        commands = []
        for update in updates:
            self._update_offset = update["update_id"] + 1
            message = update.get("message") or {}
            sender_chat_id = str((message.get("chat") or {}).get("id"))
            if sender_chat_id != str(self.chat_id):
                continue
            text = (message.get("text") or "").strip().upper()
            if text.startswith("/"):
                commands.append(text.split()[0])
        return commands

    def drain_pending(self) -> None:
        """Ignore les commandes reçues bot éteint (évite un /STOP fantôme)."""
        updates = self._api("getUpdates", {"timeout": 0})
        if updates:
            self._update_offset = updates[-1]["update_id"] + 1
