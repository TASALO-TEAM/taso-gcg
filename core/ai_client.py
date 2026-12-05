"""Cliente Groq compartido para taso-gcg.

Mismo patrón que usa bbchat para hablar con Groq: httpx async + reintentos
con tenacity + degradación controlada (taso-bot NO usa Groq — no hay nada
que replicar de ahí, solo pandas/tradingview-ta para /ta, /graf y /p).
Aquí la función es genérica (`ask_groq`) porque taso-gcg tiene dos
consumidores distintos (traducción de RSS y contexto de moderación) que
comparten toda la lógica de llamada/reintento/errores y solo cambian el
prompt.

Regla de oro: esto NUNCA debe poder tumbar el flujo principal del bot (ni el
de RSS ni el de moderación). Si Groq no está configurado o falla, se devuelve
None y quien llama decide el fallback (publicar el original, omitir el
contexto, etc.) — nunca se propaga una excepción hacia arriba.
"""

import itertools

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from core.config import GROQ_API_KEYS, GROQ_MODEL
from utils.logger import log

try:  # motor central de keys (taso-ai): sin el paquete o sin keys.toml se usa el camino de siempre
    import taso_ai as _ai
except ImportError:
    _ai = None

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_TIMEOUT = 15
MAX_RETRIES = 3

# Rotación round-robin de keys (mismo patrón que CoinGeckoClient en taso-bot).
# Con 0 o 1 key, _next_key() se comporta como antes (None fijo, o siempre la
# misma key).
_key_cycle = itertools.cycle(GROQ_API_KEYS) if GROQ_API_KEYS else None


def _next_key() -> str | None:
    """Devuelve la siguiente API key en la rotación, o None si no hay ninguna
    configurada. Síncrono y sin `await`, así que es seguro con corrutinas
    concurrentes usando el mismo ciclo."""
    return next(_key_cycle) if _key_cycle else None


@retry(
    reraise=True,
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
)
async def _call_groq_async(payload: dict, api_key: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(GROQ_API_URL, headers=headers, json=payload)
        response.raise_for_status()
        return response.json()


async def ask_groq(
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.4,
    max_tokens: int = 512,
    json_mode: bool = False,
    feature: str = "rss",
    priority: str = "background",
) -> str | None:
    """Llamada genérica a Groq (modelo GROQ_MODEL, por defecto openai/gpt-oss-120b).

    Devuelve el texto de la respuesta, o None si Groq no está configurado o
    falló tras los reintentos (agotando todas las keys disponibles). Quien
    llama SIEMPRE debe manejar el caso None con un fallback razonable —
    nunca asumir que hay respuesta.
    """
    central = _ai is not None and _ai.usable("groq")
    if not GROQ_API_KEYS and not central:
        return None

    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    if central:
        return _extract(await _call_central(payload, feature, priority))

    # Rotación: si una key da 429 (rate limit), se prueba la siguiente antes
    # de rendirse. Cualquier otro error (red, timeout, HTTP no-429, JSON
    # vacío) devuelve None de inmediato — rotar de key no arregla un 400,
    # 401 o 500.
    attempts = max(len(GROQ_API_KEYS), 1)
    data = None
    for attempt in range(attempts):
        api_key = _next_key()
        try:
            data = await _call_groq_async(payload, api_key)
            break
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response else None
            if status == 429 and attempt < attempts - 1:
                log(
                    f"Groq 429 (rate limit) con key ...{api_key[-4:]}, "
                    f"probando siguiente key (intento {attempt + 2}/{attempts})",
                    "warning",
                )
                continue
            try:
                body = e.response.text[:500] if e.response is not None else ""
            except Exception:
                body = ""
            log(
                f"Groq HTTP error {status} (key ...{api_key[-4:] if api_key else '????'}): "
                f"{body or str(e)}",
                "warning",
            )
            return None
        except httpx.TimeoutException:
            log("Groq: tiempo de espera agotado", "warning")
            return None
        except httpx.NetworkError as e:
            log(f"Groq: error de red: {e}", "warning")
            return None
        except Exception as e:
            log(f"Groq: error inesperado: {e}", "error")
            return None

    return _extract(data)


def _extract(data: dict | None) -> str | None:
    if data is None:
        return None

    choices = data.get("choices", [])
    if not choices:
        log("Groq devolvió 'choices' vacío", "warning")
        return None

    content = choices[0].get("message", {}).get("content", "").strip()
    return content or None


async def _call_central(payload: dict, feature: str, priority: str) -> dict | None:
    """Key, cupo y cooldown los decide taso-ai (compartidos con hb y el bot).
    Un 429 prueba otra key; cualquier otro fallo devuelve None (nunca lanza)."""
    probadas: list[str] = []
    for _ in range(4):
        lease = _ai.acquire("groq", GROQ_MODEL, "gcg", feature, priority, probadas)
        if lease is None:
            log("Groq: sin cupo o sin keys ahora (taso-ai)", "warning")
            return None
        try:
            data = await _call_groq_async(payload, lease.key)
        except httpx.HTTPStatusError as e:
            resp = e.response
            status = resp.status_code if resp is not None else 0
            _ai.report(lease, status, _ai.retry_after(resp.headers) if resp is not None else None)
            if status == 429:
                probadas.append(lease.alias)
                log(f"Groq 429 con key {lease.alias}, probando otra (taso-ai)", "warning")
                continue
            log(f"Groq HTTP error {status} (key {lease.alias})", "warning")
            return None
        except httpx.HTTPError as e:
            _ai.report(lease, 0)
            log(f"Groq: {type(e).__name__}", "warning")
            return None
        except Exception as e:
            _ai.report(lease, 0)
            log(f"Groq: error inesperado: {e}", "error")
            return None
        _ai.report(lease, 200)
        return data
    return None
