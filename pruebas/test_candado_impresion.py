"""4.1.40 (servidor): que NUNCA se reimprima una etiqueta ya impresa (incidente 24/11/2026, venta #2000019754027348;
22/11, #2000019711473370). Registro de impresas por ENVÍO (v2), /api/pedidos y /estados la mandan 'printed',
verificar-ahora arreglado, /impreso por envío y grupo, /guardada con candado (hoja de aviso), /reimpresion con
código de supervisor y botón de fila registrado. Flask test_client + ML simulado + carpeta temporal.
Nada contra producción ni contra Mercado Libre."""
import os, sys, json, tempfile, time, io, logging
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, PICKING_API_KEY="everest2024", APP_SECRET_KEY="s" * 40, ML_APP_ID="x",
                  ML_SECRET_KEY="x", ML_API_URL="http://127.0.0.1:1")
os.environ.pop("GUARDADA_YA_IMPRESA", None)
sys.path.insert(0, REPO); os.chdir(REPO)
import server as S
from datetime import datetime, timedelta

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:260]))
    if c: ok += 1
    else: fa += 1

class Cap(logging.Handler):
    def __init__(self): super().__init__(); self.lineas = []
    def emit(self, r): self.lineas.append(r.getMessage())
cap = Cap(); S.logger.addHandler(cap); S.logger.setLevel(logging.DEBUG)
def hay_log(txt): return any(txt in l for l in cap.lineas)

# ── ML simulado: respuestas tipo requests.Response ────────────────────────────────────────────────
class R:
    def __init__(self, code, d=None): self.status_code, self._d = code, d
    def json(self):
        if self._d is None: raise ValueError("sin json")
        return self._d
ML = {}                      # shipping_id -> R | Exception | callable
llamadas_ml = []
def ml_stub(ruta, cuenta_id, params=None):
    llamadas_ml.append(ruta)
    ship = ruta.rsplit("/", 1)[-1]
    v = ML.get(ship, R(200, {"status": "ready_to_ship", "substatus": "ready_to_print", "logistic": {"type": "self_service"}}))
    if callable(v): v = v()
    if isinstance(v, Exception): raise v
    return v
S._ml_get_cuenta = ml_stub

def pdf_real(oid):
    from reportlab.pdfgen import canvas
    b = io.BytesIO(); c = canvas.Canvas(b); c.drawString(50, 700, f"ETIQUETA REAL MERCADO LIBRE {oid} " * 2); c.save()
    os.makedirs(S.ETIQUETAS_DIR, exist_ok=True)
    with open(os.path.join(S.ETIQUETAS_DIR, f"{oid}.pdf"), "wb") as f: f.write(b.getvalue())
    return b.getvalue()
def texto_pdf(b):
    from pypdf import PdfReader
    return "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(b)).pages)

def venta(oid, ship, sku="2557", orders=None, log="self_service", sub="ready_to_print"):
    d = {"order_id": oid, "shipping_id": ship, "_cuenta": "cuenta_2", "comprador": "B", "impreso": False,
         "logistica": log, "substatus": sub, "estado_envio": "ready_to_ship", "tipo": "flex",
         "fecha": "2026-11-24", "items": [{"sku": sku, "item_id": "MLU1", "titulo": "P", "cantidad": 6}]}
    if orders: d["_orders_agrupadas"] = list(orders)
    return d

S._cuentas["cuenta_2"] = {"access_token": "AT", "refresh_token": "RT", "expires_at": datetime.now() + timedelta(hours=5),
                          "user_id": "1", "nickname": "EVEREST"}
with open(S.CONFIG_APP_PATH, "w", encoding="utf-8") as f:
    json.dump({"codigo_supervisor": "9876"}, f)
C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
ID = {"usuario": "francisco", "cuenta_id": "cuenta_2", "canal": "flex"}
def lote(lid, colecta, pedidos=None):
    return {"fase": 1, "grupos": [{"pasillo": "P", "items": [{"sku": "2557", "nombre": "x", "req": 6, "pasillo": "P", "estanteria": ""}]}],
            "colecta": colecta, "colecta_completa": False, "total_skus": 1, "total_uds": 6, "pedidos": pedidos or {},
            "operario": "F", "lote_id": lid, **ID}
def pedidos():
    return {p["order_id"]: p for p in C.get("/api/pedidos", headers=K).get_json()["pedidos"]}
def estados():
    return {p["order_id"]: p for p in C.get("/api/pedidos/estados", headers=K).get_json()["pedidos"]}
def verificar(oids, grupos=None):
    body = {"order_ids": oids}
    if grupos is not None: body["grupos"] = grupos
    r = C.post("/api/pedidos/verificar-ahora", headers=K, json=body)
    return r.status_code, (r.get_json() or {})
def guardada(oid, h=None, q=""):
    return C.get(f"/api/etiqueta/{oid}/guardada{q}", headers=h if h is not None else K)
def reg_disco():
    with open(os.path.join(DATA, "impresas_logibot.json"), encoding="utf-8") as f:
        return json.load(f)

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("1) INCIDENTE EXACTO 24/11: LA → impresa → refresco ML 'ready_to_print' → lote LB")
OID, SHIP = "2000019754027348", "45123456789"
OTRA = "2000019755091350"
S._pedidos_ml[OID] = venta(OID, SHIP); S._pedidos_ml[OTRA] = venta(OTRA, "45000000001", "6986")
REAL = pdf_real(OID)
r = C.post("/api/subir_estado", headers=K, json=lote("LA", {"2557": 6},
           {"1": {"_order_id": OID, "_shipping_id": SHIP, "_orders": [OID], "_cuenta": "cuenta_2"}}))
check("subir lote LA", r.status_code == 200, r.status_code)
g = guardada(OID, dict(K, **{"X-Lote-Id": "LA", "X-Client-Version": "4.1.38"}))
check("1ª impresión: /guardada entrega la etiqueta real", g.status_code == 200 and g.data == REAL and not g.headers.get("X-Logibot-Ya-Impresa"))
check("…y la deja 'entregada' (con lote y versión)", (S._impresa_info(OID) or {}).get("estado") == "entregada"
      and (S._impresa_info(OID) or {}).get("lote_id") == "LA" and (S._impresa_info(OID) or {}).get("ver") == "4.1.38",
      S._impresa_info(OID))
check("log [GUARDADA] entrega", hay_log(f"[GUARDADA] entrega #{OID}"))
check("'entregada' NO oculta la venta (solo avisa)", pedidos()[OID].get("substatus") == "ready_to_print"
      and pedidos()[OID].get("impreso_estado") == "entregada" and not pedidos()[OID].get("impreso"), pedidos()[OID])
# la app 4.1.38 avisa SIN X-API-Key y con el body viejo
r = C.post(f"/api/fase2/marcar-impresa/{OID}", json=ID, headers={"X-Client-Version": "4.1.38"})
check("la PC avisa que la imprimió (body viejo, sin clave)", r.status_code == 200 and r.get_json().get("ok"), r.data[:200])
reg = S._impresa_info(OID) or {}
check("registro 'confirmada' con envío, órdenes y usuario resueltos", reg.get("estado") == "confirmada" and reg.get("ship") == SHIP
      and reg.get("orders") == [OID] and reg.get("usuario") == "francisco", reg)
