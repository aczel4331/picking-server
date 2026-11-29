"""4.1.40 (24/11/2026: la venta #2000019754027348 se imprimió y se armó dos veces): la etiqueta de un envío NUNCA se
reimprime sola. Capas de la app: registro local v2 (venta + envío + órdenes, intento/ok, 7 días), lote sin ya impresas
(grupo entero) con verificación ANTES de sumar SKUs, control al imprimir con ventana propia ([Saltar] por defecto),
candado de /guardada (hoja de aviso), reimpresión solo con supervisor validado por el servidor, resultado "incierto" de
la impresora, botón de fila registrado y refresco al cerrar el lote.
Métodos REALES de la app con un doble; servidor simulado en 127.0.0.1:5142 (contrato del candado). Nada contra
producción. Los datos de la PC van a carpetas temporales (nada se escribe en el repo)."""
import os, sys, json, time, copy, types, tempfile, threading, http.server, urllib.parse, urllib.request, uuid, subprocess
import tkinter as tk
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
sys.path.insert(0, REPO); os.chdir(REPO)
import app_deposito as A
from tkinter import messagebox
import fitz
from PIL import Image

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:300]))
    if c: ok += 1
    else: fa += 1

# ── carpeta de datos de la PC (cada PC la suya) ───────────────────────────────
RAIZ = tempfile.mkdtemp(prefix="candado_app_")
DIR = {"v": os.path.join(RAIZ, "pc1")}; os.makedirs(DIR["v"])
A._dir_datos_usuario = lambda: DIR["v"]
A.__file__ = os.path.join(RAIZ, "app_deposito.py")       # respaldo Lote/ y demás: fuera del repo
def carpeta(nombre):
    DIR["v"] = os.path.join(RAIZ, nombre); os.makedirs(DIR["v"], exist_ok=True); return DIR["v"]

DIALOGOS = []; RESP = {"askyesno": True, "askokcancel": True}
for _n in ("showinfo", "showwarning", "showerror"):
    setattr(messagebox, _n, lambda *a, _n=_n, **k: DIALOGOS.append((_n, a[0] if a else "", a[1] if len(a) > 1 else "")))
messagebox.askyesno = lambda *a, **k: RESP["askyesno"]
messagebox.askokcancel = lambda *a, **k: RESP["askokcancel"]
INICIOS = []
A.registrar_inicio_lote = lambda *a, **k: INICIOS.append(k)

def pdf(texto):
    d = fitz.open(); pg = d.new_page(width=288, height=432); pg.insert_text((20, 40), texto); b = d.tobytes(); d.close(); return b
PDF_ETIQ, PDF_AVISO = pdf("ETIQUETA REAL DEL ENVIO"), pdf("ETIQUETA YA IMPRESA - NO ARMAR, NO DESPACHAR")

# ── servidor simulado (contrato del candado) ─────────────────────────────────
SRV = {}
def srv_reset(**k):
    # que los avisos en segundo plano de la sección anterior no lleguen al servidor "nuevo"
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon and t.name != "srv" and t.is_alive():
            t.join(2)
    SRV.clear(); SRV.update(reg={}, caido=set(), req=[], tokens={}, codigo="9999", verif_fallas=0, candado=True); SRV.update(k)
srv_reset()
def buscar(oid, ship="", orders=()):
    for r in SRV["reg"].values():
        if oid == r["oid"] or oid in r["orders"] or (ship and r["ship"] == ship) or set(orders) & set(r["orders"]):
            return r
    return None
def registrar_srv(oid, ship="", orders=None, estado="confirmada", usuario="pedro", hora="16:54", lote="LA"):
    SRV["reg"][oid] = {"oid": oid, "ship": ship, "orders": list(orders or [oid]), "estado": estado, "usuario": usuario,
                       "hora": hora, "lote": lote}

class H(http.server.BaseHTTPRequestHandler):
    def _json(self, cod, d, extra=None):
        b = json.dumps(d).encode(); self.send_response(cod); self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _pdf(self, b, extra=None):
        self.send_response(200); self.send_header("Content-Type", "application/pdf")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
        hdr = {k.lower(): v for k, v in self.headers.items()}
        SRV["req"].append(("GET", u.path, hdr, q))
        if u.path.startswith("/api/pedidos/impreso/"):
            if "impreso" in SRV["caido"]: return self._json(503, {"ok": False})
            oid = u.path.rsplit("/", 1)[1]; r = buscar(oid, q.get("ship", [""])[0], [oid])
            if r and r["estado"] == "confirmada":
                return self._json(200, {"ok": True, "order_id": oid, "impreso": True, "fuente": "logibot", "ts": time.time(),
                                        "estado": "confirmada", "hora": r["hora"], "usuario": r["usuario"]})
            if r and r["estado"] == "grupo_cambio":
                return self._json(200, {"ok": True, "order_id": oid, "impreso": False, "fuente": "logibot", "ts": time.time(),
                                        "estado": "grupo_cambio", "nuevas": r.get("nuevas", []), "hora": r["hora"],
                                        "usuario": r["usuario"]})
            if r:
                return self._json(200, {"ok": True, "order_id": oid, "impreso": False, "fuente": "logibot", "ts": time.time(),
                                        "estado": "entregada", "hora": r["hora"], "usuario": r["usuario"]})
            return self._json(200, {"ok": True, "order_id": oid, "impreso": False, "estado": ""})
        if u.path.endswith("/guardada"):
            if "guardada" in SRV["caido"]: return self._json(503, {"ok": False})
            oid = u.path.split("/")[3]
            tok = hdr.get("x-reimpresion-token")
            if tok and SRV["tokens"].pop(tok, None) == oid:
                return self._pdf(PDF_ETIQ)
            r = buscar(oid, "", [oid])
            if r and r["estado"] in ("confirmada", "grupo_cambio") and SRV["candado"]:
                extra = {"X-Logibot-Ya-Impresa": "1", "X-Logibot-Impresa-Hora": r["hora"], "X-Logibot-Impresa-Por": r["usuario"]}
                if r["estado"] == "grupo_cambio":
                    extra["X-Logibot-Grupo-Cambio"] = "1"
                return self._pdf(PDF_AVISO, extra)
            if not r:
                registrar_srv(oid, estado="entregada", usuario="pc", hora=time.strftime("%H:%M"), lote=hdr.get("x-lote-id", ""))
            return self._pdf(PDF_ETIQ)
        return self._json(404, {"ok": False})
    def do_POST(self):
        u = urllib.parse.urlparse(self.path); hdr = {k.lower(): v for k, v in self.headers.items()}
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n) if n else b""
        try: body = json.loads(raw or b"{}")
        except Exception: body = {}
        SRV["req"].append(("POST", u.path, hdr, body))
        if u.path.startswith("/api/fase2/marcar-impresa/"):
            oid = u.path.rsplit("/", 1)[1]
            registrar_srv(oid, body.get("shipping_id", ""), body.get("orders") or [oid], "confirmada", body.get("usuario", ""),
                          time.strftime("%H:%M"), body.get("lote_id", ""))
            return self._json(200, {"ok": True})
        if u.path.endswith("/reimpresion"):
            oid = u.path.split("/")[3]
            if str(body.get("codigo")) == SRV["codigo"]:
                tok = uuid.uuid4().hex; SRV["tokens"][tok] = oid
                return self._json(200, {"ok": True, "token": tok, "expira": time.time() + 120})
            return self._json(403, {"ok": False, "msg": "Código incorrecto"})
        if u.path == "/api/pedidos/verificar-ahora":
            if SRV["verif_fallas"] > 0:
                SRV["verif_fallas"] -= 1; return self._json(503, {"ok": False})
            if "verificar" in SRV["caido"]: return self._json(503, {"ok": False})
            grupos = {g.get("order_id"): g for g in body.get("grupos", [])}
            res = {}
            for oid in body.get("order_ids", [])[:30]:
                g = grupos.get(oid, {})
                r = buscar(oid, g.get("shipping_id", ""), g.get("orders", [oid]))
                imp = bool(r and r["estado"] == "confirmada")
                res[oid] = {"existe": True, "impreso": imp, "canal": "flex", "motivo": "registro de impresas" if imp else ""}
            return self._json(200, {"ok": True, "resultados": res, "consultados": len(res),
                                    "disponibles": sum(1 for r in res.values() if not r["impreso"])})
        if u.path.startswith("/api/etiqueta/"):                # botón de fila: mismo candado que /guardada
            oid = u.path.split("/")[3]
            tok = hdr.get("x-reimpresion-token")
            if tok and not SRV.get("tokens_vencidos") and SRV["tokens"].pop(tok, None) == oid:
                return self._pdf(PDF_ETIQ)
            r = buscar(oid, "", [oid])
            if hdr.get("x-logibot-imprime") == "fila" and r and r["estado"] in ("confirmada", "grupo_cambio"):
                return self._pdf(PDF_AVISO, {"X-Logibot-Ya-Impresa": "1", "X-Logibot-Impresa-Hora": r["hora"],
                                             "X-Logibot-Impresa-Por": r["usuario"]})
            return self._pdf(PDF_ETIQ)
        return self._json(404, {"ok": False})

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 5142), H)
threading.Thread(target=srv.serve_forever, daemon=True, name="srv").start()
URL, MUERTO = "http://127.0.0.1:5142", "http://127.0.0.1:5149"     # 5149: nadie escucha (sin servidor)
def pedidos_srv(metodo, sufijo):
    return [r for r in SRV["req"] if r[0] == metodo and r[1].endswith(sufijo)]
