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

from modules.publisher import destinos, destinos_hive, destinos_nostr, store  # noqa: F401  (registran los destinos)
from modules.publisher.base import DESTINOS, Contenido, Resultado
from modules.publisher.cuentas import _quien
from modules.publisher.scheduler import _limpiar

LIMITE_TELEGRAM = 4096
PAUSA_HIVE = 4.0                                    # segundos entre comentarios de una misma cuenta
_NOMBRE = {"hive_wave": "Wave", "hive_snap": "Snap", "nostr": "Nostr"}


async def opciones() -> list[dict]:
    """Destinos disponibles ahora: canales de Telegram ya configurados y cuentas activas con clave."""
    ops = [{"tipo": "telegram", "cuenta_id": None, "params": {"chat": chat}, "tope": LIMITE_TELEGRAM,
            "label": f"Telegram {chat}"} for chat in await store.canales_telegram()]
    for c in await store.listar_cuentas():
        if not c["activa"] or not c["tiene_secreto"]:
            continue
        tipos = ("hive_wave", "hive_snap") if c["red"] == "hive" else ("nostr",)
        tope = c["params"].get("max_chars")
        for tipo in tipos:
            ops.append({"tipo": tipo, "cuenta_id": c["id"], "params": {}, "label": f"{_NOMBRE[tipo]} {_quien(c)}",
                        "tope": tope if isinstance(tope, int) and tope > 1 else None})
    return ops


def problema(texto: str, op: dict) -> str | None:
    """Motivo por el que este texto no se puede publicar en este destino (None si está bien)."""
    if not (texto or "").strip():
        return "texto vacío"
    tope = op.get("tope")
    if tope and len(texto) > tope:
        return f"no cabe: {len(texto)} de {tope} caracteres"
    return None


async def publicar(op: dict, texto: str, simular: bool) -> Resultado:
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
        contenido = Contenido(titulo="", cuerpo_md=texto, texto_corto=texto)
        return await fn(contenido, {"tipo": op["tipo"], "params": op["params"]}, cuenta, secreto, simular)
    except Exception as e:
        return Resultado(False, error=_limpiar(f"{type(e).__name__}: {e}", secreto)[:300])


async def publicar_lote(ops: list[dict], indices, texto: str, simular: bool, hecho: dict) -> dict[int, Resultado]:
    """Publica `indices` de `ops`, uno a uno. `hecho` (índice → url) se actualiza con lo que sale bien
    de verdad y lo ya hecho se salta. Devuelve el resultado de lo intentado."""
    resultados: dict[int, Resultado] = {}
    ultimo: dict = {}                                # cuenta → instante del último comentario de Hive
    for i in sorted(indices):
        if i in hecho:
            continue
        op = ops[i]
        es_hive = op["tipo"].startswith("hive")
        if es_hive and not simular:
            espera = PAUSA_HIVE - (time.monotonic() - ultimo.get(op["cuenta_id"], -PAUSA_HIVE))
            if espera > 0:
                await asyncio.sleep(espera)
        r = await publicar(op, texto, simular)
        if es_hive and not simular:
            ultimo[op["cuenta_id"]] = time.monotonic()
        resultados[i] = r
        if r.ok and not simular and not r.simulado:
            hecho[i] = r.url or "ok"
    return resultados
