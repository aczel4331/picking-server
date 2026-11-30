"""29/11/2026 (alejandro): dos copias de Logibot con el mismo lote. Una hizo "Agregar al lote" (147 -> 197 SKUs);
la otra seguía con el lote viejo y lo volvía a subir cada pocos segundos: el lote alternaba 147/197, el celular
no mostraba lo agregado y la copia vieja pasó el lote a Fase 2. El servidor ahora rechaza la versión vieja.
Flask test_client + carpeta temporal. Nada contra producción."""
import os, sys, tempfile, logging
sys.stdout.reconfigure(encoding="utf-8")
S_DIR = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(S_DIR)
os.environ.update(DATA_DIR=tempfile.mkdtemp(), PICKING_API_KEY="everest2024", APP_SECRET_KEY="s" * 40,
                  ML_APP_ID="x", ML_SECRET_KEY="x", ML_API_URL="http://127.0.0.1:1")
sys.path.insert(0, REPO); os.chdir(REPO)
import server as S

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

C = S.app.test_client(); K = {"X-API-Key": "everest2024"}
ID = {"usuario": "alejandro", "cuenta_id": "cuenta_2", "canal": "flex"}
Q = "usuario=alejandro&cuenta_id=cuenta_2&canal=flex"

def lote(lid, skus, colecta=None, fase=1, extra=None):
    req = dict({s: 1 for s in skus}, **(extra or {}))
    return {"fase": fase, "grupos": [{"pasillo": "P", "items": [{"sku": s, "nombre": s, "req": q, "pasillo": "P",
                                                                  "estanteria": ""} for s, q in req.items()]}],
            "colecta": colecta or {}, "colecta_completa": False, "total_skus": len(req),
            "total_uds": sum(req.values()), "pedidos": {}, "operario": "A", "lote_id": lid, **ID}
def subir(p, inst="PC", auto_nuevo=True):
    if inst and "instancia" not in p: p = dict(p, instancia=inst)
    if auto_nuevo and inst and p.get("lote_id") and p.get("lote_id") != estado().get("lote_id"):
        p = dict(p, lote_nuevo=True)      # como la app: la 1a subida de un lote que generó
    return C.post("/api/subir_estado", headers=K, json=p).get_json()
def estado(): return C.get("/api/estado?" + Q, headers=K).get_json()
def skus(e): return sorted(it["sku"] for g in e.get("grupos", []) for it in g["items"])

VIEJO = [f"S{i}" for i in range(147)]
NUEVO = VIEJO + [f"N{i}" for i in range(50)]

print("1) incidente del 29/11: la copia vieja vuelve a subir el lote de antes de 'Agregar al lote'")
check("lote nuevo de 147", subir(lote("L1", VIEJO)).get("ok") is True)
check("Agregar al lote -> 197", subir(lote("L1", NUEVO, {"S0": 1})).get("ok") is True and len(skus(estado())) == 197)
subir(lote("L1", VIEJO), inst="VIEJA")                                  # la otra ventana tenía el lote
r = subir(lote("L1", VIEJO, {s: 1 for s in VIEJO}, fase=2), inst="VIEJA")   # copia vieja: todo buscado y Fase 2
check("la copia vieja es RECHAZADA (lote_desactualizado)", r.get("ok") is False and r.get("lote_desactualizado") is True, r)
check("…y le dice cuántos SKUs tiene el lote vigente", r.get("total_skus") == 197, r)
e = estado()
check("el lote del servidor sigue con 197 (el celular ve lo agregado)", len(skus(e)) == 197, len(skus(e)))
check("…sigue en Fase 1 (la copia vieja no lo pasa a Fase 2)", e.get("fase") == 1, e.get("fase"))
check("…y su colecta no se mezcla", e.get("colecta") == {"S0": 1}, e.get("colecta"))
check("queda en el log del servidor", any("subida RECHAZADA" in l for l in cap.lineas))
check("la copia buena sigue subiendo normal", subir(lote("L1", NUEVO, {"S0": 1, "N0": 1})).get("ok") is True
      and estado().get("colecta") == {"S0": 1, "N0": 1})

print("2) lo que NO se rechaza")
check("subir el mismo lote vigente: ok", subir(lote("L1", NUEVO, {"S0": 1, "N0": 1})).get("ok") is True)
MENOS = [s for s in NUEVO if s != "N49"]                                 # suspender un pedido (versión nueva)
check("suspender un pedido (lote más chico NUEVO): ok", subir(lote("L1", MENOS)).get("ok") is True
      and len(skus(estado())) == 196)
check("volver a agregarlo (vuelve a una versión anterior, pero más grande): ok",
      subir(lote("L1", NUEVO)).get("ok") is True and len(skus(estado())) == 197)
check("un envío completado (sube la cantidad de un SKU): ok",
      subir(lote("L1", NUEVO, extra={"S1": 3})).get("ok") is True)
check("lote nuevo con OTRO lote_id y el contenido viejo: ok", subir(lote("L2", VIEJO)).get("ok") is True
      and len(skus(estado())) == 147)
check("…y en el lote nuevo la historia arranca de cero", estado().get("lote_id") == "L2"
      and subir(lote("L2", VIEJO)).get("ok") is True)
d = dict(lote("L3", VIEJO)); d.pop("lote_id")                            # PC vieja sin lote_id
check("app sin lote_id: comportamiento de antes", subir(d, inst="").get("ok") is True)

