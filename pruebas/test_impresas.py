"""4.1.38 (log de una PC del 15/11/2026: salió una etiqueta que no era lo escaneado): lo impreso se avisa al
servidor y todas las PCs lo respetan (no se vuelve a imprimir en Fase 2 ni en otra tanda), el paso a Fase 2 no
deja paquetes a medio escanear, en la tanda no se puede Saltar, y el log dice qué venta salió y con qué.
Métodos REALES de la app con un doble; servidor en memoria. Nada contra producción."""
import os, sys, json, tempfile, threading, http.server, time
import tkinter as tk
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, PICKING_API_KEY="everest2024", APP_SECRET_KEY="s" * 40, ML_APP_ID="x",
                  ML_SECRET_KEY="x", ML_API_URL="http://127.0.0.1:1")
sys.path.insert(0, REPO); os.chdir(REPO)
import app_deposito as A

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:220]))
    if c: ok += 1
    else: fa += 1

TK = tk.Tk(); TK.withdraw()
class Boton:
    def __init__(self): self.cfg = {"state": "disabled", "text": ""}
    def config(self, **k): self.cfg.update(k)
    def winfo_ismapped(self): return True
    def pack(self, **k): pass
    def pack_forget(self): pass
class Etiqueta:
    def __init__(self): self.cfg = {"text": ""}
    def config(self, **k): self.cfg.update(k)
    def cget(self, k): return self.cfg.get(k, "")
    def focus(self): pass
class Raiz:
    def after(self, ms, fn=None, *a):
        if fn and ms <= 100: fn(*a)
    def update_idletasks(self): pass
class Fake(A.AsistenteDepositoApp):
    def __init__(self): pass

def ped(i, req, oid):
    return {"pagina": i, "skus_requeridos": dict(req), "skus_escaneados": {}, "impreso": False,
            "descripcion": "x", "_order_id": oid, "items": [], "_logistica": "self_service"}

def nueva_app():
    app = Fake()
    app.pedidos = {}; app.fase_actual = 1; app.colecta_global = {}; app._cola_listos_pack = []
    app.btn_empacar_siguiente = Boton(); app.root = Raiz(); app.col_control = Etiqueta(); app.fase1_items = {}
    app.pedido_en_proceso = None; app._modo_empaque_pn = None; app._tanda_empaque = []; app._frame_pac_detalle = None
    app.lbl_fase_actual = Etiqueta(); app.lbl_num_caja = Etiqueta(); app.lbl_imprimiendo = Etiqueta()
    app.btn_cancelar = Boton(); app.btn_saltar = Boton(); app.btn_pausar = Boton(); app.entrada_sku = Etiqueta()
    marco = tk.Frame(TK); app.lbl_resultado = tk.Label(marco); app.lbl_resultado.pack()
    app.lbl_visor_info = Etiqueta(); app.lbl_estado_pdf = Etiqueta()
    app.sku_nombre_ml = {}; app.db_nombres = {}; app.sku_descripciones = {}
    app.impresos = []; app.log = []; app.reportadas = []; app.listas = []
    app.actualizar_contador_global = lambda: sum(1 for d in app.pedidos.values() if not d.get("impreso"))
    app._guardar_sesion = lambda: None
    app._flash_sku_escaneado = lambda s: None
    app._actualizar_checkmarks_fase1 = lambda *a, **k: None
    app._mostrar_caja_completa = lambda pn: None
    app.mostrar_vista_previa = lambda pn: None
    app._mostrar_placeholder_visor = lambda: None
    app.limpiar_vista_previa = lambda: None
    app._log_impresion = app.log.append
    app._mostrar_listos_empaque = lambda listos: app.listas.append(list(listos))
    app._reportar_impresa = lambda pn: app.reportadas.append(app.pedidos[pn]["_order_id"])
    def imprimir(pn):           # doble de la impresión: el final de _imprimir_automatico tal cual (marca, log, avisa)
        app.impresos.append(pn); app.pedidos[pn]["impreso"] = True; app.pedido_en_proceso = None
        de_tanda = app._modo_empaque_pn == pn
        app._log_impresion(f"[IMPRIME] #{app.pedidos[pn]['_order_id']} escaneado: {dict(app.pedidos[pn]['skus_escaneados'])}")
        app._reportar_impresa(pn)
        if de_tanda: app._cerrar_paquete_tanda(pn)
    app._imprimir_automatico = imprimir
    app._pedidos_pausados = set(); app._servidor_activo = False; app.btn_fase2 = Boton()
    app._dibujar_fase2 = lambda *a, **k: None
    app.pedidos[99] = ped(99, {"FALTA": 1}, "O99")       # sin colectar: el lote no pasa solo a Fase 2
    app._lote_id_local = "L1"; app._canal_lote_activo = "flex"
    app._usuario_activo = {"usuario": "daniel", "cuenta_id": "cuenta_2"}
    return app