check("…con la entrega anterior guardada (ts_entrega)", bool(reg.get("ts_entrega")), reg)
S._pedidos_ml[OID] = venta(OID, SHIP)                  # refresco de ML: llega de nuevo 'ready_to_print', impreso=False
r = C.post("/api/subir_estado", headers=K, json=lote("LB", {}))   # lote nuevo con colecta vacía
e = C.get("/api/estado?usuario=francisco&cuenta_id=cuenta_2&canal=flex", headers=K).get_json()
check("el lote nuevo vació su lista de impresas (como siempre)", OID not in (e.get("etiquetas_impresas") or []), e.get("etiquetas_impresas"))
p = pedidos()[OID]
check("/api/pedidos la manda 'printed' e impresa", p.get("impreso") is True and p.get("substatus") == "printed", p)
check("…con substatus_ml real, impreso_logibot, impreso_por y estado", p.get("substatus_ml") == "ready_to_print"
      and p.get("impreso_logibot") and p.get("impreso_por") == "francisco" and p.get("impreso_estado") == "confirmada", p)
check("…sin tocar _pedidos_ml en memoria", S._pedidos_ml[OID].get("substatus") == "ready_to_print"
      and S._pedidos_ml[OID].get("impreso") is False and "impreso_estado" not in S._pedidos_ml[OID], S._pedidos_ml[OID])
check("la otra venta sigue normal", pedidos()[OTRA].get("substatus") == "ready_to_print" and not pedidos()[OTRA].get("impreso_estado"))
es = estados()
check("/api/pedidos/estados también 'printed' (apps viejas la sacan en ≤45 s)", es[OID].get("impreso") is True
      and es[OID].get("substatus") == "printed" and es[OID].get("substatus_ml") == "ready_to_print"
      and es[OID].get("impreso_estado") == "confirmada", es[OID])
check("…la otra no", es[OTRA].get("impreso") is False and es[OTRA].get("substatus") == "ready_to_print", es[OTRA])
llamadas_ml.clear()
cod, d = verificar([OID, OTRA])
rv = d.get("resultados", {}).get(OID, {})
check("verificar-ahora responde (ya no AttributeError)", cod == 200 and d.get("ok"), d)
check("verificar-ahora: impresa por el registro", rv.get("existe") and rv.get("impreso") is True
      and rv.get("motivo", "").startswith("ya impresa por Logibot") and "(francisco)" in rv.get("motivo", ""), rv)
check("…sin consultar a ML para esa venta", not any(SHIP in x for x in llamadas_ml), llamadas_ml)
check("…la otra sí se consultó y está disponible", d["resultados"][OTRA].get("impreso") is False
      and d["resultados"][OTRA].get("disponible") is True, d["resultados"][OTRA])
check("log [VERIFICAR] excluida", hay_log(f"[VERIFICAR] excluida {OID}"))
ri = C.get(f"/api/pedidos/impreso/{OID}", headers=K).get_json()
check("/impreso: impresa (fuente logibot, estado, hora, usuario)", ri.get("impreso") is True and ri.get("fuente") == "logibot"
      and ri.get("estado") == "confirmada" and len(ri.get("hora") or "") == 5 and ri.get("usuario") == "francisco", ri)
g = guardada(OID, dict(K, **{"X-Lote-Id": "LB", "X-Client-Version": "4.1.38"}))
check("/guardada: 200 PDF pero es la hoja de aviso, no la etiqueta", g.status_code == 200 and g.mimetype == "application/pdf"
      and g.data != REAL and g.data[:4] == b"%PDF", (g.status_code, g.mimetype))
check("…con X-Logibot-Ya-Impresa, hora y usuario", g.headers.get("X-Logibot-Ya-Impresa") == "1"
      and g.headers.get("X-Logibot-Impresa-Hora") == ri.get("hora") and g.headers.get("X-Logibot-Impresa-Por") == "francisco",
      dict(g.headers))
txt = texto_pdf(g.data)
check("…el aviso dice YA IMPRESA / NO ARMAR / venta / envío / usuario", all(s in txt for s in
      ("ETIQUETA", "YA IMPRESA", "NO ARMAR", "NO DESPACHAR", "devolver los productos", OID, SHIP, "francisco")), txt)
check("…y tiene texto de sobra para el guardián de etiqueta en blanco (≥30 caracteres)", len(txt.strip()) >= 30, len(txt))
from reportlab.lib.pagesizes import A6
from pypdf import PdfReader
mb = PdfReader(io.BytesIO(g.data)).pages[0].mediabox
check("…tamaño A6", abs(float(mb.width) - A6[0]) < 1 and abs(float(mb.height) - A6[1]) < 1, (mb.width, mb.height))
check("log [GUARDADA] BLOQUEADA con versión", any("[GUARDADA] BLOQUEADA" in l and OID in l and "4.1.38" in l for l in cap.lineas))

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("2) variante: pack de 2 órdenes ARMADO en el lote y el refresco deja la OTRA como principal")
P1, P2, SP = "2000019800000001", "2000019800000002", "45999000001"
S._pedidos_ml[P1] = venta(P1, SP, orders=[P1, P2])
pdf_real(P2)
C.post("/api/subir_estado", headers=K, json=lote("LD", {"2557": 6},
       {"2": {"_order_id": P1, "_shipping_id": SP, "_orders": [P1, P2], "_cuenta": "cuenta_2"}}))
C.post(f"/api/fase2/marcar-impresa/{P1}", json=ID)        # app vieja: sin orders → las del lote
reg = S._impresa_info(P1) or {}
check("(b) lote con A y B en _orders → ambas confirmadas", reg.get("estado") == "confirmada" and reg.get("ship") == SP
      and sorted(reg.get("orders") or []) == sorted([P1, P2]), reg)
S._pedidos_ml.pop(P1); S._pedidos_ml[P2] = venta(P2, SP, orders=[P2, P1])   # refresco: principal = P2
p = pedidos().get(P2, {})
check("/api/pedidos: la nueva principal sale 'printed'", p.get("substatus") == "printed" and p.get("impreso") is True, p)
check("/estados igual", estados()[P2].get("substatus") == "printed")
cod, d = verificar([P2])
check("verificar-ahora: impresa", d["resultados"][P2].get("impreso") is True and "Logibot" in d["resultados"][P2].get("motivo", ""), d)
cod, d = verificar([P1])
check("verificar-ahora con la orden fundida (P1 dentro de P2): impresa", d["resultados"][P1].get("impreso") is True, d)
check("/impreso de la nueva principal: impresa", C.get(f"/api/pedidos/impreso/{P2}", headers=K).get_json().get("impreso") is True)
check("/impreso de la orden fundida con ?ship=: impresa", C.get(f"/api/pedidos/impreso/{P1}?ship={SP}", headers=K).get_json().get("impreso") is True)
check("/impreso de una orden NUEVA en ese envío (?ship=): no impresa (grupo cambió)",
      C.get(f"/api/pedidos/impreso/2000019899999999?ship={SP}", headers=K).get_json().get("impreso") is False)
g = guardada(P2)
check("/guardada de la nueva principal: aviso", g.headers.get("X-Logibot-Ya-Impresa") == "1" and "YA IMPRESA" in texto_pdf(g.data))

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("2b) (a) pack A+B: el lote armó solo A (B llegó después por webhook) → B NO queda oculta")
A_, B_, SAB = "2000019880000001", "2000019880000002", "45999000081"
S._pedidos_ml[A_] = venta(A_, SAB)
C.post("/api/subir_estado", headers=K, json=lote("LE", {"2557": 6},
       {"3": {"_order_id": A_, "_shipping_id": SAB, "_orders": [A_], "_cuenta": "cuenta_2"}}))