def esperar(cond, seg=6):
    t = time.time()
    while time.time() - t < seg:
        if cond(): return True
        time.sleep(0.05)
    return cond()

# ── doble de la app ──────────────────────────────────────────────────────────
TK = tk.Tk(); TK.withdraw()
class W:
    def __init__(self): self.cfg = {}
    def config(self, **k): self.cfg.update(k)
    configure = config
    def cget(self, k): return self.cfg.get(k, "")
    def __getattr__(self, n): return lambda *a, **k: None
class Var:
    def __init__(self, v): self.v = v
    def get(self): return self.v
class Raiz:
    def __init__(self): self.pend = []
    def after(self, ms, fn=None, *a):
        if fn is None: return None
        if ms <= 100: fn(*a)
        else: self.pend.append((ms, fn, a))
    def update_idletasks(self): pass
    def update(self): pass
    def winfo_exists(self): return True
class Fake(A.AsistenteDepositoApp):
    def __init__(self): pass

OID = "2000019754027348"
def venta(oid, sku, ship=None, cant=1, **kw):
    v = {"order_id": oid, "shipping_id": ship or "44" + oid[-8:], "pack_id": "", "_cuenta": "cuenta_2", "comprador": "B",
         "impreso": False, "logistica": "self_service", "substatus": "ready_to_print", "estado_envio": "ready_to_ship",
         "tipo": "flex", "fecha": "2026-11-24", "items": [{"sku": sku, "item_id": "MLU" + sku, "titulo": "P " + sku, "cantidad": cant}]}
    v.update(kw); return v
VENTAS = [venta(OID, "2557", cant=6), venta("2000019755091350", "6986"), venta("2000019755000001", "A1"),
          venta("2000019755000002", "B2"), venta("2000019755000003", "C3")]
SHIP = VENTAS[0]["shipping_id"]

def pedido_de(pn, v):
    req = {it["sku"]: it["cantidad"] for it in v["items"]}
    return {"pagina": pn, "skus_requeridos": dict(req), "skus_escaneados": dict(req), "impreso": False, "_impreso_local": False,
            "descripcion": "", "_order_id": v["order_id"], "_orders": A.ordenes_de_pedido(v), "_cuenta": "cuenta_2",
            "_shipping_id": v["shipping_id"], "_logistica": "self_service", "items": v["items"], "comprador": "B"}

def nueva_app(ventas_ml=VENTAS, url=URL, clase=Fake):
    app = clase()
    app.root = Raiz(); app.config = {"servidor_nube": url, "clave_nube": "k-prueba", "impresora": "PRUEBA", "codigo_supervisor": "1234"}
    app.ruta_pdf = ""
    app._ml_pedidos = {p["order_id"]: copy.deepcopy(p) for p in ventas_ml}
    app._ml_filtro_tipo = Var("flex"); app.var_proximos_dias = Var(True); app._pedidos_seleccionados = set()
    app.pedidos = {}; app.fase_actual = 2; app.colecta_global = {}; app.pedido_en_proceso = None
    app._cola_listos_pack = []; app._pedidos_pausados = set(); app._lote_id_local = "LA"; app._canal_lote_activo = "flex"
    app._modo_empaque_pn = None; app._tanda_empaque = []; app._colecta_pendiente = set()
    app.db_nombres = {}; app.sku_item_id = {}; app.sku_nombre_ml = {}
    app._usuario_activo = {"usuario": "francisco", "nombre": "F", "cuenta_id": "cuenta_2", "rol": "operario"}
    for w in ("lbl_ml_estado", "lbl_resultado", "lbl_num_caja", "lbl_imprimiendo", "entrada_sku", "btn_fase2", "lbl_fase_actual",
              "lbl_col1_header", "lbl_estado_pdf", "lbl_seleccion", "btn_ml_agregar_lote", "btn_cancelar", "btn_saltar", "lbl_contador"):
        setattr(app, w, W())
    app.log = []; app._log_impresion = app.log.append
    app.impresiones = []; app.RES = []          # resultados de la impresora en orden (vacío = "ok")
    def _imprimir_pdf(ruta, imp):
        app.impresiones.append(open(ruta, "rb").read()); return app.RES.pop(0) if app.RES else "ok"
    app._imprimir_pdf = _imprimir_pdf
    app.ya = []; app.RESP_YA = []
    app._preguntar_ya_impresa = lambda pn, texto, titulo=None: (app.ya.append(texto), app.RESP_YA.pop(0) if app.RESP_YA else "saltar")[1]
    app.salio = []; app.RESP_SALIO = []
    app._preguntar_salio = lambda pn, texto: (app.salio.append(texto), app.RESP_SALIO.pop(0) if app.RESP_SALIO else None)[1]
    app.codigos = []; app.RESP_COD = []
    app._pedir_codigo_supervisor = lambda oid, motivo, error="": (app.codigos.append((oid, motivo, error)),
                                                                  app.RESP_COD.pop(0) if app.RESP_COD else None)[1]
    app.avisos = []
    app._avisar_no_imprime = lambda *a: app.avisos.append(("no_imprime",) + a)
    app._avisar_sin_reimpresion = lambda *a: app.avisos.append(("sin_reimpresion",) + a)
    app.errores = []
    app._mostrar_error_con_reintento = lambda titulo, mensaje, callback_reintentar=None, **k: app.errores.append((titulo, callback_reintentar))
    app._unidades_ml_del_envio = lambda d: None
    app.eventos = []
    app._resetear_lote_completo = lambda: (app.eventos.append("reset"), app.pedidos.clear())
    app._switch_tab = lambda n: app.eventos.append("tab:" + n)
    app._ml_refresh_pedidos_silencioso = lambda: app.eventos.append("refresh")
    app.tanda = []
    app._cerrar_paquete_tanda = lambda pn, impreso=True: app.tanda.append((pn, impreso))
    for m in ("_mostrar_placeholder_visor", "limpiar_vista_previa", "_guardar_sesion", "_dibujar_fase1", "_dibujar_fase2",
              "_exportar_estado_movil", "_subir_a_nube_async", "_predescargar_etiquetas_fase2", "_refrescar_barra_operacion",
              "_actualizar_btn_agregar", "_revisar_pedidos_listos", "_actualizar_badge_cola", "_programar_sondeo", "_ml_filtrar",
              "saltar_sku_actual", "abrir_configuracion", "_reset_sync_local", "_actualizar_pulso_operativo"):
        setattr(app, m, lambda *a, **k: None)
    app.actualizar_contador_global = lambda: sum(1 for d in app.pedidos.values() if not d.get("impreso") and not d.get("_impreso_local"))
    return app

