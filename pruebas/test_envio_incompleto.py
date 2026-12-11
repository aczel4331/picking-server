"""10/12/2026 (alejandro): una compra de 3 productos (3 órdenes, UN envío 48793813189). El webhook la juntó
bien, pero 2 s después el refresco (búsqueda de ML, que todavía devolvía 1 de las 3 órdenes) PISÓ el grupo
con una sola orden; 36 s después se generó el lote y la app pidió buscar 1 producto. La etiqueta del envío
traía los 3. Ahora el servidor completa el envío con las órdenes que faltan y, mientras siga incompleto,
/api/pedidos no lo ofrece. ML simulado; nada contra producción."""
import os, sys, json, copy, tempfile, logging, time
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
os.environ.update(DATA_DIR=tempfile.mkdtemp(), PICKING_API_KEY="everest2024", APP_SECRET_KEY="s" * 40,
                  ML_APP_ID="x", ML_SECRET_KEY="x", ML_API_URL="http://127.0.0.1:1")
sys.path.insert(0, REPO); os.chdir(REPO)
import server as S

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:300]))
    if c: ok += 1
    else: fa += 1

class Cap(logging.Handler):
    def __init__(self): super().__init__(); self.lineas = []
    def emit(self, r): self.lineas.append(r.getMessage())
cap = Cap(); S.logger.addHandler(cap); S.logger.setLevel(logging.DEBUG)

CU = "cuenta_2"
S._cuentas.clear(); S._cuentas[CU] = {"access_token": "AT", "user_id": "502960739", "nickname": "EVEREST"}
S._token_valido_cuenta = lambda c=None: True

# ── ML simulado ──────────────────────────────────────────────────────────────────────────────
SHIP = "48793813189"; PACK = "2000009999000001"
def orden_ml(oid, sku, cant=1, ship=SHIP, pack=PACK, status="paid"):
    return {"id": int(oid), "status": status, "pack_id": int(pack) if pack else None,
            "date_created": "2026-12-10T17:42:40.000-03:00", "date_closed": "2026-12-10T17:42:45.000-03:00",
            "buyer": {"nickname": "COMPRADOR"}, "total_amount": 100, "currency_id": "UYU", "tags": [],
            "order_items": [{"item": {"id": "MLU" + sku, "title": "Producto " + sku, "seller_sku": sku,
                                      "variation_attributes": []}, "quantity": cant, "unit_price": 100}],
            "shipping": {"id": int(ship) if ship else None, "logistic_type": "self_service"}}
ORD = {"2000020128280642": orden_ml("2000020128280642", "8703"),
       "2000020128282348": orden_ml("2000020128282348", "4537"),
       "2000020128282350": orden_ml("2000020128282350", "9535VERD"),
       "2000020100000001": orden_ml("2000020100000001", "OTRO", ship="48700000001", pack=None)}
ML = {"busqueda": ["2000020128282350", "2000020100000001"],    # la búsqueda todavía ve 1 de las 3
      "pack": ["2000020128280642", "2000020128282348", "2000020128282350"],
      "uds_envio": {SHIP: 3, "48700000001": 1}, "pack_falla": False}
llamadas = []

class R:
    def __init__(self, code, j): self.status_code = code; self._j = j
    def json(self): return self._j

def ml_get(ruta, cuenta_id, params=None):
    llamadas.append(ruta)
    if ruta == "/orders/search":
        res = [ORD[o] for o in ML["busqueda"]]
        return R(200, {"results": res if not (params or {}).get("offset") else [], "paging": {"total": len(res)}})
    if ruta.startswith("/orders/"):
        o = ORD.get(ruta.split("/")[-1]); return R(200, o) if o else R(404, {})
    if ruta.startswith("/packs/"):
        if ML["pack_falla"]: return R(500, {})
        return R(200, {"id": ruta.split("/")[-1], "orders": [{"id": int(o)} for o in ML["pack"]]})
    if ruta.startswith("/shipments/"):
        sid = ruta.split("/")[-1]
        return R(200, {"status": "ready_to_ship", "substatus": "ready_to_print", "logistic": {"type": "self_service"},
                       "order_id": 0, "shipping_items": [{"quantity": ML["uds_envio"].get(sid, 1)}]})
    if ruta == "/items":
        return R(200, [])
    return R(404, {})
