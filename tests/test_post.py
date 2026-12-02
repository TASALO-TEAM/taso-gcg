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
    assert [o["label"] for o in ops] == ["Telegram @tasalospl", "Wave @tasalo", "Snap @tasalo", "Thread @tasalo",
                                         "Blog @tasalo", "Nostr npub1abcde…ghijkl"]
    assert ops[0]["tope"] == 4096 and ops[1]["tope"] == 280 and ops[4]["tope"] is None and ops[5]["tope"] is None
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
          "paso": "destinos", "hecho": {}, "ocupado": False, "fotos": [], "urls": [], **kw}
    return {post.CLAVE: st}


async def test_flujo_elegir_pedir_texto_y_probar(bd, monkeypatch):
    async def lote(ops, indices, texto, simular, hecho, **kw):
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

    async def lote(ops, sel, texto, simular, hecho, **kw):
        llamadas.append(simular)
        return {}

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud(ops=[BLOG], sel={0}, texto="# Título\n\nCuerpo")
    await post._despachar("p", (), ud)                               # probar: sin confirmación
    await post._despachar("pb", ("c",), ud)                          # publicar confirmado
    assert llamadas == [True, False]


# ---------- imágenes ----------
def test_problema_solo_imagenes_vale_y_el_enlace_ocupa_sitio_salvo_en_telegram():
    assert manual.problema("", {"tipo": "nostr", "tope": None}) == "texto vacío"
    assert manual.problema("", {"tipo": "nostr", "tope": None}, fotos=1) is None
    wave = {"tipo": "hive_wave", "tope": 200}
    assert manual.problema("x" * 60, wave, fotos=1) is None                  # 60 + 100 reservados
    assert "260 de 200" in manual.problema("x" * 60, wave, fotos=2)
    assert manual.problema("x" * 10, {"tipo": "telegram", "tope": 10}, fotos=3) is None   # va por file_id, sin enlace


def test_imagenes_en_markdown_para_hive_y_enlace_suelto_para_nostr():
    assert manual._con_imagenes("hive_wave", "hola", ["u1", "u2"]) == "hola\n\n![](u1)\n\n![](u2)"
    assert manual._con_imagenes("nostr", "hola", ["u1", "u2"]) == "hola\n\nu1\nu2"
    assert manual._con_imagenes("nostr", "", ["u1"]) == "u1"


async def test_publicar_pasa_a_cada_destino_sus_imagenes(bd, monkeypatch):
    vistos = {}

    def espia(nombre):
        async def f(contenido, d, cuenta, sec, simular):
            vistos[nombre] = contenido
            return Resultado(True, simulado=True)
        return f

    for tipo in ("telegram", "hive_wave", "nostr"):
        monkeypatch.setitem(DESTINOS, tipo, espia(tipo))
    hv, ns = await _cuenta(bd, "hive", "tasalo"), await _cuenta(bd, "nostr", "npub1abcdefghijkl")
    for tipo, cid in (("telegram", None), ("hive_wave", hv), ("nostr", ns)):
        await manual.publicar({"tipo": tipo, "cuenta_id": cid, "params": {}}, "hola", True, ("F1",), ("https://i/1",))
    assert vistos["telegram"].extra == {"fotos": ["F1"]} and vistos["telegram"].texto_corto == "hola"
    assert vistos["hive_wave"].texto_corto == "hola\n\n![](https://i/1)"
    assert vistos["nostr"].texto_corto == "hola\n\nhttps://i/1"


async def test_publicar_no_corta_enlaces_si_con_las_imagenes_no_cabe(bd):
    cid = await _cuenta(bd, "hive", "tasalo")
    op = {"tipo": "hive_wave", "cuenta_id": cid, "params": {}, "tope": 20}
    r = await manual.publicar(op, "hola", True, ("F",), ("https://images.hive.blog/DQm/abc.jpg",))
    assert not r.ok and "no cabe con las imágenes" in r.error


