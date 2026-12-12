"""
Alertas de departamentos baratos por m2 (y de menos de X m2 totales) en Mercado Libre y Zonaprop.

- Cada corrida revisa "Publicados hoy" (rapido).
- Una vez por dia hace un barrido completo (detecta bajas de precio y lo que se haya perdido).
- Avisa por Telegram los avisos con USD/m2 por debajo del umbral.

Uso:
  python alertas_deptos.py                -> corrida normal
  python alertas_deptos.py --completo     -> fuerza barrido completo
  python alertas_deptos.py --telegram-id  -> muestra tu chat_id (antes mandale un mensaje a tu bot)
  python alertas_deptos.py --test         -> manda un mensaje de prueba a Telegram
"""
import html
import json
import random
import re
import sqlite3
import sys
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

DIR = Path(__file__).resolve().parent
CFG = json.loads((DIR / "config.json").read_text(encoding="utf-8"))
import os
for _k, _env in (("telegram_token", "TELEGRAM_TOKEN"), ("telegram_chat_id", "TELEGRAM_CHAT_ID"), ("proxy", "PROXY_URL")):
    if os.environ.get(_env):
        CFG[_k] = os.environ[_env]
DB_PATH = DIR / "avisos.db"
LOG_PATH = DIR / "log.txt"

BASE = "https://inmuebles.mercadolibre.com.ar/departamentos/venta"
AMBIENTES = ["1-ambiente", "2-ambientes", "mas-de-3-ambientes"]
TOPE_PAGINAS = 42  # ML muestra como maximo 42 paginas de 48 por busqueda

JS_EXTRAER = r"""
() => {
  let ip;
  try { ip = window._n.ctx.r.appProps.pageProps.initialState; } catch (e) { return null; }
  if (!ip) return null;
  const items = (ip.results || []).filter(x => x.polycard).map(x => {
    const p = x.polycard, c = p.components || [];
    const get = t => (c.find(k => k.type === t) || {})[t] || {};
    const cp = get('price').current_price || {};
    return {
      id: p.metadata.id,
      url: 'https://' + p.metadata.url,
      price: cp.value, currency: cp.currency,
      attrs: get('attributes_list').texts || [],
      title: get('title').text || '',
      location: get('location').text || '',
      headline: get('headline').text || ''
    };
  });
  const pg = ip.pagination || {};
  let total = null;
  try {
    const tr = ip.sidebar.components.find(k => k.type === 'TOTAL_RESULTS');
    total = parseInt((tr.text || '').replace(/\D/g, '')) || 0;
  } catch (e) {}
  return { items, next: (pg.next_page && pg.next_page.show && pg.next_page.url) || null, total };
}
"""


# ---------------------------------------------------------------- utilidades
def log(msg):
    linea = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(linea)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(linea + "\n")


def num(s):
    """'1.234,5' -> 1234.5"""
    return float(s.replace(".", "").replace(",", "."))