S._ml_get_cuenta = ml_get

def limpiar():
    S._pedidos_ml.clear(); S._ordenes_ml_cache.clear(); S._packs_ml_cache.clear()
    S._incompleto_desde.clear(); S._incompleto_avisado.clear(); llamadas.clear(); cap.lineas.clear()

def entrada_del_envio(ship=SHIP):
    es = [p for p in S._pedidos_ml.values() if str(p.get("shipping_id")) == ship]
    return es

def skus(p): return sorted((i["sku"], i["cantidad"]) for i in p["items"])

def pedido_webhook(oid):
    p = S._pedido_desde_orden(ORD[oid], CU); p["_via_webhook"] = True; return p

C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
def lista(): return {p["order_id"]: p for p in C.get("/api/pedidos", headers=K).get_json()["pedidos"]}

# ── 1. el incidente exacto ───────────────────────────────────────────────────────────────────
print("1) incidente del 10/12: el webhook junta las 3 órdenes y el refresco ve 1 sola")
limpiar()
for oid in ("2000020128280642", "2000020128282348", "2000020128282350"):
    S._registrar_orden_webhook(CU, pedido_webhook(oid))
e = entrada_del_envio()
check("el webhook armó UN pedido con los 3 productos", len(e) == 1 and len(e[0]["items"]) == 3, [skus(x) for x in e])
S._refresh_pedidos_worker_cuenta_impl(CU)
e = entrada_del_envio()
check("después del refresco sigue siendo UN pedido…", len(e) == 1, [skus(x) for x in e])
check("…con los 3 productos (antes quedaba solo 9535VERD)",
      e and skus(e[0]) == [("4537", 1), ("8703", 1), ("9535VERD", 1)], e and skus(e[0]))
check("…y las 3 órdenes", e and sorted(e[0]["_orders_agrupadas"]) == sorted(ML["pack"]), e and e[0].get("_orders_agrupadas"))
check("queda en el log que se completó", any("completado con las órdenes" in l for l in cap.lineas), cap.lineas[-5:])
check("la app lo ve completo en /api/pedidos", any(skus(p) == [("4537", 1), ("8703", 1), ("9535VERD", 1)]
                                                    for p in lista().values()), list(lista()))
check("el otro envío (completo) no cambió", skus(S._pedidos_ml["2000020100000001"]) == [("OTRO", 1)])

# ── 2. sin webhook: las órdenes salen del pack de ML ─────────────────────────────────────────
print("2) el webhook no avisó: el servidor busca las órdenes del pack")
limpiar()
S._refresh_pedidos_worker_cuenta_impl(CU)
e = entrada_del_envio()
check("se completa con las órdenes del pack", len(e) == 1 and len(e[0]["items"]) == 3, [skus(x) for x in e])
check("consultó el pack a ML", any(r.startswith("/packs/") for r in llamadas), llamadas)

# ── 3. no se suman órdenes que no corresponden ───────────────────────────────────────────────
print("3) solo se suman órdenes pagas y del MISMO envío")
limpiar()
ORD["2000020128282348"]["status"] = "cancelled"
ORD["2000020128280642"]["shipping"]["id"] = 48799999999        # otra etiqueta del mismo pack
S._refresh_pedidos_worker_cuenta_impl(CU)
e = entrada_del_envio()
check("una cancelada y una de otro envío no entran", len(e) == 1 and skus(e[0]) == [("9535VERD", 1)], e and skus(e[0]))
ORD["2000020128282348"]["status"] = "paid"; ORD["2000020128280642"]["shipping"]["id"] = int(SHIP)