async def test_lote_sube_las_imagenes_una_vez_y_el_reintento_no_las_repite(bd, monkeypatch):
    subidas = []

    async def subir(cuenta, wif, datos):
        subidas.append((cuenta, datos))
        return f"https://images.hive.blog/DQm/{len(subidas)}.jpg"

    async def bajar(fid):
        return fid.encode()

    estado = {"falla": True}
    textos = []

    async def nostr(contenido, d, cuenta, sec, simular):
        textos.append(contenido.texto_corto)
        return Resultado(False, error="sin relays") if estado["falla"] else Resultado(True, url="n")

    async def secreto(_):
        return "WIF"

    hv, ns = await _cuenta(bd, "hive", "tasalo"), await _cuenta(bd, "nostr", "npub1abcdefghijkl")
    monkeypatch.setattr(manual.hive, "subir_imagen", subir)
    monkeypatch.setattr(manual, "_descargar", bajar)
    monkeypatch.setattr(store, "obtener_secreto", secreto)
    monkeypatch.setitem(DESTINOS, "nostr", nostr)
    ops = [{"tipo": "nostr", "cuenta_id": ns, "params": {}},
           {"tipo": "hive_wave", "cuenta_id": hv, "params": {}}]
    urls, hecho = [], {}
    await manual.publicar_lote(ops, {0}, "hola", False, hecho, fotos=("A", "B"), urls=urls)   # solo Nostr: aloja con la cuenta Hive
    assert [s[0] for s in subidas] == ["tasalo", "tasalo"] and len(urls) == 2
    estado["falla"] = False
    await manual.publicar_lote(ops, {0}, "hola", False, hecho, fotos=("A", "B"), urls=urls)
    assert len(subidas) == 2 and hecho == {0: "n"}                                              # no se volvió a subir
    assert textos[-1].count("https://images.hive.blog/") == 2


async def test_lote_si_falla_la_subida_telegram_sigue_y_el_resto_falla_con_motivo(bd, monkeypatch):
    async def mal(*a, **k):
        raise RuntimeError("boom")

    async def tg(contenido, d, cuenta, sec, simular):
        return Resultado(True, url="t")

    hv = await _cuenta(bd, "hive", "tasalo")
    monkeypatch.setattr(manual, "subir_imagenes", mal)
    monkeypatch.setitem(DESTINOS, "telegram", tg)
    ops = [{"tipo": "telegram", "cuenta_id": None, "params": {"chat": "@c"}},
           {"tipo": "hive_wave", "cuenta_id": hv, "params": {}}]
    r = await manual.publicar_lote(ops, {0, 1}, "hola", False, {}, fotos=("A",), urls=[])
    assert r[0].ok and not r[1].ok and "subir las imágenes" in r[1].error


async def test_lote_simulado_no_sube_nada(bd, monkeypatch):
    async def prohibido(*a, **k):
        raise AssertionError("una prueba no sube imágenes")

    monkeypatch.setattr(manual, "subir_imagenes", prohibido)
    hv = await _cuenta(bd, "hive", "tasalo")
    r = await manual.publicar_lote([{"tipo": "hive_wave", "cuenta_id": hv, "params": {}}], {0}, "hola", True, {},
                                   fotos=("A",), urls=[])
    assert r[0].ok and r[0].simulado


async def test_subir_sin_cuenta_hive_avisa(bd):
    with pytest.raises(RuntimeError, match="cuenta de Hive"):
        await manual.subir_imagenes([{"tipo": "nostr", "cuenta_id": 1, "params": {}}], {0}, ["A"], [])


# ---------- entrada de fotos y flujo ----------
def _update_foto(file_id="F1", caption=None, user=1, tipo="private"):
    chat = FakeChat()
    msg = SimpleNamespace(photo=[SimpleNamespace(file_id="chica"), SimpleNamespace(file_id=file_id)],
                          caption=caption, chat=chat)
    return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user),
                           effective_chat=SimpleNamespace(type=tipo)), chat