S._pedidos_ml[A_] = venta(A_, SAB, orders=[A_, B_])          # el webhook fundió B en el envío de A
RA = pdf_real(A_)
guardada(A_, dict(K, **{"X-Lote-Id": "LE"}))                # 1ª impresión: 'entregada' (se completa con [A,B])
check("la entrega quedó con el grupo completo [A,B]", sorted((S._impresas_logibot.get(SAB) or {}).get("orders") or []) == sorted([A_, B_]))
C.post(f"/api/fase2/marcar-impresa/{A_}", json=ID)            # app vieja: confirma A sin orders
ra = S._impresas_logibot.get(SAB) or {}
check("se registró SOLO lo armado (A), no B", ra.get("estado") == "confirmada" and ra.get("orders") == [A_], ra)
C.post("/api/subir_estado", headers=K, json=lote("LF", {}))    # lote nuevo: vacía la lista de impresas del lote
p = pedidos().get(A_, {})
check("/api/pedidos: el envío A+B NO sale oculto (B no se armó)", p.get("substatus") == "ready_to_print"
      and not p.get("impreso"), p)
check("…pero informa grupo_cambio con la orden nueva y la hora de la impresión",
      p.get("impreso_estado") == "grupo_cambio" and p.get("impreso_nuevas") == [B_] and p.get("impreso_logibot") == ra.get("ts"), p)
es = estados()[A_]
check("/estados: igual (sin printed, con grupo_cambio)", es.get("substatus") == "ready_to_print" and not es.get("impreso")
      and es.get("impreso_estado") == "grupo_cambio" and es.get("impreso_nuevas") == [B_], es)
check("…sin tocar _pedidos_ml", "impreso_estado" not in S._pedidos_ml[A_] and S._pedidos_ml[A_].get("impreso") is False, S._pedidos_ml[A_])
cap.lineas.clear()
cod, d = verificar([A_, B_])
check("verificar-ahora: ni A (envío) ni B quedan excluidas por el registro",
      d["resultados"][A_].get("impreso") is False and d["resultados"][B_].get("impreso") is False, d)
check("log [IMPRESAS] grupo cambió (desde verificar)", hay_log("[IMPRESAS] grupo cambió"), cap.lineas[-6:])
n = sum("[IMPRESAS] grupo cambió" in l for l in cap.lineas); pedidos(); estados()
check("…las listas no lo loguean en cada sondeo", sum("[IMPRESAS] grupo cambió" in l for l in cap.lineas) == n)
ri = C.get(f"/api/pedidos/impreso/{B_}", headers=K).get_json()
check("/impreso de B: impreso false, estado grupo_cambio, nuevas [B], hora y usuario", ri.get("impreso") is False
      and ri.get("estado") == "grupo_cambio" and ri.get("nuevas") == [B_] and ri.get("hora") and ri.get("usuario") == "francisco", ri)
ri = C.get(f"/api/pedidos/impreso/{A_}?ship={SAB}", headers=K).get_json()
check("/impreso de A con ?ship=: también grupo_cambio", ri.get("impreso") is False and ri.get("estado") == "grupo_cambio", ri)
cap.lineas.clear()
g = guardada(A_, dict(K, **{"X-Lote-Id": "LF"}))
check("/guardada del envío que creció: BLOQUEA con la hoja de aviso (solo con supervisor)",
      g.headers.get("X-Logibot-Ya-Impresa") == "1" and g.headers.get("X-Logibot-Grupo-Cambio") == "1" and g.data != RA)
check("…log BLOQUEADA con 'grupo cambió'", any("[GUARDADA] BLOQUEADA" in l and "grupo cambió" in l for l in cap.lineas), cap.lineas[-3:])
check("…la confirmada no se pisó", (S._impresas_logibot.get(SAB) or {}).get("orders") == [A_]
      and (S._impresas_logibot.get(SAB) or {}).get("estado") == "confirmada")
# una PC vieja imprimió la hoja de aviso y "confirma" con el lote que ya trae A+B: no debe sumar B
C.post("/api/subir_estado", headers=K, json=lote("LG", {"2557": 6},
       {"4": {"_order_id": A_, "_shipping_id": SAB, "_orders": [A_, B_], "_cuenta": "cuenta_2"}}))
cap.lineas.clear()
C.post(f"/api/fase2/marcar-impresa/{A_}", json=ID)
ra = S._impresas_logibot.get(SAB) or {}
check("PC vieja 'confirma' la hoja de aviso: B NO se suma (no hubo etiqueta real)", ra.get("orders") == [A_]
      and any(x.get("sin_etiqueta") and x.get("orders") == [B_] for x in ra.get("nuevas") or []), ra)
check("…log 'sin etiqueta real'", hay_log("sin etiqueta real"))
C.post("/api/subir_estado", headers=K, json=lote("LH", {}))
check("…y la lista sigue sin ocultarla", pedidos()[A_].get("impreso_estado") == "grupo_cambio")
tok = C.post(f"/api/etiqueta/{A_}/reimpresion", headers=K, json={"codigo": "9876", "motivo": "orden nueva"}).get_json()["token"]
g = guardada(A_, dict(K, **{"X-Reimpresion-Token": tok, "X-Lote-Id": "LH"}))
check("con token del supervisor: etiqueta real", g.data == RA and not g.headers.get("X-Logibot-Ya-Impresa"))
ra = S._impresas_logibot.get(SAB) or {}
check("…la orden nueva queda anotada en 'nuevas' sin pisar la confirmada", ra.get("orders") == [A_] and ra.get("estado") == "confirmada"
      and ra.get("usuario") == "francisco" and any(x.get("estado") == "entregada" and x.get("orders") == [B_] for x in ra.get("nuevas") or [])
      and len(ra.get("reimpresiones") or []) == 1, ra)
C.post(f"/api/fase2/marcar-impresa/{A_}", headers={"X-Client-Version": "4.1.40"},
       json=dict(ID, shipping_id=SAB, orders=[A_, B_], lote_id="LH"))
ra = S._impresas_logibot.get(SAB) or {}
check("la app confirma el envío completo después de la etiqueta real: ahora sí suma B", sorted(ra.get("orders") or []) == sorted([A_, B_]), ra)
check("…y la lista ya lo oculta", pedidos()[A_].get("substatus") == "printed" and pedidos()[A_].get("impreso_estado") == "confirmada")
S._pedidos_ml[B_] = venta(B_, "45999000082")
S._impresas_registrar(B_, estado="confirmada", fuente="test")   # sin lote con B: solo la venta, sin sus agrupadas
S._pedidos_ml[B_]["_orders_agrupadas"] = [B_, "2000019880000003"]
check("sin lote: confirma solo la venta principal (no sus _orders_agrupadas)",
      (S._impresas_logibot.get("45999000082") or {}).get("orders") == [B_], S._impresas_logibot.get("45999000082"))
S._pedidos_ml.pop(B_)