def app_con_lote(ventas=(VENTAS[0], VENTAS[1]), url=URL, lote="LA"):
    app = nueva_app(url=url)
    for i, v in enumerate(ventas, 1): app.pedidos[i] = pedido_de(i, v)
    app._lote_id_local = lote; app.pedido_en_proceso = 1
    return app

def generar(app):
    app.pedidos = {}; INICIOS.clear(); DIALOGOS.clear()
    app._ml_generar_lote()
    oids = sorted(d["_order_id"] for d in app.pedidos.values())
    skus = dict(INICIOS[-1]["skus"]) if INICIOS else {}
    return oids, skus

def aviso_impresa(oid):
    return [r for r in pedidos_srv("POST", "/api/fase2/marcar-impresa/" + oid)]

# ═════════════════════════════════════════════════════════════════════════════
print("0) versión y una sola URL de servidor")
check("APP_VERSION >= 4.1.40", tuple(map(int, A.APP_VERSION.split("."))) >= (4, 1, 40), A.APP_VERSION)
app = nueva_app()
check("_url_servidor usa la config servidor_nube", app._url_servidor() == URL, app._url_servidor())
app.config = {}
check("…y sin config, RAILWAY_URL", app._url_servidor() == A.RAILWAY_URL.rstrip("/"))
app = nueva_app()
SRV["req"].clear(); app._consultar_impresa_servidor({"order_id": "123", "shipping_id": "S9"})
g = pedidos_srv("GET", "/api/pedidos/impreso/123")
check("el control va al servidor de la config, con ?ship=", g and g[0][3].get("ship") == ["S9"], g)
check("X-Client-Version también al host de servidor_nube (distinto de RAILWAY_URL)",
      g and g[0][2].get("x-client-version") == A.APP_VERSION and A.RAILWAY_URL.rstrip("/") != URL, g and g[0][2])
check("…con la clave de la config (el gancho no agrega credenciales a otros hosts)", g and g[0][2].get("x-api-key") == "k-prueba")
h = {k.lower() for k, _ in urllib.request.Request("https://ejemplo.com/x").header_items()}
check("un host ajeno no recibe ni versión ni credenciales", not h & {"x-api-key", "x-client-version"}, h)

# ═════════════════════════════════════════════════════════════════════════════
print("1) registro local v2: venta + envío + órdenes, 7 días, formato viejo")
carpeta("r1"); app = nueva_app()
app._registrar_impresa_local({"order_id": OID, "shipping_id": "SHIP1", "_orders_agrupadas": [OID, "2000019754027349"]}, "ok")
check("coincide por venta", app._ya_impresa_por_logibot({"order_id": OID}))
check("mismo envío con una venta que no estaba en la etiqueta → «grupo cambió», no 'ya impresa'",
      not app._ya_impresa_por_logibot({"order_id": "999", "shipping_id": "SHIP1"})
      and (app._grupo_cambio_info({"order_id": "999", "shipping_id": "SHIP1"}) or {}).get("nuevas") == ["999"])
check("coincide por una orden hermana del grupo", app._ya_impresa_por_logibot({"order_id": "2000019754027349"}))
check("pedido del lote con la principal cambiada (_orders)",
      app._ya_impresa_por_logibot({"_order_id": "2000019754027349", "_shipping_id": "SHIP1", "_orders": ["2000019754027349", OID]}))
check("otra venta de otro envío no", not app._ya_impresa_por_logibot({"order_id": "123", "shipping_id": "OTRO"}))
d = json.load(open(os.path.join(DIR["v"], "impresas_recientes.json"), encoding="utf-8"))
check("archivo v2 con envío y órdenes", d.get("v") == 2 and d["registros"][OID]["ship"] == "SHIP1"
      and d["registros"][OID]["orders"] == [OID, "2000019754027349"] and d["registros"][OID]["estado"] == "ok", d)
check("sobrevive a reabrir la app (por envío)", nueva_app()._ya_impresa_por_logibot({"shipping_id": "SHIP1"}))
carpeta("r1_viejo")
json.dump({"2000000000000001": time.time() - 3600, "2000000000000002": time.time() - 8 * 86400},
          open(os.path.join(DIR["v"], "impresas_recientes.json"), "w"))
app = nueva_app()
check("lee el formato viejo de la 4.1.39 {venta: epoch}", app._ya_impresa_por_logibot({"order_id": "2000000000000001"}))
check("…y lo de hace 8 días ya no cuenta (7 días)", not app._ya_impresa_por_logibot({"order_id": "2000000000000002"}))
app._registrar_impresa_local({"order_id": "I1", "shipping_id": "SI"}, "intento")
check("'intento' (mandada sin confirmar) no es 'ya impresa'…", not app._ya_impresa_por_logibot({"order_id": "I1"}))
check("…pero la lista la muestra 'enviada HH:MM sin confirmar'", "enviada" in app._texto_sin_confirmar({"shipping_id": "SI"})
      and "sin confirmar" in app._texto_sin_confirmar({"shipping_id": "SI"}), app._texto_sin_confirmar({"shipping_id": "SI"}))
app._registrar_impresa_local({"order_id": "I1", "shipping_id": "SI"}, "ok")
check("intento → ok: ya impresa", app._ya_impresa_por_logibot({"order_id": "I1"}))
app._registrar_impresa_local({"order_id": "I1", "shipping_id": "SI"}, "intento")
check("un 'ok' nunca baja a 'intento' (reimpresión)", app._impresa_local_info({"order_id": "I1"})["estado"] == "ok")
d2 = json.load(open(os.path.join(DIR["v"], "impresas_recientes.json"), encoding="utf-8"))
check("al guardar se pasa todo a v2 y se borra lo vencido", d2.get("v") == 2 and "2000000000000002" not in d2["registros"]
      and d2["registros"]["2000000000000001"]["estado"] == "ok", d2)
ts = time.time() - 300
conf = venta("2000019799000001", "Z", impreso=True, substatus="printed", impreso_logibot=ts, impreso_estado="confirmada", impreso_por="pedro")
entr = venta("2000019799000002", "Z", impreso_logibot=ts, impreso_estado="entregada", impreso_por="pedro")
check("servidor: confirmada = ya impresa y fuera de la lista", app._ya_impresa_por_logibot(conf) and not app._ml_en_scope(conf, "flex", True))
check("servidor 4.1.39 (solo impreso_logibot) = ya impresa", app._ya_impresa_por_logibot(venta("2000019799000003", "Z", impreso_logibot=ts)))
check("servidor: entregada NO bloquea ni se oculta", not app._ya_impresa_por_logibot(entr) and app._ml_en_scope(entr, "flex", True))
check("…y se ve '🖨 enviada HH:MM sin confirmar'", app._texto_sin_confirmar(entr) == f"🖨 enviada {app._hora_uy(ts)} sin confirmar",
      app._texto_sin_confirmar(entr))

# ═════════════════════════════════════════════════════════════════════════════
print("2) lote: sin ya impresas (grupo entero) y verificación ANTES de sumar SKUs")
carpeta("l1"); srv_reset()
app = nueva_app(); app._registrar_impresa_local(dict(VENTAS[0]), "ok")
oids, skus = generar(app)
check("registro local: la venta queda afuera y su SKU no suma", OID not in oids and len(oids) == 4 and "2557" not in skus, (oids, skus))
X1, X2 = venta("2000019760000001", "Q1", ship="SX"), venta("2000019760000002", "Q2", ship="SX")
carpeta("l2"); app = nueva_app(VENTAS + [X1, X2]); app._registrar_impresa_local(dict(X2), "ok")
oids, skus = generar(app)
check("registro local de una orden del envío → la hermana tampoco entra (coincide por envío)",
      X1["order_id"] not in oids and "Q1" not in skus and len(oids) == 5, (oids, skus))
carpeta("l2b")
X2c = dict(X2, impreso=True, substatus="printed", impreso_logibot=time.time(), impreso_estado="confirmada")
app = nueva_app(VENTAS + [X1, X2c]); app.config["servidor_nube"] = MUERTO
oids, skus = generar(app)
check("servidor marca impresa UNA orden del envío → el envío ENTERO afuera (la hermana no entra sola)",
      X1["order_id"] not in oids and "Q1" not in skus and len(oids) == 5, (oids, skus))
