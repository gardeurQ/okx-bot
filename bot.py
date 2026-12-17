"""
Bot Telegram de trading manuel - OKX X-Perp INJ (règlement USDC)

Commandes :
  /achat [stop] [objectif] : long immédiat
  /vente [stop] [objectif] : short immédiat
  /sl <prix>               : déplace le stop (/sl be = entrée + frais)
  /tp <prix>               : fixe ou déplace l'objectif (/tp off = le retire)
  /fermer                  : ferme la position
  /statut                  : position et bankroll

Configuration : fichier .env (voir .env.example)
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
_uid = os.getenv("ALLOWED_USER_ID", "").strip()
ALLOWED_USER_ID = int(_uid) if _uid.isdigit() else 0  # 0 = non configuré : main() refuse de démarrer

OKX_API_KEY = os.getenv("OKX_API_KEY", "")
OKX_API_SECRET = os.getenv("OKX_API_SECRET", "")
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "")
OKX_BASE_URL = (os.getenv("OKX_BASE_URL") or "https://eea.okx.com").strip().rstrip("/")
if not OKX_BASE_URL.startswith("http"):
    OKX_BASE_URL = "https://" + OKX_BASE_URL
DEMO = os.getenv("OKX_DEMO", "1") == "1"  # 1 = compte démo, 0 = RÉEL

INST_ID_ENV = os.getenv("INST_ID", "").strip()  # vide = auto-détection du X-Perp
UNDERLYING = os.getenv("UNDERLYING", "INJ").upper()
SETTLE_CCY = os.getenv("SETTLE_CCY", "USDC").upper()

MGN_MODE = os.getenv("MGN_MODE", "isolated")  # isolated ou cross
LEVERAGE = Decimal(os.getenv("LEVERAGE", "3"))
RISK_PCT = Decimal(os.getenv("RISK_PCT", "0.01"))  # 0.01 = 1 % de la bankroll risqué par trade
DEFAULT_STOP_PCT = Decimal(os.getenv("DEFAULT_STOP_PCT", "0.03"))  # stop par défaut à 3 %
FEE_RATE = Decimal(os.getenv("FEE_RATE", "0.0005"))  # frais taker (0.05 %) pour /sl be
TRIGGER_PX_TYPE = os.getenv("TRIGGER_PX_TYPE", "last")  # last ou mark
MONITOR_SECONDS = int(os.getenv("MONITOR_SECONDS", "15"))

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

MODE_LABEL = "DÉMO" if DEMO else "RÉEL"

# Rempli au démarrage avec les infos de l'instrument
INST = {"id": "", "tick": Decimal("0.001"), "lot": Decimal("1"), "min": Decimal("1"), "ctval": Decimal("1")}
STATE = {"had_position": False, "last_nostop_alert": 0.0}
LOCK = asyncio.Lock()


class OKXError(Exception):
    pass


class TradeError(Exception):
    pass


# ---------------------------------------------------------------------------
# Utilitaires nombres
# ---------------------------------------------------------------------------
def D(x) -> Decimal:
    """Convertit en Decimal ; vide -> 0."""
    if x is None or x == "":
        return Decimal("0")
    return Decimal(str(x))


def q_step(x: Decimal, step: Decimal, rounding=ROUND_HALF_UP) -> Decimal:
    """Arrondit x au multiple de step."""
    return ((x / step).to_integral_value(rounding=rounding) * step).quantize(step)


def parse_price(s: str) -> Decimal:
    try:
        v = Decimal(s.replace(",", "."))
    except InvalidOperation:
        raise TradeError(f"Prix invalide : {s}")
    if v <= 0:
        raise TradeError(f"Prix invalide : {s}")
    return v


def fmt(x: Decimal) -> str:
    s = format(x, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s.replace(".", ",")


def money(x: Decimal) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")


# ---------------------------------------------------------------------------
# Client OKX (API REST v5)
# ---------------------------------------------------------------------------
class OKX:
    def __init__(self):
        self.http = httpx.AsyncClient(base_url=OKX_BASE_URL, timeout=10)

    def _headers(self, method: str, path: str, body: str) -> dict:
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        msg = ts + method + path + body
        sign = base64.b64encode(
            hmac.new(OKX_API_SECRET.encode(), msg.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "OK-ACCESS-KEY": OKX_API_KEY,
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": OKX_PASSPHRASE,
            "Content-Type": "application/json",
        }
        if DEMO:
            headers["x-simulated-trading"] = "1"
        return headers

    async def request(self, method: str, path: str, params: dict | None = None, body=None) -> list:
        if params:
            path = path + "?" + urlencode({k: v for k, v in params.items() if v is not None})
        body_str = json.dumps(body) if body is not None else ""
        r = await self.http.request(
            method, path, content=body_str or None, headers=self._headers(method, path, body_str)
        )
        try:
            data = r.json()
        except ValueError:
            raise OKXError(f"Réponse OKX illisible (HTTP {r.status_code})")
        if data.get("code") != "0":
            details = [
                d.get("sMsg") for d in (data.get("data") or []) if isinstance(d, dict) and d.get("sMsg")
            ]
            raise OKXError(f"OKX : {data.get('msg') or data.get('code')} {' / '.join(details)}".strip())
        return data.get("data") or []

    # --- Instrument -------------------------------------------------------
    async def find_instrument(self) -> dict:
        if INST_ID_ENV:
            for t in ("FUTURES", "SWAP"):
                try:
                    d = await self.request("GET", "/api/v5/public/instruments", {"instType": t, "instId": INST_ID_ENV})
                except OKXError:
                    continue
                if d:
                    return d[0]
            raise OKXError(f"Instrument {INST_ID_ENV} introuvable.")

        candidates = []
        for t in ("FUTURES", "SWAP"):
            try:
                d = await self.request("GET", "/api/v5/public/instruments", {"instType": t})
            except OKXError:
                continue
            candidates += [
                i for i in d
                if i["instId"].upper().startswith(UNDERLYING + "-")
                and "XPERP" in i["instId"].upper()
                and i.get("state") == "live"
            ]
        if not candidates:
            raise OKXError(
                f"Aucun X-Perp {UNDERLYING} trouvé. Renseigne INST_ID dans le .env avec le nom exact du contrat."
            )
        # Pendant un roll de contrat, on garde celui où on a déjà une position
        try:
            positions = await self.request("GET", "/api/v5/account/positions")
        except OKXError:
            positions = []
        open_ids = {p["instId"] for p in positions if D(p.get("pos")) != 0}
        for c in candidates:
            if c["instId"] in open_ids:
                return c
        candidates.sort(key=lambda i: int(i.get("expTime") or 0))
        return candidates[-1]  # contrat à l'échéance la plus lointaine

    # --- Lecture ----------------------------------------------------------
    async def last_price(self) -> Decimal:
        d = await self.request("GET", "/api/v5/market/ticker", {"instId": INST["id"]})
        return D(d[0]["last"])

    async def balance(self) -> tuple[Decimal, Decimal]:
        d = await self.request("GET", "/api/v5/account/balance", {"ccy": SETTLE_CCY})
        details = d[0].get("details") or [] if d else []
        if not details:
            return Decimal("0"), Decimal("0")
        det = details[0]
        eq = D(det.get("eq"))
        avail = D(det.get("availEq") or det.get("availBal"))
        return eq, avail

    async def get_position(self) -> dict | None:
        d = await self.request("GET", "/api/v5/account/positions", {"instId": INST["id"]})
        for p in d:
            if D(p.get("pos")) != 0:
                return p
        return None

    async def pending_tpsl(self) -> list:
        return await self.request(
            "GET", "/api/v5/trade/orders-algo-pending", {"ordType": "conditional,oco", "instId": INST["id"]}
        )

    async def last_realized_pnl(self) -> Decimal | None:
        try:
            d = await self.request("GET", "/api/v5/account/positions-history", {"instId": INST["id"], "limit": "1"})
            return D(d[0].get("realizedPnl")) if d else None
        except OKXError:
            return None

    # --- Écriture ---------------------------------------------------------
    async def market_order(self, side: str, sz: Decimal):
        await self.request("POST", "/api/v5/trade/order", body={
            "instId": INST["id"], "tdMode": MGN_MODE, "side": side, "ordType": "market", "sz": format(sz, "f"),
        })

    async def place_tpsl(self, direction: str, sl: Decimal | None, tp: Decimal | None):
        """Un seul ordre algo qui ferme 100 % de la position (SL et/ou TP, exécution au marché)."""
        if sl is None and tp is None:
            return
        body = {
            "instId": INST["id"],
            "tdMode": MGN_MODE,
            "side": "sell" if direction == "long" else "buy",
            "ordType": "oco" if (sl is not None and tp is not None) else "conditional",
            "closeFraction": "1",
            "reduceOnly": True,
        }
        if sl is not None:
            body.update(slTriggerPx=format(sl, "f"), slOrdPx="-1", slTriggerPxType=TRIGGER_PX_TYPE)
        if tp is not None:
            body.update(tpTriggerPx=format(tp, "f"), tpOrdPx="-1", tpTriggerPxType=TRIGGER_PX_TYPE)
        await self.request("POST", "/api/v5/trade/order-algo", body=body)

    async def amend_tpsl(self, algo_id: str, sl: Decimal | None, tp: Decimal | None, delete_tp: bool):
        """Modifie l'ordre SL/TP existant SUR PLACE : il n'est jamais retiré, même si OKX refuse."""
        body = {"instId": INST["id"], "algoId": algo_id}
        if sl is not None:
            body.update(newSlTriggerPx=format(sl, "f"), newSlOrdPx="-1", newSlTriggerPxType=TRIGGER_PX_TYPE)
        if tp is not None:
            body.update(newTpTriggerPx=format(tp, "f"), newTpOrdPx="-1", newTpTriggerPxType=TRIGGER_PX_TYPE)
        elif delete_tp:
            body.update(newTpTriggerPx="0", newTpOrdPx="0")  # 0 = supprime l'objectif
        await self.request("POST", "/api/v5/trade/amend-algos", body=body)

    async def cancel_algos(self, algos: list):
        if algos:
            await self.request("POST", "/api/v5/trade/cancel-algos",
                               body=[{"algoId": a["algoId"], "instId": INST["id"]} for a in algos])

    async def close_position(self):
        await self.request("POST", "/api/v5/trade/close-position",
                           body={"instId": INST["id"], "mgnMode": MGN_MODE, "autoCxl": True})


okx: OKX  # initialisé dans post_init


# ---------------------------------------------------------------------------
# Logique de trading
# ---------------------------------------------------------------------------
def pos_direction(p: dict) -> str:
    if p.get("posSide") in ("long", "short"):
        return p["posSide"]
    return "long" if D(p["pos"]) > 0 else "short"


def check_levels(direction: str, ref: Decimal, sl: Decimal | None, tp: Decimal | None):
    if direction == "long":
        if sl is not None and sl >= ref:
            raise TradeError(f"Pour un long, le stop ({fmt(sl)}) doit être SOUS le prix actuel ({fmt(ref)}).")
        if tp is not None and tp <= ref:
            raise TradeError(f"Pour un long, l'objectif ({fmt(tp)}) doit être AU-DESSUS du prix actuel ({fmt(ref)}).")
    else:
        if sl is not None and sl <= ref:
            raise TradeError(f"Pour un short, le stop ({fmt(sl)}) doit être AU-DESSUS du prix actuel ({fmt(ref)}).")
        if tp is not None and tp >= ref:
            raise TradeError(f"Pour un short, l'objectif ({fmt(tp)}) doit être SOUS le prix actuel ({fmt(ref)}).")


async def current_tpsl() -> tuple[list, Decimal | None, Decimal | None]:
    algos = await okx.pending_tpsl()
    sl = tp = None
    for a in algos:
        if a.get("slTriggerPx"):
            sl = D(a["slTriggerPx"])
        if a.get("tpTriggerPx"):
            tp = D(a["tpTriggerPx"])
    return algos, sl, tp


async def update_tpsl(direction: str, sl: Decimal | None, tp: Decimal | None):
    """
    Met à jour le SL/TP. Règle d'or : un stop existant n'est JAMAIS retiré.
    1) On modifie l'ordre existant sur place (amend).
    2) Si OKX refuse et qu'il y a un stop actif, on le laisse tel quel et on prévient.
    3) Annuler/reposer n'est fait que s'il n'y a aucun stop à perdre.
    """
    algos, old_sl, old_tp = await current_tpsl()

    if not algos:
        await okx.place_tpsl(direction, sl, tp)
        return

    error = "plusieurs ordres SL/TP trouvés"
    if len(algos) == 1:
        try:
            await okx.amend_tpsl(algos[0]["algoId"], sl, tp, delete_tp=(tp is None and old_tp is not None))
        except Exception as e:
            error = str(e)
        else:
            await asyncio.sleep(0.5)
            _, new_sl, new_tp = await current_tpsl()
            if new_sl == sl and new_tp == tp:
                return
            raise TradeError(
                f"OKX a accepté, mais les valeurs actives sont : stop {fmt(new_sl) if new_sl is not None else 'AUCUN'}, "
                f"objectif {fmt(new_tp) if new_tp is not None else 'aucun'}. Vérifie avec /statut."
            )

    if old_sl is not None:
        raise TradeError(f"Modification refusée par OKX ({error}).\n🛑 Ton ancien stop à {fmt(old_sl)} est TOUJOURS ACTIF.")

    # Aucun stop actif : on peut annuler et reposer sans rien perdre
    await okx.cancel_algos(algos)
    await okx.place_tpsl(direction, sl, tp)


async def need_position() -> dict:
    pos = await okx.get_position()
    if not pos:
        raise TradeError("Aucune position ouverte.")
    return pos


async def open_position(direction: str, sl: Decimal | None, tp: Decimal | None) -> str:
    if await okx.get_position():
        raise TradeError("Une position est déjà ouverte. /statut pour la voir, /fermer pour la fermer.")

    last = await okx.last_price()
    if sl is None:
        sl = last * (1 - DEFAULT_STOP_PCT) if direction == "long" else last * (1 + DEFAULT_STOP_PCT)
    sl = q_step(sl, INST["tick"])
    tp = q_step(tp, INST["tick"]) if tp is not None else None
    check_levels(direction, last, sl, tp)

    eq, avail = await okx.balance()
    if eq <= 0:
        raise TradeError(f"Solde {SETTLE_CCY} nul.")

    # Taille : on risque RISK_PCT de la bankroll entre l'entrée et le stop
    risk = eq * RISK_PCT
    dist = abs(last - sl)
    contracts = q_step(risk / dist / INST["ctval"], INST["lot"], ROUND_DOWN)
    max_ct = q_step(avail * LEVERAGE * Decimal("0.95") / (last * INST["ctval"]), INST["lot"], ROUND_DOWN)
    capped = contracts > max_ct
    contracts = min(contracts, max_ct)
    if contracts < INST["min"]:
        raise TradeError(
            f"Taille trop petite ({fmt(contracts)} contrat(s), minimum {fmt(INST['min'])}). "
            f"Stop trop loin ou bankroll trop faible."
        )

    await okx.market_order("buy" if direction == "long" else "sell", contracts)

    pos = None
    for _ in range(10):
        await asyncio.sleep(0.5)
        pos = await okx.get_position()
        if pos:
            break
    if not pos:
        raise TradeError("Ordre envoyé mais position introuvable : vérifie tout de suite sur OKX !")

    try:
        await okx.place_tpsl(direction, sl, tp)
    except Exception as e:
        try:
            await okx.close_position()
        except Exception as e2:
            raise TradeError(f"Le stop n'a pas pu être posé ({e}) et la fermeture a échoué ({e2}).\n"
                             "🚨 Position OUVERTE SANS STOP : ferme-la tout de suite sur OKX !")
        raise TradeError(f"Le stop n'a pas pu être posé ({e}). Position FERMÉE par sécurité.")

    STATE["had_position"] = True
    entry = D(pos["avgPx"])
    coins = contracts * INST["ctval"]
    real_risk = abs(entry - sl) * coins
    label = "🟢 LONG" if direction == "long" else "🔴 SHORT"
    lines = [
        f"{label} ouvert [{MODE_LABEL}]",
        f"{fmt(contracts)} contrat(s) = {fmt(coins)} {UNDERLYING} @ {fmt(entry)}",
        f"🛑 Stop : {fmt(sl)} (risque ≈ {money(real_risk)} {SETTLE_CCY})",
        f"🎯 Objectif : {fmt(tp) if tp is not None else 'aucun'}",
    ]
    if capped:
        lines.append("⚠️ Taille réduite : marge disponible insuffisante pour le risque visé.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Commandes
# ---------------------------------------------------------------------------
def help_text() -> str:
    return (
        f"🤖 Bot de commandes prêt [{MODE_LABEL}].\n"
        f"Contrat : {INST['id']}\n"
        "Commandes :\n"
        "/achat [stop] [objectif] : long immédiat\n"
        "/vente [stop] [objectif] : short immédiat\n"
        "/sl <prix> : déplace le stop (/sl be = entrée + frais)\n"
        "/tp <prix> : fixe ou déplace l'objectif (/tp off = le retire)\n"
        "/fermer : ferme la position\n"
        "/statut : position et bankroll\n"
        "Exemple : /achat 7,10 7,60 (stop 7,10, objectif 7,60). "
        "Sans prix : stop par défaut, pas d'objectif."
    )


def guarded(fn):
    """Vérifie l'utilisateur, empêche deux ordres simultanés, gère les erreurs."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user is None or update.effective_user.id != ALLOWED_USER_ID:
            return
        async with LOCK:
            try:
                msg = await fn(context.args or [])
            except (TradeError, OKXError) as e:
                msg = f"❌ {e}"
            except httpx.HTTPError as e:
                msg = f"❌ Erreur réseau : {e}"
            except Exception as e:
                log.exception("Erreur inattendue")
                msg = f"❌ Erreur inattendue : {e}"
        await update.message.reply_text(msg)
    return wrapper