def http_json(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def telegram(texto):
    tok, chat = CFG["telegram_token"], CFG["telegram_chat_id"]
    data = urllib.parse.urlencode({"chat_id": chat, "text": texto, "parse_mode": "HTML",
                                   "disable_web_page_preview": "false"}).encode()
    for intento in range(3):
        try:
            http_json(f"https://api.telegram.org/bot{tok}/sendMessage", data)
            return True
        except Exception as e:
            log(f"Telegram fallo ({e}), reintento")
            time.sleep(3 * (intento + 1))
    return False


def dolar_mep():
    try:
        return float(http_json("https://dolarapi.com/v1/dolares/bolsa")["venta"])
    except Exception as e:
        log(f"No pude obtener dolar MEP: {e}")
        return None


# ---------------------------------------------------------------- base de datos
def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS avisos(
        id TEXT PRIMARY KEY, url TEXT, precio_usd REAL, m2_card REAL, tipo_m2 TEXT,
        primera_vez TEXT, ultima_vez TEXT, alertado_precio REAL)""")
    con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    return con


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))
    con.commit()


# ---------------------------------------------------------------- scraping
class Bloqueado(Exception):
    pass


def abrir_pagina(page, url):
    for intento in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if "/login" in page.url or "account-verification" in page.url or "captcha" in page.url:
                raise Bloqueado(page.url)
            data = page.evaluate(JS_EXTRAER)
            if data is None:
                raise RuntimeError(f"la pagina no trae datos. url={page.url} titulo={page.title()!r}")
            return data
        except Bloqueado:
            raise
        except Exception as e:
            log(f"Error en {url} (intento {intento + 1}): {e}")
            time.sleep(10 * (intento + 1))
    raise RuntimeError(f"No pude leer {url}")


def pausa():
    time.sleep(random.uniform(CFG.get("pausa_min_seg", 3), CFG.get("pausa_max_seg", 7)))


def recorrer(page, url, vistos):
    """Recorre todas las paginas de una busqueda. Devuelve (items, total)."""
    items, total, n = [], None, 0
    while url and n < TOPE_PAGINAS:
        data = abrir_pagina(page, url)
        if total is None:
            total = data["total"]
        for i in data["items"]:
            if i["id"] not in vistos:
                vistos.add(i["id"])
                items.append(i)
        n += 1
        url = data["next"] if data["items"] else None
        if url:
            pausa()
    return items, total or 0


def busquedas_hoy():
    return [f"{BASE}/capital-federal/{b}/_PublishedToday_YES_NoIndex_True" for b in CFG["barrios"]]


def barrido(page, completo):
    vistos, todos = set(), []
    if not completo:
        for u in busquedas_hoy():
            it, tot = recorrer(page, u, vistos)
            todos += it
            log(f"Hoy {u.split('/')[-2]}: {tot} publicados, {len(it)} leidos")
            pausa()
        return todos
    for b in CFG["barrios"]:
        for amb in AMBIENTES:
            u = f"{BASE}/{amb}/capital-federal/{b}/_OrderId_PRICE_NoIndex_True"
            it, tot = recorrer(page, u, vistos)
            todos += it
            # si hay mas de lo que ML deja ver, completo desde el mas caro hacia abajo
            if tot > TOPE_PAGINAS * 48:
                pausa()
                it2, _ = recorrer(page, u.replace("_OrderId_PRICE_", "_OrderId_PRICE*DESC_"), vistos)
                todos += it2
            log(f"Completo {b}/{amb}: {tot} en ML")
            pausa()
    return todos


def m2_de_card(attrs):
    for t in attrs:
        m = re.search(r"([\d.,]+)\s*m²\s*(cubiertos|totales|cub\.|tot\.)", t)
        if m:
            return num(m.group(1)), "cubiertos" if m.group(2).startswith("cub") else "totales"
    return None, None


def detalle(page, url):
    """Lee superficie cubierta/total y antiguedad de publicacion del aviso."""
    try:
        page.goto(url.split("#")[0], wait_until="domcontentloaded", timeout=60000)
        if "/login" in page.url or "account-verification" in page.url:
            return {}
        txt = page.inner_text("body")
        out = {}
        for clave, etiqueta in (("cubierta", "Superficie cubierta"), ("total", "Superficie total")):
            m = re.search(etiqueta + r"\s*([\d.,]+)\s*m²", txt)
            if m:
                out[clave] = num(m.group(1))
        m = re.search(r"Publicado hace [^\n]+", txt)
        if m:
            out["publicado"] = m.group(0)
        m = re.search(r"Expensas\s*\$?\s*([\d.,]+)", txt)
        if m:
            out["expensas"] = m.group(1)
        return out
    except Exception as e:
        log(f"No pude leer detalle {url}: {e}")
        return {}


# ---------------------------------------------------------------- Zonaprop
ZP = "https://www.zonaprop.com.ar"
JS_ZP = r"""
() => {
  const cards = [...document.querySelectorAll('[data-qa="posting PROPERTY"]')];
  const g = (c, q) => { const e = c.querySelector(`[data-qa="${q}"]`); return e ? e.innerText.trim() : ''; };
  return { title: document.title, items: cards.map(c => {
    const loc = c.querySelector('[data-qa="POSTING_CARD_LOCATION"]');
    const dir = loc && loc.previousElementSibling ? loc.previousElementSibling.innerText.trim() : '';
    return { id: 'ZP' + c.dataset.id, url: location.origin + (c.dataset.toPosting || '').split('?')[0],
      precio: g(c, 'POSTING_CARD_PRICE'),
      attrs: g(c, 'POSTING_CARD_FEATURES').split('\n').map(s => s.trim()).filter(Boolean),
      location: [dir, loc ? loc.innerText.trim() : ''].filter(Boolean).join(', ') };
  }) };
}
"""


def es_cloudflare(page):
    t = (page.title() or "").lower()
    return "just a moment" in t or "un momento" in t or "attention required" in t


def abrir_zp(page, url):
    for intento in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if es_cloudflare(page):  # el desafio de Cloudflare a veces se resuelve solo en unos segundos
                page.wait_for_timeout(15000)
                if es_cloudflare(page):
                    raise Bloqueado("Cloudflare bloqueo Zonaprop")
            data = page.evaluate(JS_ZP)
            if not data["items"] and "propiedades" not in (data["title"] or "").lower() \
                    and "departamentos" not in (data["title"] or "").lower():
                raise RuntimeError(f"pagina sin avisos: {data['title']}")
            for i in data["items"]:
                i["fuente"] = "Zonaprop"
                m = re.match(r"(USD|U\$S|\$)\s*([\d.]+)", i["precio"])
                i["currency"] = ("ARS" if m.group(1) == "$" else "USD") if m else None
                i["price"] = num(m.group(2)) if m else None
            return data["items"]
        except Bloqueado:
            raise
        except Exception as e:
            log(f"Error en {url} (intento {intento + 1}): {e}")
            time.sleep(10 * (intento + 1))
    raise RuntimeError(f"No pude leer {url}")


def barrido_zp(page, con, primera):
    """Lee los avisos mas recientes hasta encontrar una pagina entera ya vista."""
    todos, vistos = [], set()
    for b in CFG["barrios"]:
        for n in range(1, CFG.get("zonaprop_paginas_max", 8) + 1):
            url = f"{ZP}/departamentos-venta-{b}-orden-publicado-descendente" + ("" if n == 1 else f"-pagina-{n}") + ".html"
            items = [i for i in abrir_zp(page, url) if i["id"] not in vistos]
            if not items:
                break
            vistos.update(i["id"] for i in items)
            ya = sum(1 for i in items if con.execute("SELECT 1 FROM avisos WHERE id=?", (i["id"],)).fetchone())
            todos += items
            log(f"Zonaprop {b} pag {n}: {len(items)} avisos, {ya} ya vistos")
            pausa()
            if not primera and ya == len(items):
                break
    return todos


def detalle_zp(page, url):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        if es_cloudflare(page):
            page.wait_for_timeout(15000)
        txt = page.inner_text("body")
        out = {}
        for clave, et in (("cubierta", "cub"), ("total", "tot")):
            m = re.search(r"([\d.,]+)\s*m²\s*" + et + r"\.", txt)
            if m:
                out[clave] = num(m.group(1))
        m = re.search(r"\n(\d+) años\n", txt)
        if m:
            out["antiguedad"] = m.group(1) + " años"
        m = re.search(r"Expensas\s*\$\s*([\d.]+)", txt)
        if m:
            out["expensas"] = m.group(1)
        return out
    except Exception as e:
        log(f"No pude leer detalle {url}: {e}")
        return {}


# ---------------------------------------------------------------- logica principal
def precio_usd(it, mep):
    if not it.get("price"):
        return None
    if it.get("currency") == "USD":
        return float(it["price"])
    if it.get("currency") == "ARS" and mep:
        return float(it["price"]) / mep
    return None


def fmt(x):
    return f"{x:,.0f}".replace(",", ".")


def armar_mensaje(it, usd, d, usd_m2, m2_usado, tipo, motivo):
    aviso_raro = "\n⚠️ <b>USD/m² muy bajo: revisar datos del aviso</b>" if usd_m2 < CFG["usd_m2_sospechoso"] else ""
    sup = []
    if d.get("cubierta"):
        sup.append(f"{d['cubierta']:.0f} m² cub.")
    if d.get("total"):
        sup.append(f"{d['total']:.0f} m² tot.")
    return (f"🏠 <b>{motivo}: USD {fmt(usd_m2)}/m²</b> ({tipo}) · {it.get('fuente', 'Mercado Libre')}{aviso_raro}\n"
            f"💵 USD {fmt(usd)}" + (" (convertido desde $)" if it.get("currency") == "ARS" else "") + "\n"
            f"📐 {' | '.join(sup) or f'{m2_usado:.0f} m²'}\n"
            f"🛏 {html.escape(' | '.join(a for a in it['attrs'] if 'm²' not in a))}\n"
            f"📍 {html.escape(it['location'])}\n"
            + (f"🗓 {d['publicado']}\n" if d.get("publicado") else "")
            + (f"🏛 Antigüedad: {d['antiguedad']}\n" if d.get("antiguedad") else "")
            + (f"Expensas: ${d['expensas']}\n" if d.get("expensas") else "")
            + ("ℹ️ El aviso no informa m² totales\n" if d.get("sin_total") else "")
            + f"{it['url'].split('#')[0]}")


def procesar(con, page, items, ahora, primera, mep, detalle_fn):
    """Guarda los avisos y devuelve (candidatos, resumen, enviados)."""
    umbral = CFG["umbral_usd_m2"]
    metrica = CFG["metrica_m2"]
    alertas, resumen = [], []
    for it in items:
        usd = precio_usd(it, mep)
        m2c, tipo_c = m2_de_card(it["attrs"])
        previo = con.execute("SELECT alertado_precio, primera_vez FROM avisos WHERE id=?", (it["id"],)).fetchone()
        con.execute("""INSERT INTO avisos(id,url,precio_usd,m2_card,tipo_m2,primera_vez,ultima_vez,alertado_precio)
            VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET
            precio_usd=excluded.precio_usd, ultima_vez=excluded.ultima_vez""",
                    (it["id"], it["url"], usd, m2c, tipo_c, ahora.isoformat(), ahora.isoformat()))
        if not usd or not m2c or usd < CFG["precio_min_usd"] or not (15 <= m2c <= 3000):
            continue
        # Filtro previo con la superficie de la tarjeta.
        # Si la tarjeta muestra "totales" y la metrica es "cubierta", el USD/m2 real solo puede ser mayor.
        margen = 1.6 if (metrica == "total" and tipo_c == "cubiertos") else 1.0
        if usd / m2c >= umbral * margen:
            continue
        # Tope de superficie total: si la tarjeta ya muestra >= tope (cubierta o total), el total no puede ser menor
        if CFG.get("max_m2_totales") and m2c >= CFG["max_m2_totales"]:
            continue
        ya_alertado = previo and previo[0] is not None and usd >= previo[0] * 0.995
        if ya_alertado:
            continue
        motivo = "NUEVO" if not previo else "BAJÓ DE PRECIO"
        alertas.append((it, usd, m2c, tipo_c, motivo))
    con.commit()

    # Confirmo con la ficha del aviso (superficie cubierta y total)
    enviados = 0
    for it, usd, m2c, tipo_c, motivo in alertas:
        pausa()
        d = detalle_fn(page, it["url"])
        card_tipo = "cubierta" if tipo_c == "cubiertos" else "total"
        otra = "total" if metrica == "cubierta" else "cubierta"
        m2, tipo = d.get(metrica) or (m2c if card_tipo == metrica else None), metrica
        if not m2:  # el aviso no informa la superficie elegida: uso la otra
            m2, tipo = d.get(otra) or m2c, otra
        if not m2:
            continue
        tope = CFG.get("max_m2_totales")
        total_conocido = d.get("total") or (m2c if tipo_c == "totales" else None)
        if tope and ((total_conocido and total_conocido >= tope) or (d.get("cubierta") or 0) >= tope):
            con.execute("UPDATE avisos SET alertado_precio=? WHERE id=?", (usd, it["id"]))
            con.commit()
            continue
        if tope and not total_conocido:
            d["sin_total"] = True
        usd_m2 = usd / m2
        con.execute("UPDATE avisos SET alertado_precio=? WHERE id=?", (usd, it["id"]))
        con.commit()
        if usd_m2 >= umbral:
            continue
        if primera:
            resumen.append((usd_m2, it, usd, d, m2, tipo))
        else:
            if telegram(armar_mensaje(it, usd, d, usd_m2, m2, tipo, motivo)):
                enviados += 1

    return alertas, resumen, enviados


def correr_zonaprop(con, page, ahora, mep):
    primera = meta_get(con, "zp_inicializado") is None
    try:
        log("Inicio Zonaprop")
        items = barrido_zp(page, con, primera)
        alertas, resumen, enviados = procesar(con, page, items, ahora, primera, mep, detalle_zp)
        if primera:
            resumen.sort(key=lambda x: x[0])
            telegram(f"✅ <b>Zonaprop activado</b>: en los avisos más recientes hay {len(resumen)} que cumplen. "
                     f"Te paso los 5 más baratos; desde ahora solo los nuevos.")
            for usd_m2, it, usd, d, m2, tipo in resumen[:5]:
                telegram(armar_mensaje(it, usd, d, usd_m2, m2, tipo, "YA PUBLICADO"))
                time.sleep(1)
            meta_set(con, "zp_inicializado", ahora.isoformat())
        meta_set(con, "zp_fallos_seguidos", 0)
        log(f"Zonaprop OK. Leidos {len(items)}, candidatos {len(alertas)}, alertas enviadas {enviados}")
    except Exception as e:
        fallos = int(meta_get(con, "zp_fallos_seguidos", 0)) + 1
        meta_set(con, "zp_fallos_seguidos", fallos)
        log(f"FALLO Zonaprop ({fallos} seguidos): {e}\n{traceback.format_exc()}")
        if fallos == 2 or fallos % 6 == 0:
            telegram(f"⚠️ <b>Zonaprop falló {fallos} veces seguidas</b> (Mercado Libre sigue funcionando).\n"
                     f"Motivo: {str(e)[:300]}")


def correr(forzar_completo=False):
    from playwright.sync_api import sync_playwright

    tok = str(CFG.get("telegram_token", ""))
    if not tok or "PEGAR" in tok or "PEGAR" in str(CFG.get("telegram_chat_id", "PEGAR")):
        log("Telegram sin configurar: no corro (asi no se pierden avisos). Carga TELEGRAM_TOKEN y TELEGRAM_CHAT_ID.")
        return
    con = db()
    ahora = datetime.now()
    ult = meta_get(con, "ultimo_completo")
    primera = meta_get(con, "inicializado") is None
    completo = forzar_completo or primera or not ult or \
        (ahora - datetime.fromisoformat(ult)).total_seconds() > CFG["horas_entre_barridos_completos"] * 3600
    umbral = CFG["umbral_usd_m2"]
    metrica = CFG["metrica_m2"]  # "cubierta" o "total"
    mep = dolar_mep()

    with sync_playwright() as p:
        extra = {}
        if CFG.get("proxy"):
            pu = urllib.parse.urlparse(CFG["proxy"])
            extra["proxy"] = {"server": f"{pu.scheme}://{pu.hostname}:{pu.port}"}
            if pu.username:
                extra["proxy"].update(username=urllib.parse.unquote(pu.username),
                                      password=urllib.parse.unquote(pu.password or ""))
        ctx = p.chromium.launch_persistent_context(
            str(DIR / "perfil_navegador"), headless=True, locale="es-AR",
            timezone_id="America/Argentina/Buenos_Aires",
            viewport={"width": 1366, "height": 900}, **extra)
        page = ctx.new_page()
        if meta_get(con, "telegram_ok") is None:
            if telegram("✅ Conexión con Telegram OK. Las alertas de deptos van a llegar acá."):
                meta_set(con, "telegram_ok", ahora.isoformat())
            else:
                log("No pude mandar a Telegram: revisar TELEGRAM_TOKEN y TELEGRAM_CHAT_ID")
        try:
            if "mercadolibre" not in CFG.get("fuentes", ["mercadolibre", "zonaprop"]):
                raise SystemExit
            log(f"Inicio ML {'BARRIDO COMPLETO' if completo else 'publicados hoy'}")
            items = barrido(page, completo)
            log(f"{len(items)} avisos leidos")
            if completo and len(items) < 100:
                raise RuntimeError(f"Barrido completo trajo solo {len(items)} avisos: posible bloqueo o cambio de ML")

            alertas, resumen, enviados = procesar(con, page, items, ahora, primera, mep, detalle)

            if primera:
                resumen.sort(key=lambda x: x[0])
                txt = (f"✅ <b>Alertas activadas</b> ({', '.join(CFG['barrios'])})\n"
                       f"Hoy hay {len(resumen)} avisos en Mercado Libre por debajo de USD {umbral}/m² ({metrica})"
                       + (f" y de menos de {CFG['max_m2_totales']} m² totales" if CFG.get("max_m2_totales") else "") + ".\n"
                       "Desde ahora te aviso solo los nuevos y las bajas de precio.\n\nLos 10 más baratos:")
                telegram(txt)
                for usd_m2, it, usd, d, m2, tipo in resumen[:10]:
                    telegram(armar_mensaje(it, usd, d, usd_m2, m2, tipo, "YA PUBLICADO"))
                    time.sleep(1)
                meta_set(con, "inicializado", ahora.isoformat())
            if completo:
                meta_set(con, "ultimo_completo", ahora.isoformat())
            meta_set(con, "fallos_seguidos", 0)
            log(f"Fin OK. Candidatos {len(alertas)}, alertas enviadas {enviados}")
        except SystemExit:
            pass
        except Exception as e:
            fallos = int(meta_get(con, "fallos_seguidos", 0)) + 1
            meta_set(con, "fallos_seguidos", fallos)
            log(f"FALLO ({fallos} seguidos): {e}\n{traceback.format_exc()}")
            if fallos == 2 or fallos % 6 == 0:
                telegram(f"⚠️ <b>El scraper de Mercado Libre falló {fallos} veces seguidas.</b>\n"
                         f"Motivo: {str(e)[:300]}\nRevisá log.txt en el repositorio.")
        if "zonaprop" in CFG.get("fuentes", ["mercadolibre", "zonaprop"]):
            correr_zonaprop(con, page, ahora, mep)
        ctx.close()


if __name__ == "__main__":
    if "--telegram-id" in sys.argv:
        r = http_json(f"https://api.telegram.org/bot{CFG['telegram_token']}/getUpdates")
        ids = {u["message"]["chat"]["id"] for u in r.get("result", []) if "message" in u}
        print("Tu chat_id:", ", ".join(map(str, ids)) or "ninguno. Mandale un mensaje a tu bot y volve a correr esto.")
    elif "--test" in sys.argv:
        print("Enviado" if telegram("✅ Prueba OK: las alertas de deptos llegan acá.") else "Fallo el envio")
    else:
        correr(forzar_completo="--completo" in sys.argv)
