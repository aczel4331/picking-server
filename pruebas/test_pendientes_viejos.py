"""17/12/2026: ML mandó a la colecta del día 233 ventas de Colecta "Para Navidad" compradas semanas antes
(etiqueta lista para imprimir). El servidor buscaba solo las ventas de los últimos 3 días (la app pide 7) y
cada refresco reemplazaba la lista entera: nunca llegaban a las PCs. Ahora la búsqueda de pendientes mira
45 días, suma las Colecta retenidas que ML ya liberó y no corta las más viejas. ML simulado; nada contra
producción."""
import os, sys, json, tempfile, logging
from datetime import datetime, timedelta, timezone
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

UY = timezone(timedelta(hours=-3))
HOY = datetime.now(UY)
def iso(d): return d.strftime("%Y-%m-%dT%H:%M:%S.000-03:00")
def hace(dias): return HOY - timedelta(days=dias)

# ── ML simulado ──────────────────────────────────────────────────────────────────────────────
ORD, SHIP = {}, {}
def alta(oid, ship, dias, substatus="ready_to_print", logistica="cross_docking", status_env="ready_to_ship",
         buffering=None, entrega=None, handling=None, sku=None):
    ORD[oid] = {"id": int(oid), "status": "paid", "pack_id": None,
                "date_created": iso(hace(dias)), "date_closed": iso(hace(dias)),
                "buyer": {"nickname": "C" + oid[-4:]}, "total_amount": 100, "currency_id": "UYU", "tags": ["paid"],
                "order_items": [{"item": {"id": "MLU" + oid[-6:], "title": "Prod " + oid[-4:],
                                          "seller_sku": sku or ("SKU" + oid[-4:]), "variation_attributes": []},
                                 "quantity": 1, "unit_price": 100}],
                "shipping": {"id": int(ship)}}
    lt = {}
    if buffering is not None: lt["buffering"] = {"date": buffering}
    if entrega:  lt["estimated_delivery_time"] = {"date": entrega}
    if handling: lt["estimated_handling_limit"] = {"date": handling}
    SHIP[ship] = {"status": status_env, "substatus": substatus, "logistic": {"type": logistica},
                  "lead_time": lt, "shipping_items": [{"quantity": 1}]}

llamadas = []
ML = {"rechaza_buffered": False}
class R:
    def __init__(self, code, j): self.status_code = code; self._j = j
    def json(self): return self._j

def _ts(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))

def ml_get(ruta, cuenta_id, params=None):
    params = params or {}
    llamadas.append((ruta, dict(params)))
    if ruta == "/orders/search":
        sub = params.get("shipping.substatus")
        if sub == "buffered" and ML["rechaza_buffered"]:
            return R(400, {"message": "invalid filter"})
        desde = _ts(params["order.date_created.from"]); hasta = _ts(params["order.date_created.to"])
        res = [o for o in ORD.values()
               if (sub is None or SHIP[str(o["shipping"]["id"])]["substatus"] == sub)
               and desde <= _ts(o["date_created"]) <= hasta]
        res.sort(key=lambda o: o["date_created"], reverse=True)
        off, lim = int(params.get("offset", 0)), int(params.get("limit", 50))
        return R(200, {"results": res[off:off + lim], "paging": {"total": len(res)}})
    if ruta.startswith("/shipments/"):
        sd = SHIP.get(ruta.split("/")[-1])
        return R(200, dict(sd, order_id=0)) if sd else R(404, {})
    if ruta == "/items":
        return R(200, [])
    return R(404, {})
S._ml_get_cuenta = ml_get

def limpiar():
    ORD.clear(); SHIP.clear(); llamadas.clear(); cap.lineas.clear()
    S._pedidos_ml.clear(); S._buffered_omitidos.clear(); S._buffered_rechazado["avisado"] = False
    ML["rechaza_buffered"] = False

C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
def lista(): return {p["order_id"]: p for p in C.get("/api/pedidos", headers=K).get_json()["pedidos"]}
def busquedas(sub): return [p for r, p in llamadas if r == "/orders/search" and p.get("shipping.substatus") == sub]

