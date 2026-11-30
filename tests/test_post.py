from types import SimpleNamespace

import pytest

from modules import post
from modules.publisher import manual, store
from modules.publisher.base import CTX, DESTINOS, Resultado


def _datas(teclado):
    return [b.callback_data for fila in teclado.inline_keyboard for b in fila]


@pytest.fixture
async def bd(test_db, monkeypatch):
    monkeypatch.setattr(store, "db", test_db)
    monkeypatch.setattr(manual, "PAUSA_HIVE", 0.0)
    return test_db


async def _cuenta(bd, red, nombre, con_clave=True, **params):
    cid = await store.guardar_cuenta(red, nombre, None, params or None)
    if con_clave:                                   # basta con que "tenga" clave: nada la descifra en estos tests
        await bd.execute("UPDATE pub_cuentas SET secreto_cifrado = 'x' WHERE id = ?", (cid,))
    return cid


async def _con_canal(bd, chat="@tasalospl"):
    job = await store.crear_job(f"t{len(await store.listar_jobs())}", "year")
    await store.agregar_destino(job, "telegram", params={"chat": chat})


# ---------- reglas ----------
def test_problema_vacio_y_largo():
    tg = {"tope": 10}
    assert manual.problema("   ", tg) == "texto vacío"
    assert "11 de 10" in manual.problema("x" * 11, tg)
    assert manual.problema("x" * 10, tg) is None
    assert manual.problema("x" * 99999, {"tope": None}) is None      # sin tope conocido no se inventa uno


async def test_opciones_solo_cuentas_activas_con_clave(bd):
    await _con_canal(bd)
    hv = await _cuenta(bd, "hive", "tasalo", max_chars=280)
    await _cuenta(bd, "hive", "sinclave", con_clave=False)
    off = await _cuenta(bd, "hive", "pausada")
    await store.editar_cuenta(off, activa=False)
    await _cuenta(bd, "nostr", "npub1abcdefghijkl")
    ops = await manual.opciones()
    assert [o["label"] for o in ops] == ["Telegram @tasalospl", "Wave @tasalo", "Snap @tasalo", "Blog @tasalo",
                                         "Nostr npub1abcde…ghijkl"]
    assert ops[0]["tope"] == 4096 and ops[1]["tope"] == 280 and ops[3]["tope"] is None and ops[4]["tope"] is None
    assert ops[1]["cuenta_id"] == hv and ops[0]["params"] == {"chat": "@tasalospl"}


async def test_canales_sin_repetir(bd):
    await _con_canal(bd)
    await _con_canal(bd)
    assert await store.canales_telegram() == ["@tasalospl"]


# ---------- publicar ----------
async def test_probar_no_toca_secretos_ni_envia(bd, monkeypatch):
    cid = await _cuenta(bd, "hive", "tasalo")

    async def prohibido(_):
        raise AssertionError("no debe descifrar en una prueba")

    monkeypatch.setattr(store, "obtener_secreto", prohibido)
    r = await manual.publicar({"tipo": "hive_wave", "cuenta_id": cid, "params": {}}, "hola", simular=True)
    assert r.ok and r.simulado


async def test_error_no_filtra_el_secreto(bd, monkeypatch):
    cid = await _cuenta(bd, "hive", "tasalo")

    async def secreto(_):
        return "S3CR3T-KEY"

    async def rota(contenido, d, cuenta, sec, simular):
        raise RuntimeError(f"fallo con {sec}")

    monkeypatch.setattr(store, "obtener_secreto", secreto)
    monkeypatch.setitem(DESTINOS, "hive_wave", rota)
    r = await manual.publicar({"tipo": "hive_wave", "cuenta_id": cid, "params": {}}, "hola", simular=False)
    assert not r.ok and "S3CR3T-KEY" not in r.error and "***" in r.error


async def test_cuenta_inactiva_o_borrada_falla_con_mensaje(bd):
    cid = await _cuenta(bd, "hive", "tasalo")
    await store.editar_cuenta(cid, activa=False)
    r = await manual.publicar({"tipo": "hive_wave", "cuenta_id": cid, "params": {}}, "hola", simular=True)
    assert not r.ok and "inactiva" in r.error


