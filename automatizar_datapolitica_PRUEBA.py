#!/usr/bin/env python3
"""
Automatizador de noticias para datapolitica.com
Scraping RSS -> Reescritura Claude API -> Publicacion panel ASP.NET

IMPORTANTE:
- Solo automatiza Orden 1 (radio=1) y Cinta Testigo (radio=5)
- Editorial (radio=4) NUNCA se toca
- La contrasena viene del secret de GitHub, NUNCA hardcodeada
"""

import os
import re
import time
import json
import io
import xml.etree.ElementTree as ET
import anthropic
import tope_gasto  # tope de gasto diario (USD) de la API
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

# ── Configuracion ─────────────────────────────────────────────────────────────
PANEL_BASE      = "https://datapolitica.com/panel"
PANEL_LOGIN_URL = f"{PANEL_BASE}/login.aspx"
PANEL_NOTA_URL  = f"{PANEL_BASE}/panel_agregar_nota.aspx"
PANEL_LIST_URL  = f"{PANEL_BASE}/panel_listado.aspx"
PANEL_DEL_URL   = f"{PANEL_BASE}/Function.ashx"

PANEL_USER = "admin"
PANEL_PASS = os.environ["DATAPOLITICA_PANEL_PASS"]

CLAUDE_MODEL = "claude-sonnet-4-6"
# v31 (18/12, pedido de Jorge): Sonnet ESCRIBE las notas y hace el control final del titulo;
# Haiku (mas barato) hace las otras revisiones (fidelidad, largo, titulo cortado). Asi rinde mas el tope diario de gasto.
MODELO_REVISION = "claude-haiku-4-5"

RSS_SOURCES = [
    "https://www.infobae.com/arc/outboundfeeds/rss/category/politica/",
    "https://www.perfil.com/feed/politica",
    "https://tn.com.ar/arc/outboundfeeds/rss/category/politica/?outputType=xml",
    "https://www.ambito.com/rss/pages/politica.xml",
    "https://noticiasargentinas.com/rss.xml",
    # Fuentes agregadas (oct-2026) para tener mas noticias nuevas cada hora.
    # Si alguna no responde, se saltea sola sin afectar al resto.
    "https://www.clarin.com/rss/politica/",
    "https://www.lanacion.com.ar/arc/outboundfeeds/rss/category/politica/",
    "https://www.pagina12.com.ar/rss/secciones/el-pais/notas",
    "https://www.eldestapeweb.com/rss/politica",
    "https://www.lavoz.com.ar/arc/outboundfeeds/rss/category/politica/",
    "https://www.losandes.com.ar/arc/outboundfeeds/rss/category/politica/",
    "https://www.cronista.com/files/rss/politica.xml",
    "https://www.mdzol.com/rss/politica.xml",
]

MAX_TITULO = 70
MAX_COPETE = 160
MIN_CUERPO = 2000
MAX_CUERPO = 3200

# 1=Orden1  4=Editorial(NUNCA TOCAR)  5=Cinta Testigo
ORDEN_NOTA  = 1
ORDEN_CINTA = 5

# Cuantos articulos publicar en Orden 1 por corrida
N_ORDEN1 = int(os.environ.get("N_NOTAS") or 5)   # v34: se puede pedir menos a mano. v23: la portada muestra 5 notas de Orden 1 (+ Editorial manual + Cinta); con 6 la primera quedaba afuera

# v28: noticias con mas de estas horas de publicadas NO se usan (evita notas viejas como nuevas)
MAX_EDAD_HORAS = 36
# v29: una noticia de un tema que YA publicamos hace dias (la "reserva") solo vuelve si es de verdad
# nueva: con fecha conocida y de menos de estas horas. Si no se sabe la fecha, no se usa.
MAX_EDAD_RESERVA_HORAS = 12
# v29: notas a borrar una sola vez (id, palabra que debe estar en su titulo publico).
# 4962 = "Patricia Walsh murio a los 74 anos" (7/11), repeticion de la 4912 del 5/11.
NOTAS_A_BORRAR = [(4962, "walsh"),
                  # 5566 (18/12): mismo tema que la 5564 (Presupuesto bonaerense de Kicillof)
                  (5566, "bonaerense"),
                  # 5578 y 5580 (21/12): repiten el paro de la CGT de la 5576
                  (5578, "cordoba"), (5580, "cuatro")]

# MODO PRUEBA: con DRY_RUN=1 se arma todo (titulos, fotos, textos) pero NO se borra ni se publica nada,
# y no se guarda el estado. Sirve para revisar una version nueva antes de que llegue al sitio.
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

# Resumen de la corrida (lo usa el revisor automatico)
RESUMEN = {"publicadas": 0, "cinta": False, "notas": [], "descartes": [], "errores": [], "borrado": ""}

# Palabras que descartan un articulo SIN IMPORTAR el tema
DISCARD_KEYWORDS = [
    # Economia / finanzas
    "dolar", "inflacion", "hipoteca", "uva", "credito hipotecario",
    "tasa de interes", "bolsa", "mercado financiero", "deuda externa",
    "reservas del bcra", "exportaciones", "importaciones",
    "finanzas", "fmi", "fondo monetario",
    "nafta", "combustible", "automotriz", "volkswagen", "toyota", "ford",
    "seat", "renault", "mercedes", "ferrari",
    "pbi", "deficit fiscal", "superavit",
    # Entretenimiento / cultura / deporte
    # Periodistas / conductores de TV/radio (sus notas suelen tener fotos de estudio)
    "fantino", "intratables", "bendita", "mirtha legrand", "susana gimenez",
    "andy kusnetzoff", "viviana canosa", "eduardo feinmann", "jonatan viale",
    "baby etchecopar", "luis majul", "jorge lanata", "diego brancatelli",
    # Entretenimiento / cultura / deporte
    "espectaculo", "concierto", "recital", "festival", "moda",
    "cine", "teatro", "streaming", "netflix", "spotify",
    "futbol", "tenis", "atletismo", "olimpiadas",
    # Turismo / gastronomia
    "turismo", "queso", "gastronomia", "restaurante", "hotel",
    "marketing hotelero", "escapismo",
    # Clima / ciencias
    "ciclon", "huracan", "nino", "nina", "terremoto", "tsunami",
    "volcan", "inundacion", "sequia", "clima", "meteorologico",
    # Politica extranjera
    "reform uk", "laborismo", "reino unido", "trump", "biden", "harris",
    "republica popular", "china popular", "putin", "zelensky", "kremlin",
    "union europea", "otan", "nato", "israel", "palestina", "gaza",
    "estados unidos", "eeuu", "casa blanca", "congreso americano",
    # Espana / politica espanola
    "congreso espanol", "senado espanol", "gobierno espanol",
    "congreso de los diputados", "pedro sanchez", "feijoo",
    "comunidad autonoma", "moncloa",
    # Aeropuertos 2000 / concesion aeroportuaria
    "aeropuertos 2000",
    "red aeroportuaria",
    "concesion aeroportuaria",
    "negocio aeroportuario",
    "privatizacion aeropuertos",
    "aeropuerto privatizado",
]

# El TITULO debe contener al menos una de estas para pasar
ARGENTINA_POLITICS_KEYWORDS = [
    # Politicos clave
    "milei", "kirchner", "macri", "massa", "bullrich", "larreta",
    "kicillof", "cristina", "javier milei", "sergio massa",
    "patricia bullrich", "horacio larreta", "axel kicillof",
    "schiaretti", "llaryora", "passalacqua", "ziliotto",
    # Instituciones politicas
    "gobierno", "congreso", "senado", "diputados", "casa rosada",
    "corte suprema", "poder judicial", "justicia federal",
    "gabinete", "ministerio", "secretaria de",
    # Partidos / movimientos
    "peronismo", "peronista", "kirchnerismo", "kirchnerista",
    "libertad avanza", "pro ", " pro,", "juntos por el cambio",
    "union por la patria", "frente de todos", "oficialismo",
    "oposicion", "bloque", "coalicion",
    # Procesos politicos
    "elecciones", "legislativas", "presidenciales",
    "gobernador", "intendente", "candidato", "campana electoral",
    "voto", "urna", "ballotage",
    # Organismos del estado argentino
    "afip", "anses", "bcra", "conicet", "indec",
    # Politica argentina
    "argentina", "argentino", "argentinos",
    # Mas figuras y cargos (ampliado)
    "karina milei", "adorni", "caputo", "santilli", "espert", "villarruel",
    "pichetto", "scioli", "grabois", "lousteau", "ritondo", "menem",
    "francos", "petri", "cuneo libarona", "lijo", "lorenzetti",
    "vicepresidente", "vicepresidenta", "jefe de gabinete", "ministra", "ministro",
    "senador", "senadora", "diputado", "diputada", "legislatura", "concejal",
    "gobernadores", "gobernadora", "jefe de gobierno", "intendentes",
    "dnu", "decreto", "veto", "reforma", "sesion", "dictamen", "proyecto de ley",
    "partido", "alianza", "campana", "interna", "referente", "dirigente",
    "juez", "jueza", "fiscal", "indagatoria", "procesamiento", "camara federal",
    "paritaria", "gremio", "cgt", "sindicato",
]

STATE_FILE = "state.json"


# v30: cliente de Claude "a prueba de fallas": si Claude tarda, da error o devuelve una respuesta
# vacia, se reintenta hasta 4 veces (antes una respuesta vacia hacia perder la nota entera).
class _MensajesSeguros:
    def __init__(self, real):
        self._real = real

    def create(self, **kw):
        ultimo = None
        for i in range(4):
            try:
                r = self._real.create(**kw)
                txt = "".join(getattr(b, "text", "") or "" for b in (r.content or []))
                if txt.strip():
                    return r
                ultimo = RuntimeError("respuesta vacia de Claude")
            except Exception as e:
                ultimo = e
            print(f"    Aviso: Claude no respondio bien (intento {i + 1}/4): {str(ultimo)[:80]}")
            time.sleep(3 * (i + 1))
        raise ultimo


class _ClienteSeguro:
    def __init__(self):
        self._c = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=3, timeout=120)
        self.messages = _MensajesSeguros(self._c.messages)


def _cliente_seguro():
    return _ClienteSeguro()

# v31: comillas de los titulos. Antes se sacaban TODAS las comillas de los bordes del titulo
# (.strip('"')) y un titulo que terminaba en una cita quedaba sin la comilla de cierre
# (ej.: Villarruel: "Sin industria no hay trabajo). Ahora solo se quitan las comillas que
# envuelven todo el texto y, si queda una comilla sin cerrar, se cierra.
def _limpiar_comillas(s) -> str:
    s = str(s or "").strip()
    if len(s) >= 2 and s[0] in '"\u201c' and s[-1] in '"\u201d':
        interior = s[1:-1]
        n = interior.count('"')
        if n == 0 or (n % 2 == 0 and interior.strip()[:1] != '"'):
            s = interior.strip()
    if s.count('"') % 2 == 1:
        s = s + '"'
    if s.count('\u201c') > s.count('\u201d'):
        s = s + '\u201d'
    return s

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; automatizador/1.0)"}


# ── Estado ────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception as e:
            print(f"   Aviso: No se pudo leer {STATE_FILE}: {e}")
    return {}


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
        print(f"   Estado guardado: {len(state.get('orden1_ids', []))} notas de Orden 1, "
              f"cinta {state.get('cinta_id')}, {len(state.get('published_titles', []))} titulos en historial")
    except Exception as e:
        print(f"   Aviso: No se pudo guardar {STATE_FILE}: {e}")


# ── Normalizacion ──────────────────────────────────────────────────────────────
def _normalize(text: str) -> str:
    return (text.lower()
            .replace('á','a').replace('é','e').replace('í','i')
            .replace('ó','o').replace('ú','u').replace('ü','u')
            .replace('ñ','n'))


# ── Filtros ────────────────────────────────────────────────────────────────────
def should_discard(article: dict) -> bool:
    """Descarta articulos con keywords de economia, entretenimiento, extranjero, etc."""
    text = _normalize(article.get('title', '') + ' ' + article.get('summary', ''))
    # v21: coberturas en vivo / minuto a minuto no sirven como nota (rompen la reescritura)
    _tit = _normalize(article.get('title', ''))
    for kw in ("en vivo", "minuto a minuto", "en directo", "ultimas noticias de"):
        if kw in _tit:
            print(f"   Descartado (cobertura en vivo): {article['title'][:70]}")
            return True
    for kw in DISCARD_KEYWORDS:
        if kw in text:
            print(f"   Descartado ('{kw}'): {article['title'][:70]}")
            return True
    return False


def is_argentina_politics_title(article: dict) -> bool:
    """El TITULO debe contener una keyword especificamente de politica argentina."""
    title = _normalize(article.get('title', ''))
    for kw in ARGENTINA_POLITICS_KEYWORDS:
        if kw in title:
            return True
    print(f"   Titulo sin politica argentina, descartado: {article['title'][:70]}")
    return False


_dedup_client = None


def _get_dedup_client():
    """Singleton del cliente Anthropic para deteccion de duplicados."""
    global _dedup_client
    if _dedup_client is None:
        _dedup_client = _cliente_seguro()
    return _dedup_client


def articles_are_similar(art1: dict, art2: dict) -> bool:
    """
    Detecta articulos duplicados o muy similares usando tres niveles:

    1. SequenceMatcher >= 0.55  → duplicado obvio (sin API)
    2. SequenceMatcher < 0.20   → claramente distintos (sin API)
    3. Zona gris 0.20-0.55      → pregunta a Claude Haiku: mismo evento SI/NO

    El nivel 3 es agoístico al tema: funciona para DNU, elecciones, economia
    o cualquier tema futuro sin ajustar ningun umbral ni lista de palabras.
    """
    from difflib import SequenceMatcher

    # Los articulos del RSS y de la homepage usan la clave "title"; los reescritos usan "titulo".
    t1 = (art1.get("titulo") or art1.get("title") or "").strip()
    t2 = (art2.get("titulo") or art2.get("title") or "").strip()

    if not t1 or not t2:
        return False

    # Nivel 1: similitud textual alta → duplicado obvio
    ratio = SequenceMatcher(None, t1.lower(), t2.lower()).ratio()
    if ratio >= 0.55:
        print(f"  [dup-texto={ratio:.2f}] '{t1[:45]}' / '{t2[:45]}'")
        return True

    # Nivel 2: muy distintos → descartamos sin gastar API
    if ratio < 0.20:
        return False

    # Nivel 3: zona gris → verificacion semantica con Haiku
    try:
        resp = _get_dedup_client().messages.create(
            model="claude-haiku-4-5",
            max_tokens=10,
            messages=[{
                "role": "user",
                "content": (
                    "Estos dos titulos de noticias, "
                    "¿describen exactamente el mismo evento noticioso?\n"
                    "Responde SOLO con SI o NO.\n\n"
                    f"Titulo 1: {t1}\n"
                    f"Titulo 2: {t2}"
                )
            }]
        )
        es_dup = resp.content[0].text.strip().upper().startswith("S")
        if es_dup:
            print(f"  [dup-ia] '{t1[:45]}' / '{t2[:45]}'")
        return es_dup
    except Exception as e:
        print(f"  [dup-error] {e}")
        # Fallback conservador: si la API falla, preferimos no bloquear
        return False


_STOP_TEMA = {
    "gobierno", "politica", "argentina", "argentino", "nacional", "oposicion",
    "oficialismo", "presidente", "elecciones", "provincia", "ministro",
    "senado", "diputados", "congreso", "sobre", "entre", "desde", "hasta",
    "tiene", "ahora", "contra", "despues", "antes", "cuando", "donde",
}


def _palabras_clave(texto: str) -> set:
    return {w for w in re.findall(r"\w{5,}", _normalize(texto)) if w not in _STOP_TEMA}


def es_tema_repetido(titulo: str, titulos_previos: list) -> tuple:
    """
    Dice si una noticia candidata trata un tema que YA publicamos en los ultimos dias.
    Devuelve (repetido, por_texto):
      - (True, True)   -> titulo casi igual a uno ya publicado (sin usar API)
      - (True, False)  -> mismo tema segun Claude Haiku (mismo protagonista y asunto)
      - (False, False) -> tema nuevo (o no se pudo verificar: ante la duda NO bloquea)
    """
    from difflib import SequenceMatcher

    titulo = (titulo or "").strip()
    previos = [p for p in titulos_previos if p]
    if not titulo or not previos:
        return False, False

    # Paso 1: texto casi igual
    for p in previos:
        if SequenceMatcher(None, titulo.lower(), p.lower()).ratio() >= 0.55:
            return True, True

    # Paso 2: elegir solo los previos que comparten alguna palabra clave (los mas recientes primero)
    claves = _palabras_clave(titulo)
    candidatos = [p for p in reversed(previos) if claves & _palabras_clave(p)][:15]
    if not candidatos:
        return False, False

    lista = "\n".join(f"{i+1}. {p}" for i, p in enumerate(candidatos))
    try:
        resp = _get_dedup_client().messages.create(
            model="claude-haiku-4-5",
            max_tokens=10,
            messages=[{
                "role": "user",
                "content": (
                    "Un sitio de noticias ya publico los titulos de la lista. "
                    "¿Alguno trata el MISMO tema o hecho noticioso (mismo protagonista y mismo asunto) "
                    "que el titulo nuevo? Si varios coinciden, responde el numero del primero. "
                    "Responde SOLO con el numero o con NO.\n\n"
                    f"Titulos ya publicados:\n{lista}\n\n"
                    f"Titulo nuevo: {titulo}"
                )
            }]
        )
        rta = resp.content[0].text.strip().upper()
        num = re.match(r"^\d+", rta)
        if num:
            pos = min(max(int(num.group()) - 1, 0), len(candidatos) - 1)
            parecido = candidatos[pos][:50]
            print(f"  [tema-repetido-ia] '{titulo[:50]}' ~ '{parecido}'")
            return True, False
        return False, False
    except Exception as e:
        print(f"  [tema-repetido-error] {e}")
        return False, False


_STOP_CORRIDA = {"para", "pero", "como", "tras", "ante", "sobre", "luego", "solo", "todo", "toda", "todos",
                 "esta", "este", "esto", "estos", "estas", "otra", "otro", "anos", "hace", "dice", "dijo", "sera",
                 "fue", "ser", "mas", "menos", "hoy", "ayer", "nuevo", "nueva", "gran", "cada", "dias", "semana"}