check("…y queda en el log [LOTE] excluidas ya impresas", any("[LOTE] excluidas ya impresas" in l and X1["order_id"] in l for l in app.log), app.log[-3:])
carpeta("l3"); srv_reset(); registrar_srv(OID, SHIP)
app = nueva_app(); oids, skus = generar(app)
check("verificación: el servidor la tiene impresa → afuera, sin sumar sus SKUs ni métricas",
      OID not in oids and "2557" not in skus and sum(skus.values()) == 4, (oids, skus))
v = pedidos_srv("POST", "/api/pedidos/verificar-ahora")
check("…se mandan los grupos por envío", v and any(g.get("shipping_id") == SHIP for g in v[-1][3].get("grupos", [])), v and v[-1][3])
check("…se avisa y queda en el log", any(x[0] == "showwarning" for x in DIALOGOS) and any("[VERIFICAR] excluida #" + OID in l for l in app.log))
srv_reset(verif_fallas=1); registrar_srv(OID, SHIP)
app = nueva_app(); oids, skus = generar(app)
check("verificación con 1 falla: reintenta y excluye igual", OID not in oids and len(pedidos_srv("POST", "/api/pedidos/verificar-ahora")) == 2,
      len(pedidos_srv("POST", "/api/pedidos/verificar-ahora")))
srv_reset(caido={"verificar"})
app = nueva_app(); oids, skus = generar(app)
check("verificación caída: reintenta una vez y sigue (el lote se arma)", len(oids) == 5 and len(pedidos_srv("POST", "/api/pedidos/verificar-ahora")) == 2)
check("…log [VERIFICAR] sin respuesta — el candado al imprimir lo controla",
      any("[VERIFICAR] sin respuesta — el candado al imprimir lo controla" in l for l in app.log), app.log[-2:])
carpeta("l4"); srv_reset()
Y1, Y2 = venta("2000019761000001", "W1", ship="SY"), venta("2000019761000002", "W2", ship="SY")
app = nueva_app(VENTAS + [Y1, Y2]); app.fase_actual = 1
app.pedidos = {1: pedido_de(1, VENTAS[1])}
app._registrar_impresa_local(dict(Y2), "ok")
cand = [c["order_id"] for c in app._ml_candidatos_agregar()]
check("Agregar al lote: un envío con una orden impresa no se ofrece", Y1["order_id"] not in cand and OID in cand, cand)

# ═════════════════════════════════════════════════════════════════════════════
print("3) al imprimir")
carpeta("i1"); srv_reset()
app = app_con_lote(); app._registrar_impresa_local(app.pedidos[1], "ok")
app._imprimir_automatico(1)
check("registro local → ventana propia, [Saltar] por defecto: no imprime ni descarga",
      app.impresiones == [] and len(app.ya) == 1 and not pedidos_srv("GET", "/guardada"), (app.impresiones, app.ya))
check("…la venta queda saltada y la decisión en el log", app.pedidos[1]["_impreso_local"]
      and any(l.startswith("[YA-IMPRESA] #" + OID) and "decisión: saltar" in l for l in app.log), app.log)
app = app_con_lote(); app._registrar_impresa_local(app.pedidos[1], "ok"); app._modo_empaque_pn = 1
app._imprimir_automatico(1)
check("…en la tanda: cierra el paquete sin contarlo como impreso", app.tanda == [(1, False)], app.tanda)

carpeta("i2"); srv_reset(caido={"impreso"})
app = app_con_lote(); app._imprimir_automatico(1)
g = pedidos_srv("GET", "/guardada")
check("control remoto caído: llega igual a /guardada e imprime", app.impresiones == [PDF_ETIQ] and len(g) == 1, len(app.impresiones))
check("…con X-Lote-Id del lote", g and g[0][2].get("x-lote-id") == "LA", g and g[0][2])
check("…y lo deja en el log", any("[ANTI-DUP] #" + OID in l and "no contestó" in l for l in app.log))
check("…venta hecha y registro local ok", app.pedidos[1]["impreso"] and app._impresa_local_info({"order_id": OID})["estado"] == "ok")
esperar(lambda: aviso_impresa(OID))
av = aviso_impresa(OID)
check("aviso al servidor con envío, órdenes y lote", av and av[0][3].get("shipping_id") == SHIP and av[0][3].get("orders") == [OID]
      and av[0][3].get("lote_id") == "LA", av and av[0][3])

carpeta("i3"); srv_reset(caido={"impreso"}); registrar_srv(OID, SHIP, hora="16:54", usuario="pedro")
app = app_con_lote(); app._imprimir_automatico(1)
check("header X-Logibot-Ya-Impresa: NO imprime la hoja de aviso", app.impresiones == [] and app.avisos and app.avisos[0][0] == "no_imprime")
check("…la venta queda hecha y en el registro local", app.pedidos[1]["impreso"] and app._ya_impresa_por_logibot({"order_id": OID}))
check("…log [NO-IMPRIME] #venta ya impresa HH:MM por X (servidor)",
      any(l == f"[NO-IMPRIME] #{OID} ya impresa 16:54 por pedro (servidor)" for l in app.log), app.log)
check("…sin avisar de nuevo al servidor", not esperar(lambda: aviso_impresa(OID), 0.5))

carpeta("i4"); srv_reset(); registrar_srv(OID, SHIP, hora="16:54", usuario="pedro")
app = app_con_lote(); app._imprimir_automatico(1)
check("el servidor dice impresa → ventana [Saltar] (no descarga)", app.impresiones == [] and app.ya and "16:54 por pedro" in app.ya[0]
      and not pedidos_srv("GET", "/guardada"), app.ya)
check("…y queda en el registro local", app._ya_impresa_por_logibot({"order_id": OID}))

carpeta("i5"); srv_reset(); registrar_srv(OID, SHIP)
app = app_con_lote(); app.RESP_YA = ["reimprimir"]; app.RESP_COD = [("1111", "x"), ("9999", "caja rota")]
app._imprimir_automatico(1)
g = pedidos_srv("GET", "/guardada")
check("Reimprimir con supervisor: código malo → lo vuelve a pedir; bueno → imprime la etiqueta real",
      app.impresiones == [PDF_ETIQ] and len(app.codigos) == 2 and "incorrecto" in app.codigos[1][2], (app.codigos, len(app.impresiones)))
check("…/guardada con X-Reimpresion-Token", g and g[-1][2].get("x-reimpresion-token"), g and g[-1][2])
check("…log [REIMPRIME] #venta motivo usuario", any(l == f"[REIMPRIME] #{OID} caja rota francisco" for l in app.log), app.log)
r = pedidos_srv("POST", "/reimpresion")
check("…POST /reimpresion con código, motivo, lote y usuario", r and r[-1][3] == {"codigo": "9999", "motivo": "caja rota", "lote_id": "LA",
      "usuario": "francisco"}, r and r[-1][3])

carpeta("i6"); srv_reset()
app = app_con_lote(url=MUERTO); app._registrar_impresa_local(app.pedidos[1], "ok")
app.RESP_YA = ["reimprimir"]; app.RESP_COD = [("1234", "x")]
app._imprimir_automatico(1)
check("sin servidor no hay reimpresión (ni con 1234): no imprime y avisa", app.impresiones == [] and app.avisos
      and app.avisos[0][0] == "sin_reimpresion" and app.pedidos[1]["_impreso_local"], (app.impresiones, app.avisos))

carpeta("i7"); srv_reset()
app = app_con_lote(); app._registrar_impresa_local(app.pedidos[1], "intento")
app._imprimir_automatico(1)
check("'intento' sin 'ok' → etiqueta dudosa: pregunta, no imprime", app.salio and app.impresiones == [] and not app.pedidos[1]["impreso"])
app.RESP_SALIO = ["salio"]; app._imprimir_automatico(1)
check("…'Salió bien' → hecha, ok local, sin imprimir de nuevo", app.pedidos[1]["impreso"] and app.impresiones == []
      and app._impresa_local_info({"order_id": OID})["estado"] == "ok")

