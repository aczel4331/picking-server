"""4.1.39 (log 22/11 y 24/11/2026: la misma venta se armó dos veces): una venta ya impresa NO vuelve a entrar en
un lote nuevo aunque ML todavía la muestre 'ready_to_print', aunque el refresco de ML pise la marca y aunque el
lote nuevo vacíe la lista de impresas del lote. Servidor en memoria y métodos reales de la app. Nada contra producción."""
import os, sys, json, tempfile, time
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, PICKING_API_KEY="everest2024", APP_SECRET_KEY="s" * 40, ML_APP_ID="x",
                  ML_SECRET_KEY="x", ML_API_URL="http://127.0.0.1:1")
sys.path.insert(0, REPO); os.chdir(REPO)
import server as S
import app_deposito as A
from datetime import datetime, timedelta

ok = fa = 0
def check(n, c, x=""):
    global ok, fa
    print(("  OK    " if c else "  FALLA ") + n + ("" if c else "  -> " + str(x)[:220]))
    if c: ok += 1
    else: fa += 1

OID, OTRA = "2000019754027348", "2000019755091350"
def venta(oid, sku):
    return {"order_id": oid, "shipping_id": "44" + oid[-8:], "_cuenta": "cuenta_2", "comprador": "B", "impreso": False,
            "logistica": "self_service", "substatus": "ready_to_print", "estado_envio": "ready_to_ship", "tipo": "flex",
            "fecha": "2026-11-24", "items": [{"sku": sku, "item_id": "MLU1", "titulo": "P", "cantidad": 6}]}
S._cuentas["cuenta_2"] = {"access_token": "AT", "refresh_token": "RT", "expires_at": datetime.now() + timedelta(hours=5),
                          "user_id": "1", "nickname": "EVEREST"}
S._pedidos_ml[OID] = venta(OID, "2557"); S._pedidos_ml[OTRA] = venta(OTRA, "6986")
C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
ID = {"usuario": "francisco", "cuenta_id": "cuenta_2", "canal": "flex"}
def lote(lid, colecta):
    return {"fase": 1, "grupos": [{"pasillo": "P", "items": [{"sku": "2557", "nombre": "x", "req": 6, "pasillo": "P", "estanteria": ""}]}],
            "colecta": colecta, "colecta_completa": False, "total_skus": 1, "total_uds": 6, "pedidos": {}, "operario": "F",
            "lote_id": lid, **ID}
def pedidos():
    return {p["order_id"]: p for p in C.get("/api/pedidos", headers=K).get_json()["pedidos"]}

print("1) servidor: la venta impresa queda marcada aunque ML no lo sepa todavía")
C.post("/api/subir_estado", headers=K, json=lote("LA", {"2557": 6}))
check("antes de imprimir: sin marca", not pedidos()[OID].get("impreso_logibot"))
C.post(f"/api/fase2/marcar-impresa/{OID}", headers=K, json=ID)
check("la PC avisa que la imprimió → la lista la trae marcada", bool(pedidos()[OID].get("impreso_logibot")))
check("…la otra venta no", not pedidos()[OTRA].get("impreso_logibot"))
S._pedidos_ml[OID] = venta(OID, "2557")                 # refresco de ML: llega de nuevo 'ready_to_print', impreso=False
check("el refresco de ML no le borra la marca", bool(pedidos()[OID].get("impreso_logibot")))
C.post("/api/subir_estado", headers=K, json=lote("LB", {}))   # lote nuevo: vacía etiquetas_impresas del lote
e = C.get("/api/estado?usuario=francisco&cuenta_id=cuenta_2&canal=flex", headers=K).get_json()
check("el lote nuevo vació su lista de impresas (como siempre)", OID not in (e.get("etiquetas_impresas") or []), e.get("etiquetas_impresas"))
d = C.get(f"/api/pedidos/impreso/{OID}", headers=K).get_json()
check("…pero el control 'ya impresa' la sigue viendo", d.get("impreso") is True and d.get("fuente") == "logibot", d)
_disco = json.load(open(os.path.join(DATA, "impresas_logibot.json"), encoding="utf-8"))
check("el registro quedó en disco (v2, por envío)", _disco.get("v") == 2 and any(
      OID in (r.get("orders") or []) and r.get("estado") == "confirmada" for r in _disco["registros"].values()), _disco)
S._impresas_logibot.clear(); S._impresas_cargar()
check("…y sobrevive a un reinicio del servidor", bool(pedidos()[OID].get("impreso_logibot")))
_rid = S._impresa_info(OID)["rid"]
S._impresas_logibot[_rid]["ts"] = time.time() - 8 * 86400
check("pasados 7 días deja de contar (para entonces ML ya la marcó)", not pedidos()[OID].get("impreso_logibot"))
S._impresas_logibot[_rid]["ts"] = time.time()
r = C.post("/api/pedidos/marcar_impreso/" + OTRA, headers=K)
check("marcar_impreso (otra ruta) también registra", bool(pedidos()[OTRA].get("impreso_logibot")), r.status_code)
S._impresas_logibot.pop((S._impresa_info(OTRA) or {}).get("rid"), None); S._impresas_reindexar()

print("2) app: la lista de Pedidos ML y el lote nuevo la dejan afuera")
A._dir_datos_usuario = lambda: DATA          # el registro local va a la carpeta de prueba, no al proyecto
class Fake(A.AsistenteDepositoApp):
    def __init__(self): pass
app = Fake()
ml = pedidos()
check("con la marca del servidor: no es imprimible (no entra al lote)", not app._ml_en_scope(ml[OID], "flex", True))
check("la otra venta sí", app._ml_en_scope(ml[OTRA], "flex", True))
check("…también en la vista normal ('de hoy')", not app._ml_en_scope(ml[OID], "flex", False))
sin_marca = venta(OID, "2557")
check("sin ninguna marca (servidor sin el dato): sería imprimible — el caso del 22 y 24/11", app._ml_en_scope(sin_marca, "flex", True))
app._ml_pedidos = {OID: sin_marca}
app._registrar_impresa_local(OID)
check("al imprimir, esta PC la anota y deja de ser imprimible aunque el servidor no conteste", not app._ml_en_scope(venta(OID, "2557"), "flex", True))
check("…y queda marcada en su lista de Pedidos ML", bool(app._ml_pedidos[OID].get("impreso_logibot")))
check("el registro local va a la carpeta de datos", os.path.exists(os.path.join(DATA, "impresas_recientes.json")))
app2 = Fake()
check("…y sobrevive a reabrir la app", not app2._ml_en_scope(venta(OID, "2557"), "flex", True))
app2._impresas_locales()[OID]["ts"] = time.time() - 6 * 86400
check("(4.1.40) a los 6 días todavía cuenta", not app2._ml_en_scope(venta(OID, "2557"), "flex", True))
app2._impresas_locales()[OID]["ts"] = time.time() - 8 * 86400
check("pasados 7 días deja de contar (4.1.40: antes 3)", app2._ml_en_scope(venta(OID, "2557"), "flex", True))
check("una venta impresa que ML ya marcó 'printed' sigue afuera (como siempre)",
      not app._ml_en_scope(dict(venta(OTRA, "6986"), substatus="printed"), "flex", True))

print(f"\nRESULTADO reimpresión: {ok} ok, {fa} fallas"); sys.exit(1 if fa else 0)