def mismo_tema_en_corrida(titulo: str, titulos_corrida: list) -> bool:
    """v32: dentro de UNA actualizacion, dos notas que comparten 2 o mas palabras clave
    (ej.: 'presupuesto' + 'impositiva') son el mismo tema, aunque el protagonista cambie
    (caso 18/12: 'Kicillof logro el Presupuesto...' y 'Bonaerense aprobo presupuesto...')."""
    def _propios(t):
        # nombres propios: palabras con mayuscula que NO son la primera del titulo
        # (las siglas como "CGT" no cuentan como nombre propio: son el tema)
        return {_normalize(w) for w in re.findall(r"(?<=\s)[A-ZÁÉÍÓÚÑ][\wáéíóúñü]+", t or "") if not w.isupper()}
    def _claves_corrida(t):
        # v35: tambien palabras de 4 letras y siglas ("paro", "CGT"): el 21/12 salieron 3 notas del paro de la CGT
        base = {w for w in re.findall(r"\w{4,}", _normalize(t or "")) if w not in _STOP_TEMA and w not in _STOP_CORRIDA}
        return base | {_normalize(w) for w in re.findall(r"\b[A-ZÁÉÍÓÚÑ]{3,}\b", t or "")}
    _palabras_clave_c = _claves_corrida
    claves = _claves_corrida(titulo)
    for p in titulos_corrida:
        # una persona o lugar en comun (ej.: 'Sergio Massa', 'Buenos Aires') no alcanza: cuentan
        # las palabras del TEMA, sacando las que en los dos titulos son nombres propios
        comunes = (claves & _palabras_clave_c(p or "")) - (_propios(titulo) & _propios(p))
        if len(comunes) >= 2:
            print(f"  [mismo-tema-corrida] '{titulo[:45]}' ~ '{(p or '')[:45]}' ({', '.join(sorted(comunes))})")
            return True
    return False


def titulo_final_repetido(titulo: str, titulos_previos: list) -> bool:
    """Control final: el titulo YA reescrito no puede ser casi igual a uno ya publicado."""
    from difflib import SequenceMatcher
    t = (titulo or "").strip().lower()
    if not t:
        return False
    for p in titulos_previos:
        if p and SequenceMatcher(None, t, p.strip().lower()).ratio() >= 0.65:
            return True
    return False


def patch_css_tipografia():
    """Parchea el CSS del sitio para eliminar 'Patua One' de .patua_tit_ppal.
    Intenta dos métodos: Plesk REST API via HTTP, luego FTP como fallback.
    Se ejecuta en cada corrida: si el CSS se resetea, el siguiente run lo corrige."""
    import ftplib
    import io
    import base64

    host = "datapolitica.com"
    user = "admin"
    # Intentar con PLESK_PASS primero, sino DATAPOLITICA_PANEL_PASS
    passwd = os.environ.get("PLESK_PASS") or os.environ.get("DATAPOLITICA_PANEL_PASS", "")

    # Cadenas a reemplazar (variantes posibles del font-family con Patua One)
    REEMPLAZOS = [
        ('"Patua One", cursive, Arial, "Trebuchet MS", Tahoma', 'arial, "Trebuchet MS", Tahoma, sans-serif'),
        ("'Patua One', cursive, Arial, 'Trebuchet MS', Tahoma", 'arial, "Trebuchet MS", Tahoma, sans-serif'),
        ('"Patua One",cursive,Arial,"Trebuchet MS",Tahoma', 'arial,"Trebuchet MS",Tahoma,sans-serif'),
        ('"Patua One", cursive,', 'arial,'),
        ("'Patua One', cursive,", "arial,"),
        ('"Patua One"', "arial"),
        ("'Patua One'", "arial"),
    ]

    def apply_patch(css_content):
        """Aplica los reemplazos al CSS. Retorna (nuevo_contenido, cambios_hechos)."""
        patched = False
        for old, new in REEMPLAZOS:
            if old in css_content:
                css_content = css_content.replace(old, new)
                patched = True
                print(f"   Reemplazado: {repr(old[:50])} -> {repr(new[:40])}")
        return css_content, patched

    print("\n>> Parcheando CSS tipografia...")

    # ── Método 1: Plesk REST API ──────────────────────────────────────────────
    # Plesk REST API: HTTPS en 8443 (principal) o HTTP en 8880 (fallback)
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    CSS_FILES = ["estilos/estilos.css", "styles/styles.css"]
    plesk_bases = [f"https://{host}:8443", f"http://{host}:8880"]
    plesk_ok = False
    for plesk_base in plesk_bases:
        try:
            sess = requests.Session()
            sess.auth = (user, passwd)
            sess.verify = False
            sess.headers.update({"User-Agent": "Mozilla/5.0"})

            # Buscar dominio
            r = sess.get(f"{plesk_base}/api/v2/domains", timeout=15)
            print(f"   [Plesk API] {plesk_base} -> status={r.status_code}, tipo={r.headers.get('Content-Type','?')[:40]}")
            if r.status_code == 200 and "json" in r.headers.get("Content-Type", ""):
                domains = r.json()
                domain_id = None
                for d in domains:
                    if "datapolitica" in d.get("name", "").lower():
                        domain_id = d.get("id")
                        break
                if domain_id:
                    for css_file in CSS_FILES:
                        r2 = sess.get(
                            f"{plesk_base}/api/v2/domains/{domain_id}/files/content",
                            params={"filename": css_file},
                            timeout=15,
                        )
                        if r2.status_code == 200:
                            css_content = r2.text
                            print(f"   [Plesk API] CSS leído: {css_file} ({len(css_content)} bytes)")
                            new_css, patched = apply_patch(css_content)
                            if patched:
                                r3 = sess.put(
                                    f"{plesk_base}/api/v2/domains/{domain_id}/files/content",
                                    params={"filename": css_file},
                                    data=new_css.encode("utf-8"),
                                    timeout=15,
                                )
                                if r3.status_code in (200, 204):
                                    print("   [Plesk API] CSS guardado OK")
                                    plesk_ok = True
                                    return
                                else:
                                    print(f"   [Plesk API] Error al guardar: {r3.status_code}")
                            else:
                                print("   [Plesk API] CSS ya correcto")
                                return
                else:
                    print(f"   [Plesk API] Dominio no encontrado en respuesta")
            else:
                print(f"   [Plesk API] Respuesta no JSON: {r.text[:150]}")
        except Exception as e:
            print(f"   [Plesk API] Error con {plesk_base}: {type(e).__name__}: {e}")
    if not plesk_ok:
        print("   [Plesk API] Ambos endpoints fallaron. Intentando FTP...")

    # ── Método 2: FTP ─────────────────────────────────────────────────────────
    FTP_PATHS = [
        "httpdocs/estilos/estilos.css",
        "httpdocs/styles/styles.css",
        "estilos/estilos.css",
        "styles/styles.css",
    ]
    try:
        ftp = ftplib.FTP()
        ftp.connect(host, 21, timeout=20)
        ftp.login(user, passwd)
        ftp.set_pasv(True)
        print(f"   [FTP] Conectado OK")

        css_content = None
        css_path = None
        for path in FTP_PATHS:
            try:
                buf = io.BytesIO()
                ftp.retrbinary(f"RETR {path}", buf.write)
                css_content = buf.getvalue().decode("utf-8", errors="replace")
                css_path = path
                print(f"   [FTP] CSS encontrado: {path} ({len(css_content)} bytes)")
                break
            except ftplib.error_perm:
                continue

        if css_content is None:
            print("   [FTP] No se encontró el CSS en ninguna ruta conocida.")
            ftp.quit()
            return

        new_css, patched = apply_patch(css_content)
        if patched:
            ftp.storbinary(f"STOR {css_path}", io.BytesIO(new_css.encode("utf-8")))
            print("   [FTP] CSS guardado OK — Patua One eliminada")
        else:
            print("   [FTP] CSS ya correcto")

        ftp.quit()

    except ftplib.all_errors as e:
        print(f"   [FTP] Error: {e}")
    except Exception as e:
        print(f"   Error inesperado en parche CSS: {e}")


def diagnostico_servidor() -> dict:
    """v29: SOLO LECTURA. Prueba si se puede entrar por FTP y si web.config fija utf-8.
    No muestra el contenido del archivo (puede tener datos privados)."""
    import ftplib
    res = {"fecha": datetime.utcnow().strftime("%Y-%m-%d %H:%M")}
    try:
        r = requests.get("https://datapolitica.com/", headers=HEADERS, timeout=20)
        res["home_charset_en_cabecera"] = "charset" in r.headers.get("Content-Type", "").lower()
    except Exception as e:
        res["home_error"] = type(e).__name__
    passwd = os.environ.get("PLESK_PASS") or os.environ.get("DATAPOLITICA_PANEL_PASS", "")
    try:
        ftp = ftplib.FTP()
        ftp.connect("datapolitica.com", 21, timeout=20)
        ftp.login("admin", passwd)
        res["ftp"] = "ok"
        for path in ("httpdocs/web.config", "web.config"):
            try:
                buf = io.BytesIO()
                ftp.retrbinary(f"RETR {path}", buf.write)
                txt = buf.getvalue().decode("utf-8", errors="ignore").lower()
                res["web_config"] = path
                res["tiene_globalization"] = "<globalization" in txt
                res["tiene_responseencoding_utf8"] = 'responseencoding="utf-8"' in txt
                break
            except ftplib.error_perm:
                continue
        ftp.quit()
    except Exception as e:
        res["ftp"] = f"no ({type(e).__name__})"
    return res


def delete_note(session: requests.Session, note_id: int) -> bool:
    url = f"{PANEL_DEL_URL}?mod=deletenews&ids={note_id}"
    try:
        resp = session.get(url, timeout=20)
        result = resp.text.strip()
        ok = result.lower().startswith("ok")
        print(f"   Borrar nota {note_id}: {'OK' if ok else 'ERROR'} ({result[:80]})")
        return ok
    except Exception as e:
        print(f"   Borrar nota {note_id}: excepcion: {e}")
        return False


def delete_all_orden1(session: requests.Session) -> int:
    """Scrapes panel_listado.aspx y borra TODOS los articulos de radio=1 (Orden 1).
    No depende del state.json - elimina todo lo que encuentre en el panel."""
    try:
        resp = session.get(PANEL_LIST_URL, timeout=30)
        soup = BeautifulSoup(resp.text, "html.parser")
        borrados = 0
        intentados = 0

        for a in soup.find_all("a", href=True):
            href = a["href"]
            m = re.search(r'panel_agregar_nota\.aspx\?id=(\d+)', href)
            if not m:
                continue
            note_id = int(m.group(1))

            # Buscar la fila de la tabla para ver el radio
            row = a.find_parent("tr")
            if row:
                cells = row.find_all("td")
                es_orden1 = False
                for cell in cells:
                    txt = cell.get_text(strip=True)
                    if txt == "1":
                        es_orden1 = True
                        break
                if not es_orden1:
                    continue

            intentados += 1
            if delete_note(session, note_id):
                borrados += 1

        print(f"   delete_all_orden1: intentados={intentados}, borrados={borrados}")
        return borrados
    except Exception as e:
        print(f"   Aviso: No se pudo scrapear panel para borrar: {e}")
        return 0


# ── Login ──────────────────────────────────────────────────────────────────────
def login(session: requests.Session) -> bool:
    print(f"   GET {PANEL_LOGIN_URL}")
    resp = session.get(PANEL_LOGIN_URL, timeout=30)
    print(f"   Status: {resp.status_code} | URL: {resp.url}")

    soup = BeautifulSoup(resp.text, "html.parser")

    vs  = soup.find("input", {"id": "__VIEWSTATE"})
    vsg = soup.find("input", {"id": "__VIEWSTATEGENERATOR"})
    ev  = soup.find("input", {"id": "__EVENTVALIDATION"})

    if not vs:
        print(f"   ERROR: No se encontro __VIEWSTATE. HTML: {resp.text[:300]}")
        return False

    btn = soup.find("input", {"type": "submit"})
    btn_name  = btn["name"]  if btn and btn.get("name")  else "btnIngresar"
    btn_value = btn["value"] if btn and btn.get("value") else "ingresar"

    payload = {
        "__VIEWSTATE":          vs["value"],
        "__VIEWSTATEGENERATOR": vsg["value"] if vsg else "",
        "__EVENTVALIDATION":    ev["value"]  if ev  else "",
        "txtUsuario":           PANEL_USER,
        "txtClave":             PANEL_PASS,
        btn_name:               btn_value,
    }

    resp2 = session.post(PANEL_LOGIN_URL, data=payload, timeout=30, allow_redirects=True)
    print(f"   Status: {resp2.status_code} | URL final: {resp2.url}")

    ok = "login" not in resp2.url.lower()
    if not ok:
        print(f"   ERROR: Login fallo. HTML preview: {resp2.text[:500]}")
    else:
        print(f"   Login exitoso -> {resp2.url}")

    return ok


# ── ViewState ──────────────────────────────────────────────────────────────────
def get_viewstate(session: requests.Session) -> dict | None:
    resp = session.get(PANEL_NOTA_URL, timeout=30)

    if "login" in resp.url.lower():
        print(f"   ERROR: get_viewstate redireciono al login")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    vs  = soup.find("input", {"id": "__VIEWSTATE"})
    if not vs:
        print(f"   ERROR: __VIEWSTATE no encontrado en {resp.url}")
        return None

    return {
        "__VIEWSTATE":          vs["value"],
        "__VIEWSTATEGENERATOR": soup.find("input", {"id": "__VIEWSTATEGENERATOR"})["value"],
        "__EVENTVALIDATION":    soup.find("input", {"id": "__EVENTVALIDATION"})["value"],
    }


# ── RSS ────────────────────────────────────────────────────────────────────────
def arreglar_letras(texto: str) -> str:
    """v28: repara tildes rotas ("LeÃ³n" -> "León") cuando un diario manda el texto con la
    codificacion equivocada. Si el texto esta bien, lo devuelve igual."""
    if not texto or not any(c in texto for c in "ÃÂâ"):
        return texto
    try:
        crudo = bytearray()
        for c in texto:
            try:
                crudo += c.encode("cp1252")
            except UnicodeEncodeError:
                if ord(c) > 255:
                    return texto
                crudo.append(ord(c))  # caracteres que cp1252 no tiene (ej. el de la comilla de cierre)
        return crudo.decode("utf-8")
    except UnicodeDecodeError:
        return texto


def _leer_fecha(texto: str):
    """Convierte la fecha de una noticia (formato RSS o ISO) a fecha con zona horaria. None si no se puede."""
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        f = parsedate_to_datetime(texto)
    except Exception:
        f = None
    if f is None:
        try:
            f = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except Exception:
            return None
    if f.tzinfo is None:
        f = f.replace(tzinfo=timezone(timedelta(hours=-3)))  # sin zona: hora argentina
    return f


def edad_horas(art: dict):
    """Horas desde que se publico la noticia (segun el diario). None si no se sabe."""
    f = art.get("_fecha") or art.get("_fecha_pagina")
    if not f:
        return None
    return (datetime.now(timezone.utc) - f).total_seconds() / 3600


def es_noticia_vieja(art: dict) -> bool:
    e = edad_horas(art)
    if e is not None and e > MAX_EDAD_HORAS:
        return True
    # v29: tema ya publicado hace dias -> solo si sabemos que la noticia es de las ultimas horas
    if art.get("_reserva") and art.get("_fecha_revisada"):
        return e is None or e > MAX_EDAD_RESERVA_HORAS
    return False


_PATRON_MUERTE = re.compile(r"\b(murio|muere|fallecio|fallece|fallecimiento|despiden|despidieron|velatorio)\b")


def es_noticia_de_muerte(titulo: str) -> bool:
    """v29: un fallecimiento es una noticia de una sola vez: si ya la publicamos, no vuelve."""
    return bool(_PATRON_MUERTE.search(_normalize(titulo or "")))


def _parse_rss(xml_text) -> list[dict]:
    """Recibe el feed como bytes (asi se respeta la codificacion que declara el diario)."""
    articles = []
    try:
        root = ET.fromstring(xml_text)
        ns = {"atom": "http://www.w3.org/2005/Atom",
              "media": "http://search.yahoo.com/mrss/",
              "dc": "http://purl.org/dc/elements/1.1/"}
        items = root.findall(".//item")
        for item in items:
            title = arreglar_letras((item.findtext("title") or "").strip())
            desc  = arreglar_letras((item.findtext("description") or
                     item.findtext("content") or "").strip())
            link  = (item.findtext("link") or "").strip()
            fecha = _leer_fecha(item.findtext("pubDate") or
                                item.findtext("dc:date", namespaces=ns) or "")
            img_url = ""
            media_content = item.find("media:content", ns)
            if media_content is not None:
                img_url = media_content.get("url", "")
            if not img_url:
                enclosure = item.find("enclosure")
                if enclosure is not None and "image" in enclosure.get("type", ""):
                    img_url = enclosure.get("url", "")
            if title:
                articles.append({"title": title, "summary": desc,
                                  "link": link, "img_url": img_url, "_fecha": fecha})
        if not articles:
            for entry in root.findall(".//atom:entry", ns):
                title   = arreglar_letras((entry.findtext("atom:title", namespaces=ns) or "").strip())
                summary = arreglar_letras((entry.findtext("atom:summary", namespaces=ns) or
                           entry.findtext("atom:content", namespaces=ns) or "").strip())
                fecha   = _leer_fecha(entry.findtext("atom:published", namespaces=ns) or
                                      entry.findtext("atom:updated", namespaces=ns) or "")
                link_el = entry.find("atom:link[@rel='alternate']", ns)
                link    = link_el.get("href", "") if link_el is not None else ""
                if title:
                    articles.append({"title": title, "summary": summary,
                                     "link": link, "img_url": "", "_fecha": fecha})
    except Exception as e:
        print(f"   Aviso: feed ilegible ({type(e).__name__}: {str(e)[:80]})")
    return articles