carpeta("i8"); srv_reset()
app = app_con_lote(); app.RES = ["incierto", "ok"]; app.RESP_SALIO = ["no_salio"]; app.RESP_COD = [("9999", "no salió")]
app._imprimir_automatico(1)
check("impresora 'incierto' → '¿salió?', sin Reintentar automático", app.salio and "Revisá la impresora" in app.salio[0] and not app.errores)
check("…'No salió' → supervisor → se reimprime una vez", len(app.impresiones) == 2 and app.pedidos[1]["impreso"], len(app.impresiones))
check("…log [IMPR-INCIERTO]", any(l.startswith("[IMPR-INCIERTO] #" + OID) for l in app.log))
carpeta("i8b"); srv_reset()
app = app_con_lote(); app.RES = ["incierto"]; app.RESP_SALIO = ["salio"]
app._imprimir_automatico(1)
check("'incierto' + 'Salió bien' → una sola impresión, hecha y avisada", len(app.impresiones) == 1 and app.pedidos[1]["impreso"]
      and esperar(lambda: aviso_impresa(OID)))
carpeta("i8c"); srv_reset()
app = app_con_lote(); app.RES = ["incierto"]; app.RESP_SALIO = [None]
app._imprimir_automatico(1)
check("'incierto' sin decidir → queda dudosa (registro 'intento'), no hecha", not app.pedidos[1]["impreso"]
      and app._impresa_local_info({"order_id": OID}, estados=("intento",)) is not None)

carpeta("i9"); srv_reset()
app = app_con_lote(); app.RES = ["fallo"]
app._imprimir_automatico(1)
check("impresora falló seguro → registro 'fallo' y Reintentar", app.errores and
      app._impresa_local_info({"order_id": OID}, estados=("fallo",)) is not None and not app.pedidos[1]["impreso"])
check("…el servidor la tiene 'entregada' (se descargó)", SRV["reg"].get(OID, {}).get("estado") == "entregada")
app.errores[0][1]()
check("…Reintentar del mismo lote imprime sin pedir supervisor", len(app.impresiones) == 2 and app.pedidos[1]["impreso"] and not app.ya,
      (len(app.impresiones), app.ya))

carpeta("i10"); srv_reset(); registrar_srv(OID, SHIP, estado="entregada", lote="LZ", hora="16:54", usuario="pedro")
app = app_con_lote(); app._imprimir_automatico(1)
check("entregada sin confirmar de OTRO lote → ventana, solo con supervisor", app.impresiones == [] and app.ya and "nadie confirmó" in app.ya[0], app.ya)

carpeta("i11"); srv_reset()
app = app_con_lote(); app._unidades_ml_del_envio = lambda d: 99; RESP["askyesno"] = False
app._imprimir_automatico(1); RESP["askyesno"] = True
check("envío incompleto: la decisión queda en el log", app.impresiones == [] and any(l.startswith("[ENVIO] #" + OID) and "decisión: no imprimir" in l
      for l in app.log), app.log)

carpeta("i12"); srv_reset()
app = app_con_lote(ventas=(VENTAS[0], VENTAS[1])); app.pedidos[2]["impreso"] = True        # la otra la imprimió otra PC
app._imprimir_automatico(1)
check("cierre del lote: reset → pestaña Pedidos ML → refresco de la lista", app.eventos == ["reset", "tab:ml", "refresh"], app.eventos)
check("…todo lo impreso del lote queda en el registro local (también lo de otra PC)",
      nueva_app()._ya_impresa_por_logibot({"order_id": VENTAS[1]["order_id"]}) and nueva_app()._ya_impresa_por_logibot({"order_id": OID}))

# ═════════════════════════════════════════════════════════════════════════════
print("4) al reabrir la sesión")
carpeta("s1"); srv_reset()
app = nueva_app()
app._registrar_impresa_local(pedido_de(1, VENTAS[0]), "ok"); app._registrar_impresa_local(pedido_de(2, VENTAS[1]), "intento")
ses = {"pedidos": {str(i): pedido_de(i, v) for i, v in enumerate(VENTAS[:3], 1)}, "lote_id": "LA", "fase": 2, "canal": "flex", "colecta_global": {}}
app = nueva_app(); app._restaurar_sesion(ses)
check("lo impreso ('ok') queda hecho y en el log [SESION] ya impresa", app.pedidos[1]["impreso"] and not app.pedidos[3]["impreso"]
      and any(l.startswith("[SESION] ya impresa #" + OID) for l in app.log), app.log)
dud = [p for p in app.root.pend if p[0] == 800]
check("lo que quedó en 'intento' → etiqueta dudosa (programada)", dud and not app.pedidos[2]["impreso"])
if dud: dud[0][1](*dud[0][2])
check("…pregunta si salió, sin imprimir", app.salio and "Al cerrarse" in app.salio[0] and app.impresiones == [], app.salio)

# ═════════════════════════════════════════════════════════════════════════════
print("5) botón «🏷 Imprimir» de la fila")
carpeta("f1"); srv_reset()
V2 = VENTAS[1]["order_id"]
app = nueva_app(); app.RESP_COD = [("9999", "impresión desde Pedidos ML")]
app._imprimir_etiqueta_con_clave(V2)
check("pide supervisor validado por el servidor e imprime", esperar(lambda: app.impresiones == [PDF_ETIQ]), len(app.impresiones))
f = pedidos_srv("POST", "/api/etiqueta/" + V2)
check("…POST /api/etiqueta con X-Logibot-Imprime: fila y el token", f and f[0][2].get("x-logibot-imprime") == "fila"
      and f[0][2].get("x-reimpresion-token"), f and f[0][2])
esperar(lambda: aviso_impresa(V2) and any("(fila)" in l for l in app.log))
check("…registra local (fuente fila), avisa al servidor y log [IMPRIME] #venta (fila)",
      (app._impresa_local_info({"order_id": V2}) or {}).get("fuente") == "fila" and aviso_impresa(V2)
      and aviso_impresa(V2)[0][3].get("lote_id") == "" and f"[IMPRIME] #{V2} (fila)" in app.log, app.log)
app.RESP_COD = [None]; app._imprimir_etiqueta_con_clave(V2)
check("…la segunda vez el motivo dice 'ya impresa'", "ya impresa" in app.codigos[-1][1], app.codigos[-1])
app = nueva_app(url=MUERTO); app.RESP_COD = [("1234", "x")]
app._imprimir_etiqueta_con_clave(VENTAS[2]["order_id"]); time.sleep(0.3)
check("sin servidor: no imprime (ya no hay código 1234 de respaldo)", app.impresiones == [] and app.avisos and app.avisos[0][0] == "sin_reimpresion")
carpeta("f2"); srv_reset()
app = nueva_app(); app.RESP_COD = [("9999", "m")]; app.RES = ["incierto"]; app.RESP_SALIO = ["salio"]
app._imprimir_etiqueta_con_clave(VENTAS[3]["order_id"])
check("fila 'incierto' → '¿salió?' → Salió bien queda registrada", esperar(lambda: (app._impresa_local_info({"order_id": VENTAS[3]["order_id"]})
      or {}).get("estado") == "ok") and len(app.impresiones) == 1)

# ═════════════════════════════════════════════════════════════════════════════
print("6) la ventana real de 'ya impresa' toma Saltar por defecto")
TK.deiconify(); TK.geometry("1x1+0+0"); TK.update()
app = app_con_lote(); app.root = TK
real = A.AsistenteDepositoApp._preguntar_ya_impresa.__get__(app)
def probar(accion, intentos=3):
    for _ in range(intentos):
        res = _probar(accion)
        if "w" in res:            # la acción de la prueba llegó a ESTA ventana (no la cerró una tecla ajena)
            return res
    return res