def escanear(app, sku):
    app.entrada_sku.get = lambda: sku; app.entrada_sku.delete = lambda *a: None
    app.procesar_escaneo(None)

print("1) lo que el servidor tiene impreso en este lote no se vuelve a ofrecer")
app = nueva_app()
app.pedidos[1] = ped(1, {"X": 1}, "O1"); app.pedidos[2] = ped(2, {"X": 1}, "O2"); app.pedidos[3] = ped(3, {"Y": 1}, "O3")
app._sincronizar_colecta_movil({"X": 2, "Y": 1})
check("3 listas para empacar (sigue en Fase 1)", app._cola_listos_pack == [1, 2, 3] and app.fase_actual == 1, app._cola_listos_pack)
app._aplicar_impresas_nube({"ok": True, "impresas": ["O1"], "lote_id": "OTRO", "lote_id_local": "L1"})
check("respuesta de OTRO lote: no marca nada", not app.pedidos[1]["impreso"])
app._aplicar_impresas_nube({"ok": True, "impresas": ["O1"], "lote_id": "L1", "lote_id_local": "L1"})
check("O1 impresa en otra PC: queda hecha y sale de la cola", app.pedidos[1]["impreso"] and 1 not in app._cola_listos_pack,
      app._cola_listos_pack)
check("…y queda en el log", any("O1" in l and "[IMPRESA]" in l for l in app.log), app.log[-2:])
app._empacar_siguiente()
check("PREPARAR TODAS ya no la incluye", app.listas and 1 not in app.listas[-1], app.listas)
app.pedidos[1]["impreso"] = True
app._aplicar_impresas_nube({"ok": True, "impresas": [], "lote_id": "L1", "lote_id_local": "L1"})
check("nunca se desmarca", app.pedidos[1]["impreso"])

print("2) tanda: lo impreso en otra PC sale de la tanda; el paquete abierto acá no se toca")
app = nueva_app()
for i, o in enumerate(("O1", "O2", "O3"), 1): app.pedidos[i] = ped(i, {"X": 1, "Z": 1}, o)
app._sincronizar_colecta_movil({"X": 3, "Z": 3}); app._entrar_tanda([1, 2, 3])
escanear(app, "X")
abierto = app.pedido_en_proceso
app._aplicar_impresas_nube({"ok": True, "impresas": ["O1", "O2", "O3"], "lote_id": "L1", "lote_id_local": "L1"})
otras = [p for p in (1, 2, 3) if p != abierto]
check("las otras dos salen de la tanda; la abierta sigue (decide el control al imprimir)",
      all(app.pedidos[p]["impreso"] for p in otras) and not app.pedidos[abierto]["impreso"]
      and app._tanda_empaque == [abierto] and app.pedido_en_proceso == abierto, (app._tanda_empaque, abierto))

print("3) en la tanda no se puede Saltar; Cancelar queda en el log")
check("al abrir un paquete en la tanda, Saltar sigue apagado", app.btn_saltar.cfg.get("state") != "normal", app.btn_saltar.cfg)
antes = dict(app.pedidos[abierto]["skus_escaneados"])
app.saltar_sku_actual()
check("Saltar en la tanda no da nada por puesto ni imprime", app.pedidos[abierto]["skus_escaneados"] == antes and app.impresos == [],
      app.pedidos[abierto]["skus_escaneados"])
app.cancelar_paquete()
check("Cancelar deja constancia de lo descartado", any("[CANCELAR]" in l for l in app.log), app.log[-1:])

print("4) paso a Fase 2 con un paquete abierto: no quedan productos 'fantasma'")
app = nueva_app()
app.pedidos[1] = ped(1, {"X": 1, "Y": 1}, "O1"); app.pedidos[2] = ped(2, {"Y": 1}, "O2"); app.pedidos[3] = ped(3, {"W": 1}, "O3")
app._sincronizar_colecta_movil({"X": 1, "Y": 2, "W": 1})
app._ejecutar_transicion_fase2 = A.AsistenteDepositoApp._ejecutar_transicion_fase2.__get__(app)
app.config = {"servidor_nube": "http://127.0.0.1:1", "clave_nube": "x"}
_file = A.__file__; A.__file__ = os.path.join(DATA, "app_deposito.py")      # el respaldo del lote va a la carpeta de prueba
for nombre in ("_actualizar_metricas_skus_escaneados", "_exportar_estado_movil", "_mostrar_fase2", "_construir_fase2",
               "_redibujar_fase2", "_switch_tab"):
    setattr(app, nombre, lambda *a, **k: None)