def fetch_articles(n: int = 40) -> list[dict]:
    from collections import defaultdict

    # Paso 1: recolectar todos los articulos con su fuente (sin deduplicar)
    all_items = []
    conteo_fuentes = {}
    for url in RSS_SOURCES:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            items = _parse_rss(resp.content)
            viejas = [a for a in items if es_noticia_vieja(a)]
            for a in viejas:
                print(f"   Noticia vieja ({edad_horas(a):.0f} h), descartada: {a['title'][:60]}")
            items = [a for a in items if not es_noticia_vieja(a)]
            for art in items:
                if art.get("title"):
                    art["_fuente"] = url
                    all_items.append(art)
            print(f"   RSS {url[:50]}: {len(items)} articulos")
            conteo_fuentes[url] = len(items)
        except Exception as e:
            print(f"   Error al obtener {url}: {e}")
            conteo_fuentes[url] = "no responde"

    # Paso 2: contar en cuantas fuentes aparece cada titulo (normalizado)
    titulo_fuentes = defaultdict(set)
    for art in all_items:
        clave = _normalize(art["title"])[:80]
        titulo_fuentes[clave].add(art["_fuente"])

    # Paso 3: deduplicar por titulo exacto, guardar conteo de fuentes
    seen_titles = set()
    articles = []
    for art in all_items:
        t = art["title"]
        if t in seen_titles:
            continue
        seen_titles.add(t)
        clave = _normalize(t)[:80]
        art["_n_fuentes"] = len(titulo_fuentes[clave])
        articles.append(art)

    print(f"   Total articulos en pool: {len(articles)}")
    global POOL_COMPLETO
    POOL_COMPLETO = list(all_items)   # v28: todas las noticias de todos los diarios, para chequear temas sensibles
    # Intercalar las fuentes (1 de cada una por turno) para que no quede todo el pool
    # ocupado por la primera fuente (antes Infobae llenaba los 40 lugares)
    por_fuente = defaultdict(list)
    for art in articles:
        por_fuente[art["_fuente"]].append(art)
    mezcla = []
    while any(por_fuente.values()):
        for f in list(por_fuente.keys()):
            if por_fuente[f]:
                mezcla.append(por_fuente[f].pop(0))
    try:
        RESUMEN["fuentes"] = [f"{u.split('/')[2]}: {c}" for u, c in conteo_fuentes.items()]
        RESUMEN["fuentes"].append(f"Total en el pool: {len(articles)} (se usan {min(n, len(mezcla))})")
    except Exception:
        pass
    return mezcla[:n]


def get_current_homepage_articles() -> list[dict]:
    try:
        resp = requests.get("http://datapolitica.com/index.aspx",
                            headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.content, "html.parser")
        titles = set()
        for a in soup.find_all("a"):
            text = a.get_text(strip=True)
            if 25 <= len(text) <= 200:
                titles.add(text)
        result = [{"title": t, "summary": ""} for t in titles]
        print(f"   Titulos actuales en homepage: {len(result)}")
        return result
    except Exception as e:
        print(f"   Aviso: No se pudo scrapear homepage: {e}")
        return []


# ── Imagen ─────────────────────────────────────────────────────────────────────
_CASCADAS = {}


def _cascada(nombre):
    """Carga el detector de caras de OpenCV (si el paquete no trae el archivo, lo baja una vez)."""
    if nombre in _CASCADAS:
        return _CASCADAS[nombre]
    import cv2, os, requests as _rq
    ruta = os.path.join(getattr(cv2, "data", None) and cv2.data.haarcascades or "", nombre)
    if not os.path.exists(ruta):
        ruta = os.path.join("/tmp", nombre)
        if not os.path.exists(ruta):
            url = "https://raw.githubusercontent.com/opencv/opencv/4.x/data/haarcascades/" + nombre
            r = _rq.get(url, timeout=30)
            r.raise_for_status()
            open(ruta, "wb").write(r.content)
    cas = cv2.CascadeClassifier(ruta)
    _CASCADAS[nombre] = cas if not cas.empty() else None
    return _CASCADAS[nombre]


def _caras(img):
    """Devuelve lista de (x, y, w, h) de caras detectadas (solo deteccion, no reconoce a nadie)."""
    try:
        import cv2, numpy as np
        arr = np.array(img.convert("L"))
        cas = _cascada("haarcascade_frontalface_default.xml")
        if cas is None:
            return []
        h, w = arr.shape
        m = max(24, int(min(w, h) * 0.06))
        caras = cas.detectMultiScale(arr, scaleFactor=1.1, minNeighbors=6, minSize=(m, m))
        if len(caras) == 0:
            prof = _cascada("haarcascade_profileface.xml")
            if prof is not None:
                caras = prof.detectMultiScale(arr, scaleFactor=1.1, minNeighbors=6, minSize=(m, m))
        caras = [tuple(int(v) for v in c) for c in caras]
        if not caras:
            return []
        # quedarse con las caras importantes (al menos 40% del tamano de la mas grande)
        mayor = max(c[2] for c in caras)
        return [c for c in caras if c[2] >= mayor * 0.4]
    except Exception:
        return []


# Calidad de encuadre de cada foto ya recortada (por su huella): True = bien encuadrada
_ENCUADRE: dict = {}


_ENCUADRE_VISUAL: dict = {}


def _encuadre_visual_ok(data: bytes) -> bool:
    """v24: Claude Haiku mira la foto YA RECORTADA, como se va a ver en el sitio.
    False si es un primer plano exagerado o si la cabeza/cara esta cortada por un borde."""
    import hashlib as _h
    clave = _h.md5(data).hexdigest()
    if clave in _ENCUADRE_VISUAL:
        return _ENCUADRE_VISUAL[clave]
    ok = True
    try:
        import base64
        cli = _cliente_seguro()
        resp = cli.messages.create(
            model="claude-haiku-4-5",
            max_tokens=5,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(data).decode()}},
                {"type": "text", "text": (
                    "Esta foto va como imagen principal de una noticia. Responde MAL si la persona principal aparece en un "
                    "primer plano exagerado (la cara ocupa mas o menos la mitad del alto de la foto o mas), o si su cabeza "
                    "o su cara estan cortadas por algun borde (por ejemplo, sin la parte de arriba de la cabeza). "
                    "Si la persona se ve bien encuadrada (cabeza entera, con algo de espacio alrededor) o si no hay "
                    "una persona en primer plano, responde BIEN. Responde solo BIEN o MAL.")}
            ]}]
        )
        ok = not resp.content[0].text.strip().upper().startswith("MAL")
    except Exception as e:
        print(f"   Aviso revision de encuadre: {e}")
        ok = True
    _ENCUADRE_VISUAL[clave] = ok
    return ok


def encuadre_ok(data: bytes) -> bool:
    """False si la foto era un primer plano exagerado o la cara estaba cortada por un borde
    (control por deteccion de caras + v24: control visual de la foto final con Claude Haiku)."""
    import hashlib
    if not _ENCUADRE.get(hashlib.md5(data).hexdigest(), True):
        return False
    return _encuadre_visual_ok(data)


def _evaluar_encuadre(caras, w, h) -> bool:
    if not caras:
        return True  # sin caras detectadas no se puede juzgar
    mayor = max(caras, key=lambda c: c[2] * c[3])
    x, y, cw, ch = mayor
    if ch > h * 0.50 or cw > w * 0.45:
        return False  # primer plano: la cara ocupa casi toda la foto
    margen_x, margen_y = w * 0.02, h * 0.02
    if x < margen_x or x + cw > w - margen_x or y < margen_y:
        return False  # cara pegada o cortada por un borde
    return True