def _probar(accion):
    res = {}
    def f():
        if "v" in res:          # esa ventana ya se cerró: no tocar la de la próxima vuelta
            return
        w = getattr(app, "_ventana_ya_impresa", None)
        try:
            res["w"] = w
            res["foco"] = str(w.tk.call("focus", "-lastfor", w._w)); res["boton"] = str(w._btn_saltar); res["reimp"] = str(w._btn_reimprimir)
            res["defecto"] = (w._defecto, str(w._btn_saltar.cget("default")))
            w.deiconify(); w.lift(); w._btn_saltar.focus_force(); w.update()
            accion(w)
        except Exception as e:
            res["error"] = repr(e)
    def cortar():
        w = res.get("w")
        if w is not None and w.winfo_exists():
            res["colgada"] = True; w.destroy()
    TK.after(300, f); TK.after(4000, cortar)
    app._ventana_ya_impresa = None
    res["v"] = real(1, "La etiqueta ya fue impresa (prueba)")
    return res
r1 = probar(lambda w: w._btn_saltar.event_generate("<Return>"))
check("Enter = Saltar", r1.get("v") == "saltar" and not r1.get("colgada"), r1)
# el foco real depende de que Windows le dé el teclado a la app (si otra ventana del escritorio lo tiene, queda en la
# ventana): en los dos casos Enter va a la ventana y es Saltar; lo que nunca puede tener el foco es [Reimprimir]
check("…[Saltar] es el botón por defecto y el foco nunca arranca en [Reimprimir]", r1.get("defecto") == ("saltar", "active")
      and r1.get("foco") in (r1.get("boton"), str(r1.get("w"))) and r1.get("foco") != r1.get("reimp"), r1)
r2 = probar(lambda w: w._btn_saltar.event_generate("<Escape>"))
check("Escape = Saltar", r2.get("v") == "saltar" and not r2.get("colgada"), r2)
r3 = probar(lambda w: w._btn_reimprimir.invoke())
check("[Reimprimir con supervisor] hay que tocarlo a propósito", r3.get("v") == "reimprimir" and not r3.get("colgada"), r3)
r4 = probar(lambda w: (w.__setattr__("_proto", str(w.protocol("WM_DELETE_WINDOW"))), w._al_cerrar()))
check("cerrar la ventana (X) = Saltar", r4.get("v") == "saltar" and not r4.get("colgada") and r4.get("w")._proto, r4)
TK.withdraw()

# ═════════════════════════════════════════════════════════════════════════════
print("7) cascada de impresión con win32ui simulado")
import PIL
FAKE = {"cfg": {}, "dc": None, "shell": []}
class FakeDC:
    def __init__(self): self.llamadas = []
    def _paso(self, n):
        self.llamadas.append(n)
        if n in FAKE["cfg"].get("fallan", ()): raise RuntimeError(n + " falló")
    def CreatePrinterDC(self, imp): self._paso("CreatePrinterDC")
    def GetDeviceCaps(self, i): return {8: 800, 10: 1200, 88: 203, 90: 203, 110: 800, 111: 1200}.get(i, 0)
    def StartDoc(self, n): self._paso("StartDoc")
    def StartPage(self): self._paso("StartPage")
    def EndPage(self): self._paso("EndPage")
    def EndDoc(self): self._paso("EndDoc")
    def AbortDoc(self): self._paso("AbortDoc")
    def DeleteDC(self): self._paso("DeleteDC")
    def GetHandleOutput(self): return 0
def _create_dc():
    if "CreateDC" in FAKE["cfg"].get("fallan", ()): raise RuntimeError("CreateDC falló")
    FAKE["dc"] = FakeDC(); return FAKE["dc"]
m_ui = types.ModuleType("win32ui"); m_ui.CreateDC = _create_dc
m_pr = types.ModuleType("win32print")
m_api = types.ModuleType("win32api")
def _shell(*a):
    FAKE["shell"].append(a)
    if FAKE["cfg"].get("shell_falla"): raise RuntimeError("ShellExecute falló")
m_api.ShellExecute = _shell
class _Dib:
    def __init__(self, img): pass
    def draw(self, h, box): FAKE["dc"]._paso("draw")
m_iw = types.ModuleType("PIL.ImageWin"); m_iw.Dib = _Dib
_guardados = {k: sys.modules.get(k) for k in ("win32ui", "win32print", "win32api", "PIL.ImageWin")}
_iw_attr = getattr(PIL, "ImageWin", None)
sys.modules.update({"win32ui": m_ui, "win32print": m_pr, "win32api": m_api, "PIL.ImageWin": m_iw}); PIL.ImageWin = m_iw
_run, _exists, _recortar = subprocess.run, os.path.exists, A.recortar_pdf_a_contenido
SUM = {"hay": True, "run": "ok", "llamadas": []}; PS = {"v": False, "llamadas": []}
class _R:
    def __init__(self, c): self.returncode = c; self.stderr = b""
def _fake_run(cmd, *a, **k):
    SUM["llamadas"].append(cmd)
    if SUM["run"] == "timeout": raise subprocess.TimeoutExpired(cmd, 30)
    return _R(0 if SUM["run"] == "ok" else 1)
subprocess.run = _fake_run
os.path.exists = lambda p: SUM["hay"] if "SumatraPDF" in str(p) else _exists(p)
A.recortar_pdf_a_contenido = lambda r: r
RUTA = os.path.join(RAIZ, "etiqueta_prueba.pdf"); open(RUTA, "wb").write(PDF_ETIQ)
def cascada(fallan=(), hay_sumatra=True, run="ok", ps=False, shell_falla=False):
    FAKE.update(cfg={"fallan": set(fallan), "shell_falla": shell_falla}, dc=None, shell=[])
    SUM.update(hay=hay_sumatra, run=run, llamadas=[]); PS.update(v=ps, llamadas=[])
    a = nueva_app(); del a._imprimir_pdf
    a._renderizar_pagina_imagen = lambda r, *x, **k: Image.new("RGB", (100, 150), "white")
    a._verificar_no_blanca = lambda *x, **k: None
    def _ps(script, timeout=45):
        PS["llamadas"].append(1)
        if PS["v"] == "timeout": raise subprocess.TimeoutExpired("powershell", timeout)
        return PS["v"]
    a._ps_encoded = _ps
    res = a._imprimir_pdf(RUTA, "PRUEBA")
    return res, a, (FAKE["dc"].llamadas if FAKE["dc"] else [])
try:
    res, a, ll = cascada()
    check("M0 normal → ok (StartDoc…EndDoc, DeleteDC) sin otro método", res == "ok" and ll[-3:] == ["EndPage", "EndDoc", "DeleteDC"]
          and not SUM["llamadas"], (res, ll))
    res, a, ll = cascada(fallan={"draw", "AbortDoc"})
    check("StartDoc + excepción y AbortDoc falla → INCIERTO, M1 no se llama", res == "incierto" and not SUM["llamadas"] and not PS["llamadas"], (res, ll))
    res, a, ll = cascada(fallan={"EndDoc"})
    check("falla en EndDoc (página ya en la cola) → INCIERTO, M1 no se llama", res == "incierto" and not SUM["llamadas"], (res, ll))
    res, a, ll = cascada(fallan={"draw"})
    check("falla antes de cerrar la página con AbortDoc ok → trabajo cancelado y sigue M1", res == "ok" and "AbortDoc" in ll
          and len(SUM["llamadas"]) == 1 and any("trabajo cancelado" in l for l in a.log), (res, ll, a.log))
    res, a, ll = cascada(fallan={"DeleteDC"})
    check("DeleteDC falla después de EndDoc → OK", res == "ok" and not SUM["llamadas"] and any("ya se mandó: OK" in l for l in a.log), (res, a.log))
    res, a, ll = cascada(fallan={"StartDoc"}, run="timeout")
    check("StartDoc falla (sin trabajo) → M1; Sumatra se pasa de tiempo → INCIERTO y M2 no se llama",
          res == "incierto" and len(SUM["llamadas"]) == 1 and not PS["llamadas"], (res, SUM["llamadas"], PS["llamadas"]))
    res, a, ll = cascada(fallan={"CreateDC"}, hay_sumatra=False, ps="timeout")
    check("M2 se pasa de tiempo → INCIERTO y M3 no se llama", res == "incierto" and not FAKE["shell"], (res, FAKE["shell"]))
    res, a, ll = cascada(fallan={"CreateDC"}, hay_sumatra=False, ps=False, shell_falla=True)
    check("ningún método manda nada → fallo", res == "fallo", res)
    check("envoltorio bool: fallo → False", a._enviar_a_impresora(RUTA, "PRUEBA") is False)
    res, a, ll = cascada(fallan={"EndDoc"})
    check("envoltorio bool: incierto → True (no reimprimir)", a._enviar_a_impresora(RUTA, "PRUEBA") is True)