async def test_lote_no_repite_lo_hecho_y_reintenta_solo_lo_fallido(bd, monkeypatch):
    llamadas = []

    async def tg(contenido, d, cuenta, sec, simular):
        llamadas.append("tg")
        return Resultado(True, url="https://t.me/x/1")

    estado = {"falla": True}

    async def nostr(contenido, d, cuenta, sec, simular):
        llamadas.append("nostr")
        return Resultado(False, error="sin relays") if estado["falla"] else Resultado(True, url="https://njump.me/n")

    monkeypatch.setitem(DESTINOS, "telegram", tg)
    monkeypatch.setitem(DESTINOS, "nostr", nostr)
    ops = [{"tipo": "telegram", "cuenta_id": None, "params": {"chat": "@c"}},
           {"tipo": "nostr", "cuenta_id": None, "params": {}}]
    hecho = {}
    r = await manual.publicar_lote(ops, {0, 1}, "hola", False, hecho)
    assert hecho == {0: "https://t.me/x/1"} and not r[1].ok
    estado["falla"] = False
    await manual.publicar_lote(ops, {0, 1}, "hola", False, hecho)
    assert llamadas == ["tg", "nostr", "nostr"]                      # Telegram no se repitió
    assert set(hecho) == {0, 1}


async def test_lote_simulado_no_marca_hecho(bd, monkeypatch):
    async def tg(contenido, d, cuenta, sec, simular):
        return Resultado(True, simulado=True)

    monkeypatch.setitem(DESTINOS, "telegram", tg)
    hecho = {}
    await manual.publicar_lote([{"tipo": "telegram", "cuenta_id": None, "params": {}}], {0}, "x", True, hecho)
    assert hecho == {}


async def test_lote_espacia_wave_y_snap_de_la_misma_cuenta(bd, monkeypatch):
    pausas = []

    async def dormir(s):
        pausas.append(round(s))

    async def ok(contenido, d, cuenta, sec, simular):
        return Resultado(True, url="u")

    monkeypatch.setattr(manual, "PAUSA_HIVE", 4.0)
    monkeypatch.setattr(manual, "asyncio", SimpleNamespace(sleep=dormir))
    monkeypatch.setitem(DESTINOS, "hive_wave", ok)
    monkeypatch.setitem(DESTINOS, "hive_snap", ok)
    monkeypatch.setitem(DESTINOS, "nostr", ok)
    a, b = await _cuenta(bd, "hive", "a"), await _cuenta(bd, "hive", "b")
    ops = [{"tipo": "hive_wave", "cuenta_id": a, "params": {}}, {"tipo": "hive_snap", "cuenta_id": a, "params": {}},
           {"tipo": "hive_wave", "cuenta_id": b, "params": {}}, {"tipo": "nostr", "cuenta_id": None, "params": {}}]
    await manual.publicar_lote(ops, {0, 1, 2, 3}, "hola", False, {})
    assert pausas == [4]                      # solo el segundo comentario de la cuenta `a`


# ---------- pantallas y flujo ----------
OPS = [{"tipo": "telegram", "cuenta_id": None, "params": {"chat": "@c"}, "tope": 10, "label": "Telegram @c"},
       {"tipo": "nostr", "cuenta_id": 1, "params": {}, "tope": None, "label": "Nostr <x>"}]


def test_destinos_marca_y_callbacks_cortos():
    texto, tec = post.pantalla_destinos(OPS, {1})
    datas = _datas(tec)
    assert {"post:t:0", "post:t:1", "post:ok", "post:x"} <= set(datas) and all(len(d.encode()) <= 64 for d in datas)
    marcas = [b.text for fila in tec.inline_keyboard for b in fila]
    assert marcas[0].startswith("⬜") and marcas[1].startswith("☑️")


def test_destinos_vacio_manda_a_pub():
    texto, _ = post.pantalla_destinos([], set())
    assert "/pub" in texto


def test_previa_con_problema_no_ofrece_publicar_ni_probar():
    texto, tec = post.pantalla_previa(OPS, {0}, "x" * 11, {})
    datas = _datas(tec)
    assert "post:pb" not in datas and "post:p" not in datas and "post:et" in datas
    assert "no cabe" in texto and "No recorto" in texto