def parse_open_args(args: list) -> tuple[Decimal | None, Decimal | None]:
    sl = parse_price(args[0]) if len(args) >= 1 else None
    tp = parse_price(args[1]) if len(args) >= 2 else None
    return sl, tp


@guarded
async def cmd_start(args):
    return help_text()


@guarded
async def cmd_achat(args):
    return await open_position("long", *parse_open_args(args))


@guarded
async def cmd_vente(args):
    return await open_position("short", *parse_open_args(args))


@guarded
async def cmd_sl(args):
    if not args:
        raise TradeError("Usage : /sl <prix> ou /sl be")
    pos = await need_position()
    direction = pos_direction(pos)
    entry = D(pos["avgPx"])
    be = args[0].lower() == "be"
    if be:
        if direction == "long":
            new_sl = q_step(entry * (1 + 2 * FEE_RATE), INST["tick"], ROUND_UP)
        else:
            new_sl = q_step(entry * (1 - 2 * FEE_RATE), INST["tick"], ROUND_DOWN)
    else:
        new_sl = q_step(parse_price(args[0]), INST["tick"])
    last = await okx.last_price()
    check_levels(direction, last, new_sl, None)
    _, _, tp = await current_tpsl()
    await update_tpsl(direction, new_sl, tp)
    return f"✅ Stop déplacé à {fmt(new_sl)}" + (" (break-even + frais)" if be else "")