# ── 4. /api/pedidos: lo incompleto no se ofrece (unos minutos) ───────────────────────────────
print("4) mientras siga incompleto, /api/pedidos no lo ofrece")
limpiar()
ML["pack_falla"] = True                                           # ML no deja completarlo
S._refresh_pedidos_worker_cuenta_impl(CU)
e = entrada_del_envio()
check("(ML no respondió el pack: queda incompleto)", len(e) == 1 and skus(e[0]) == [("9535VERD", 1)], e and skus(e[0]))
l = lista()
check("NO aparece en la lista (no puede entrar a medias en un lote)", "2000020128282350" not in l, list(l))
check("los demás pedidos aparecen normal", "2000020100000001" in l, list(l))
S._incompleto_desde[(CU, SHIP)] -= S._OCULTAR_INCOMPLETO_S + 1   # pasaron 10 minutos
l = lista()
check("pasados 10 min aparece igual (no se pierde la venta)", "2000020128282350" in l, list(l))
check("…y queda en el log", any("sigue incompleto" in x for x in cap.lineas), cap.lineas[-3:])
n_log = sum("sigue incompleto" in x for x in cap.lineas); lista()
check("…una sola vez", sum("sigue incompleto" in x for x in cap.lineas) == n_log)
ML["pack_falla"] = False; S._packs_ml_cache.clear()
S._refresh_pedidos_worker_cuenta_impl(CU)
l = lista()
check("cuando se completa vuelve a aparecer con los 3", any(len(p["items"]) == 3 for p in l.values()), list(l))
check("…y se olvida el reloj de 'incompleto'", (CU, SHIP) not in S._incompleto_desde)

# ── 5. pedidos normales: sin cambios ni llamadas de más ──────────────────────────────────────
print("5) pedidos normales: igual que antes")
limpiar()
ML["busqueda"] = ["2000020128280642", "2000020128282348", "2000020128282350", "2000020100000001"]
S._refresh_pedidos_worker_cuenta_impl(CU)
check("búsqueda completa: un pedido con los 3, como antes", len(entrada_del_envio()) == 1
      and len(entrada_del_envio()[0]["items"]) == 3)
check("no consulta packs ni órdenes sueltas si nada está incompleto",
      not any(r.startswith(("/packs/", "/orders/2")) for r in llamadas), [r for r in llamadas if r != "/orders/search"][:5])
check("sin 'unidades_envio' (ML no lo dijo) nunca se oculta",
      S._ocultar_por_incompleto({"shipping_id": "1", "items": [{"cantidad": 1}], "_cuenta": CU}) is False)
check("un pedido sin envío nunca se oculta",
      S._ocultar_por_incompleto({"shipping_id": "", "unidades_envio": 5, "items": [], "_cuenta": CU}) is False)

# ── 6. webhook: una orden sola de un envío de 3 no se ofrece hasta que llegan las otras ─────
print("6) webhook: la 1a orden de un envío de 3 no se ofrece sola")
limpiar()
orig_thread = S.threading.Thread
class SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None): self.t = target; self.a = args; self.k = kwargs or {}
    def start(self): self.t(*self.a, **self.k)
orig_get = S.requests.get
import time as _t; _orig_sleep = _t.sleep
S.threading.Thread = SyncThread; _t.sleep = lambda s: None
S.requests.get = lambda url, headers=None, timeout=None, **k: ml_get(url.replace(S.ML_API_URL, ""), CU)
try:
    S._procesar_notificacion_orden("2000020128282350", "502960739")
    p = S._pedidos_ml.get("2000020128282350")
    check("llega la 1a orden: el servidor anota que el envío lleva 3 unidades", p and p.get("unidades_envio") == 3,
          p and p.get("unidades_envio"))
    check("…y NO la ofrece sola en /api/pedidos", "2000020128282350" not in lista(), list(lista()))
    S._procesar_notificacion_orden("2000020128282348", "502960739")
    S._procesar_notificacion_orden("2000020128280642", "502960739")
    e = entrada_del_envio()
    check("llegan las otras dos: UN pedido con los 3", len(e) == 1 and len(e[0]["items"]) == 3, [skus(x) for x in e])
    check("…y ahora sí se ofrece completo", any(len(x["items"]) == 3 for x in lista().values()), list(lista()))
finally:
    S.threading.Thread = orig_thread; _t.sleep = _orig_sleep; S.requests.get = orig_get

print(f"\nRESULTADO envío incompleto: {ok} ok, {fa} fallas")
sys.exit(1 if fa else 0)