def test_previa_ok_ofrece_probar_y_publicar_y_escapa_html():
    texto, tec = post.pantalla_previa(OPS, {1}, "hola <b>", {})
    assert {"post:p", "post:pb"} <= set(_datas(tec))
    assert "hola &lt;b&gt;" in texto and "Nostr &lt;x&gt;" in texto


def test_previa_tras_publicar_fija_texto_y_destinos_y_ofrece_reintentar():
    _, tec = post.pantalla_previa(OPS, {0, 1}, "hola", {0: "https://t.me/c/1"})
    datas = _datas(tec)
    assert "post:pb" in datas and "post:et" not in datas and "post:ed" not in datas


def _ud(**kw):
    st = {"t": __import__("time").monotonic(), "ops": OPS, "sel": set(), "texto": None,
          "paso": "destinos", "hecho": {}, "ocupado": False, **kw}
    return {post.CLAVE: st}


async def test_flujo_elegir_pedir_texto_y_probar(bd, monkeypatch):
    async def lote(ops, indices, texto, simular, hecho):
        return {i: Resultado(True, simulado=True) for i in indices}

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud()
    await post._despachar("t", ("1",), ud)
    assert ud[post.CLAVE]["sel"] == {1}
    texto, _ = await post._despachar("ok", (), ud)
    assert "Escribe el texto" in texto and ud[post.CLAVE]["paso"] == "texto"
    ud[post.CLAVE]["texto"] = "hola"
    texto, tec = await post._despachar("p", (), ud)
    assert "Prueba" in texto and "🧪 Nostr" in texto and ud[post.CLAVE]["hecho"] == {}


async def test_siguiente_sin_destinos_avisa(bd):
    texto, _ = await post._despachar("ok", (), _ud())
    assert "al menos un destino" in texto


async def test_borrador_caducado_o_cerrado(bd):
    ud = _ud()
    ud[post.CLAVE]["t"] -= post.CADUCA_S + 1
    with pytest.raises(ValueError, match="caducó"):
        await post._despachar("ok", (), ud)
    ud = _ud()
    texto, tec = await post._despachar("x", (), ud)
    assert tec is None and post.CLAVE not in ud


async def test_no_se_cambian_destinos_tras_publicar_y_no_hay_doble_envio(bd):
    with pytest.raises(ValueError, match="post nuevo"):
        await post._despachar("t", ("0",), _ud(hecho={0: "u"}))
    with pytest.raises(ValueError, match="publicando"):
        await post._despachar("pb", (), _ud(sel={1}, texto="hola", ocupado=True))
    with pytest.raises(ValueError):
        await post._despachar("t", ("9",), _ud())          # índice inexistente (botón viejo)


async def test_publicar_con_texto_que_no_cabe_no_envia(bd, monkeypatch):
    async def lote(*a, **k):
        raise AssertionError("no debe enviar")

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    texto, tec = await post._despachar("pb", (), _ud(sel={0}, texto="x" * 11))
    assert "no cabe" in texto and "post:pb" not in _datas(tec)


async def test_ocupado_se_libera_aunque_falle(bd, monkeypatch):
    async def lote(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud(sel={1}, texto="hola")
    with pytest.raises(RuntimeError):
        await post._despachar("pb", (), ud)
    assert ud[post.CLAVE]["ocupado"] is False


# ---------- entrada de texto ----------
class FakeChat:
    def __init__(self):
        self.enviados = []

    async def send_message(self, texto, **kw):
        self.enviados.append(texto)


def _update(texto="hola mundo", user=1, tipo="private"):
    chat = FakeChat()
    msg = SimpleNamespace(text=texto, chat=chat)
    return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user),
                           effective_chat=SimpleNamespace(type=tipo)), chat


