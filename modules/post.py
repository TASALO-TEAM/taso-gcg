"""Módulo post - /post: publicar un texto a mano en Telegram, Hive (Wave y Snap) y Nostr.

Solo SUDO y solo por privado. Flujo: eliges destinos → escribes el texto → vista previa con el largo
real por destino → 🧪 Probar (no envía) o 📤 Publicar. El borrador vive en `context.user_data` (caduca
solo y no toca la base). Reutiliza los destinos, cuentas y claves de /pub (modules/publisher/manual.py).
"""

import asyncio
import html
import time

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from core.config import SUDO_USERS
from core.registry import Cmd
from core.ui import cb, guard_callback, mostrar, parse
from modules.publisher import manual
from utils.decorators import sudo_only

__mod_name__ = "Publicar a mano"

COMMANDS = (
    Cmd("post", "Publicar texto y/o imágenes a mano en Telegram, Hive y Nostr", level="sudo", ambito="privado", topic="pub", menu=True),
)

NS = "post"
CLAVE = "post"
CADUCA_S = 1800
PAUSA_ALBUM = 1.0                  # espera a que lleguen todas las fotos de un álbum antes de mostrar la previa
ICONO = {"ok": "✅", "simulado": "🧪", "error": "❌"}


def _e(x) -> str:
    return html.escape(str(x))


# ---------- pantallas puras ----------
def pantalla_destinos(ops: list[dict], sel: set, aviso: str = "") -> tuple[str, InlineKeyboardMarkup]:
    lineas = ["✍️ <b>Nuevo post</b>", ""]
    filas = []
    if ops:
        lineas.append("Elige dónde publicar:")
        for i, op in enumerate(ops):
            filas.append([B(("☑️ " if i in sel else "⬜ ") + op["label"], callback_data=cb(NS, "t", i))])
    else:
        lineas.append("No hay destinos disponibles. Añade una cuenta con su clave en /pub → Cuentas.")
    if aviso:
        lineas += ["", aviso]
    filas.append([B("➡️ Siguiente", callback_data=cb(NS, "ok")), B("✖️ Cerrar", callback_data=cb(NS, "x"))])
    return "\n".join(lineas), InlineKeyboardMarkup(filas)