@guarded
async def cmd_tp(args):
    if not args:
        raise TradeError("Usage : /tp <prix> ou /tp off")
    pos = await need_position()
    direction = pos_direction(pos)
    _, sl, _ = await current_tpsl()
    if args[0].lower() == "off":
        await update_tpsl(direction, sl, None)
        msg = "✅ Objectif retiré."
    else:
        new_tp = q_step(parse_price(args[0]), INST["tick"])
        last = await okx.last_price()
        check_levels(direction, last, None, new_tp)
        await update_tpsl(direction, sl, new_tp)
        msg = f"✅ Objectif fixé à {fmt(new_tp)}"
    if sl is None:
        msg += "\n⚠️ Attention : aucun stop sur cette position."
    return msg


@guarded
async def cmd_fermer(args):
    await need_position()
    await okx.close_position()  # d'abord fermer : si OKX refuse, le stop reste en place
    STATE["had_position"] = False
    try:
        algos, _, _ = await current_tpsl()
        await okx.cancel_algos(algos)  # puis retirer le stop/objectif devenu inutile
    except Exception as e:
        log.warning("Nettoyage algos après fermeture : %s", e)
    await asyncio.sleep(1.5)
    pnl = await okx.last_realized_pnl()
    msg = f"✅ Position fermée [{MODE_LABEL}]."
    if pnl is not None:
        msg += f"\nPnL réalisé : {money(pnl)} {SETTLE_CCY}"
    return msg