print("3) una 'entregada' nunca agranda ni degrada una 'confirmada'")
X, Y, SX = "2000019800000011", "2000019800000012", "45999000011"
S._pedidos_ml[X] = venta(X, SX)
RX = pdf_real(X)
C.post(f"/api/fase2/marcar-impresa/{X}", json=dict(ID, usuario="francisco"))
check("antes: impresa", pedidos()[X].get("substatus") == "printed")
r0 = dict(S._impresas_logibot.get(SX) or {})
S._pedidos_ml[X] = venta(X, SX, orders=[X, Y])          # el webhook sumó la orden Y al mismo envío
S._impresas_registrar(X, estado="entregada", fuente="test", usuario="otro")   # completa con [X,Y]
r1 = S._impresas_logibot.get(SX) or {}
check("entregada con grupo mayor sobre una confirmada: orders, estado, usuario y ts intactos",
      r1.get("orders") == [X] and r1.get("estado") == "confirmada" and r1.get("usuario") == "francisco"
      and r1.get("ts") == r0.get("ts") and r1.get("reimpresiones") == r0.get("reimpresiones"), r1)
check("…solo suma entregas y anota la orden nueva", int(r1.get("entregas") or 0) == int(r0.get("entregas") or 0) + 1
      and any(x.get("orders") == [Y] for x in r1.get("nuevas") or []), r1)
C.post("/api/subir_estado", headers=K, json=lote("LI", {}))
p = pedidos()[X]
check("/api/pedidos: NO la oculta (hay productos nuevos que armar)", p.get("substatus") == "ready_to_print" and not p.get("impreso")
      and p.get("impreso_estado") == "grupo_cambio", p)
g = guardada(X)
check("/guardada: aviso (la etiqueta del envío ya salió)", g.headers.get("X-Logibot-Ya-Impresa") == "1")
check("modo servir: etiqueta real aunque haya crecido", (os.environ.__setitem__("GUARDADA_YA_IMPRESA", "servir"),
      guardada(X).data == RX, os.environ.pop("GUARDADA_YA_IMPRESA"))[1])

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("4) registro: formato viejo, reinicio, 7 días, entregada nunca baja a una confirmada")
V1 = "2000019711473370"
with open(os.path.join(DATA, "impresas_logibot.json"), encoding="utf-8") as f:
    actual = json.load(f)
check("en disco es v2 con registros", actual.get("v") == 2 and isinstance(actual.get("registros"), dict), list(actual)[:3])
with open(os.path.join(DATA, "impresas_logibot.json"), "w", encoding="utf-8") as f:
    json.dump({V1: time.time() - 3600, "2000019700000099": time.time() - 9 * 86400}, f)   # formato viejo 4.1.39
S._impresas_cargar()
r1 = S._impresa_info(V1) or {}
check("lee el formato viejo {oid: ts} como 'confirmada'", r1.get("estado") == "confirmada" and r1.get("fuente") == "v1", r1)
check("…y descarta lo de más de 7 días", S._impresa_info("2000019700000099") is None)
S._pedidos_ml[V1] = venta(V1, "45711473370", orders=[V1, "2000019711473371"])
RV1 = pdf_real(V1)
check("registro viejo (sin envío) y el pack tiene otra orden: la lista no lo oculta (grupo_cambio)",
      pedidos()[V1].get("substatus") == "ready_to_print" and pedidos()[V1].get("impreso_estado") == "grupo_cambio", pedidos()[V1])
check("…pero /guardada lo bloquea (la venta ya se imprimió)", guardada(V1).headers.get("X-Logibot-Ya-Impresa") == "1")
S._impresas_registrar(V1, "45711473370", [V1, "2000019711473371"], estado="entregada", fuente="test")
rv = S._impresas_logibot.get("45711473370") or {}
check("registro viejo: se le completa el envío (su venta es la principal) sin sumar órdenes",
      rv.get("orders") == [V1] and rv.get("estado") == "confirmada" and rv.get("fuente") == "v1"
      and "o:" + V1 not in S._impresas_logibot, rv)
V2 = "2000019711473372"                       # registro viejo de una venta que hoy está fundida en otra
S._impresas_logibot["o:" + V2] = {"oid": V2, "ship": "", "orders": [V2], "estado": "confirmada", "ts": time.time(),
                                  "fuente": "v1", "usuario": "", "lote_id": "", "ver": "", "cuenta": "", "reimpresiones": []}
S._impresas_reindexar()
S._pedidos_ml["2000019711473373"] = venta("2000019711473373", "45711473373", orders=["2000019711473373", V2])
S._impresas_registrar("2000019711473373", estado="entregada", fuente="test")
check("registro viejo de una venta NO principal: no se le pone el envío del otro",
      (S._impresas_logibot.get("o:" + V2) or {}).get("ship") == "" and (S._impresas_logibot.get("o:" + V2) or {}).get("orders") == [V2],
      S._impresas_logibot.get("o:" + V2))
S._pedidos_ml.pop("2000019711473373")
S._impresas_registrar(OID, estado="confirmada", fuente="test", usuario="francisco")
S._impresas_registrar("2000019800000021", "45999000021", ["2000019800000021"], estado="entregada", fuente="test")
S._impresas_registrar(OID, estado="entregada", fuente="test")
check("una 'entregada' posterior no baja una 'confirmada'", (S._impresa_info(OID) or {}).get("estado") == "confirmada")
S._impresas_logibot.clear(); S._impresas_reindexar()
check("(sin registro en memoria)", S._impresa_info(OID) is None)
S._impresas_cargar()
check("sobrevive a un reinicio del servidor (v2 en disco)", (S._impresa_info(OID) or {}).get("estado") == "confirmada"
      and (S._impresa_info("2000019800000021") or {}).get("estado") == "entregada")
check("…por envío también", (S._impresa_info("", "45999000021", resolver=False) or {}).get("oid") == "2000019800000021")
rid = S._impresa_info(OID)["rid"]
S._impresas_logibot[rid]["ts"] = time.time() - 8 * 86400
check("pasados 7 días deja de contar", S._impresa_info(OID) is None and not pedidos()[OID].get("impreso_estado"))
S._impresas_logibot[rid]["ts"] = time.time()
check("compat _impresa_ts", bool(S._impresa_ts(OID)))

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("5) verificar-ahora con ML simulado: solo excluye por motivos definitivos")
casos = {   # oid: (logística, respuesta ML, ¿excluida?)
    "2000019810000001": ("cross_docking", R(200, {"status": "ready_to_ship", "substatus": "buffered", "logistic": {"type": "cross_docking"}}), False),
    "2000019810000002": ("self_service",  R(200, {"status": "ready_to_ship", "substatus": "", "logistic": {"type": "self_service"}}), False),
    "2000019810000003": ("self_service",  R(500, None), False),
    "2000019810000004": ("self_service",  ConnectionError("Connection refused"), False),
    "2000019810000005": ("self_service",  R(200, {"status": "ready_to_ship", "substatus": "printed", "logistic": {"type": "self_service"}}), True),
    "2000019810000006": ("self_service",  R(200, {"status": "shipped", "substatus": "", "logistic": {"type": "self_service"}}), True),
    "2000019810000007": ("cross_docking", R(200, {"status": "ready_to_ship", "substatus": "ready_for_pickup", "logistic": {"type": "cross_docking"}}), True),
    "2000019810000008": ("self_service",  R(200, {"status": "ready_to_ship", "substatus": "ready_to_print", "logistic": {"type": "self_service"}}), False),
    "2000019810000009": ("self_service",  R(200, {"status": "cancelled", "substatus": "", "logistic": {"type": "self_service"}}), True),
    "2000019810000010": ("cross_docking", R(200, {"status": "ready_to_ship", "substatus": "printed", "logistic": {"type": "cross_docking"}}), False),
    "2000019810000011": ("self_service",  R(404, {"message": "not found"}), False),
}
for oid, (lg, resp, _) in casos.items():
    sh = "46" + oid[-9:]
    S._pedidos_ml[oid] = venta(oid, sh, log=lg)
    ML[sh] = resp