def pantalla_texto(cambiar_destinos: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    texto = ("✍️ Escribe el texto del post (un solo mensaje) o envía hasta "
             f"{manual.MAX_FOTOS} fotos (el pie de la foto es el texto; puede ir sin texto).\n"
             "Se publica tal cual en cada destino; en Hive y Nostr puedes usar Markdown.\n"
             "Las fotos van como foto, no como archivo. Para un blog de Hive, empieza con «# Título» en la primera línea.")
    fila = [B("✖️ Cerrar", callback_data=cb(NS, "x"))]
    if cambiar_destinos:
        fila.insert(0, B("🎯 Destinos", callback_data=cb(NS, "ed")))
    return texto, InlineKeyboardMarkup([fila])


def pantalla_previa(ops: list[dict], sel: set, texto: str, hecho: dict, aviso: str = "",
                    confirmar_blog: bool = False, fotos: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    corto = texto if len(texto) <= 900 else texto[:900] + "…"
    cuerpo = f"<pre>{_e(corto)}</pre>" if texto else "<i>(solo imágenes)</i>"
    extra = f" · 🖼 {fotos} imagen{'es' if fotos != 1 else ''}" if fotos else ""
    lineas = ["👁 <b>Vista previa</b>", cuerpo, f"<b>Destinos</b> · {len(texto)} caracteres{extra}"]
    hay_problema = False
    for i in sorted(sel):
        op = ops[i]
        if i in hecho:
            lineas.append(f"✅ {_e(op['label'])} · {_e(hecho[i])}")
            continue
        p = manual.problema(texto, op, fotos)
        hay_problema = hay_problema or p is not None
        lineas.append(f"⚠️ {_e(op['label'])} · {_e(p)}" if p else f"▫️ {_e(op['label'])}")
    pendientes = [i for i in sel if i not in hecho]
    if hay_problema:
        lineas += ["", "Corrige el texto o quita el destino que no admite este largo. No recorto nada por mi cuenta."]
    if aviso:
        lineas += ["", aviso]
    if confirmar_blog:
        lineas += ["", "⚠️ Un blog de Hive no se puede retirar una vez publicado. ¿Publicar?"]
        return "\n".join(lineas), InlineKeyboardMarkup([[B("✅ Sí, publicar", callback_data=cb(NS, "pb", "c")),
                                                         B("↩️ Volver", callback_data=cb(NS, "v"))]])
    filas = []
    if pendientes and not hay_problema:
        publicar = f"🔁 Reintentar ({len(pendientes)})" if hecho else f"📤 Publicar ({len(pendientes)})"
        filas.append([B("🧪 Probar", callback_data=cb(NS, "p")), B(publicar, callback_data=cb(NS, "pb"))])
    if not hecho:                       # tras un envío el texto y los destinos quedan fijos
        filas.append([B("✏️ Texto", callback_data=cb(NS, "et")), B("🎯 Destinos", callback_data=cb(NS, "ed"))])
        if fotos:
            filas.append([B("🗑 Quitar imágenes", callback_data=cb(NS, "qf"))])
    filas.append([B("✖️ Cerrar", callback_data=cb(NS, "x"))])
    return "\n".join(lineas), InlineKeyboardMarkup(filas)


def resumen(ops: list[dict], resultados: dict, simular: bool) -> str:
    partes = ["🧪 <b>Prueba</b> (no se envió nada)" if simular else "📤 <b>Resultado</b>"]
    for i, r in sorted(resultados.items()):
        estado = "error" if not r.ok else ("simulado" if (simular or r.simulado) else "ok")
        linea = f"{ICONO[estado]} {_e(ops[i]['label'])}"
        if r.url:
            linea += f" · {_e(r.url)}"
        if r.error:
            linea += f" · {_e(r.error[:120])}"
        partes.append(linea)
    return "\n".join(partes)


# ---------- estado del borrador ----------
def _estado(user_data: dict) -> dict | None:
    st = user_data.get(CLAVE)
    if st is not None and time.monotonic() - st["t"] > CADUCA_S:
        user_data.pop(CLAVE, None)
        return None
    if st is not None:
        st["t"] = time.monotonic()
    return st


def _privado(update: Update) -> bool:
    return update.effective_chat.type == "private"


async def _despachar(accion: str, a: tuple, user_data: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    st = _estado(user_data)
    if st is None:
        raise ValueError("El borrador caducó. Escribe /post para empezar de nuevo.")
    ops, sel = st["ops"], st["sel"]

    def previa(aviso: str = "", **k):
        return pantalla_previa(ops, sel, st["texto"] or "", st["hecho"], aviso, fotos=len(st["fotos"]), **k)

    if accion == "x":
        user_data.pop(CLAVE, None)
        return "✖️ Cerrado. Escribe /post para uno nuevo.", None
    if accion in ("t", "ed", "et", "qf") and st["hecho"]:
        raise ValueError("Ya hay envíos hechos: escribe /post para un post nuevo.")
    if accion == "t":
        i = int(a[0])
        if not 0 <= i < len(ops):
            raise ValueError("Botón antiguo")
        sel.symmetric_difference_update({i})
        return pantalla_destinos(ops, sel)
    if accion == "ed":
        st["paso"] = "destinos"
        return pantalla_destinos(ops, sel)
    if accion == "ok":
        if not sel:
            return pantalla_destinos(ops, sel, "Elige al menos un destino.")
        if st["texto"] or st["fotos"]:
            st["paso"] = "previa"
            return previa()
        st["paso"] = "texto"
        return pantalla_texto()
    if accion == "et":
        st["paso"] = "texto"
        return pantalla_texto()
    if accion == "qf":
        st["fotos"].clear()
        st["urls"].clear()
        return previa()
    if accion == "v":
        return previa()
    if accion in ("p", "pb"):
        if not sel or not (st["texto"] or st["fotos"]):
            raise ValueError("Falta elegir destinos o escribir el texto.")
        if st["ocupado"]:
            raise ValueError("Ya se está publicando; espera el resultado.")
        if any(manual.problema(st["texto"] or "", ops[i], len(st["fotos"])) for i in sel if i not in st["hecho"]):
            return previa()
        if accion == "pb" and "c" not in a and any(ops[i]["tipo"] == "hive_blog" for i in sel if i not in st["hecho"]):
            return previa(confirmar_blog=True)
        simular = accion == "p"
        st["ocupado"] = True
        try:
            resultados = await manual.publicar_lote(ops, sel, st["texto"] or "", simular, st["hecho"],
                                                    fotos=tuple(st["fotos"]), urls=st["urls"])
        finally:
            st["ocupado"] = False
        return previa(resumen(ops, resultados, simular))
    raise ValueError("Botón antiguo")


# ---------- handlers ----------
@sudo_only
async def post_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _privado(update):
        await update.effective_message.reply_text("🔒 Abre /post por privado conmigo.")
        return
    ops = await manual.opciones()
    context.user_data[CLAVE] = {"t": time.monotonic(), "ops": ops, "sel": set(), "texto": None,
                                "paso": "destinos", "hecho": {}, "ocupado": False, "fotos": [], "urls": []}
    texto, teclado = pantalla_destinos(ops, set())
    await update.effective_message.reply_text(texto, parse_mode=ParseMode.HTML, reply_markup=teclado)


@guard_callback("sudo")  # ya responde la query: aquí no se llama a query.answer()
async def _on_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parsed = parse(update.callback_query.data or "")
    args = parsed[1] if parsed else ()
    try:
        texto, teclado = await _despachar(args[0] if args else "", args[1:], context.user_data)
    except (ValueError, IndexError) as e:
        texto, teclado = f"⚠️ {_e(e)}", None
    await mostrar(update, texto, teclado)


async def _on_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Respuesta de texto cuando el borrador espera el cuerpo del post. Si no, no hace nada."""
    msg = update.effective_message
    user = update.effective_user
    if not (msg and msg.text and user and user.id in SUDO_USERS and _privado(update)):
        return
    st = _estado(context.user_data)
    if st is None or st["paso"] != "texto":
        return
    st["texto"] = msg.text.strip()
    st["paso"] = "previa"
    texto, teclado = pantalla_previa(st["ops"], st["sel"], st["texto"], st["hecho"], fotos=len(st["fotos"]))
    await msg.chat.send_message(texto, parse_mode=ParseMode.HTML, reply_markup=teclado)


async def _previa_tarde(chat, st: dict):
    await asyncio.sleep(PAUSA_ALBUM)
    texto, teclado = pantalla_previa(st["ops"], st["sel"], st["texto"] or "", st["hecho"], fotos=len(st["fotos"]))
    await chat.send_message(texto, parse_mode=ParseMode.HTML, reply_markup=teclado)


async def _on_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Una foto (con pie opcional = texto) mientras el borrador espera texto o está en la previa. Guarda solo el
    file_id; la previa sale una vez, un instante después de la última foto, para que un álbum no la repita."""
    msg = update.effective_message
    user = update.effective_user
    if not (msg and msg.photo and user and user.id in SUDO_USERS and _privado(update)):
        return
    st = _estado(context.user_data)
    if st is None or st["paso"] not in ("texto", "previa") or st["hecho"]:
        return
    if len(st["fotos"]) >= manual.MAX_FOTOS:
        await msg.chat.send_message(f"⚠️ Máximo {manual.MAX_FOTOS} imágenes por post.")
        return
    st["fotos"].append(msg.photo[-1].file_id)
    if msg.caption:
        st["texto"] = msg.caption.strip()
    st["paso"] = "previa"
    if st.get("tarea"):
        st["tarea"].cancel()
    st["tarea"] = asyncio.create_task(_previa_tarde(msg.chat, st))


def register(application: Application, sudo_users):
    application.add_handler(CommandHandler("post", post_cmd))
    application.add_handler(CallbackQueryHandler(_on_post, pattern=f"^{NS}:"))
    # group=8: aparte de /pub (group=7); sin borrador esperando texto devuelve enseguida.
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, _on_texto), group=8)
    application.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, _on_foto), group=8)