print("3) 4.1.41 con 'instancia': agregar un pedido y suspenderlo (vuelve EXACTO al lote de antes)")
def subi(lid, sk, inst, **k): return subir(dict(lote(lid, sk, **k), instancia=inst))
check("ventana A abre el lote", subi("L4", VIEJO, "A").get("ok") is True)
check("ventana B (otra copia) sube el mismo lote", subi("L4", VIEJO, "B").get("ok") is True)
check("A hace Agregar al lote", subi("L4", NUEVO, "A").get("ok") is True)
check("B (nunca vio lo agregado) vuelve a subir el viejo: RECHAZADA",
      subi("L4", VIEJO, "B").get("lote_desactualizado") is True and len(skus(estado())) == 197)
check("A suspende justo lo agregado (vuelve a 147): ACEPTADA", subi("L4", VIEJO, "A").get("ok") is True
      and len(skus(estado())) == 147)
check("A vuelve a agregar: ok", subi("L4", NUEVO, "A").get("ok") is True and len(skus(estado())) == 197)
check("A reabierta (instancia nueva C) sube el vigente y después suspende: ok",
      subi("L4", NUEVO, "C").get("ok") is True and subi("L4", VIEJO, "C").get("ok") is True)
e = estado()
check("/api/estado no expone los campos internos", "_inst_firma" not in e and "instancia" not in e
      and "_firmas_previas" not in e, sorted(e))

print("4) revisión: apps viejas, reanudar y datos raros")
check("4.1.40 (sin instancia) agrega y suspende justo eso: ACEPTADA (no queda trabada)",
      subir(lote("L5", VIEJO), inst="").get("ok") and subir(lote("L5", NUEVO), inst="").get("ok")
      and subir(lote("L5", VIEJO), inst="").get("ok") is True and len(skus(estado())) == 147)
subir(lote("L6", VIEJO), inst="I1"); subir(lote("L6", NUEVO), inst="I1")
check("ventana reabierta (instancia nueva) que RETOMA su sesión vieja: ACEPTADA",
      subir(dict(lote("L6", VIEJO), reanudar=True), inst="I2").get("ok") is True)
check("…y sigue subiendo normal", subir(lote("L6", VIEJO, {"S0": 1}), inst="I2").get("ok") is True)
subir(lote("L7", VIEJO), inst="J"); subir(lote("L7", NUEVO), inst="J")
raro = lote("L7", NUEVO); raro["grupos"][0]["items"].append(None)
r1 = C.post("/api/subir_estado", headers=K, json=dict(raro, instancia="J"))
r2 = C.post("/api/subir_estado", headers=K, json=dict(lote("L7", VIEJO), instancia="Z"))
check("un ítem inválido en el lote no da error 500", r1.status_code != 500 and r2.status_code != 500,
      (r1.status_code, r2.status_code))

print("5) mismo usuario en DOS PCs, cada una generó SU lote (antes se pisaban en bucle y se perdía lo buscado)")
P1 = [f"A{i}" for i in range(20)]; P2 = [f"B{i}" for i in range(30)]
check("PC1 genera L1 (lote_nuevo)", subir(dict(lote("LP1", P1), lote_nuevo=True), inst="PC1", auto_nuevo=False).get("ok") is True)
check("PC1 colecta A0", subir(lote("LP1", P1, {"A0": 1}), inst="PC1", auto_nuevo=False).get("ok") is True)
check("PC2 genera L2 (lote_nuevo): reemplaza a L1, como siempre",
      subir(dict(lote("LP2", P2), lote_nuevo=True), inst="PC2", auto_nuevo=False).get("ok") is True and estado().get("lote_id") == "LP2")
check("PC2 colecta B0", subir(lote("LP2", P2, {"B0": 1}), inst="PC2", auto_nuevo=False).get("ok") is True)
r = subir(lote("LP1", P1, {"A0": 1, "A1": 1}), inst="PC1", auto_nuevo=False)
check("PC1 sigue subiendo L1: RECHAZADA (motivo otro_lote), no pisa L2",
      r.get("lote_desactualizado") is True and r.get("motivo") == "otro_lote", r)
e = estado()
check("…el servidor/celular siguen en L2 con su colecta intacta", e.get("lote_id") == "LP2"
      and e.get("colecta") == {"B0": 1} and len(skus(e)) == 30, (e.get("lote_id"), e.get("colecta")))
check("…queda en el log", any("generado en otra PC" in l for l in cap.lineas))
for i in range(10):                                                     # alternan 10 veces: nunca se resetea
    subir(lote("LP1", P1, {"A0": 1}), inst="PC1", auto_nuevo=False); subir(lote("LP2", P2, {"B0": 1, f"B{i}": 1}), inst="PC2", auto_nuevo=False)
check("10 alternancias: L2 nunca pierde su colecta", estado().get("colecta", {}).get("B9") == 1
      and estado().get("lote_id") == "LP2", estado().get("colecta"))
check("PC1 RETOMA su sesión (reanudar): se acepta (decide el operario)",
      subir(dict(lote("LP1", P1, {"A0": 1}), reanudar=True), inst="PC1", auto_nuevo=False).get("ok") is True)
check("PC1 genera un lote NUEVO L3: se acepta", subir(dict(lote("LP3", P1), lote_nuevo=True), inst="PC1", auto_nuevo=False).get("ok") is True)
check("app vieja sin instancia con otro lote_id: comportamiento de antes (se acepta)",
      subir(lote("LP4", P2), inst="").get("ok") is True)

print(f"\nRESULTADO lote viejo: {ok} ok, {fa} fallas")
sys.exit(1 if fa else 0)