async def test_texto_se_guarda_y_muestra_la_previa(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    ud = _ud(sel={1}, paso="texto")
    upd, chat = _update("  hola <mundo>  ")
    await post._on_texto(upd, SimpleNamespace(user_data=ud))
    assert ud[post.CLAVE]["texto"] == "hola <mundo>" and ud[post.CLAVE]["paso"] == "previa"
    assert "Vista previa" in chat.enviados[0] and "hola &lt;mundo&gt;" in chat.enviados[0]


@pytest.mark.parametrize("user,tipo,paso", [(2, "private", "texto"), (1, "group", "texto"), (1, "private", "destinos")])
async def test_texto_ajeno_o_fuera_de_turno_se_ignora(monkeypatch, user, tipo, paso):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    ud = _ud(sel={1}, paso=paso)
    upd, chat = _update(user=user, tipo=tipo)
    await post._on_texto(upd, SimpleNamespace(user_data=ud))
    assert chat.enviados == [] and ud[post.CLAVE]["texto"] is None


async def test_sin_borrador_no_hace_nada(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    upd, chat = _update()
    await post._on_texto(upd, SimpleNamespace(user_data={}))
    assert chat.enviados == []


# ---------- blog de Hive ----------
BLOG = {"tipo": "hive_blog", "cuenta_id": 3, "params": {}, "tope": None, "label": "Blog @tasalo"}


def test_blog_titulo_sale_del_primer_encabezado_y_del_cuerpo():
    assert manual.titulo_y_cuerpo("# Hola - mundo\n\nCuerpo") == ("Hola — mundo", "Cuerpo")
    assert manual.titulo_y_cuerpo("sin encabezado") == (None, "sin encabezado")


@pytest.mark.parametrize("texto,motivo", [
    ("sin título", "necesita título"),
    ("# Solo título", "no tiene cuerpo"),
    ("# " + "t" * 256 + "\n\ncuerpo", "título muy largo"),
])
def test_blog_problemas(texto, motivo):
    assert motivo in manual.problema(texto, BLOG)


def test_blog_valido_y_sin_comunidad_ni_tags():
    assert manual.problema("# Título\n\nCuerpo", BLOG) is None
    falta = {**BLOG, "falta": "la cuenta no tiene comunidad ni tags"}
    assert "comunidad" in manual.problema("# Título\n\nCuerpo", falta)


async def test_opciones_blog_sin_comunidad_ni_tags_avisa(bd):
    await _cuenta(bd, "hive", "tasalo")
    await _cuenta(bd, "hive", "otra", comunidad="hive-196538")
    blogs = [o for o in await manual.opciones() if o["tipo"] == "hive_blog"]
    assert "falta" in blogs[0] and "falta" not in blogs[1]


async def test_publicar_blog_pasa_titulo_y_cuerpo_separados(bd, monkeypatch):
    cid = await _cuenta(bd, "hive", "tasalo", comunidad="hive-196538")
    visto = {}

    async def blog(contenido, d, cuenta, sec, simular):
        visto.update(titulo=contenido.titulo, cuerpo=contenido.cuerpo_md)
        return Resultado(True, simulado=True)

    monkeypatch.setitem(DESTINOS, "hive_blog", blog)
    r = await manual.publicar({"tipo": "hive_blog", "cuenta_id": cid, "params": {}}, "# Mi post\n\nHola", simular=True)
    assert r.ok and visto == {"titulo": "Mi post", "cuerpo": "Hola"}


async def test_blog_pide_confirmacion_antes_de_publicar(bd, monkeypatch):
    async def lote(*a, **k):
        raise AssertionError("no debe publicar sin confirmar")

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud(ops=[BLOG], sel={0}, texto="# Título\n\nCuerpo")
    texto, tec = await post._despachar("pb", (), ud)
    assert "no se puede retirar" in texto and set(_datas(tec)) == {"post:pb:c", "post:v"}
    texto, tec = await post._despachar("v", (), ud)                  # volver a la previa normal
    assert "no se puede retirar" not in texto and "post:pb" in _datas(tec)


async def test_blog_confirmado_publica_y_la_prueba_no_pide_confirmar(bd, monkeypatch):
    llamadas = []

    async def lote(ops, sel, texto, simular, hecho):
        llamadas.append(simular)
        return {}

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud(ops=[BLOG], sel={0}, texto="# Título\n\nCuerpo")
    await post._despachar("p", (), ud)                               # probar: sin confirmación
    await post._despachar("pb", ("c",), ud)                          # publicar confirmado
    assert llamadas == [True, False]