@guarded
async def cmd_statut(args):
    eq, avail = await okx.balance()
    lines = [f"📊 Statut [{MODE_LABEL}] - {INST['id']}"]
    pos = await okx.get_position()
    if pos:
        direction = pos_direction(pos)
        size = abs(D(pos["pos"]))
        _, sl, tp = await current_tpsl()
        lines += [
            f"{'🟢 LONG' if direction == 'long' else '🔴 SHORT'} {fmt(size)} contrat(s) = "
            f"{fmt(size * INST['ctval'])} {UNDERLYING}",
            f"Entrée : {fmt(D(pos['avgPx']))} | Mark : {fmt(D(pos.get('markPx')))}",
            f"PnL latent : {money(D(pos.get('upl')))} {SETTLE_CCY} ({D(pos.get('uplRatio')) * 100:.2f} %)",
            f"🛑 Stop : {fmt(sl) if sl is not None else '⚠️ AUCUN'} | 🎯 Objectif : {fmt(tp) if tp is not None else 'aucun'}",
            f"Levier : x{pos.get('lever')} | Liquidation : {fmt(D(pos.get('liqPx'))) if pos.get('liqPx') else '-'}",
        ]
    else:
        lines.append("Aucune position ouverte.")
    lines.append(f"💰 Bankroll : {money(eq)} {SETTLE_CCY} (dispo {money(avail)})")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Surveillance : prévient quand OKX ferme la position (SL/TP/liquidation)
