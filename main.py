import os
import json
import time
import logging
from collections import deque
from datetime import datetime, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()  # lit .env (ou les variables d'environnement de l'hébergeur)
TOKEN = os.getenv("DISCORD_TOKEN")

CONFIG_FILE = "config.json"
API_URL = "https://api.battlemetrics.com/servers/{}"

# Valeurs par défaut (modifiables via /config_pop ou config.json)
DEFAULT_CONFIG = {
    "server_id": None,        # ID BattleMetrics (str)
    "alert_channel_id": None, # ID du salon d'alerte
    "threshold": 45,          # seuil de joueurs
    "spike_players": 5,       # +X joueurs ...
    "spike_window_min": 5,    # ... en moins de X minutes
    "cooldown_min": 15,       # anti-spam des alertes
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("poptracker")


# ---------- Persistance ----------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except (json.JSONDecodeError, OSError) as e:
            log.warning("config.json illisible, valeurs par défaut : %s", e)
    return cfg


def save_config(cfg: dict) -> None:
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_FILE)  # écriture atomique


# ---------- Bot ----------
class PopBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.cfg = load_config()
        self.session: aiohttp.ClientSession | None = None
        self.history = deque()      # (timestamp, joueurs)
        self.last_alert = 0.0       # timestamp de la dernière alerte
        self.last_data = None       # dernier résultat de l'API
        self.last_check = None      # datetime de la dernière vérification
        self._last_presence = None

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": "ARK-PopTracker-Bot"},
        )
        await self.tree.sync()
        self.pop_loop.start()

    async def close(self):
        self.pop_loop.cancel()
        if self.session:
            await self.session.close()
        await super().close()

    # --- Appel API BattleMetrics ---
    async def fetch_server(self, server_id: str) -> dict | None:
        try:
            async with self.session.get(API_URL.format(server_id)) as r:
                if r.status != 200:
                    log.warning("BattleMetrics HTTP %s", r.status)
                    return None
                payload = await r.json()
            a = payload["data"]["attributes"]
            details = a.get("details") or {}
            return {
                "name": a.get("name", "Inconnu"),
                "players": int(a.get("players", 0)),
                "max": int(a.get("maxPlayers", 70)),
                "online": a.get("status") == "online",
                "map": details.get("map") or "Map inconnue",
            }
        except (aiohttp.ClientError, KeyError, ValueError, TimeoutError) as e:
            log.warning("Erreur fetch BattleMetrics : %s", e)
            return None

    # --- Statut Discord ---
    async def update_presence(self, data: dict | None):
        if data and data["online"]:
            text = f"Pop : {data['players']}/{data['max']} | {data['map']}"
        else:
            text = "Serveur hors ligne / indisponible"
        if text != self._last_presence:  # évite les mises à jour inutiles
            await self.change_presence(activity=discord.Game(name=text))
            self._last_presence = text

    # --- Détection de pic + alerte ---
    async def check_alert(self, data: dict):
        now = time.time()
        players = data["players"]

        # Historique glissant sur la fenêtre configurée
        window = self.cfg["spike_window_min"] * 60
        self.history.append((now, players))
        while self.history and now - self.history[0][0] > window:
            self.history.popleft()

        if not data["online"]:
            return

        low = min(p for _, p in self.history)
        spike = players - low >= self.cfg["spike_players"]
        over = players >= self.cfg["threshold"]
        if not (spike or over):
            return

        cooldown = self.cfg["cooldown_min"] * 60
        if now - self.last_alert < cooldown:
            return  # anti-spam

        channel_id = self.cfg["alert_channel_id"]
        channel = self.get_channel(channel_id) if channel_id else None
        if channel is None:
            return

        reason = (
            f"📈 Pic de population : +{players - low} joueurs en "
            f"{self.cfg['spike_window_min']} min"
            if spike
            else f"⚠️ Seuil dépassé ({self.cfg['threshold']})"
        )
        try:
            await channel.send(
                f"@here {reason}\n"
                f"**{data['name']}** : {players}/{data['max']} joueurs "
                f"({data['map']})",
                allowed_mentions=discord.AllowedMentions(everyone=True),
            )
            self.last_alert = now
        except discord.HTTPException as e:
            log.warning("Envoi alerte impossible : %s", e)

    # --- Boucle toutes les 2 minutes ---
    @tasks.loop(minutes=2)
    async def pop_loop(self):
        if not self.cfg["server_id"]:
            return
        data = await self.fetch_server(self.cfg["server_id"])
        self.last_check = datetime.now(timezone.utc)
        self.last_data = data
        await self.update_presence(data)
        if data:
            await self.check_alert(data)

    @pop_loop.before_loop
    async def before_loop(self):
        await self.wait_until_ready()

    async def on_ready(self):
        log.info("Connecté en tant que %s", self.user)