# Regla de la app 4.1.42 (_es_pedido_impreso, app_deposito.py ~4772): ¿la esconde de "hoy"?
def app_la_esconde(p):
    hoy = HOY.date()
    def f(v):
        v = (v or "").strip()
        if not v: return None
        return _ts(v).astimezone(UY).date() if "T" in v else datetime.strptime(v[:10], "%Y-%m-%d").date()
    comp = [d for d in (f(p.get("limite_despacho")), f(p.get("handling_limit")), f(p.get("delivery_time"))) if d]
    if comp: return min(comp) > hoy
    cierre = f(p.get("fecha_cierre_ts") or p.get("fecha_ts"))
    return bool(cierre and cierre > hoy)

# ── 1. el caso de hoy ────────────────────────────────────────────────────────────────────────
print("1) venta Colecta 'Para Navidad' comprada hace 22 días, etiqueta lista")
limpiar()
alta("2000019790151318", "48600000001", 22)                       # Navidad
alta("2000020285635518", "48865995230", 0)                         # de hoy
alta("2000019790000001", "48600000002", 22, substatus="printed")   # ya impresa: no es pendiente
alta("2000019790000002", "48600000003", 22, substatus="delivered", status_env="delivered")
S._refresh_pedidos_worker_cuenta_impl(CU)
l = lista()
check("la de Navidad aparece en /api/pedidos", "2000019790151318" in l, sorted(l))
check("la de hoy también", "2000020285635518" in l, sorted(l))
check("impresa y entregada no entran", "2000019790000001" not in l and "2000019790000002" not in l, sorted(l))
b = busquedas("ready_to_print")
check("a ML se le pide 'ready_to_print'", bool(b))
check("con ventana de 45 días (antes 3)",
      b and _ts(b[0]["order.date_created.from"]).date() <= (datetime.now() - timedelta(days=44)).date(),
      b and b[0]["order.date_created.from"])
for _ in range(3):
    S._refresh_pedidos_worker_cuenta_impl(CU)
check("sobrevive a 3 refrescos seguidos", "2000019790151318" in lista())
check("el log cuenta las compradas hace más de 3 días",
      any("comprados hace más de 3 días" in x for x in cap.lineas), cap.lineas[-3:])
check("la app 4.1.42 la muestra hoy (no la esconde)", not app_la_esconde(lista()["2000019790151318"]))