def encuadre_salida_ok(out: bytes, caja=None) -> bool:
    """v33: mide la cara en la foto FINAL (1200x675). Mal si la cara es muy grande o toca un borde.
    `caja` = donde quedo la cara de la foto original despues del recorte (sirve aunque en la foto
    final la cara quede tan cortada que el detector ya no la encuentre)."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(out)).convert("RGB")
        W, H = img.size
        caras = _caras(img)
        if caja is not None:
            caras = list(caras) + [tuple(caja)]
        if not caras:
            return True
        x, y, cw, ch = max(caras, key=lambda c: c[2] * c[3])
        if ch > H * 0.40 or cw > W * 0.30:
            return False          # primer plano exagerado
        if y < H * 0.04 or y + ch > H * 0.90:
            return False          # frente o menton pegados/cortados por el borde
        if x < W * 0.15 or x + cw > W * 0.85:
            return False          # en la portada se recortan los costados: la cara quedaria cortada
        return True
    except Exception:
        return True


def _crop_to_16_9(data: bytes) -> bytes:
    """Recorta a 16:9 (1200x675) centrando las CARAS de la foto, para que ninguna miniatura
    de la portada (que recorta los costados) deje a la persona cortada o fuera de cuadro.
    Si la cara esta pegada a un borde, completa el costado con un fondo difuminado."""
    try:
        from PIL import Image, ImageFilter
        img = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = img.size
        R = 16 / 9
        caja_final = None
        caras = _caras(img)
        if caras:
            x0 = min(c[0] for c in caras); x1 = max(c[0] + c[2] for c in caras)
            y0 = min(c[1] for c in caras); y1 = max(c[1] + c[3] for c in caras)
            cx = (x0 + x1) / 2
            cy = (y0 + y1) / 2
            ancho_caras = x1 - x0
            alto_cara = max(c[3] for c in caras)
            # tamano del recorte: lo mas grande posible DENTRO de la foto
            cw = min(w, h * R)
            if ancho_caras / 0.70 > cw:
                # v33: caras muy repartidas (foto grupal, ej. el estrado de Diputados): antes se alejaba
                # la camara y quedaba una franja borrosa enorme. Ahora se centra en la cara principal.
                _p = max(caras, key=lambda c: c[2] * c[3])
                cx, cy = _p[0] + _p[2] / 2, _p[1] + _p[3] / 2
            ch = cw / R
            # v24: la cara ocupa como maximo ~35% del alto del recorte (cabeza entera y hombros);
            # en fotos verticales (retratos) se completan los costados con fondo difuminado
            # en vez de acercar la camara a la cara
            ch = max(ch, min(h, alto_cara / 0.35))
            ch = max(ch, alto_cara / 0.45)
            cw = ch * R
            # posicion: caras centradas a lo ancho y en el tercio superior-medio
            left = cx - cw / 2
            top = cy - ch * 0.40
            # si el recorte se sale de la foto, ampliar el lienzo con fondo difuminado
            pad_l = max(0, -left); pad_r = max(0, left + cw - w)
            pad_t = max(0, -top); pad_b = max(0, top + ch - h)
            # arriba/abajo preferimos mover el recorte antes que rellenar
            if pad_t or pad_b:
                if ch <= h:
                    top = min(max(0, top), h - ch); pad_t = pad_b = 0
            if pad_l or pad_r or pad_t or pad_b:
                W = int(w + pad_l + pad_r) + 1; H = int(h + pad_t + pad_b) + 1
                fondo = img.resize((W, H)).filter(ImageFilter.GaussianBlur(40))
                fondo.paste(img, (int(pad_l), int(pad_t)))
                img = fondo
                left += pad_l; top += pad_t
            img = img.crop((int(left), int(top), int(left + cw), int(top + ch)))
            # v33: donde queda la cara mas grande en la foto final (1200x675)
            _fx, _fy, _fw, _fh = max(caras, key=lambda c: c[2] * c[3])
            _k = 1200 / cw
            caja_final = ((_fx + pad_l - left) * _k, (_fy + pad_t - top) * _k, _fw * _k, _fh * _k)
        else:
            cur = w / h
            if cur > R:
                nw = int(h * R); left = (w - nw) // 2
                img = img.crop((left, 0, left + nw, h))
            elif cur < R:
                nh = int(w / R)
                img = img.crop((0, 0, w, nh))  # sin caras detectadas: desde arriba
        img = img.resize((1200, 675), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        out = buf.getvalue()
        import hashlib
        # v33: se juzga la foto TAL COMO SE PUBLICA (recortada), no solo la original. El 19/12 paso una foto
        # de Martin Menem con la cara enorme y el menton cortado porque se media sobre la foto original.
        _ENCUADRE[hashlib.md5(out).hexdigest()] = _evaluar_encuadre(caras, w, h) and encuadre_salida_ok(out, caja_final)
        return out
    except Exception as e:
        print(f"   Aviso: No se pudo recortar imagen: {e}")
        return data


def _is_journalist_studio_image(img) -> bool:
    """Usa Claude Haiku para detectar si la imagen es de periodista/conductor en estudio.
    Retorna True si ES imagen de periodista (debe descartarse)."""
    try:
        import base64, io as _io
        buf = _io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=60)
        b64 = base64.b64encode(buf.getvalue()).decode()
        cli = _cliente_seguro()
        resp = cli.messages.create(
            model="claude-haiku-4-5",
            max_tokens=5,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
                    {"type": "text", "text": "¿Es esta imagen un periodista o conductor en estudio de radio/TV (microfono, auriculares, fondo de estudio)? Responde solo SI o NO."}
                ]
            }]
        )
        answer = resp.content[0].text.strip().upper().replace("Í","I").replace("É","E")
        return answer.startswith("SI") or answer.startswith("SÍ")
    except Exception as e:
        print(f"   Aviso clasificacion Claude: {e}")
        return False  # si falla, no descartar


_CACHE_MARCA: dict = {}

def foto_con_marca(data: bytes) -> bool:
    """v22: True si la foto tiene sobreimpreso el logo, sello o marca de agua de un medio o agencia
    (ej.: NA - Noticias Argentinas, Infobae, TN, Clarin, AFP) o un zocalo/placa de TV.
    Esas fotos NO se usan. Si la revision falla, se toma como SIN marca (no frena la publicacion)."""
    import hashlib as _h
    clave = _h.md5(data).hexdigest()
    if clave in _CACHE_MARCA:
        return _CACHE_MARCA[clave]
    resultado = False
    try:
        import base64, io as _io
        from PIL import Image as _I
        im = _I.open(_io.BytesIO(data)).convert("RGB")
        im.thumbnail((1024, 1024))
        buf = _io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        cli = _cliente_seguro()
        resp = cli.messages.create(
            model="claude-haiku-4-5",
            max_tokens=5,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
                    {"type": "text", "text": (
                        "Mira con atencion las esquinas y los bordes de la foto. "
                        "¿Tiene sobreimpreso (agregado encima de la foto) el logo, sello, nombre o marca de agua "
                        "de un medio de comunicacion o agencia de noticias (por ejemplo NA / Noticias Argentinas, "
                        "Telam, Infobae, TN, Clarin, La Nacion, LN+, A24, C5N, Perfil, Ambito, AFP, Reuters, EFE, AP), "
                        "o un zocalo / placa de television con texto? "
                        "Los carteles, banderas o logos que estan en el lugar fotografiado (atriles, fondos de actos) NO cuentan. "
                        "Responde solo SI o NO.")}
                ]
            }]
        )
        answer = resp.content[0].text.strip().upper().replace("Í", "I")
        resultado = answer.startswith("SI")
    except Exception as e:
        print(f"   Aviso revision de marca en foto: {e}")
        resultado = False
    _CACHE_MARCA[clave] = resultado
    if resultado:
        print("   Foto con marca de un medio (logo/sello/marca de agua): NO se usa")
    return resultado


_URL_BLACKLIST = (
    "via.placeholder.com",
    "scorecardresearch.com",
    "e-planning.net",
    "doubleclick.net",
    "googlesyndication.com",
    "ads.",
)

def _download_image(url: str) -> bytes | None:
    if any(b in url for b in _URL_BLACKLIST):
        return None
    try:
        # v33: Wikimedia exige que el robot se identifique; si no, devuelve una pagina de error
        _hdr = ({"User-Agent": "datapolitica-bot/1.0 (https://datapolitica.com)"}
                if "wikimedia.org" in url or "wikipedia.org" in url else HEADERS)
        for _i in range(3):
            resp = requests.get(url, headers=_hdr, timeout=15, stream=True)
            if resp.status_code != 429:
                break
            time.sleep(3 * (_i + 1))
        content_type = resp.headers.get("content-type", "")
        if "image" not in content_type:
            print(f"   Imagen descartada (content-type={content_type[:40]}): {url[:60]}")
            return None
        data = resp.content
        if len(data) < 3000:
            print(f"   Imagen descartada por tamano ({len(data)//1024}KB < 3KB): {url[:60]}")
            return None
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(data))
            w, h = img.size
            if w < 200 or h < 100:
                print(f"   Imagen descartada por dimensiones ({w}x{h}): {url[:60]}")
                return None
            ratio = w / h
            if ratio < 0.3:
                print(f"   Imagen descartada (banner vertical extremo, ratio={ratio:.2f}): {url[:60]}")
                return None
            if ratio > 6.0:
                print(f"   Imagen descartada (banner horizontal extremo, ratio={ratio:.2f}): {url[:60]}")
                return None
        except Exception:
            if len(data) < 5000:
                return None

        data = _crop_to_16_9(data)
        print(f"   Imagen descargada y recortada a 16:9: {len(data)//1024}KB")
        return data
    except Exception as e:
        print(f"   Error descargando imagen {url[:80]}: {e}")
    return None


def _es_url_logo(url: str) -> bool:
    """Rechaza URLs que parezcan logos, íconos o imágenes de marca."""
    u = url.lower()
    if any(kw in u for kw in ['logo', 'icon', 'favicon', 'brand']):
        return True
    return False


_PATRON_FECHA_JSON = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')


def _fecha_de_pagina(soup, html_bytes: bytes):
    """v28: fecha de publicacion que declara la pagina de la noticia (si la tiene)."""
    for attrs in ({"property": "article:published_time"}, {"name": "article:published_time"},
                  {"itemprop": "datePublished"}, {"name": "date"}, {"name": "pubdate"},
                  {"property": "og:article:published_time"}):
        m = soup.find("meta", attrs)
        if m and m.get("content"):
            f = _leer_fecha(m["content"])
            if f:
                return f
    t = soup.find("time", attrs={"datetime": True})
    m = _PATRON_FECHA_JSON.search(html_bytes.decode("utf-8", errors="ignore"))
    if m:
        f = _leer_fecha(m.group(1))
        if f:
            return f
    if t:
        return _leer_fecha(t["datetime"])
    return None


def _scrape_best_image(link: str, art: dict | None = None) -> bytes | None:
    """Extrae la mejor imagen disponible del artículo: og:image, twitter:image, primera img grande."""
    try:
        resp = requests.get(link, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(resp.content, "html.parser")
        if art is not None and (not art.get("_fecha") or art.get("_reserva")):
            _fp = _fecha_de_pagina(soup, resp.content)
            if _fp:
                # v29: si el diario y el RSS no coinciden, vale la fecha MAS VIEJA (el RSS a veces
                # pone la hora de la ultima actualizacion, no la de publicacion)
                if art.get("_fecha"):
                    art["_fecha"] = min(art["_fecha"], _fp)
                art["_fecha_pagina"] = _fp
            art["_fecha_revisada"] = True
            if es_noticia_vieja(art):
                return None

        # 1) og:image
        og = (soup.find("meta", {"property": "og:image"}) or
              soup.find("meta", {"name": "og:image"}))
        if og:
            url = og.get("content", "").strip()
            if url and not _es_url_logo(url):
                data = _download_image(url)
                if data:
                    print(f"   Imagen desde og:image")
                    return data

        # 2) twitter:image
        tw = (soup.find("meta", {"name": "twitter:image"}) or
              soup.find("meta", {"property": "twitter:image"}))
        if tw:
            url = tw.get("content", "").strip()
            if url and not _es_url_logo(url):
                data = _download_image(url)
                if data:
                    print(f"   Imagen desde twitter:image")
                    return data

        # 3) Primera <img> grande dentro del artículo
        for img_tag in soup.find_all("img", src=True):
            src = img_tag.get("src", "").strip()
            if not src or src.startswith("data:") or _es_url_logo(src):
                continue
            if not src.startswith("http"):
                from urllib.parse import urljoin
                src = urljoin(link, src)
            data = _download_image(src)
            if data:
                print(f"   Imagen desde <img> del artículo")
                return data

    except Exception as e:
        print(f"   No se pudo scrapear imagen de {link}: {e}")
    return None


# ── Foto de la persona nombrada en el titulo ───────────────────────────────────
def _nombre_del_titulo(titulo: str) -> str:
    """Si el titulo empieza con 'Nombre Apellido: ...', devuelve 'Nombre Apellido'. Si no, ''."""
    if ":" not in (titulo or ""):
        return ""
    cand = titulo.split(":", 1)[0].strip()
    palabras = cand.split()
    if not (2 <= len(palabras) <= 5):
        return ""
    if palabras[0].lower() in {"el", "la", "los", "las", "un", "una", "unos", "unas", "ante", "tras", "sin"}:
        return ""  # 'El Gobierno: ...', 'La oposicion: ...' no son personas
    conectores = {"de", "del", "la", "las", "los", "y", "da", "di", "van", "von"}
    for w in palabras:
        if w.lower() in conectores:
            continue
        if not w[0].isupper():
            return ""
    return cand


def persona_del_titulo(client, titulo: str, copete: str, art: dict) -> str:
    """Devuelve el NOMBRE COMPLETO de la persona que nombra el titulo (aunque el titulo traiga solo
    el apellido), o '' si no nombra a ninguna persona. Usa el copete y el articulo para completar."""
    try:
        resp = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=60,
            messages=[{"role": "user", "content": (
                "¿Este titulo nombra a una PERSONA concreta (por nombre o apellido)? Si nombra a varias, "
                "elegi la principal. Responde SOLO con su nombre y apellido completos tal como figuran en "
                "el copete o el articulo (ej: 'Patricia Bullrich'), o con NINGUNA si no nombra a ninguna persona "
                "(instituciones, partidos o 'el Gobierno' NO son personas).\n\n"
                f"Titulo: {titulo}\nCopete: {copete}\nTitulo original del articulo: {art.get('title','')}"
            )}]
        )
        r = resp.content[0].text.strip().strip('".\'')
        if not r or r.upper().startswith("NINGUN") or len(r.split()) < 2 or len(r.split()) > 5:
            return ""
        # el apellido tiene que aparecer en el titulo (si no, no es la persona del titulo)
        if _normalize(r.split()[-1]) not in _normalize(titulo):
            return ""
        return r
    except Exception as e:
        print(f"    Aviso: no se pudo identificar la persona del titulo: {e}")
        # ante la duda, usar la deteccion simple 'Nombre Apellido: ...'
        return _nombre_del_titulo(titulo)


def _imagen_con_apellido(link: str, nombre: str) -> bytes | None:
    """Busca, entre las fotos del articulo original, una cuyo epigrafe / texto alternativo /
    nombre de archivo mencione el apellido de la persona. Devuelve esa foto o None."""
    from urllib.parse import urljoin
    partes = [_normalize(x) for x in nombre.split() if len(x) > 1]
    if len(partes) < 2 or not link:
        return None  # sin nombre y apellido no hay forma segura de confirmar quien es
    apellido = partes[-1]
    nombre_pila = partes[0]
    if len(apellido) < 4:
        return None
    try:
        resp = requests.get(link, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(resp.text, "html.parser")
        cands = []
        for prop in ("og:image", "twitter:image"):
            m = soup.find("meta", {"property": prop}) or soup.find("meta", {"name": prop})
            if m and m.get("content"):
                alt = (soup.find("meta", {"property": prop + ":alt"}) or
                       soup.find("meta", {"name": prop + ":alt"}))
                cands.append((m["content"].strip(), alt.get("content", "") if alt else ""))
        for tag in soup.find_all("img")[:80]:
            src = (tag.get("src") or tag.get("data-src") or "").strip()
            if not src or src.startswith("data:"):
                continue
            # ignorar fotos de notas relacionadas, barras laterales, menus, etc.
            if tag.find_parent(["aside", "nav", "footer", "header"]) is not None:
                continue
            _ancestros = " ".join(" ".join(a.get("class", [])) + " " + (a.get("id") or "")
                                  for a in tag.parents if getattr(a, "get", None))
            if re.search(r"related|relacionad|recomend|sidebar|trending|masleidas|mas-leidas|widget|carousel|newsletter",
                         _ancestros, re.I):
                continue
            texto = (tag.get("alt") or "") + " " + (tag.get("title") or "")
            fig = tag.find_parent("figure")
            if fig is not None and fig.find("figcaption") is not None:
                texto += " " + fig.find("figcaption").get_text(" ", strip=True)
            cands.append((urljoin(link, src), texto))
        vistos = set()
        for url, texto in cands:
            if url in vistos or _es_url_logo(url):
                continue
            vistos.add(url)
            archivo = url.split("?")[0].rsplit("/", 1)[-1]
            _t = _normalize(texto + " " + archivo)
            # nombre de pila Y apellido (evita confundir a Maximo con Cristina Kirchner, etc.)
            if apellido in _t and nombre_pila in _t:
                data = _download_image(url)
                if data:
                    try:
                        from PIL import Image as _PILImage
                        if _is_journalist_studio_image(_PILImage.open(io.BytesIO(data))):
                            print("   Foto del articulo descartada: es una toma de estudio de TV/radio (con conductores)")
                            continue
                    except Exception:
                        pass
                    print(f"   Foto de {nombre}: tomada del articulo (el epigrafe/archivo lo nombra)")
                    return data
    except Exception as e:
        print(f"   Aviso: busqueda de foto por apellido fallo: {e}")
    return None


def _foto_wikipedia(nombre: str) -> bytes | None:
    """Retrato de la persona desde Wikipedia (solo si la pagina es de una figura politica/publica argentina)."""
    try:
        resp = requests.get(
            "https://es.wikipedia.org/w/api.php",
            params={"action": "query", "titles": nombre, "prop": "pageimages|extracts",
                    "piprop": "thumbnail", "pithumbsize": 900, "exintro": 1, "explaintext": 1,
                    "exchars": 500, "redirects": 1, "format": "json"},
            headers={"User-Agent": "datapolitica-bot/1.0 (https://datapolitica.com)"},
            timeout=15,
        )
        pages = resp.json().get("query", {}).get("pages", {})
        claves = ("argentin", "politic", "senador", "diputad", "gobernador", "intendente",
                  "president", "ministr", "dirigente", "legislador", "juez", "jueza", "fiscal", "sindical")
        for pg in pages.values():
            if "missing" in pg:
                continue
            ext = _normalize(pg.get("extract", ""))
            if not any(k in ext for k in claves):
                print(f"   Wikipedia: '{nombre}' no parece una figura politica argentina, se ignora")
                continue
            thumb = pg.get("thumbnail", {}).get("source", "")
            if thumb:
                data = _download_image(thumb)
                if data:
                    print(f"   Foto de {nombre}: retrato de Wikipedia")
                    return data
    except Exception as e:
        print(f"   Aviso: foto de Wikipedia fallo: {e}")
    return None


def _foto_commons(nombre: str) -> bytes | None:
    """Foto de Wikimedia Commons cuyo NOMBRE DE ARCHIVO contiene el nombre completo de la persona."""
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={"action": "query", "generator": "search", "gsrsearch": nombre,
                    "gsrnamespace": 6, "gsrlimit": 15, "prop": "imageinfo",
                    "iiprop": "url|size|mime", "iiurlwidth": 900, "format": "json"},
            headers={"User-Agent": "datapolitica-bot/1.0 (https://datapolitica.com)"},
            timeout=15,
        )
        pages = resp.json().get("query", {}).get("pages", {})
        partes = [_normalize(w) for w in nombre.split() if len(w) > 2]
        for pg in sorted(pages.values(), key=lambda x: x.get("index", 99)):
            info = (pg.get("imageinfo") or [{}])[0]
            titulo = _normalize(pg.get("title", ""))
            if info.get("mime") != "image/jpeg" or info.get("width", 0) < 400:
                continue
            if not all(w in titulo for w in partes):
                continue
            data = _download_image(info.get("thumburl") or info.get("url", ""))
            if data:
                print(f"   Foto de {nombre}: de Wikimedia Commons")
                return data
    except Exception as e:
        print(f"   Aviso: foto de Commons fallo: {e}")
    return None


def titulo_sin_nombre(client, titulo: str, copete: str) -> str:
    """Reescribe el titulo SIN nombre propio al comienzo (usa el cargo o el tema). Si algo falla, devuelve ''."""
    try:
        resp = client.messages.create(
            model=MODELO_REVISION,
            max_tokens=150,
            messages=[{"role": "user", "content": (
                "Reescribi este titulo de una noticia politica argentina para que NO empiece con el nombre de ninguna persona: "
                "empezalo con su cargo, la institucion o el tema. No inventes datos ni agregues nombres. "
                "Debe entenderse con una sola lectura, sin jerga, metaforas, abreviaturas ni fechas sueltas, diciendo claramente quien hizo que. "
                f"Frase COMPLETA de maximo {MAX_TITULO} caracteres, estilo periodistico argentino. "
                "Responde SOLO con el titulo, sin comillas.\n\n"
                f"Titulo: {titulo}\nCopete: {copete}"
            )}]
        )
        nuevo = _limpiar_comillas(resp.content[0].text)
        nuevo = corregir_conjunciones(nuevo)
        if not nuevo or len(nuevo) > MAX_TITULO or len(nuevo.split()) < 4:
            return ""
        if nuevo.split()[-1].lower().rstrip(".,;:") in {"de", "del", "en", "al", "a", "con", "por", "para", "y", "e", "o", "u", "que", "la", "el", "los", "las"}:
            return ""
        return nuevo
    except Exception as e:
        print(f"   Aviso: no se pudo reescribir el titulo sin nombre: {e}")
        return ""


def foto_repetida_en_otra(data: bytes, hashes: set, propia: bytes | None = None) -> bool:
    """v35: True si la foto ya se uso en OTRA nota (igual: misma huella; o casi igual en esta actualizacion).
    La foto propia de la nota (la que ya paso los controles) no cuenta como repetida."""
    import hashlib as _hh
    try:
        h = _hh.md5(data).hexdigest()
        hp = _hh.md5(propia).hexdigest() if propia else None
        if h != hp and h in hashes:
            return True
        f = _firma_foto(data)
        fp = _firma_foto(propia) if propia else None
        for u in _FIRMAS_FOTOS_USADAS:
            if fp is not None and u == fp:
                continue
            if _parecido(f, u) >= UMBRAL_FOTO_PARECIDA:
                return True
    except Exception:
        return False
    return False


def foto_de_persona(art: dict, nombre: str, actual: bytes | None = None, evitar=None) -> bytes | None:
    """Foto que SI muestra a la persona nombrada en el titulo (epigrafe del articulo, Wikipedia o
    Commons). Entre las verificadas prefiere una BIEN ENCUADRADA (cara entera, ni pegada al borde
    ni primer plano exagerado). None = no se encontro ninguna verificada."""
    candidatas = []
    for fuente in (lambda: _imagen_con_apellido(art.get("link", ""), nombre),
                   lambda: _foto_wikipedia(nombre),
                   lambda: _foto_commons(nombre)):
        try:
            data = fuente()
        except Exception:
            data = None
        if data:
            if evitar is not None and evitar(data):
                print(f"   Foto de {nombre} ya usada en otra nota: busco otra (nunca dos notas con la misma foto)")
                continue
            if foto_con_marca(data):
                continue
            if encuadre_ok(data):
                return data
            print("   Foto verificada pero mal encuadrada (primer plano o cara cortada): busco otra")
            candidatas.append(data)
    # v24: nunca una foto mal encuadrada (antes se usaba la primera aunque estuviera mal)
    return None


def fetch_article_image(art: dict) -> bytes | None:
    # Primero: scraping completo del artículo (og:image > twitter:image > img tag)
    link = art.get("link", "")
    if link:
        data = _scrape_best_image(link, art)
        if data:
            return data
        if es_noticia_vieja(art):
            return None

    # Fallback: imagen del RSS
    img_url = art.get("img_url", "")
    if img_url and not _es_url_logo(img_url):
        data = _download_image(img_url)
        if data:
            print(f"   Imagen obtenida del RSS (fallback)")
            return data

    print("   Sin imagen disponible para esta nota")
    return None


def _image_extension(data: bytes) -> str:
    if data[:4] == b'\x89PNG':
        return "png"
    if data[:3] in (b'GIF', b'gif'):
        return "gif"
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return "webp"
    return "jpg"


# Fotos ya elegidas en esta corrida (firma de colores) para no repetir fotos casi iguales
# aunque sean archivos distintos (ej.: dos fotos del recinto de Diputados desde otro angulo)
_FIRMAS_FOTOS_USADAS: list = []
UMBRAL_FOTO_PARECIDA = 0.82  # probado: recinto vs recinto 0.86; fotos distintas <= 0.75


def _firma_foto(data: bytes):
    try:
        from PIL import Image as _I
        import collections
        im = _I.open(io.BytesIO(data)).convert("RGB").resize((32, 32))
        bins = collections.Counter((r // 64, g // 64, b // 64) for r, g, b in im.getdata())
        tot = sum(bins.values())
        return {k: v / tot for k, v in bins.items()}
    except Exception:
        return None


def _parecido(f1, f2) -> float:
    if not f1 or not f2:
        return 0.0
    return sum(min(f1.get(k, 0), f2.get(k, 0)) for k in set(f1) | set(f2))


def foto_muy_parecida(data: bytes) -> bool:
    f = _firma_foto(data)
    return any(_parecido(f, u) >= UMBRAL_FOTO_PARECIDA for u in _FIRMAS_FOTOS_USADAS)


def registrar_foto_usada(data: bytes):
    f = _firma_foto(data)
    if f:
        _FIRMAS_FOTOS_USADAS.append(f)


# v28: noticias ya rechazadas por la foto (repetida, con marca, mal encuadrada, sin foto) o por vieja.
# Se recuerdan durante la corrida para no volver a bajarlas y revisarlas en cada intento
# (antes eso se comia muchos minutos y la corrida se cortaba).
_RECHAZADAS: set = set()


def _clave_art(art: dict) -> str:
    return art.get("link") or art.get("title", "")


def find_article_with_photo(articles: list[dict],
                            exclude_similar_to: list[dict] | None = None,
                            used_indices: set | None = None,
                            require_argentina_politics: bool = True,
                            used_img_hashes: set | None = None,
                            limite_min: float | None = None) -> tuple[dict | None, bytes | None, int]:
    """
    Busca el primer articulo que:
    - No este en used_indices
    - No sea descartado por DISCARD_KEYWORDS
    - Tenga keyword de politica argentina en el titulo (si require_argentina_politics)
    - No sea similar a articulos ya seleccionados
    - Tenga foto disponible y NO repetida (hash de imagen)
    """
    import hashlib
    if used_indices is None:
        used_indices = set()
    if exclude_similar_to is None:
        exclude_similar_to = []
    if used_img_hashes is None:
        used_img_hashes = set()

    for i, art in enumerate(articles):
        if limite_min is not None and _minutos() > limite_min:
            print(f"   Tiempo limite ({limite_min} min) buscando noticia con foto: se corta la busqueda.")
            return None, None, -1
        if _minutos() > LIMITE_CINTA_MIN + 2:
            print("   Tiempo limite: se deja de buscar noticias para no cortar la corrida.")
            return None, None, -1
        if i in used_indices:
            continue
        if _clave_art(art) in _RECHAZADAS:
            continue
        if es_noticia_vieja(art):
            _RECHAZADAS.add(_clave_art(art))
            continue
        if should_discard(art):
            continue
        if require_argentina_politics and not is_argentina_politics_title(art):
            continue
        if any(articles_are_similar(prev, art) for prev in exclude_similar_to):
            continue
        img = fetch_article_image(art)
        if art.get("_reserva"):
            art["_fecha_revisada"] = True
        if es_noticia_vieja(art):
            _e = edad_horas(art)
            if art.get("_reserva"):
                print(f"   Tema ya publicado y la noticia no es de las ultimas {MAX_EDAD_RESERVA_HORAS} h "
                      f"({'fecha desconocida' if _e is None else f'{_e:.0f} h'}), descartada: {art['title'][:60]}")
            else:
                print(f"   Noticia vieja ({_e:.0f} h segun el diario), descartada: {art['title'][:60]}")
            _RECHAZADAS.add(_clave_art(art))
            continue
        if img is not None:
            img_hash = hashlib.md5(img).hexdigest()
            if img_hash in used_img_hashes:
                print(f"   Foto repetida, descartado: {art['title'][:60]}")
                _RECHAZADAS.add(_clave_art(art))
                continue
            if foto_muy_parecida(img):
                print(f"   Foto casi igual a otra de esta actualizacion, descartado: {art['title'][:60]}")
                _RECHAZADAS.add(_clave_art(art))
                continue
            if foto_con_marca(img):
                print(f"   Foto con marca de un medio, descartado: {art['title'][:60]}")
                _RECHAZADAS.add(_clave_art(art))
                continue
            if not encuadre_ok(img):
                print(f"   Foto mal encuadrada (primer plano o cabeza cortada), descartado: {art['title'][:60]}")
                _RECHAZADAS.add(_clave_art(art))
                continue
            used_img_hashes.add(img_hash)
            registrar_foto_usada(img)
            print(f"   Articulo seleccionado [{i}]: {art['title'][:70]}")
            return art, img, i
        else:
            print(f"   Sin foto, descartado: {art['title'][:60]}")
            _RECHAZADAS.add(_clave_art(art))
    return None, None, -1


# ── Claude ─────────────────────────────────────────────────────────────────────
def corregir_conjunciones(texto: str) -> str:
    """
    Corrige conjunciones segun ortografia espanola:
    - 'o' -> 'u' antes de palabras que empiezan con 'o' u 'ho'
    - 'y' -> 'e' antes de palabras que empiezan con 'i' u 'hi'
    """
    texto = re.sub(r'\bo\b(?=\s+[oO])', 'u', texto)
    texto = re.sub(r'\bO\b(?=\s+[oO])', 'U', texto)
    texto = re.sub(r'\bo\b(?=\s+[hH][oO])', 'u', texto)
    texto = re.sub(r'\bO\b(?=\s+[hH][oO])', 'U', texto)
    texto = re.sub(r'\by\b(?=\s+[iI])', 'e', texto)
    texto = re.sub(r'\bY\b(?=\s+[iI])', 'E', texto)
    texto = re.sub(r'\by\b(?=\s+[hH][iI])', 'e', texto)
    texto = re.sub(r'\bY\b(?=\s+[hH][iI])', 'E', texto)
    # Al reves: 'e' solo corresponde antes de 'i' / 'hi' (no antes de 'hie' ni 'hia').
    # Si el modelo escribio 'e' antes de cualquier otra palabra (ej: 'Kirchner e Kicillof'), vuelve a 'y'.
    def _e_a_y(m):
        sig = m.group(2)
        n = _normalize(sig)
        if n.startswith("i") or (n.startswith("hi") and not n.startswith(("hie", "hia"))):
            return m.group(0)
        return m.group(1) + "y " + sig
    texto = re.sub(r'(\s)e\s+([A-Za-zÁÉÍÓÚáéíóúÑñ]\w*)', _e_a_y, texto)
    return texto


# v32: NOTAS MAS COMPLETAS Y FIELES. El cuerpo se arma con el texto real de la nota original
# y con lo que publicaron otros diarios sobre el mismo tema (no con "analisis" de conocimiento propio).
def texto_nota_original(art: dict, maximo: int = 5000) -> str:
    try:
        r = requests.get(art.get("link") or "", headers=HEADERS, timeout=15)
        r.raise_for_status()
        parrafos = []
        for p in re.findall(r"<p[^>]*>(.*?)</p>", r.text, re.S):
            t = re.sub(r"<[^>]+>", " ", p)
            t = re.sub(r"\s+", " ", t.replace("&nbsp;", " ")).strip()
            if len(t) > 60 and "JavaScript" not in t and "cookies" not in t.lower():
                parrafos.append(t)
        import html as _html
        return _html.unescape("\n".join(parrafos))[:maximo]
    except Exception as e:
        print(f"   Aviso: no se pudo leer la nota original ({str(e)[:60]})")
        return ""


def otros_diarios(art: dict, maximo: int = 5) -> str:
    """Titulos y resumenes de OTROS diarios sobre el mismo tema (del pool ya leido, sin costo)."""
    try:
        claves = _palabras_clave(art.get("title", "") + " " + (art.get("summary") or "")[:200])
        propio = _dominio(art)
        elegidos, vistos = [], set()
        for a in POOL_COMPLETO:
            d = _dominio(a)
            if not d or d == propio or d in vistos:
                continue
            comun = claves & _palabras_clave(a.get("title", "") + " " + (a.get("summary") or "")[:200])
            if len(comun) >= 3:
                vistos.add(d)
                elegidos.append(f"- {d}: {a.get('title', '')}. {(a.get('summary') or '')[:500]}")
            if len(elegidos) >= maximo:
                break
        return "\n".join(elegidos)
    except Exception:
        return ""


# v33: CONTROLES FIJOS (sin IA) antes de publicar.
# 1) NUMEROS: todo numero de la nota (cifras, porcentajes, anos, fechas) tiene que estar en las fuentes.
# 2) COPIA: la nota no puede repetir frases de 8 o mas palabras seguidas de la nota original (evita plagio).
def _numeros(texto: str) -> set:
    t = (texto or "").replace("\u00a0", " ")
    nums = set()
    for m in re.findall(r"\d[\d.,]*", t):
        n = m.strip(".,")
        n = re.sub(r"(?<=\d)\.(?=\d{3}\b)", "", n)
        n = n.replace(",", ".")
        if n:
            nums.add(n.rstrip("0").rstrip(".") if "." in n else n)
    return nums


def _palabras(texto: str) -> list:
    return re.findall(r"\w+", _normalize(texto or ""))


def _sin_citas(texto: str) -> str:
    """Saca las declaraciones entre comillas: citar textual a alguien (con atribucion) no es plagio."""
    return re.sub(r'["\u201c\u00ab][^"\u201d\u00bb]{0,400}["\u201d\u00bb]', " ", texto or "")


def frase_copiada(nota: str, fuente: str, largo: int = 12) -> str:
    nota = _sin_citas(nota)
    fp = _palabras(fuente)
    if len(fp) < largo:
        return ""
    tejas = {" ".join(fp[i:i + largo]) for i in range(len(fp) - largo + 1)}
    npal = _palabras(nota)
    for i in range(len(npal) - largo + 1):
        frag = " ".join(npal[i:i + largo])
        if frag in tejas:
            return frag
    return ""


def frases_copiadas(nota: str, fuente: str, largo: int = 12) -> list:
    """Todas las frases copiadas (para pedir una sola reescritura que las corrija todas)."""
    nota = _sin_citas(nota)
    fp = _palabras(fuente)
    if len(fp) < largo:
        return []
    tejas = {" ".join(fp[i:i + largo]) for i in range(len(fp) - largo + 1)}
    npal = _palabras(nota)
    res, i = [], 0
    while i <= len(npal) - largo:
        frag = " ".join(npal[i:i + largo])
        if frag in tejas:
            j = i + largo
            while j < len(npal) and " ".join(npal[j - largo + 1:j + 1]) in tejas:
                j += 1
            res.append(" ".join(npal[i:j]))
            i = j
        else:
            i += 1
    return res


def control_datos_y_copia(titulo: str, copete: str, cuerpo: str, art: dict) -> str:
    """Devuelve "" si se puede publicar, o el motivo por el que NO se publica."""
    fuentes = (art.get("title") or "") + " " + (art.get("summary") or "") + " " + (art.get("_fuentes_texto") or "")
    en_fuentes = _numeros(fuentes)
    for n in sorted(_numeros(f"{titulo} {copete} {cuerpo}")):
        if n not in en_fuentes:
            return f"tiene el numero {n} que no esta en ninguna fuente"
    original = (art.get("summary") or "") + " " + (art.get("_fuentes_texto") or "")
    copia = frase_copiada(f"{titulo} {copete} {cuerpo}", original)
    if copia:
        return f"copia una frase de la nota original ('{copia}')"
    return ""


def rewrite(client: anthropic.Anthropic, art: dict, tipo: str) -> dict:
    if tipo == "cinta":
        prompt = f"""Sos editor de DATAPOLITICA, sitio argentino de analisis politico. \