A.registrar_fin_lote = lambda *a, **k: None
app._entrar_tanda([1, 2]); escanear(app, "X")
check("en la tanda, un paquete abierto con X (venta O1)", app.pedido_en_proceso == 1 and app.pedidos[1]["skus_escaneados"] == {"X": 1})
try:
    app._ejecutar_transicion_fase2()
except Exception as e:
    print("   (transición: parte visual omitida en el doble)", type(e).__name__, e)
A.__file__ = _file
check("pasó a Fase 2 sin paquete abierto", app.fase_actual == 2 and app.pedido_en_proceso is None, (app.fase_actual, app.pedido_en_proceso))
check("lo escaneado de O1 se descartó (y quedó en el log)", app.pedidos[1]["skus_escaneados"] == {}
      and any("[FASE2]" in l and "O1" in l for l in app.log), app.log[-2:])
escanear(app, "Y")
check("en Fase 2, escanear Y NO completa O1 con la X de otra caja (antes salía la etiqueta de O1)",
      app.impresos == [] and app.pedidos[1]["skus_escaneados"] == {"Y": 1}, (app.impresos, app.pedidos[1]["skus_escaneados"]))
app.cancelar_paquete()
escanear(app, "W")
check("una venta de un producto (O3) sale al escanearlo", app.impresos == [3], app.impresos)

print("5) cada impresión queda en el log y se avisa al servidor")
check("log con la venta y lo escaneado", any(l.startswith("[IMPRIME] #O3") and "'W': 1" in l for l in app.log), app.log[-3:])
check("aviso al servidor de O3", app.reportadas == ["O3"], app.reportadas)

print("6) el aviso real: POST al servidor del lote, con credencial")
recib = []
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        recib.append((self.path, json.loads(self.rfile.read(n) or b"{}"), self.headers.get("X-API-Key")))
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b'{"ok":true}')
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 5141), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
_url = A.RAILWAY_URL; A.RAILWAY_URL = "http://127.0.0.1:5141"
app2 = nueva_app(); del app2._reportar_impresa
app2.pedidos[7] = ped(7, {"X": 1}, "2000019552279698")
app2.pedidos[7].update(_shipping_id="44777", _orders=["2000019552279698", "2000019552279699"])   # envío de 2 órdenes
app2._reportar_impresa(7)
for _ in range(40):
    if recib: break
    time.sleep(0.1)
A.RAILWAY_URL = _url; srv.shutdown()
r = recib[0] if recib else ("", {}, None)
check("POST /api/fase2/marcar-impresa/<venta> con usuario, cuenta y canal del lote, y (4.1.40) el envío, sus órdenes y el lote",
      r[0] == "/api/fase2/marcar-impresa/2000019552279698" and r[1] == {"canal": "flex", "usuario": "daniel", "cuenta_id": "cuenta_2",
      "shipping_id": "44777", "orders": ["2000019552279698", "2000019552279699"], "lote_id": "L1"}, r)
check("…con credencial", bool(r[2]), r[2])

print("7) servidor: el control 'ya impresa' ve lo que avisó cualquier PC del lote")
import server as S
C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
lote = {"fase": 1, "grupos": [{"pasillo": "P", "items": [{"sku": "X", "nombre": "X", "req": 1, "pasillo": "P", "estanteria": ""}]}],
        "colecta": {"X": 1}, "colecta_completa": True, "total_skus": 1, "total_uds": 1, "pedidos": {}, "operario": "D",
        "lote_id": "LS1", "usuario": "daniel", "cuenta_id": "cuenta_2", "canal": "flex"}
C.post("/api/subir_estado", headers=K, json=lote)
check("antes del aviso: no impresa", C.get("/api/pedidos/impreso/2000000000000077", headers=K).get_json().get("impreso") is False)
C.post("/api/fase2/marcar-impresa/2000000000000077", headers=K, json={"usuario": "daniel", "cuenta_id": "cuenta_2", "canal": "flex"})
d = C.get("/api/pedidos/impreso/2000000000000077", headers=K).get_json()
check("después del aviso (aunque no esté en la lista de ML): impresa", d.get("impreso") is True, d)
e = C.get("/api/estado?usuario=daniel&cuenta_id=cuenta_2&canal=flex", headers=K).get_json()
check("/api/estado del lote trae la venta en etiquetas_impresas (lo que lee cada PC)", "2000000000000077" in (e.get("etiquetas_impresas") or []), e.get("etiquetas_impresas"))

TK.destroy()
print(f"\nRESULTADO impresas: {ok} ok, {fa} fallas"); sys.exit(1 if fa else 0)