# ---------------------------------------------------------------------------
async def monitor(context: ContextTypes.DEFAULT_TYPE):
    if LOCK.locked():
        return
    msg = None
    async with LOCK:
        try:
            pos = await okx.get_position()
            if pos:
                STATE["had_position"] = True
                # Filet de sécurité : alerte toutes les 60 s si la position n'a pas de stop
                _, sl, _ = await current_tpsl()
                now = time.monotonic()
                if sl is None and now - STATE["last_nostop_alert"] > 60:
                    STATE["last_nostop_alert"] = now
                    msg = (f"⚠️ ALERTE : ta position {UNDERLYING} n'a AUCUN STOP.\n"
                           "Pose-en un avec /sl <prix> ou ferme avec /fermer.")
            elif STATE["had_position"]:
                STATE["had_position"] = False
                try:
                    algos, _, _ = await current_tpsl()
                    await okx.cancel_algos(algos)  # nettoie un éventuel ordre restant
                except Exception as e:
                    log.warning("Nettoyage algos : %s", e)
                pnl = await okx.last_realized_pnl()
                msg = "🔔 Position fermée par OKX (stop, objectif ou liquidation)."
                if pnl is not None:
                    msg += f"\nPnL réalisé : {money(pnl)} {SETTLE_CCY}"
        except Exception as e:
            log.warning("Surveillance : %s", e)
            return
    if msg:
        await context.bot.send_message(ALLOWED_USER_ID, msg)


