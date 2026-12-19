"""Cambia la foto de una nota publicada SIN usar la IA (no gasta credito).
Uso:  python cambiar_foto.py ver <id> "<Nombre Apellido>"     -> busca foto y la guarda en foto_nueva.jpg
      python cambiar_foto.py aplicar <id> "<Nombre Apellido>" -> ademas la sube a la nota
La foto sale de Wikipedia/Wikimedia Commons, se recorta a 16:9 y tiene que pasar el control de encuadre."""
import sys, hashlib, requests
from bs4 import BeautifulSoup
import automatizar_datapolitica_FINAL as m

modo, nid, nombre = sys.argv[1], int(sys.argv[2]), sys.argv[3]

foto = None
for fuente in (m._foto_wikipedia, m._foto_commons):
    data = fuente(nombre)
    if data and m._ENCUADRE.get(hashlib.md5(data).hexdigest(), True):
        foto = data
        break
    if data:
        print(f"  Foto de {fuente.__name__} descartada por encuadre")
if not foto:
    raise SystemExit("No se encontro una foto bien encuadrada")
open("foto_nueva.jpg", "wb").write(foto)
print(f"Foto nueva lista: {len(foto)//1024}KB")
if modo == "ver":
    # la foto queda en el registro (base64) para poder revisarla antes de subirla
    import base64
    b64 = base64.b64encode(foto).decode()
    for i in range(0, len(b64), 4000):
        print("FOTO64 " + b64[i:i + 4000])

s = requests.Session()
s.headers.update({"User-Agent": "Mozilla/5.0 (compatible; automatizador/1.0)"})
if not m.login(s):
    raise SystemExit("No se pudo entrar al panel")
url = f"{m.PANEL_BASE}/panel_agregar_nota.aspx?id={nid}"
soup = BeautifulSoup(s.get(url, timeout=30).text, "html.parser")
form = {}
for el in soup.find_all(["input", "textarea", "select"]):
    n = el.get("name")
    if not n:
        continue
    t = (el.get("type") or "").lower()
    if el.name == "textarea":
        form[n] = el.text
    elif el.name == "select":
        op = el.find("option", selected=True) or el.find("option")
        form[n] = op.get("value", "") if op else ""
    elif t in ("radio", "checkbox"):
        if el.has_attr("checked"):
            form[n] = el.get("value", "on")
    elif t in ("submit", "image", "file", "button"):
        continue
    else:
        form[n] = el.get("value", "")
print("Campos del formulario:", sorted(form))
print("Titulo en el panel:", form.get("txtTitle", "")[:80])
if not form.get("txtTitle") or not form.get("txtDescriptionLong"):
    raise SystemExit("El formulario de edicion no trajo el texto de la nota: no se toca nada")

if modo != "aplicar":
    print("Modo ver: no se cambia nada")
    raise SystemExit(0)

form["imgPublicar.x"] = "1"
form["imgPublicar.y"] = "1"
r = s.post(url, data=form, files={"flUpload": ("imagen.jpg", foto, "image/jpeg")},
           headers={"Referer": url}, timeout=60)
print(f"POST -> {r.status_code} {r.url}")
pub = requests.get(f"https://datapolitica.com/{nid}~x", headers=m.HEADERS, timeout=20)
t = BeautifulSoup(pub.content, "html.parser").title
print("Nota publica:", pub.status_code, t.get_text(strip=True)[:80] if t else "")
print("Fotos de la nota:", sorted(set(__import__("re").findall(r"upload/gallery/[^\"' ]+", pub.text)))[:3])
