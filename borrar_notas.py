"""Borra YA las notas de NOTAS_A_BORRAR (sin usar la IA, no gasta credito).
Antes de borrar confirma por el titulo publico que sea la nota correcta."""
import requests
from bs4 import BeautifulSoup
import automatizar_datapolitica_FINAL as m

s = requests.Session()
s.headers.update({"User-Agent": "Mozilla/5.0 (compatible; automatizador/1.0)"})
if not m.login(s):
    raise SystemExit("No se pudo entrar al panel")
for nid, palabra in m.NOTAS_A_BORRAR:
    r = requests.get(f"https://datapolitica.com/{nid}~x", headers=m.HEADERS, timeout=20)
    t = BeautifulSoup(r.content, "html.parser").title
    t = t.get_text(" ", strip=True) if t else ""
    if r.status_code == 200 and palabra in m._normalize(t):
        print(f"Borrando {nid}: {t}")
        m.delete_note(s, nid)
        r2 = requests.get(f"https://datapolitica.com/{nid}~x", headers=m.HEADERS, timeout=20)
        print(f"  Control: HTTP {r2.status_code} ({'ya no existe' if r2.status_code == 404 else 'SIGUE visible'})")
    else:
        print(f"{nid}: no esta o no es la esperada (HTTP {r.status_code}, '{t[:50]}'): nada que hacer")