# ---------------------------------------------------------------------------
# Démarrage
# ---------------------------------------------------------------------------
async def post_init(app: Application):
    global okx
    okx = OKX()

    inst = await okx.find_instrument()
    INST.update(
        id=inst["instId"],
        tick=D(inst["tickSz"]),
        lot=D(inst["lotSz"]),
        min=D(inst["minSz"]),
        ctval=D(inst["ctVal"]),
    )
    log.info("Instrument : %s (tick %s, lot %s, ctVal %s)", INST["id"], INST["tick"], INST["lot"], INST["ctval"])

    # Mode de position : le bot fonctionne en mode "net" (one-way)
    cfg = await okx.request("GET", "/api/v5/account/config")
    if cfg and cfg[0].get("posMode") != "net_mode":
        try:
            await okx.request("POST", "/api/v5/account/set-position-mode", body={"posMode": "net_mode"})
            log.info("Mode de position passé en one-way (net_mode).")
        except OKXError as e:
            log.warning("Impossible de passer en one-way : %s", e)

    try:
        await okx.request("POST", "/api/v5/account/set-leverage", body={
            "instId": INST["id"], "lever": format(LEVERAGE, "f"), "mgnMode": MGN_MODE,
        })
    except OKXError as e:
        log.warning("Levier non modifié : %s", e)

    STATE["had_position"] = await okx.get_position() is not None
    app.job_queue.run_repeating(monitor, interval=MONITOR_SECONDS, first=MONITOR_SECONDS)
    await app.bot.send_message(ALLOWED_USER_ID, help_text())


async def post_shutdown(app: Application):
    await okx.http.aclose()


def main():
    missing = [n for n in ("TELEGRAM_TOKEN", "OKX_API_KEY", "OKX_API_SECRET", "OKX_PASSPHRASE")
               if not os.getenv(n)]
    if missing or not ALLOWED_USER_ID:
        raise SystemExit(f"Config manquante dans .env : {', '.join(missing) or 'ALLOWED_USER_ID'}")

    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "aide"], cmd_start))
    app.add_handler(CommandHandler("achat", cmd_achat))
    app.add_handler(CommandHandler("vente", cmd_vente))
    app.add_handler(CommandHandler("sl", cmd_sl))
    app.add_handler(CommandHandler("tp", cmd_tp))
    app.add_handler(CommandHandler("fermer", cmd_fermer))
    app.add_handler(CommandHandler("statut", cmd_statut))
    log.info("Bot démarré [%s]", MODE_LABEL)
    app.run_polling()


if __name__ == "__main__":
    main()
