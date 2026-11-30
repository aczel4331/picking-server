"""4.1.41 (29/11/2026, alejandro): Logibot abierto dos veces con el mismo lote. La app: (1) no se abre dos veces
(mutex con nombre), (2) avisa cuando el servidor rechaza su copia vieja del lote, (3) solo sigue la Fase 2 del
servidor si el lote del servidor es el mismo que el suyo. Métodos REALES con un doble. Nada contra producción."""
import os, sys, types, subprocess, tempfile
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
sys.path.insert(0, REPO); os.chdir(REPO)
import app_deposito as A
from tkinter import messagebox

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:300]))
    if c: ok += 1
    else: fa += 1

DIALOGOS = []
messagebox.showwarning = lambda *a, **k: DIALOGOS.append(a[0] if a else "")
LOG = []

class Lbl:
    def __init__(self): self.txt = ""
    def config(self, **k): self.txt = k.get("text", self.txt)

def doble(pedidos):
    class _RootYa:
        def after(self, ms, fn=None, *a): fn and fn(*a)
    d = types.SimpleNamespace(pedidos=pedidos, lbl_estado_pdf=Lbl(), root=_RootYa(), _log_impresion=LOG.append)
    for n in ("_mismo_contenido_que_servidor", "_on_lote_desactualizado"):
        setattr(d, n, types.MethodType(getattr(A.AsistenteDepositoApp, n), d))
    return d

def info(req):
    return {"grupos": [{"pasillo": "P", "items": [{"sku": s, "req": q} for s, q in req.items()]}]}

print("1) Fase 2 del servidor: solo si el lote es el mismo")
app = doble({1: {"skus_requeridos": {"A": 1, "B": 2}}, 2: {"skus_requeridos": {"C": 1, "A": 1}}})
check("mismo lote (A2 B2 C1): se sigue", app._mismo_contenido_que_servidor(info({"A": 2, "B": 2, "C": 1})) is True)
check("el servidor tiene MENOS (copia vieja lo pasó a Fase 2): NO se sigue",
      app._mismo_contenido_que_servidor(info({"A": 2, "B": 2})) is False)
check("…y queda en el log", any("No se sigue la Fase 2" in l for l in LOG), LOG)
check("cantidades distintas: NO se sigue", app._mismo_contenido_que_servidor(info({"A": 1, "B": 2, "C": 1})) is False)
check("servidor sin grupos (versión vieja): como antes", app._mismo_contenido_que_servidor({}) is True)

print("2) aviso de lote desactualizado")
r = {"ok": False, "lote_desactualizado": True, "lote_id": "L1", "total_skus": 197}
app._on_lote_desactualizado(r)
check("muestra el aviso", DIALOGOS == ["Lote desactualizado"], DIALOGOS)
check("…y el rótulo dice que no se sube", "no se sube" in app.lbl_estado_pdf.txt, app.lbl_estado_pdf.txt)
app._on_lote_desactualizado(r)
check("no repite el aviso en cada subida del mismo lote", len(DIALOGOS) == 1, DIALOGOS)

print("1b) por el sondeo REAL (_sincronizar_desde_nube): el lote del servidor llega a la comprobación")
import threading
_orig_get = A._get_json_sondeo
A._get_json_sondeo = lambda url, **k: {"ok": True, "cargado": True, "lote_id": "L1", "rev": 5, "fase": 2,
    "total_skus": 3, "colecta": {"A": 1, "B": 1, "N": 1},
    "grupos": [{"pasillo": "P", "items": [{"sku": "A", "req": 1}, {"sku": "B", "req": 1}, {"sku": "N", "req": 1}]}]}
CAP = []; DONE = threading.Event()
class Root:
    def after(self, ms, fn=None, *a):
        if ms == 0 and fn: CAP.append(fn); DONE.set()
        return "id"
s = types.SimpleNamespace(root=Root(), pedidos={1: {"skus_requeridos": {"A": 1}}, 2: {"skus_requeridos": {"B": 1}}},
    _lote_id_local="L1", _canal_lote_activo="flex", _usuario_activo={"usuario": "u", "cuenta_id": "c"},
    fase_actual=1, _log_impresion=LOG.append)
s._en_modo_descanso = lambda: False; s._programar_sondeo = lambda ms: None; s._horario_nocturno = lambda: False
INFOS = []; s._on_sync_nube = INFOS.append
s._sincronizar_desde_nube = types.MethodType(A.AsistenteDepositoApp._sincronizar_desde_nube, s)
s._mismo_contenido_que_servidor = types.MethodType(A.AsistenteDepositoApp._mismo_contenido_que_servidor, s)
s._sincronizar_desde_nube(); DONE.wait(5)
if CAP: CAP[0]()
A._get_json_sondeo = _orig_get
check("el sondeo trae los grupos del servidor", bool(INFOS) and bool(INFOS[0].get("grupos")), INFOS[:1])
check("copia vieja (A,B) vs servidor en Fase 2 con (A,B,N): NO sigue la Fase 2",
      bool(INFOS) and s._mismo_contenido_que_servidor(INFOS[0]) is False)

import inspect
check("cada ventana tiene su identificador (instancia) y viaja en la subida",
      len(getattr(A, "_INSTANCIA_APP", "")) == 32 and '"instancia": _INSTANCIA_APP' in inspect.getsource(A))

print("3) una sola instancia (mutex con nombre de Windows)")
if os.name == "nt":
    tmp = tempfile.mkdtemp()
    prog = os.path.join(tmp, "copia.py")
    with open(prog, "w") as f:
        f.write("\n".join([
            "import sys,time;sys.path.insert(0,%r);import app_deposito as A" % REPO,
            "print('RES', 'ya' if A._ya_hay_otra_instancia() else 'primera',flush=True)",
            "time.sleep(float(sys.argv[1]))", ""]))
    def res(p):
        for l in p.stdout:
            if l.startswith("RES "): return l.split()[1]
        return ""
    p1 = subprocess.Popen([sys.executable, prog, "20"], stdout=subprocess.PIPE, text=True, cwd=REPO)
    check("la primera copia arranca", res(p1) == "primera")
    p2 = subprocess.Popen([sys.executable, prog, "0"], stdout=subprocess.PIPE, text=True, cwd=REPO)
    check("la segunda copia detecta que ya hay una abierta", res(p2) == "ya"); p2.wait()
    p1.kill(); p1.wait()
    p3 = subprocess.Popen([sys.executable, prog, "0"], stdout=subprocess.PIPE, text=True, cwd=REPO)
    check("al cerrarse la primera, se puede volver a abrir", res(p3) == "primera"); p3.wait()
else:
    print("  (no es Windows: se omite)")

print(f"\nRESULTADO lote viejo app: {ok} ok, {fa} fallas")
sys.exit(1 if fa else 0)