finally:
    subprocess.run, os.path.exists, A.recortar_pdf_a_contenido = _run, _exists, _recortar
    for k, v in _guardados.items():
        if v is None: sys.modules.pop(k, None)
        else: sys.modules[k] = v
    if _iw_attr is not None: PIL.ImageWin = _iw_attr
    elif hasattr(PIL, "ImageWin"): delattr(PIL, "ImageWin")

# ═════════════════════════════════════════════════════════════════════════════
print("8) INCIDENTE 24/11 de punta a punta: PC1 imprime #2000019754027348 en el lote LA → fin de lote → refresco →")
print("   lote nuevo de 5 que la incluye → queda afuera (cada capa sola, las demás apagadas)")
carpeta("pc1"); srv_reset()
pc1 = app_con_lote(ventas=(VENTAS[0],))
pc1._imprimir_automatico(1)
check("PC1 imprime la venta una vez en el lote LA", pc1.impresiones == [PDF_ETIQ] and pc1.pedidos == {} and "refresh" in pc1.eventos, pc1.eventos)
check("…el aviso llega al servidor (confirmada, con el envío)", esperar(lambda: SRV["reg"].get(OID, {}).get("estado") == "confirmada"
      and SRV["reg"][OID]["ship"] == SHIP), SRV["reg"].get(OID))
ML_REFRESCO = copy.deepcopy(VENTAS)          # el refresco de ML la trae otra vez 'ready_to_print' y sin marca
oids, skus = generar(nueva_app(ML_REFRESCO))
check("todas las capas: el lote nuevo tiene 4 y no la incluye", OID not in oids and len(oids) == 4 and "2557" not in skus, (oids, skus))
oids, skus = generar(nueva_app(ML_REFRESCO, url=MUERTO))
check("capa 1 sola (registro de la PC; servidor caído): afuera", OID not in oids and len(oids) == 4, oids)
carpeta("pc2")
check("segunda PC: su carpeta no tiene el registro de la PC1", nueva_app()._impresa_local_info({"order_id": OID}) is None
      and not os.path.exists(os.path.join(DIR["v"], "impresas_recientes.json")))
CONF = copy.deepcopy(VENTAS); CONF[0].update(impreso=True, substatus="printed", substatus_ml="ready_to_print",
                                             impreso_logibot=time.time() - 600, impreso_estado="confirmada", impreso_por="francisco")
oids, skus = generar(nueva_app(CONF, url=MUERTO))
check("PC2, capa S2 sola (la lista del servidor la marca; verificación caída): afuera", OID not in oids and len(oids) == 4, oids)
oids, skus = generar(nueva_app(ML_REFRESCO))
check("PC2, capa S3 sola (verificar-ahora; lista sin marca, sin registro local): afuera sin sumar sus 6 unidades",
      OID not in oids and len(oids) == 4 and "2557" not in skus, (oids, skus))
SRV["candado"] = False
p2 = app_con_lote(); p2._imprimir_automatico(1)
check("PC2, capa control al imprimir sola (/impreso; candado de /guardada apagado): no imprime", p2.impresiones == [] and p2.ya, p2.ya)
SRV["candado"] = True; SRV["caido"] = {"impreso"}; carpeta("pc2_c")      # sin el registro que dejó la capa anterior
p2 = app_con_lote(ventas=(VENTAS[0],)); p2._imprimir_automatico(1)
check("PC2, capa /guardada sola (control remoto caído): hoja de aviso → no imprime, venta hecha",
      p2.impresiones == [] and p2.pedidos == {} and any(l.startswith("[NO-IMPRIME] #" + OID) for l in p2.log), p2.log)
SRV["caido"] = set()
OTRA_P = "2000019754027350"                   # variante: el envío vuelve con OTRA venta principal
CAMB = [venta(OTRA_P, "2557", ship=SHIP, cant=6)] + copy.deepcopy(VENTAS[1:])
carpeta("pc1")
oids, skus = generar(nueva_app(CAMB, url=MUERTO))
check("principal cambiada, PC1 sin servidor: el registro por envío la deja afuera", OTRA_P not in oids and len(oids) == 4, oids)
carpeta("pc2_b")
oids, skus = generar(nueva_app(CAMB))
check("principal cambiada, PC2: el servidor la reconoce por el envío", OTRA_P not in oids and "2557" not in skus, (oids, skus))
p2 = nueva_app(CAMB, url=MUERTO); p2.pedidos = {1: pedido_de(1, CAMB[0])}; p2.pedido_en_proceso = 1
carpeta("pc1"); p2._impresas_loc = None
p2._imprimir_automatico(1)
check("principal cambiada al imprimir (PC1, sin servidor): el registro por envío la frena", p2.impresiones == [] and p2.ya, p2.ya)

print("9) una PC con 4.1.38 (sin registro local ni verificación): solo las capas del servidor")
class Vieja(Fake):
    def _ya_impresa_por_logibot(self, p): return False                  # 4.1.38 no tenía registro
    def _excluir_grupos_ya_impresos(self, g, u=None, log=True): return g, []
    def _verificar_grupos_servidor(self, g): return g, {}, False      # su verificar-ahora fallaba siempre
carpeta("pc_vieja")
oids, skus = generar(nueva_app(CONF, clase=Vieja))
check("4.1.38: la lista del servidor (substatus printed) la saca del lote", OID not in oids and len(oids) == 4, oids)
req = urllib.request.Request(URL + f"/api/etiqueta/{OID}/guardada", headers={"X-API-Key": "k-prueba"})
with urllib.request.urlopen(req, timeout=5) as r:
    cuerpo, cab = r.read(), r.headers.get("X-Logibot-Ya-Impresa")
check("4.1.38: /guardada (sin X-Lote-Id) le entrega la HOJA DE AVISO, no la etiqueta", cuerpo == PDF_AVISO and cab == "1")

# ═════════════════════════════════════════════════════════════════════════════
print("10) «grupo cambió»: envío ya impreso al que se le sumó una orden — se ve, no entra al lote, solo supervisor")
GA, GB = "2000019770000001", "2000019770000002"
def it_(sku, c=1): return {"sku": sku, "item_id": "MLU" + sku, "titulo": "P " + sku, "cantidad": c}
PG = venta(GA, "G1", ship="SG", _orders_agrupadas=[GA, GB]); PG["items"] = [it_("G1"), it_("G2")]
carpeta("g1"); srv_reset()
app = nueva_app([PG] + copy.deepcopy(VENTAS[1:3]))
app._registrar_impresa_local({"order_id": GA, "shipping_id": "SG"}, "ok")      # la etiqueta salió solo con GA
app.log.clear()
check("1) el envío con la orden nueva NO es 'ya impresa'…", not app._ya_impresa_por_logibot(PG))
gc = app._grupo_cambio_info(PG)
check("…es «grupo cambió» con la orden nueva", gc and gc["nuevas"] == [GB] and gc["ship"] == "SG", gc)
check("…el mismo envío sin orden nueva sigue siendo 'ya impresa'", app._ya_impresa_por_logibot({"order_id": GA, "shipping_id": "SG"}))
for _ in range(5):
    app._grupo_cambio_info(PG); app._ml_en_scope(PG, "flex", True)
gl = [l for l in app.log if l.startswith("[IMPRESAS] grupo cambió")]
check("4) log [IMPRESAS] grupo cambió #oid ship nuevas=[...] una sola vez por envío",
      gl == [f"[IMPRESAS] grupo cambió #{GA} SG nuevas=['{GB}']"], gl)
check("2) no es imprimible: _ml_en_scope False (no entra a Generar Lote / Agregar)", not app._ml_en_scope(PG, "flex", True)
      and not app._ml_en_scope(PG, "flex", False))