Reescribi esta noticia como item de CINTA TESTIGO (ticker de noticias corto).

Articulo:
Titulo: {art['title']}
Resumen: {art['summary'][:400]}

Responde SOLO con JSON valido, sin markdown:
{{"titulo": "...", "copete": "...", "cuerpo": "..."}}

REGLAS:
- titulo: entre 45 y {MAX_TITULO - 8} caracteres (NUNCA mas de {MAX_TITULO}; conta los caracteres antes de responder). Frase COMPLETA. Estilo telegrafico.
- CLARIDAD DEL TITULO: el titulo se debe entender con UNA sola lectura, por un lector comun que no sigue la politica a diario y sin tener que buscar nada. Prohibido: jerga interna, metaforas, abreviaturas, fechas sueltas ("el 17", "el 3"), palabras como 'relato', 'proscripcion', 'ola', 'arena', 'tablero', 'juego' usadas en sentido figurado, y titulos que dejan la accion sin decir. Debe responder QUE hizo QUIEN, con verbo claro y datos concretos (nombres, cifras, lugar). Si una fecha es clave, escribila completa ("17 de Octubre"). Malo: 'Cristina Kirchner: el PJ activa el relato de la proscripcion en el 17'. Bien: 'El PJ dice que Cristina Kirchner esta proscripta en el acto del 17 de Octubre'.
- copete: max 90 caracteres. El dato clave en una frase.
- cuerpo: max 200 caracteres. Una sola oracion de contexto.
- No uses verbos de cita. Narra el hecho.
- NUNCA INVENTES DATOS: cada nombre, cargo, cifra, porcentaje, fecha y ano tiene que estar en el ARTICULO, la NOTA ORIGINAL u OTROS DIARIOS. Si no esta, no lo escribas. Un control automatico descarta la nota si aparece un numero que no esta en las fuentes.
- SIN PLAGIO: redacta con tus propias palabras. No copies frases de la nota original ni de otros diarios (un control automatico descarta la nota si repite 12 palabras seguidas de la fuente).
- FIDELIDAD: no agregues nombres propios, cargos, cifras ni datos que no esten en el articulo (si dice 'el Papa', no escribas el nombre del Papa; no cambies 'gobernadores' por 'intendentes').
- Tono: directo, politico, argentino.
- ORTOGRAFIA: Usa 'u' en lugar de 'o' ante palabras que empiecen con 'o' u 'ho'. Usa 'e' en lugar de 'y' ante palabras que empiecen con 'i' u 'hi'."""

    else:
        _orig = texto_nota_original(art)
        _otros = otros_diarios(art)
        _bloque_fuentes = ""
        if _orig:
            _bloque_fuentes += f"\nNOTA ORIGINAL (texto):\n{_orig}\n"
        if _otros:
            _bloque_fuentes += f"\nOTROS DIARIOS sobre el mismo tema:\n{_otros}\n"
        art["_fuentes_texto"] = _bloque_fuentes
        print(f"   Fuentes para el cuerpo: nota original {len(_orig)} chars, otros diarios {_otros.count(chr(10)) + 1 if _otros else 0}")
        prompt = f"""Sos editor jefe de DATAPOLITICA, sitio argentino de analisis politico.

Reescribi esta noticia con perspectiva analitica propia, angulo DIFERENTE al original.

Articulo:
Titulo: {art['title']}
Resumen: {art['summary'][:600]}
{_bloque_fuentes}
Responde SOLO con JSON valido, sin markdown:
{{"titulo": "...", "copete": "...", "cuerpo": "..."}}