cod, d = verificar(list(casos))
res = d.get("resultados", {})
for oid, (lg, resp, excl) in casos.items():
    rr = res.get(oid, {})
    check(f"{lg:13s} {getattr(resp, '_d', None) and resp._d.get('status')}/{getattr(resp, '_d', None) and resp._d.get('substatus') or type(resp).__name__}"
          f" → {'excluida' if excl else 'queda'}", rr.get("impreso") is excl and rr.get("existe") is True, rr)
check("error de ML → sin_verificar_ml", res["2000019810000003"].get("sin_verificar_ml") and res["2000019810000004"].get("sin_verificar_ml"))
check("el formato de respuesta de siempre (ok, resultados, disponibles, consultados)",
      d.get("ok") and d.get("consultados") == len(casos) and d.get("disponibles") == sum(1 for c in casos.values() if not c[2]), d)
check("no tocó _pedidos_ml", all(S._pedidos_ml[o].get("impreso") is False and S._pedidos_ml[o].get("substatus") == "ready_to_print"
                                 for o in casos))
check("venta desconocida → existe:false", verificar(["2000019899999990"])[1]["resultados"]["2000019899999990"] == {"existe": False})
check("sin order_ids → 400", verificar([])[0] == 400)
check("sin clave → 401", C.post("/api/pedidos/verificar-ahora", json={"order_ids": [OID]}).status_code == 401)
# grupos (app 4.1.40): una venta que el servidor no tiene en memoria, pero su envío está registrado
S._impresas_registrar(P1, SP, [P1, P2], fuente="test", usuario="francisco")   # (la sección 4 recargó el disco)
_p2 = S._pedidos_ml.pop(P2)          # el servidor ya no la tiene en memoria; la app manda el grupo
cod, d = verificar([P1], [{"order_id": P1, "shipping_id": SP, "orders": [P1, P2]}])
check("campo grupos: coincide por el envío registrado aunque no esté en memoria", d["resultados"][P1].get("impreso") is True, d)
S._pedidos_ml[P2] = _p2
# tope de tiempo
lentas = [f"20000198300000{i:02d}" for i in range(6)]
for oid in lentas:
    sh = "47" + oid[-9:]; S._pedidos_ml[oid] = venta(oid, sh)
    ML[sh] = (lambda: (time.sleep(0.25), R(200, {"status": "ready_to_ship", "substatus": "ready_to_print", "logistic": {"type": "self_service"}}))[1])
S._VERIFICAR_TOPE_S = 0.4
t0 = time.time(); cod, d = verificar(lentas); dt = time.time() - t0
S._VERIFICAR_TOPE_S = 12.0
sv = [o for o in lentas if d["resultados"][o].get("sin_verificar_ml")]
check("respeta el tope: las que no alcanzó quedan sin_verificar_ml e impreso:false",
      len(sv) >= 3 and all(d["resultados"][o].get("impreso") is False for o in lentas), (len(sv), dt))
check("…y no tarda más de lo debido", dt < 2.0, dt)
check("el tope por defecto es ~12 s", S._VERIFICAR_TOPE_S == 12.0)

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("6) /guardada y /reimpresion")
G, SG = "2000019840000001", "45999000041"
S._pedidos_ml[G] = venta(G, SG); RG = pdf_real(G)
cap.lineas.clear()
g = C.get(f"/api/etiqueta/{G}/guardada")
check("panel web (sin X-API-Key): PDF real", g.status_code == 200 and g.data == RG and not g.headers.get("X-Logibot-Ya-Impresa"))
check("…y NO registra nada", S._impresa_info(G) is None and not hay_log("[GUARDADA]"))
with C.session_transaction() as ses:
    ses["admin_panel_usuario"] = "admin"; ses["admin_panel_cuenta_id"] = "todas"; ses["admin_panel_rol"] = "admin"
g = C.get(f"/api/etiqueta/{G}/guardada")
check("panel con sesión iniciada: PDF real sin registrar", g.data == RG and S._impresa_info(G) is None)
with C.session_transaction() as ses:
    ses.clear()
g = guardada(G, {"X-API-Key": "clave-mala"})
check("clave inválida = como el panel (no registra)", g.data == RG and S._impresa_info(G) is None)
g = guardada(G, dict(K, **{"X-Lote-Id": "L1"}))
check("app sin registro: real + 'entregada'", g.data == RG and (S._impresa_info(G) or {}).get("estado") == "entregada")
g = guardada(G, dict(K, **{"X-Lote-Id": "L1"}))
check("'entregada' (Reintentar): real otra vez", g.data == RG and not g.headers.get("X-Logibot-Ya-Impresa"))
check("log [GUARDADA] 2ª entrega sin confirmar", hay_log(f"[GUARDADA] 2ª entrega sin confirmar #{G}"))
check("…cuenta las entregas", int((S._impresa_info(G) or {}).get("entregas") or 0) == 2, S._impresa_info(G))
C.post(f"/api/pedidos/marcar_impreso/{G}", headers=dict(K, **{"X-Client-Version": "4.1.40"}),
       json={"shipping_id": SG, "orders": [G], "lote_id": "L1", "usuario": "ana"})
reg = S._impresa_info(G) or {}
check("marcar_impreso (body nuevo): 'confirmada' con usuario, lote y versión", reg.get("estado") == "confirmada"
      and reg.get("usuario") == "ana" and reg.get("lote_id") == "L1" and reg.get("ver") == "4.1.40", reg)
g = guardada(G)
check("'confirmada' sin token: aviso", g.headers.get("X-Logibot-Ya-Impresa") == "1" and g.data != RG)
r = C.post(f"/api/etiqueta/{G}/reimpresion", headers=K, json={"codigo": "1111", "motivo": "atasco", "lote_id": "L1", "usuario": "ana"})
check("/reimpresion con código malo: 403", r.status_code == 403 and r.get_json().get("ok") is False, (r.status_code, r.data[:100]))
check("log [REIMPRESION] rechazada", hay_log(f"[REIMPRESION] rechazada #{G}"))
check("/reimpresion sin clave: 401", C.post(f"/api/etiqueta/{G}/reimpresion", json={"codigo": "9876"}).status_code == 401)
r = C.post(f"/api/etiqueta/{G}/reimpresion", headers=dict(K, **{"X-Client-Version": "4.1.40"}),
           json={"codigo": "9876", "motivo": "atasco de papel", "lote_id": "L1", "usuario": "ana"})
dj = r.get_json() or {}
check("/reimpresion con el código bueno: token y expira (~2 min)", r.status_code == 200 and dj.get("ok") and len(dj.get("token") or "") > 20
      and 100 <= dj.get("expira", 0) - time.time() <= 121, dj)
