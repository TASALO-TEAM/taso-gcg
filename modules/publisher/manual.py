"""Publicación manual (/post): arma las opciones de destino, valida el texto y publica a mano.

Reutiliza las mismas funciones de destino, cuentas y claves cifradas que el planificador: aquí no
hay otra forma de hablar con Hive, Nostr o Telegram. Un texto, varios destinos; cada destino adapta.

Reglas:
- Nunca se recorta a ciegas: si el texto no cabe en un destino, `problema()` lo dice y el panel no deja publicar.
- Un destino que ya salió bien no se repite (`hecho`); un reintento solo toca los que fallaron.
- Hive admite un comentario cada 3 s por cuenta: Wave y Snap con la misma cuenta se espacian.
"""

import asyncio
import time

from modules.publisher import destinos, destinos_hive, destinos_nostr, hive, store  # noqa: F401  (registran los destinos)
from modules.publisher.base import CTX, DESTINOS, Contenido, Resultado
from modules.publisher.cuentas import _quien
from modules.publisher.fuentes import _H1, _separar_titulo
from modules.publisher.scheduler import _limpiar

LIMITE_TELEGRAM = 4096
PAUSA_HIVE = 4.0                                    # segundos entre comentarios de una misma cuenta
TITULO_MAX = 255                                    # largo máximo del título de un post de Hive
MAX_FOTOS = 4                                       # imágenes por post
MAX_BYTES_FOTO = 5 * 1024 * 1024                    # tope por imagen al subirla a Hive
RESERVA_URL = 100                                   # largo estimado de una imagen en markdown (para el tope de un microblog)
_NOMBRE = {"hive_wave": "Wave", "hive_snap": "Snap", "hive_thread": "Thread", "hive_blog": "Blog", "nostr": "Nostr"}


def titulo_y_cuerpo(texto: str) -> tuple[str | None, str]:
    """Blog de Hive: el primer `# encabezado` es el título y sale del cuerpo. Sin encabezado → (None, texto)."""
    if not _H1.search(texto or ""):
        return None, texto
    titulo, cuerpo = _separar_titulo(texto)
    return titulo, cuerpo or ""


async def opciones() -> list[dict]:
    """Destinos disponibles ahora: canales de Telegram ya configurados y cuentas activas con clave."""
    ops = [{"tipo": "telegram", "cuenta_id": None, "params": {"chat": chat}, "tope": LIMITE_TELEGRAM,
            "label": f"Telegram {chat}"} for chat in await store.canales_telegram()]
    for c in await store.listar_cuentas():
        if not c["activa"] or not c["tiene_secreto"]:
            continue
        tipos = ("hive_wave", "hive_snap", "hive_thread", "hive_blog") if c["red"] == "hive" else ("nostr",)
        tope = c["params"].get("max_chars")
        for tipo in tipos:
            op = {"tipo": tipo, "cuenta_id": c["id"], "params": {}, "label": f"{_NOMBRE[tipo]} {_quien(c)}",
                  "tope": tope if isinstance(tope, int) and tope > 1 and tipo != "hive_blog" else None}
            if tipo == "hive_blog" and not (c["params"].get("comunidad") or c["params"].get("tags")):
                op["falta"] = "la cuenta no tiene comunidad ni tags (configúralo en /pub → Cuentas)"
            ops.append(op)
    return ops


def _problema_blog(texto: str, op: dict) -> str | None:
    if op.get("falta"):
        return op["falta"]
    titulo, cuerpo = titulo_y_cuerpo(texto)
    if not titulo:
        return "el blog necesita título: empieza el texto con «# Título»"
    if len(titulo) > TITULO_MAX:
        return f"título muy largo: {len(titulo)} de {TITULO_MAX} caracteres"
    if not cuerpo.strip():
        return "el blog no tiene cuerpo bajo el título"
    return None


def problema(texto: str, op: dict, fotos: int = 0) -> str | None:
    """Motivo por el que este texto (y sus imágenes) no se puede publicar en este destino (None si está bien)."""
    texto = texto or ""
    if not texto.strip() and not fotos:
        return "texto vacío"
    if op.get("tipo") == "hive_blog":
        return _problema_blog(texto, op)
    tope = op.get("tope")
    largo = len(texto) + (RESERVA_URL * fotos if op.get("tipo") != "telegram" else 0)  # el enlace de cada imagen ocupa sitio
    if tope and largo > tope:
        return f"no cabe: {largo} de {tope} caracteres"
    return None


async def _descargar(file_id: str) -> bytes:
    bot = CTX.get("bot")
    if bot is None:
        raise RuntimeError("el bot de Telegram no está disponible")
    datos = bytes(await (await bot.get_file(file_id)).download_as_bytearray())
    if len(datos) > MAX_BYTES_FOTO:
        raise ValueError(f"imagen de más de {MAX_BYTES_FOTO // 1024 // 1024} MB")
    return datos