async def test_foto_con_pie_fija_texto_guarda_la_mas_grande_y_muestra_una_previa(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    monkeypatch.setattr(post, "PAUSA_ALBUM", 0)
    ud = _ud(sel={1}, paso="texto")
    for fid, pie in (("F1", "mi pie"), ("F2", None)):                 # un álbum: llegan dos fotos seguidas
        upd, chat = _update_foto(fid, pie)
        await post._on_foto(upd, SimpleNamespace(user_data=ud))
    await ud[post.CLAVE]["tarea"]
    st = ud[post.CLAVE]
    assert st["fotos"] == ["F1", "F2"] and st["texto"] == "mi pie" and st["paso"] == "previa"
    assert chat.enviados and "2 imagenes" in chat.enviados[-1]


async def test_solo_fotos_sin_texto_tiene_previa_y_se_puede_publicar(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    monkeypatch.setattr(post, "PAUSA_ALBUM", 0)
    ud = _ud(sel={1}, paso="texto")
    upd, chat = _update_foto()
    await post._on_foto(upd, SimpleNamespace(user_data=ud))
    await ud[post.CLAVE]["tarea"]
    assert "solo imágenes" in chat.enviados[0]
    assert "post:pb" in _datas(post.pantalla_previa(OPS, {1}, "", {}, fotos=1)[1])


async def test_foto_ajena_fuera_de_turno_o_ya_publicado_se_ignora(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    for user, tipo, paso, hecho in ((2, "private", "texto", {}), (1, "group", "texto", {}),
                                    (1, "private", "destinos", {}), (1, "private", "previa", {0: "u"})):
        ud = _ud(sel={1}, paso=paso, hecho=hecho)
        upd, chat = _update_foto(user=user, tipo=tipo)
        await post._on_foto(upd, SimpleNamespace(user_data=ud))
        assert ud[post.CLAVE]["fotos"] == [] and chat.enviados == []


async def test_maximo_de_fotos(monkeypatch):
    monkeypatch.setattr(post, "SUDO_USERS", [1])
    ud = _ud(sel={1}, paso="previa", fotos=[f"F{i}" for i in range(manual.MAX_FOTOS)])
    upd, chat = _update_foto("otra")
    await post._on_foto(upd, SimpleNamespace(user_data=ud))
    assert len(ud[post.CLAVE]["fotos"]) == manual.MAX_FOTOS and "Máximo" in chat.enviados[0]


async def test_quitar_imagenes_borra_fotos_y_urls_y_no_vale_tras_publicar(bd):
    ud = _ud(sel={1}, texto="hola", fotos=["A"], urls=["u"])
    texto, tec = await post._despachar("qf", (), ud)
    assert ud[post.CLAVE]["fotos"] == [] and ud[post.CLAVE]["urls"] == [] and "imagen" not in texto
    with pytest.raises(ValueError, match="post nuevo"):
        await post._despachar("qf", (), _ud(sel={1}, texto="hola", fotos=["A"], hecho={0: "u"}))


def test_previa_ofrece_quitar_imagenes_solo_si_hay():
    assert "post:qf" in _datas(post.pantalla_previa(OPS, {1}, "hola", {}, fotos=2)[1])
    assert "post:qf" not in _datas(post.pantalla_previa(OPS, {1}, "hola", {})[1])


async def test_publicar_pasa_fotos_y_urls_al_lote(bd, monkeypatch):
    visto = {}

    async def lote(ops, sel, texto, simular, hecho, **kw):
        visto.update(kw, texto=texto)
        return {}

    monkeypatch.setattr(post.manual, "publicar_lote", lote)
    ud = _ud(sel={1}, texto=None, fotos=["A", "B"])
    await post._despachar("pb", (), ud)
    assert visto["fotos"] == ("A", "B") and visto["urls"] is ud[post.CLAVE]["urls"] and visto["texto"] == ""


# ---------- Telegram con fotos ----------
class FakeBot:
    def __init__(self):
        self.llamadas = []

    async def send_photo(self, chat, foto, caption=None):
        self.llamadas.append(("foto", foto, caption))
        return SimpleNamespace(message_id=7)

    async def send_media_group(self, chat, media):
        self.llamadas.append(("album", [m.caption for m in media]))
        return [SimpleNamespace(message_id=8), SimpleNamespace(message_id=9)]

    async def send_message(self, chat, texto):
        self.llamadas.append(("texto", texto))
        return SimpleNamespace(message_id=10)


async def test_telegram_una_foto_con_pie_o_con_el_texto_aparte_si_pasa_de_1024():
    from modules.publisher import destinos
    bot = FakeBot()
    msg = await destinos._enviar_fotos(bot, "@c", "corto", ["F"])
    assert msg.message_id == 7 and bot.llamadas == [("foto", "F", "corto")]
    bot.llamadas.clear()
    largo = "x" * 1025
    await destinos._enviar_fotos(bot, "@c", largo, ["F"])
    assert bot.llamadas == [("foto", "F", None), ("texto", largo)]          # el texto no se recorta


async def test_telegram_album_pone_el_pie_solo_en_la_primera_y_sin_texto_no_hay_pie():
    from modules.publisher import destinos
    bot = FakeBot()
    await destinos._enviar_fotos(bot, "@c", "pie", ["A", "B"])
    await destinos._enviar_fotos(bot, "@c", "", ["A", "B"])
    assert bot.llamadas == [("album", ["pie", None]), ("album", [None, None])]


async def test_destino_telegram_con_fotos_usa_file_id_y_da_el_enlace(monkeypatch):
    from modules.publisher import destinos
    from modules.publisher.base import Contenido
    bot = FakeBot()
    monkeypatch.setitem(CTX, "bot", bot)
    r = await destinos.destino_telegram(Contenido("", "x", "hola", extra={"fotos": ["F"]}),
                                        {"params": {"chat": "@tasalospl"}}, None, None, False)
    assert r.ok and r.url == "https://t.me/tasalospl/7" and bot.llamadas == [("foto", "F", "hola")]
