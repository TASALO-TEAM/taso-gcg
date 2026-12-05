"""Ruta central (taso-ai) de core/ai_client.py, con un taso_ai falso y sin red."""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from core import ai_client


class _FakeAI:
    def __init__(self, aliases=("a", "b"), usable=True):
        self.aliases = list(aliases)
        self._usable = usable
        self.acquire_calls = []
        self.reports = []

    def usable(self, provider):
        return self._usable

    def acquire(self, provider, model, app, feature, priority, exclude):
        self.acquire_calls.append((app, feature, priority, list(exclude)))
        libres = [x for x in self.aliases if x not in exclude]
        return SimpleNamespace(key=f"k-{libres[0]}", alias=libres[0]) if libres else None

    def report(self, lease, status, retry=None):
        self.reports.append((lease.alias, status))

    def retry_after(self, headers):
        return None


def _http_error(status):
    req = httpx.Request("POST", "https://x")
    return httpx.HTTPStatusError("e", request=req, response=httpx.Response(status, request=req))


async def _ask(**kw):
    return await ai_client.ask_groq("sys", "user", **kw)


@pytest.mark.asyncio
async def test_central_funciona_sin_keys_locales_y_reporta_200():
    fake = _FakeAI()

    async def ok(payload, key, timeout=15):
        return {"choices": [{"message": {"content": " hola "}}]}

    with patch.object(ai_client, "_ai", fake), patch("core.ai_client.GROQ_API_KEYS", []), \
            patch("core.ai_client._call_groq_async", ok):
        assert await _ask() == "hola"
    assert fake.reports == [("a", 200)]
    assert fake.acquire_calls[0][:3] == ("gcg", "rss", "background")


@pytest.mark.asyncio
async def test_central_429_prueba_otra_key():
    fake = _FakeAI()
    llamadas = []

    async def f(payload, key, timeout=15):
        llamadas.append(key)
        if key == "k-a":
            raise _http_error(429)
        return {"choices": [{"message": {"content": "ok"}}]}

    with patch.object(ai_client, "_ai", fake), patch("core.ai_client._call_groq_async", f):
        assert await _ask() == "ok"
    assert llamadas == ["k-a", "k-b"]
    assert fake.reports == [("a", 429), ("b", 200)]
    assert fake.acquire_calls[1][3] == ["a"]


@pytest.mark.asyncio
async def test_central_400_no_rota_y_devuelve_none():
    fake = _FakeAI()

    async def f(payload, key, timeout=15):
        raise _http_error(400)

    with patch.object(ai_client, "_ai", fake), patch("core.ai_client._call_groq_async", f):
        assert await _ask() is None
    assert len(fake.acquire_calls) == 1


@pytest.mark.asyncio
async def test_central_sin_cupo_devuelve_none_sin_llamar():
    fake = _FakeAI(aliases=())

    async def f(payload, key, timeout=15):
        raise AssertionError("no debe llamar")

    with patch.object(ai_client, "_ai", fake), patch("core.ai_client._call_groq_async", f):
        assert await _ask() is None


@pytest.mark.asyncio
async def test_central_error_de_red_nunca_lanza():
    fake = _FakeAI()

    async def f(payload, key, timeout=15):
        raise httpx.ConnectError("x")

    with patch.object(ai_client, "_ai", fake), patch("core.ai_client._call_groq_async", f):
        assert await _ask(feature="moderacion", priority="interactive") is None
    assert fake.reports == [("a", 0)]
    assert fake.acquire_calls[0][1:3] == ("moderacion", "interactive")


@pytest.mark.asyncio
async def test_sin_taso_ai_usable_se_mantiene_el_camino_viejo():
    fake = _FakeAI(usable=False)
    with patch.object(ai_client, "_ai", fake), patch("core.ai_client.GROQ_API_KEYS", []), \
            patch("core.ai_client._key_cycle", None):
        assert await _ask() is None
    assert fake.acquire_calls == []