check("log [REIMPRESION] autorizada con envío, usuario, motivo y versión", any("[REIMPRESION] autorizada" in l and G in l and SG in l
      and "ana" in l and "atasco de papel" in l and "4.1.40" in l for l in cap.lineas))
tok = dj.get("token")
g = guardada("2000019754027348", dict(K, **{"X-Reimpresion-Token": tok}))
check("el token es de ESA venta: con otra no sirve (aviso)", g.headers.get("X-Logibot-Ya-Impresa") == "1")
g = guardada(G, dict(K, **{"X-Reimpresion-Token": tok}))
check("con token válido: etiqueta real", g.data == RG and not g.headers.get("X-Logibot-Ya-Impresa"))
check("…queda en reimpresiones (usuario y motivo)", len((S._impresa_info(G) or {}).get("reimpresiones") or []) == 1
      and S._impresa_info(G)["reimpresiones"][0].get("motivo") == "atasco de papel", S._impresa_info(G))
check("log [REIMPRESION] usada", hay_log(f"[REIMPRESION] usada #{G}"))
g = guardada(G, dict(K, **{"X-Reimpresion-Token": tok}))
check("el token es de un solo uso: la 2ª vez, aviso", g.headers.get("X-Logibot-Ya-Impresa") == "1")
r = C.post(f"/api/etiqueta/{G}/reimpresion", headers=K, json={"codigo": "9876"})
tok2 = r.get_json()["token"]
S._reimp_tokens[tok2]["exp"] = time.time() - 1
check("token vencido: aviso", guardada(G, dict(K, **{"X-Reimpresion-Token": tok2})).headers.get("X-Logibot-Ya-Impresa") == "1")
r = C.post(f"/api/etiqueta/2000019899990000/reimpresion", headers=K, json={"codigo": "9876", "motivo": "fila"})
check("/reimpresion da token aunque la venta no esté en el registro", r.status_code == 200 and r.get_json().get("token"))
for i in range(8):
    C.post(f"/api/etiqueta/{OTRA}/reimpresion", headers=K, json={"codigo": f"00{i}"})
r = C.post(f"/api/etiqueta/{OTRA}/reimpresion", headers=K, json={"codigo": "9876"})
check("límite de intentos: tras 8 fallos, bloqueado aunque el código sea bueno", r.status_code == 429, r.status_code)
S._login_fallos.clear()
for i in range(20):
    C.post(f"/api/etiqueta/20000198900000{i:02d}/reimpresion", headers=dict(K, **{"X-Forwarded-For": f"10.0.0.{i}"}),
           json={"codigo": "x"})
r = C.post("/api/etiqueta/2000019890000099/reimpresion", headers=dict(K, **{"X-Forwarded-For": "10.9.9.9"}), json={"codigo": "9876"})
check("tope por tienda: 20 fallos en 10 min (aunque sean de IPs y ventas distintas) → 429", r.status_code == 429, r.status_code)
S._reimp_fallos_tienda.clear(); S._login_fallos.clear()
with open(S.CONFIG_APP_PATH, "w", encoding="utf-8") as f:
    json.dump({}, f)
cap.lineas.clear()
r = C.post(f"/api/etiqueta/{G}/reimpresion", headers=K, json={"codigo": "1234"})
check("tienda sin código configurado: sigue andando con 1234", r.status_code == 200 and r.get_json().get("token"))
check("…y lo deja en el log [REIMPRESION] codigo por defecto", hay_log("[REIMPRESION] codigo por defecto"))
with open(S.CONFIG_APP_PATH, "w", encoding="utf-8") as f:
    json.dump({"codigo_supervisor": "9876"}, f)
check("/reimpresion valida el número de venta", C.post("/api/etiqueta/12%2034/reimpresion", headers=K, json={"codigo": "9876"}).status_code in (400, 404))
os.environ["GUARDADA_YA_IMPRESA"] = "servir"
cap.lineas.clear()
g = guardada(G)
check("GUARDADA_YA_IMPRESA=servir: entrega la real aunque esté confirmada", g.data == RG and not g.headers.get("X-Logibot-Ya-Impresa"))
check("…pero lo deja en el log", hay_log("[GUARDADA] ya impresa (modo servir"))
os.environ.pop("GUARDADA_YA_IMPRESA")
check("sin la variable vuelve a avisar", guardada(G).headers.get("X-Logibot-Ya-Impresa") == "1")
check("/guardada valida el número de venta", C.get("/api/etiqueta/a.b/guardada", headers=K).status_code == 400)
check("/guardada sin PDF: 404 como siempre", C.get("/api/etiqueta/2000019899990001/guardada", headers=K).status_code == 404)
# token firmado (app 4.1.37+): cuenta como app y guarda el usuario del token
S._usuarios.append({"usuario": "pedro", "cuenta_id": "cuenta_2", "rol": "operario"})
TK = {"X-API-Key": S._emitir_token("", "pedro", "operario")}
T, ST = "2000019850000001", "45999000051"
S._pedidos_ml[T] = venta(T, ST); pdf_real(T)
g = guardada(T, TK)
check("con token firmado: registra 'entregada' con el usuario del token", (S._impresa_info(T) or {}).get("usuario") == "pedro", S._impresa_info(T))

# ═════════════════════════════════════════════════════════════════════════════════════════════════
g = guardada(T, TK, "?ship=../../x")
check("/guardada con ?ship= inválido: lo ignora y entrega", g.status_code == 200 and g.data[:4] == b"%PDF")

print("6b) tiendas: verificar-ahora y marcar no mezclan tiendas")
S._cuentas["t_abc"] = {"access_token": "AT2", "refresh_token": "RT", "expires_at": datetime.now() + timedelta(hours=5),
                       "user_id": "2", "nickname": "OTRA"}
AJ, SAJ = "2000019870000901", "45999000901"
S._pedidos_ml[AJ] = dict(venta(AJ, SAJ), _cuenta="t_abc")
S._impresas_registrar(AJ, SAJ, [AJ], estado="confirmada", fuente="test", usuario="ajeno")
llamadas_ml.clear()
cod, d = verificar([AJ], [{"order_id": AJ, "shipping_id": SAJ, "orders": [AJ]}])
check("verificar-ahora: orden de otra tienda → existe:false, sin datos del registro", d["resultados"][AJ] == {"existe": False}, d)
check("…y sin consultar a ML", not llamadas_ml, llamadas_ml)
MI, SMI = "2000019870000902", "45999000902"
S._pedidos_ml[MI] = venta(MI, SMI)
cod, d = verificar([MI], [{"order_id": MI, "shipping_id": SAJ, "orders": [MI, AJ]}])
check("verificar-ahora: grupos del body con envío/órdenes ajenas no cuentan", d["resultados"][MI].get("impreso") is False, d)
C.post(f"/api/fase2/marcar-impresa/{MI}", json=dict(ID, shipping_id=SAJ, orders=[MI, AJ]))
rm = S._impresa_info(MI, log=False) or {}
check("marcar: ignora el shipping_id y las órdenes de otra tienda", rm.get("ship") == SMI and rm.get("orders") == [MI], rm)
check("…la confirmada de la otra tienda quedó intacta", (S._impresas_logibot.get(SAJ) or {}).get("orders") == [AJ])
S._pedidos_ml[MI]["tipo"] = "desconocido"
check("/api/pedidos completa 'tipo' en la respuesta sin tocar _pedidos_ml",
      pedidos()[MI].get("tipo") == "flex" and S._pedidos_ml[MI].get("tipo") == "desconocido")