bot = PopBot()


# ---------- Commandes ----------
@bot.tree.command(name="pop", description="Population actuelle du serveur")
async def pop(interaction: discord.Interaction):
    if not bot.cfg["server_id"]:
        await interaction.response.send_message(
            "Aucun serveur configuré. Un admin doit utiliser `/config_pop`.",
            ephemeral=True,
        )
        return
    await interaction.response.defer()

    data = bot.last_data
    checked = bot.last_check
    if data is None:  # pas encore de données : on interroge directement
        data = await bot.fetch_server(bot.cfg["server_id"])
        checked = datetime.now(timezone.utc)
    if data is None:
        await interaction.followup.send("❌ Impossible de joindre BattleMetrics.")
        return

    embed = discord.Embed(
        title=data["name"],
        color=discord.Color.green() if data["online"] else discord.Color.red(),
    )
    embed.add_field(name="Joueurs", value=f"**{data['players']}/{data['max']}**")
    embed.add_field(
        name="Statut", value="🟢 En ligne" if data["online"] else "🔴 Hors ligne"
    )
    embed.add_field(name="Map", value=data["map"])
    embed.add_field(
        name="Dernière vérification",
        value=discord.utils.format_dt(checked, "T") if checked else "—",
        inline=False,
    )
    await interaction.followup.send(embed=embed)


@bot.tree.command(
    name="config_pop", description="Configurer le Pop Tracker (admins)"
)
@app_commands.describe(
    server_id="ID BattleMetrics du serveur",
    salon="Salon des alertes",
    seuil="Seuil de joueurs déclenchant l'alerte",
)
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def config_pop(
    interaction: discord.Interaction,
    server_id: str | None = None,
    salon: discord.TextChannel | None = None,
    seuil: app_commands.Range[int, 1, 200] | None = None,
):
    await interaction.response.defer(ephemeral=True)

    if server_id:
        server_id = server_id.strip()
        data = await bot.fetch_server(server_id) if server_id.isdigit() else None
        if data is None:
            await interaction.followup.send(
                "❌ ID invalide ou introuvable sur BattleMetrics (chiffres uniquement)."
            )
            return
        bot.cfg["server_id"] = server_id
        bot.history.clear()
    if salon:
        bot.cfg["alert_channel_id"] = salon.id
    if seuil:
        bot.cfg["threshold"] = seuil

    save_config(bot.cfg)
    if server_id and not bot.pop_loop.is_running():
        bot.pop_loop.start()

    ch = bot.cfg["alert_channel_id"]
    await interaction.followup.send(
        "✅ Configuration :\n"
        f"• Serveur : `{bot.cfg['server_id'] or 'non défini'}`\n"
        f"• Salon : {f'<#{ch}>' if ch else 'non défini'}\n"
        f"• Seuil : {bot.cfg['threshold']} joueurs"
    )


@config_pop.error
async def config_pop_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message(
            "⛔ Réservé aux administrateurs.", ephemeral=True
        )
    else:
        log.exception("Erreur /config_pop", exc_info=error)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN manquant (.env ou variable d'environnement).")
    bot.run(TOKEN)