REGLAS ESTRICTAS:
- titulo: entre 45 y {MAX_TITULO - 8} caracteres (NUNCA mas de {MAX_TITULO}; conta los caracteres antes de responder). Frase completa, angulo propio, sin copiar el original.
- CLARIDAD DEL TITULO: el titulo se debe entender con UNA sola lectura, por un lector comun que no sigue la politica a diario y sin tener que buscar nada. Prohibido: jerga interna, metaforas, abreviaturas, fechas sueltas ("el 17", "el 3"), palabras como 'relato', 'proscripcion', 'ola', 'arena', 'tablero', 'juego' usadas en sentido figurado, y titulos que dejan la accion sin decir. Debe responder QUE hizo QUIEN, con verbo claro y datos concretos (nombres, cifras, lugar). Si una fecha es clave, escribila completa ("17 de Octubre"). Malo: 'Cristina Kirchner: el PJ activa el relato de la proscripcion en el 17'. Bien: 'El PJ dice que Cristina Kirchner esta proscripta en el acto del 17 de Octubre'.
- NOMBRE PROPIO EN EL TITULO: si la noticia tiene un protagonista politico identificable (una persona), el titulo DEBE empezar con su NOMBRE Y APELLIDO COMPLETOS (por ejemplo 'Miguel Siciliano: ...' o 'Axel Kicillof: ...'), seguidos de dos puntos o de un verbo. Usa SOLO nombres que figuren en el articulo; nunca inventes nombres ni cargos. Si el articulo solo trae el apellido y no estas seguro del nombre, usa el apellido solo. Si no hay una persona protagonista clara, no fuerces ningun nombre.
- FECHAS Y ANOS: hoy es {datetime.now().strftime('%d/%m/%Y')} (ano {datetime.now().year}). NUNCA cambies ni inventes anos, fechas ni cifras del articulo: si el articulo habla de 2027, el titulo dice 2027. Si no estas seguro de un ano, no lo menciones.
- copete: max {MAX_COPETE} caracteres. Lead periodistico que amplia el titulo.
- cuerpo: entre {MIN_CUERPO} y {MAX_CUERPO} caracteres, en 6 a 9 parrafos separados por \\n, con piramide invertida: el PRIMER PARRAFO dice que paso, quienes son los protagonistas y por que importa; los siguientes suman los DATOS concretos de la NOTA ORIGINAL y de OTROS DIARIOS (cifras, declaraciones resumidas sin verbos de cita, posiciones de cada actor, proximos pasos). IMPORTANTE: el cuerpo se arma SOLO con informacion que este en el articulo, en la NOTA ORIGINAL o en OTROS DIARIOS. NO agregues antecedentes, fechas, cifras ni hechos de tu propio conocimiento. Si un dato aparece en un solo diario y contradice a otro, usa el de la nota original. Si no hay datos suficientes, es preferible un cuerpo de {MIN_CUERPO} caracteres antes que rellenar.
- No uses verbos de cita. Narra los hechos directamente.
- NUNCA INVENTES DATOS: cada nombre, cargo, cifra, porcentaje, fecha y ano tiene que estar en el ARTICULO, la NOTA ORIGINAL u OTROS DIARIOS. Si no esta, no lo escribas. Un control automatico descarta la nota si aparece un numero que no esta en las fuentes.
- SIN PLAGIO: redacta con tus propias palabras. No copies frases de la nota original ni de otros diarios (un control automatico descarta la nota si repite 12 palabras seguidas de la fuente).
- FIDELIDAD: no agregues nombres propios, cargos, cifras ni datos que no esten en el articulo (si dice 'el Papa', no escribas el nombre del Papa; no cambies 'gobernadores' por 'intendentes').
- Tono: analitico, critico, con voz editorial propia.
- ORTOGRAFIA: Usa 'u' en lugar de 'o' ante palabras que empiecen con 'o' u 'ho'. Usa 'e' en lugar de 'y' ante palabras que empiecen con 'i' u 'hi'."""

    resp = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=5000,
        messages=[{"role": "user", "content": prompt}]
    )

    raw = resp.content[0].text.strip()

    if "```" in raw:
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group())
            except json.JSONDecodeError:
                # Tercer intento: pedir a Claude que corrija el JSON malformado
                fix_resp = client.messages.create(
                    model=CLAUDE_MODEL,
                    max_tokens=5500,
                    messages=[{"role": "user", "content":
                        f"El siguiente texto deberia ser JSON valido con campos titulo, copete y cuerpo. "
                        f"Corregilo y devolvelo SOLO como JSON valido sin markdown. "
                        f"Escapa correctamente todas las comillas dobles dentro de los strings:\n\n{m.group()[:9000]}"
                    }]
                )
                fix_raw = fix_resp.content[0].text.strip()
                if "```" in fix_raw:
                    parts2 = fix_raw.split("```")
                    fix_raw = parts2[1] if len(parts2) > 1 else fix_raw
                    if fix_raw.startswith("json"):
                        fix_raw = fix_raw[4:].strip()
                data = json.loads(fix_raw)
        else:
            raise

    # Nunca cortar el titulo a la fuerza (eso dejaba titulos truncos como "... y evalua").
    # Si algo se pasa del limite se pide reescribirlo; el control final de calidad hace el resto.
    if len(data.get("titulo", "")) > MAX_TITULO or len(data.get("copete", "")) > MAX_COPETE:
        try:
            data = enforce_lengths(client, data)
        except Exception as e:
            print(f"   Aviso: no se pudo acortar con Claude: {e}")
    if len(data.get("copete", "")) > MAX_COPETE:
        cop = data["copete"][:MAX_COPETE]
        corte = max(cop.rfind(". "), cop.rfind("; "))
        data["copete"] = cop[:corte + 1] if corte > 40 else cop.rsplit(" ", 1)[0]

    # Reintentar si el cuerpo es demasiado corto
    if tipo != "cinta":
        _min_posible = max(900, min(MIN_CUERPO, len(art.get("_fuentes_texto") or "") // 2))
        for _intento_cuerpo in range(2):
            if len(data.get("cuerpo", "")) >= _min_posible:
                break
            print(f"   Cuerpo demasiado corto ({len(data.get('cuerpo',''))} chars < {MIN_CUERPO}), reintentando...")
            expand_resp = client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=5000,
                messages=[{"role": "user", "content": (
                    f"El siguiente cuerpo de nota periodistica es muy corto ({len(data.get('cuerpo',''))} caracteres). "
                    f"Expandilo a entre {MIN_CUERPO} y {MAX_CUERPO} caracteres usando SOLO datos de las fuentes de abajo "
                    f"(no agregues hechos, fechas ni cifras de tu propio conocimiento). "
                    f"Responde SOLO con el texto del cuerpo (sin JSON, sin comillas, sin titulo):\n\n{data.get('cuerpo','')}\n\n"
                    f"FUENTES:\nTitulo: {art.get('title','')}\nResumen: {(art.get('summary') or '')[:600]}\n{art.get('_fuentes_texto','')}"
                )}]
            )
            cuerpo_expandido = expand_resp.content[0].text.strip()
            if len(cuerpo_expandido) >= _min_posible:
                data["cuerpo"] = cuerpo_expandido

    STOP_WORDS = {"de", "del", "en", "al", "a", "con", "por", "para", "sin",
                  "sobre", "bajo", "entre", "desde", "hasta", "ante", "tras",
                  "el", "la", "los", "las", "un", "una", "unos", "unas",
                  "y", "e", "o", "u", "que", "ni", "pero", "sino", "como",
                  "si", "su", "sus", "mi", "tu", "lo", "se", "es", "fue"}
    for _intento in range(3):
        tit = data.get("titulo", "").strip().rstrip(".,;:")
        ultima = tit.split()[-1].lower().rstrip(".,;:") if tit else ""
        if ultima not in STOP_WORDS:
            break
        fix_resp = client.messages.create(
            model=MODELO_REVISION,
            max_tokens=200,
            messages=[{"role": "user", "content": (
                f"El titulo '{tit}' esta cortado (termina en '{ultima}'). "
                f"Reescribilo como frase COMPLETA de max {MAX_TITULO} caracteres, "
                f"estilo telegrafico argentino. Solo el titulo, sin comillas."
            )}]
        )
        data["titulo"] = _limpiar_comillas(fix_resp.content[0].text)

    data["titulo"] = corregir_conjunciones(data["titulo"])
    data["copete"] = corregir_conjunciones(data["copete"])
    data["cuerpo"] = corregir_conjunciones(data["cuerpo"])
    return data


_PALABRAS_FINALES_INVALIDAS = {"de", "del", "en", "al", "a", "con", "por", "para", "sin",
    "sobre", "bajo", "entre", "desde", "hasta", "ante", "tras", "el", "la", "los", "las",
    "un", "una", "unos", "unas", "y", "e", "o", "u", "que", "ni", "pero", "sino", "como",
    "si", "su", "sus", "lo", "se", "es", "fue", "evalua", "evalúa", "busca", "analiza",
    "prepara", "define", "decide", "planea", "estudia", "pide", "quiere", "intenta"}


def _titulo_pasa_reglas_basicas(t: str) -> str:
    """Devuelve '' si el titulo pasa los controles automaticos; si no, el motivo."""
    t = (t or "").strip()
    if not t:
        return "vacio"
    if len(t) > MAX_TITULO:
        return f"largo ({len(t)} > {MAX_TITULO})"
    if len(t.split()) < 4:
        return "muy corto"
    if t.endswith(("...", "…", ",", ":", ";", "-")):
        return "termina cortado"
    if t.count('"') % 2 == 1 or t.count("\u201c") != t.count("\u201d"):
        return "comillas sin cerrar"
    ultima = t.split()[-1].lower().strip(".,;:!?\"'")
    if ultima in _PALABRAS_FINALES_INVALIDAS:
        return f"termina en '{ultima}' (queda incompleto)"
    if re.search(r"\bel \d{1,2}(?=$|[ ,.;:])(?! de\b)(?! por\b)", t):
        return "fecha suelta"
    return ""


def verificar_fidelidad(client, titulo: str, copete: str, art: dict):
    """v24: compara titulo y copete con la NOTICIA ORIGINAL (titulo y resumen de la fuente).
    Si algun dato no esta en la fuente o la contradice (ej.: 'intendentes' donde la fuente dice
    'gobernadores', o 'Milei invito al papa' cuando la fuente no lo dice), los corrige.
    Devuelve (titulo, copete). Si la revision falla, los devuelve como estaban."""
    fuente = f"Titulo: {art.get('title', '')}\nResumen: {(art.get('summary') or '')[:600]}"
    pedido = (
        "Sos el chequeador de datos de DATAPOLITICA. Compara el TITULO y el COPETE que vamos a publicar "
        "con la NOTICIA ORIGINAL. Son FIELES solo si cada dato (quien, que hizo, a quien, cuantos, donde, cuando) "
        "esta en la noticia original y no la contradice. Errores tipicos: cambiar un grupo por otro "
        "('intendentes' en vez de 'gobernadores'), atribuir una accion a quien no la hizo, agregar un nombre "
        "o un dato que la fuente no dice (ej.: escribir 'Papa Francisco' si la fuente solo dice 'el Papa'), o exagerar.\n"
        "Si hay un error, reescribi el titulo y/o el copete usando SOLO lo que dice la noticia original, "
        "manteniendo el largo parecido, en español correcto y con tildes.\n"
        "Responde SOLO con un objeto JSON en una sola linea, sin markdown ni texto extra, y con 'problema' de "
        "menos de 25 palabras: "
        '{"ok": true|false, "problema": "...", "titulo": "...", "copete": "..."}\n\n'
        f"NOTICIA ORIGINAL:\n{fuente}\n\nTITULO A PUBLICAR: {titulo}\nCOPETE A PUBLICAR: {copete}"
    )
    res = None
    for intento in range(3):
        try:
            resp = client.messages.create(
                model=MODELO_REVISION,
                max_tokens=900,
                messages=[{"role": "user", "content": pedido}]
            )
            raw = resp.content[0].text.strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
            m = re.search(r"\{.*\}", raw, re.S)
            res = json.loads(m.group() if m else raw)
            break
        except Exception as e:
            print(f"    Aviso: chequeo de datos sin respuesta valida (intento {intento + 1}/3): {str(e)[:80]}")
    if res is None:
        return titulo, copete
    if res.get("ok"):
        return titulo, copete
    t2 = corregir_conjunciones(_limpiar_comillas(res.get("titulo") or titulo))
    c2 = str(res.get("copete") or copete).strip()
    print(f"    Chequeo de datos: {str(res.get('problema', ''))[:120]}")
    print(f"      -> Titulo: {t2}")
    if c2 != copete:
        print(f"      -> Copete: {c2[:100]}")
    return t2, c2


# v28: CANDADO DE TEMAS SENSIBLES (sin IA, no se puede "convencer").
# Si una nota habla de una muerte, un nacimiento o una tragedia:
#   1) la noticia original tiene que usar esas mismas palabras, y
#   2) tiene que haber salido en al menos otros 2 diarios distintos, con la misma persona/lugar.
# Si no se cumplen las dos cosas, la nota NO se publica.
POOL_COMPLETO = []
_PALABRAS_SENSIBLES = (
    # muertes
    "muri", "muere", "mueren", "muert", "fallec", "deceso", "funeral", "funebre", "velorio", "velatorio",
    "sepelio", "exequia", "entierro", "sepult", "cremac", "cremad", "asesina", "restos mortales", "luto",
    "duelo nacional", "condolencia", "q.e.p.d", "descanse en paz", "perdio la vida", "sin vida",
    # nacimientos
    "nacio", "nacimiento", "dio a luz", "embarazada", "fue padre", "fue madre",
    # tragedias
    "tragedia", "tragico", "accidente", "explosion", "incendio", "derrumbe", "atentado",
    "tiroteo", "masacre", "victimas fatales", "heridos", "desaparecid", "secuestr", "naufrag", "inundacion",
    "terremoto", "sismo", "catastrofe",
)
_NO_NOMBRES = {"el", "la", "los", "las", "un", "una", "en", "de", "del", "por", "para", "con", "tras", "que",
               "gobierno", "presidente", "argentina", "argentino", "nacional", "provincia", "ciudad", "hoy"}


# Palabras que tienen que aparecer ENTERAS (ej.: "nacio" no debe confundirse con "nacional")
_EXACTAS = {"nacio", "luto", "muere", "mueren", "deceso", "sismo", "nacimiento"}


def _tiene(texto_norm: str, palabra: str) -> bool:
    p = _normalize(palabra).strip()
    patron = r"\b" + re.escape(p) + (r"\b" if p in _EXACTAS else "")
    return re.search(patron, texto_norm) is not None


def _nombres_clave(texto: str) -> list:
    """Palabras con mayuscula (personas, lugares, instituciones) de un titulo/copete."""
    res = []
    for w in re.findall(r"[A-ZÁÉÍÓÚÑ][\wáéíóúñü]{3,}", texto or ""):
        n = _normalize(w)
        if n not in _NO_NOMBRES and n not in res:
            res.append(n)
    return res


def _dominio(a: dict) -> str:
    u = a.get("_fuente") or a.get("link") or ""
    m = re.search(r"https?://(?:www\.)?([^/]+)", u)
    return m.group(1) if m else u


def candado_sensible(titulo: str, copete: str, cuerpo: str, art: dict) -> str:
    """Devuelve "" si se puede publicar, o el motivo por el que NO se publica."""
    fuente = _normalize((art.get("title") or "") + " " + (art.get("summary") or "") + " " + (art.get("_fuentes_texto") or ""))
    nota = _normalize(f"{titulo} {copete} {cuerpo}")
    hallados = [p for p in _PALABRAS_SENSIBLES if _tiene(nota, p)]
    if not hallados:
        return ""
    for p in hallados:
        if not _tiene(fuente, p):
            return f"dice '{p.strip()}' y la noticia original no"
    nombres = _nombres_clave(titulo) or _nombres_clave(copete)
    if not nombres:
        return f"tema sensible ('{hallados[0].strip()}') sin persona o lugar claro para chequear"
    propio = _dominio(art)
    confirman = set()
    for a in POOL_COMPLETO:
        d = _dominio(a)
        if not d or d == propio or d in confirman:
            continue
        txt = _normalize((a.get("title") or "") + " " + (a.get("summary") or ""))
        if any(_tiene(txt, p) for p in hallados) and any(_tiene(txt, n) for n in nombres):
            confirman.add(d)
    if len(confirman) < 2:
        return (f"tema sensible ('{hallados[0].strip()}') que no salio en otros 2 diarios "
                f"(confirmaron: {', '.join(sorted(confirman)) or 'ninguno'})")
    print(f"    Tema sensible confirmado por: {', '.join(sorted(confirman))}")
    return ""


def titulo_fiel_final(client, titulo: str, copete: str, art: dict) -> bool:
    """v25: ultimo control, DESPUES del corrector de titulos. Si el titulo final dice algo distinto de la
    noticia original (ej.: 'viaje al Vaticano' cuando la fuente habla de la visita del Papa a la Argentina),
    devuelve False y la nota NO se publica (no se intenta corregir otra vez)."""
    t2, _c2 = verificar_fidelidad(client, titulo, copete, art)
    if t2.strip() != titulo.strip():
        print("    Chequeo final: el titulo corregido no coincide con la noticia original. NO se publica.")
        return False
    return True


def control_calidad_titulo(client, titulo: str, copete: str, fuente: str = "") -> str | None:
    """Ultimo filtro antes de publicar. Devuelve un titulo correcto, o None si no se logra
    (en ese caso la nota NO se publica: es preferible una nota menos que un titulo malo)."""
    t = _limpiar_comillas(titulo)
    for ronda in range(1, 5):
        motivo = _titulo_pasa_reglas_basicas(t)
        try:
            resp = client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=300,
                messages=[{"role": "user", "content": (
                    "Sos el corrector final de titulos de DATAPOLITICA (sitio de politica argentina). "
                    "Revisa este titulo con criterio estricto. Es CORRECTO solo si cumple TODO:\n"
                    "1) Es una frase completa y cerrada: no queda nada en suspenso ni cortado "
                    "(MAL: 'El Gobierno negocia sin los votos para eliminar las PASO y evalua').\n"
                    "2) Un lector comun lo entiende con UNA sola lectura, sin explicacion: dice quien hizo que, "
                    "sin jerga, metaforas, abreviaturas ni fechas sueltas como 'el 17'.\n"
                    "3) Ortografia perfecta en español, con todas las tildes (MAL: 'reunio'; BIEN: 'reunió').\n"
                    f"4) Tiene como maximo {MAX_TITULO} caracteres (apunta a {MAX_TITULO - 8} o menos; conta bien los caracteres).\n"
                    "5) No inventa datos: todo lo que dice esta en el copete"
                    + (" y coincide con la NOTICIA ORIGINAL (si el copete y la noticia original no coinciden, manda la noticia original)" if fuente else "")
                    + ".\n"
                    + (f"Control automatico detecto: {motivo}.\n" if motivo else "")
                    + "IMPORTANTE: NO uses tu propio conocimiento para juzgar o 'corregir' los hechos: la noticia puede ser "
                    "muy reciente y tratar hechos que no conoces (por ejemplo, una visita del Papa a la Argentina). "
                    "La NOTICIA ORIGINAL manda. Al corregir, solo mejora la forma (claridad, largo, ortografia) "
                    "sin cambiar el sentido ni agregar lugares, personas o datos.\n"
                    "Si NO cumple, escribi un titulo corregido que SI cumpla todo, usando solo la informacion dada.\n"
                    "Responde SOLO con JSON valido, sin markdown: "
                    '{"ok": true|false, "problema": "...", "titulo": "titulo final"}\n\n'
                    f"Titulo: {t}\nCopete: {copete}"
                    + (f"\nNOTICIA ORIGINAL: {fuente}" if fuente else "")
                )}]
            )
            raw = resp.content[0].text.strip()
            m = re.search(r"\{.*\}", raw, re.S)
            res = json.loads(m.group() if m else raw)
        except Exception as e:
            print(f"    Aviso: control de titulo no disponible ({e}).")
            return t if not motivo else None
        nuevo = corregir_conjunciones(_limpiar_comillas(res.get("titulo", "")))
        if res.get("ok") and not motivo:
            return t
        if not nuevo:
            return None
        print(f"    Control de titulo (ronda {ronda}): {res.get('problema', motivo)} -> {nuevo}")
        t = nuevo
        # el titulo corregido se vuelve a revisar en la ronda siguiente
    # v30: tras 4 rondas, si el ultimo titulo corregido pasa los controles automaticos se usa
    # (quien llama vuelve a chequear que sea fiel a la noticia original antes de publicar).
    return t if not _titulo_pasa_reglas_basicas(t) else None


def rewrite_con_reintento(client, art: dict, tipo: str) -> dict:
    """Si la respuesta de Claude llega incompleta o mal armada, se pide de nuevo (hasta 2 veces mas)."""
    ultimo = None
    for intento in range(3):
        try:
            return rewrite(client, art, tipo)
        except Exception as e:
            ultimo = e
            print(f"    Respuesta de Claude invalida (intento {intento + 1}/3): {str(e)[:80]}")
    raise ultimo


def enforce_lengths(client: anthropic.Anthropic, data: dict) -> dict:
    """Acorta titulo y copete reescribiendolos (nunca cortando). El cuerpo no se toca."""
    prompt = f"""Reescribi estos textos para que entren en el limite, como frases COMPLETAS y claras, sin perder el dato principal.
Responde SOLO con JSON valido, sin markdown: {{"titulo": "...", "copete": "..."}}