S._pedidos_ml.pop(AJ); S._cuentas.pop("t_abc")

print("7) POST /api/etiqueta (botón de fila / pre-descarga)")
F, SF = "2000019860000001", "45999000061"
S._pedidos_ml[F] = venta(F, SF); RF = pdf_real(F)
r = C.post(f"/api/etiqueta/{F}", headers=K, json={"shipping_id": SF})
check("pre-descarga (sin header): sirve la etiqueta", r.status_code == 200 and r.data == RF)
check("…y NO registra", S._impresa_info(F) is None)
cap.lineas.clear()
r = C.post(f"/api/etiqueta/{F}", headers=dict(K, **{"X-Logibot-Imprime": "fila", "X-Client-Version": "4.1.40"}), json={"shipping_id": SF})
check("botón de fila: sirve igual", r.status_code == 200 and r.data == RF)
rf = S._impresa_info(F) or {}
check("…y registra 'entregada' con fuente fila", rf.get("estado") == "entregada" and rf.get("fuente") == "fila" and rf.get("ship") == SF, rf)
check("log [REIMPRESION-FILA]", hay_log(f"[REIMPRESION-FILA] #{F}"))
C.post(f"/api/fase2/marcar-impresa/{F}", json=ID)
cap.lineas.clear()
r = C.post(f"/api/etiqueta/{F}", headers=dict(K, **{"X-Logibot-Imprime": "fila"}), json={"shipping_id": SF})
check("fila sobre una confirmada: hoja de aviso + header (mismo candado que /guardada)",
      r.headers.get("X-Logibot-Ya-Impresa") == "1" and r.data != RF and "YA IMPRESA" in texto_pdf(r.data))
check("…log [REIMPRESION-FILA] BLOQUEADA", hay_log(f"[REIMPRESION-FILA] BLOQUEADA ya impresa #{F}"))
check("…y no la baja a entregada", (S._impresa_info(F) or {}).get("estado") == "confirmada")
r = C.get(f"/api/etiqueta/{F}", headers=dict(K, **{"X-Logibot-Imprime": "fila"}))
check("fila por GET también bloquea", r.headers.get("X-Logibot-Ya-Impresa") == "1")
r = C.post(f"/api/etiqueta/{F}", headers=K, json={"shipping_id": SF})
check("pre-descarga (sin header) de una confirmada: igual que siempre (real)", r.data == RF and not r.headers.get("X-Logibot-Ya-Impresa"))
r = C.post(f"/api/etiqueta/{F}", headers={"X-Logibot-Imprime": "fila"}, json={"shipping_id": SF})
check("header de fila sin clave de la app: igual que siempre (real)", r.data == RF)
tok = C.post(f"/api/etiqueta/{F}/reimpresion", headers=K, json={"codigo": "9876", "motivo": "fila: se trabó"}).get_json()["token"]
cap.lineas.clear()
r = C.post(f"/api/etiqueta/{F}", headers=dict(K, **{"X-Logibot-Imprime": "fila", "X-Reimpresion-Token": tok}), json={"shipping_id": SF})
check("fila con token del supervisor: etiqueta real", r.data == RF and not r.headers.get("X-Logibot-Ya-Impresa"))
check("…reimpresión registrada y log usada", len((S._impresa_info(F) or {}).get("reimpresiones") or []) == 1
      and hay_log(f"[REIMPRESION] usada #{F}"), S._impresa_info(F))
r = C.post(f"/api/etiqueta/{F}", headers=dict(K, **{"X-Logibot-Imprime": "fila", "X-Reimpresion-Token": tok}), json={"shipping_id": SF})
check("…el token no sirve dos veces", r.headers.get("X-Logibot-Ya-Impresa") == "1")
check("/descargar del panel: sin cambios (no pasa por el candado)", "def api_etiqueta_descargar" in open(S.__file__, encoding="utf-8").read())

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("8) resolución por lote y fase2 de siempre")
LZ, SZ = "2000019870000001", "45999000071"
C.post("/api/subir_estado", headers=K, json=lote("LC", {"2557": 1},
       {"7": {"_order_id": LZ, "_shipping_id": SZ, "_orders": [LZ, "2000019870000002"], "_cuenta": "cuenta_2"}}))
C.post(f"/api/fase2/marcar-impresa/{LZ}", json=ID)
rz = S._impresa_info(LZ) or {}
check("venta que solo está en el lote: envío y órdenes desde el lote", rz.get("ship") == SZ
      and sorted(rz.get("orders") or []) == sorted([LZ, "2000019870000002"]), rz)
e = C.get("/api/estado?usuario=francisco&cuenta_id=cuenta_2&canal=flex", headers=K).get_json()
check("marcar-impresa sigue anotándola en etiquetas_impresas del lote", LZ in (e.get("etiquetas_impresas") or []), e.get("etiquetas_impresas"))
check("…y respondiendo como siempre", C.post(f"/api/fase2/marcar-impresa/{LZ}", json=ID).get_json().get("ok") is True)
check("el registro en disco no tiene la clave del servidor", "everest2024" not in open(os.path.join(DATA, "impresas_logibot.json"), encoding="utf-8").read())

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("9) (26/11) ML marca 'printed' una venta Flex porque se DESCARGÓ la etiqueta (pre-descarga de Fase 2)")
PD, SPD = "2000019797692626", "48640000001"
S._pedidos_ml[PD] = dict(venta(PD, SPD, sub="printed"), impreso=True)     # como la deja el refresco de ML
pdf_real(PD)                                                              # Logibot la bajó (pre-descarga)
d = C.get(f"/api/pedidos/impreso/{PD}", headers=K).get_json()
check("sin registro de Logibot: NO cuenta como impresa (era el falso 'ya impresa por otra PC')", d.get("impreso") is False, d)
check("…sin estado (la app imprime normal) y con la pista ml_printed", d.get("estado") is None and d.get("ml_printed") is True, d)
check("…y queda en el log del servidor", hay_log(f"[IMPRESO?] #{PD}"))
C.post(f"/api/fase2/marcar-impresa/{PD}", json=ID)
d = C.get(f"/api/pedidos/impreso/{PD}", headers=K).get_json()
check("cuando Logibot la imprime: impresa (registro), con hora y usuario", d.get("impreso") is True and d.get("fuente") == "logibot"
      and bool(d.get("hora")) and bool(d.get("usuario")), d)
PE = "2000019797692627"
S._pedidos_ml[PE] = dict(venta(PE, "48640000002", sub="picked_up"), impreso=True); pdf_real(PE)
check("Flex ya retirada por el repartidor (picked_up): sigue contando como impresa",
      C.get(f"/api/pedidos/impreso/{PE}", headers=K).get_json().get("impreso") is True)
PF = "2000019797692628"
S._pedidos_ml[PF] = dict(venta(PF, "48640000003", sub="printed"), impreso=True, estado_envio="shipped"); pdf_real(PF)
check("Flex despachada (estado final): sigue contando como impresa",
      C.get(f"/api/pedidos/impreso/{PF}", headers=K).get_json().get("impreso") is True)