# ── 2. el botón Actualizar de la app manda fecha_desde = hoy - 7 días ───────────────────────
print("2) el refresco con fecha_desde de 7 días (botón Actualizar) no la saca")
llamadas.clear()
S._refresh_pedidos_worker_cuenta_impl(CU, (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"),
                                      datetime.now().strftime("%Y-%m-%d"))
check("sigue en la lista", "2000019790151318" in lista())
b = busquedas("ready_to_print")
check("la ventana usada sigue siendo de 45 días",
      b and _ts(b[0]["order.date_created.from"]).date() <= (datetime.now() - timedelta(days=44)).date(),
      b and b[0]["order.date_created.from"])
S._refresh_pedidos_worker_cuenta_impl(CU, (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d"), None)
b = busquedas("ready_to_print")
check("un fecha_desde MÁS viejo se respeta (60 días)",
      _ts(b[-1]["order.date_created.from"]).date() <= (datetime.now() - timedelta(days=59)).date(),
      b[-1]["order.date_created.from"])

# ── 3. muchas pendientes: no se cortan las más viejas ────────────────────────────────────────
print("3) 460 pendientes: entran todas, también las más viejas")
limpiar()
for i in range(459):
    alta(f"20000202{i:08d}", f"4886{i:07d}", 0 if i < 300 else 2)
alta("2000019790151318", "48600000001", 22)
S._refresh_pedidos_worker_cuenta_impl(CU)
l = lista()
check("las 460 están (antes el tope de 400 cortaba las viejas)", len(l) == 460, len(l))
check("la más vieja (Navidad) está", "2000019790151318" in l)

# ── 4. Colecta retenida por ML (buffered) ────────────────────────────────────────────────────
print("4) Colecta retenida: entra solo si ML ya la liberó")
limpiar()
alta("2000019790200001", "48600000011", 20, substatus="buffered", buffering=iso(HOY.replace(hour=0, minute=1)))
alta("2000019790200002", "48600000012", 20, substatus="buffered", buffering=iso(hace(-2)))   # pasado mañana
alta("2000019790200003", "48600000013", 20, substatus="buffered")                           # sin fecha
alta("2000019790200004", "48600000014", 20, substatus="buffered", logistica="self_service",
     buffering=iso(HOY.replace(hour=0, minute=1)))                                          # Flex
alta("2000020285000009", "48865000009", 0)
S._refresh_pedidos_worker_cuenta_impl(CU)
l = lista()
check("liberada hoy: entra como lista para imprimir",
      "2000019790200001" in l and l["2000019790200001"]["substatus"] == "ready_to_print",
      l.get("2000019790200001"))
check("retenida hasta pasado mañana: no entra", "2000019790200002" not in l)
check("retenida sin fecha: no entra", "2000019790200003" not in l)
check("Flex retenida: no entra", "2000019790200004" not in l)
check("la normal de hoy sigue", "2000020285000009" in l)
check("el log cuenta la liberada", any("1 liberados de buffered" in x for x in cap.lineas), cap.lineas[-3:])
n_ship = sum(1 for r, _ in llamadas if r == "/shipments/48600000012")
S._refresh_pedidos_worker_cuenta_impl(CU)
check("la retenida con fecha futura no se reconsulta en cada refresco (10 min)",
      sum(1 for r, _ in llamadas if r == "/shipments/48600000012") == n_ship)
check("la liberada sigue después de otro refresco", "2000019790200001" in lista())
ML["rechaza_buffered"] = True; cap.lineas.clear()
S._refresh_pedidos_worker_cuenta_impl(CU); S._refresh_pedidos_worker_cuenta_impl(CU)
check("si ML no acepta el filtro buffered, las listas para imprimir siguen", "2000020285000009" in lista())
check("…y el aviso queda en el log una sola vez",
      sum("no acepta shipping.substatus=buffered" in x for x in cap.lineas) == 1, cap.lineas)

# ── 5. fecha de entrega al comprador en una Colecta vieja ───────────────────────────────────
print("5) Colecta vieja con fecha de ENTREGA futura (24/12): la app no la esconde")
limpiar()
alta("2000019790300001", "48600000021", 22, entrega=iso(hace(-7)))
alta("2000020285300002", "48865300002", 0, entrega=iso(hace(-7)))                         # de hoy
alta("2000019790300003", "48600000023", 22, entrega=iso(hace(-7)), handling=iso(hace(-2)))  # despacho otro día
S._refresh_pedidos_worker_cuenta_impl(CU)
l = lista()
v = l.get("2000019790300001", {})
check("la vieja viaja con delivery_time vacío y delivery_time_ml con la fecha",
      v.get("delivery_time") == "" and v.get("delivery_time_ml"), v)
check("…y la app 4.1.42 la muestra hoy", v and not app_la_esconde(v))
check("en memoria no se tocó", S._pedidos_ml["2000019790300001"].get("delivery_time"))
h = l.get("2000020285300002", {})
check("una venta de hoy no cambia (comportamiento de siempre)",
      h.get("delivery_time") and "delivery_time_ml" not in h, h)
d = l.get("2000019790300003", {})
check("con handling_limit futuro (despacho otro día) no se toca", d.get("delivery_time") and "delivery_time_ml" not in d, d)

# ── 6. etiqueta de un pedido que no está: nunca la de otro ───────────────────────────────────
print("6) /api/etiqueta de un pedido que no está en la lista")
limpiar()
alta("2000020285400001", "48865400001", 0)
S._refresh_pedidos_worker_cuenta_impl(CU)
pedidas = []
_orig_get = S.requests.get
S.requests.get = lambda url, *a, **k: (pedidas.append(url), R(500, {}))[1]
try:
    r = C.get("/api/etiqueta/2000020299999999", headers=K)      # mismos 8 primeros dígitos que la de arriba
finally:
    S.requests.get = _orig_get
check("responde 404 (no está en la lista)", r.status_code == 404, r.status_code)
check("no pidió a ML la etiqueta de otro pedido", not any("shipment_labels" in u for u in pedidas), pedidas)

print(f"\nRESULTADO pendientes viejos: {ok} ok, {fa} fallas")
sys.exit(1 if fa else 0)