titulo actual ({len(data['titulo'])} caracteres; limite {MAX_TITULO - 5}): {data['titulo']}
copete actual ({len(data['copete'])} caracteres; limite {MAX_COPETE}): {data['copete']}"""
    resp = client.messages.create(
        model=MODELO_REVISION,
        max_tokens=500,
        messages=[{"role": "user", "content": prompt}]
    )
    raw = resp.content[0].text.strip()
    m = re.search(r"\{.*\}", raw, re.S)
    nuevo = json.loads(m.group() if m else raw)
    out = dict(data)
    if nuevo.get("titulo"):
        out["titulo"] = _limpiar_comillas(nuevo["titulo"])
    if nuevo.get("copete"):
        out["copete"] = str(nuevo["copete"]).strip()
    return out


# ── Publicar ───────────────────────────────────────────────────────────────────
def publicar(session: requests.Session, orden: int,
             titulo: str, copete: str, cuerpo: str,
             img_data: bytes | None = None) -> tuple[bool, int | None]:
    if DRY_RUN:
        print(f"    [PRUEBA] No se publica. Orden {orden} | Titulo: {titulo} | Foto: {'si' if img_data else 'NO'}")
        return True, None
    state = get_viewstate(session)
    if not state:
        print("    ERROR: No se pudo obtener ViewState")
        return False, None

    hoy = datetime.now()
    cuerpo_plain = cuerpo.strip()

    payload = {
        **state,
        "radio":               str(orden),
        "drpDay":              str(hoy.day).zfill(2),
        "drpMonth":            str(hoy.month).zfill(2),
        "drpYear":             str(hoy.year),
        "txtTitle":            titulo,
        "txtSubTitle":         copete,
        "txtDescriptionLong":  cuerpo_plain,
        "imgPublicar.x":       "1",
        "imgPublicar.y":       "1",
    }

    if img_data:
        ext = _image_extension(img_data)
        mime = "image/jpeg" if ext == "jpg" else f"image/{ext}"
        print(f"    Subiendo imagen: {len(img_data)//1024}KB, ext={ext}, mime={mime}")
        files = {"flUpload": (f"imagen.{ext}", img_data, mime)}
        resp = session.post(PANEL_NOTA_URL, data=payload, files=files,
                            headers={"Referer": PANEL_NOTA_URL},
                            timeout=60, allow_redirects=True)
    else:
        print(f"    Sin imagen para subir")
        resp = session.post(PANEL_NOTA_URL, data=payload,
                            timeout=30, allow_redirects=True)

    print(f"    POST nota -> Status: {resp.status_code} | URL final: {resp.url}")

    ok = "panel_listado" in resp.url.lower()
    if not ok:
        print(f"    Respuesta inesperada. HTML preview: {resp.text[:400]}")
        return False, None

    ids = re.findall(r'panel_agregar_nota\.aspx\?id=(\d+)', resp.text)
    note_id = int(ids[0]) if ids else None
    if note_id:
        print(f"    ID nota publicada: {note_id}")
        # Verificar si la imagen fue aceptada
        if img_data:
            try:
                r2 = session.get(f"{PANEL_BASE}/panel_agregar_nota.aspx?id={note_id}", timeout=20)
                from bs4 import BeautifulSoup as _BS
                s2 = _BS(r2.text, "html.parser")
                img_el = s2.find("img", {"id": "imgFoto"}) or s2.find("img", src=lambda x: x and "upload" in x)
                if img_el:
                    print(f"    [CHECK] Imagen confirmada en panel: {img_el.get('src','')[:80]}")
                else:
                    print(f"    [CHECK] ATENCION: No se encontro imagen en el panel para esta nota")
            except Exception as _e:
                print(f"    [CHECK] No se pudo verificar imagen: {_e}")

    return True, note_id


# ── Main ───────────────────────────────────────────────────────────────────────


def diagnostico_panel(session) -> list:
    """SOLO LECTURA (modo prueba): mira el listado del panel para entender por que no se sacan
    de la portada las notas viejas de Orden 1. No borra ni cambia nada."""
    lineas = []
    try:
        resp = session.get(PANEL_LIST_URL, timeout=30)
        soup = BeautifulSoup(resp.text, "html.parser")
        links = [a for a in soup.find_all("a", href=True) if re.search(r"panel_agregar_nota\.aspx\?id=\d+", a["href"])]
        lineas.append(f"Listado: HTTP {resp.status_code}, {len(links)} enlaces a notas, url final {resp.url.split('?')[0]}")
        filas = 0
        for a in links[:10]:
            row = a.find_parent("tr")
            celdas = [c.get_text(" ", strip=True)[:40] for c in row.find_all("td")] if row else []
            nid = re.search(r"id=(\d+)", a["href"]).group(1)
            lineas.append(f"id {nid}: " + " | ".join(celdas)[:220])
            filas += 1
        # otros enlaces de accion (borrar, activar, etc.) que tenga el listado
        acciones = sorted({re.sub(r"\d+", "N", x["href"])[:80] for x in soup.find_all("a", href=True)
                           if "id=" in x["href"] or "ids=" in x["href"] or "javascript" in x["href"].lower()})[:8]
        if acciones:
            lineas.append("Acciones en el listado: " + " ; ".join(acciones))
        onclicks = sorted({(x.get("onclick") or "")[:80] for x in soup.find_all(onclick=True)})[:6]
        if onclicks:
            lineas.append("onclick: " + " ; ".join(onclicks))
    except Exception as e:
        lineas.append(f"Diagnostico no disponible: {e}")
    for l in lineas:
        print("   [diag] " + l)
    return lineas


def evaluar_corrida() -> str:
    """OK = 6 notas + cinta sin errores. SIN NOVEDADES = salieron menos porque no habia noticias nuevas.
    PROBLEMA = hubo errores, o se descartaron notas por calidad y no se pudo completar."""
    graves = [e for e in RESUMEN["errores"] if not e.startswith("Error armando")]
    if graves or (RESUMEN["errores"] and RESUMEN["publicadas"] < 3):
        return "PROBLEMA"
    # v27: si salieron todas las notas de Orden 1, la corrida esta bien aunque falte la cinta
    # (titulos descartados por calidad o cinta pospuesta por tiempo no son un problema)
    if RESUMEN["publicadas"] >= N_ORDEN1:
        return "OK"
    malos = [d for d in RESUMEN["descartes"] if d.startswith("Titulo malo")]
    if len(malos) >= 2:
        return "PROBLEMA"
    return "SIN NOVEDADES"


def escribir_resumen(estado: str):
    """Deja el resumen en la pagina de la corrida (GitHub) y, si hay un problema, el archivo alerta.txt
    que el workflow convierte en un aviso por mail."""
    try:
        modo = "PRUEBA (no se publico nada)" if DRY_RUN else "REAL"
        lineas = [f"## Corrida datapolitica — {estado} — modo {modo}", "",
                  f"- Notas de Orden 1 publicadas: **{RESUMEN['publicadas']} de {N_ORDEN1}**",
                  f"- Cinta Testigo: **{'sí' if RESUMEN['cinta'] else 'no'}**"]
        if RESUMEN["borrado"]:
            lineas.append(f"- Borrado previo: {RESUMEN['borrado']}")
        if RESUMEN["notas"]:
            lineas += ["", "| Tipo | Título | Foto | Persona del título | Largo |", "|---|---|---|---|---|"]
            for n in RESUMEN["notas"]:
                lineas.append(f"| {n['tipo']} | {n['titulo']} | {'sí' if n['foto'] else 'NO'} | {n['persona'] or '-'} | {n.get('largo', '-')} |")
        if RESUMEN["descartes"]:
            lineas += ["", "**Descartadas:**"] + [f"- {d}" for d in RESUMEN["descartes"]]
        if RESUMEN["errores"]:
            lineas += ["", "**Errores:**"] + [f"- {e}" for e in RESUMEN["errores"]]
        if RESUMEN.get("fuentes"):
            lineas += ["", "**Fuentes (noticias leidas):**"] + [f"- {x}" for x in RESUMEN["fuentes"]]
        if RESUMEN.get("indexnow"):
            lineas += ["", f"**Buscadores:** {RESUMEN['indexnow']}"]
        if RESUMEN.get("diag"):
            lineas += ["", "**Diagnostico del panel (solo lectura):**"] + [f"- {d}" for d in RESUMEN["diag"]]
        texto = "\n".join(lineas) + "\n"
        print("\n" + texto)
        ruta = os.environ.get("GITHUB_STEP_SUMMARY")
        if ruta:
            with open(ruta, "a", encoding="utf-8") as f:
                f.write(texto)
        if estado == "PROBLEMA" and not DRY_RUN:
            with open("alerta.txt", "w", encoding="utf-8") as f:
                f.write(texto)
    except Exception as e:
        print(f"Aviso: no se pudo escribir el resumen: {e}")



# v26: IndexNow (aviso gratuito a Bing y otros buscadores de cada nota nueva)
INDEXNOW_KEY = "05891a78cd66dc849c778fa1af5a7dce"
INDEXNOW_KEY_URL = f"https://datapolitica.com/{INDEXNOW_KEY}.txt"


def avisar_indexnow(ids: list) -> str:
    """Le avisa a Bing (IndexNow) las notas recien publicadas + la portada.
    Toma las direcciones reales de las notas del mapa del sitio. En modo prueba no envia nada."""
    try:
        ids = [str(i) for i in ids if i]
        urls = ["https://datapolitica.com/"]
        if ids:
            r = requests.get("https://datapolitica.com/sitemap.aspx", headers=HEADERS, timeout=20)
            for loc in re.findall(r"<loc>([^<]+)</loc>", r.text):
                m = re.search(r"/(\d+)~", loc)
                if m and m.group(1) in ids:
                    urls.append(loc.strip())
        # la clave tiene que estar publicada en el sitio para que Bing confie en el aviso
        k = requests.get(INDEXNOW_KEY_URL, headers=HEADERS, timeout=15)
        clave_ok = k.status_code == 200 and INDEXNOW_KEY in k.text
        if not clave_ok:
            return f"IndexNow: archivo de clave no disponible en el sitio (HTTP {k.status_code}); no se aviso"
        if DRY_RUN:
            return f"IndexNow (prueba): clave OK en el sitio; se avisarian {len(urls)} direcciones"
        resp = requests.post("https://api.indexnow.org/indexnow", timeout=20,
                             headers={"Content-Type": "application/json; charset=utf-8"},
                             json={"host": "datapolitica.com", "key": INDEXNOW_KEY,
                                   "keyLocation": INDEXNOW_KEY_URL, "urlList": urls})
        return f"IndexNow: aviso enviado a Bing ({len(urls)} direcciones, respuesta HTTP {resp.status_code})"
    except Exception as e:
        return f"IndexNow: no se pudo avisar ({str(e)[:80]})"


# v27: limite de tiempo. GitHub corta la corrida a los 30 min y, si la corta, no se guarda
# el registro de lo publicado. Pasado el limite se deja de buscar notas y se cierra bien.
_T0 = time.time()
LIMITE_ORDEN1_MIN = 17   # despues de esto no se arman mas notas de Orden 1
LIMITE_CINTA_MIN = 21    # despues de esto no se arma la cinta
LIMITE_FINAL_MIN = 24    # v28: despues de esto no se empieza NADA nuevo (el corte de GitHub es a los 30)
_T0 = time.time()


def _minutos():
    return (time.time() - _T0) / 60


def main():
    global _T0
    _T0 = time.time()
    _fecha_corrida = datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    print("=" * 55)
    print("  Automatizador datapolitica.com")
    print(f"  {datetime.now().strftime('%d/%m/%Y %H:%M')} (hora UTC)")
    print("=" * 55)

    client = _cliente_seguro()

    # v36: si no queda credito del dia para armar las notas, no se toca nada de la portada
    # (el 21/12 una corrida forzada borro la Cinta y despues no pudo publicar por el tope).
    _queda = tope_gasto.TOPE_USD_DIA - tope_gasto.gasto_de_hoy()
    _hace_falta = min(0.40, 0.12 * (N_ORDEN1 + 1))
    if not DRY_RUN and _queda < _hace_falta:
        print(f"\n>> Queda poco credito hoy (USD {_queda:.2f}, hacen falta ~{_hace_falta:.2f}). "
              "No se borra ni se publica nada; sigue en la proxima corrida.")
        return

    # v22: en modo prueba, autocontrol del detector de fotos con marca de medios
    if DRY_RUN:
        try:
            _con = _download_image("https://datapolitica.com/upload/gallery/c8/8/c875366d4b50961cad7fb7530e511acf.jpg")
            _sin = _foto_wikipedia("Javier Milei")
            _r1 = foto_con_marca(_con) if _con else None
            _r2 = foto_con_marca(_sin) if _sin else None
            _txt = (f"Autoprueba marca de medios: foto con logo NA -> {'detectada' if _r1 else 'NO detectada'}; "
                    f"foto limpia de Wikipedia -> {'marcada por error' if _r2 else 'aceptada'}")
            print("   " + _txt)
            RESUMEN["descartes"].append(_txt)
        except Exception as _e:
            print(f"   Autoprueba de marca no disponible: {_e}")

    # 0. Estado anterior
    state = load_state()
    published_links = set(state.get("published_links", []))
    published_titles = list(state.get("published_titles", []))
    print(f"Titulos ya publicados en historial: {len(published_titles)}")
    if published_links:
        print(f"URLs ya publicadas en historial: {len(published_links)}")

    # 1. Obtener articulos (pool amplio)
    print("\n>> Obteniendo articulos de RSS...")
    articulos = fetch_articles(n=160)

    if len(articulos) < N_ORDEN1 + 1:
        print(f"ERROR: No se obtuvieron suficientes articulos (necesito al menos {N_ORDEN1+1}). Abortando.")
        RESUMEN["errores"].append("No llegaron suficientes noticias de los diarios (fuentes RSS)")
        escribir_resumen("PROBLEMA")
        raise SystemExit(1)

    # 2. Pre-filtrar: descartar keywords prohibidos y sin politica argentina
    print("\n>> Pre-filtrando articulos...")
    articulos_filtrados = []
    for art in articulos:
        if should_discard(art):
            continue
        if not is_argentina_politics_title(art):
            # Permitir si aparece en >=4 de 5 fuentes (noticia extranjera muy relevante)
            if art.get("_n_fuentes", 0) >= 4:
                print(f"   [EXTRANJERO RELEVANTE {art['_n_fuentes']}/5] {art['title'][:60]}")
            else:
                continue
        articulos_filtrados.append(art)
    print(f"   {len(articulos_filtrados)} articulos pasaron el filtro (de {len(articulos)})")

    # Filtrar ya publicados
    if published_links:
        antes = len(articulos_filtrados)
        sin_repetidos = [a for a in articulos_filtrados if a.get("link") not in published_links]
        print(f"   {antes - len(sin_repetidos)} descartados por ya publicados")
        # Fallback: si quedan muy pocos, ignorar historial para garantizar N_ORDEN1 articulos
        if len(sin_repetidos) >= N_ORDEN1:
            articulos_filtrados = sin_repetidos
        else:
            print(f"   Fallback: insuficientes articulos nuevos ({len(sin_repetidos)}), usando pool completo")

    if len(articulos_filtrados) < N_ORDEN1 + 1:
        print(f"   Advertencia: solo {len(articulos_filtrados)} articulos disponibles. Intentando igual.")

    # 3. Scrapear homepage ANTES de borrar (para no repetir lo que estaba)
    print("\n>> Guardando articulos actuales de la homepage...")
    homepage_arts = get_current_homepage_articles()

    # Excluir articulos similares a lo que YA estaba en la homepage
    if homepage_arts:
        antes = len(articulos_filtrados)
        articulos_filtrados = [
            art for art in articulos_filtrados
            if not any(articles_are_similar(art, h) for h in homepage_arts)
        ]
        print(f"   {antes - len(articulos_filtrados)} descartados por similitud con homepage actual")

    # ── Deduplicación por figura política ─────────────────────────────
    # Evitar que 2 artículos del mismo batch mencionen al mismo personaje
    _FIGURAS_DEDUP = [
        "milei", "kicillof", "cristina", "kirchner", "massa", "macri", "bullrich",
        "larreta", "berni", "scioli", "moyano", "baradel", "grabois",
        "randazzo", "manes", "morales", "schiaretti", "llaryora", "francos",
        "caputo", "sturzenegger", "adorni", "lijo", "villarruel", "quirno",
        "pullaro", "passalacqua", "cornejo", "figueroa",
    ]

    def _figura_en_titulo(titulo: str):
        t = titulo.lower()
        for f in _FIGURAS_DEDUP:
            if f in t:
                return f
        return None

    # v21: ya NO se descartan; las noticias de una figura que ya aparece pasan al final
    # (el control de "mismo tema" con IA evita las notas realmente repetidas)
    figuras_vistas: set = set()
    arts_primero, arts_despues = [], []
    for art in articulos_filtrados:
        fig = _figura_en_titulo(art.get("title", ""))
        if fig is None or fig not in figuras_vistas:
            arts_primero.append(art)
            if fig:
                figuras_vistas.add(fig)
        else:
            arts_despues.append(art)
    print(f"   [dedup-figura] {len(arts_despues)} noticias de figuras repetidas pasan al final (no se descartan)")
    articulos_filtrados = arts_primero + arts_despues

    # ── Memoria de temas ya publicados (evita notas repetidas entre dias) ──
    if published_titles:
        print("\n>> Revisando temas ya publicados...")
        sin_repetir, relleno, reserva = [], [], []
        recientes = published_titles[-60:]   # aprox. las ultimas 12-24 horas
        for art in articulos_filtrados:
            repetido, por_texto = es_tema_repetido(art.get('title', ''), published_titles)
            if not repetido:
                sin_repetir.append(art)
            elif por_texto:
                print(f"   [repetido-texto] Descartado: {art.get('title','')[:60]}")
            elif es_noticia_de_muerte(art.get('title', '')):
                # v29: caso Patricia Walsh (5/11 y otra vez el 7/11): un fallecimiento no vuelve como novedad
                print(f"   [repetido-muerte] Descartado (fallecimiento ya publicado): {art.get('title','')[:60]}")
            elif not es_tema_repetido(art.get('title', ''), recientes)[0]:
                # tema que tratamos hace mas de un dia: puede volver como NOVEDAD si hace falta
                e_res = edad_horas(art)
                if e_res is not None and e_res > MAX_EDAD_RESERVA_HORAS:
                    print(f"   [tema-viejo] Descartado: tema ya publicado y noticia de hace {e_res:.0f} h: {art.get('title','')[:60]}")
                    continue
                print(f"   [tema-viejo] En reserva (novedad de un tema de dias atras): {art.get('title','')[:60]}")
                art["_reserva"] = True
                reserva.append(art)
            else:
                print(f"   [repetido-tema] Descartado: {art.get('title','')[:60]}")
                relleno.append(art)
        objetivo = N_ORDEN1 + 1
        if len(sin_repetir) < objetivo and relleno:
            faltan = objetivo - len(sin_repetir)
            print(f"   AVISO: pocos temas nuevos ({len(sin_repetir)}). Se reponen {min(faltan, len(relleno))} del mismo tema para no dejar la portada vacia.")
            sin_repetir += relleno[:faltan]
        # La reserva va al final: solo se usa si con las noticias nuevas no se llega a 6
        sin_repetir += reserva
        print(f"   {len(articulos_filtrados) - len(sin_repetir)} descartados por tema ya publicado ({len(reserva)} en reserva)")
        articulos_filtrados = sin_repetir

    # v25: temas que rinden en Google -> noticias del Congreso (votaciones, proyectos, sesiones, datos
    # y herramientas de seguimiento). Hasta 2 por actualizacion pasan adelante (solo temas nuevos, no la reserva).
    _CLAVES_CONGRESO = ("congreso", "diputados", "senado", "senador", "diputad", "legislador", "legislativ",
                        "proyecto de ley", "sesion", "votacion", "votaron", "quorum", "dictamen", "comision",
                        "monitor", "ranking", "como voto")
    _reserva = locals().get("reserva") or []
    _cong = [a for a in articulos_filtrados
             if all(a is not r for r in _reserva)
             and any(k in _normalize(a.get("title", "")) for k in _CLAVES_CONGRESO)][:2]
    if _cong:
        articulos_filtrados = _cong + [a for a in articulos_filtrados if all(a is not c for c in _cong)]
        for _a in _cong:
            print(f"   [congreso] Pasa adelante (tema que rinde en Google): {_a.get('title', '')[:70]}")

    # 3b. Parche CSS tipografia (elimina Patua One de .patua_tit_ppal)
    # patch_css_tipografia()  # desactivado: no tocar CSS tipografia

    # 4. Login
    print("\n>> Iniciando sesion en el panel...")
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; automatizador/1.0)"})

    if not login(session):
        print("ERROR: Fallo el login. Abortando.")
        RESUMEN["errores"].append("No se pudo entrar al panel del sitio (login)")
        escribir_resumen("PROBLEMA")
        raise SystemExit(1)

    # 5. Borrar TODOS los articulos de Orden 1 del panel (no depende del state)
    print("\n>> Borrando TODOS los articulos Orden 1 del panel...")
    if DRY_RUN:
        print("   [PRUEBA] No se borra nada.")
        RESUMEN["diag"] = diagnostico_panel(session)
    else:
        _ids_previos = list(state.get("orden1_ids", []))
        _b = delete_all_orden1(session)
        RESUMEN["borrado"] = f"{_b} notas de Orden 1 borradas"
        # Control: una nota borrada, ¿sigue existiendo en el sitio? (importante para Google)
        if _ids_previos:
            try:
                _r = requests.get(f"https://datapolitica.com/{_ids_previos[0]}~x", headers=HEADERS, timeout=20)
                _sigue = _r.status_code == 200 and "Datapol" in _r.text and len(_r.text) > 5000
                print(f"   Control: la nota borrada {_ids_previos[0]} {'SIGUE visible' if _sigue else 'YA NO existe'} en el sitio (HTTP {_r.status_code})")
                RESUMEN["borrado"] += f"; nota borrada {_ids_previos[0]}: {'sigue visible' if _sigue else 'ya no existe en el sitio'}"
            except Exception as _e:
                print(f"   Control de borrado no disponible: {_e}")

    # v29: notas puntuales a borrar UNA sola vez (se anota en el estado). Antes de borrar se
    # confirma por el titulo publico que sea la nota correcta.
    if not DRY_RUN:
        _hechas = set(state.get("borradas_a_mano", []))
        for _nid, _palabra in NOTAS_A_BORRAR:
            if _nid in _hechas:
                continue
            try:
                _r = requests.get(f"https://datapolitica.com/{_nid}~x", headers=HEADERS, timeout=20)
                _tit = BeautifulSoup(_r.content, "html.parser").title
                _tit = _tit.get_text(" ", strip=True) if _tit else ""
                if _palabra in _normalize(_tit):
                    print(f"\n>> Borrando nota repetida {_nid}: {_tit[:70]}")
                    delete_note(session, _nid)
                else:
                    print(f"\n>> Nota {_nid} no es la esperada ('{_tit[:50]}'): no se borra")
                _hechas.add(_nid)
            except Exception as _e:
                print(f"   No se pudo revisar la nota {_nid}: {_e}")
        state["borradas_a_mano"] = sorted(_hechas)

    # Borrar cinta anterior del estado
    prev_cinta_id = None if DRY_RUN else state.get("cinta_id")
    if prev_cinta_id:
        print(f"\n>> Borrando cinta anterior (ID {prev_cinta_id})...")
        delete_note(session, prev_cinta_id)

    # 6. Seleccionar y publicar N_ORDEN1 articulos en Orden 1
    print(f"\n>> Publicando {N_ORDEN1} articulos en Orden {ORDEN_NOTA}...")
    orden1_ids = []
    selected_arts = []
    used_indices = set()
    # Cargar hashes de imagenes usadas en corridas anteriores (evita repetir la misma foto)
    used_img_hashes = set(state.get("used_img_hashes", []))
    print(f"   Hashes de imagenes anteriores cargados: {len(used_img_hashes)}")
    nuevos_links = []
    nuevos_img_hashes = []
    nuevos_titulos = []

    def armar_estado(cinta_id_actual, estado_corrida: str) -> dict:
        """Arma el estado a guardar con lo publicado HASTA AHORA."""
        _mias = ("orden1_ids", "cinta_id", "published_links", "used_img_hashes", "published_titles")
        est = {k: v for k, v in state.items() if k not in _mias}
        est["orden1_ids"] = list(orden1_ids)
        if cinta_id_actual:
            est["cinta_id"] = cinta_id_actual
        # Solo recordar los articulos de las ultimas corridas para no agotar el RSS en runs seguidos
        est["published_links"] = (list(published_links) + nuevos_links)[-12:]
        # Hashes de imagenes usadas (ultimas 40) para no repetir fotos entre corridas
        est["used_img_hashes"] = (list(used_img_hashes) + nuevos_img_hashes)[-40:]
        # Historial de titulos publicados (ultimos 200) para no repetir temas entre dias
        est["published_titles"] = (published_titles + [t for t in nuevos_titulos if t])[-200:]
        # Registro de corridas (para el resumen diario): ultimas 72
        detalle = (RESUMEN["errores"] + RESUMEN["descartes"])[:6]
        if estado_corrida == "CORTADA":
            detalle = ["La corrida se corto antes de terminar (quedo anotado lo publicado)"] + detalle[:5]
        log = list(state.get("run_log", []))
        log.append({"fecha": _fecha_corrida, "publicadas": RESUMEN["publicadas"],
                    "cinta": RESUMEN["cinta"],
                    "estado": "PROBLEMA" if estado_corrida == "CORTADA" else estado_corrida,
                    "detalle": detalle,
                    "titulos": [n["titulo"] for n in RESUMEN["notas"]]})
        est["run_log"] = log[-72:]
        return est

    def guardar_estado_parcial(cinta_id_actual):
        """v28: se anota cada nota apenas se publica. Si GitHub corta la corrida, lo publicado
        queda registrado (la proxima corrida lo puede borrar y no lo repite)."""
        if DRY_RUN:
            return
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(armar_estado(cinta_id_actual, "CORTADA"), f, indent=2)
            print("    (estado parcial guardado)")
        except Exception as e:
            print(f"    Aviso: no se pudo guardar el estado parcial: {e}")

    publicadas = 0
    intentos = 0
    # Si una nota se descarta (titulo malo, repetida, etc.) se prueba con la siguiente noticia
    while publicadas < N_ORDEN1 and intentos < N_ORDEN1 + 14:
        if _minutos() > LIMITE_ORDEN1_MIN:
            print(f"   Tiempo limite ({LIMITE_ORDEN1_MIN} min): se cierra la corrida con {publicadas} notas para no cortarse.")
            RESUMEN["descartes"].append(f"Tiempo limite: se publicaron {publicadas} notas para no cortar la corrida")
            break
        intentos += 1
        n = publicadas
        print(f"\n  [Orden {ORDEN_NOTA} - Nota {n+1}/{N_ORDEN1}] (intento {intentos})")
        art, img, idx = find_article_with_photo(
            articulos_filtrados,
            exclude_similar_to=selected_arts,
            used_indices=used_indices,
            require_argentina_politics=False,  # ya filtrado arriba
            used_img_hashes=used_img_hashes,
            limite_min=LIMITE_ORDEN1_MIN + 1,
        )
        if art is None:
            if _minutos() > LIMITE_ORDEN1_MIN:
                print(f"   Tiempo limite ({LIMITE_ORDEN1_MIN} min): se cierra la corrida con {publicadas} notas para no cortarse.")
                RESUMEN["descartes"].append(f"Tiempo limite: se publicaron {publicadas} notas para no cortar la corrida")
            else:
                print(f"   No hay mas noticias disponibles para Orden 1.")
            break

        used_indices.add(idx)
        selected_arts.append(art)
        import hashlib as _hl
        nuevos_img_hashes.append(_hl.md5(img).hexdigest())

        try:
            contenido = rewrite_con_reintento(client, art, "nota")
            t = contenido["titulo"]
            c = contenido["copete"]
            b = contenido["cuerpo"]
            print(f"    Titulo  ({len(t):3d} chars): {t}")
            print(f"    Copete  ({len(c):3d} chars): {c[:80]}{'...' if len(c)>80 else ''}")
            # 0) v24: titulo y copete tienen que decir lo mismo que la noticia original
            t, c = verificar_fidelidad(client, t, c, art)
            _fuente = f"{art.get('title', '')}. {(art.get('summary') or '')[:400]}"
            # 1) Primero el titulo queda en su version FINAL (control de calidad)
            t_ok = control_calidad_titulo(client, t, c, _fuente)
            if not t_ok:
                print("    Titulo sin la calidad necesaria tras 3 revisiones. NO se publica.")
                RESUMEN["descartes"].append(f"Titulo malo: {t[:60]}")
                continue
            if t_ok != t:
                print(f"    Titulo final: {t_ok}")
                if not titulo_fiel_final(client, t_ok, c, art):
                    RESUMEN["descartes"].append(f"Titulo distinto de la noticia original: {t_ok[:55]}")
                    continue
            t = t_ok
            # 2) Despues, con el titulo final: si nombra a una persona, la foto tiene que ser de ella
            nombre_t = persona_del_titulo(client, t, c, art)
            if nombre_t:
                img_p = foto_de_persona(art, nombre_t,
                                        evitar=lambda _d, _pr=img: foto_repetida_en_otra(_d, used_img_hashes, _pr))
                if img_p:
                    img = img_p
                    nuevos_img_hashes[-1] = _hl.md5(img).hexdigest()
                    used_img_hashes.add(nuevos_img_hashes[-1])
                    registrar_foto_usada(img)
                else:
                    # Sin foto verificada NO se nombra a la persona (evita un nombre con la cara de otro)
                    t_alt = titulo_sin_nombre(client, t, c)
                    t_alt = control_calidad_titulo(client, t_alt, c, _fuente) if t_alt else None
                    if t_alt and not persona_del_titulo(client, t_alt, c, art):
                        print(f"    Sin foto verificada de {nombre_t}. Titulo sin nombre: {t_alt}")
                        t = t_alt
                        nombre_t = ""
                    else:
                        print(f"    Sin foto verificada de {nombre_t} y no se logro un titulo sin nombre. NO se publica.")
                        RESUMEN["descartes"].append(f"Sin foto de {nombre_t}: {t[:50]}")
                        continue
            if titulo_final_repetido(t, published_titles + nuevos_titulos):
                print("    Titulo final casi igual a una nota ya publicada. NO se publica.")
                RESUMEN["descartes"].append(f"Repetida: {t[:60]}")
                continue
            # Tampoco dos notas del MISMO tema en la misma actualizacion (ej.: dos sobre la causa Hotesur)
            _fig_t = _figura_en_titulo(t)
            if _fig_t and sum(1 for _x in nuevos_titulos[::2] if _figura_en_titulo(_x) == _fig_t) >= 2:
                print(f"    Ya hay 2 notas de '{_fig_t}' en esta actualizacion. NO se publica.")
                RESUMEN["descartes"].append(f"Tercera nota de {_fig_t}: {t[:50]}")
                continue
            if nuevos_titulos and (mismo_tema_en_corrida(t, nuevos_titulos) or es_tema_repetido(t, nuevos_titulos)[0]):
                print("    Mismo tema que otra nota de esta actualizacion. NO se publica.")
                RESUMEN["descartes"].append(f"Mismo tema que otra nota: {t[:55]}")
                continue
            _motivo_dc = control_datos_y_copia(t, c, b, art)
            if _motivo_dc.startswith("copia"):
                for _intento_rr in range(2):
                    try:
                        _frs = frases_copiadas(b, (art.get("summary") or "") + " " + (art.get("_fuentes_texto") or "")) or [_motivo_dc.split("('")[-1].rstrip("')")]
                        _rr = client.messages.create(model=CLAUDE_MODEL, max_tokens=5000, messages=[{"role": "user", "content": (
                            "Reescribi este cuerpo de nota con otras palabras. Estas frases estan copiadas de la fuente y hay que redactarlas distinto: "
                            + " | ".join("'" + _f + "'" for _f in _frs[:12])
                            + f". Cambia tambien el orden de las ideas dentro de cada parrafo. MANTENE EL MISMO LARGO (unos {len(b)} caracteres) "
                            "y la misma cantidad de parrafos separados por \\n. Sin agregar ni quitar datos "
                            "y sin cambiar ningun numero. Las declaraciones entre comillas se pueden dejar igual. Responde SOLO con el texto del cuerpo:\n\n" + b)}])
                        _b2 = "".join(getattr(x, "text", "") for x in _rr.content).strip()
                        if _b2 and len(_b2) >= 0.85 * len(b) and not control_datos_y_copia(t, c, _b2, art):
                            b = _b2
                            _motivo_dc = ""
                            break
                        print(f"    Reescritura no sirvio (largo {len(_b2)} de {len(b)}), intento {_intento_rr + 1}")
                    except Exception as _e:
                        print(f"    Aviso: no se pudo reescribir el cuerpo ({str(_e)[:60]})")
                        break
            if _motivo_dc:
                print(f"    CONTROL: la nota {_motivo_dc}. NO se publica.")
                RESUMEN["descartes"].append(f"Control ({_motivo_dc[:70]}): {t[:45]}")
                continue
            _motivo = candado_sensible(t, c, b, art)
            if _motivo:
                print(f"    CANDADO: {_motivo}. NO se publica.")
                RESUMEN["descartes"].append(f"Candado ({_motivo}): {t[:50]}")
                continue
            ok, note_id = publicar(session, ORDEN_NOTA, t, c, b, img_data=img)
            print(f"    {'OK Publicado' if ok else 'ERROR al publicar'}")
            if ok:
                publicadas += 1
                RESUMEN["publicadas"] += 1
                RESUMEN["notas"].append({"tipo": "Orden 1", "titulo": t, "foto": bool(img),
                                         "persona": nombre_t or "", "largo": len(b)})
                nuevos_titulos += [t, art.get('title', '')]
            else:
                RESUMEN["errores"].append(f"El panel no acepto la nota: {t[:60]}")
            if ok and note_id:
                orden1_ids.append(note_id)
            if art.get("link"):
                nuevos_links.append(art["link"])
            if ok:
                guardar_estado_parcial(None)
        except Exception as e:
            print(f"    Excepcion: {e}")
            RESUMEN["errores"].append(f"Error armando una nota: {str(e)[:120]}")
            import traceback
            traceback.print_exc()

    # 7. Seleccionar y publicar Cinta Testigo
    print(f"\n  [Cinta Testigo]")
    # La cinta NO puede repetir un tema ya publicado ni uno que este en la portada
    _previos_cinta = (list(published_titles) + list(nuevos_titulos) +
                      [h.get("title", "") for h in (homepage_arts or []) if isinstance(h, dict)])
    _pools = [(articulos_filtrados, used_indices, True),
              ([a for a in articulos if not should_discard(a)], set(), False)]

    def _siguiente_candidato_cinta():
        for _pool, _usados, _es_principal in _pools:
            for _intento in range(8):
                if _minutos() > LIMITE_CINTA_MIN:
                    print(f"   Tiempo limite ({LIMITE_CINTA_MIN} min) buscando la cinta: queda para la proxima corrida.")
                    return None, None
                cand, img_c, idx_c = find_article_with_photo(
                    _pool,
                    exclude_similar_to=selected_arts,
                    used_indices=_usados,
                    require_argentina_politics=False,
                    used_img_hashes=used_img_hashes,
                    limite_min=LIMITE_FINAL_MIN,
                )
                if cand is None:
                    break
                _usados.add(idx_c)
                rep, _ = es_tema_repetido(cand.get("title", ""), _previos_cinta)
                if rep:
                    print(f"   [cinta] Tema ya publicado o en portada, descartado: {cand.get('title','')[:60]}")
                    continue
                return cand, img_c
        return None, None

    cinta_id = None
    motivos_cinta = []
    for _cinta_intento in range(5):
        if _minutos() > LIMITE_CINTA_MIN:
            print(f"   Tiempo limite ({LIMITE_CINTA_MIN} min): la cinta queda para la proxima corrida.")
            motivos_cinta.append("tiempo limite, queda para la proxima corrida")
            break
        art_cinta, img_cinta = _siguiente_candidato_cinta()
        if art_cinta is None:
            if _minutos() > LIMITE_CINTA_MIN:
                print(f"   Tiempo limite ({LIMITE_CINTA_MIN} min): la cinta queda para la proxima corrida.")
                motivos_cinta.append("tiempo limite, queda para la proxima corrida")
            break
        if _minutos() > LIMITE_FINAL_MIN:
            print(f"   Tiempo limite ({LIMITE_FINAL_MIN} min): la cinta queda para la proxima corrida.")
            motivos_cinta.append("tiempo limite, queda para la proxima corrida")
            break
        try:
            ct = rewrite_con_reintento(client, art_cinta, "cinta")
            t2 = ct["titulo"]
            c2 = ct["copete"]
            b2 = ct["cuerpo"]
            print(f"    Titulo  ({len(t2):3d} chars): {t2}")
            t2, c2 = verificar_fidelidad(client, t2, c2, art_cinta)
            _fuente2 = f"{art_cinta.get('title', '')}. {(art_cinta.get('summary') or '')[:400]}"
            t2_ok = control_calidad_titulo(client, t2, c2, _fuente2)
            if not t2_ok:
                raise RuntimeError("Titulo de cinta sin la calidad necesaria. NO se publica.")
            if t2_ok != t2:
                print(f"    Titulo final: {t2_ok}")
                if not titulo_fiel_final(client, t2_ok, c2, art_cinta):
                    raise RuntimeError("Titulo de cinta distinto de la noticia original. NO se publica.")
            t2 = t2_ok
            # Si la cinta nombra a una persona, la foto tiene que ser de ella
            nombre_c = persona_del_titulo(client, t2, c2, art_cinta)
            if nombre_c:
                img_pc = foto_de_persona(art_cinta, nombre_c,
                                         evitar=lambda _d, _pr=img_cinta: foto_repetida_en_otra(_d, used_img_hashes, _pr))
                if img_pc:
                    img_cinta = img_pc
                else:
                    t2_alt = titulo_sin_nombre(client, t2, c2)
                    t2_alt = control_calidad_titulo(client, t2_alt, c2, _fuente2) if t2_alt else None
                    if t2_alt and not persona_del_titulo(client, t2_alt, c2, art_cinta):
                        print(f"    Sin foto verificada de {nombre_c}. Titulo sin nombre: {t2_alt}")
                        t2 = t2_alt
                    else:
                        raise RuntimeError(f"Cinta sin foto verificada de {nombre_c}. NO se publica.")
            if (titulo_final_repetido(t2, _previos_cinta) or mismo_tema_en_corrida(t2, nuevos_titulos)
                    or es_tema_repetido(t2, _previos_cinta)[0]):
                raise RuntimeError("La cinta repite un tema ya publicado. NO se publica.")
            _motivo_dc2 = control_datos_y_copia(t2, c2, b2, art_cinta)
            if _motivo_dc2:
                raise RuntimeError(f"Control: la cinta {_motivo_dc2}. NO se publica.")
            _motivo2 = candado_sensible(t2, c2, b2, art_cinta)
            if _motivo2:
                raise RuntimeError(f"Candado: {_motivo2}. NO se publica.")
            try:
                import hashlib as _hc
                if img_cinta:
                    nuevos_img_hashes.append(_hc.md5(img_cinta).hexdigest())
                    used_img_hashes.add(nuevos_img_hashes[-1])
                    registrar_foto_usada(img_cinta)
            except Exception:
                pass
            ok2, cinta_id = publicar(session, ORDEN_CINTA, t2, c2, b2, img_data=img_cinta)
            print(f"    {'OK Publicado en cinta testigo' if ok2 else 'ERROR al publicar'}")
            if art_cinta.get("link"):
                nuevos_links.append(art_cinta["link"])
            if ok2:
                RESUMEN["cinta"] = True
                RESUMEN["notas"].append({"tipo": "Cinta", "titulo": t2, "foto": bool(img_cinta), "persona": ""})
                nuevos_titulos += [t2, art_cinta.get('title', '')]
                guardar_estado_parcial(cinta_id)
                break
            else:
                RESUMEN["errores"].append(f"El panel no acepto la cinta: {t2[:60]}")
                break
        except Exception as e:
            print(f"    Excepcion: {e}")
            # v21: cualquier falla con una noticia (titulo, foto, reescritura) -> se prueba otra
            motivos_cinta.append(str(e)[:100])
            if _cinta_intento < 4:
                print("    Pruebo con otra noticia para la cinta...")
                continue
            RESUMEN["errores"].append(f"Error armando la cinta: {str(e)[:120]}")
            import traceback
            traceback.print_exc()
            break
    if not RESUMEN["cinta"]:
        if motivos_cinta:
            RESUMEN["descartes"].append("Cinta: " + " / ".join(m.replace(" NO se publica.", "") for m in motivos_cinta[:3]))
        else:
            print("   No se encontro articulo para Cinta Testigo")
            RESUMEN["descartes"].append("Cinta: no hubo noticia nueva para la cinta")

    # 8. Guardar estado
    # v26: aviso a Bing de las notas nuevas (no cambia nada del sitio)
    RESUMEN["indexnow"] = avisar_indexnow(list(orden1_ids) + ([cinta_id] if cinta_id else []))
    print(f"   {RESUMEN['indexnow']}")

    # v28: control de letras rotas en la portada (ej. "sÃ¡bado" en la fecha). Solo avisa.
    try:
        _home = requests.get("https://datapolitica.com/index.aspx", headers=HEADERS, timeout=20)
        _txt = BeautifulSoup(_home.content, "html.parser").get_text(" ", strip=True)
        _rotas = sorted(set(re.findall(r"\w*[ÃÂ][\x80-\xbf¡-¿]\w*", _txt)))[:5]
        if _rotas:
            _aviso = ("Aviso del sitio: la portada muestra letras rotas (" + ", ".join(_rotas) +
                      "). Se arregla en el servidor (Plesk), no en el robot.")
            print("   " + _aviso)
            RESUMEN["descartes"].append(_aviso)
    except Exception as _e:
        print(f"   Control de letras de la portada no disponible: {_e}")

    # v29: revision (solo lectura, una vez) del acceso al servidor para poder fijar las tildes de la
    # portada. No cambia nada; solo deja anotado si hay acceso y si web.config fija utf-8.
    if not DRY_RUN and not state.get("diag_servidor"):
        state["diag_servidor"] = diagnostico_servidor()
        print(f"   Diagnostico servidor: {state['diag_servidor']}")

    estado_corrida = evaluar_corrida()
    nuevo_estado = armar_estado(cinta_id, estado_corrida)
    print(f"   Hashes de imagenes guardados: {len(nuevo_estado['used_img_hashes'])}")
    print(f"   Titulos guardados en historial: {len(nuevo_estado['published_titles'])}")

    if DRY_RUN:
        print("\n>> [PRUEBA] No se guarda el estado.")
    else:
        print("\n>> Guardando estado...")
        save_state(nuevo_estado)
    escribir_resumen(estado_corrida)

    print(f"\nAutomatizacion completada: {len(orden1_ids)} notas en Orden 1 + {'1 cinta' if cinta_id else '0 cintas'}")


if __name__ == "__main__":
    main()