PG = "2000019797692629"
S._pedidos_ml[PG] = dict(venta(PG, "48640000004", sub="printed"), impreso=True)    # Logibot NO la bajó
check("Flex 'printed' cuya etiqueta NO bajó Logibot (la imprimieron por fuera): sigue avisando",
      C.get(f"/api/pedidos/impreso/{PG}", headers=K).get_json().get("impreso") is True)

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("10) (26/11) lote abandonado después de la pre-descarga: sus ventas Flex vuelven a la lista")
LA1, SA1 = "2000019798000001", "48650000001"
S._pedidos_ml[LA1] = dict(venta(LA1, SA1, sub="printed"), impreso=True); pdf_real(LA1)
ML[SA1] = R(200, {"status": "ready_to_ship", "substatus": "printed", "logistic": {"type": "self_service"}})
C.post("/api/subir_estado", headers=K, json=lote("LAB1", {}, {"1": {"_order_id": LA1, "_shipping_id": SA1,
       "_orders": [LA1], "_cuenta": "cuenta_2"}}))
check("mientras está en un lote cargado: sigue oculta (impresa) en la lista", pedidos()[LA1].get("impreso") is True)
check("…y en /estados", estados()[LA1].get("impreso") is True)
C.post("/api/subir_estado", headers=K, json=lote("LAB2", {}))            # el colector arranca otro lote
p = pedidos()[LA1]
check("lote reemplazado: la lista la muestra PENDIENTE (ready_to_print)", p.get("impreso") is False
      and p.get("substatus") == "ready_to_print" and p.get("substatus_ml") == "printed" and p.get("etiqueta_descargada") is True, p)
check("…/estados también", estados()[LA1].get("impreso") is False and estados()[LA1].get("substatus") == "ready_to_print", estados()[LA1])
check("…sin tocar _pedidos_ml", S._pedidos_ml[LA1].get("impreso") is True and S._pedidos_ml[LA1].get("substatus") == "printed")
cod, d = verificar([LA1])
check("verificar-ahora la deja disponible para el lote nuevo", d.get("resultados", {}).get(LA1, {}).get("disponible") is True, d)
_otro = dict(lote("LOTRO", {}, {"1": {"_order_id": LA1, "_shipping_id": SA1, "_orders": [LA1], "_cuenta": "cuenta_2"}}), usuario="deliana")
C.post("/api/subir_estado", headers=K, json=_otro)
check("si está en el lote de OTRO colector: oculta otra vez", pedidos()[LA1].get("impreso") is True)
cod, d = verificar([LA1])
check("…y verificar-ahora la excluye", d.get("resultados", {}).get(LA1, {}).get("impreso") is True, d)
C.post("/api/subir_estado", headers=K, json=dict(lote("LOTRO2", {}), usuario="deliana"))
C.post(f"/api/fase2/marcar-impresa/{LA1}", json=ID)
check("una vez impresa por Logibot: oculta para siempre (registro)", pedidos()[LA1].get("impreso") is True)
cod, d = verificar([LA1])
check("…y verificar-ahora la excluye por el registro", "Logibot" in d.get("resultados", {}).get(LA1, {}).get("motivo", ""), d)
LA2, SA2 = "2000019798000002", "48650000002"
S._pedidos_ml[LA2] = dict(venta(LA2, SA2, sub="printed"), impreso=True)            # Logibot no la bajó
ML[SA2] = R(200, {"status": "ready_to_ship", "substatus": "printed", "logistic": {"type": "self_service"}})
check("Flex 'printed' que Logibot nunca descargó: sigue oculta (como siempre)", pedidos()[LA2].get("impreso") is True)
cod, d = verificar([LA2])
check("…y verificar-ahora la sigue excluyendo", d.get("resultados", {}).get(LA2, {}).get("impreso") is True, d)

# ═════════════════════════════════════════════════════════════════════════════════════════════════
print("11) (30/11, alejandro) Colecta: al bajar la etiqueta ML la pasa a 'ready_for_pickup' (no está retirada)")
CA, SCA = "2000019893532730", "48683606891"                                  # la venta real del incidente
S._pedidos_ml[CA] = dict(venta(CA, SCA, log="cross_docking", sub="ready_for_pickup"), impreso=True)
pdf_real(CA)                                                                 # pre-descarga de Fase 2
d = C.get(f"/api/pedidos/impreso/{CA}?ship={SCA}", headers=K).get_json()
check("Colecta ready_for_pickup bajada por Logibot y sin registro: NO es 'ya impresa por otra PC'",
      d.get("impreso") is False and d.get("estado") is None and d.get("ml_printed") is True, d)
CP = "2000019893532731"
S._pedidos_ml[CP] = dict(venta(CP, "48683606892", log="cross_docking", sub="printed"), impreso=True); pdf_real(CP)
check("Colecta 'printed' bajada por Logibot: tampoco", C.get(f"/api/pedidos/impreso/{CP}", headers=K).get_json().get("impreso") is False)
C.post(f"/api/fase2/marcar-impresa/{CA}", json=ID)
d = C.get(f"/api/pedidos/impreso/{CA}?ship={SCA}", headers=K).get_json()
check("cuando Logibot la imprime: impresa, con hora y usuario", d.get("impreso") is True and d.get("fuente") == "logibot"
      and bool(d.get("usuario")), d)
CB = "2000019893532732"
S._pedidos_ml[CB] = dict(venta(CB, "48683606893", log="cross_docking", sub="ready_for_pickup"), impreso=True)
check("Colecta ready_for_pickup que Logibot NO bajó (impresa por fuera): sigue avisando",
      C.get(f"/api/pedidos/impreso/{CB}", headers=K).get_json().get("impreso") is True)
CC = "2000019893532733"
S._pedidos_ml[CC] = dict(venta(CC, "48683606894", log="cross_docking", sub="in_hub"), impreso=True); pdf_real(CC)
check("Colecta ya en el centro de ML (in_hub): sigue contando como impresa",
      C.get(f"/api/pedidos/impreso/{CC}", headers=K).get_json().get("impreso") is True)
CD, SCD = "2000019893532734", "48683606895"
S._pedidos_ml[CD] = dict(venta(CD, SCD, log="cross_docking", sub="ready_for_pickup"), impreso=True); pdf_real(CD)
ML[SCD] = R(200, {"status": "ready_to_ship", "substatus": "ready_for_pickup", "logistic": {"type": "cross_docking"}})
C.post("/api/subir_estado", headers=K, json=lote("LCO1", {}))
p = pedidos()[CD]
check("lista: vuelve PENDIENTE (no se pierde la venta)", p.get("impreso") is False and p.get("etiqueta_descargada") is True, p)
cod, d = verificar([CD])
check("verificar-ahora la deja disponible (antes: 'ML ya retiró')", d.get("resultados", {}).get(CD, {}).get("disponible") is True, d)
CE, SCE = "2000019893532735", "48683606896"
S._pedidos_ml[CE] = dict(venta(CE, SCE, log="cross_docking", sub="ready_for_pickup"), impreso=True)
ML[SCE] = R(200, {"status": "ready_to_ship", "substatus": "ready_for_pickup", "logistic": {"type": "cross_docking"}})
cod, d = verificar([CE])
check("verificar-ahora: ready_for_pickup que Logibot no bajó sigue excluida", d.get("resultados", {}).get(CE, {}).get("impreso") is True, d)

print(f"\nRESULTADO candado: {ok} ok, {fa} fallas"); sys.exit(1 if fa else 0)