async def subir_imagenes(ops: list[dict], indices, fotos: list, urls: list) -> None:
    """Sube las fotos a images.hive.blog UNA vez y deja las URL en `urls` (sirven a todos los destinos y a los
    reintentos). Usa la cuenta Hive de un destino elegido; si solo hay Nostr, la primera cuenta Hive que haya."""
    if urls:
        return
    hive_ops = [i for i in sorted(indices) if ops[i]["tipo"].startswith("hive")] or \
               [i for i, o in enumerate(ops) if o["tipo"].startswith("hive")]
    if not hive_ops:
        raise RuntimeError("hace falta una cuenta de Hive para alojar las imágenes")
    cuenta = await store.get_cuenta(ops[hive_ops[0]]["cuenta_id"])
    secreto = await store.obtener_secreto(ops[hive_ops[0]]["cuenta_id"])
    try:
        nuevas = [await hive.subir_imagen(cuenta["nombre"], secreto, await _descargar(f)) for f in fotos]
    except Exception as e:
        raise RuntimeError(_limpiar(f"{type(e).__name__}: {e}", secreto)) from None
    urls.extend(nuevas)


def _con_imagenes(tipo: str, texto: str, urls) -> str:
    """Añade las imágenes al texto: markdown en Hive, el enlace suelto en Nostr."""
    bloque = "\n".join(urls) if tipo == "nostr" else "\n\n".join(f"![]({u})" for u in urls)
    return f"{texto}\n\n{bloque}".strip()


async def publicar(op: dict, texto: str, simular: bool, fotos=(), urls=()) -> Resultado:
    secreto = None
    try:
        fn = DESTINOS[op["tipo"]]
        cuenta = None
        if op["cuenta_id"]:
            cuenta = await store.get_cuenta(op["cuenta_id"])
            if not cuenta or not cuenta["activa"]:
                raise RuntimeError("la cuenta está inactiva o fue borrada")
            if not simular:
                secreto = await store.obtener_secreto(op["cuenta_id"])
        titulo, cuerpo = titulo_y_cuerpo(texto) if op["tipo"] == "hive_blog" else ("", texto)
        extra = {}
        if op["tipo"] == "telegram":
            if fotos:
                extra["fotos"] = list(fotos)             # Telegram las reenvía por file_id
        elif urls:                                       # Hive y Nostr: las imágenes ya subidas, al final del texto
            cuerpo, texto = _con_imagenes(op["tipo"], cuerpo, urls), _con_imagenes(op["tipo"], texto, urls)
            tope = op.get("tope")
            if tope and op["tipo"] != "hive_blog" and len(texto) > tope:   # el largo real ya con los enlaces
                raise ValueError(f"no cabe con las imágenes: {len(texto)} de {tope} caracteres")
        contenido = Contenido(titulo=titulo or "", cuerpo_md=cuerpo, texto_corto=texto, extra=extra)
        return await fn(contenido, {"tipo": op["tipo"], "params": op["params"]}, cuenta, secreto, simular)
    except Exception as e:
        return Resultado(False, error=_limpiar(f"{type(e).__name__}: {e}", secreto)[:300])


async def publicar_lote(ops: list[dict], indices, texto: str, simular: bool, hecho: dict,
                        fotos=(), urls: list | None = None) -> dict[int, Resultado]:
    """Publica `indices` de `ops`, uno a uno. `hecho` (índice → url) se actualiza con lo que sale bien
    de verdad y lo ya hecho se salta. Devuelve el resultado de lo intentado.
    `fotos` son file_id de Telegram; `urls` guarda las ya subidas a Hive para no repetir la subida al reintentar."""
    resultados: dict[int, Resultado] = {}
    ultimo: dict = {}                                # cuenta → instante del último comentario de Hive
    urls = [] if urls is None else urls
    pendientes = [i for i in sorted(indices) if i not in hecho]
    falla_fotos = None
    if fotos and not simular and any(ops[i]["tipo"] != "telegram" for i in pendientes):
        try:
            await subir_imagenes(ops, pendientes, list(fotos), urls)
        except Exception as e:
            falla_fotos = f"no se pudieron subir las imágenes: {e}"[:300]
    for i in pendientes:
        op = ops[i]
        if falla_fotos and op["tipo"] != "telegram":
            resultados[i] = Resultado(False, error=falla_fotos)
            continue
        es_hive = op["tipo"].startswith("hive")
        if es_hive and not simular:
            espera = PAUSA_HIVE - (time.monotonic() - ultimo.get(op["cuenta_id"], -PAUSA_HIVE))
            if espera > 0:
                await asyncio.sleep(espera)
        r = await publicar(op, texto, simular, fotos, tuple(urls))
        if es_hive and not simular:
            ultimo[op["cuenta_id"]] = time.monotonic()
        resultados[i] = r
        if r.ok and not simular and not r.simulado:
            hecho[i] = r.url or "ok"
    return resultados