app.var_buscar_ml = Var(""); vistos = {}; del app._ml_filtrar          # la lista real (el doble la apagaba)
app._ml_render_pedidos = lambda peds, pend=None, imp=None: vistos.update(peds=[p["order_id"] for p in peds])
app._ml_filtrar()
check("…pero la lista la MUESTRA aparte (para revisar)", [p["order_id"] for p in app._ml_revisar] == [GA]
      and GA not in vistos.get("peds", []) and len(vistos.get("peds", [])) == 2, (app._ml_revisar, vistos))
del app._ml_render_pedidos
app.frame_ml = tk.Frame(TK); app.canvas_ml = W(); app._hacer_scrollable = lambda *a, **k: None
app._actualizar_label_seleccion = lambda: None
app._ml_filtrar()
def textos(w):
    out = []
    for c in w.winfo_children():
        try: out.append((c.winfo_class(), str(c.cget("text"))))
        except Exception: out.append((c.winfo_class(), ""))
        out.extend(textos(c))
    return out
tx = textos(app.frame_ml)
check("…la sección '⚠ REVISAR' se dibuja", any("REVISAR" in t for _, t in tx), tx[:6])
fila_txt = [t for _, t in tx if t.startswith("⚠ envío ya impreso")]
check("…la fila dice '⚠ envío ya impreso HH:MM + orden nueva — revisar (solo supervisor)'",
      fila_txt == [f"⚠ envío ya impreso {app._hora_uy(gc['ts'])} + orden nueva — revisar (solo supervisor)"], fila_txt)
filas = app.frame_ml.winfo_children()
idx = next((i for i, c in enumerate(filas) if fila_txt and any(t == fila_txt[0] for _, t in textos(c))), None)
check("…y esa fila no tiene casilla para tildarla al lote", idx is not None
      and not any(k == "Checkbutton" for k, _ in textos(filas[idx])), idx)
check("…las demás filas sí tienen casilla", sum(1 for k, _ in tx if k == "Checkbutton") == 2,
      sum(1 for k, _ in tx if k == "Checkbutton"))
oids, skus = generar(app)
check("…Generar Lote no la incluye ni suma sus SKUs", GA not in oids and "G1" not in skus and "G2" not in skus
      and len(oids) == 2, (oids, skus))
SEP_A, SEP_B = venta(GA, "G1", ship="SG"), venta(GB, "G2", ship="SG")      # el servidor mandó las órdenes sueltas
app2 = nueva_app([SEP_A, SEP_B] + copy.deepcopy(VENTAS[1:3])); app2.var_buscar_ml = Var(""); del app2._ml_filtrar
app2._ml_render_pedidos = lambda *a, **k: None; app2._ml_filtrar()
oids, skus = generar(app2)
check("órdenes sueltas: la nueva (GB) se ve para revisar y tampoco entra al lote", [p["order_id"] for p in app2._ml_revisar] == [GB]
      and GA not in oids and GB not in oids and "G2" not in skus, ([p["order_id"] for p in app2._ml_revisar], oids))
app2.fase_actual = 1; app2.pedidos = {1: pedido_de(1, VENTAS[1])}
cand = [c["order_id"] for c in app2._ml_candidatos_agregar()]
check("…ni se ofrece en Agregar al lote", GA not in cand and GB not in cand and VENTAS[2]["order_id"] in cand, cand)
PGL = pedido_de(1, PG); PGL["_orders"] = [GA, GB]
app = app_con_lote(); app.pedidos[1] = dict(PGL)
app._imprimir_automatico(1)
check("3) si igual llega a imprimir (otra PC, lote viejo): ventana 'ya impresa' que nombra la orden sumada, sin imprimir",
      app.impresiones == [] and app.ya and f"#{GB}" in app.ya[0] and "se le sumó" in app.ya[0], app.ya)
check("…[Saltar] por defecto (venta saltada, decisión en el log)", app.pedidos[1]["_impreso_local"]
      and any("grupo cambió" in l and "decisión: saltar" in l for l in app.log), app.log[-2:])
app = app_con_lote(); app.pedidos[1] = dict(PGL); app.RESP_YA = ["reimprimir"]; app.RESP_COD = [("9999", "se sumó una orden")]
app._imprimir_automatico(1)
check("…[Reimprimir con supervisor] imprime la etiqueta nueva", app.impresiones == [PDF_ETIQ] and app.pedidos[1]["impreso"],
      len(app.impresiones))
carpeta("g2"); srv_reset()
SRV["reg"][GA] = {"oid": GA, "ship": "SG", "orders": [GA], "estado": "grupo_cambio", "nuevas": [GB], "usuario": "pedro",
                  "hora": "16:54", "lote": "LA"}
app = app_con_lote(); app.pedidos[1] = dict(PGL)
app._imprimir_automatico(1)
check("otra PC sin registro: si el servidor responde estado 'grupo_cambio' → misma ventana", app.impresiones == [] and app.ya
      and f"#{GB}" in app.ya[0] and "16:54" in app.ya[0], app.ya)
PGS = dict(PG, impreso_estado="grupo_cambio", impreso_nuevas=[GB], impreso_logibot=time.time() - 60)
app = nueva_app([PGS])
check("…y si la lista del servidor la marca 'grupo_cambio': se ve aparte y no entra al lote",
      not app._ml_en_scope(PGS, "flex", True) and app._texto_grupo_cambio(PGS).startswith("⚠ envío ya impreso"))

print("11) el servidor bloquea también el envío que creció y el botón de fila (hoja de aviso)")
carpeta("g3"); srv_reset(caido={"impreso"})
SRV["reg"][GA] = {"oid": GA, "ship": "SG", "orders": [GA], "estado": "grupo_cambio", "nuevas": [GB], "usuario": "pedro",
                  "hora": "16:54", "lote": "LA"}
app = app_con_lote(); app.pedidos[1] = dict(PGL)
app._imprimir_automatico(1)
check("/guardada con X-Logibot-Grupo-Cambio: no imprime la hoja y NO da la venta por hecha", app.impresiones == []
      and not app.pedidos[1]["impreso"] and app.ya and "se le sumó" in app.ya[0], (app.impresiones, app.ya))
check("…no anota nada en el registro local (la orden nueva no queda tapada)", app._impresa_local_info(PGL) is None
      and any("[NO-IMPRIME] #" + GA in l and "orden nueva" in l for l in app.log), app.log[-3:])
app = app_con_lote(); app.pedidos[1] = dict(PGL); app.RESP_YA = ["reimprimir"]; app.RESP_COD = [("9999", "se sumó una orden")]
app._imprimir_automatico(1)
check("…con supervisor sale la etiqueta real", app.impresiones == [PDF_ETIQ] and app.pedidos[1]["impreso"], len(app.impresiones))
esperar(lambda: aviso_impresa(GA))
av = aviso_impresa(GA)
check("…y la confirmación manda TODAS las órdenes del envío", av and av[-1][3].get("orders") == [GA, GB], av and av[-1][3])
check("…el registro local queda con las dos (ya no es «grupo cambió»)", (app._impresa_local_info(PGL) or {}).get("orders") == [GA, GB]
      and app._grupo_cambio_info(PGL) is None and app._ya_impresa_por_logibot(PGL), app._impresa_local_info(PGL))
carpeta("f3"); srv_reset(tokens_vencidos=True); registrar_srv(VENTAS[2]["order_id"], VENTAS[2]["shipping_id"])
app = nueva_app(); app.RESP_COD = [("9999", "m")]
app._imprimir_etiqueta_con_clave(VENTAS[2]["order_id"])
check("botón de fila: si llega la hoja de aviso (token vencido) no imprime nada",
      esperar(lambda: any("[NO-IMPRIME] #" + VENTAS[2]["order_id"] + " (fila)" in l for l in app.log)) and app.impresiones == []
      and any(d[0] == "showwarning" for d in DIALOGOS), app.log[-2:])
check("…ni la anota como impresa", app._impresa_local_info({"order_id": VENTAS[2]["order_id"]}, estados=("ok", "intento")) is None)

srv.shutdown(); TK.destroy()
print(f"\nRESULTADO candado app: {ok} ok, {fa} fallas"); sys.exit(1 if fa else 0)
