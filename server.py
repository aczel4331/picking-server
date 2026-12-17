"""
server.py — Sistema de Picking integrado con MercadoLibre (Uruguay)
====================================================================
VERSION: 2.1.0 — Auto-token + Persistencia Railway
"""

SERVER_VERSION = "2.1.0"

import os, json, threading, time, requests, logging, re
try:   # Linux (Railway): 2 arenas de malloc en vez de 8 por CPU → menos RAM retenida por los hilos
    import ctypes as _ctypes
    _ctypes.CDLL("libc.so.6").mallopt(-8, 2)   # M_ARENA_MAX
except Exception:
    pass
from datetime import datetime, timedelta, timezone
from flask import (Flask, jsonify, request, render_template_string,
                   session, redirect, url_for, Response)
from functools import wraps

# ── Logging centralizado ──────────────────────────────────────────────────────
# En produccion: solo INFO y superior — elimina el spam de DEBUG
# Para activar DEBUG temporalmente: variable de entorno LOG_LEVEL=DEBUG
_LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%d/%m %H:%M:%S"
)
logger = logging.getLogger("server")
# Silenciar loggers ruidosos de librerias externas
logging.getLogger("werkzeug").setLevel(logging.WARNING)
logging.getLogger("waitress").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("requests").setLevel(logging.WARNING)

# ── App ───────────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = os.environ.get("APP_SECRET_KEY", "").strip() or os.urandom(24).hex()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"   # la cookie del panel no viaja en pedidos de otros sitios
_lock = threading.Lock()

# ── Templates HTML ─────────────────────────────────────────────────────────────
_TEMPLATES_DIR      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
_template_cache     = {}
_TEMPLATES_NO_CACHE = os.environ.get("TEMPLATES_NO_CACHE", "").strip() == "1"

def _leer_template(nombre):
    if not _TEMPLATES_NO_CACHE and nombre in _template_cache:
        return _template_cache[nombre]
    ruta = os.path.join(_TEMPLATES_DIR, nombre)
    try:
        with open(ruta, encoding="utf-8") as f:
            html = f.read()
        if not _TEMPLATES_NO_CACHE:
            _template_cache[nombre] = html
        return html
    except FileNotFoundError:
        return (f"<h1>Error: template '{nombre}' no encontrado</h1>"
                f"<p>Asegurate de que la carpeta <code>templates/</code> este "
                f"en el repositorio junto a server.py.</p>"), 500

# ── Estética común de los paneles web (paleta de la app de escritorio) ───────
# Va al final del <head> de cada panel: la fuente y templates/panel.css (colores y piezas comunes).
_HEAD_PANEL = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
               '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
               '<link href="https://fonts.googleapis.com/css2?family=Schibsted+Grotesk:wght@400;500;600;700;800'
               '&display=swap" rel="stylesheet"><link rel="stylesheet" href="/panel.css?v=2">')
_SECCIONES_PANEL = [("usuarios", "/admin/usuarios", "Usuarios"), ("estadisticas", "/estadisticas", "Estadísticas"),
                    ("etiquetas", "/etiquetas", "Etiquetas"), ("config", "/config", "Configuración"),
                    ("facturacion", "/facturacion", "Facturación")]


def _barra_panel(activa):
    """La misma barra de navegación en todos los paneles: las secciones del plan de la tienda,
    "Tiendas" para el admin de la plataforma y, si la tienda no tiene Mercado Libre conectado, el aviso
    con el botón para conectarlo."""
    tid = _tn().tid
    secciones = list(_SECCIONES_PANEL)
    if tid and _plan_de(tid) == "facturacion":
        secciones = [s for s in secciones if s[0] in ("facturacion", "usuarios")]
    if _admin_plataforma_sesion():
        secciones.append(("tiendas", "/admin/tiendas", "Tiendas"))
    actual = ' aria-current="page"'
    links = "".join(f'<a href="{url}"{actual if clave == activa else ""}>{texto}</a>'
                    for clave, url, texto in secciones)
    inicio = "/facturacion" if tid and _plan_de(tid) == "facturacion" else "/admin/usuarios"
    aviso = ""
    if tid and tid not in _cuentas:
        aviso = ('<div class="lb-aviso-ml" role="status"><span>Tu tienda todavía no está conectada a '
                 'Mercado Libre. Conectala para cargar facturas en tus ventas.</span>'
                 '<a class="lb-btn-ml" href="/facturacion/conectar-ml">Conectar Mercado Libre</a></div>')
    return (f'<header class="lb-barra"><a class="lb-marca" href="{inicio}">Logibot</a>'
            f'<nav class="lb-nav" aria-label="Secciones">{links}</nav>'
            f'<a class="lb-salir" href="/admin/logout">Salir</a></header>{aviso}')

# ── Config ML ─────────────────────────────────────────────────────────────────
ML_APP_ID     = os.environ.get("ML_APP_ID", "")
ML_SECRET_KEY = os.environ.get("ML_SECRET_KEY", "")
ML_SITE_ID    = os.environ.get("ML_SITE_ID", "MLU")
ML_AUTH_URL   = os.environ.get("ML_AUTH_URL", "https://auth.mercadolibre.com.uy")
ML_API_URL    = os.environ.get("ML_API_URL", "https://api.mercadolibre.com")
ML_REDIRECT   = os.environ.get("ML_REDIRECT_URI", "")
if not ML_REDIRECT:
    # Construir desde RAILWAY_PUBLIC_DOMAIN si está disponible
    _domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
    if _domain:
        ML_REDIRECT = f"https://{_domain}/auth/callback"

API_KEY           = os.environ.get("PICKING_API_KEY", "")
if not API_KEY:
    raise RuntimeError(
        "[STARTUP] Variable PICKING_API_KEY no definida en Railway. "
        "Agrégala en Settings → Variables.")
ML_TOKENS_ENV_KEY = "ML_TOKENS_JSON"
_SKU_DB_ENV_KEY   = "SKU_DB_JSON"

# ── Directorio de datos persistente ───────────────────────────────────────────
def _resolver_data_dir():
    """
    Resuelve el directorio de datos persistentes en orden de prioridad:
    1. Variable DATA_DIR definida en Railway → la más explícita
    2. /data → Railway Volume montado por convención (persiste entre redeploys)
    3. /tmp  → fallback volátil (se borra en cada redeploy)
    """
    candidatos = []
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        candidatos.append(env_dir)
    candidatos.append("/data")   # Railway Volume estándar
    candidatos.append("/tmp")    # último recurso — volátil

    for path in candidatos:
        try:
            os.makedirs(path, exist_ok=True)
            test = os.path.join(path, ".write_test")
            with open(test, "w") as f:
                f.write("ok")
            os.remove(test)
            if path == "/tmp":
                logger.warning(
                    "[DATA] ⚠ Usando /tmp — los datos SE PERDERAN en cada redeploy. "
                    "Para persistencia: Railway → tu servicio → Volumes → mount en /data")
            else:
                logger.info(f"[DATA] ✅ Persistencia activa en: {path}")
            return path
        except Exception as e:
            logger.debug(f"[DATA] '{path}' no disponible: {e}")

    os.makedirs("/tmp", exist_ok=True)
    return "/tmp"

DATA_DIR       = _resolver_data_dir()


def _secreto_persistente():
    """Clave para firmar sesiones y tokens. Si APP_SECRET_KEY no está definida se
    genera una vez y se guarda en DATA_DIR (sobrevive a los deploys)."""
    env = os.environ.get("APP_SECRET_KEY", "").strip()
    if env:
        return env
    ruta = os.path.join(DATA_DIR, ".app_secret")
    try:
        with open(ruta, encoding="utf-8") as f:
            v = f.read().strip()
        if len(v) >= 32:
            return v
    except Exception:
        pass
    import secrets as _sec
    v = _sec.token_hex(32)
    try:
        with open(ruta, "w", encoding="utf-8") as f:
            f.write(v)
        logger.info("[STARTUP] Clave de firma generada y guardada en DATA_DIR")
        return v
    except Exception as e:
        logger.warning(f"[STARTUP] No se pudo guardar la clave de firma ({e}): "
                       "las sesiones se pierden en cada reinicio. Definí APP_SECRET_KEY.")
        return None


_sec_k = _secreto_persistente()
if _sec_k:
    app.secret_key = _sec_k
LOTE_PATH      = os.path.join(DATA_DIR, "lote_estado.json")
ML_TOKENS_PATH = os.path.join(DATA_DIR, "ml_tokens.json")
USUARIOS_PATH  = os.path.join(DATA_DIR, "usuarios.json")
METRICAS_PATH   = os.path.join(DATA_DIR, "metricas.json")
CONFIG_APP_PATH  = os.path.join(DATA_DIR, "config_app.json")
ALERTAS_PATH     = os.path.join(DATA_DIR, "alertas_sin_stock.json")
ETIQUETAS_DIR    = os.path.join(DATA_DIR, "etiquetas")
LOTES_DIR        = os.path.join(DATA_DIR, "lotes_backup")
SESIONES_DIR     = os.path.join(DATA_DIR, "sesiones")
try:
    os.makedirs(ETIQUETAS_DIR, exist_ok=True)
    os.makedirs(LOTES_DIR, exist_ok=True)
    os.makedirs(SESIONES_DIR, exist_ok=True)
except Exception as _e_dir:
    print(f"[STARTUP] No se pudieron crear directorios: {_e_dir}")


def _limpiar_archivos_viejos():
    """
    Borra automáticamente archivos con más de 5 días en:
    - /data/etiquetas/ (PDFs y JSONs de etiquetas)
    - /data/lotes_backup/ (backups de lotes)
    Se ejecuta al iniciar el servidor y cada 24 horas.
    """
    import datetime as _dt, threading as _th
    def _borrar():
        import time as _t_lim
        _t_lim.sleep(300)   # esperar 5 min tras arrancar — no competir con el boot
        while True:
            try:
                _lim_5d = _dt.datetime.now() - _dt.timedelta(days=5)
                _lim_1d = _dt.datetime.now() - _dt.timedelta(days=1)
                _dirs = [ETIQUETAS_DIR, LOTES_DIR, SESIONES_DIR]
                _tb = os.path.join(DATA_DIR, "tiendas")
                if os.path.isdir(_tb):
                    for _t in os.listdir(_tb):
                        _d = os.path.join(_tb, _t, "lotes_backup")
                        if os.path.isdir(_d):
                            _dirs.append(_d)
                for _dir in _dirs:
                    # Las sesiones caducan en 1 día, el resto en 5
                    _limite = _lim_1d if _dir == SESIONES_DIR else _lim_5d
                    for _fname in os.listdir(_dir):
                        _fpath = os.path.join(_dir, _fname)
                        try:
                            _mtime = _dt.datetime.fromtimestamp(os.path.getmtime(_fpath))
                            if _mtime < _limite:
                                os.remove(_fpath)
                                logger.info(f"[LIMPIEZA] Borrado: {_fpath}")
                        except Exception as _ef:
                            logger.debug(f"[LIMPIEZA] Error borrando {_fpath}: {_ef}")
            except Exception as _e:
                logger.debug(f"[LIMPIEZA] Error general: {_e}")
            import time as _t; _t.sleep(86400)  # cada 24 horas
    _th.Thread(target=_borrar, daemon=True, name="LimpiezaArchivos").start()
    logger.info("[LIMPIEZA] Hilo de limpieza automática iniciado (cada 24h, >5 días)")


try:
    _limpiar_archivos_viejos()
except Exception as _e_lim:
    print(f"[STARTUP] Limpieza no iniciada: {_e_lim}")

RAILWAY_API_TOKEN  = os.environ.get("RAILWAY_API_TOKEN", "")
RAILWAY_PROJECT_ID = os.environ.get("RAILWAY_PROJECT_ID", "")
RAILWAY_SERVICE_ID = os.environ.get("RAILWAY_SERVICE_ID", "")
RAILWAY_ENV_ID     = os.environ.get("RAILWAY_ENVIRONMENT_ID", "")

# ── Estado en memoria ─────────────────────────────────────────────────────────
_cuentas       = {}
_tokens        = {}
_cuenta_activa = "cuenta_0"
_pedidos_ml    = {}

# Base de las revisiones: milisegundos al arrancar el servidor. Asi `rev` NUNCA retrocede aunque el
# servidor reinicie sin restaurar el lote (los clientes descartan respuestas con rev menor a la vista).
_REV_BASE = int(time.time() * 1000)

def _estado_vacio():
    return {
        "fase": 1, "grupos": [], "colecta": {}, "colecta_completa": False,
        "total_skus": 0, "total_uds": 0, "ultima_actualizacion": "",
        "cargado": False, "pedidos": {}, "etiquetas_impresas": [],
        # Tracking en vivo para el panel del supervisor
        "operario":       "",
        "canal":          "",
        "inicio_ts":      "",   # ISO datetime cuando se generó el lote
        "ultimos_scans":  [],   # últimos 5 SKUs escaneados con timestamp
        # Identidad del lote — para no arrastrar la colecta de un lote al siguiente
        "lote_id":        "",   # id del lote (lo asigna el desktop o el server)
        "_firma_lote":    "",   # hash del contenido (sku+req) del lote actual
        "rev":            _REV_BASE,  # revisión monotónica de la colecta (sync móvil/PC)
        "sku_rev":        {},   # sku -> rev del último cambio hecho por escanear/reset_sku (celular)
    }


def _lote_contenido_en(grupos_in, grupos_srv) -> bool:
    """¿El lote subido es MÁS CHICO que el vigente (cada SKU con req <= y al menos uno menos o faltante)?
    Así se reconoce la copia vieja de antes de "Agregar al lote" (y no un lote que volvió a crecer)."""
    def _req(gr):
        out = {}
        for g in gr or []:
            for it in ((g if isinstance(g, dict) else {}).get("items", []) or []):
                if not isinstance(it, dict):
                    continue
                try:
                    out[str(it.get("sku", ""))] = out.get(str(it.get("sku", "")), 0) + int(it.get("req", 0) or 0)
                except (TypeError, ValueError):
                    pass
        return out
    a, b = _req(grupos_in), _req(grupos_srv)
    if not a or not b:
        return False
    return all(q <= b.get(k, 0) for k, q in a.items()) and a != b


def _bump_rev(est):
    """Incrementa la revisión de colecta del lote (llamar con _lock tomado). Nunca baja de _REV_BASE."""
    try:
        actual = int(est.get("rev", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        actual = 0
    est["rev"] = max(actual + 1, _REV_BASE)
    return est["rev"]


def _marcar_sku_rev(est, sku):
    """Anota que `sku` cambió en la revisión actual (escaneo/deshacer de un celular)."""
    sr = est.get("sku_rev")
    if not isinstance(sr, dict):
        sr = est["sku_rev"] = {}
    sr[str(sku)] = est.get("rev", 0)


def _fase_int(v, default=1):
    """Fase siempre 1 o 2. Acepta 1/2, '1', 'fase2', 2.0...; cualquier otra cosa -> default."""
    try:
        if isinstance(v, str):
            m = re.search(r"\d+", v)
            n = int(m.group()) if m else default
        else:
            n = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return 1 if n < 1 else (2 if n > 2 else n)


def _sku_canon(s):
    """SKU para comparar con el de la venta: MAYÚSCULAS, sin espacios en los bordes y con espacios
    invisibles/repetidos como UN espacio. NO quita símbolos ni espacios reales (no se adivina)."""
    return re.sub(r"\s+", " ", str(s or "")).strip().upper()


def _sku_alnum(s):
    """Solo para el log de diagnóstico: letras y números."""
    return re.sub(r"[^0-9A-Z]", "", _sku_canon(s))


def _colecta_limpia(c):
    """Colecta enviada por un cliente -> {sku(str): int>=0}; descarta lo que no sea numérico."""
    out = {}
    if not isinstance(c, dict):
        return out
    for k, v in c.items():
        try:
            n = int(v)
        except (TypeError, ValueError, OverflowError):
            continue
        if n > 0:
            out[str(k)] = n
    return out


def _todo_completo(grupos, colecta):
    try:
        return bool(grupos) and all(int(colecta.get(it["sku"], 0) or 0) >= int(it["req"])
                                    for g in grupos for it in g.get("items", []))
    except Exception:
        return False

_estados_canal = {
    "flex":    _estado_vacio(),
    "colecta": _estado_vacio(),
}
_estado = _estados_canal["colecta"]

# ── Control inteligente de sync ────────────────────────────────────────────────
UMBRAL_REACTIVAR   = 2
_sync_estado_canal = {"flex": "idle", "colecta": "idle"}

def _actualizar_sync_estado(canal: str):
    est = _get_estado(canal)
    if not est.get("cargado"):
        _sync_estado_canal[canal] = "idle"; return
    pedidos = est.get("pedidos", {})
    if not pedidos:
        _sync_estado_canal[canal] = "idle"; return
    impresas_set = set(est.get("etiquetas_impresas", []))
    pendientes   = sum(1 for oid in pedidos if oid not in impresas_set)
    _sync_estado_canal[canal] = "casi_listo" if pendientes <= UMBRAL_REACTIVAR else "en_lote"

def _hora_uruguay():
    from datetime import timezone
    return datetime.now(timezone(timedelta(hours=-3)))

# Fin de la jornada del depósito (minutos desde medianoche, hora UY). 01/12: el dueño confirmó que
# trabajan hasta las 19:30; antes el descanso empezaba a las 19:00 y la lista quedaba hasta 15 min vieja.
_FIN_JORNADA_MIN = 19 * 60 + 30

def _en_modo_descanso() -> bool:
    """
    True si estamos fuera del horario laboral (19:30 → 06:45 UY).
    Durante el descanso el servidor reduce al mínimo el consumo:
    - No consulta ML
    - No sincroniza estados
    - No procesa métricas
    """
    ahora = _hora_uruguay()
    m = ahora.hour * 60 + ahora.minute
    return m >= _FIN_JORNADA_MIN or m < 6 * 60 + 45


def _sync_pausado() -> bool:
    ahora    = _hora_uruguay()
    hora     = ahora.hour
    mins     = ahora.minute
    if _en_modo_descanso():
        return True
    if hora == 6 and mins >= 45:
        return False
    activos = [c for c, e in _estados_canal.items() if e.get("cargado")]
    if not activos:
        return False
    return all(_sync_estado_canal.get(c, "idle") == "en_lote" for c in activos)

def _get_estado(canal=None):
    # OJO: "default" NO puede ser un alias de "colecta". Antes lo era
    # (_estado = _estados_canal["colecta"]), así que cualquier subida/lectura
    # con canal="default" (p. ej. un lote generado desde la pestaña "Todos"
    # sin poder determinar flex/colecta) pisaba directamente el lote real de
    # Colecta. Ahora "default" tiene su propio balde, separado de ambos.
    if not canal:
        canal = "default"
    canal = canal.lower().strip()
    if canal not in _estados_canal:
        _estados_canal[canal] = _estado_vacio()
    return _estados_canal[canal]


_guardar_lotes_lock = threading.Lock()


def _dump_json_seguro(obj):
    """json.dumps que reintenta si otro hilo cambia un dict mientras se serializa."""
    for intento in range(4):
        try:
            return json.dumps(obj, default=str)
        except RuntimeError:          # "dictionary changed size during iteration"
            time.sleep(0.01 * (intento + 1))
    return json.dumps(obj, default=str)


def _escribir_atomico(path, texto):
    """Escribe a un temporal y lo mueve: un corte a mitad nunca deja el archivo de lotes truncado."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write(texto)
    os.replace(tmp, path)


def _guardar_lotes():
    """Lotes de la primaria → lote_estado.json (como siempre). Los de tiendas nuevas →
    tiendas/<id>/lote_estado.json (archivos que el código anterior nunca lee)."""
    try:
        with _guardar_lotes_lock:
            prim, por_t = {}, {}
            for k, v in list(_estados_canal.items()):
                t = (str(k).split(":", 1)[0].lower() if ":" in str(k) else "")
                if t.startswith("t_"):
                    por_t.setdefault(t, {})[k] = v
                else:
                    prim[k] = v
            _escribir_atomico(LOTE_PATH, _dump_json_seguro({"canales": prim}))
            for t in set(por_t) | {x for x, r in list(_tiendas.items()) if not r.get("primary")}:
                d = os.path.join(TIENDAS_DIR, t)
                if not por_t.get(t) and not os.path.exists(os.path.join(d, "lote_estado.json")):
                    continue
                os.makedirs(d, exist_ok=True)
                _escribir_atomico(os.path.join(d, "lote_estado.json"),
                                  _dump_json_seguro({"canales": por_t.get(t, {})}))
    except Exception as e:
        logger.error(f"[LOTE] Error persistiendo: {e}")


def _clave_colector(usuario="", cuenta_id="", canal=""):
    """Clave real para _estados_canal/_get_estado.

    Antes se guardaba UN solo lote por canal ("flex"/"colecta") — si dos
    colectores distintos trabajaban el mismo canal a la vez (p. ej. dos
    personas haciendo Flex), se pisaban entre sí. Ahora cada colector
    logueado tiene su PROPIO lote, identificado por su usuario (+ cuenta_id
    para no mezclar tiendas distintas si algún día hay más de una). El
    campo "canal" (Flex/Colecta) sigue viajando como metadata del lote
    (para mostrarlo en el móvil y para las métricas), pero deja de ser la
    clave de enrutamiento.

    Compatibilidad: si no viene "usuario" (desktop viejo sin actualizar, o
    algún caller legado), cae al comportamiento anterior — usar el canal
    como clave — para no romper nada mientras se termina de actualizar
    todo el parque de PCs.
    """
    usuario = (usuario or "").strip().lower()
    if usuario:
        cuenta_id = (cuenta_id or "").strip().lower() or "todas"
        return f"{cuenta_id}:{usuario}"
    return (canal or "default").strip().lower() or "default"

_colectores          = {}
_etiquetas_cache     = {}
_cola_etiquetas      = []
_ultimo_refresh_pedidos = None
_sku_db              = {}
_usuarios            = []   # lista de usuarios cargada desde /data/usuarios.json
_pkce_store          = {}

def _ts():
    """Timestamp en hora de Uruguay (UTC-3), no la del servidor."""
    from datetime import timezone
    return datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m %H:%M:%S")

# ── Persistencia de tokens ─────────────────────────────────────────────────────

_tokens_io_lock = threading.Lock()

def _fusionar_tokens(data: dict, origen: str):
    """Mezcla en _cuentas los tokens de una fuente (variable de entorno o archivo).
    Por cuenta gana el de expires_at más fresco: los refresh tokens de ML rotan,
    así que una copia vieja (p.ej. ML_TOKENS_JSON pegado a mano en Railway) nunca
    debe pisar a la más reciente, ni hacer desaparecer cuentas agregadas después."""
    for cid, tok in data.items():
        if tok.get("expires_at") and isinstance(tok["expires_at"], str):
            try:
                tok["expires_at"] = datetime.fromisoformat(tok["expires_at"])
            except Exception:
                tok["expires_at"] = datetime.now() + timedelta(hours=1)
        actual = _cuentas.get(cid)
        if actual is None:
            _cuentas[cid] = tok
            continue
        try:
            if tok.get("expires_at") and actual.get("expires_at") \
                    and tok["expires_at"] > actual["expires_at"]:
                _cuentas[cid] = tok
                logger.info(f"[TOKEN] '{cid}': {origen} es más fresco que la copia previa")
        except Exception:
            pass
    if "cuenta_0" in _cuentas:
        _tokens.update(_cuentas["cuenta_0"])

def _cargar_tokens_persistidos():
    global _cuentas, _tokens
    raw = os.environ.get(ML_TOKENS_ENV_KEY, "").strip()
    if not raw:
        return
    try:
        _fusionar_tokens(json.loads(raw), "variable de entorno")
        logger.info(f"[TOKEN] Tokens cargados: {list(_cuentas.keys())}")
    except Exception as e:
        logger.error(f"[TOKEN] Error cargando tokens: {e}")

def _serializar_cuentas():
    data = {}
    for cid, tok in list(_cuentas.items()):
        if cid.startswith("t_"):
            continue    # tiendas nuevas: se guardan en tiendas/<id>/ml_token.json
        t = dict(tok)
        if isinstance(t.get("expires_at"), datetime):
            t["expires_at"] = t["expires_at"].isoformat()
        data[cid] = t
    return json.dumps(data, ensure_ascii=False)

def _persistir_tokens_local():
    try:
        # Un solo escritor a la vez y reemplazo atómico: un corte a mitad de
        # escritura ya no puede dejar ml_tokens.json truncado (= todas las
        # tiendas desconectadas en el próximo arranque).
        with _tokens_io_lock:
            data = _serializar_cuentas()
            tmp  = ML_TOKENS_PATH + ".tmp"
            with open(tmp, "w") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, ML_TOKENS_PATH)
            os.environ[ML_TOKENS_ENV_KEY] = data
            for cid, tok in list(_cuentas.items()):
                if cid.startswith("t_"):
                    d = os.path.join(DATA_DIR, "tiendas", cid)
                    os.makedirs(d, exist_ok=True)
                    t2 = dict(tok)
                    if isinstance(t2.get("expires_at"), datetime):
                        t2["expires_at"] = t2["expires_at"].isoformat()
                    with open(os.path.join(d, "ml_token.json.tmp"), "w") as f:
                        json.dump(t2, f)
                    os.replace(os.path.join(d, "ml_token.json.tmp"), os.path.join(d, "ml_token.json"))
        logger.info(f"[TOKEN] Tokens guardados en {ML_TOKENS_PATH}")
    except Exception as e:
        logger.error(f"[TOKEN] Error guardando: {e}")

def _persistir_tokens_railway():
    _persistir_tokens_local()

def _cargar_tokens_local():
    global _cuentas, _tokens
    try:
        if os.path.exists(ML_TOKENS_PATH):
            with open(ML_TOKENS_PATH) as f:
                data = json.loads(f.read())
            _fusionar_tokens(data, "archivo local")
            logger.info(f"[TOKEN] Tokens cargados desde archivo local: {list(_cuentas.keys())}")
        base = os.path.join(DATA_DIR, "tiendas")
        if os.path.isdir(base):
            for cid in os.listdir(base):
                ruta = os.path.join(base, cid, "ml_token.json")
                if cid.startswith("t_") and os.path.exists(ruta):
                    with open(ruta) as f:
                        _fusionar_tokens({cid: json.load(f)}, "carpeta de tienda")
    except Exception as e:
        logger.error(f"[TOKEN] Error cargando local: {e}")

def _guardar_tokens():
    threading.Thread(target=_persistir_tokens_railway, daemon=True).start()

# ── Tokens y cuentas ──────────────────────────────────────────────────────────

def _tokens_de(cuenta_id):
    return _cuentas.get(cuenta_id, {})

def _token_valido_cuenta(cuenta_id=None):
    cid = cuenta_id or _cuenta_activa
    tok = _cuentas.get(cid, {})
    if not tok.get("access_token"):
        return False
    exp = tok.get("expires_at")
    if exp and isinstance(exp, datetime):
        if datetime.now() >= exp - timedelta(seconds=300):
            _renovar_token_cuenta(cid)
    return bool(_cuentas.get(cid, {}).get("access_token"))

def _token_valido():
    return _token_valido_cuenta("cuenta_0")

def _renovar_token_cuenta(cuenta_id):
    tok = _cuentas.get(cuenta_id, {})
    if not tok.get("refresh_token"):
        return
    try:
        r = requests.post(
            ML_API_URL + "/oauth/token",
            headers={"Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "refresh_token", "client_id": ML_APP_ID,
                  "client_secret": ML_SECRET_KEY, "refresh_token": tok["refresh_token"]},
            timeout=10)
        if r.status_code == 200:
            d = r.json()
            tok["access_token"]  = d["access_token"]
            tok["refresh_token"] = d.get("refresh_token", tok["refresh_token"])
            tok["expires_at"]    = datetime.now() + timedelta(seconds=d.get("expires_in", 21600))
            _cuentas[cuenta_id] = tok
            if cuenta_id == "cuenta_0":
                _tokens.update(tok)
            _guardar_tokens()
            logger.info(f"[TOKEN] Renovado OK para {cuenta_id}")
        else:
            logger.warning(f"[TOKEN] Error renovando {cuenta_id}: {r.status_code}")
    except Exception as e:
        logger.error(f"[TOKEN] Excepcion renovando {cuenta_id}: {e}")

def _renovar_token():
    _renovar_token_cuenta("cuenta_0")

# Sessions persistentes por cuenta — reutilizan conexiones TCP (keep-alive)
# Evita el "Cannot assign requested address" por agotamiento de puertos
_ml_sessions: dict = {}

def _get_session(cuenta_id: str) -> requests.Session:
    """Devuelve (o crea) una Session reutilizable para cada cuenta."""
    if cuenta_id not in _ml_sessions:
        s = requests.Session()
        # Limitar conexiones simultáneas por host para no saturar Railway
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=8,
            pool_maxsize=16,
            max_retries=requests.adapters.Retry(
                total=2,               # 2 reintentos max
                backoff_factor=2.0,    # espera 2s, 4s entre reintentos
                status_forcelist=[429, 500, 502, 503],
                raise_on_status=False, # no lanzar excepción en 4xx/5xx
            )
        )
        s.mount("https://", adapter)
        _ml_sessions[cuenta_id] = s
    return _ml_sessions[cuenta_id]


def _ml_get_cuenta(ruta, cuenta_id, params=None):
    tok = _cuentas.get(cuenta_id, {})
    at  = tok.get("access_token", "")
    s   = _get_session(cuenta_id)
    try:
        return s.get(ML_API_URL + ruta,
                     headers={"Authorization": f"Bearer {at}"},
                     params=params or {}, timeout=8)
    except Exception as e:
        # Si hay error de conexión, invalidar la session para que se recree
        if "Cannot assign" in str(e) or "Connection" in str(e):
            _ml_sessions.pop(cuenta_id, None)
            logger.warning(f"[ML] Session invalidada para {cuenta_id}: {e}")
        raise

def _ml_get(ruta, params=None):
    return _ml_get_cuenta(ruta, "cuenta_0", params)

def _cuentas_info():
    return [
        {"cuenta_id": cid, "nickname": tok.get("nickname", cid),
         "user_id": tok.get("user_id", ""), "activa": bool(tok.get("access_token"))}
        for cid, tok in _cuentas.items() if tok.get("access_token") and _tn_cuenta_ok(cid)
    ]

# ══════════════════════════════════════════════════════════════════════════════
# GESTIÓN DE USUARIOS — persiste en /data/usuarios.json (Railway Volume)
# ══════════════════════════════════════════════════════════════════════════════

_HASH_METODO = "pbkdf2:sha256:150000"     # liviano en RAM (scrypt, el de werkzeug, usa ~32 MB por intento)


def _hash_clave(clave: str) -> str:
    from werkzeug.security import generate_password_hash
    return generate_password_hash(clave, method=_HASH_METODO)


def _es_hash_nuevo(guardada: str) -> bool:
    return str(guardada).startswith(("pbkdf2:", "scrypt:"))


def _es_sha_viejo(guardada: str) -> bool:
    g = str(guardada)
    return len(g) == 64 and all(ch in "0123456789abcdef" for ch in g.lower())


def _clave_coincide(guardada: str, clave: str) -> bool:
    """La clave escrita contra lo guardado (hash nuevo, sha256 viejo del panel o texto plano viejo).
    Ya no se acepta escribir el hash guardado como si fuera la clave."""
    import hmac, hashlib
    guardada = str(guardada or "")
    if not guardada or not clave:
        return False
    if _es_hash_nuevo(guardada):
        from werkzeug.security import check_password_hash
        try:
            return check_password_hash(guardada, clave)
        except Exception:
            return False
    if _es_sha_viejo(guardada):
        return hmac.compare_digest(hashlib.sha256(clave.encode()).hexdigest(), guardada.lower())
    return hmac.compare_digest(guardada.encode(), clave.encode())


def _migrar_claves_texto_plano():
    """Cifra las claves que siguen en texto plano. Antes guarda una copia (para volver atrás con el
    código anterior, que solo entiende texto plano o sha256). Las sha256 viejas se cifran en su
    próximo login correcto (no se puede sin saber la clave)."""
    planas = [u for u in _usuarios if u.get("clave") and not _es_hash_nuevo(u["clave"]) and not _es_sha_viejo(u["clave"])]
    if not planas:
        return
    bak = USUARIOS_PATH + ".antes_de_cifrar.bak"
    try:
        if not os.path.exists(bak) and os.path.exists(USUARIOS_PATH):
            import shutil
            shutil.copy2(USUARIOS_PATH, bak)
    except Exception as e:
        logger.error(f"[USUARIOS] No se pudo respaldar antes de cifrar: {e} — no se cifra nada")
        return
    for u in planas:
        u["clave"] = _hash_clave(u["clave"])
    _guardar_usuarios()
    logger.info(f"[USUARIOS] {len(planas)} clave(s) en texto plano cifradas (respaldo: {os.path.basename(bak)})")


def _cargar_usuarios():
    """Carga usuarios desde /data/usuarios.json al arrancar."""
    global _usuarios
    try:
        if os.path.exists(USUARIOS_PATH):
            with open(USUARIOS_PATH, encoding="utf-8") as f:
                _usuarios = json.load(f)
            logger.info(f"[USUARIOS] Cargados: {[u.get('usuario') for u in _usuarios]}")
            _migrar_claves_texto_plano()
        else:
            # Primera vez: crear usuario admin por defecto
            _usuarios = [{
                "usuario":    "admin",
                "clave":      _hash_clave(os.environ.get("ADMIN_BOOTSTRAP_CLAVE", "1234")),
                "nombre":     "Administrador",
                "cuenta_id":  "todas",
                "rol":        "supervisor",
            }]
            _guardar_usuarios()
            logger.info("[USUARIOS] Archivo creado con usuario admin por defecto")
    except Exception as e:
        logger.error(f"[USUARIOS] Error cargando: {e}")
        _usuarios = []


def _guardar_usuarios():
    """Persiste usuarios en /data/usuarios.json."""
    try:
        with open(USUARIOS_PATH, "w", encoding="utf-8") as f:
            json.dump(_usuarios, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"[USUARIOS] Error guardando: {e}")


def _verificar_credenciales(usuario: str, clave: str):
    """
    Verifica credenciales. Devuelve el dict del usuario si son correctas,
    o None si son incorrectas.
    No guarda contraseñas en texto plano en logs.
    """
    usuario = usuario.strip().lower()
    for u in _usuarios:
        if u.get("usuario","").lower() == usuario and _clave_coincide(u.get("clave", ""), clave):
            if not _es_hash_nuevo(u.get("clave", "")):
                u["clave"] = _hash_clave(clave)     # sha256 / texto plano viejo → cifrado, en el primer login
                _guardar_usuarios()
            return {
                "usuario":   u.get("usuario"),
                "nombre":    u.get("nombre", u.get("usuario")),
                "cuenta_id": u.get("cuenta_id", "todas"),
                "rol":       u.get("rol", "operario"),
            }
    return None





def _cargar_sku_db():
    global _sku_db
    raw = os.environ.get(_SKU_DB_ENV_KEY, "").strip()
    if raw:
        try:
            _sku_db = json.loads(raw)
            logger.info(f"[STARTUP] SKUs cargados: {len(_sku_db)}")
        except Exception as e:
            logger.error(f"[STARTUP] Error cargando SKU_DB_JSON: {e}")
            _sku_db = {}

def _sku_info(sku):
    return _sku_db.get(str(sku).upper(), {"nombre": "", "pasillo": "", "estanteria": ""})

# ── HTML helpers ──────────────────────────────────────────────────────────────

def _e(v) -> str:
    """Texto que llega de afuera (pedidos, métricas, archivos) listo para mostrar en HTML."""
    import html as _h
    return _h.escape("" if v is None else str(v), quote=True)


_RE_OID = re.compile(r"^[0-9A-Za-z_-]{1,40}$")


def _oid_ok(order_id) -> bool:
    """Un order_id/pack_id de ML: solo letras, números, _ y -. Se usa para nombres de archivo y HTML."""
    return bool(_RE_OID.match(str(order_id or "")))


def _esc_tpl(v) -> str:
    """Escapa texto de usuario para incrustarlo en el CÓDIGO de una plantilla
    Jinja armada por concatenación: escapa HTML y neutraliza { } para que
    {{ }}, {% %} y {# #} nunca se evalúen en el servidor."""
    import html as _h
    return (_h.escape("" if v is None else str(v), quote=True)
            .replace("{", "&#123;").replace("}", "&#125;"))


def _html_ok(titulo, detalle=""):
    return render_template_string("""
<!DOCTYPE html><html lang="es">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OK</title>
<style>
body{background:var(--bg);color:var(--text);
  display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.box{background:var(--surface);border-radius:16px;padding:40px;max-width:500px;width:90%;
  text-align:center;border:1px solid var(--border)}
.icon{font-size:56px;margin-bottom:16px}
h1{color:var(--success);font-size:22px;margin:0 0 12px}
p{color:var(--text-2);font-size:14px;line-height:1.6}
.btn{display:inline-block;margin-top:24px;padding:10px 24px;background:var(--success);
  color:#fff;border-radius:8px;text-decoration:none;font-weight:600;font-size:14px;cursor:pointer;border:none}
</style>""" + _HEAD_PANEL + """</head>
<body><div class="box">
  <div class="icon">&#x2705;</div>
  <h1>{{ titulo }}</h1>
  <p>{{ detalle|safe }}</p>
  <button class="btn" onclick="window.close()">Cerrar esta pestana</button>
</div></body></html>""", titulo=titulo, detalle=detalle)

def _html_error(titulo, detalle=""):
    return render_template_string("""
<!DOCTYPE html><html lang="es">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Error</title>
<style>
body{background:var(--bg);color:var(--text);
  display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}
.box{background:var(--surface);border-radius:16px;padding:36px;max-width:560px;width:100%;
  border:1px solid var(--border)}
.icon{font-size:48px;margin-bottom:12px;text-align:center;display:block}
h1{color:var(--danger);font-size:20px;margin:0 0 16px;text-align:center}
.detail{background:var(--bg);border-radius:8px;padding:14px;color:var(--text-2);
  font-size:13px;line-height:1.7;border:1px solid var(--border)}
.btn{display:inline-block;margin-top:20px;padding:8px 20px;background:var(--border);
  color:var(--text);border-radius:8px;font-size:13px;cursor:pointer;border:none}
</style>""" + _HEAD_PANEL + """</head>
<body><div class="box">
  <span class="icon">&#x274C;</span>
  <h1>{{ titulo }}</h1>
  <div class="detail">{{ detalle|safe }}</div>
  <button class="btn" onclick="history.back()">&#x2190; Volver</button>
</div></body></html>""", titulo=titulo, detalle=detalle)

# ── Clasificacion logistica ────────────────────────────────────────────────────

def _calcular_tipo(logistica, tags_order=None, shipping_id=""):
    log = (logistica or "").lower().strip()
    if log == "self_service":
        return "flex"
    if log in ("cross_docking", "xd_drop_off", "drop_off", "turbo", "xd_same_day"):
        return "colecta"
    if log == "fulfillment":
        return "full"
    if log in ("default", "custom", "not_specified"):
        return "me1"
    tags_str = " ".join(t.lower() for t in (tags_order or []))
    if "self_service" in tags_str or "flex" in tags_str:
        return "flex"
    if "cross_docking" in tags_str or "xd_drop_off" in tags_str:
        return "colecta"
    return "desconocido"

# ═══════════════════════════════════════════════════════════════════════════════
# HELPERS ML — Pedidos, SKUs, Shipments
# ═══════════════════════════════════════════════════════════════════════════════

def _clave_item_envio(it):
    """Clave de una línea dentro de un envío: (sku o item_id, color, talle).
    En ML distintas variantes (color/talle) de UN producto comparten el item.id, así que se
    distinguen por color/talle; y una línea sin SKU (se completa después con
    _enriquecer_skus_cuenta) se identifica por su item_id para NO fusionarla con otra
    línea sin SKU que sea de otro producto."""
    return (it.get("sku") or it.get("item_id") or "", it.get("color", ""), it.get("talle", ""))


def _fusionar_orden_en(principal, ped):
    """Suma en `principal` los items de `ped` (otra orden del MISMO envío = misma etiqueta).
    Cantidad: se suma cuando es la misma línea; si es otra línea se agrega.
    Idempotente: si alguna orden de `ped` ya figura en principal["_orders_agrupadas"] no hace
    nada (devuelve False), así un aviso repetido del webhook nunca duplica cantidades.
    Devuelve True si fusionó."""
    ordenes_principal = principal.setdefault("_orders_agrupadas", [str(principal.get("order_id", ""))])
    ordenes_ped = [str(o) for o in (ped.get("_orders_agrupadas") or [ped.get("order_id", "")])]
    if any(o in ordenes_principal for o in ordenes_ped):
        return False
    existentes = {_clave_item_envio(it): it for it in principal.get("items", [])}
    for it in ped.get("items", []):
        clave = _clave_item_envio(it)
        if clave in existentes:
            existentes[clave]["cantidad"] = int(existentes[clave].get("cantidad", 0) or 0) + int(it.get("cantidad", 0) or 0)
        else:
            nuevo = dict(it)
            principal.setdefault("items", []).append(nuevo)
            existentes[clave] = nuevo
    principal["total"] = principal.get("total", 0) + ped.get("total", 0)
    ordenes_principal.extend(ordenes_ped)
    return True


def _agrupar_por_envio(pedidos):
    """{order_id: pedido} → mismo dict con UNA entrada por envío (shipping_id). La entrada
    que queda es la primera orden del envío; las demás se funden en ella."""
    agrupados, principales = {}, {}
    for oid, ped in pedidos.items():
        ship_id = ped.get("shipping_id", "")
        if not ship_id:
            # Sin shipping_id no hay etiqueta posible — mantener separado
            agrupados[oid] = ped
        elif ship_id not in principales:
            principales[ship_id] = oid
            agrupados[oid] = ped
        else:
            oid_principal = principales[ship_id]
            _fusionar_orden_en(agrupados[oid_principal], ped)
            logger.debug(f"[PACK] Agrupado {oid} -> {oid_principal} (mismo shipping_id {ship_id})")
    return agrupados


def _registrar_orden_webhook(cuenta_id, pedido):
    """Agrega al listado la orden que avisó el webhook SIN deshacer el agrupado por envío
    (antes se guardaba cada orden suelta y se pisaba al pedido principal ya fusionado: la app
    pedía solo una parte de los productos y la etiqueta del envío traía todos).
    Devuelve 'nueva' (se creó la entrada), 'existente' (la orden ya estaba como entrada propia),
    'fusionada' (se sumó a otra orden del mismo envío) o 'ya_incluida' (ya formaba parte de un grupo)."""
    oid = str(pedido.get("order_id", ""))
    ship = str(pedido.get("shipping_id", "") or "")
    with _lock:
        actual = _pedidos_ml.get(oid)
        # Ya es el principal de un grupo, o ya está fusionada en otro pedido: no se toca.
        if actual is not None and len(actual.get("_orders_agrupadas") or []) > 1:
            return "ya_incluida"
        for k, p in _pedidos_ml.items():
            if k != oid and p.get("_cuenta") == cuenta_id and oid in (p.get("_orders_agrupadas") or []):
                return "ya_incluida"
        principal = None
        if ship:
            for k, p in _pedidos_ml.items():
                if k != oid and p.get("_cuenta") == cuenta_id and p.get("shipping_id") == ship:
                    principal = p
                    break
        if principal is None:
            if actual is not None:
                return "existente"        # conservar lo que ya trajo el refresco (logística, estado...)
            _pedidos_ml[oid] = pedido
            return "nueva"
        _fusionar_orden_en(principal, pedido)
        if actual is not None:
            _pedidos_ml.pop(oid, None)    # estaba suelta: ahora forma parte del principal
        # Consolidar cualquier otra entrada suelta del mismo envío
        for k in [k for k, p in _pedidos_ml.items()
                  if p is not principal and p.get("_cuenta") == cuenta_id and p.get("shipping_id") == ship]:
            if _fusionar_orden_en(principal, _pedidos_ml[k]):
                _pedidos_ml.pop(k, None)
        return "fusionada"


def _pedido_desde_orden(order, cuenta_id):
    """Una orden de ML (JSON de /orders/search o /orders/{id}) → pedido del listado."""
    tok   = _cuentas.get(cuenta_id, {})
    oid   = str(order["id"])
    items = []
    for it in order.get("order_items", []):
        item_data = it.get("item", {})
        var_attrs = item_data.get("variation_attributes", [])
        sku = ""
        for attr in var_attrs:
            if attr.get("name","").lower() in ("sku","seller_sku"):
                sku = str(attr.get("value_name","")).strip(); break
        if not sku:
            sku = str(item_data.get("seller_sku") or item_data.get("seller_custom_field") or "").strip()
        sku   = sku.upper() if sku else ""
        color = next((a["value_name"] for a in var_attrs if "color" in a.get("name","").lower()), "")
        talle = next((a["value_name"] for a in var_attrs
                      if a.get("name","").lower() in ("talle","size","talha","talla")), "")
        items.append({
            "item_id": item_data.get("id",""), "titulo": item_data.get("title",""),
            "sku": sku, "cantidad": it.get("quantity", 1),
            "color": color, "talle": talle, "unit_price": it.get("unit_price", 0),
        })
    ship          = order.get("shipping") or {}
    log_type      = (ship.get("logistic_type") or "").lower()
    tipo_calculado = _calcular_tipo(log_type, order.get("tags",[]),
                                    str(ship.get("id","")) if ship.get("id") else "")
    return {
        "order_id":     oid,
        "pack_id":      str(order.get("pack_id","")) if order.get("pack_id") else "",
        "fecha":        order.get("date_created","")[:10],
        "fecha_cierre": order.get("date_closed","")[:10],
        # ISO completo (con hora/offset) — el escritorio lo compara contra
        # el horario de corte del canal para decidir "es de hoy vs mañana"
        "fecha_ts":        order.get("date_created","") or "",
        "fecha_cierre_ts": order.get("date_closed","") or "",
        "comprador":    (order.get("buyer") or {}).get("nickname","")
                        or str((order.get("buyer") or {}).get("id","")),
        "total":        order.get("total_amount", 0),
        "moneda":       order.get("currency_id","UYU"),
        "items":        items,
        "shipping_id":  str(ship.get("id","")) if ship.get("id") else "",
        "logistica":    log_type, "tipo": tipo_calculado,
        "estado_envio": "", "impreso": False,
        "tags":         order.get("tags", []),
        "_cuenta":      cuenta_id, "_nickname": tok.get("nickname", cuenta_id),
    }


# 17/12/2026: ML mandó a la colecta del día 233 ventas "Para Navidad" compradas semanas antes. La búsqueda
# miraba solo 3 días (la app pide 7) y cada refresco las sacaba de la lista: nunca llegaban a las PCs.
_DIAS_PENDIENTES    = 45      # ventana mínima de la búsqueda de pendientes (un fecha_desde más corto no la achica)
_MAX_PEDIDOS_PEND   = 1500    # tope de seguridad (antes 400: cortaba primero las más viejas)
_buffered_omitidos  = {}      # shipping_id → ts: retenida por ML y todavía no liberada (no se reconsulta por 10 min)
_BUFFERED_REVISAR_S = 600
_buffered_rechazado = {"avisado": False}


def _ml_get_all_orders_cuenta(cuenta_id, fecha_desde=None, fecha_hasta=None):
    """
    Trae SOLO los pedidos PENDIENTES DE IMPRIMIR desde ML.
    Filtra directo en la query con shipping.substatus=ready_to_print,
    así no bajamos miles de pedidos ya procesados.
    Rango: SIEMPRE al menos los últimos _DIAS_PENDIENTES días. Una venta pendiente no puede quedar
    afuera por vieja (ventas "Para Navidad" que ML programa para despachar semanas después).
    Además trae las 'buffered' (ML retiene la etiqueta): el refresco se queda solo con las Colecta que
    ML ya liberó (ver _filtrar_retenidas).
    """
    tok = _cuentas.get(cuenta_id, {})
    uid = tok.get("user_id")
    if not uid:
        return {}
    _desde_min = datetime.now() - timedelta(days=_DIAS_PENDIENTES)
    _desde = _desde_min
    if fecha_desde:
        try:
            _desde = min(datetime.strptime(str(fecha_desde)[:10], "%Y-%m-%d"), _desde_min)
        except Exception:
            _desde = _desde_min
    fecha_desde = _desde.strftime("%Y-%m-%dT00:00:00.000-00:00")
    if not fecha_hasta:
        fecha_hasta = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59.000-00:00")
    else:
        fecha_hasta = f"{fecha_hasta}T23:59:59.000-00:00"

    def _buscar(substatus):
        """Órdenes pagas con ese substatus de envío. None si ML rechaza el filtro (400 en la 1.ª página)."""
        res, offset, limit = {}, 0, 50
        while offset < 10000:
            if len(res) >= _MAX_PEDIDOS_PEND:
                logger.warning(f"[ML] Tope de {_MAX_PEDIDOS_PEND} pedidos '{substatus}' alcanzado")
                break
            r = _ml_get_cuenta("/orders/search", cuenta_id, params={
                "seller": uid, "order.status": "paid",
                "shipping.substatus": substatus,
                "order.date_created.from": fecha_desde, "order.date_created.to": fecha_hasta,
                "offset": offset, "limit": limit, "sort": "date_desc",
            })
            if r.status_code != 200:
                if offset == 0 and r.status_code == 400:
                    return None
                break
            data    = r.json()
            results = data.get("results", [])
            if not results:
                break
            for order in results:
                res[str(order["id"])] = _pedido_desde_orden(order, cuenta_id)
            total  = data.get("paging", {}).get("total", 0)
            offset += limit
            if offset >= total:
                break
        return res

    # ── FILTRO CLAVE: solo los que se pueden imprimir ──────────────
    pedidos = _buscar("ready_to_print")
    if pedidos is None:
        # Si ML rechaza el filtro shipping.substatus, reintentar sin él
        logger.warning("[ML] Filtro shipping.substatus rechazado — "
                       "reintentando sin filtro (solo 2 días)")
        pedidos = {}
        _fd2 = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%dT00:00:00.000-00:00")
        r = _ml_get_cuenta("/orders/search", cuenta_id, params={
            "seller": uid, "order.status": "paid",
            "order.date_created.from": _fd2,
            "order.date_created.to": fecha_hasta,
            "offset": 0, "limit": 50, "sort": "date_desc",
        })
        if r.status_code == 200:
            for order in (r.json() or {}).get("results", []):
                pedidos[str(order["id"])] = _pedido_desde_orden(order, cuenta_id)

    # ── Colecta retenida por ML ('buffered'): entra solo si ML ya la liberó ──────────────
    try:
        retenidas = _buscar("buffered")
    except Exception as e:
        retenidas = {}
        logger.warning(f"[ML] No se pudo buscar las retenidas (buffered): {e}")
    if retenidas is None:
        if not _buffered_rechazado["avisado"]:
            logger.warning("[ML] ML no acepta shipping.substatus=buffered — se sigue sin las retenidas")
            _buffered_rechazado["avisado"] = True
    else:
        _ahora = time.time()
        for oid, p in retenidas.items():
            if oid in pedidos:
                continue
            ship = p.get("shipping_id", "")
            if ship and _ahora - _buffered_omitidos.get(ship, 0) < _BUFFERED_REVISAR_S:
                continue
            p["_via_buffered"] = True
            pedidos[oid] = p

    # ══ Agrupar por SHIPPING_ID — 1 shipping_id = 1 etiqueta ══════════════
    # La etiqueta se descarga con /shipment_labels?shipment_ids=XXX
    # Si dos órdenes comparten shipping_id → misma etiqueta → mismo paquete.
    # Si tienen shipping_id distinto → son 2 etiquetas aunque compartan pack_id.
    _n_orig = len(pedidos)
    pedidos_agrupados = _agrupar_por_envio(pedidos)
    _n_final = len(pedidos_agrupados)
    if _n_orig != _n_final:
        logger.info(f"[PACK] {_n_orig} órdenes de ML → {_n_final} etiquetas "
                    f"({_n_orig - _n_final} órdenes comparten shipping_id)")
    return pedidos_agrupados


def _filtrar_retenidas(pedidos):
    """Una Colecta 'buffered' traída por la búsqueda queda en la lista solo si ML ya la liberó: la regla de
    _enriquecer_skus_cuenta la pasa a 'ready_to_print' cuando la fecha de buffering es hoy o antes. Las demás
    (fecha futura, sin fecha, otra logística) no entran y no se vuelven a consultar por 10 minutos."""
    ahora, quedan, liberadas = time.time(), {}, 0
    for oid, p in pedidos.items():
        if not p.pop("_via_buffered", False):
            quedan[oid] = p
            continue
        if (p.get("logistica") == "cross_docking" and p.get("substatus") == "ready_to_print"
                and not p.get("impreso")):
            quedan[oid] = p
            liberadas += 1
        elif p.get("shipping_id"):
            _buffered_omitidos[p["shipping_id"]] = ahora
    if len(_buffered_omitidos) > 5000:
        for k in [k for k, t in _buffered_omitidos.items() if ahora - t > _BUFFERED_REVISAR_S]:
            _buffered_omitidos.pop(k, None)
    return quedan, liberadas


def _completar_skus(pedidos, cuenta_id):
    """Completa el SKU de los items que no lo traen (consulta /items de ML de a 20)."""
    item_ids_sin_sku = {it["item_id"]: True
                        for ped in pedidos.values()
                        for it in ped["items"]
                        if not it["sku"] and it["item_id"]}
    sku_map  = {}
    ids_list = list(item_ids_sin_sku.keys())
    for i in range(0, len(ids_list), 20):
        chunk = ids_list[i:i+20]
        try:
            r = _ml_get_cuenta("/items", cuenta_id, params={"ids": ",".join(chunk)})
            if r.status_code == 200:
                for entry in r.json():
                    body = entry.get("body", {})
                    iid  = body.get("id","")
                    sku  = str(body.get("seller_sku") or body.get("seller_custom_field") or "").strip().upper()
                    if iid and sku:
                        sku_map[iid] = sku
        except Exception:
            pass
    for ped in pedidos.values():
        for it in ped["items"]:
            if not it["sku"] and it["item_id"] in sku_map:
                it["sku"] = sku_map[it["item_id"]]


def _enriquecer_skus_cuenta(pedidos, cuenta_id):
    # 1. Enriquecer SKUs faltantes
    _completar_skus(pedidos, cuenta_id)

    # 2. Enriquecer shipments en paralelo
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _fetch_shipment(oid):
        ped = pedidos.get(oid)
        if not ped or not ped.get("shipping_id"):
            return oid, None
        for _ in range(2):
            try:
                rs = _ml_get_cuenta(f"/shipments/{ped['shipping_id']}", cuenta_id)
                if rs.status_code == 200:
                    return oid, rs.json()
            except Exception:
                pass
        return oid, None

    oids_con_shipping = [oid for oid, p in pedidos.items() if p.get("shipping_id")]
    if oids_con_shipping:
        # max_workers=1: secuencial para no saturar el pool de conexiones
        with ThreadPoolExecutor(max_workers=1) as ex:
            futures = {ex.submit(_fetch_shipment, oid): oid for oid in oids_con_shipping}
            for future in as_completed(futures):
                try:
                    oid, sd = future.result()
                    if sd and oid in pedidos:
                        ped       = pedidos[oid]
                        log_new   = (sd.get("logistic") or {}).get("type", "")
                        log_old   = sd.get("logistic_type", "")
                        logistica = log_new or log_old
                        status    = sd.get("status", "")
                        substatus = sd.get("substatus", "")
                        ped["logistica"]    = logistica
                        ped["estado_envio"] = status
                        ped["substatus"]    = substatus
                        ped["tipo"]         = _calcular_tipo(logistica, ped.get("tags",[]), ped.get("shipping_id",""))

                        # Control (solo informativo): unidades del envío según ML vs las que
                        # tenemos agrupadas. No cambia el pedido; deja un log para detectar
                        # envíos incompletos.
                        try:
                            _si = sd.get("shipping_items") or []
                            if _si:
                                _uds_ml  = sum(int(x.get("quantity") or 0) for x in _si)
                                _uds_ped = sum(int(i.get("cantidad") or 0) for i in ped.get("items", []))
                                ped["unidades_envio"] = _uds_ml
                                if _uds_ml != _uds_ped:
                                    logger.warning(f"[PACK-CHECK] envío {ped.get('shipping_id')}: ML dice "
                                                   f"{_uds_ml} unidades, el pedido tiene {_uds_ped} "
                                                   f"(órdenes {ped.get('_orders_agrupadas') or [oid]})")
                        except Exception as _e_pc:
                            logger.debug(f"[PACK-CHECK] {oid}: {_e_pc}")

                        # Fechas de compromiso (doc oficial ML — nodo lead_time)
                        #   estimated_handling_limit  → límite para DESPACHAR
                        #   estimated_delivery_time   → entrega al comprador
                        #   estimated_delivery_limit / estimated_schedule_limit →
                        #   límites adicionales que a veces vienen en lugar del handling
                        try:
                            lt = sd.get("lead_time") or {}
                            ped["handling_limit"] = (
                                lt.get("estimated_handling_limit") or {}).get("date","")
                            ped["delivery_time"]  = (
                                lt.get("estimated_delivery_time") or {}).get("date","")
                            _limites = [d for d in (
                                (lt.get("estimated_handling_limit") or {}).get("date",""),
                                (lt.get("estimated_delivery_limit") or {}).get("date",""),
                                (lt.get("estimated_schedule_limit") or {}).get("date",""),
                            ) if d]
                            ped["limite_despacho"] = min(_limites) if _limites else ""
                        except Exception:
                            ped["handling_limit"]  = ""
                            ped["delivery_time"]   = ""
                            ped["limite_despacho"] = ""
                        # Regla por tipo de logística
                        FINS   = {"shipped","delivered","not_delivered","cancelled"}
                        es_fx  = logistica in ("self_service","xd_drop_off","drop_off")
                        es_col = logistica in ("cross_docking",)
                        if status in FINS:
                            ped["impreso"] = True
                        elif substatus == "buffered" and es_col:
                            # Colecta buffered: verificar fecha buffering
                            import datetime as _dt2
                            from datetime import timezone as _tz2, timedelta as _td2
                            _uy2  = _tz2(_td2(hours=-3))
                            _hoy2 = _dt2.datetime.now(_uy2).date()
                            try:
                                lt2  = sd.get("lead_time") or {}
                                bd2  = (lt2.get("buffering") or {}).get("date","")
                                if bd2:
                                    bdt2 = _dt2.datetime.fromisoformat(
                                        bd2.replace("Z","+00:00"))
                                    if bdt2.astimezone(_uy2).date() <= _hoy2:
                                        ped["impreso"]    = False
                                        ped["substatus"]  = "ready_to_print"
                                    else:
                                        ped["impreso"] = True  # futuro → ocultar
                                else:
                                    ped["impreso"] = False
                            except Exception:
                                ped["impreso"] = False
                        elif es_fx:
                            ped["impreso"] = substatus in (
                                "printed","ready_for_pickup","in_packing_list",
                                "in_hub","picked_up","in_pickup_list",
                                "ready_for_pkl_creation")
                        else:
                            ped["impreso"] = substatus in (
                                "ready_for_pickup","in_packing_list","in_hub",
                                "picked_up","in_pickup_list","ready_for_pkl_creation")
                except Exception:
                    pass

    for ped in pedidos.values():
        if not ped.get("tipo") or ped.get("tipo") == "desconocido":
            ped["tipo"] = _calcular_tipo(ped.get("logistica",""), ped.get("tags",[]), ped.get("shipping_id",""))
    try:
        _completar_envios_incompletos(pedidos, cuenta_id)
    except Exception as e:
        logger.error(f"[PACK-CHECK] No se pudieron completar envíos ({cuenta_id}): {e}")
    return pedidos


# ── Envíos incompletos (10/12, alejandro: venta de 3 productos, la app pidió 1) ──────────────────
# La búsqueda de ML (/orders/search) tarda en mostrar todas las órdenes de una compra recién hecha (y a
# veces alterna cuál devuelve): el refresco armaba el envío con 1 de 3 órdenes y PISABA el grupo completo
# que había armado el webhook. Ahora, si ML dice que el envío tiene más unidades (shipping_items) que el
# pedido, el servidor trae las órdenes que faltan (las que ya conocía por el webhook y las del pack) y las
# suma. Mientras siga incompleto, /api/pedidos no lo ofrece a las PCs por unos minutos.
_ordenes_ml_cache = {}         # order_id -> (ts, json de la orden o None)
_packs_ml_cache = {}           # pack_id -> (ts, [order_ids])
_incompleto_desde = {}         # (cuenta, ship) -> ts en que se lo vio incompleto por primera vez
_incompleto_avisado = set()
_OCULTAR_INCOMPLETO_S = 600    # pasado este tiempo se muestra igual (no se pierde la venta)


def _unidades_pedido(p):
    try:
        return sum(int(i.get("cantidad", 0) or 0) for i in (p.get("items") or []))
    except Exception:
        return 0


def _envio_incompleto(p):
    """True si ML dice que el envío lleva más unidades que las que tiene el pedido."""
    try:
        return bool(p.get("shipping_id")) and int(p.get("unidades_envio") or 0) > _unidades_pedido(p)
    except Exception:
        return False


def _cache_get(cache, clave, ttl):
    ent = cache.get(clave)
    return ent[1] if ent and time.time() - ent[0] < ttl else False


def _cache_put(cache, clave, valor):
    if len(cache) > 3000:
        lim = time.time() - 3600
        for k in [k for k, v in list(cache.items()) if v[0] < lim]:
            cache.pop(k, None)
    cache[clave] = (time.time(), valor)


def _orden_ml(oid, cuenta_id):
    o = _cache_get(_ordenes_ml_cache, oid, 600)
    if o is not False and (o is not None or time.time() - _ordenes_ml_cache[oid][0] < 60):
        return o
    try:
        r = _ml_get_cuenta(f"/orders/{oid}", cuenta_id)
        o = r.json() if r.status_code == 200 else None
    except Exception as e:
        logger.debug(f"[PACK-CHECK] orden {oid}: {e}")
        o = None
    _cache_put(_ordenes_ml_cache, oid, o)
    return o


def _ordenes_del_pack(pack_id, cuenta_id):
    ords = _cache_get(_packs_ml_cache, pack_id, 120)
    if ords is not False:
        return ords
    ords = []
    try:
        r = _ml_get_cuenta(f"/packs/{pack_id}", cuenta_id)
        if r.status_code == 200:
            for o in (r.json() or {}).get("orders") or []:
                oid = o.get("id") if isinstance(o, dict) else o
                if oid:
                    ords.append(str(oid))
    except Exception as e:
        logger.debug(f"[PACK-CHECK] pack {pack_id}: {e}")
    _cache_put(_packs_ml_cache, pack_id, ords)
    return ords


def _completar_envios_incompletos(pedidos, cuenta_id):
    incompletos = [p for p in pedidos.values() if _envio_incompleto(p)]
    if not incompletos:
        return
    conocidas = {}                               # órdenes que el listado ya conocía (webhook), por envío
    with _lock:
        for q in _pedidos_ml.values():
            if q.get("_cuenta") == cuenta_id and q.get("shipping_id"):
                conocidas.setdefault(str(q["shipping_id"]), set()).update(
                    str(o) for o in (q.get("_orders_agrupadas") or [q.get("order_id", "")]) if o)
    for ped in incompletos:
        ship  = str(ped["shipping_id"])
        tiene = {str(o) for o in (ped.get("_orders_agrupadas") or [ped.get("order_id", "")])}
        candidatas = set(conocidas.get(ship, set()))
        if ped.get("pack_id"):
            candidatas.update(_ordenes_del_pack(str(ped["pack_id"]), cuenta_id))
        nuevas = {}
        for oid in sorted(candidatas - tiene)[:10]:
            o = _orden_ml(oid, cuenta_id)
            if not o or o.get("status") != "paid":
                continue
            if str((o.get("shipping") or {}).get("id") or "") != ship:
                continue
            try:
                nuevas[oid] = _pedido_desde_orden(o, cuenta_id)
            except Exception as e:
                logger.debug(f"[PACK-CHECK] orden {oid}: {e}")
        if not nuevas:
            continue
        _completar_skus(nuevas, cuenta_id)
        antes = _unidades_pedido(ped)
        for q in nuevas.values():
            _fusionar_orden_en(ped, q)
        logger.info(f"[PACK-CHECK] envío {ship}: completado con las órdenes {sorted(nuevas)} "
                    f"({antes} → {_unidades_pedido(ped)} de {ped.get('unidades_envio')} unidades)")


def _ocultar_por_incompleto(p, ahora=None):
    """/api/pedidos: un envío al que todavía le faltan órdenes no se ofrece a las PCs (no puede entrar
    a medias en un lote). Pasados _OCULTAR_INCOMPLETO_S se muestra igual y queda en el log."""
    clave = (p.get("_cuenta"), str(p.get("shipping_id", "")))
    if not _envio_incompleto(p):
        if clave in _incompleto_desde:
            _incompleto_desde.pop(clave, None)
            _incompleto_avisado.discard(clave)
        return False
    ahora = ahora or time.time()
    if len(_incompleto_desde) > 2000:
        for k in [k for k, t in list(_incompleto_desde.items()) if ahora - t > 86400]:
            _incompleto_desde.pop(k, None); _incompleto_avisado.discard(k)
    t0 = _incompleto_desde.setdefault(clave, ahora)
    if ahora - t0 < _OCULTAR_INCOMPLETO_S:
        return True
    if clave not in _incompleto_avisado:
        _incompleto_avisado.add(clave)
        logger.warning(f"[PACK-CHECK] envío {clave[1]} sigue incompleto tras {_OCULTAR_INCOMPLETO_S // 60} min "
                       f"(ML {p.get('unidades_envio')} uds, pedido {_unidades_pedido(p)}): se muestra igual "
                       f"(órdenes {p.get('_orders_agrupadas') or [p.get('order_id')]})")
    return False


def _ml_get_all_orders():
    return _ml_get_all_orders_cuenta("cuenta_0")

def _enriquecer_skus(pedidos):
    return _enriquecer_skus_cuenta(pedidos, "cuenta_0")

_refresh_cuenta_locks = {}              # cuenta_id -> Lock: un solo refresco por cuenta a la vez
_refresh_cuenta_locks_guard = threading.Lock()

def _refresh_cuenta_lock(cuenta_id):
    with _refresh_cuenta_locks_guard:
        lk = _refresh_cuenta_locks.get(cuenta_id)
        if lk is None:
            lk = _refresh_cuenta_locks[cuenta_id] = threading.Lock()
        return lk

def _refresh_pedidos_worker_cuenta(cuenta_id, fecha_desde=None, fecha_hasta=None):
    """Trae de ML la lista de esa cuenta y la reemplaza en _pedidos_ml.
    01/12: varias PCs pedían /api/pedidos/refresh casi a la vez y corrían dos refrescos iguales en
    paralelo (2 s de diferencia). Si ya hay uno en curso para la cuenta, el normal se descarta (el que
    corre trae lo mismo); uno con rango de fechas propio espera su turno."""
    lk = _refresh_cuenta_lock(cuenta_id)
    if fecha_desde or fecha_hasta:
        lk.acquire()
    elif not lk.acquire(blocking=False):
        logger.debug(f"[REFRESH] {cuenta_id}: ya hay un refresco en curso, se descarta el duplicado")
        return
    try:
        _refresh_pedidos_worker_cuenta_impl(cuenta_id, fecha_desde, fecha_hasta)
    finally:
        lk.release()

def _refresh_pedidos_worker_cuenta_impl(cuenta_id, fecha_desde=None, fecha_hasta=None):
    global _ultimo_refresh_pedidos
    if not _token_valido_cuenta(cuenta_id):
        return
    try:
        pedidos = _ml_get_all_orders_cuenta(cuenta_id, fecha_desde, fecha_hasta)
        pedidos = _enriquecer_skus_cuenta(pedidos, cuenta_id)
        pedidos, _n_liberadas = _filtrar_retenidas(pedidos)
        for p in pedidos.values():
            p["_cuenta"] = cuenta_id
        _lim3     = (datetime.now(timezone(timedelta(hours=-3))) - timedelta(days=3)).strftime("%Y-%m-%d")
        _n_viejas = sum(1 for p in pedidos.values() if (p.get("fecha") or "9999") < _lim3)
        logger.info(f"[REFRESH] {cuenta_id}: {len(pedidos)} pedidos "
                    f"pendientes de imprimir traídos de ML"
                    + (f" ({_n_viejas} comprados hace más de 3 días; {_n_liberadas} liberados de buffered)"
                       if (_n_viejas or _n_liberadas) else ""))
        with _lock:
            # Contar pedidos nuevos ANTES de reemplazar
            antes_ids  = {oid for oid, p in _pedidos_ml.items()
                          if p.get("_cuenta") == cuenta_id}
            nuevos_ids = set(pedidos.keys()) - antes_ids

            # Eliminar los viejos de esta cuenta
            to_del = [oid for oid, p in _pedidos_ml.items()
                      if p.get("_cuenta") == cuenta_id]
            for oid in to_del:
                del _pedidos_ml[oid]

            # IMPORTANTE: NO pisar el estado que acaba de traer ML.
            # El campo "impreso" viene calculado desde el substatus real
            # en _enriquecer_skus_cuenta — ese es el dato correcto.
            # Solo conservar el flag local si el pedido NO tiene substatus
            # (caso raro: ML no devolvió el shipment todavía)
            for oid, p in pedidos.items():
                if not p.get("substatus") and oid in antes_ids:
                    # Sin substatus de ML → conservar lo que teníamos
                    pass  # el valor de _enriquecer ya es el default correcto

            _pedidos_ml.update(pedidos)
            _ultimo_refresh_pedidos = datetime.now(timezone(timedelta(hours=-3)))

            if nuevos_ids:
                logger.info(f"[REFRESH] {cuenta_id}: {len(nuevos_ids)} pedidos NUEVOS "
                            f"de {len(pedidos)} totales")
    except Exception as e:
        logger.error(f"[REFRESH] Error cuenta {cuenta_id}: {e}")

def _refresh_pedidos_worker():
    for cid in list(_cuentas.keys()):
        _refresh_pedidos_worker_cuenta(cid)

# ── Loops de background ────────────────────────────────────────────────────────

def _warmup_matutino():
    """Pre-calentamiento 6:45AM Uruguay."""
    while True:
        ahora = _hora_uruguay()
        if ahora.hour == 6 and ahora.minute >= 45:
            logger.info("[WARMUP] 6:45 AM Uruguay — pre-calentamiento...")
            try:
                threading.Thread(target=_refresh_pedidos_worker, daemon=True).start()
                time.sleep(60)
                with _lock:
                    pendientes = [p for p in _pedidos_ml.values()
                                  if p.get("shipping_id","") and not p.get("impreso", False)]
                for i in range(0, min(len(pendientes), 60), 15):
                    _refrescar_estado_pedidos_bg(pendientes[i:i+15], limite=15)
                    time.sleep(25)
                logger.info("[WARMUP] Listo para las 7:00 AM")
            except Exception as e:
                logger.error(f"[WARMUP] Error: {e}")
            time.sleep(23 * 3600)
        else:
            time.sleep(300)


_refresh_lock = threading.Semaphore(1)  # solo 1 refresh completo a la vez

def _intervalo_auto_refresh(ultima_duracion: float = 0.0) -> float:
    """Segundos hasta el próximo refresco automático de la lista de pedidos.
    Más seguido alrededor del corte Flex (18:00 UY) y nunca menos de 2 veces lo
    que tardó el último refresco (para no saturar a ML cuando hay muchos pedidos)."""
    ahora = _hora_uruguay()
    m = ahora.hour * 60 + ahora.minute
    if 17 * 60 <= m < _FIN_JORNADA_MIN:
        base = 60       # corte Flex y cierre del día: hasta que termina la jornada (19:30)
    else:
        base = 180
    return max(base, 2 * ultima_duracion)


def _auto_refresh_loop():
    """
    Refresca la lista completa de pedidos ML de forma automática (cada ~3 min; cada
    60 s entre 17:00 y 19:30 UY por el corte Flex y el cierre del día). Usa semáforo
    para evitar dos refresh simultáneos que saturen Waitress.

    NO se pausa por tener lotes activos: la lista de pedidos (_pedidos_ml) es
    independiente de los lotes en curso (_estados_canal), y pausarla hacía que los
    pedidos nuevos no aparecieran mientras alguien trabajaba un lote. Solo descansa
    de 19:30 a 06:45.
    """
    dur = 0.0
    while True:
        time.sleep(_intervalo_auto_refresh(dur))
        if not _cuentas:
            continue
        # Excepción: si la memoria está vacía, refrescar aunque sea descanso
        with _lock:
            _vacio = len(_pedidos_ml) == 0
        if _en_modo_descanso() and not _vacio:
            continue
        if _refresh_lock.acquire(blocking=False):
            t0 = time.time()
            try:
                _refresh_pedidos_worker()
            finally:
                dur = time.time() - t0
                _refresh_lock.release()


def _cache_cleanup_loop():
    """Limpieza periodica del cache de etiquetas cada hora. Borra PDFs > 24h."""
    while True:
        time.sleep(3600)
        try:
            ahora    = datetime.now()
            borrados = 0
            kb_total = 0.0
            with _lock:
                for oid in list(_etiquetas_cache.keys()):
                    data = _etiquetas_cache[oid]
                    if not data.get("pdf"):
                        continue
                    try:
                        ts_str = data.get("ts","")
                        if ts_str:
                            ts    = datetime.strptime(ts_str, "%d/%m %H:%M:%S").replace(year=ahora.year)
                            horas = (ahora - ts).total_seconds() / 3600
                            if horas >= 24:
                                kb_total += round(len(data["pdf"]) / 1024, 1)
                                data["pdf"]      = None
                                data["expirado"] = True
                                borrados        += 1
                    except Exception:
                        pass
            if borrados:
                logger.info(f"[CACHE] Limpieza 24h: {borrados} PDFs eliminados ({kb_total:.1f} KB)")
        except Exception as e:
            logger.error(f"[CACHE] Error en limpieza: {e}")


def _refrescar_estado_pedidos_bg(pedidos_lista, limite=50):
    """
    Consulta shipment de cada pedido en ML y actualiza estado.
    Pausa 0.3s entre requests — balance entre velocidad y no saturar Waitress.
    Con limite=50 y 0.3s cubre 50 pedidos en ~15s por ciclo.
    """
    SUBSTATUS_IMPRESOS = (
        "printed","ready_for_pickup","in_packing_list",
        "in_hub","shipped","delivered","ready_to_ship_wt_route","to_be_agreed",
        "picked_up","returning_to_sender","returned",
    )
    procesados = marcados_impresos = 0
    # Prioridad de consulta a ML:
    #   1° Sin substatus (nunca consultados) — son los más importantes
    #   2° Pendientes (no impresos) — pueden haber cambiado
    #   3° Impresos — solo verificación
    def _prioridad(p):
        if not p.get("substatus"):
            return 0   # máxima prioridad: nunca se consultó
        if not p.get("impreso"):
            return 1   # pendiente: puede cambiar
        return 2       # impreso: baja prioridad

    pedidos_ordenados = sorted(pedidos_lista, key=_prioridad)[:limite]
    for i, p in enumerate(pedidos_ordenados):
        # 1s pausa — evita saturar pool (no modificar)
        if i > 0:
            time.sleep(1.0)
        try:
            ship_id = p.get("shipping_id","")
            cuenta  = p.get("_cuenta","cuenta_0")
            if not ship_id:
                continue
            rs = _ml_get_cuenta(f"/shipments/{ship_id}", cuenta)
            if not rs or rs.status_code != 200:
                continue
            sd        = rs.json()
            log_new   = (sd.get("logistic") or {}).get("type", "")
            log_old   = sd.get("logistic_type", "")
            logistica = log_new or log_old
            status    = sd.get("status", "")
            substatus = sd.get("substatus", "")
            with _lock:
                oid = str(p.get("order_id",""))
                pp  = _pedidos_ml.get(oid)
                if not pp:
                    continue
                pp["logistica"]    = logistica
                pp["estado_envio"] = status
                pp["substatus"]    = substatus
                pp["tipo"]         = _calcular_tipo(logistica, pp.get("tags",[]), ship_id)
                # Actualizar fechas de compromiso (lead_time)
                try:
                    lt2 = sd.get("lead_time") or {}
                    pp["handling_limit"] = (
                        lt2.get("estimated_handling_limit") or {}).get("date","")
                    pp["delivery_time"]  = (
                        lt2.get("estimated_delivery_time") or {}).get("date","")
                    _lims = [d for d in (
                        (lt2.get("estimated_handling_limit") or {}).get("date",""),
                        (lt2.get("estimated_delivery_limit") or {}).get("date",""),
                        (lt2.get("estimated_schedule_limit") or {}).get("date",""),
                    ) if d]
                    pp["limite_despacho"] = min(_lims) if _lims else ""
                except Exception:
                    pass
                antes = pp.get("impreso", False)

                # ── Regla oficial ML diferenciada por tipo ────────────────────
                # FLEX (self_service/xd_drop_off/drop_off):
                #   printed     → IMPRESO (vendedor ya imprimió la etiqueta)
                #   ready_to_print / vacío → PENDIENTE
                # COLECTA (cross_docking):
                #   printed / ready_to_print → PENDIENTE (ML aún no retiró)
                #   ready_for_pickup en adelante → IMPRESO (ML ya retiró)
                ESTADOS_FINALES = {"shipped","delivered","not_delivered","cancelled"}
                es_flex = logistica in ("self_service","xd_drop_off","drop_off")
                es_col  = logistica in ("cross_docking",)

                if status in ESTADOS_FINALES:
                    pp["impreso"] = True

                elif substatus == "buffered" and es_col:
                    # ── Colecta con substatus "buffered" ─────────────────────
                    # Según doc ML: la etiqueta NO está disponible todavía.
                    # Hay que verificar lead_time.buffering.date del shipment.
                    # Si la fecha de buffering es HOY o ANTERIOR → mostrar (pendiente listo)
                    # Si es FUTURA → ocultar (no disponible todavía)
                    import datetime as _dt
                    from datetime import timezone, timedelta
                    _uy   = timezone(timedelta(hours=-3))
                    _hoy  = _dt.datetime.now(_uy).date()
                    buf_date_str = ""
                    try:
                        lt = sd.get("lead_time") or {}
                        buf = lt.get("buffering") or {}
                        buf_date_str = buf.get("date","")
                    except Exception:
                        pass
                    if buf_date_str:
                        try:
                            # Parsear la fecha de buffering
                            buf_dt = _dt.datetime.fromisoformat(
                                buf_date_str.replace("Z","+00:00"))
                            buf_date = buf_dt.astimezone(_uy).date()
                            if buf_date <= _hoy:
                                # Fecha de buffering ya pasó o es hoy → se puede imprimir
                                pp["impreso"]       = False  # pendiente listo
                                pp["buffering_ok"]  = True
                                pp["buffering_date"]= str(buf_date)
                                pp["substatus"]     = "ready_to_print"  # normalizar
                            else:
                                # Fecha futura → no disponible, ocultar del lote
                                pp["impreso"]       = True   # tratar como impreso para ocultar
                                pp["buffering_ok"]  = False
                                pp["buffering_date"]= str(buf_date)
                                logger.debug(f"[PEDIDOS] #{oid} buffered hasta {buf_date}")
                        except Exception:
                            pp["impreso"] = False  # si no parsea, mostrar como pendiente
                    else:
                        # Sin fecha de buffering → mostrar como pendiente
                        pp["impreso"] = False

                elif es_flex:
                    # Flex: desde "printed" en adelante = IMPRESO
                    if substatus in ("printed","ready_for_pickup","in_packing_list",
                                     "in_hub","picked_up","in_pickup_list",
                                     "ready_for_pkl_creation"):
                        pp["impreso"] = True
                    else:
                        pp["impreso"] = False
                else:
                    # Colecta: "printed" sigue PENDIENTE, desde ready_for_pickup = IMPRESO
                    if substatus in ("ready_for_pickup","in_packing_list","in_hub",
                                     "picked_up","in_pickup_list","ready_for_pkl_creation"):
                        pp["impreso"] = True
                    else:
                        pp["impreso"] = False
                if not antes and pp.get("impreso"):
                    marcados_impresos += 1
                    logger.info(f"[PEDIDOS] #{oid} -> impreso (sub={substatus})")
            procesados += 1
        except requests.exceptions.Timeout:
            # ML tardó más de 8s — pasar al siguiente pedido sin bloquear
            logger.debug(f"[PEDIDOS] Timeout en shipment {p.get('shipping_id','')} — continuando")
            time.sleep(0.5)  # pequeña pausa antes del siguiente
        except requests.exceptions.ConnectionError as _ce:
            logger.debug(f"[PEDIDOS] ConnectionError: {_ce} — continuando")
            time.sleep(1.0)
        except Exception:
            pass
    if marcados_impresos:
        logger.info(f"[PEDIDOS] {marcados_impresos} nuevos impresos de {procesados} consultados")


def _mantener_tokens_vivos():
    """
    Hilo dedicado que renueva los tokens de ML periódicamente.
    Corre SIEMPRE — incluso en modo descanso — para que el token nunca expire.
    Los tokens de ML duran 6 horas; renovamos cada 3 horas por seguridad.
    Consumo mínimo: 1 request cada 3h por cuenta.
    """
    import time as _t_tok
    while True:
        try:
            for cid in list(_cuentas.keys()):
                tok = _cuentas.get(cid, {})
                if not tok.get("refresh_token"):
                    continue
                exp = tok.get("expires_at")
                # Renovar si faltan menos de 90 minutos para expirar
                if exp and isinstance(exp, datetime):
                    faltan = (exp - datetime.now()).total_seconds()
                    if faltan < 5400:   # 90 min
                        logger.info(f"[TOKEN] Renovando {cid} "
                                    f"(faltan {int(faltan//60)} min)")
                        _renovar_token_cuenta(cid)
                else:
                    # Sin fecha de expiración conocida → renovar por las dudas
                    _renovar_token_cuenta(cid)
        except Exception as e:
            logger.error(f"[TOKEN] Error en mantenimiento: {e}")
        # Verificar cada 30 minutos — muy poco consumo
        _t_tok.sleep(1800)


def _carga_inicial_pedidos():
    """
    Carga los pedidos al arrancar el servidor, sin importar el horario.
    Reintenta hasta que haya cuentas ML disponibles.
    Necesario porque tras un redeploy la memoria queda vacía y en modo
    descanso el sync no arrancaría hasta las 6:45 AM.
    """
    intentos = 0
    MAX_INTENTOS = 6

    # Esperar a que Waitress arranque estable.
    # Con el filtro ready_to_print son pocos pedidos, la carga es liviana.
    time.sleep(30)

    while intentos < MAX_INTENTOS:
        intentos += 1
        try:
            # ¿Ya hay cuentas ML conectadas?
            if not _cuentas:
                logger.info(f"[CARGA-INICIAL] Intento {intentos}/{MAX_INTENTOS}: "
                            f"esperando tokens ML...")
                continue

            with _lock:
                ya_hay = len(_pedidos_ml)
            if ya_hay > 0:
                logger.info(f"[CARGA-INICIAL] Ya hay {ya_hay} pedidos — listo")
                return

            logger.info(f"[CARGA-INICIAL] Cuentas: {list(_cuentas.keys())} — "
                        f"cargando pedidos desde ML...")
            _refresh_pedidos_worker()

            with _lock:
                n = len(_pedidos_ml)

            if n == 0:
                logger.warning(f"[CARGA-INICIAL] ML devolvió 0 pedidos "
                               f"(intento {intentos}) — reintentando...")
                continue

            logger.info(f"[CARGA-INICIAL] ✅ {n} pedidos cargados")

            # Consultar shipments de los pendientes para llenar el substatus
            with _lock:
                pend = [p for p in _pedidos_ml.values()
                        if p.get("shipping_id") and not p.get("substatus")]
            if pend:
                # Con el filtro ready_to_print son ~50 pedidos, se cubren todos
                total_a_consultar = min(len(pend), 200)
                logger.info(f"[CARGA-INICIAL] Consultando shipments de "
                            f"{total_a_consultar} pedidos...")
                for i in range(0, total_a_consultar, 25):
                    _refrescar_estado_pedidos_bg(pend[i:i+25], limite=25)
                    time.sleep(4)
                logger.info("[CARGA-INICIAL] ✅ Shipments actualizados")
            return   # listo, salir del loop

        except Exception as e:
            logger.error(f"[CARGA-INICIAL] Error intento {intentos}: {e}")
        time.sleep(30)   # pausa generosa entre intentos

    logger.warning("[CARGA-INICIAL] Agotados los reintentos sin cargar pedidos")


def _sync_pedidos_ml_periodico():
    """
    Sincroniza estado de envíos con ML.
    - Horario laboral: cada 30s
    - Modo descanso (19:30-06:45): cada 15 min
    - No corre si hay un refresh completo en curso (_refresh_lock)
    """
    time.sleep(45)
    ciclo = 0
    while True:
        try:
            if _sync_pausado():
                if ciclo % 30 == 0:
                    logger.debug(f"[SYNC] Pausado (horario/lote activo)")
            elif _refresh_lock.acquire(blocking=False):
                try:
                    with _lock:
                        todos_con_ship = [p for p in _pedidos_ml.values()
                                          if p.get("shipping_id","")]
                    if todos_con_ship:
                        # Sync adaptativo por horario (7-18 UY)
                        import datetime as _dt2
                        from datetime import timezone as _tz2, timedelta as _td2
                        _hora = _dt2.datetime.now(_tz2(_td2(hours=-3))).hour
                        _en_horario = 7 <= _hora < 18
                        if not _en_horario:
                            # Fuera de horario: solo los pendientes
                            todos_con_ship = [p for p in todos_con_ship
                                              if not p.get("impreso", False)]
                        # Contar cuántos pedidos NO tienen substatus todavía
                        _sin_sub = sum(1 for p in todos_con_ship
                                       if not p.get("substatus"))
                        if _sin_sub > 0:
                            # Hay pedidos sin consultar → procesar más por ciclo
                            limite_sync = 80 if _en_horario else 30
                        else:
                            limite_sync = 50 if _en_horario else 20
                        if todos_con_ship:
                            logger.debug(f"[SYNC] Ciclo #{ciclo}: "
                                         f"{len(todos_con_ship)} pedidos "
                                         f"({'activo' if _en_horario else 'reducido'})")
                            _refrescar_estado_pedidos_bg(todos_con_ship, limite=limite_sync)
                finally:
                    _refresh_lock.release()
        except Exception as e:
            logger.error(f"[SYNC] Error: {e}")
        ciclo += 1
        # Horario activo (7-19 UY): cada 30s para detectar impresos rápido
        # Modo descanso (19:30-6:45): cada 15 minutos — mínimo consumo Railway
        if _en_modo_descanso():
            time.sleep(900)   # 15 min en descanso
        else:
            time.sleep(30)    # 30s en horario laboral


threading.Thread(target=_auto_refresh_loop,  daemon=True).start()


def _limpiar_cache_periodico():
    """Limpia cache de etiquetas PDF cada 2h para liberar memoria RAM."""
    import gc
    while True:
        time.sleep(7200)  # 2 horas
        try:
            with _lock:
                antes = len(_etiquetas_cache)
                _etiquetas_cache.clear()
            gc.collect()
            logger.info(f"[CACHE] Limpieza: {antes} etiquetas liberadas")
        except Exception as e:
            logger.error(f"[CACHE] Error en limpieza: {e}")

threading.Thread(target=_limpiar_cache_periodico, daemon=True).start()
threading.Thread(target=_cache_cleanup_loop, daemon=True).start()

# ═══════════════════════════════════════════════════════════════════════════════
# DECORADORES
# ═══════════════════════════════════════════════════════════════════════════════

def requiere_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _cuentas:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "msg": "No autenticado con ML", "login": "/auth/login"}), 401
            return redirect("/auth/login")
        return f(*args, **kwargs)
    return decorated

# ── Telemetría de compatibilidad (solo registra, NO bloquea nada) ──────────────
# Cuenta qué tipo de credencial usa cada llamada a la API. Sirve para saber
# cuándo ya nadie usa las claves heredadas / llamadas sin clave y se pueden
# cerrar sin romper a los clientes viejos. Se guarda en compat_stats.json (un
# archivo que el código anterior nunca lee).
_compat_stats = {}
_compat_lock  = threading.Lock()
_compat_dirty = {"t": 0.0}
_COMPAT_IGNORAR = ("/api/ping", "/api/branding")
try:
    with open(os.path.join(DATA_DIR, "compat_stats.json"), encoding="utf-8") as _f:
        _compat_stats.update(json.load(_f))
except Exception:
    pass

def _tipo_credencial(k: str) -> str:
    if not k:
        return "sin_clave"
    if k.startswith("tk1."):
        return "token"
    if k in ("everest2024", "everest2025"):
        return "clave_heredada"
    if k == API_KEY:
        return "clave_maestra"
    return "clave_desconocida"

_TOPE_MB_DEFECTO = 64
_TOPES_MB = (("/api/admin/app/publicar", 320), ("/api/facturas", 80), ("/api/panel/facturas", 80),
             ("/api/escanear", 1), ("/api/reset_sku", 1), ("/webhook/ml", 1))


@app.before_request
def _tope_tamano():
    """Corta antes de leer el cuerpo los pedidos más grandes de lo razonable para esa ruta."""
    n = request.content_length
    if not n:
        return None
    tope = _TOPE_MB_DEFECTO
    for pref, mb in _TOPES_MB:
        if request.path.startswith(pref):
            tope = mb
            break
    if n > tope * 1024 * 1024:
        logger.warning(f"[SEGURIDAD] {request.path}: cuerpo de {n // 1048576} MB rechazado (tope {tope} MB)")
        return jsonify({"ok": False, "msg": f"El envío supera {tope} MB."}), 413
    return None


@app.before_request
def _telemetria_compat():
    try:
        p = request.path
        if not p.startswith(("/api/", "/auth/", "/webhook/")) or p in _COMPAT_IGNORAR:
            return
        k = (request.headers.get("X-API-Key") or request.args.get("key")
             or request.args.get("api_key") or "").strip()
        clave = f"{_tipo_credencial(k)}|{request.endpoint or p}"
        ahora = time.time()
        with _compat_lock:
            e = _compat_stats.setdefault(clave, {"n": 0, "primera": ahora, "usuarios": []})
            e["n"] += 1
            e["ultima"] = ahora
            e["version"] = request.headers.get("X-Client-Version", "")
            u = (request.args.get("usuario") or "").strip().lower()
            if u and u not in e["usuarios"] and len(e["usuarios"]) < 20:
                e["usuarios"].append(u)
            if ahora - _compat_dirty["t"] > 60 and len(_compat_stats) < 2000:
                _compat_dirty["t"] = ahora
                tmp = os.path.join(DATA_DIR, "compat_stats.json.tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(_compat_stats, f)
                os.replace(tmp, os.path.join(DATA_DIR, "compat_stats.json"))
    except Exception as e:
        logger.debug(f"[COMPAT] telemetría: {e}")


def requiere_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if _tn().via == "token":        # token firmado ya validado en before_request
            return f(*args, **kwargs)
        k = (request.headers.get("X-API-Key") or
             request.args.get("key") or request.args.get("api_key") or "").strip()
        # Claves válidas: la definida en Railway + (por defecto) las heredadas
        # que ya están dentro de los .exe instalados. Una tienda nueva define
        # ALLOW_LEGACY_KEYS=0 para que esas claves públicas NO abran su servidor.
        CLAVES_VALIDAS = {API_KEY}
        if os.environ.get("ALLOW_LEGACY_KEYS", "1").strip() != "0":
            CLAVES_VALIDAS |= {"everest2024", "everest2025"}
        CLAVES_VALIDAS.discard("")  # no aceptar clave vacía
        if not CLAVES_VALIDAS:
            return jsonify({"ok": False, "msg": "Servidor no configurado correctamente."}), 503
        if k not in CLAVES_VALIDAS:
            return jsonify({"ok": False, "msg": "Clave invalida."}), 401
        return f(*args, **kwargs)
    return decorated


# ═══════════════════════════════════════════════════════════════════════════════
# API USUARIOS — login centralizado en Railway
# ═══════════════════════════════════════════════════════════════════════════════

# ── API de usuarios ───────────────────────────────────────────────────────────

_login_fallos = {}
_login_fallos_lock = threading.Lock()


def _login_ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()


def _login_bloqueado(ip: str, usuario: str) -> bool:
    """Más de 40 fallos desde una IP o 8 para un mismo usuario en 10 minutos (app y panel web)."""
    ahora = time.time()
    with _login_fallos_lock:
        for kk in (ip, f"{ip}|{usuario.lower()}"):
            _login_fallos[kk] = [t for t in _login_fallos.get(kk, []) if ahora - t < 600]
        return len(_login_fallos[ip]) >= 40 or len(_login_fallos[f"{ip}|{usuario.lower()}"]) >= 8


def _login_fallo(ip: str, usuario: str):
    ahora = time.time()
    with _login_fallos_lock:
        _login_fallos.setdefault(ip, []).append(ahora)
        _login_fallos.setdefault(f"{ip}|{usuario.lower()}", []).append(ahora)


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    """
    Endpoint de login para la app de escritorio.
    Body JSON: {"usuario": "everest", "clave": "xxxx"}
    Respuesta: {"ok": true, "usuario": {...}} o {"ok": false, "msg": "..."}
    NO requiere API key — es el punto de entrada antes de autenticarse.
    """
    data    = request.get_json(silent=True) or {}
    usuario = str(data.get("usuario", "")).strip()
    clave   = str(data.get("clave",   "")).strip()

    if not usuario or not clave:
        return jsonify({"ok": False, "msg": "Falta usuario o clave"}), 400

    ip, ahora = _login_ip(), time.time()
    if _login_bloqueado(ip, usuario):
        return jsonify({"ok": False, "msg": "Demasiados intentos. Esperá unos minutos."}), 429

    resultado = _verificar_credenciales(usuario, clave)
    if resultado:
        cid = resultado.get("cuenta_id")
        tid = _tienda_de_cuenta(cid)
        if tid:
            t = _tiendas.get(tid)
            if not t or t.get("estado") == "suspendida":
                return jsonify({"ok": False, "msg": "La tienda está suspendida. Contactá al administrador."}), 403
            if _plan_de(tid) == "facturacion":
                return jsonify({"ok": False, "msg": "Tu plan es Facturación: se usa desde el navegador, en "
                                                    "la página del panel (/admin/usuarios)."}), 403
        logger.info(f"[AUTH] Login OK: {usuario} (rol={resultado['rol']}, tienda={tid or 'primaria'})")
        marca = dict(_marca_de(tid or None))
        marca["tienda_id"] = tid
        return jsonify({"ok": True, "usuario": resultado, "tienda": marca,
                        "token": _emitir_token(tid, resultado["usuario"], resultado["rol"])})
    else:
        logger.warning(f"[AUTH] Login FALLIDO: {usuario}")
        _login_fallo(ip, usuario)
        return jsonify({"ok": False, "msg": "Usuario o clave incorrectos"}), 401


def _identidad_gestion():
    """Quién gestiona usuarios, VERIFICADO: token de tienda o sesión del panel web.
    Los headers X-Panel-Rol / X-Panel-Cuenta ya no se creen (cualquiera podía
    mandarlos). Devuelve dict {rol, cuenta, tid, plataforma} o None."""
    tn = _tn()
    if tn.via == "token":
        u = _usuario_reg(tn.usuario) or {}
        rol, cuenta = u.get("rol", ""), u.get("cuenta_id", "")
    elif session.get("admin_panel_usuario"):
        rol = session.get("admin_panel_rol", "")
        cuenta = session.get("admin_panel_cuenta_id", "")
    else:
        return None
    tid = _tienda_de_cuenta(cuenta)
    return {"rol": rol, "cuenta": cuenta, "tid": tid,
            "plataforma": rol == "admin" and str(cuenta).lower() == "todas"}


def _gestion_alcance(idn, u) -> bool:
    """¿Puede esta identidad tocar a este usuario? (alcance de tienda + reglas de rol)"""
    if idn["plataforma"]:
        return True
    if _tienda_de_cuenta(u.get("cuenta_id")) != idn["tid"] or str(u.get("cuenta_id", "")).lower() == "todas":
        return False
    if idn["rol"] == "supervisor":
        return u.get("rol") == "operario" and u.get("cuenta_id", "") == idn["cuenta"]
    return idn["rol"] == "admin"


@app.route("/api/auth/usuarios", methods=["GET"])
@requiere_api_key
def api_usuarios_lista():
    """Lista usuarios (sin claves). Cada tienda ve solo los suyos; el admin de la
    plataforma ve todos; sin identidad se ve solo la tienda primaria (como siempre)."""
    idn = _identidad_gestion()
    if idn and idn["plataforma"]:
        vis = list(_usuarios)
    else:
        tid = idn["tid"] if idn else _tn().tid
        vis = [u for u in _usuarios if _tienda_de_cuenta(u.get("cuenta_id")) == tid]
    return jsonify({
        "ok":      True,
        "usuarios": [{k: v for k, v in u.items() if k != "clave"} for u in vis]
    })


@app.route("/api/auth/usuarios", methods=["POST"])
@requiere_api_key
def api_usuarios_crear():
    """
    Crea un nuevo usuario.
    ADMIN de plataforma (rol admin, cuenta 'todas') → cualquier rol en cualquier tienda
    ADMIN de tienda      → supervisor/operario de SU tienda
    SUPERVISOR           → solo operarios de SU cuenta
    """
    data          = request.get_json(silent=True) or {}
    usuario       = str(data.get("usuario","")).strip().lower()
    clave         = str(data.get("clave","")).strip()
    nombre        = str(data.get("nombre", usuario)).strip()
    cuenta        = str(data.get("cuenta_id","")).strip()
    rol_nuevo     = str(data.get("rol","operario")).strip()

    if not usuario or not clave:
        return jsonify({"ok": False, "msg": "Falta usuario o clave"}), 400
    if any(u.get("usuario","").lower() == usuario for u in _usuarios):
        return jsonify({"ok": False, "msg": f"El usuario '{usuario}' ya existe"}), 409

    idn = _identidad_gestion()
    if not idn or idn["rol"] not in ("admin", "supervisor"):
        return jsonify({"ok": False, "msg": "Sin permiso"}), 403

    if idn["plataforma"]:
        if rol_nuevo not in ("operario", "supervisor", "admin"):
            return jsonify({"ok": False,
                "msg": "Rol inválido. Usa: operario, supervisor o admin"}), 400
        if not cuenta:
            return jsonify({"ok": False, "msg": "Falta cuenta_id"}), 400
        if cuenta.lower().startswith("t_") and cuenta.lower() not in _tiendas:
            return jsonify({"ok": False, "msg": "Esa tienda no existe"}), 400
    elif idn["rol"] == "supervisor":
        # en el plan "solo facturación" no hay operarios: el supervisor suma otros supervisores
        permitido = "supervisor" if _plan_de(idn["tid"]) == "facturacion" else "operario"
        if rol_nuevo != permitido:
            return jsonify({"ok": False,
                "msg": "El supervisor solo puede crear " + ("supervisores de su tienda"
                       if permitido == "supervisor" else "operarios")}), 403
        cuenta = idn["cuenta"]          # no puede elegir otra tienda
    else:   # admin de una tienda
        if rol_nuevo not in ("operario", "supervisor"):
            return jsonify({"ok": False,
                "msg": "Solo podés crear supervisores u operarios"}), 403
        if not cuenta:
            return jsonify({"ok": False, "msg": "Falta cuenta_id"}), 400
        if cuenta.lower() == "todas" or _tienda_de_cuenta(cuenta) != idn["tid"]:
            return jsonify({"ok": False, "msg": "No podés crear usuarios de otra tienda"}), 403
    if cuenta.lower() == "todas" and not idn["plataforma"]:
        return jsonify({"ok": False, "msg": "Sin permiso"}), 403

    nuevo = {"usuario": usuario, "clave": _hash_clave(clave),
             "nombre": nombre, "cuenta_id": cuenta, "rol": rol_nuevo}
    _usuarios.append(nuevo)
    _guardar_usuarios()
    logger.info(f"[USUARIOS] Creado: {usuario} "
                f"(rol={rol_nuevo}, cuenta={cuenta}, por={idn['rol']}/{idn['cuenta']})")
    return jsonify({"ok": True,
                    "msg": f"Usuario '{usuario}' creado correctamente",
                    "usuario": {k: v for k, v in nuevo.items() if k != "clave"}})


@app.route("/api/auth/usuarios/<usuario_id>", methods=["PUT"])
@requiere_api_key
def api_usuarios_editar(usuario_id):
    """Edita un usuario existente (clave, nombre, cuenta_id, rol) dentro del alcance de quien edita."""
    u = next((x for x in _usuarios if x.get("usuario","").lower() == usuario_id.lower()), None)
    if not u:
        return jsonify({"ok": False, "msg": "Usuario no encontrado"}), 404

    idn = _identidad_gestion()
    if not idn or idn["rol"] not in ("admin", "supervisor") or not _gestion_alcance(idn, u):
        return jsonify({"ok": False, "msg": "Sin permiso sobre ese usuario"}), 403

    data = dict(request.get_json(silent=True) or {})
    if idn["rol"] == "supervisor":
        data.pop("rol", None)
        data.pop("cuenta_id", None)
    if not idn["plataforma"]:
        # una tienda no se sube a sí misma de nivel ni mueve usuarios a otra tienda
        if data.get("rol") == "admin":
            data.pop("rol")
        nueva_cuenta = (data.get("cuenta_id") or "").strip()
        if nueva_cuenta and (nueva_cuenta.lower() == "todas"
                             or _tienda_de_cuenta(nueva_cuenta) != idn["tid"]):
            return jsonify({"ok": False, "msg": "No podés mover usuarios a otra tienda"}), 403
    elif (data.get("cuenta_id") or "").strip().lower().startswith("t_") \
            and data["cuenta_id"].strip().lower() not in _tiendas:
        return jsonify({"ok": False, "msg": "Esa tienda no existe"}), 400
    if data.get("clave"):
        u["clave"]     = _hash_clave(data["clave"].strip())
    if data.get("nombre"):
        u["nombre"]    = data["nombre"].strip()
    if data.get("cuenta_id"):
        u["cuenta_id"] = data["cuenta_id"].strip()
    if data.get("rol") in ("operario","supervisor","admin"):
        u["rol"]       = data["rol"]
    _guardar_usuarios()
    logger.info(f"[USUARIOS] Editado: {usuario_id}")
    return jsonify({"ok": True, "msg": f"Usuario '{usuario_id}' actualizado"})


@app.route("/api/auth/usuarios/<usuario_id>/clave", methods=["PUT"])
@requiere_api_key
def api_usuarios_cambiar_clave(usuario_id):
    """Cambia la clave de un usuario dentro del alcance de quien lo pide."""
    u = next((x for x in _usuarios
               if x.get("usuario","").lower() == usuario_id.lower()), None)
    if not u:
        return jsonify({"ok": False, "msg": "Usuario no encontrado"}), 404

    idn = _identidad_gestion()
    if not idn or idn["rol"] not in ("admin", "supervisor"):
        return jsonify({"ok": False, "msg": "Sin permiso"}), 403
    if not _gestion_alcance(idn, u):
        return jsonify({"ok": False, "msg": "Sin permiso sobre ese usuario"}), 403

    data = request.get_json(silent=True) or {}
    nueva_clave = (data.get("clave","") or "").strip()
    if len(nueva_clave) < 4:
        return jsonify({"ok": False, "msg": "Mínimo 4 caracteres"}), 400

    u["clave"] = _hash_clave(nueva_clave)
    _guardar_usuarios()
    logger.info(f"[USUARIOS] Clave cambiada: {usuario_id} (por {idn['rol']})")
    return jsonify({"ok": True, "msg": f"Clave de '{usuario_id}' actualizada"})


@app.route("/api/auth/usuarios/<usuario_id>", methods=["DELETE"])
@requiere_api_key
def api_usuarios_eliminar(usuario_id):
    """
    Elimina un usuario dentro del alcance de quien lo pide
    (nunca el último admin de la plataforma).
    """
    global _usuarios
    u = next((x for x in _usuarios
               if x.get("usuario","").lower() == usuario_id.lower()), None)
    if not u:
        return jsonify({"ok": False, "msg": "Usuario no encontrado"}), 404

    idn = _identidad_gestion()
    if not idn or idn["rol"] not in ("admin", "supervisor"):
        return jsonify({"ok": False, "msg": "Sin permiso"}), 403
    if not _gestion_alcance(idn, u):
        return jsonify({"ok": False, "msg": "No podés eliminar usuarios de otra tienda"}), 403
    if u.get("rol") == "admin":
        admins = [x for x in _usuarios if x.get("rol") == "admin"
                  and str(x.get("cuenta_id", "")).lower() == str(u.get("cuenta_id", "")).lower()]
        if len(admins) <= 1 and str(u.get("cuenta_id", "")).lower() == "todas":
            return jsonify({"ok": False,
                "msg": "No podés eliminar el único admin"}), 400

    _usuarios = [x for x in _usuarios
                 if x.get("usuario","").lower() != usuario_id.lower()]
    _guardar_usuarios()
    logger.info(f"[USUARIOS] Eliminado: {usuario_id} (por {idn['rol']})")
    return jsonify({"ok": True, "msg": f"Usuario '{usuario_id}' eliminado"})



# ═══════════════════════════════════════════════════════════════════════════════
# AUTH ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

def _generar_pkce():
    import hashlib, base64, secrets
    verifier  = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


_PKCE_TTL  = 15 * 60
_pkce_lock = threading.Lock()

def _pkce_ruta():
    return os.path.join(DATA_DIR, "pkce_pending.json")

def _pkce_persistir():
    """Guarda los PKCE pendientes (sobreviven a un reinicio del servidor entre el
    clic en 'conectar' y el regreso de ML). Descarta los vencidos. Llamar con el lock."""
    ahora = time.time()
    for s in [s for s, e in _pkce_store.items() if ahora - e.get("ts", 0) > _PKCE_TTL]:
        _pkce_store.pop(s, None)
    try:
        tmp = _pkce_ruta() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_pkce_store, f)
        os.replace(tmp, _pkce_ruta())
    except Exception as e:
        logger.error(f"[AUTH] No se pudo persistir PKCE: {e}")

def _pkce_guardar(state, entry):
    with _pkce_lock:
        _pkce_store[state] = dict(entry, ts=time.time())
        _pkce_persistir()

def _pkce_tomar(state):
    """Devuelve (y consume) el PKCE de ese state, o None si no existe/venció."""
    with _pkce_lock:
        entry = _pkce_store.pop(state, None)
        if entry is None:
            try:
                with open(_pkce_ruta(), encoding="utf-8") as f:
                    entry = json.load(f).get(state)
            except Exception:
                entry = None
        _pkce_persistir()
    if entry and time.time() - entry.get("ts", 0) > _PKCE_TTL:
        return None
    return entry


@app.route("/auth/login")
def auth_login():
    import secrets
    cuenta_id = request.args.get("cuenta", "cuenta_0")
    invite    = request.args.get("invite", "")
    tienda_id = ""
    if invite:
        import hashlib
        h = hashlib.sha256(invite.encode()).hexdigest()
        with _tiendas_lock:
            t = next((x for x in _tiendas.values()
                      if (x.get("invitacion") or {}).get("hash") == h), None)
            if (not t or t["invitacion"].get("expira", 0) < time.time()
                    or t.get("estado") == "suspendida"):
                return _html_error("El enlace no es válido o venció",
                                   "Pedí un enlace nuevo al administrador.")
            tienda_id = cuenta_id = t["id"]
    elif cuenta_id.startswith("t_"):
        return _html_error("Cuenta inválida", "Esa tienda solo se conecta con su enlace de invitación.")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", cuenta_id):
        return _html_error("Cuenta inválida", "El identificador de cuenta no es válido.")
    return _redirigir_a_ml(cuenta_id, tienda_id)


def _redirigir_a_ml(cuenta_id, tienda_id="", volver=""):
    """Manda a autorizar en Mercado Libre (PKCE). 'volver': página del panel a la que regresar al
    terminar (si no, se muestra la página de "Conectado")."""
    import secrets
    state               = secrets.token_urlsafe(16)
    verifier, challenge = _generar_pkce()
    _pkce_guardar(state, {"verifier": verifier, "cuenta_id": cuenta_id, "tienda_id": tienda_id,
                          "volver": volver})
    url = (f"{ML_AUTH_URL}/authorization?response_type=code"
           f"&client_id={ML_APP_ID}&redirect_uri={ML_REDIRECT}"
           f"&scope=read%20write%20offline_access&state={state}"
           f"&code_challenge={challenge}&code_challenge_method=S256")
    return redirect(url)


@app.route("/facturacion/conectar-ml")
def facturacion_conectar_ml():
    """Botón "Conectar Mercado Libre" del panel: el supervisor de una tienda nueva autoriza SU cuenta.
    Es lo mismo que el enlace de invitación, pero sin tener que pedirlo al administrador."""
    tn = _tn()
    if not session.get("admin_panel_usuario") or not tn.tid or tn.via != "sesion" or not _fact_es_supervisor():
        return redirect("/admin/usuarios")
    t = _tiendas.get(tn.tid)
    if not t or t.get("estado") == "suspendida":
        return _html_error("La tienda está suspendida", "Contactá al administrador.")
    if not _multi_tienda_activo():
        return _html_error("Todavía no está habilitado",
                           "La conexión de tiendas nuevas aún no está activada en este servidor.")
    return _redirigir_a_ml(tn.tid, tn.tid, volver="/facturacion")


@app.route("/auth/callback")
def auth_callback():
    code  = request.args.get("code")
    error = request.args.get("error")
    state = request.args.get("state", "")
    if error or not code:
        return _html_error(f"Error de autorizacion: {error or 'sin codigo'}",
                           f"Redirect URI: <code>{_e(ML_REDIRECT)}</code>")
    entry = _pkce_tomar(state)
    if not entry:
        # Antes se seguía igual y el token terminaba pisando a 'cuenta_0'.
        # Ahora no se registra nada: hay que volver a iniciar la conexión.
        logger.warning(f"[AUTH] State '{state}' desconocido o vencido — se rechaza")
        return _html_error("La autorización venció o no se reconoce",
                           "Volvé a iniciar la conexión con Mercado Libre desde el "
                           "panel o la app (el enlace dura 15 minutos).")
    verifier  = entry.get("verifier")
    cuenta_id = entry.get("cuenta_id", "cuenta_0")
    tienda_id = entry.get("tienda_id", "")
    if tienda_id and not _multi_tienda_activo():
        # Hasta que el aislamiento entre tiendas esté verificado (fase 1) no se
        # conecta ninguna tienda nueva: sus pedidos entrarían al listado global.
        return _html_error("Todavía no está habilitado",
                           "La conexión de tiendas nuevas aún no está activada en este servidor.")
    payload = {"grant_type": "authorization_code", "client_id": ML_APP_ID,
               "client_secret": ML_SECRET_KEY, "code": code, "redirect_uri": ML_REDIRECT}
    if verifier:
        payload["code_verifier"] = verifier
    try:
        r = requests.post(ML_API_URL + "/oauth/token",
                          headers={"Accept": "application/json",
                                   "Content-Type": "application/x-www-form-urlencoded"},
                          data=payload, timeout=15)
        if r.status_code != 200:
            try:
                err_detail = json.dumps(r.json(), indent=2, ensure_ascii=False)
            except Exception:
                err_detail = r.text
            return _html_error(f"Error obteniendo token ({r.status_code})",
                               f"<pre>{_e(err_detail)}</pre>")
        d   = r.json()
        tok = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token",""),
               "expires_at": datetime.now() + timedelta(seconds=d.get("expires_in", 21600))}
        me_r = requests.get(ML_API_URL + "/users/me",
                            headers={"Authorization": f"Bearer {tok['access_token']}"},
                            timeout=8)
        if me_r.status_code == 200:
            me = me_r.json()
            tok["user_id"]  = str(me.get("id",""))
            tok["nickname"] = me.get("nickname", cuenta_id)
        else:
            tok["user_id"] = ""; tok["nickname"] = cuenta_id

        import html as _html
        uid = str(tok.get("user_id", ""))
        if tienda_id:
            # Tienda nueva: su cuenta de ML no puede ser una que ya esté en otra tienda.
            if not uid or any(str(t.get("user_id", "")) == uid for c, t in _cuentas.items() if c != cuenta_id):
                return _html_error("Esa cuenta de Mercado Libre ya está conectada",
                                   "Cada tienda necesita su propia cuenta de Mercado Libre.")
        # La misma cuenta de ML ya registrada en otro espacio: se renueva ESE
        # espacio (nunca se duplica la cuenta ni se pisa otro).
        if uid:
            for cid, t in list(_cuentas.items()):
                if cid != cuenta_id and str(t.get("user_id", "")) == uid:
                    logger.info(f"[TOKEN] La cuenta ML {uid} ya estaba en '{cid}': "
                                f"se renueva ahí (se pidió '{cuenta_id}')")
                    cuenta_id = cid
                    break
        # Un espacio ocupado por OTRA cuenta de ML nunca se sobrescribe.
        ocupante = _cuentas.get(cuenta_id)
        if ocupante and ocupante.get("user_id") and str(ocupante["user_id"]) != uid:
            logger.warning(f"[AUTH] Rechazado: '{cuenta_id}' pertenece a otra cuenta de ML")
            return _html_error("Ese espacio ya está ocupado por otra cuenta",
                               "Esta cuenta de Mercado Libre no coincide con la que ya "
                               "está conectada en ese lugar, así que no se cambió nada.")
        if not uid:
            logger.warning(f"[AUTH] No se pudo verificar el user_id de ML para '{cuenta_id}'")
        _cuentas[cuenta_id] = tok
        if cuenta_id == "cuenta_0":
            _tokens.update(tok)
        if tienda_id:
            with _tiendas_lock:
                t = _tiendas.get(tienda_id)
                if t:
                    t.update(estado="activa", ml_user_id=uid, nickname=tok.get("nickname", ""))
                    t.pop("invitacion", None)      # un solo uso
                    _tiendas_guardar()
        _guardar_tokens()
        logger.info(f"[TOKEN] Conectado: {tok.get('nickname','?')} -> {cuenta_id}")
        threading.Thread(target=_refresh_pedidos_worker_cuenta, args=(cuenta_id,), daemon=True).start()
        if entry.get("volver") in ("/facturacion",):       # conectada desde el botón del panel
            return redirect(entry["volver"] + "?ml=conectado")
        return _html_ok(f"Conectado como <b>{_html.escape(str(tok['nickname']))}</b>",
                        f"Cuenta registrada como <b>{_html.escape(cuenta_id)}</b>.")
    except Exception as e:
        return _html_error("Error inesperado", _e(str(e)))


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    # Desconecta una cuenta de ML: antes lo podía hacer cualquiera con solo
    # abrir la URL. Ahora exige la clave API o una sesión de panel.
    k = (request.headers.get("X-API-Key") or "").strip()
    claves = {API_KEY}
    if os.environ.get("ALLOW_LEGACY_KEYS", "1").strip() != "0":
        claves |= {"everest2024", "everest2025"}
    claves.discard("")
    if k not in claves and not session.get("admin_panel_usuario"):
        return jsonify({"ok": False, "msg": "No autorizado"}), 401
    cuenta_id = request.args.get("cuenta", "cuenta_0")
    if not _tn_cuenta_ok(cuenta_id):
        _tn_denegar("Cuenta de otra tienda")
    if cuenta_id in _cuentas:
        del _cuentas[cuenta_id]
        for oid in [o for o, p in list(_pedidos_ml.items()) if p.get("_cuenta") == cuenta_id]:
            _pedidos_ml.pop(oid, None)
    if cuenta_id == "cuenta_0":
        _tokens.clear()
    return jsonify({"ok": True})


@app.route("/auth/status")
def auth_status():
    _cta = _cuentas.get(_tn().tid or "cuenta_0", {})
    return jsonify({
        "autenticado": bool(_tn_cuentas()),
        "nickname":    _cta.get("nickname",""),
        "user_id":     _cta.get("user_id",""),
        "pedidos":     len(_pv_values()),
        "cuentas":     _cuentas_info(),
        "ultimo_refresh": _ultimo_refresh_pedidos.strftime("%d/%m %H:%M:%S")
                          if _ultimo_refresh_pedidos else "-",
    })

@app.route("/api/cuentas")
def api_cuentas():
    return jsonify({"ok": True, "cuentas": _cuentas_info()})


# ══════════════════════════════════════════════════════════════════════════════
# REGISTRO DE TIENDAS (multi-tienda). Mientras MULTI_TIENDA!=1 solo existe la
# tienda primaria (la actual) y el callback de ML rechaza conectar otras.
# Datos de las tiendas nuevas: DATA_DIR/tiendas/<id>/ (el código anterior nunca
# lo lee, así un rollback no mezcla nada con la tienda actual).
# ══════════════════════════════════════════════════════════════════════════════
TIENDAS_PATH  = os.path.join(DATA_DIR, "tiendas.json")
TIENDAS_DIR   = os.path.join(DATA_DIR, "tiendas")
_tiendas_lock = threading.RLock()
_tiendas      = {}          # id -> registro
_admin_fallos = {}          # ip -> [timestamps] (límite de intentos del admin)


def _multi_tienda_activo() -> bool:
    return os.environ.get("MULTI_TIENDA", "0").strip() == "1"


def _tiendas_guardar():
    with _tiendas_lock:
        os.makedirs(os.path.dirname(TIENDAS_PATH), exist_ok=True)
        tmp = TIENDAS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"tiendas": list(_tiendas.values())}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, TIENDAS_PATH)


def _tiendas_cargar():
    try:
        with open(TIENDAS_PATH, encoding="utf-8") as f:
            for t in json.load(f).get("tiendas", []):
                _tiendas[t["id"]] = t
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"[TIENDAS] Error cargando: {e}")


def _asegurar_primaria():
    """Garantiza el registro de la tienda actual (primaria): id = su cuenta de ML
    (o la cuenta más usada por sus usuarios). No mueve ningún dato existente."""
    with _tiendas_lock:
        if any(t.get("primary") for t in _tiendas.values()):
            return
        cid = next(iter(_cuentas), None)
        if not cid:
            from collections import Counter
            c = Counter(u.get("cuenta_id") for u in _usuarios if u.get("cuenta_id") not in (None, "", "todas"))
            cid = c.most_common(1)[0][0] if c else None
        if not cid:
            return      # aún no se sabe cuál es: se reintenta más adelante
        nick = (_cuentas.get(cid) or {}).get("nickname", cid)
        _tiendas[cid] = {"id": cid, "primary": True, "estado": "activa",
                         "nombre": nick, "cuentas": [cid],
                         "ml_user_id": (_cuentas.get(cid) or {}).get("user_id", ""),
                         "creada": datetime.now().isoformat(timespec="seconds")}
        _tiendas_guardar()
        logger.info(f"[TIENDAS] Tienda primaria registrada: {cid} ({nick})")


def _tienda_publica(t: dict) -> dict:
    inv = t.get("invitacion") or {}
    vigente = bool(inv.get("hash")) and inv.get("expira", 0) > time.time()
    marca = _marca_de(t["id"])
    return {"id": t["id"], "primary": bool(t.get("primary")), "estado": t.get("estado", ""),
            "nombre": marca["nombre"] or t.get("nombre", ""), "subtitulo": marca["subtitulo"],
            "tiene_logo": marca["tiene_logo"], "nickname": (_cuentas.get(t["id"]) or {}).get("nickname", t.get("nickname", "")),
            "ml_conectado": t["id"] in _cuentas, "invitacion_vigente": vigente,
            "plan": t.get("plan") or "completo"}


# Plan de cada tienda: "completo" (picking + todo, lo de siempre) o "facturacion" (solo el panel de
# Facturación y sus usuarios, sin app de escritorio). Sin campo = completo.
PLANES_TIENDA = {"completo": "Completo", "facturacion": "Solo facturación"}


def _plan_de(tid) -> str:
    return ((_tiendas.get(tid) or {}).get("plan") or "completo") if tid else "completo"


def _tienda_crear(nombre, subtitulo="", logo_raw=None, plan="completo") -> str:
    """Crea una tienda nueva en estado pendiente_ml y devuelve su id. Lanza ValueError con el motivo.
    La usan la app de escritorio (/api/admin/tiendas) y la pestaña Tiendas del panel."""
    import secrets
    nombre = (nombre or "").strip()[:40]
    if not nombre:
        raise ValueError("Falta el nombre de la tienda")
    if plan not in PLANES_TIENDA:
        raise ValueError("Plan inválido")
    if logo_raw is None and plan == "completo":
        raise ValueError("Para crear la tienda hay que elegir su logo")      # se ve al iniciar sesión en la app
    if logo_raw is not None and (len(logo_raw) > 1_500_000 or not _sniff_imagen(logo_raw)):
        raise ValueError("El logo debe ser PNG, JPG o WEBP de hasta 1.5 MB")
    with _tiendas_lock:
        tid = "t_" + secrets.token_hex(3)
        while tid in _tiendas or tid in _cuentas:
            tid = "t_" + secrets.token_hex(3)
        _tiendas[tid] = {"id": tid, "primary": False, "estado": "pendiente_ml", "nombre": nombre,
                         "subtitulo": (subtitulo or "").strip()[:60], "cuentas": [tid],
                         "creada": datetime.now().isoformat(timespec="seconds"), "plan": plan}
        if logo_raw is not None:
            os.makedirs(os.path.dirname(_logo_path(tid)), exist_ok=True)
            with open(_logo_path(tid), "wb") as f:
                f.write(logo_raw)
            _tiendas[tid]["logo_ts"] = str(int(time.time()))
        _tiendas_guardar()
    logger.info(f"[TIENDAS] Creada {tid} ({nombre}, plan {plan})")
    return tid


def _tienda_invitacion(tid) -> str:
    """Enlace de un solo uso (48 h) para que el dueño de la tienda autorice su cuenta de ML.
    Lanza ValueError si la tienda no puede recibirlo."""
    import secrets, hashlib
    with _tiendas_lock:
        t = _tiendas.get(tid)
        if not t:
            raise ValueError("Tienda no encontrada")
        if t.get("primary"):
            raise ValueError("La tienda principal ya está conectada")
        if t.get("estado") == "suspendida":
            raise ValueError("La tienda está suspendida")
        token = secrets.token_urlsafe(24)
        t["invitacion"] = {"hash": hashlib.sha256(token.encode()).hexdigest(),
                           "expira": time.time() + 48 * 3600}
        _tiendas_guardar()
    base = ML_REDIRECT.rsplit("/auth/callback", 1)[0] if ML_REDIRECT else request.host_url.rstrip("/")
    return f"{base}/auth/login?invite={token}"


def _tienda_cambiar_estado(tid, nuevo) -> dict:
    with _tiendas_lock:
        t = _tiendas.get(tid)
        if not t or t.get("primary"):
            raise ValueError("No se puede cambiar esa tienda")
        if nuevo not in ("suspendida", "activa", "pendiente_ml"):
            raise ValueError("Estado inválido")
        t["estado"] = nuevo
        _tiendas_guardar()
        return _tienda_publica(t)


def _tienda_eliminar(tid, confirmar) -> dict:
    """Elimina una tienda SUSPENDIDA: su registro, sus usuarios, su conexión con ML, sus pedidos y
    lotes en memoria. Su carpeta (facturas, config, token) no se destruye: se mueve a
    DATA_DIR/tiendas_borradas/<id>_<fecha>/ por si hay que recuperarla. Lanza ValueError."""
    import shutil
    with _tiendas_lock:
        t = _tiendas.get(tid)
        if not t or t.get("primary") or not str(tid).startswith("t_"):
            raise ValueError("No se puede eliminar esa tienda")
        if t.get("estado") != "suspendida":
            raise ValueError("Primero suspendé la tienda; después se puede eliminar")
        if str(confirmar or "").strip().lower() != str(t.get("nombre") or "").strip().lower():
            raise ValueError("Para confirmar, escribí el nombre exacto de la tienda")
        _tiendas.pop(tid)
        _tiendas_guardar()
    usuarios = [u.get("usuario") for u in _usuarios if str(u.get("cuenta_id", "")).lower() == tid]
    _usuarios[:] = [u for u in _usuarios if str(u.get("cuenta_id", "")).lower() != tid]
    _guardar_usuarios()
    _cuentas.pop(tid, None)
    _ml_sessions.pop(tid, None)
    for oid in [o for o, p in list(_pedidos_ml.items()) if p.get("_cuenta") == tid]:
        _pedidos_ml.pop(oid, None)
    for clave in [c for c in list(_estados_canal) if str(c).startswith(tid + ":")]:
        _estados_canal.pop(clave, None)
    carpeta = os.path.join(TIENDAS_DIR, tid)
    destino = ""
    if os.path.isdir(carpeta):
        destino = os.path.join(DATA_DIR, "tiendas_borradas", f"{tid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        shutil.move(carpeta, destino)
    _guardar_tokens()
    logger.warning(f"[TIENDAS] Eliminada {tid} ({t.get('nombre')}): usuarios {usuarios}; datos en {destino or '-'}")
    return {"id": tid, "nombre": t.get("nombre", ""), "usuarios": usuarios}


def _logo_path(tienda_id: str) -> str:
    return os.path.join(TIENDAS_DIR, tienda_id, "logo.bin")


def _marca_de(tienda_id=None) -> dict:
    """Marca de una tienda. La primaria sigue usando las claves de config_app
    (como hasta ahora); las nuevas, su carpeta propia."""
    t = _tiendas.get(tienda_id) if tienda_id else None
    if t and not t.get("primary"):
        return {"personalizado": True, "nombre": (t.get("nombre") or "").strip(),
                "subtitulo": (t.get("subtitulo") or "").strip(),
                "tiene_logo": os.path.exists(_logo_path(t["id"])), "logo_v": t.get("logo_ts", "")}
    return _marca_actual()


def _sniff_imagen(raw: bytes):
    if raw.startswith(b"\x89PNG"): return "image/png"
    if raw.startswith(b"\xff\xd8"): return "image/jpeg"
    if raw.startswith(b"GIF8"): return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP": return "image/webp"
    return None


def requiere_admin_plataforma(f):
    """Identidad del dueño de la plataforma: usuario con rol admin y cuenta 'todas',
    enviada en X-Admin-Usuario / X-Admin-Clave. Con límite de intentos por IP."""
    @wraps(f)
    def decorated(*args, **kwargs):
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        ahora = time.time()
        fallos = [t for t in _admin_fallos.get(ip, []) if ahora - t < 300]
        if len(fallos) >= 8:
            return jsonify({"ok": False, "msg": "Demasiados intentos. Esperá unos minutos."}), 429
        u = _verificar_credenciales(request.headers.get("X-Admin-Usuario", ""),
                                    request.headers.get("X-Admin-Clave", ""))
        if not u or u.get("rol") != "admin" or u.get("cuenta_id") != "todas":
            fallos.append(ahora); _admin_fallos[ip] = fallos
            return jsonify({"ok": False, "msg": "Solo el administrador general puede hacer esto."}), 403
        _admin_fallos.pop(ip, None)
        _asegurar_primaria()
        return f(*args, **kwargs)
    return decorated


@app.route("/api/admin/tiendas", methods=["GET"])
@requiere_admin_plataforma
def api_tiendas_listar():
    with _tiendas_lock:
        lista = [_tienda_publica(t) for t in _tiendas.values()]
    return jsonify({"ok": True, "tiendas": lista, "multi_tienda": _multi_tienda_activo()})


@app.route("/api/admin/tiendas", methods=["POST"])
@requiere_admin_plataforma
def api_tiendas_crear():
    import base64
    d = request.get_json(silent=True) or {}
    if not (d.get("nombre") or "").strip():
        return jsonify({"ok": False, "msg": "Falta el nombre de la tienda"}), 400
    logo_raw = None
    if d.get("logo_b64"):
        try:
            logo_raw = base64.b64decode(d["logo_b64"])
        except Exception:
            return jsonify({"ok": False, "msg": "Logo inválido"}), 400
    try:     # la app de escritorio no manda plan: completo, con logo obligatorio (como siempre)
        tid = _tienda_crear(d.get("nombre"), d.get("subtitulo"), logo_raw, d.get("plan") or "completo")
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    with _tiendas_lock:
        pub = _tienda_publica(_tiendas[tid])
    return jsonify({"ok": True, "tienda": pub})


@app.route("/api/admin/tiendas/<tid>", methods=["PUT"])
@requiere_admin_plataforma
def api_tiendas_editar(tid):
    import base64
    d = request.get_json(silent=True) or {}
    with _tiendas_lock:
        t = _tiendas.get(tid)
        if not t:
            return jsonify({"ok": False, "msg": "Tienda no encontrada"}), 404
        nombre = (d.get("nombre") if "nombre" in d else None)
        subt   = (d.get("subtitulo") if "subtitulo" in d else None)
        logo_raw = None
        if d.get("logo_b64"):
            try:
                logo_raw = base64.b64decode(d["logo_b64"])
            except Exception:
                return jsonify({"ok": False, "msg": "Logo inválido"}), 400
            if len(logo_raw) > 1_500_000 or not _sniff_imagen(logo_raw):
                return jsonify({"ok": False, "msg": "El logo debe ser PNG, JPG o WEBP de hasta 1.5 MB"}), 400
        if t.get("primary"):
            cfg = _cargar_config_app()
            if nombre is not None: cfg["tienda_nombre"] = nombre.strip()[:40]
            if subt is not None:   cfg["tienda_subtitulo"] = subt.strip()[:60]
            if logo_raw is not None:
                cfg["tienda_logo_b64"] = d["logo_b64"]; cfg["tienda_logo_ext"] = ""
                cfg["tienda_logo_ts"] = str(int(time.time()))
            if d.get("quitar_logo"):
                cfg["tienda_logo_b64"] = ""; cfg["tienda_logo_ts"] = str(int(time.time()))
            _guardar_config_app(cfg)
        else:
            if nombre is not None: t["nombre"] = nombre.strip()[:40]
            if subt is not None:   t["subtitulo"] = subt.strip()[:60]
            if logo_raw is not None:
                os.makedirs(os.path.dirname(_logo_path(tid)), exist_ok=True)
                with open(_logo_path(tid), "wb") as f:
                    f.write(logo_raw)
                t["logo_ts"] = str(int(time.time()))
            if d.get("quitar_logo"):
                return jsonify({"ok": False, "msg": "Una tienda no puede quedar sin logo; elegí otro para reemplazarlo"}), 400
            _tiendas_guardar()
        pub = _tienda_publica(t)
    return jsonify({"ok": True, "tienda": pub})


@app.route("/api/admin/tiendas/<tid>/invitacion", methods=["POST"])
@requiere_admin_plataforma
def api_tiendas_invitacion(tid):
    """Link de un solo uso (48 h) para que el dueño de la tienda autorice su cuenta de ML."""
    try:
        link = _tienda_invitacion(tid)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), (404 if "no encontrada" in str(e) else 400)
    return jsonify({"ok": True, "link": link, "expira_horas": 48,
                    "multi_tienda_activo": _multi_tienda_activo()})


@app.route("/api/admin/tiendas/<tid>/estado", methods=["POST"])
@requiere_admin_plataforma
def api_tiendas_estado(tid):
    d = request.get_json(silent=True) or {}
    try:
        pub = _tienda_cambiar_estado(tid, d.get("estado"))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    return jsonify({"ok": True, "tienda": pub})


# ── Pestaña "Tiendas" del panel web (solo el admin de la plataforma, por sesión) ─────────────────
def _admin_plataforma_sesion() -> bool:
    """Admin de la plataforma (rol admin, cuenta 'todas') logueado en el panel, verificado contra el
    registro de usuarios (no alcanza con lo que diga la cookie)."""
    u = _usuario_reg(session.get("admin_panel_login")) if session.get("admin_panel_usuario") else None
    return bool(u and u.get("rol") == "admin" and str(u.get("cuenta_id", "")).lower() == "todas")


def requiere_admin_panel(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _admin_plataforma_sesion():
            return jsonify({"ok": False, "msg": "Solo el administrador general puede hacer esto."}), 403
        _asegurar_primaria()
        return f(*args, **kwargs)
    return decorated


def _tienda_para_panel(t: dict) -> dict:
    pub = _tienda_publica(t)
    pub["supervisores"] = [u.get("usuario") for u in _usuarios
                           if str(u.get("cuenta_id", "")).lower() == t["id"].lower()
                           and u.get("rol") in ("admin", "supervisor")]
    pub["creada"] = t.get("creada", "")
    return pub


@app.route("/admin/tiendas")
def panel_tiendas():
    if not _admin_plataforma_sesion():
        return redirect("/admin/usuarios")
    html = _leer_template("tiendas.html")
    if isinstance(html, tuple):
        return html
    return html.replace("__BARRA_PANEL__", _barra_panel("tiendas"))


@app.route("/api/panel/tiendas", methods=["GET"])
@requiere_admin_panel
def api_panel_tiendas():
    with _tiendas_lock:
        lista = [_tienda_para_panel(t) for t in _tiendas.values()]
    lista.sort(key=lambda t: (not t["primary"], t.get("creada", "")), reverse=False)
    return jsonify({"ok": True, "tiendas": lista, "multi_tienda": _multi_tienda_activo(),
                    "planes": PLANES_TIENDA})


@app.route("/api/panel/tiendas", methods=["POST"])
@requiere_admin_panel
def api_panel_tiendas_crear():
    """Crea la tienda y su primer supervisor en un paso. El supervisor entra al panel con su usuario y
    clave y conecta su Mercado Libre con el botón del panel."""
    import base64
    d = request.get_json(silent=True) or {}
    usuario = str(d.get("usuario") or "").strip().lower()
    clave = str(d.get("clave") or "").strip()
    if not re.fullmatch(r"[a-z0-9._-]{3,30}", usuario):
        return jsonify({"ok": False, "msg": "El usuario debe tener de 3 a 30 letras, números, punto o guion"}), 400
    if len(clave) < 6:
        return jsonify({"ok": False, "msg": "La clave debe tener al menos 6 caracteres"}), 400
    if _usuario_reg(usuario):
        return jsonify({"ok": False, "msg": f"El usuario '{usuario}' ya existe"}), 409
    logo_raw = None
    if d.get("logo_b64"):
        try:
            logo_raw = base64.b64decode(d["logo_b64"])
        except Exception:
            return jsonify({"ok": False, "msg": "Logo inválido"}), 400
    try:
        tid = _tienda_crear(d.get("nombre"), d.get("subtitulo"), logo_raw, d.get("plan") or "facturacion")
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    _usuarios.append({"usuario": usuario, "clave": _hash_clave(clave), "nombre": str(d.get("nombre_usuario") or usuario).strip()[:60],
                      "cuenta_id": tid, "rol": "supervisor"})
    _guardar_usuarios()
    logger.info(f"[TIENDAS] {tid}: supervisor '{usuario}' creado desde el panel")
    with _tiendas_lock:
        pub = _tienda_para_panel(_tiendas[tid])
    return jsonify({"ok": True, "tienda": pub})


@app.route("/api/panel/tiendas/<tid>/estado", methods=["POST"])
@requiere_admin_panel
def api_panel_tiendas_estado(tid):
    try:
        pub = _tienda_cambiar_estado(tid, (request.get_json(silent=True) or {}).get("estado"))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    return jsonify({"ok": True, "tienda": pub})


@app.route("/api/panel/tiendas/<tid>/plan", methods=["POST"])
@requiere_admin_panel
def api_panel_tiendas_plan(tid):
    plan = (request.get_json(silent=True) or {}).get("plan")
    with _tiendas_lock:
        t = _tiendas.get(tid)
        if not t or t.get("primary"):
            return jsonify({"ok": False, "msg": "No se puede cambiar esa tienda"}), 400
        if plan not in PLANES_TIENDA:
            return jsonify({"ok": False, "msg": "Plan inválido"}), 400
        t["plan"] = plan
        _tiendas_guardar()
        pub = _tienda_para_panel(t)
    logger.info(f"[TIENDAS] {tid}: plan {plan}")
    return jsonify({"ok": True, "tienda": pub})


@app.route("/api/panel/tiendas/<tid>/eliminar", methods=["POST"])
@requiere_admin_panel
def api_panel_tiendas_eliminar(tid):
    try:
        res = _tienda_eliminar(tid, (request.get_json(silent=True) or {}).get("confirmar"))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    return jsonify({"ok": True, "eliminada": res})


@app.route("/api/panel/tiendas/<tid>/invitacion", methods=["POST"])
@requiere_admin_panel
def api_panel_tiendas_invitacion(tid):
    try:
        link = _tienda_invitacion(tid)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    return jsonify({"ok": True, "link": link, "expira_horas": 48})




# ══════════════════════════════════════════════════════════════════════════════
# TENENCIA (multi-tienda, fase 1) — quién llama y de qué tienda es.
#
# · Login → token firmado "tk1.…" que viaja en el MISMO header X-API-Key.
# · Token válido → esa tienda. Token inválido/vencido → 401 (nunca cae a Everest).
# · Sin token (clientes viejos / clave heredada / sin clave) → tienda PRIMARIA
#   (Everest), exactamente como siempre; pero NUNCA puede tocar datos de otra tienda.
# · Una tienda nueva solo puede usar las rutas de _TENANT_READY (las demás → 403).
# · TENANT_ENFORCE=on|shadow|off (por defecto on). En shadow solo registra.
# ══════════════════════════════════════════════════════════════════════════════
from flask import g, has_request_context

_TK_PREFIX  = "tk1."
_TK_MAX_AGE = 30 * 24 * 3600


class _TnDenegado(Exception):
    def __init__(self, msg="No autorizado para esta tienda", codigo=403):
        super().__init__(msg)
        self.msg, self.codigo = msg, codigo


class _Tn:
    """Tienda de la llamada en curso. tid '' = tienda primaria (Everest)."""
    __slots__ = ("tid", "via", "usuario", "rol")

    def __init__(self, tid="", via="anon", usuario="", rol=""):
        self.tid, self.via, self.usuario, self.rol = tid, via, usuario, rol


_TN_PRIMARIA = _Tn()


def _tn() -> _Tn:
    if has_request_context():
        return getattr(g, "tn", None) or _TN_PRIMARIA
    return _TN_PRIMARIA


def _tn_modo() -> str:
    m = os.environ.get("TENANT_ENFORCE", "on").strip().lower()
    return m if m in ("on", "shadow", "off") else "on"


def _tn_denegar(msg="No autorizado para esta tienda", codigo=403):
    """Corta la llamada (modo on) o solo la registra (shadow)."""
    modo = _tn_modo()
    if modo == "off":
        return
    if has_request_context():
        logger.warning(f"[TENANT-{modo.upper()}] {request.method} {request.path} "
                       f"tienda='{_tn().tid or 'primaria'}' via={_tn().via} usuario='{_tn().usuario}': {msg}")
    if modo == "on":
        raise _TnDenegado(msg, codigo)


@app.errorhandler(_TnDenegado)
def _on_tn_denegado(e):
    return jsonify({"ok": False, "msg": e.msg}), e.codigo


def _tienda_de_cuenta(cid) -> str:
    """Tienda dueña de una cuenta: las 't_*' son de su propia tienda; todo lo demás
    ('todas', 'cuenta_0', 'cuenta_2'…) pertenece a la primaria ('')."""
    c = str(cid or "").strip().lower()
    return c if c.startswith("t_") else ""


def _usuario_reg(usuario):
    u = str(usuario or "").strip().lower()
    return next((x for x in _usuarios if str(x.get("usuario", "")).lower() == u), None)


def _tn_cuenta_ok(cid) -> bool:
    """¿Esta cuenta de ML / cuenta_id es de la tienda de la llamada?"""
    tid = _tn().tid
    c = str(cid or "").strip().lower()
    return (c == tid) if tid else (not c.startswith("t_"))


def _tn_pedido_ok(p) -> bool:
    return _tn_cuenta_ok((p or {}).get("_cuenta") or "cuenta_0")


def _tn_clave_ok(clave) -> bool:
    """¿Esta clave de lote (_estados_canal) es de la tienda de la llamada?"""
    k = str(clave or "")
    if ":" in k:
        return _tn_cuenta_ok(k.split(":", 1)[0])
    return not _tn().tid        # claves heredadas por canal: solo primaria


def _tn_usuario_ok(usuario) -> bool:
    u = _usuario_reg(usuario)
    tid = _tn().tid
    if not u:
        return not tid           # primaria acepta nombres sueltos (clientes viejos)
    return _tienda_de_cuenta(u.get("cuenta_id")) == tid


def _tn_clave(usuario, cuenta_id, canal):
    """Clave de lote construida en el servidor. Tienda nueva: ignora el cuenta_id
    que declare el cliente. Primaria: igual que siempre (_clave_colector)."""
    tn = _tn()
    usuario = (usuario or "").strip().lower()
    if tn.tid:
        usuario = usuario or tn.usuario
        if not usuario or not _tn_usuario_ok(usuario):
            _tn_denegar("Usuario de otra tienda")
        return f"{tn.tid}:{usuario}"
    if usuario and not _tn_usuario_ok(usuario):
        _tn_denegar("Usuario de otra tienda")
    if str(cuenta_id or "").strip().lower().startswith("t_"):
        _tn_denegar("Cuenta de otra tienda")
    return _clave_colector(usuario, cuenta_id, canal)


def _tn_cuentas() -> list:
    return [c for c in list(_cuentas) if _tn_cuenta_ok(c)]


def _pv_values() -> list:
    return [p for p in list(_pedidos_ml.values()) if _tn_pedido_ok(p)]


# ── Ventas que Logibot ya imprimió: registro por ENVÍO (v2) ─────────────────────────────────────────
# ML tarda en pasar la venta de 'ready_to_print' a 'printed', el refresco pisa la marca "impreso" de
# _pedidos_ml y el lote nuevo vacía su lista de impresas. Este registro (en disco, 7 días) es lo que evita
# que una etiqueta ya impresa vuelva a entrar en un lote y se imprima/arme otra vez.
# · La etiqueta es del ENVÍO: cada registro guarda el shipping_id y TODAS sus órdenes, y coincide por
#   cualquiera de ellas (aunque el refresco cambie la venta principal del pack).
# · Estados: 'confirmada' (la PC avisó que la imprimió: oculta y bloquea) y 'entregada' (el servidor
#   entregó el PDF pero no llegó la confirmación: solo avisa, para no perder ventas si la impresora falló).
# · Si a un envío registrado le aparece una orden nueva, el registro NO cuenta ([IMPRESAS] grupo cambió).
# · Lee también el formato viejo {order_id: ts} (4.1.39).
_IMPRESAS_PATH = os.path.join(DATA_DIR, "impresas_logibot.json")
_IMPRESAS_DIAS = 7
_impresas_logibot = {}        # rid -> registro (rid = shipping_id, o "o:<order_id>" si no se conoce el envío)
_impresas_idx_orden = {}      # order_id -> rid
_impresas_idx_ship = {}       # shipping_id -> rid
_impresas_lock = threading.Lock()
_impresas_avisos_grupo = set()


def _impresas_rid(oid, ship):
    return str(ship) if ship else "o:" + str(oid)


def _impresas_lista(orders):
    out = []
    for o in (orders or []):
        o = str(o or "").strip()
        if o and _oid_ok(o) and o not in out:
            out.append(o)
    return out[:50]


def _impresas_reindexar():
    _impresas_idx_orden.clear()
    _impresas_idx_ship.clear()
    for rid, r in sorted(_impresas_logibot.items(), key=lambda kv: float(kv[1].get("ts") or 0)):
        if r.get("ship"):
            _impresas_idx_ship[str(r["ship"])] = rid
        for o in (r.get("orders") or [r.get("oid")]):
            if o:
                _impresas_idx_orden[str(o)] = rid


def _impresas_podar(ahora):
    lim = _IMPRESAS_DIAS * 86400
    for rid in [k for k, r in _impresas_logibot.items() if ahora - float(r.get("ts") or 0) > lim]:
        _impresas_logibot.pop(rid, None)


def _impresas_normalizar(k, v):
    """(rid, registro) desde el archivo: v2 (dict) o v1 ({order_id: ts})."""
    if isinstance(v, (int, float)):
        oid = str(k)
        return "o:" + oid, {"oid": oid, "ship": "", "orders": [oid], "estado": "confirmada", "ts": float(v),
                            "fuente": "v1", "usuario": "", "lote_id": "", "ver": "", "cuenta": "",
                            "reimpresiones": []}
    if not isinstance(v, dict) or not v.get("oid"):
        return None, None
    r = dict(v)
    r["oid"] = str(r.get("oid"))
    r["ship"] = str(r.get("ship") or "")
    r["orders"] = _impresas_lista(r.get("orders")) or [r["oid"]]
    r["estado"] = r.get("estado") if r.get("estado") in ("confirmada", "entregada") else "confirmada"
    r["ts"] = float(r.get("ts") or 0)
    r["reimpresiones"] = list(r.get("reimpresiones") or [])
    return _impresas_rid(r["oid"], r["ship"]), r


_impresas_file_lock = threading.Lock()   # escritura del archivo, FUERA de _impresas_lock
_impresas_seq = [0, 0]                   # [última versión armada, última escrita]


def _impresas_snapshot():
    """Llamar con _impresas_lock tomado: (versión, JSON) para escribir después, fuera del lock."""
    _impresas_seq[0] += 1
    return _impresas_seq[0], json.dumps({"v": 2, "registros": _impresas_logibot}, ensure_ascii=False)


def _impresas_escribir(snap):
    """Escritura atómica del registro, fuera de _impresas_lock. Nunca pisa una versión más nueva."""
    if not snap:
        return
    seq, txt = snap
    with _impresas_file_lock:
        if seq <= _impresas_seq[1]:
            return
        try:
            tmp = _IMPRESAS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(txt)
            os.replace(tmp, _IMPRESAS_PATH)
            _impresas_seq[1] = seq
        except Exception as e:
            logger.error(f"[IMPRESAS] No se pudo guardar el registro: {e}")


def _impresas_cargar():
    try:
        with open(_IMPRESAS_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return
    if not isinstance(d, dict):
        return
    regs = d.get("registros") if d.get("v") == 2 and isinstance(d.get("registros"), dict) else d
    with _impresas_lock:
        _impresas_logibot.clear()
        for k, v in regs.items():
            try:
                rid, r = _impresas_normalizar(k, v)
            except Exception:
                rid = None
            if rid:
                _impresas_logibot[rid] = r
        _impresas_podar(time.time())
        _impresas_reindexar()


def _grupo_de(oid, ship=""):
    """Envío de una venta: {oid (principal), ship, orders, cuenta}. Busca en _pedidos_ml (como clave o dentro
    de _orders_agrupadas, o por shipping_id si se pasa) y si no en los lotes de _estados_canal
    (_order_id/_shipping_id/_orders). Sin datos: solo la venta. No llamar con _lock tomado."""
    oid = str(oid or "").strip()
    ship = str(ship or "").strip()

    def _de_pml(k, p):
        ords = _impresas_lista(p.get("_orders_agrupadas") or [p.get("order_id") or k])
        if oid and oid not in ords:
            ords.append(oid)
        return {"oid": str(p.get("order_id") or k), "ship": str(p.get("shipping_id") or ""),
                "orders": ords, "cuenta": p.get("_cuenta", "")}

    with _lock:
        p = _pedidos_ml.get(oid)
        if p is not None and _tn_pedido_ok(p):
            return _de_pml(oid, p)
        for k, p in list(_pedidos_ml.items()):
            if not _tn_pedido_ok(p):
                continue
            if oid in [str(x) for x in (p.get("_orders_agrupadas") or [])] or (
                    ship and str(p.get("shipping_id") or "") == ship):
                return _de_pml(k, p)
    g = _grupo_de_lote(oid, ship=ship)
    if g:
        return g
    return {"oid": oid, "ship": ship, "orders": [oid] if oid else [], "cuenta": ""}


def _grupo_de_lote(oid, clave=None, ship=""):
    """Envío de una venta según el LOTE (lo que realmente se armó): pedidos[n] con _order_id/_shipping_id/
    _orders. Busca primero en el lote `clave` (usuario/cuenta/canal de la llamada) y después en cualquier lote
    de la tienda. None si no está en ningún lote. No llamar con _lock tomado."""
    oid = str(oid or "").strip()
    ship = str(ship or "").strip()
    with _lock:
        claves = [c for c in list(_estados_canal) if _tn_clave_ok(c)]
        if clave and clave in claves:
            claves.remove(clave)
            claves.insert(0, clave)
        for c in claves:
            est = _estados_canal.get(c) or {}
            for lp in list((est.get("pedidos") or {}).values()):
                if not isinstance(lp, dict):
                    continue
                ords = _impresas_lista(lp.get("_orders"))
                if (str(lp.get("_order_id") or "") == oid or (oid and oid in ords)
                        or (ship and str(lp.get("_shipping_id") or "") == ship)):
                    principal = str(lp.get("_order_id") or oid)
                    ords = ords or [principal]
                    if oid and oid not in ords:
                        ords.append(oid)
                    return {"oid": principal, "ship": str(lp.get("_shipping_id") or ""), "orders": ords,
                            "cuenta": lp.get("_cuenta", "") or (c.split(":", 1)[0] if ":" in c else "")}
    return None


def _impresas_cambio_grupo(r, ship, cur):
    """('', '') si el envío actual es el mismo grupo que el registrado; si no ('envio' | 'ordenes', motivo).
    'envio': la venta está ahora en OTRO envío (otra etiqueta). 'ordenes': al envío se le sumaron órdenes que
    no estaban (también para un registro viejo sin envío conocido)."""
    if r.get("ship") and ship and ship != r["ship"]:
        return "envio", f"envío {r['ship']} → {ship}"
    nuevas = sorted(set(cur) - set(r.get("orders") or []))
    return ("ordenes", f"órdenes nuevas {nuevas}") if nuevas else ("", "")


def _impresa_info(oid="", ship="", orders=None, resolver=True, log=True, estricto=False):
    """Registro (copia, con 'rid') que coincide con la venta/envío por order_id, shipping_id o cualquiera
    de sus órdenes; None si no hay o venció.
    · Grupo cambió (se sumó una orden que no estaba): None para las LISTAS (no se oculta: hay que armarla);
      con estricto=True (/guardada y botón de fila) se devuelve igual, con 'grupo_cambio', para bloquear.
    · La venta pasó a otro envío: None siempre."""
    oid = str(oid or "").strip()
    ship = str(ship or "").strip()
    ords = _impresas_lista(orders)
    if resolver and (not ship or len(ords) < 1):
        g = _grupo_de(oid, ship)
        ship = ship or g["ship"]
        ords = ords or g["orders"]
    cur = set(ords) | ({oid} if oid else set())
    ahora = time.time()
    lim = _IMPRESAS_DIAS * 86400
    with _impresas_lock:
        rids = []
        if ship and ship in _impresas_idx_ship:
            rids.append(_impresas_idx_ship[ship])
        for o in [oid] + ords:
            rid = _impresas_idx_orden.get(o)
            if rid and rid not in rids:
                rids.append(rid)
        cands = [(rid, _impresas_logibot[rid]) for rid in rids
                 if rid in _impresas_logibot and ahora - float(_impresas_logibot[rid].get("ts") or 0) <= lim]
        if not cands:
            return None
        cands.sort(key=lambda x: (x[1].get("estado") == "confirmada", float(x[1].get("ts") or 0)), reverse=True)
        rid, r = cands[0]
        tipo, motivo = _impresas_cambio_grupo(r, ship, cur)
        if tipo == "envio" or (tipo and not estricto):
            clave_aviso = (rid, ship, tuple(sorted(cur)))
            if log and clave_aviso not in _impresas_avisos_grupo:
                if len(_impresas_avisos_grupo) > 2000:
                    _impresas_avisos_grupo.clear()
                _impresas_avisos_grupo.add(clave_aviso)
                logger.warning(f"[IMPRESAS] grupo cambió #{oid or r.get('oid')} envío {ship or r.get('ship')}: "
                               f"{motivo} (registrado {r.get('orders')}, {r.get('estado')}) — no se oculta")
            return None
        out = dict(r, rid=rid)
        out["orders"] = list(r.get("orders") or [])
        out["reimpresiones"] = list(r.get("reimpresiones") or [])
        out["nuevas"] = list(r.get("nuevas") or [])
        if tipo:
            out["grupo_cambio"] = motivo
            out["grupo_nuevas"] = sorted(cur - set(r.get("orders") or []))
        return out


def _ship_si_principal(oid):
    """shipping_id del envío del que `oid` es la venta PRINCIPAL (lote o _pedidos_ml), o ''."""
    oid = str(oid or "")
    g = _grupo_de_lote(oid)
    if g and g.get("oid") == oid and g.get("ship"):
        return g["ship"]
    with _lock:
        p = _pedidos_ml.get(oid)
        if p is not None and _tn_pedido_ok(p):
            return str(p.get("shipping_id") or "")
    return ""


def _impresas_registrar(order_id, ship="", orders=None, estado="confirmada", fuente="", usuario="",
                        lote_id="", ver="", cuenta="", clave_lote=None):
    """Registra la venta/envío como 'confirmada' o 'entregada'. Devuelve el registro (copia) o None.
    · Órdenes de una 'confirmada' sin `orders` (apps viejas): las del pedido del LOTE (lo que se armó; primero
      el lote `clave_lote`); si no está en ningún lote, SOLO la venta (+ su envío), nunca las _orders_agrupadas.
    · Una 'entregada' completa con _grupo_de.
    · Una 'confirmada' nunca se degrada ni se agranda con una 'entregada' (orden, estado, usuario, ts y
      reimpresiones quedan): las órdenes nuevas del envío se anotan aparte en 'nuevas'. Solo una nueva
      'confirmada' (la PC imprimió el grupo que creció) suma esas órdenes.
    · Registro viejo sin envío: se le completa el envío solo si su venta es la principal; nunca suma órdenes."""
    oid = str(order_id or "").strip()
    if not oid or not _oid_ok(oid):
        return None
    estado = estado if estado in ("confirmada", "entregada") else "confirmada"
    ship = str(ship or "").strip()
    if ship and not _oid_ok(ship):
        ship = ""
    ords = _impresas_lista(orders)
    if estado == "confirmada" and not ords:
        g = _grupo_de_lote(oid, clave_lote)
        if g:
            ords = g["orders"]
        else:
            g = _grupo_de(oid, ship)
            ords = [oid]
        ship = ship or g["ship"]
        cuenta = cuenta or g.get("cuenta", "")
    elif not ship or not ords:
        g = _grupo_de(oid, ship)
        ship = ship or g["ship"]
        ords = ords or g["orders"]
        cuenta = cuenta or g.get("cuenta", "")
    if oid not in ords:
        ords.insert(0, oid)
    usuario = str(usuario or "")[:60]
    lote_id = str(lote_id or "")[:80]
    ver = str(ver or "")[:30]

    def _viejo(o_list):
        for o in o_list:
            k = _impresas_idx_orden.get(o)
            if k in _impresas_logibot and not _impresas_logibot[k].get("ship"):
                return k
        return None

    ship_viejo = ""
    if ship:                          # registro viejo (sin envío) que coincide por la orden: ¿de qué envío es?
        with _impresas_lock:
            k = None if ship in _impresas_logibot else _viejo(ords)
            oid_viejo = _impresas_logibot[k].get("oid") if k else ""
        if oid_viejo:
            ship_viejo = _ship_si_principal(oid_viejo)
    ahora = time.time()
    with _impresas_lock:
        _impresas_podar(ahora)
        rid = _impresas_rid(oid, ship)
        prev_rid = rid if rid in _impresas_logibot else _viejo(ords)
        prev = _impresas_logibot.get(prev_rid) if prev_rid else None
        if prev is not None and not prev.get("ship") and ship and ship_viejo and ship_viejo != ship:
            prev = None                    # el registro viejo es de OTRO envío: no se toca
        if prev is not None and prev.get("ship") and _impresas_cambio_grupo(prev, ship, ords)[0] == "envio":
            prev = None
        if prev is None:
            r = {"oid": oid, "ship": ship, "orders": ords, "estado": estado, "ts": ahora, "fuente": fuente,
                 "usuario": usuario, "lote_id": lote_id, "ver": ver, "cuenta": cuenta, "reimpresiones": []}
            if estado == "entregada":
                r["entregas"] = 1
        else:
            r = dict(prev)
            r["orders"] = list(prev.get("orders") or [])
            r["reimpresiones"] = list(prev.get("reimpresiones") or [])
            r["nuevas"] = list(prev.get("nuevas") or [])
            r["cuenta"] = prev.get("cuenta") or cuenta
            if not prev.get("ship") and ship and ship_viejo == ship:
                r["ship"] = ship               # registro viejo: su venta es la principal de este envío
            nuevas = [o for o in ords if o not in r["orders"]]
            entrada = {"orders": nuevas, "ts": ahora, "estado": estado, "fuente": fuente, "usuario": usuario,
                       "lote_id": lote_id, "ver": ver}
            if prev.get("estado") == "confirmada":
                if estado == "entregada":
                    r["entregas"] = int(prev.get("entregas") or 0) + 1
                    if nuevas:
                        r["nuevas"] = (r["nuevas"] + [entrada])[-20:]
                else:
                    r["confirmaciones"] = int(prev.get("confirmaciones") or 1) + 1
                    r["usuario"] = prev.get("usuario") or usuario
                    r["ver"] = prev.get("ver") or ver
                    r["lote_id"] = prev.get("lote_id") or lote_id
                    if nuevas and float(prev.get("real_ts") or 0) > float(prev.get("aviso_ts") or 0):
                        # se le entregó la etiqueta real (supervisor) después del último aviso: ya armó todo
                        r["orders"] = _impresas_lista(r["orders"] + nuevas)
                        r["nuevas"] = (r["nuevas"] + [entrada])[-20:]
                    elif nuevas:               # p.ej. una PC vieja "confirma" la hoja de aviso: no suma
                        entrada["sin_etiqueta"] = True
                        r["nuevas"] = (r["nuevas"] + [entrada])[-20:]
                        logger.warning(f"[IMPRESAS] confirmación de #{oid} con órdenes nuevas {nuevas} sin etiqueta "
                                       f"real entregada después del aviso — no se suman (envío {r.get('ship') or '-'})")
            elif estado == "confirmada":       # entregada → confirmada: lo que se armó/confirmó
                r["orders"] = list(ords)
                r.update(estado="confirmada", ts=ahora, ts_entrega=prev.get("ts"), fuente=fuente,
                         usuario=usuario or prev.get("usuario", ""), lote_id=lote_id or prev.get("lote_id", ""),
                         ver=ver or prev.get("ver", ""))
            else:
                r["orders"] = _impresas_lista(r["orders"] + nuevas)
                r["entregas"] = int(prev.get("entregas") or 0) + 1
            if not r["nuevas"]:
                r.pop("nuevas", None)
        rid = _impresas_rid(r["oid"], r.get("ship"))
        if prev is not None and prev_rid and prev_rid != rid:
            _impresas_logibot.pop(prev_rid, None)
        _impresas_logibot[rid] = r
        _impresas_reindexar()
        snap = _impresas_snapshot()
        out = dict(r, rid=rid)
        out["orders"] = list(r["orders"])
        out["reimpresiones"] = list(r.get("reimpresiones") or [])
    _impresas_escribir(snap)
    return out


def _impresas_agregar_reimpresion(rid, entrada):
    with _impresas_lock:
        r = _impresas_logibot.get(rid)
        if r is None:
            return
        r["reimpresiones"] = (list(r.get("reimpresiones") or []) + [entrada])[-20:]
        snap = _impresas_snapshot()
    _impresas_escribir(snap)


def _impresas_marcar(rid, **campos):
    """Anota campos sueltos en un registro (aviso_ts / real_ts)."""
    with _impresas_lock:
        r = _impresas_logibot.get(rid)
        if r is None:
            return
        r.update(campos)
        snap = _impresas_snapshot()
    _impresas_escribir(snap)


def _impresa_ts(order_id):
    """Compatibilidad: epoch de la 'confirmada' de esa venta, o None."""
    r = _impresa_info(order_id, resolver=False, log=False)
    return r["ts"] if r and r.get("estado") == "confirmada" else None


def _hora_uy(ts, fmt="%H:%M"):
    try:
        return datetime.fromtimestamp(float(ts), timezone(timedelta(hours=-3))).strftime(fmt)
    except Exception:
        return ""


def _impresa_en_respuesta(p, base=None, oid=None):
    """Copia del pedido (o de `base`) para la RESPUESTA (nunca toca _pedidos_ml): una 'confirmada' sale
    impresa y con substatus 'printed' (las apps viejas la sacan de la lista y del lote); una 'entregada'
    solo se anota."""
    r = _impresa_info(oid or p.get("order_id"), p.get("shipping_id"), p.get("_orders_agrupadas"), resolver=False,
                      log=False, estricto=True)
    src = p if base is None else base
    if not r:
        if src.get("impreso") and _etiqueta_descargada_sin_imprimir(dict(p, impreso=True, **{
                k: src[k] for k in ("substatus", "estado_envio") if k in src})):
            return dict(src, impreso=False, substatus="ready_to_print", substatus_ml="printed",
                        etiqueta_descargada=True)
        return src
    q = dict(src)
    if r.get("estado") == "confirmada" and r.get("grupo_cambio"):
        # envío ya impreso al que se le sumó una orden: NO se oculta (hay que armarla), solo se informa
        q.update(impreso_estado="grupo_cambio", impreso_nuevas=list(r.get("grupo_nuevas") or []),
                 impreso_logibot=r.get("ts"), impreso_por=r.get("usuario", ""))
    elif r.get("estado") == "confirmada":
        q.update(impreso=True, substatus="printed", substatus_ml=src.get("substatus", ""),
                 impreso_logibot=r.get("ts"), impreso_por=r.get("usuario", ""), impreso_estado="confirmada")
    else:
        q.update(impreso_estado="entregada", impreso_logibot=r.get("ts"))
        if src.get("impreso") and _etiqueta_descargada_sin_imprimir(dict(p, impreso=True, **{
                k: src[k] for k in ("substatus", "estado_envio") if k in src})):
            q.update(impreso=False, substatus="ready_to_print", substatus_ml="printed", etiqueta_descargada=True)
    return q


_impresas_cargar()


def _pv_items() -> list:
    return [(k, p) for k, p in list(_pedidos_ml.items()) if _tn_pedido_ok(p)]


def _pv_dict() -> dict:
    return {k: p for k, p in list(_pedidos_ml.items()) if _tn_pedido_ok(p)}


def _tn_orden_ok(order_id) -> bool:
    """¿La orden es de la tienda de la llamada? Orden desconocida: solo primaria,
    salvo que su etiqueta guardada diga de quién es."""
    oid = str(order_id or "").strip()
    p = _pedidos_ml.get(oid)
    if p is None and len(oid) >= 8:
        suf = oid[-8:]
        for k, v in list(_pedidos_ml.items()):
            if k.endswith(suf):
                p = v
                break
    if p is not None:
        return _tn_pedido_ok(p)
    try:
        with open(os.path.join(ETIQUETAS_DIR, re.sub(r"[^0-9A-Za-z_-]", "", oid) + ".json"),
                  encoding="utf-8") as f:
            dueno = (json.load(f) or {}).get("_cuenta")
        if dueno:
            return _tn_cuenta_ok(dueno)
    except Exception:
        pass
    return not _tn().tid


def _tn_exigir_orden(order_id):
    if not _tn_orden_ok(order_id):
        _tn_denegar("Pedido de otra tienda")


def _tpath(path: str) -> str:
    """Archivo propio de la tienda de la llamada. Primaria (y segundo plano):
    la ruta de siempre. Tienda nueva: DATA_DIR/tiendas/<id>/<archivo>."""
    tid = _tn().tid
    if not tid:
        return path
    d = os.path.join(TIENDAS_DIR, tid)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, os.path.basename(path))


# Rutas que una tienda NUEVA puede usar (todas filtran/escopean por tienda).
_TENANT_READY = {
    "api_auth_login", "api_branding", "brand_logo", "api_ping", "movil", "manifest", "static",
    # lotes y escaneo
    "get_estado", "escanear", "reset_sku", "subir_estado", "limpiar", "api_lote_en_vivo",
    "fase2_pedidos_completos", "fase2_marcar_impresa",
    "api_sesion_guardar", "api_sesion_recuperar", "api_sesion_borrar",
    "api_lote_backup", "api_lote_backup_ultimo",
    # pedidos y etiquetas
    "api_pedidos", "api_refresh", "api_pedidos_estados", "api_verificar_ahora",
    "chequear_impreso", "marcar_impreso", "api_cuentas", "auth_status", "api_cortes",
    "api_etiqueta", "api_etiqueta_guardada", "api_etiqueta_reimpresion", "api_etiqueta_descargar", "api_etiquetas_zip",
    "api_imagen_sku",
    # configuración, alertas, métricas, aprobaciones
    "api_config_app_get", "api_config_app_post", "api_config_app_excel", "api_config_app_excel_get",
    "api_alertas_sin_stock", "api_alertas_get", "api_alertas_marcar_leidas", "api_alertas_limpiar",
    "api_metricas_subir", "api_metricas_lista",
    "api_auth_solicitar", "api_auth_estado", "api_auth_aprobar", "api_auth_pendientes", "api_auth_rechazar",
    # usuarios de su propia tienda y paneles web (por sesión)
    "api_usuarios_lista", "api_usuarios_crear", "api_usuarios_editar",
    "api_usuarios_cambiar_clave", "api_usuarios_eliminar",
    "admin_redirect", "admin_logout", "admin_usuarios_panel", "panel_estadisticas", "panel_config",
    "panel_etiquetas",
    # facturas (registro y ventas por tienda)
    "api_facturas_subir", "api_facturas_lista", "api_facturas_responder",
    "api_facturas_quitar", "api_facturas_modo", "api_facturas_subir_simuladas", "panel_facturacion", "panel_css",
    "facturacion_conectar_ml",
}

# Lo único que puede usar una tienda con plan "solo facturación" (además de la marca y el login).
_PLAN_FACTURACION_OK = {
    "api_branding", "brand_logo", "api_ping", "static", "manifest", "panel_css", "auth_status", "api_cuentas",
    "admin_redirect", "admin_logout", "admin_usuarios_panel",
    "api_usuarios_lista", "api_usuarios_crear", "api_usuarios_editar", "api_usuarios_cambiar_clave",
    "api_usuarios_eliminar",
    "panel_facturacion", "facturacion_conectar_ml",
    "api_facturas_subir", "api_facturas_lista", "api_facturas_responder", "api_facturas_quitar",
    "api_facturas_modo", "api_facturas_subir_simuladas",
}


def _emitir_token(tid: str, usuario: str, rol: str) -> str:
    from itsdangerous import URLSafeTimedSerializer
    s = URLSafeTimedSerializer(app.secret_key, salt="logibot-tk1")
    return _TK_PREFIX + s.dumps({"t": tid or "", "u": usuario, "r": rol})


def _leer_token(tok: str):
    """(datos, error). error: 'vencido' | 'invalido' | None."""
    from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
    s = URLSafeTimedSerializer(app.secret_key, salt="logibot-tk1")
    try:
        return s.loads(tok[len(_TK_PREFIX):], max_age=_TK_MAX_AGE), None
    except SignatureExpired:
        return None, "vencido"
    except BadSignature:
        return None, "invalido"
    except Exception:
        return None, "invalido"


def _clave_para_panel(tn=None) -> str:
    """Credencial que el panel web incrusta en su JS: un token firmado del usuario logueado (también
    en la tienda primaria). Antes la primaria incrustaba la clave del servidor: cualquier supervisor
    la veía en el código de la página. Sin usuario no se incrusta nada."""
    tn = tn or _tn()
    if tn and tn.usuario and _usuario_reg(tn.usuario):
        return _emitir_token(tn.tid, tn.usuario, tn.rol)
    return ""


def _tn_de_sesion():
    """Tienda del usuario logueado en el panel web (cookie de sesión firmada)."""
    nombre = session.get("admin_panel_usuario")
    if not nombre:
        return None
    cuenta = session.get("admin_panel_cuenta_id", "todas")
    return _Tn(_tienda_de_cuenta(cuenta), "sesion",
               session.get("admin_panel_login", "") or nombre, session.get("admin_panel_rol", ""))


@app.before_request
def _resolver_tienda():
    g.tn = _TN_PRIMARIA
    if _tn_modo() == "off":
        return None
    k = (request.headers.get("X-API-Key") or request.args.get("key")
         or request.args.get("api_key") or "").strip()
    if k.startswith(_TK_PREFIX):
        d, err = _leer_token(k)
        if err:
            return jsonify({"ok": False, "msg": "Sesión vencida: volvé a iniciar sesión.",
                            "relogin": True}), 401
        tid = str(d.get("t") or "")
        u = _usuario_reg(d.get("u"))
        if not u or _tienda_de_cuenta(u.get("cuenta_id")) != tid:
            return jsonify({"ok": False, "msg": "Sesión inválida: volvé a iniciar sesión.",
                            "relogin": True}), 401
        if tid:
            t = _tiendas.get(tid)
            if not t or t.get("estado") == "suspendida":
                return jsonify({"ok": False, "msg": "Tienda suspendida o inexistente."}), 403
        g.tn = _Tn(tid, "token", str(d.get("u") or ""), str(u.get("rol") or ""))
    else:
        s = _tn_de_sesion()
        if s is not None and request.path.startswith(("/admin", "/estadisticas", "/config", "/etiquetas", "/facturacion")):
            if s.tid and (s.tid not in _tiendas or _tiendas[s.tid].get("estado") == "suspendida"):
                session.clear()             # una tienda suspendida o eliminada no sigue usando el panel
                return render_template_string(_PANEL_LOGIN_HTML, error=(
                    "La tienda está suspendida. Contactá al administrador." if s.tid in _tiendas
                    else "Esa tienda ya no existe. Contactá al administrador."))
            g.tn = s
    tn = g.tn
    ep = request.endpoint or ""
    if tn.tid and ep not in _TENANT_READY:
        try:
            _tn_denegar("Esta función no está disponible para tu tienda")
        except _TnDenegado as e:
            return jsonify({"ok": False, "msg": e.msg}), e.codigo
    if tn.tid and _plan_de(tn.tid) == "facturacion" and ep not in _PLAN_FACTURACION_OK:
        if tn.via == "sesion" and request.method == "GET" and not request.path.startswith("/api/"):
            return redirect("/facturacion")
        return jsonify({"ok": False, "msg": "Tu plan es solo Facturación."}), 403
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# ACTUALIZACION AUTOMATICA DE LA APP DE ESCRITORIO (sin zip a mano ni GitHub)
# Las versiones viven en el volumen: /data/app_releases/Logibot_vX.Y.Z.zip + releases.json.
# La app solo instala un zip cuya FIRMA (Ed25519, clave privada fuera del servidor) verifica.
# ═══════════════════════════════════════════════════════════════════════════════
APP_RELEASES_DIR = os.path.join(DATA_DIR, "app_releases")
_APP_ZIP_RE = re.compile(r"^Logibot_v(\d+\.\d+\.\d+)\.zip$")
_APP_VER_RE = re.compile(r"^\d+\.\d+\.\d+$")
# Clave PUBLICA con la que se firman las versiones (la privada nunca está en el servidor). El servidor solo
# acepta publicar un zip firmado: aunque alguien tenga la clave de la API, no puede subir una versión.
APP_FIRMA_PUB = os.environ.get("APP_FIRMA_PUB", "p7hWFRzQ4isq9e6zRErXeLvqO7cE5wIWDRMzbZEwemk=")


def _app_firma_ok(version, sha256, firma_b64):
    try:
        import base64 as _b64
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except Exception:
        return None                      # sin la librería no se puede verificar → no se publica
    try:
        Ed25519PublicKey.from_public_bytes(_b64.b64decode(APP_FIRMA_PUB)).verify(
            _b64.b64decode(firma_b64), f"Logibot|{version}|{sha256}".encode("utf-8"))
        return True
    except Exception:
        return False


def _app_ver_tuple(v):
    return tuple(int(x) for x in str(v).split("."))


def _app_releases_leer():
    try:
        with open(os.path.join(APP_RELEASES_DIR, "releases.json"), encoding="utf-8") as f:
            d = json.load(f)
        return [r for r in d if isinstance(r, dict) and _APP_VER_RE.match(str(r.get("version", "")))]
    except Exception:
        return []


@app.route("/api/app/version")
def api_app_version():
    """Ultima version publicada de la app de escritorio (publico: lo consulta el actualizador)."""
    rels = _app_releases_leer()
    if not rels:
        return jsonify({"ok": False, "msg": "No hay versiones publicadas"}), 404
    r = max(rels, key=lambda x: _app_ver_tuple(x["version"]))
    url = f"/api/app/descarga/{r['archivo']}"
    return jsonify({"ok": True, "version": r["version"], "notas": r.get("notas", ""), "url": url,
                    "sha256": r.get("sha256", ""), "tamano": r.get("tamano", 0), "firma": r.get("firma", ""),
                    "fecha": r.get("fecha", "")})


@app.route("/api/app/descarga/<archivo>")
def api_app_descarga(archivo):
    from flask import send_from_directory
    if not _APP_ZIP_RE.match(archivo or "") or not os.path.isfile(os.path.join(APP_RELEASES_DIR, archivo)):
        return jsonify({"ok": False, "msg": "No existe"}), 404
    return send_from_directory(APP_RELEASES_DIR, archivo, mimetype="application/zip",
                               as_attachment=True, max_age=0)


@app.route("/api/admin/app/publicar", methods=["POST"])
def api_app_publicar():
    """Publica una version nueva (zip + version + notas + firma). Requiere la clave de publicacion
    (APP_PUBLICAR_KEY si esta definida; si no, la clave maestra). Conserva las 3 ultimas."""
    import hashlib as _hl_pub, zipfile as _zf_pub, datetime as _dt_pub
    k = (request.headers.get("X-API-Key") or "").strip()
    clave_pub = (os.environ.get("APP_PUBLICAR_KEY") or API_KEY or "").strip()
    if not clave_pub or k != clave_pub:
        return jsonify({"ok": False, "msg": "Requiere la clave de publicacion"}), 401
    f = request.files.get("zip")
    version = (request.form.get("version") or "").strip()
    notas = (request.form.get("notas") or "").strip()[:2000]
    firma = (request.form.get("firma") or "").strip()
    if not f or not _APP_VER_RE.match(version) or not firma:
        return jsonify({"ok": False, "msg": "Faltan zip, version (X.Y.Z) o firma"}), 400
    rels = _app_releases_leer()
    if rels and _app_ver_tuple(version) <= max(_app_ver_tuple(r["version"]) for r in rels):
        return jsonify({"ok": False, "msg": "La version debe ser mayor a la ultima publicada"}), 400
    os.makedirs(APP_RELEASES_DIR, exist_ok=True)
    archivo = f"Logibot_v{version}.zip"
    tmp = os.path.join(APP_RELEASES_DIR, archivo + ".tmp")
    h, tam = _hl_pub.sha256(), 0
    with open(tmp, "wb") as out:
        while True:
            chunk = f.stream.read(1 << 20)
            if not chunk:
                break
            h.update(chunk); tam += len(chunk); out.write(chunk)
            if tam > 300 * 1024 * 1024:
                out.close(); os.remove(tmp)
                return jsonify({"ok": False, "msg": "Archivo demasiado grande"}), 400
    _ok_firma = _app_firma_ok(version, h.hexdigest(), firma)
    if _ok_firma is not True:
        os.remove(tmp)
        if _ok_firma is None:
            return jsonify({"ok": False, "msg": "El servidor no puede verificar firmas (falta la libreria)"}), 503
        logger.warning(f"[APP] Publicación de {version} RECHAZADA: firma inválida (IP {request.remote_addr})")
        return jsonify({"ok": False, "msg": "Firma invalida"}), 403
    try:
        with _zf_pub.ZipFile(tmp) as z:
            if "Logibot.exe" not in z.namelist() or z.testzip() is not None:
                raise ValueError("el zip no trae Logibot.exe o esta danado")
    except Exception as e:
        os.remove(tmp)
        return jsonify({"ok": False, "msg": f"Zip invalido: {e}"}), 400
    os.replace(tmp, os.path.join(APP_RELEASES_DIR, archivo))
    rel = {"version": version, "archivo": archivo, "sha256": h.hexdigest(), "tamano": tam, "notas": notas,
           "firma": firma, "fecha": _dt_pub.datetime.now().isoformat(timespec="seconds")}
    rels = sorted(rels + [rel], key=lambda x: _app_ver_tuple(x["version"]))
    for viejo in rels[:-3]:
        try:
            os.remove(os.path.join(APP_RELEASES_DIR, viejo["archivo"]))
        except OSError:
            pass
    rels = rels[-3:]
    _escribir_atomico(os.path.join(APP_RELEASES_DIR, "releases.json"), json.dumps(rels, ensure_ascii=False, indent=1))
    logger.info(f"[APP] Version {version} publicada ({tam/1048576:.1f} MiB, sha256 {h.hexdigest()[:12]}...)")
    return jsonify({"ok": True, **rel})


@app.route("/api/admin/etiquetas-auditoria")
def api_etiquetas_auditoria():
    """Revisa los PDFs guardados y lista los que no tienen contenido. Solo lectura;
    requiere la clave maestra real."""
    k = (request.headers.get("X-API-Key") or "").strip()
    if not API_KEY or k != API_KEY:
        return jsonify({"ok": False, "msg": "Requiere la clave maestra"}), 401
    vacias, ilegibles, total = [], [], 0
    try:
        nombres = sorted(f for f in os.listdir(ETIQUETAS_DIR) if f.endswith(".pdf"))
    except OSError:
        nombres = []
    for f in nombres:
        total += 1
        try:
            with open(os.path.join(ETIQUETAS_DIR, f), "rb") as fh:
                c = _pdf_contenido(fh.read())
        except OSError:
            c = None
        if c is None:
            ilegibles.append(f[:-4])
        elif not (c[0] >= 30 or c[1] >= 1):
            vacias.append(f[:-4])
    return jsonify({"ok": True, "total": total, "vacias": vacias, "ilegibles": ilegibles})


@app.route("/api/admin/compat-stats")
def api_compat_stats():
    """Uso de credenciales por ruta. Solo con la clave maestra real (no las heredadas)."""
    k = (request.headers.get("X-API-Key") or "").strip()
    if not API_KEY or k != API_KEY:
        return jsonify({"ok": False, "msg": "Requiere la clave maestra"}), 401
    with _compat_lock:
        datos = {c: dict(e) for c, e in _compat_stats.items()}
    por_tipo = {}
    for c, e in datos.items():
        por_tipo[c.split("|")[0]] = por_tipo.get(c.split("|")[0], 0) + e["n"]
    return jsonify({"ok": True, "por_tipo": por_tipo, "detalle": datos})

@app.route("/api/cuentas/<cuenta_id>/logout", methods=["POST"])
@requiere_api_key
def api_cuenta_logout(cuenta_id):
    if not _tn_cuenta_ok(cuenta_id):
        _tn_denegar("Cuenta de otra tienda")
    with _lock:
        if cuenta_id in _cuentas:
            del _cuentas[cuenta_id]
            for oid in [o for o, p in _pv_items() if p.get("_cuenta") == cuenta_id]:
                _pedidos_ml.pop(oid, None)
    _guardar_tokens()
    return jsonify({"ok": True, "msg": f"Cuenta {cuenta_id} desvinculada"})

# ═══════════════════════════════════════════════════════════════════════════════
# API PEDIDOS ML
# ═══════════════════════════════════════════════════════════════════════════════

def _entrega_comprador_aparte(p, hoy, limite_viejo):
    """La app (≤4.1.42) esconde una venta en "otros días" si la menor de limite_despacho / handling_limit /
    delivery_time es futura. delivery_time es cuándo la RECIBE el comprador, no cuándo se despacha: en una
    Colecta lista para imprimir comprada hace más de 3 días (ventas "Para Navidad" que ML manda a la colecta
    de hoy) viaja aparte como delivery_time_ml. Solo en la copia de la respuesta; un handling_limit futuro
    (despacho de otro día) se respeta."""
    dt = (p.get("delivery_time") or "").strip()
    if (not dt or p.get("handling_limit") or p.get("limite_despacho")
            or (p.get("logistica") or "") != "cross_docking"
            or (p.get("substatus") or "") != "ready_to_print"
            or (p.get("fecha") or "9999") >= limite_viejo):
        return p
    try:
        f = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        f = f.astimezone(timezone(timedelta(hours=-3))).date() if f.tzinfo else f.date()
    except Exception:
        try:
            f = datetime.strptime(dt[:10], "%Y-%m-%d").date()
        except Exception:
            return p
    if f <= hoy:
        return p
    q = dict(p)
    q["delivery_time_ml"] = dt
    q["delivery_time"]    = ""
    return q


@app.route("/api/pedidos")
def api_pedidos():
    if not _tn_cuentas():
        return jsonify({"ok": False, "msg": "login", "pedidos": []}), 200
    with _lock:
        pedidos = _pv_values()
    # Envío al que todavía le faltan órdenes (ML tarda en mostrarlas): no se ofrece por unos minutos
    _ahora = time.time()
    pedidos = [p for p in pedidos if not _ocultar_por_incompleto(p, _ahora)]
    # Ventas ya impresas por Logibot (registro por envío): SOLO en la copia de la respuesta
    pedidos = [_impresa_en_respuesta(p) for p in pedidos]
    _hoy_uy = datetime.now(timezone(timedelta(hours=-3))).date()
    _lim_v  = (_hoy_uy - timedelta(days=3)).isoformat()
    pedidos = [_entrega_comprador_aparte(p, _hoy_uy, _lim_v) for p in pedidos]
    for i, p in enumerate(pedidos):
        log = p.get("logistica","")
        if log and (not p.get("tipo") or p.get("tipo") == "desconocido"):
            p = dict(p)                 # copia: no tocar _pedidos_ml
            p["tipo"] = _calcular_tipo(log, p.get("tags",[]), p.get("shipping_id",""))
            pedidos[i] = p
    # NO lanzar refresh por cada llamada a /api/pedidos —
    # el sync periódico (_sync_pedidos_ml_periodico) ya lo maneja cada 120s.
    # Lanzarlo aquí multiplicaba la carga en Waitress con cada poll del cliente.
    return jsonify({
        "ok": True, "pedidos": pedidos, "total": len(pedidos),
        "sync_pausado": _sync_pausado(),
        "sync_estados": {k: v for k, v in _sync_estado_canal.items() if _tn_clave_ok(k)},
        "ts": _ultimo_refresh_pedidos.strftime("%d/%m %H:%M:%S") if _ultimo_refresh_pedidos else "-",
    })


_cortes_cache = {"ts": 0.0, "data": None}
_cortes_cache_t = {}    # tiendas nuevas: su propio cache
_DIAS_ML = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]

def _merge_dia_colecta(actual, info):
    """Fusiona el detalle de un día (una logística) en el acumulado 'actual'.
    Toma la ÚLTIMA colecta del día (to/cutoff/from más tardíos). Si ya había
    otra logística ese día, se queda con la ventana más tardía."""
    dets = info.get("detail") or []
    if not info.get("work", True) or not dets:
        return actual if (actual and actual.get("work")) else {"work": False}
    def _mx(campo):
        vs = [str(d.get(campo, "")).strip() for d in dets if d.get(campo)]
        return max(vs) if vs else ""
    def _mn(campo):
        vs = [str(d.get(campo, "")).strip() for d in dets if d.get(campo)]
        return min(vs) if vs else ""
    to_, cutoff, from_ = _mx("to"), _mx("cutoff"), _mn("from")
    carrier = ""
    try:
        ult = max(dets, key=lambda d: (str(d.get("to","")), str(d.get("cutoff",""))))
        carrier = (ult.get("carrier") or {}).get("name", "") or ""
    except Exception:
        pass
    nuevo = {"work": True, "cutoff": cutoff, "to": to_, "from": from_,
             "carrier": carrier, "colectas": len(dets)}
    if not actual or not actual.get("work"):
        return nuevo
    return nuevo if (to_ or cutoff) > (actual.get("to") or actual.get("cutoff") or "") else actual


def _calcular_cortes(solo=None):
    """Consulta a ML la agenda real de corte por canal (doc oficial):
      · Colecta: /users/{uid}/shipping/schedule/{cross_docking,xd_drop_off}
                 → por día: work + detail[].{from,to,cutoff,carrier}
      · Flex:    /flex/.../coverage/zones/v1 → zones[].cutoff.{week,saturday,sunday}
    Devuelve {"ok":bool,
              "colecta":{"monday":{"work":true,"cutoff":"12:00","to":"16:00",
                                   "from":"13:00","carrier":"iCarrier","colectas":1},
                         "saturday":{"work":false}, ...},
              "flex":{"week":18,"saturday":14,"sunday":14}}.
    Se cachea 12 h. Ante cualquier fallo el canal queda {} y el escritorio
    usa sus defaults.
    """
    out = {"colecta": {}, "flex": {}}
    for cuenta_id, tok in list(_cuentas.items()):
        if (cuenta_id not in solo) if solo is not None else cuenta_id.startswith("t_"):
            continue
        uid = tok.get("user_id")
        if not uid or not tok.get("access_token"):
            continue
        # ── Colecta: cross_docking + xd_drop_off (Places) ────────────────
        if not out["colecta"]:
            col = {}
            for logt in ("cross_docking", "xd_drop_off"):
                try:
                    r = _ml_get_cuenta(
                        f"/users/{uid}/shipping/schedule/{logt}", cuenta_id)
                    if r.status_code != 200:
                        continue
                    sched = (r.json() or {}).get("schedule", {}) or {}
                    for dia, info in sched.items():
                        col[dia] = _merge_dia_colecta(col.get(dia), info or {})
                except Exception as e:
                    logger.debug(f"[CORTES] colecta/{logt} {cuenta_id}: {e}")
            out["colecta"] = col
        # ── Flex ─────────────────────────────────────────────────────────
        if not out["flex"]:
            try:
                rs = _ml_get_cuenta(
                    f"/flex/sites/{ML_SITE_ID}/users/{uid}/subscriptions/v1", cuenta_id)
                sid = ""
                if rs.status_code == 200:
                    for sub in (rs.json() or []):
                        if str(sub.get("mode","")).upper() == "FLEX" and sub.get("service_id"):
                            sid = str(sub["service_id"]); break
                if sid:
                    rz = _ml_get_cuenta(
                        f"/flex/sites/{ML_SITE_ID}/users/{uid}/services/{sid}"
                        f"/configurations/coverage/zones/v1", cuenta_id,
                        params={"show_availables": "false"})
                    if rz.status_code == 200:
                        zj = rz.json() or {}
                        zonas = zj.get("zones") or []
                        cut = next((z.get("cutoff") for z in zonas if z.get("cutoff")), None)
                        if not cut:
                            g = ((zj.get("availables") or {}).get("cutoffs") or {}).get("global") or {}
                            if g.get("min"):
                                cut = {"week": g["min"], "saturday": g["min"], "sunday": g["min"]}
                        if cut:
                            out["flex"] = {k: cut.get(k) for k in ("week","saturday","sunday")
                                           if cut.get(k) is not None}
            except Exception as e:
                logger.debug(f"[CORTES] flex {cuenta_id}: {e}")
        if out["colecta"] and out["flex"]:
            break
    out["ok"] = bool(out["colecta"] or out["flex"])
    return out


@app.route("/api/cortes")
@requiere_api_key
def api_cortes():
    """Horarios de corte de ML por canal, para que el escritorio decida
    'pedido de hoy vs de mañana'. Cache 12 h; ?force=1 lo recalcula."""
    import time as _t_c
    ahora = _t_c.time()
    _tid  = _tn().tid
    _cc   = _cortes_cache if not _tid else _cortes_cache_t.setdefault(_tid, {"ts": 0.0, "data": None})
    if (request.args.get("force") != "1"
            and _cc["data"] is not None
            and ahora - _cc["ts"] < 43200):
        return jsonify({**_cc["data"], "cache": True})
    if not _tn_cuentas():
        return jsonify({"ok": False, "msg": "login", "colecta": {}, "flex": {}}), 200
    data = _calcular_cortes({_tid} if _tid else None)
    if data.get("ok"):
        _cc["data"] = data
        _cc["ts"]   = ahora
    return jsonify({**data, "cache": False})


@app.route("/api/pedidos/refresh", methods=["POST"])
def api_refresh():
    if not _tn_cuentas():
        return jsonify({"ok": False, "msg": "No hay cuentas ML conectadas"}), 400
    body    = request.get_json(silent=True) or {}
    f_desde = body.get("fecha_desde")
    f_hasta = body.get("fecha_hasta")
    for cid in _tn_cuentas():
        threading.Thread(target=_refresh_pedidos_worker_cuenta,
                         args=(cid, f_desde, f_hasta), daemon=True).start()
    return jsonify({"ok": True, "msg": f"Actualizando ({f_desde or 'ultimos 7 dias'} a {f_hasta or 'hoy'})"})


@app.route("/api/diag-colecta")
def api_diag_colecta():
    with _lock:
        pedidos = _pv_values()
    LOGS_COLECTA = ("cross_docking","xd_drop_off","xd_same_day","drop_off")
    SUBS_IMPRESOS = {"printed","ready_for_pickup","in_packing_list","in_hub","shipped","delivered","ready_to_ship_wt_route"}
    colecta_pendientes = []; colecta_impresos = []; sin_logistica = []
    for p in pedidos:
        log      = (p.get("logistica","") or "").lower()
        substatus = (p.get("substatus","") or "").lower()
        status   = (p.get("estado_envio","") or "").lower()
        impreso  = p.get("impreso", False)
        info = {"order_id": str(p.get("order_id","")), "logistica": log or "(vacio)",
                "estado": status, "substatus": substatus, "impreso_flag": impreso,
                "shipping_id": p.get("shipping_id","")}
        if not log:
            sin_logistica.append(info); continue
        if log not in LOGS_COLECTA:
            continue
        if impreso or substatus in SUBS_IMPRESOS or status in ("shipped","delivered","not_delivered","cancelled"):
            colecta_impresos.append(info)
        else:
            colecta_pendientes.append(info)
    return jsonify({"total_pedidos": len(pedidos), "sin_logistica": len(sin_logistica),
                    "colecta_pendientes": len(colecta_pendientes), "colecta_impresos": len(colecta_impresos),
                    "detalle_pendientes": colecta_pendientes, "detalle_impresos": colecta_impresos[:20],
                    "detalle_sin_logistica": sin_logistica[:20]})


@app.route("/api/diag-pendientes-ml")
@requiere_api_key
def api_diag_pendientes_ml():
    """Diagnóstico de SOLO LECTURA (17/12, ventas "Para Navidad"): qué estado de envío tienen en ML las ventas
    pagas recientes. Solo /orders/search, /orders/{id} y /shipments/{id}; NUNCA /shipment_labels (bajar la
    etiqueta la marca impresa en ML). No devuelve nombres ni direcciones."""
    from concurrent.futures import ThreadPoolExecutor
    from collections import Counter
    cuenta_id = (request.args.get("cuenta") or "cuenta_2").strip()
    if cuenta_id not in _cuentas:
        return jsonify({"ok": False, "msg": "cuenta desconocida"}), 404
    try:
        dias = max(1, min(int(request.args.get("dias", 3)), 60))
        maxo = max(0, min(int(request.args.get("max", 300)), 1000))
    except Exception:
        return jsonify({"ok": False, "msg": "parámetros inválidos"}), 400
    try:
        _token_valido_cuenta(cuenta_id)
    except Exception:
        pass
    uid = _cuentas[cuenta_id].get("user_id")
    base = {"seller": uid,
            "order.date_created.from": (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%dT00:00:00.000-00:00"),
            "order.date_created.to": (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT23:59:59.000-00:00")}

    def _buscar(extra, offset=0, limit=1):
        q = dict(base); q.update(extra); q.update(offset=offset, limit=limit, sort="date_desc")
        return _ml_get_cuenta("/orders/search", cuenta_id, params=q)

    def _total(extra):
        try:
            r = _buscar(extra)
            return (r.json().get("paging") or {}).get("total") if r.status_code == 200 else f"HTTP {r.status_code}"
        except Exception as e:
            return f"error {e}"

    tot = {"todas": _total({}), "pagas": _total({"order.status": "paid"})}
    for st in ("confirmed", "payment_required", "payment_in_process", "partially_paid", "cancelled"):
        tot["orden_" + st] = _total({"order.status": st})
    for sub in ("ready_to_print", "buffered", "printed", "ready_for_pickup", "in_packing_list", "in_hub",
                "picked_up", "ready_to_pack", "waiting_for_withdrawal"):
        tot["pagas_sub_" + sub] = _total({"order.status": "paid", "shipping.substatus": sub})
    for st in ("pending", "handling", "ready_to_ship", "shipped"):
        tot["pagas_envio_" + st] = _total({"order.status": "paid", "shipping.status": st})

    _LT = ("buffering", "estimated_handling_limit", "estimated_delivery_time", "estimated_schedule_limit",
           "estimated_delivery_limit", "shipping_method")

    def _ship_seguro(sd):
        lt = sd.get("lead_time") or {}
        return {"id": sd.get("id"), "status": sd.get("status"), "substatus": sd.get("substatus"),
                "logistic": (sd.get("logistic") or {}).get("type") or sd.get("logistic_type"),
                "mode": (sd.get("logistic") or {}).get("mode") or sd.get("mode"),
                "tags": sd.get("tags"), "date_created": sd.get("date_created"),
                "last_updated": sd.get("last_updated"),
                "lead_time": {k: lt.get(k) for k in _LT if k in lt},
                "substatus_history": (sd.get("substatus_history") or [])[-4:]}

    def _ship(sid):
        try:
            r = _ml_get_cuenta(f"/shipments/{sid}", cuenta_id)
            return _ship_seguro(r.json()) if r.status_code == 200 else {"id": sid, "error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"id": sid, "error": str(e)[:120]}

    ordenes = []
    off = 0
    while len(ordenes) < maxo and off < 10000:
        try:
            r = _buscar({"order.status": "paid"}, offset=off, limit=50)
        except Exception:
            break
        if r.status_code != 200:
            break
        res = r.json().get("results", [])
        if not res:
            break
        ordenes.extend(res)
        off += 50
    ordenes = ordenes[:maxo]
    por_ship = {}
    for o in ordenes:
        sid = str((o.get("shipping") or {}).get("id") or "")
        if sid:
            por_ship.setdefault(sid, []).append(o)
    with ThreadPoolExecutor(max_workers=6) as ex:
        envios = dict(zip(por_ship, ex.map(_ship, list(por_ship))))
    conteo, tags_envio, tags_orden, ejemplos = Counter(), Counter(), Counter(), {}
    for sid, sd in envios.items():
        clave = f"{sd.get('status')}/{sd.get('substatus')}/{sd.get('logistic')}"
        conteo[clave] += 1
        for t in sd.get("tags") or []:
            tags_envio[f"{clave} · {t}"] += 1
        o = por_ship[sid][0]
        for t in o.get("tags") or []:
            tags_orden[f"{clave} · {t}"] += 1
        if len(ejemplos.setdefault(clave, [])) < 4:
            ejemplos[clave].append({"order_id": str(o.get("id")), "pack_id": o.get("pack_id"),
                                    "date_created": o.get("date_created"), "order_tags": o.get("tags"),
                                    "context": o.get("context"), "envio": sd})
    pedidas = {}
    for sid in [x.strip() for x in (request.args.get("ship") or "").split(",") if x.strip().isdigit()][:20]:
        pedidas["envio_" + sid] = _ship(sid)
    for oid in [x.strip() for x in (request.args.get("orden") or "").split(",") if x.strip().isdigit()][:20]:
        try:
            r = _ml_get_cuenta(f"/orders/{oid}", cuenta_id)
            o = r.json() if r.status_code == 200 else {}
            pedidas["orden_" + oid] = ({"status": o.get("status"), "tags": o.get("tags"), "pack_id": o.get("pack_id"),
                                        "date_created": o.get("date_created"), "context": o.get("context"),
                                        "shipping": (o.get("shipping") or {}).get("id")}
                                       if o else {"error": f"HTTP {r.status_code}"})
        except Exception as e:
            pedidas["orden_" + oid] = {"error": str(e)[:120]}
    return jsonify({"ok": True, "cuenta": cuenta_id, "dias": dias, "totales_busqueda": tot,
                    "muestra_ordenes": len(ordenes), "muestra_envios": len(envios),
                    "por_estado_envio": dict(conteo.most_common()),
                    "tags_envio": dict(tags_envio.most_common(40)), "tags_orden": dict(tags_orden.most_common(40)),
                    "ejemplos": ejemplos, "pedidas": pedidas})


@app.route("/api/diag-sku/<sku>")
def api_diag_sku(sku):
    sku = sku.strip().upper()
    result = {"sku_consultado": sku, "en_lote": {}, "en_pedidos_ml": [], "pedidos_sin_sku": []}
    for canal, est in _estados_canal.items():
        encontrado = None
        for g in est.get("grupos",[]):
            for it in g.get("items",[]):
                if str(it.get("sku","")).upper() == sku:
                    encontrado = {"pasillo": it.get("pasillo",""), "vertical": it.get("vertical",""),
                                  "nombre": it.get("nombre",""), "req": it.get("req",0)}; break
            if encontrado: break
        result["en_lote"][canal] = encontrado or "no encontrado"
    with _lock:
        pedidos_snap = _pv_values()
    for ped in pedidos_snap[:300]:
        for it in ped.get("items",[]):
            if str(it.get("sku","")).upper() == sku:
                result["en_pedidos_ml"].append({"order_id": str(ped.get("order_id","")),
                    "sku_en_ml": it.get("sku","(VACIO)"), "titulo": it.get("titulo","")[:60],
                    "cantidad": it.get("cantidad",1)})
            if not it.get("sku","") and it.get("item_id",""):
                result["pedidos_sin_sku"].append({"order_id": str(ped.get("order_id","")),
                    "item_id": it.get("item_id",""), "titulo": it.get("titulo","")[:60]})
        if len(result["en_pedidos_ml"]) >= 5: break
    result["pedidos_sin_sku"] = result["pedidos_sin_sku"][:10]
    en_lote_ok = any(v != "no encontrado" for v in result["en_lote"].values())
    result["diagnostico"] = ("SKU no encontrado en ningun lote activo." if not en_lote_ok
                              else "OK SKU encontrado en el lote")
    return jsonify(result)


@app.route("/api/debug_logistica")
def debug_logistica():
    with _lock:
        snap = _pv_dict()
    conteo_tipo = {}; conteo_log = {}; ejemplos = {}
    for oid, p in list(snap.items())[:100]:
        log  = p.get("logistica","") or "(vacio)"
        tipo = p.get("tipo","") or "(sin_tipo)"
        conteo_log[log]   = conteo_log.get(log, 0) + 1
        conteo_tipo[tipo] = conteo_tipo.get(tipo, 0) + 1
        if log not in ejemplos:
            ejemplos[log] = {"order_id": oid, "logistica": log, "tipo": tipo,
                              "tipo_calc": _calcular_tipo(log, p.get("tags",[]), p.get("shipping_id",""))}
    return jsonify({"total_pedidos": len(snap), "por_tipo": conteo_tipo,
                    "por_logistica": conteo_log, "ejemplos": ejemplos})


# ═══════════════════════════════════════════════════════════════════════════════
# ETIQUETA PERSONALIZADA
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/test-libs")
def api_test_libs():
    resultado = {}
    for lib in ["reportlab","PIL","pypdf","PyPDF2"]:
        try:
            __import__(lib); resultado[lib] = "instalada"
        except ImportError:
            resultado[lib] = "NO instalada"
    return jsonify(resultado)


def _pdf_contenido(pdf_bytes):
    """(caracteres_de_texto, imagenes) de la 1a pagina; None si no se pudo leer."""
    try:
        import io
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(pdf_bytes))
        if not rd.pages:
            return 0, 0
        pg = rd.pages[0]
        txt = len((pg.extract_text() or "").strip())
        try:
            imgs = len(pg.images)
        except Exception:
            imgs = 0
        return txt, imgs
    except Exception:
        return None


def _pdf_con_contenido(pdf_bytes) -> bool:
    """False solo si el PDF se leyo bien y esta vacio (sin texto ni imagenes)."""
    c = _pdf_contenido(pdf_bytes)
    return True if c is None else (c[0] >= 30 or c[1] >= 1)


def _aplicar_personalizacion_etiqueta(pdf_bytes, config):
    tiene_logo  = bool(config.get("etiqueta_logo_b64"))
    tiene_texto = bool((config.get("etiqueta_texto") or "").strip())
    if not tiene_logo and not tiene_texto:
        return pdf_bytes
    try:
        import io, base64
        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError:
            try:
                import PyPDF2; PdfReader = PyPDF2.PdfReader; PdfWriter = PyPDF2.PdfWriter
            except ImportError:
                logger.error("[ETIQUETA-PERS] pypdf/PyPDF2 no disponibles")
                return pdf_bytes
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.lib.utils import ImageReader
        from reportlab.lib import colors as rl_colors
        from PIL import Image

        reader = PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return pdf_bytes
        pw = float(reader.pages[0].mediabox.width)
        ph = float(reader.pages[0].mediabox.height)

        # ── Calcular franja del logo ANTES de escalar el PDF ────────────────
        # El logo se coloca SOBRE el contenido en una franja superior dedicada.
        # Así no tapa nada y se ve grande y claro.
        logo_img   = None
        logo_w_pt  = 0
        logo_h_pt  = 0
        FRANJA_LOGO = 0

        if tiene_logo:
            try:
                logo_bytes = base64.b64decode(config["etiqueta_logo_b64"])
                logo_img   = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
                ratio      = logo_img.width / logo_img.height

                # Tamaño: % del ancho ingresado por el usuario (5-35%)
                # Tope bajo a propósito: el logo NO debe competir con el
                # código de barras ni la dirección.
                pct_raw  = int(config.get("etiqueta_logo_size", 18) or 18)
                pct      = max(5, min(35, pct_raw))
                logo_w_pt = (pw * pct) / 100
                logo_h_pt = logo_w_pt / ratio

                # Tope de altura: el logo nunca ocupa más del 12% del alto
                # de la etiqueta (recalcula el ancho manteniendo proporción).
                MAX_H = ph * 0.12
                if logo_h_pt > MAX_H:
                    logo_h_pt = MAX_H
                    logo_w_pt = logo_h_pt * ratio

                # Franja superior dedicada al logo + margen
                FRANJA_LOGO = logo_h_pt + 12
            except Exception as e:
                logger.error(f"[ETIQUETA-PERS] Error pre-calculando logo: {e}")
                logo_img = None

        FRANJA_TEXTO = 16 if tiene_texto else 0
        # El contenido original se escala para dejar espacio al logo arriba
        escala = min((pw - FRANJA_TEXTO) / pw, (ph - FRANJA_LOGO) / ph)

        bg_buf = io.BytesIO()
        c = rl_canvas.Canvas(bg_buf, pagesize=(pw, ph))
        c.setFillColor(rl_colors.white); c.setStrokeColor(rl_colors.white)
        c.rect(0, 0, pw, ph, fill=1, stroke=0); c.save(); bg_buf.seek(0)

        bg_reader = PdfReader(bg_buf)
        bg_page   = bg_reader.pages[0]
        orig_page = reader.pages[0]
        try:
            from pypdf import Transformation
            bg_page.merge_transformed_page(orig_page,
                Transformation().scale(sx=escala, sy=escala).translate(tx=0, ty=0))
        except (ImportError, AttributeError):
            bg_page.merge_page(orig_page)

        ov_buf = io.BytesIO()
        c2 = rl_canvas.Canvas(ov_buf, pagesize=(pw, ph))

        if tiene_logo and logo_img is not None:
            try:
                # El logo va CENTRADO en la franja superior
                # Franja: desde (ph - FRANJA_LOGO) hasta ph
                MARGEN_V = 6
                x = (pw - logo_w_pt) / 2           # centrado horizontal siempre
                y = ph - logo_h_pt - MARGEN_V      # parte superior con margen

                # Resamplear a alta resolución para que quede nítido en impresión
                px_w  = max(1, int(logo_w_pt * 3))   # ×3 para impresión nítida
                px_h  = max(1, int(logo_h_pt * 3))
                img_r = logo_img.resize((px_w, px_h), Image.Resampling.LANCZOS)

                tmp = io.BytesIO()
                img_r.save(tmp, format="PNG")
                tmp.seek(0)
                c2.drawImage(ImageReader(tmp), x, y,
                             width=logo_w_pt, height=logo_h_pt, mask="auto")
                logger.info(f"[LOGO] {logo_img.width}×{logo_img.height}px → "
                            f"{logo_w_pt:.1f}×{logo_h_pt:.1f}pt "
                            f"({pct}% ancho, centrado en franja superior)")
            except Exception as e:
                logger.error(f"[ETIQUETA-PERS] Error logo: {e}")

        if tiene_texto:
            try:
                texto = config["etiqueta_texto"].strip()
                c2.saveState(); c2.setFont("Helvetica-Bold", 7); c2.setFillColor(rl_colors.black)
                c2.translate(pw - FRANJA_TEXTO/2, (ph - FRANJA_LOGO)/2)
                c2.rotate(90); c2.drawCentredString(0, 0, texto[:110]); c2.restoreState()
            except Exception as e:
                logger.error(f"[ETIQUETA-PERS] Error texto: {e}")

        c2.save(); ov_buf.seek(0)
        bg_page.merge_page(PdfReader(ov_buf).pages[0])
        writer = PdfWriter(); writer.add_page(bg_page)
        out = io.BytesIO(); writer.write(out)
        return out.getvalue()
    except Exception as e:
        logger.error(f"[ETIQUETA-PERS] Error general: {e}")
        return pdf_bytes


# ── Etiqueta endpoint ──────────────────────────────────────────────────────────

@app.route("/api/diag-etiqueta/<order_id>")
def api_diag_etiqueta(order_id):
    order_id = str(order_id).strip()
    diag = {"order_id": order_id, "pasos": []}
    def paso(nombre, ok, detalle=""):
        diag["pasos"].append({"paso": nombre, "ok": ok, "detalle": str(detalle)[:400]})
    with _lock:
        snap      = _pv_dict()
        snap_lote = dict(_estado.get("pedidos",{}))
    pedido = snap.get(order_id); origen = "pedidos_ml" if pedido else None
    if not pedido:
        for p_num, p_data in snap_lote.items():
            if str(p_data.get("_order_id","")) == order_id:
                pedido = {"shipping_id": str(p_data.get("_shipping_id","")),
                          "_cuenta": p_data.get("_cuenta","cuenta_0")}
                origen = f"lote (p={p_num})"; break
    paso("pedido_encontrado", bool(pedido), f"origen={origen}")
    if not pedido:
        diag["conclusion"] = "El pedido no esta en memoria."; return jsonify(diag), 200
    shipping_id = pedido.get("shipping_id","")
    paso("tiene_shipping_id", bool(shipping_id), f"shipping_id={shipping_id or '(vacio)'}")
    if not shipping_id:
        diag["conclusion"] = "Sin shipping_id."; return jsonify(diag), 200
    cuenta_id = pedido.get("_cuenta","cuenta_0")
    try: _token_valido_cuenta(cuenta_id)
    except Exception: pass
    at = _cuentas.get(cuenta_id,{}).get("access_token","")
    paso("token_disponible", bool(at), f"cuenta={cuenta_id}")
    if not at:
        diag["conclusion"] = "No hay token. Reconecta ML."; return jsonify(diag), 200
    estado = substatus = logistic = ""
    try:
        ri = requests.get(f"{ML_API_URL}/shipments/{shipping_id}",
                          headers={"Authorization": f"Bearer {at}"}, timeout=10)
        if ri.status_code == 200:
            sd = ri.json(); estado = sd.get("status",""); substatus = sd.get("substatus","")
            logistic = sd.get("logistic_type","") or (sd.get("logistic") or {}).get("type","")
            paso("estado_envio", True, f"status={estado}, substatus={substatus}, logistic={logistic}")
        else:
            paso("estado_envio", False, f"HTTP {ri.status_code}")
    except Exception as e:
        paso("estado_envio", False, f"excepcion: {e}")
    label_ok = False
    for rtype in ["pdf","pdf2"]:
        try:
            r = requests.get(f"{ML_API_URL}/shipment_labels",
                             headers={"Authorization": f"Bearer {at}"},
                             params={"shipment_ids": shipping_id, "response_type": rtype},
                             timeout=15)
            es_pdf = r.content[:4] == b"%PDF"
            paso(f"shipment_labels_{rtype}", r.status_code == 200 and es_pdf,
                 f"HTTP {r.status_code}, es_pdf={es_pdf}, bytes={len(r.content)}")
            if r.status_code == 200 and es_pdf:
                label_ok = True; break
        except Exception as e:
            paso(f"shipment_labels_{rtype}", False, f"excepcion: {e}")
    diag["conclusion"] = ("OK La etiqueta SI se puede descargar." if label_ok else
                          f"Error en estado '{estado}' / '{substatus}'.")
    return jsonify(diag), 200


@app.route("/api/etiqueta/<order_id>", methods=["GET","POST"])
def api_etiqueta(order_id):
    if not _oid_ok(order_id):
        return jsonify({"ok": False, "msg": "Número de venta inválido."}), 400
    _tn_exigir_orden(order_id)
    try:
        # Botón "Imprimir" de la fila (app, header X-Logibot-Imprime: fila): mismo candado que /guardada.
        # La pre-descarga y las apps viejas no mandan el header: igual que siempre.
        es_fila = (request.headers.get("X-Logibot-Imprime", "").strip().lower() == "fila" and _es_llamada_app())
        ctx = _candado_entrega(order_id, _ship_de_body(), "[REIMPRESION-FILA]") if es_fila else None
        if ctx and ctx.get("respuesta") is not None:
            return ctx["respuesta"]
        resp = _api_etiqueta_impl(order_id)
        if es_fila:
            _registrar_fila(order_id, resp, ctx)
        return resp
    except Exception as e:
        logger.error(f"[ETIQUETA] Error inesperado para {order_id}: {e}")
        return _html_error("Error interno al obtener etiqueta",
                           f"Pedido #{_e(order_id)}<br>Error: {_e(str(e)[:200])}"), 200


def _ship_de_body():
    try:
        body = request.get_json(silent=True) if request.is_json else None
        s = str((body or {}).get("shipping_id", "") or "").strip() if isinstance(body, dict) else ""
        return s if _oid_ok(s) else ""
    except Exception:
        return ""


def _registrar_fila(order_id, resp, ctx=None):
    """Botón "Imprimir" de la fila: si se entregó la etiqueta real queda 'entregada' (fuente fila); con token
    de supervisor, además la reimpresión. La pre-descarga del lote no manda el header y NO se registra."""
    try:
        if getattr(resp, "status_code", 0) != 200 or getattr(resp, "mimetype", "") != "application/pdf":
            return
        ctx = ctx or {}
        ship = _ship_de_body()
        antes = ctx.get("reg")
        usuario = _tn().usuario or ""
        ver = str(request.headers.get("X-Client-Version", "") or "")[:30]
        lote_id = str(request.headers.get("X-Lote-Id", "") or "")[:80]
        r = _impresas_registrar(order_id, ship, estado="entregada", fuente="fila", usuario=usuario,
                                lote_id=lote_id, ver=ver)
        _candado_real_entregado(order_id, ctx, r, "[REIMPRESION-FILA]")
        logger.warning(f"[REIMPRESION-FILA] #{order_id} envío {(r or {}).get('ship') or '-'} usuario {usuario or '-'} "
                       f"ver {ver or '-'} (antes: {(antes or {}).get('estado') or 'sin registro'}"
                       f"{' ' + _hora_uy(antes.get('ts')) if antes else ''})")
    except Exception as e:
        logger.error(f"[REIMPRESION-FILA] #{order_id}: {e}")


def _api_etiqueta_impl(order_id):
    # ── Buscar primero en caché local /data/etiquetas/ ─────────────────────
    # Si ya fue generada antes, devolverla sin llamar a ML
    _cached_path = os.path.join(ETIQUETAS_DIR, f"{order_id}.pdf")
    if os.path.exists(_cached_path):
        try:
            with open(_cached_path, "rb") as _fc:
                _pdf_cached = _fc.read()
            if _pdf_cached and b"%PDF" in _pdf_cached[:20]:
                # Verificar si falta el JSON de metadata — generarlo si no existe
                _meta_path = os.path.join(ETIQUETAS_DIR, f"{order_id}.json")
                if not os.path.exists(_meta_path):
                    try:
                        import datetime as _dt_chk
                        with _lock:
                            _ped_chk = _pedidos_ml.get(str(order_id), {})
                        _log_chk  = (_ped_chk.get("logistica","") or "").lower()
                        _meta_chk = {
                            "order_id":    str(order_id),
                            "shipping_id": _ped_chk.get("shipping_id",""),
                            "comprador":   _ped_chk.get("comprador",""),
                            "canal":       "colecta" if "cross_docking" in _log_chk else "flex",
                            "logistica":   _log_chk,
                            "items":       ", ".join(
                                f"{it.get('titulo','')[:30]}×{it.get('cantidad',1)}"
                                for it in _ped_chk.get("items",[])
                            ),
                            "ts":          _dt_chk.datetime.now(_dt_chk.timezone(_dt_chk.timedelta(hours=-3))).strftime("%Y-%m-%d %H:%M:%S"),
                            "fecha":       _ped_chk.get("fecha",""),
                            "fecha_cierre":_ped_chk.get("fecha_cierre",""),
                            "_cuenta":     _ped_chk.get("_cuenta", ""),
                        }
                        with open(_meta_path, "w", encoding="utf-8") as _fm:
                            json.dump(_meta_chk, _fm, ensure_ascii=False)
                        logger.info(f"[ETIQUETA] JSON metadata generado para #{order_id}")
                    except Exception as _em:
                        logger.debug(f"[ETIQUETA] No se pudo generar metadata: {_em}")

                logger.info(f"[ETIQUETA] #{order_id} servida desde caché local")
                return Response(_pdf_cached, status=200,
                                mimetype="application/pdf",
                                headers={"Content-Disposition":
                                         f"inline; filename=etiqueta_{order_id}.pdf",
                                         "X-Cache": "HIT"})
        except Exception as _ec:
            logger.debug(f"[ETIQUETA] Error leyendo caché {order_id}: {_ec}")

    # Leer config del body (puede incluir shipping_id directo)
    body_data = {}
    try:
        if request.method == "POST" and request.content_type == "application/json":
            body_data = request.get_json(silent=True) or {}
    except Exception:
        pass

    # Si la app manda shipping_id directo, usarlo sin buscar en memoria
    shipping_id_directo = str(body_data.get("shipping_id","")).strip()

    with _lock:
        cached    = _etiquetas_cache.get(order_id)
        snap      = _pv_dict()
        snap_lote = {}
        for canal_name, canal_est in _estados_canal.items():
            if not _tn_clave_ok(canal_name):
                continue
            for k, v in canal_est.get("pedidos",{}).items():
                snap_lote[k] = v

    if cached and cached.get("pdf"):
        shid = cached.get("shipping_id","label")
        return Response(cached["pdf"], status=200, mimetype="application/pdf",
                        headers={"Content-Disposition": f"inline; filename=etiqueta_{shid}.pdf",
                                 "X-Cache": "HIT"})

    # Si tenemos shipping_id directo del body, no buscar en memoria
    if shipping_id_directo:
        # Buscar la cuenta asociada al pedido para el token
        pedido = snap.get(order_id) or snap.get(str(order_id))
        if not pedido:
            for p_num, p_data in snap_lote.items():
                if str(p_data.get("_order_id","")) == order_id:
                    pedido = p_data; break
        _ship_conocido = str((pedido or {}).get("shipping_id") or (pedido or {}).get("_shipping_id") or "").strip()
        if not shipping_id_directo.isdigit() or (_ship_conocido and _ship_conocido != shipping_id_directo):
            logger.warning(f"[SEGURIDAD] etiqueta #{order_id}: shipping_id {shipping_id_directo[:30]!r} no es el del "
                           f"pedido ({_ship_conocido or 'desconocido'}) — rechazado ({request.headers.get('X-Forwarded-For', request.remote_addr or '')[:60]})")
            return jsonify({"ok": False, "msg": "El envío no corresponde a ese pedido."}), 409
        cuenta_id   = (pedido or {}).get("_cuenta") or (_tn().tid or "cuenta_0")
        at          = _cuentas.get(cuenta_id,{}).get("access_token","")
        # Intentar con todas las cuentas de ESTA tienda si no hay token
        if not at:
            for cid, ctok in [(c, _cuentas[c]) for c in _tn_cuentas()]:
                tok = ctok.get("access_token","")
                if tok: at = tok; break
        if not at:
            return _html_error("Token ML no disponible",
                               "Reconecta la cuenta MercadoLibre."), 401
        shipping_id = shipping_id_directo
        comprador   = (pedido or {}).get("comprador","")
        items_txt   = ""
        real_oid    = order_id
    else:
        pedido   = snap.get(order_id) or snap.get(str(order_id))
        real_oid = order_id
        if not pedido and len(order_id) >= 8:
            for k, v in snap.items():
                if str(k).endswith(order_id[-8:]):   # (antes también por los 8 primeros: casaba con CUALQUIER pedido)
                    pedido = v; real_oid = str(k); break
        if not pedido:
            for p_num, p_data in snap_lote.items():
                if str(p_data.get("_order_id","")) == order_id:
                    pedido = {"shipping_id": str(p_data.get("_shipping_id","")),
                              "comprador": p_data.get("comprador",""),
                              "_cuenta": p_data.get("_cuenta","cuenta_0"),
                              "items": p_data.get("items",[])}; real_oid = order_id; break
        if not pedido:
            return _html_error("Pedido no encontrado",
                               f"El pedido #{_e(order_id)} no esta en la lista. "
                               f"Hay {len(snap)} pedidos ML y {len(snap_lote)} en el lote."), 404

        shipping_id = pedido.get("shipping_id","")
        comprador   = pedido.get("comprador","")
        items_txt   = " | ".join(f"{it.get('sku','?')}" for it in pedido.get("items",[])[:3])
        if not shipping_id:
            return _html_error(f"Pedido #{real_oid} sin envio ML",
                               f"<b>Comprador:</b> {_e(comprador)}<br><b>Productos:</b> {_e(items_txt)}"), 200

        at = _cuentas.get(pedido.get("_cuenta","cuenta_0"),{}).get("access_token","")
        if not at:
            return _html_error("Token ML no disponible",
                               "Reconecta la cuenta MercadoLibre."), 401

    pdf_content = None; last_status = 0; pdf_vacio = None
    for rtype in ["pdf","pdf2","zpl"]:
        try:
            r = requests.get(f"{ML_API_URL}/shipment_labels",
                             headers={"Authorization": f"Bearer {at}"},
                             params={"shipment_ids": shipping_id, "response_type": rtype},
                             timeout=15)
            last_status = r.status_code
            content_type = r.headers.get("Content-Type","")
            if r.status_code == 200 and b"%PDF" in r.content[:20]:
                if _pdf_con_contenido(r.content):
                    pdf_content = r.content
                    break
                logger.warning(f"[ETIQUETA] ML devolvio un PDF VACIO para "
                               f"shipping_id={shipping_id} rtype={rtype}")
                if pdf_vacio is None:
                    pdf_vacio = r.content
            elif r.status_code != 200:
                logger.warning(f"[ETIQUETA] ML devolvio {r.status_code} "
                               f"para shipping_id={shipping_id} rtype={rtype}")
            else:
                # ML devolvio HTML en vez de PDF — loguear para diagnóstico
                logger.warning(f"[ETIQUETA] ML devolvio HTML para "
                               f"shipping_id={shipping_id} rtype={rtype} "
                               f"status={r.status_code} "
                               f"primeros_bytes={r.content[:80]!r}")
        except Exception as e:
            logger.debug(f"[ETIQUETA] Excepcion {rtype}: {e}")

    # Si no se pudo obtener el PDF, intentar con el pack_id si existe
    if not pdf_content and pedido and pedido.get("pack_id"):
        pack_id = str(pedido["pack_id"])
        logger.info(f"[ETIQUETA] Intentando con pack_id={pack_id}")
        try:
            r_pack = requests.get(f"{ML_API_URL}/shipment_labels",
                                  headers={"Authorization": f"Bearer {at}"},
                                  params={"shipment_ids": pack_id, "response_type": "pdf"},
                                  timeout=15)
            if r_pack.status_code == 200 and b"%PDF" in r_pack.content[:20]:
                if _pdf_con_contenido(r_pack.content):
                    pdf_content = r_pack.content
                    logger.info(f"[ETIQUETA] OK con pack_id={pack_id}")
                elif pdf_vacio is None:
                    pdf_vacio = r_pack.content
        except Exception as e:
            logger.debug(f"[ETIQUETA] Error con pack_id: {e}")

    cacheable = True
    if not pdf_content and pdf_vacio:
        pdf_content = pdf_vacio      # se entrega, pero no se cachea: el proximo pedido reintenta con ML
        cacheable = False

    if pdf_content:
        # Usar el body_data ya leído (evitar leer el stream dos veces)
        config = body_data if body_data else {}
        if not config:
            try:
                config_str = request.args.get("config","{}")
                config = json.loads(config_str) if config_str else {}
            except Exception:
                config = {}

        # Fusionar con la config guardada en Railway (tiene el logo_b64 real)
        # El body puede traer pos/size/texto pero no el logo (es muy grande)
        try:
            cfg_railway = _cargar_config_app()
            # Railway tiene prioridad para logo; body tiene prioridad para texto/pos
            merged = dict(cfg_railway)   # base: Railway
            for k, v in config.items():  # override: lo que mandó la app
                if v is not None and v != "":
                    merged[k] = v
            config = merged
        except Exception as e:
            logger.debug(f"[ETIQUETA] No se pudo fusionar config Railway: {e}")

        pdf_final = _aplicar_personalizacion_etiqueta(pdf_content, config)
        if pdf_final is not pdf_content:
            _c0, _c1 = _pdf_contenido(pdf_content) or (0, 0), _pdf_contenido(pdf_final)
            if _c1 is not None and _c0[0] >= 30 and _c1[0] < _c0[0] * 0.5:
                logger.error(f"[ETIQUETA] La personalizacion de #{real_oid} dejo la etiqueta "
                             f"sin contenido ({_c0} -> {_c1}); se usa el original sin logo")
                pdf_final = pdf_content

        logger.info(f"[ETIQUETA] PDF obtenido para #{real_oid} "
                    f"({len(pdf_final)} bytes) — guardando en /data/etiquetas/")

        # Guardar en /data/etiquetas/ con metadata para el panel web
        try:
            if not cacheable:
                raise RuntimeError("PDF vacio de ML: no se guarda en cache")
            import datetime as _dt_etq
            os.makedirs(ETIQUETAS_DIR, exist_ok=True)  # por si acaso
            _etq_path = os.path.join(ETIQUETAS_DIR, f"{real_oid}.pdf")
            with open(_etq_path, "wb") as _f_etq:
                _f_etq.write(pdf_final)
            logger.info(f"[ETIQUETA] ✅ PDF guardado: {_etq_path}")

            # Guardar metadata (nombre comprador, canal, fecha, shipping_id)
            _meta_path = os.path.join(ETIQUETAS_DIR, f"{real_oid}.json")
            _pedido_safe = pedido or {}
            _logistica = (_pedido_safe.get("logistica","") or "").lower()
            # Detectar canal por logistica O por shipping_id de Colecta
            _canal = "colecta" if "cross_docking" in _logistica else "flex"
            _meta = {
                "order_id":    real_oid,
                "shipping_id": shipping_id,
                "comprador":   comprador or _pedido_safe.get("comprador",""),
                "canal":       _canal,
                "logistica":   _logistica,
                "items":       items_txt or " | ".join(
                    it.get("titulo","") or it.get("sku","")
                    for it in _pedido_safe.get("items",[])[:3]
                ),
                "ts":          _dt_etq.datetime.now(_dt_etq.timezone(_dt_etq.timedelta(hours=-3))).strftime("%Y-%m-%d %H:%M:%S"),
                "fecha":       _pedido_safe.get("fecha",""),
                "fecha_cierre":_pedido_safe.get("fecha_cierre",""),
                "_cuenta":     _pedido_safe.get("_cuenta", ""),
            }
            with open(_meta_path, "w", encoding="utf-8") as _fm:
                json.dump(_meta, _fm, ensure_ascii=False)
            logger.info(f"[ETIQUETA] Guardada en /data/etiquetas/{real_oid}.pdf")
        except Exception as _e_save:
            import traceback as _tb_save
            logger.error(f"[ETIQUETA] ❌ No se pudo guardar en /data: {_e_save}\n"
                         f"{_tb_save.format_exc()}")

        return Response(pdf_final, status=200, mimetype="application/pdf",
                        headers={"Content-Disposition": f"inline; filename=etiqueta_{shipping_id}.pdf"})

    estado = substatus = logistic = ""
    try:
        ri = requests.get(f"{ML_API_URL}/shipments/{shipping_id}",
                          headers={"Authorization": f"Bearer {at}"}, timeout=8)
        if ri.status_code == 200:
            sd = ri.json(); estado = sd.get("status",""); substatus = sd.get("substatus","")
            logistic = sd.get("logistic_type","") or (sd.get("logistic") or {}).get("type","")
    except Exception:
        pass
    MSGS = {"delivered": ("Pedido ya entregado","La etiqueta ya no esta disponible."),
            "shipped":   ("Pedido en camino","El pedido esta en camino."),
            "cancelled": ("Cancelado","El envio fue cancelado."),
            "ready_to_ship": ("Listo para enviar","Intenta de nuevo en unos segundos."),
            "handling":  ("En preparacion","La etiqueta estara disponible pronto."),
            "pending":   ("Pendiente","El envio esta pendiente de procesamiento.")}
    tit, desc = MSGS.get(estado, ("Sin etiqueta disponible",
                                   f"Estado: {estado or 'desconocido'} / {substatus}"))
    btn_alt = ""
    if estado == "ready_to_ship" or not estado:
        btn_alt = (f'<br><br><a href="/api/etiqueta/{_e(real_oid)}/descargar" target="_blank" '
                   f'style="display:inline-block;background:#3B82F6;color:#fff;padding:12px 24px;'
                   f'border-radius:8px;text-decoration:none;font-weight:bold">'
                   f'Descargar etiqueta (metodo alternativo)</a>')
    return _html_error(tit,
        f"<b>Pedido:</b> #{_e(real_oid)} — {_e(comprador)}<br><b>Productos:</b> {_e(items_txt)}<br>"
        f"<b>Shipping:</b> {_e(shipping_id)}<br><b>Estado ML:</b> {_e(estado)}/{_e(substatus or '-')}<br>"
        f"<b>HTTP:</b> {last_status}<br><br>{desc}{btn_alt}"), 200


def _meta_etiqueta_ok(meta) -> bool:
    """¿Esta etiqueta guardada es de la tienda de la llamada? Sin dueño anotado
    (etiquetas anteriores a multi-tienda) es de la primaria."""
    dueno = (meta or {}).get("_cuenta")
    return _tn_cuenta_ok(dueno) if dueno else (not _tn().tid)


@app.route("/etiquetas")
def panel_etiquetas():
    """Panel web para ver y descargar etiquetas guardadas."""
    # Verificar sesión — usar admin_panel_rol que sí se guarda al loguearse
    rol = session.get("admin_panel_rol","")
    if not rol:
        return redirect("/admin/usuarios")

    # Leer todas las etiquetas guardadas
    etiquetas = []
    try:
        for fname in sorted(os.listdir(ETIQUETAS_DIR), reverse=True):
            if not fname.endswith(".json"):
                continue
            try:
                with open(os.path.join(ETIQUETAS_DIR, fname),
                          encoding="utf-8") as f:
                    meta = json.load(f)
                # Verificar que el PDF existe
                pdf_path = os.path.join(ETIQUETAS_DIR,
                                        f"{meta['order_id']}.pdf")
                meta["tiene_pdf"] = os.path.exists(pdf_path)
                if not _meta_etiqueta_ok(meta):
                    continue
                etiquetas.append(meta)
            except Exception:
                continue
    except Exception:
        pass

    # HTML del panel
    filas_html = ""
    for e in etiquetas:
        canal     = e.get("canal","flex")
        canal_c   = "var(--flex)" if canal == "flex" else "var(--colecta)"
        canal_txt = "⚡ Flex" if canal == "flex" else "🚚 Colecta"
        pdf_btn   = (
            f'<a href="/api/etiqueta/{_e(e["order_id"])}/guardada" '
            f'target="_blank" style="background:var(--accent);color:white;'
            f'padding:4px 10px;border-radius:6px;text-decoration:none;'
            f'font-size:12px;font-weight:700">📄 Ver</a>'
            if e.get("tiene_pdf") else
            '<span style="color:var(--border);font-size:11px">Sin PDF</span>'
        )
        filas_html += f"""
        <tr data-canal="{_e(canal)}"
            data-order="{_e(e.get('order_id',''))}">
          <td style="font-size:12px;color:var(--text-3)">{_e(e.get('ts',''))}</td>
          <td><span style="color:{canal_c};font-weight:700">{canal_txt}</span></td>
          <td style="font-weight:700">#{_e(e.get('order_id',''))}</td>
          <td style="color:var(--text-3);font-size:11px">{_e(e.get('shipping_id',''))}</td>
          <td style="font-weight:600">{_e(e.get('comprador','—'))}</td>
          <td style="font-size:11px;color:var(--text-2);max-width:200px;
                     overflow:hidden;text-overflow:ellipsis">
            {_e(e.get('items',''))}</td>
          <td>{pdf_btn}</td>
        </tr>"""

    return render_template_string("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<title>Logibot — Etiquetas</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);padding:20px}
.card{background:var(--surface);border-radius:12px;padding:20px;margin-bottom:20px}
h1{font-size:22px;font-weight:800;color:var(--info);margin-bottom:4px}
h2{font-size:15px;font-weight:700;color:var(--text-2);margin-bottom:16px}
table{width:100%;border-collapse:collapse}
th{background:var(--bg);padding:10px 8px;text-align:left;font-size:12px;
   color:var(--text-3);font-weight:600;border-bottom:1px solid var(--border)}
td{padding:10px 8px;border-bottom:1px solid var(--surface);vertical-align:middle}
tr:hover td{background:rgba(30,58,138,.03)}
input,select{background:var(--bg);border:1px solid var(--border);color:var(--text);
  border-radius:8px;padding:8px 12px;font-size:13px;outline:none}
.nav{display:flex;gap:10px;margin-bottom:20px;flex-wrap:wrap;align-items:center}
.nav a{background:var(--surface);color:var(--text-2);padding:8px 16px;border-radius:8px;
       text-decoration:none;font-size:13px;font-weight:600}
.nav a:hover{background:var(--border);color:var(--text)}
.nav a.active{background:var(--accent);color:white}
</style>""" + _HEAD_PANEL + """</head><body>

""" + _barra_panel("etiquetas") + """

<div class="card">
  <h1>🏷 Etiquetas generadas</h1>
  <h2>PDFs guardados en el servidor — buscá por número de venta</h2>

  <!-- Filtros y descarga ZIP -->
  <div style="display:flex;gap:10px;margin-bottom:16px;flex-wrap:wrap;align-items:center">
    <input type="text" id="buscador"
           placeholder="🔍 Número de venta o comprador..."
           oninput="filtrar()"
           style="flex:1;min-width:200px">
    <select id="filtro-canal" onchange="filtrar()">
      <option value="todos">Todos los canales</option>
      <option value="flex">⚡ Flex</option>
      <option value="colecta">🚚 Colecta</option>
    </select>
    <span id="contador" style="color:var(--text-3);font-size:13px;
          align-self:center"></span>
  </div>
  <!-- Botones descarga ZIP -->
  <div style="display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap">
    <button onclick="descargarZip('todos')"
      style="background:var(--border);color:var(--text);border:none;padding:9px 16px;
             border-radius:8px;cursor:pointer;font-size:13px;font-weight:600">
      📦 Descargar todo (ZIP)
    </button>
    <button onclick="descargarZip('flex')"
      style="background:var(--flex);color:white;border:none;padding:9px 16px;
             border-radius:8px;cursor:pointer;font-size:13px;font-weight:600">
      ⚡ Descargar Flex (ZIP)
    </button>
    <button onclick="descargarZip('colecta')"
      style="background:var(--colecta);color:white;border:none;padding:9px 16px;
             border-radius:8px;cursor:pointer;font-size:13px;font-weight:600">
      🚚 Descargar Colecta (ZIP)
    </button>
    <span id="msg-zip" style="color:var(--text-2);font-size:12px;align-self:center"></span>
  </div>

  <div style="overflow-x:auto">
  <table id="tabla-etiq">
    <thead><tr>
      <th>Fecha/Hora</th><th>Canal</th><th>N° Venta</th>
      <th>Shipping ID</th><th>Comprador</th><th>Productos</th>
      <th>Etiqueta</th>
    </tr></thead>
    <tbody id="tbody">{{ filas_html | safe }}</tbody>
  </table>
  </div>
</div>

<script>
function descargarZip(canal) {
  const msg = document.getElementById('msg-zip');
  msg.textContent = '⏳ Generando ZIP...';
  const KEY = '""" + _clave_para_panel() + """';
  const url = BASE + '/api/etiquetas/descargar-zip?canal=' + canal + '&key=' + KEY;

  // Timeout de seguridad — si tarda más de 90s, avisar
  const ctrl = new AbortController();
  const tmo  = setTimeout(() => ctrl.abort(), 90000);

  fetch(url, { signal: ctrl.signal })
    .then(r => {
      clearTimeout(tmo);
      if (!r.ok) {
        return r.json()
          .then(d => { throw new Error(d.msg || ('HTTP ' + r.status)); })
          .catch(() => { throw new Error('HTTP ' + r.status); });
      }
      return r.blob();
    })
    .then(blob => {
      if (!blob || blob.size === 0) throw new Error('El ZIP llegó vacío');

      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.style.display = 'none';
      a.href = objUrl;
      const now = new Date();
      const ts  = now.getFullYear() + '-' +
                  String(now.getMonth()+1).padStart(2,'0') + '-' +
                  String(now.getDate()).padStart(2,'0') + '_' +
                  String(now.getHours()).padStart(2,'0') +
                  String(now.getMinutes()).padStart(2,'0');
      a.download = 'etiquetas_' + canal + '_' + ts + '.zip';

      // CLAVE: agregar al DOM antes de hacer click (Chrome/Firefox lo exigen)
      document.body.appendChild(a);
      a.click();

      // Limpiar después de que el browser tome el archivo
      setTimeout(() => {
        document.body.removeChild(a);
        URL.revokeObjectURL(objUrl);
      }, 1000);

      const kb = Math.round(blob.size / 1024);
      msg.textContent = '✅ ZIP descargado (' + kb + ' KB)';
      setTimeout(() => msg.textContent = '', 4000);
    })
    .catch(e => {
      clearTimeout(tmo);
      const txt = (e.name === 'AbortError')
        ? '❌ Tardó demasiado — probá con menos etiquetas'
        : '❌ ' + e.message;
      msg.textContent = txt;
      setTimeout(() => msg.textContent = '', 6000);
    });
}

function filtrar() {
  const q      = document.getElementById('buscador').value.toLowerCase().trim();
  const canal  = document.getElementById('filtro-canal').value;
  const filas  = document.querySelectorAll('#tbody tr');
  let vis = 0;
  filas.forEach(tr => {
    const order  = (tr.dataset.order  || '').toLowerCase();
    const canalF = (tr.dataset.canal  || '');
    const txt    = tr.textContent.toLowerCase();
    const okQ    = !q || order.includes(q) || txt.includes(q);
    const okC    = canal === 'todos' || canalF === canal;
    tr.style.display = (okQ && okC) ? '' : 'none';
    if (okQ && okC) vis++;
  });
  document.getElementById('contador').textContent =
    vis + ' etiqueta' + (vis !== 1 ? 's' : '');
}
filtrar();
</script>
</body></html>""", filas_html=filas_html)


# ══════════════════════════════════════════════════════════════════════════
# SESIONES DE TRABAJO — cada operario retoma su lote donde lo dejó
# ══════════════════════════════════════════════════════════════════════════
def _ruta_sesion(usuario: str) -> str:
    """Ruta del archivo de sesión de un usuario (nombre saneado)."""
    seguro = re.sub(r'[^A-Za-z0-9_.-]', '_', str(usuario).strip().lower())[:40]
    return os.path.join(SESIONES_DIR, f"{seguro}.json")


@app.route("/api/sesion/guardar", methods=["POST"])
@requiere_api_key
def api_sesion_guardar():
    """
    Guarda el estado del lote en curso de un operario.
    La app llama esto cada vez que hay un cambio (escaneo, impresión).
    Si la PC se apaga, el operario retoma exactamente donde quedó.
    """
    import datetime as _dsg
    data = request.get_json(silent=True) or {}
    usuario = (data.get("usuario","") or "").strip()
    if not usuario:
        return jsonify({"ok": False, "msg": "Falta el usuario"}), 400
    if not _tn_usuario_ok(usuario):
        _tn_denegar("Usuario de otra tienda")

    estado = {
        "usuario":         usuario,
        "canal":           data.get("canal",""),
        "fase":            data.get("fase", 1),
        "lote_id":         data.get("lote_id", ""),
        "pedidos":         data.get("pedidos", {}),
        "colecta_global":  data.get("colecta_global", {}),
        "cola_pack":       data.get("cola_pack", []),
        "ts":              _dsg.datetime.now(
                              _dsg.timezone(_dsg.timedelta(hours=-3))
                           ).strftime("%Y-%m-%d %H:%M:%S"),
        "n_pedidos":       len(data.get("pedidos", {})),
    }

    # Lote vacío → borrar la sesión (terminó el trabajo)
    if not estado["pedidos"]:
        try:
            p = _ruta_sesion(usuario)
            if os.path.exists(p):
                os.remove(p)
                logger.info(f"[SESION] {usuario}: sesión cerrada (lote vacío)")
        except Exception:
            pass
        return jsonify({"ok": True, "msg": "Sesión cerrada"})

    try:
        with open(_ruta_sesion(usuario), "w", encoding="utf-8") as f:
            json.dump(estado, f, ensure_ascii=False)
        return jsonify({"ok": True, "n_pedidos": estado["n_pedidos"]})
    except Exception as e:
        logger.error(f"[SESION] Error guardando {usuario}: {e}")
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/sesion/recuperar/<usuario>")
@requiere_api_key
def api_sesion_recuperar(usuario):
    """
    Devuelve el lote pendiente de un operario, si lo hay.
    La app llama esto al iniciar sesión para ofrecer retomar el trabajo.
    Solo devuelve sesiones de menos de 24 horas.
    """
    import datetime as _dsr
    if not _tn_usuario_ok(usuario):
        _tn_denegar("Usuario de otra tienda")
    p = _ruta_sesion(usuario)
    if not os.path.exists(p):
        return jsonify({"ok": True, "hay_sesion": False})

    try:
        with open(p, encoding="utf-8") as f:
            estado = json.load(f)

        # Descartar sesiones viejas (más de 24h)
        try:
            ts = _dsr.datetime.strptime(estado.get("ts",""), "%Y-%m-%d %H:%M:%S")
            _uy = _dsr.datetime.now(
                _dsr.timezone(_dsr.timedelta(hours=-3))).replace(tzinfo=None)
            horas = (_uy - ts).total_seconds() / 3600
            if horas > 24:
                os.remove(p)
                logger.info(f"[SESION] {usuario}: sesión de {int(horas)}h "
                            f"descartada por antigüedad")
                return jsonify({"ok": True, "hay_sesion": False,
                                "msg": "Sesión vencida"})
            estado["horas_antiguedad"] = round(horas, 1)
        except Exception:
            pass

        logger.info(f"[SESION] {usuario}: recuperando lote de "
                    f"{estado.get('n_pedidos',0)} pedidos")
        return jsonify({"ok": True, "hay_sesion": True, "estado": estado})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/sesion/borrar/<usuario>", methods=["POST","DELETE"])
@requiere_api_key
def api_sesion_borrar(usuario):
    """Borra la sesión de un operario (al terminar el lote o descartarlo)."""
    if not _tn_usuario_ok(usuario):
        _tn_denegar("Usuario de otra tienda")
    try:
        p = _ruta_sesion(usuario)
        if os.path.exists(p):
            os.remove(p)
            logger.info(f"[SESION] {usuario}: sesión borrada")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


def _lotes_dir_tn() -> str:
    """Backups de lote: carpeta de siempre para la primaria, propia para cada tienda nueva."""
    tid = _tn().tid
    if not tid:
        return LOTES_DIR
    d = os.path.join(TIENDAS_DIR, tid, "lotes_backup")
    os.makedirs(d, exist_ok=True)
    return d


@app.route("/api/lote-backup", methods=["POST"])
@requiere_api_key
def api_lote_backup():
    """
    Recibe el lote_backup.json desde la app de escritorio
    y lo guarda en /data/lotes_backup/{ts}_{canal}.json.
    Se borra automáticamente después de 5 días.
    """
    import datetime as _dt
    try:
        data = request.get_json(silent=True) or {}
        if not data:
            return jsonify({"ok": False, "msg": "Sin datos"}), 400

        canal = re.sub(r"[^A-Za-z0-9_-]", "_", str(data.get("canal", "lote")))[:30] or "lote"
        ts    = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3))).strftime("%Y-%m-%d_%H%M%S")
        fname = f"{ts}_{canal}.json"
        fpath = os.path.join(_lotes_dir_tn(), fname)

        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

        logger.info(f"[LOTE-BACKUP] Guardado: {fname} "
                    f"({len(data.get('pedidos',{}))} pedidos)")
        return jsonify({"ok": True, "archivo": fname})
    except Exception as e:
        logger.error(f"[LOTE-BACKUP] Error: {e}")
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/lote-backup/ultimo", methods=["GET"])
@requiere_api_key
def api_lote_backup_ultimo():
    """Devuelve el último lote_backup guardado (para recuperación)."""
    try:
        _ld = _lotes_dir_tn()
        archivos = sorted([
            f for f in os.listdir(_ld) if f.endswith(".json")
        ], reverse=True)
        if not archivos:
            return jsonify({"ok": True, "backup": None})
        ultimo = archivos[0]
        with open(os.path.join(_ld, ultimo), encoding="utf-8") as f:
            data = json.load(f)
        return jsonify({"ok": True, "backup": data, "archivo": ultimo})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


_reimp_tokens = {}            # token -> {oid, exp, usuario, motivo, lote_id, ver}
_reimp_lock = threading.Lock()


def _es_llamada_app() -> bool:
    """¿La llamada viene de la app (X-API-Key válida o token firmado)? El panel web (sesión, sin clave)
    no: para él /guardada se comporta exactamente como siempre."""
    if _tn().via == "token":
        return True
    k = (request.headers.get("X-API-Key") or request.args.get("key") or request.args.get("api_key") or "").strip()
    if not k:
        return False
    validas = {API_KEY}
    if os.environ.get("ALLOW_LEGACY_KEYS", "1").strip() != "0":
        validas |= {"everest2024", "everest2025"}
    validas.discard("")
    return k in validas


def _candado_entrega(order_id, ship_q, prefijo):
    """Candado común de /guardada y del botón de fila. Devuelve {reg, dtok, respuesta, ...}:
    respuesta = hoja de aviso si el envío ya está 'confirmada' (aunque el grupo haya crecido) y no hay token
    de supervisor válido; None = se entrega la etiqueta real."""
    lote_id = str(request.headers.get("X-Lote-Id") or request.args.get("lote_id") or "")[:80]
    usuario = _tn().usuario or ""
    ver = str(request.headers.get("X-Client-Version", "") or "")[:30]
    reg = _impresa_info(order_id, ship_q, estricto=True)
    ctx = {"reg": reg, "dtok": None, "respuesta": None, "lote_id": lote_id, "usuario": usuario, "ver": ver,
           "ship": (reg or {}).get("ship") or ship_q}
    tok = request.headers.get("X-Reimpresion-Token", "")
    if tok:
        ctx["dtok"] = _reimp_consumir(tok, order_id)
        if not ctx["dtok"]:
            logger.warning(f"{prefijo} token de reimpresión inválido o vencido #{order_id} ver {ver or '-'}")
    if ctx["dtok"] or not reg or reg.get("estado") != "confirmada":
        return ctx
    ship = ctx["ship"]
    hora = _hora_uy(reg.get("ts"))
    por = reg.get("usuario") or ""
    gc = f" · grupo cambió: {reg['grupo_cambio']}" if reg.get("grupo_cambio") else ""
    if os.environ.get("GUARDADA_YA_IMPRESA", "aviso").strip().lower() == "servir":
        logger.warning(f"{prefijo} ya impresa (modo servir, se entrega igual) #{order_id} envío {ship or '-'} "
                       f"impresa {hora} por {por or '-'}{gc} · pide {usuario or '-'} ver {ver or '-'} lote {lote_id or '-'}")
        ctx["servir"] = True
        return ctx
    logger.warning(f"{prefijo} BLOQUEADA ya impresa #{order_id} envío {ship or '-'} impresa {hora} por {por or '-'} "
                   f"(lote {reg.get('lote_id') or '-'}){gc} · pide {usuario or '-'} ver {ver or '-'} lote {lote_id or '-'}")
    _impresas_marcar(reg["rid"], aviso_ts=time.time())
    cabeceras = {"X-Logibot-Ya-Impresa": "1", "X-Logibot-Impresa-Hora": hora,
                 "X-Logibot-Impresa-Por": por.encode("ascii", "replace").decode("ascii"),
                 "Cache-Control": "no-store"}
    if reg.get("grupo_cambio"):
        cabeceras["X-Logibot-Grupo-Cambio"] = "1"
    aviso = _pdf_aviso_ya_impresa(order_id, ship, _hora_uy(reg.get("ts"), "%d/%m %H:%M"), por)
    if not aviso:
        ctx["respuesta"] = (jsonify({"ok": False, "ya_impresa": True,
                                     "msg": f"La etiqueta #{order_id} ya fue impresa ({hora} por {por or 'otra PC'})."}),
                            409, cabeceras)
        return ctx
    cabeceras["Content-Disposition"] = f"inline; filename=ya_impresa_{order_id}.pdf"
    ctx["respuesta"] = Response(aviso, status=200, mimetype="application/pdf", headers=cabeceras)
    return ctx


def _candado_real_entregado(order_id, ctx, reg_nuevo, prefijo):
    """Se entregó la etiqueta REAL: si fue con token (o modo servir) sobre un envío ya registrado, queda la
    reimpresión en el historial y real_ts (permite que la próxima confirmación sume las órdenes nuevas)."""
    dtok = ctx.get("dtok")
    if not dtok and not ctx.get("servir"):
        return
    reg = reg_nuevo or ctx.get("reg")
    if not reg:
        return
    if dtok:
        _impresas_agregar_reimpresion(reg["rid"], {
            "ts": time.time(), "usuario": ctx.get("usuario") or dtok.get("usuario", ""),
            "motivo": dtok.get("motivo", ""), "lote_id": ctx.get("lote_id") or dtok.get("lote_id", ""),
            "ver": ctx.get("ver", ""), "origen": prefijo})
        logger.warning(f"[REIMPRESION] usada #{order_id} envío {reg.get('ship') or '-'} usuario "
                       f"{ctx.get('usuario') or dtok.get('usuario') or '-'} motivo '{dtok.get('motivo', '')}' "
                       f"ver {ctx.get('ver') or '-'} lote {ctx.get('lote_id') or '-'} (estado {reg.get('estado', '-')}"
                       f"{', grupo cambió' if (ctx.get('reg') or {}).get('grupo_cambio') else ''}) {prefijo}")
    _impresas_marcar(reg["rid"], real_ts=time.time())


def _reimp_consumir(tok, oid):
    """Token de reimpresión válido para ESA venta → lo consume (un solo uso) y devuelve sus datos."""
    tok = str(tok or "").strip()
    if not tok:
        return None
    ahora = time.time()
    with _reimp_lock:
        for k in [k for k, v in _reimp_tokens.items() if v.get("exp", 0) < ahora]:
            _reimp_tokens.pop(k, None)
        d = _reimp_tokens.get(tok)
        if not d or d.get("oid") != str(oid):
            return None
        return _reimp_tokens.pop(tok)


def _pdf_aviso_ya_impresa(oid, ship, cuando, usuario):
    """Hoja A6 que la impresora saca EN LUGAR de una etiqueta ya impresa (las PCs viejas imprimen lo que
    reciben): bien visible, con texto real (no la marca como 'en blanco' el control de la app)."""
    try:
        import io
        from reportlab.lib.pagesizes import A6
        from reportlab.pdfgen import canvas as rl_canvas
        buf = io.BytesIO()
        w, h = A6
        c = rl_canvas.Canvas(buf, pagesize=A6)
        c.setTitle(f"Etiqueta ya impresa #{oid}")
        c.setLineWidth(6)
        c.rect(8, 8, w - 16, h - 16)
        c.setFillGray(0)
        c.rect(8, h - 118, w - 16, 110, fill=1, stroke=0)
        c.setFillGray(1)
        c.setFont("Helvetica-Bold", 30)
        c.drawCentredString(w / 2, h - 52, "ETIQUETA")
        c.drawCentredString(w / 2, h - 92, "YA IMPRESA")
        c.setFillGray(0)
        c.setFont("Helvetica-Bold", 15)
        c.drawCentredString(w / 2, h - 150, f"{cuando} por {usuario or 'otra PC'}"[:40])
        c.setFont("Helvetica", 11)
        c.drawCentredString(w / 2, h - 178, f"Venta #{oid}"[:48])
        c.drawCentredString(w / 2, h - 194, f"Envío {ship or '-'}"[:48])
        c.setFont("Helvetica-Bold", 17)
        c.drawCentredString(w / 2, h - 240, "NO ARMAR")
        c.drawCentredString(w / 2, h - 262, "NO DESPACHAR")
        c.setFont("Helvetica-Bold", 12)
        c.drawCentredString(w / 2, h - 292, "devolver los productos")
        c.setFont("Helvetica", 8)
        c.drawCentredString(w / 2, 24, f"Venta #{oid} · Envío {ship or '-'} · Logibot"[:80])
        c.showPage()
        c.save()
        return buf.getvalue()
    except Exception as e:
        logger.error(f"[GUARDADA] no se pudo armar la hoja de aviso #{oid}: {e}")
        return None


@app.route("/api/etiqueta/<order_id>/guardada", methods=["GET","POST"])
def api_etiqueta_guardada(order_id):
    """Sirve el PDF guardado en /data/etiquetas/. Para la app (X-API-Key o token) es además el CANDADO:
    un envío 'confirmada' como ya impreso (aunque se le haya sumado una orden) recibe una hoja de aviso en
    lugar de la etiqueta, salvo con un token de reimpresión del supervisor. GUARDADA_YA_IMPRESA=servir lo
    desactiva (solo log)."""
    order_id = str(order_id).strip()
    if not _oid_ok(order_id):
        return jsonify({"ok": False, "msg": "Número de venta inválido."}), 400
    _tn_exigir_orden(order_id)
    pdf_path = os.path.join(ETIQUETAS_DIR, f"{order_id}.pdf")
    if not os.path.exists(pdf_path):
        return f"Etiqueta #{order_id} no encontrada en el servidor", 404
    with open(pdf_path, "rb") as f:
        pdf = f.read()
    real = Response(pdf, status=200, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f"inline; filename=etiqueta_{order_id}.pdf"})
    if not _es_llamada_app():
        return real                     # panel web: igual que siempre, sin registrar
    try:
        ship_q = str(request.args.get("ship", "") or "").strip()
        if not _oid_ok(ship_q):
            ship_q = ""
        ctx = _candado_entrega(order_id, ship_q, "[GUARDADA]")
        if ctx.get("respuesta") is not None:
            return ctx["respuesta"]
        reg = ctx.get("reg")
        lote_id, usuario, ver = ctx["lote_id"], ctx["usuario"], ctx["ver"]
        fuente = "reimpresion" if ctx.get("dtok") else "guardada"
        r = _impresas_registrar(order_id, ship_q, estado="entregada", fuente=fuente,
                                usuario=usuario or (ctx.get("dtok") or {}).get("usuario", ""), lote_id=lote_id, ver=ver)
        if reg is None:
            logger.info(f"[GUARDADA] entrega #{order_id} envío {(r or {}).get('ship') or '-'} usuario {usuario or '-'} "
                        f"ver {ver or '-'} lote {lote_id or '-'}")
        elif reg.get("estado") != "confirmada":
            logger.warning(f"[GUARDADA] 2ª entrega sin confirmar #{order_id} envío {ctx['ship'] or '-'} usuario {usuario or '-'} "
                           f"ver {ver or '-'} lote {lote_id or '-'} (1ª {_hora_uy(reg.get('ts'))} lote {reg.get('lote_id') or '-'})")
        _candado_real_entregado(order_id, ctx, r, "[GUARDADA]")
        return real
    except Exception as e:
        logger.error(f"[GUARDADA] error en el control de ya impresa #{order_id}: {e} — se entrega la etiqueta")
        return real


@app.route("/api/etiqueta/<order_id>/reimpresion", methods=["POST"])
@requiere_api_key
def api_etiqueta_reimpresion(order_id):
    """Reimpresión autorizada por el supervisor: valida el código en el servidor y devuelve un token de un
    solo uso (2 min, ligado a la venta) para pedir la etiqueta real a /guardada o al botón de fila
    (X-Reimpresion-Token). Límite: 8 fallos por IP y venta, y 20 por tienda, en 10 minutos."""
    import hmac as _hm, secrets as _sc
    order_id = str(order_id).strip()
    if not _oid_ok(order_id):
        return jsonify({"ok": False, "msg": "Número de venta inválido."}), 400
    _tn_exigir_orden(order_id)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    codigo = str(data.get("codigo", "") or "").strip()
    motivo = str(data.get("motivo", "") or "").strip()[:200]
    lote_id = str(data.get("lote_id", "") or request.headers.get("X-Lote-Id", "") or "")[:80]
    usuario = _tn().usuario or str(data.get("usuario", "") or "")[:60]
    ver = str(request.headers.get("X-Client-Version", "") or "")[:30]
    tienda = _tn().tid or "primaria"
    ip = _login_ip()
    clave_lim = "reimp:" + order_id
    if _login_bloqueado(ip, clave_lim) or _reimp_tienda_bloqueada(tienda):
        logger.warning(f"[REIMPRESION] rechazada #{order_id}: demasiados intentos (tienda {tienda} usuario "
                       f"{usuario or '-'} ver {ver or '-'})")
        return jsonify({"ok": False, "msg": "Demasiados intentos. Esperá unos minutos."}), 429
    cod_cfg = str(_cargar_config_app().get("codigo_supervisor") or "").strip()
    correcto = cod_cfg or "1234"
    if not cod_cfg:
        logger.warning(f"[REIMPRESION] codigo por defecto: la tienda {tienda} no configuró código de supervisor "
                       f"(#{order_id}, usuario {usuario or '-'})")
    if not codigo or not _hm.compare_digest(codigo.encode("utf-8"), correcto.encode("utf-8")):
        _login_fallo(ip, clave_lim)
        _reimp_tienda_fallo(tienda)
        logger.warning(f"[REIMPRESION] rechazada #{order_id}: código incorrecto (tienda {tienda} usuario {usuario or '-'} "
                       f"motivo '{motivo}' ver {ver or '-'})")
        return jsonify({"ok": False, "msg": "Código de supervisor incorrecto."}), 403
    tok = _sc.token_urlsafe(24)
    exp = time.time() + 120
    with _reimp_lock:
        ahora = time.time()
        for k in [k for k, v in _reimp_tokens.items() if v.get("exp", 0) < ahora]:
            _reimp_tokens.pop(k, None)
        _reimp_tokens[tok] = {"oid": order_id, "exp": exp, "usuario": usuario, "motivo": motivo,
                              "lote_id": lote_id, "ver": ver}
    reg = _impresa_info(order_id, log=False, estricto=True)
    logger.warning(f"[REIMPRESION] autorizada #{order_id} envío {(reg or {}).get('ship') or '-'} usuario {usuario or '-'} "
                   f"motivo '{motivo}' ver {ver or '-'} lote {lote_id or '-'} (estado {(reg or {}).get('estado') or 'sin registro'})")
    return jsonify({"ok": True, "token": tok, "expira": int(exp), "expira_seg": 120})


_reimp_fallos_tienda = {}


def _reimp_tienda_bloqueada(tienda) -> bool:
    ahora = time.time()
    with _reimp_lock:
        _reimp_fallos_tienda[tienda] = [t for t in _reimp_fallos_tienda.get(tienda, []) if ahora - t < 600]
        return len(_reimp_fallos_tienda[tienda]) >= 20


def _reimp_tienda_fallo(tienda):
    with _reimp_lock:
        _reimp_fallos_tienda.setdefault(tienda, []).append(time.time())


@app.route("/api/etiqueta/<order_id>/descargar")
def api_etiqueta_descargar(order_id):
    if not _oid_ok(order_id):
        return jsonify({"ok": False, "msg": "Número de venta inválido."}), 400
    try:
        with _lock:
            snap = _pv_dict()
        pedido = snap.get(order_id)
        if not pedido and len(order_id) >= 8:
            for k, v in snap.items():
                if k.endswith(order_id[-8:]):
                    pedido = v; order_id = k; break
        if not pedido:
            return _html_error("Pedido no encontrado", f"#{_e(order_id)} no esta en memoria."), 404
        shipping_id = pedido.get("shipping_id","")
        if not shipping_id:
            return _html_error("Sin envio ML","Este pedido no tiene envio asignado."), 400
        at = _cuentas.get(pedido.get("_cuenta","cuenta_0"),{}).get("access_token","")
        if not at:
            return _html_error("Token no disponible","Reconecta la cuenta ML."), 401
        pdf_content = None; last_status = 0
        for rtype in ["pdf2","pdf"]:
            try:
                r = requests.get(f"{ML_API_URL}/shipment_labels",
                                 headers={"Authorization": f"Bearer {at}"},
                                 params={"shipment_ids": shipping_id, "response_type": rtype},
                                 timeout=15)
                last_status = r.status_code
                if r.status_code == 200 and len(r.content) > 200:
                    pdf_content = r.content; break
            except Exception:
                continue
        if pdf_content:
            return Response(pdf_content, status=200, mimetype="application/pdf",
                            headers={"Content-Disposition": f"attachment; filename=etiqueta_{shipping_id}.pdf"})
        return _html_error("Etiqueta no disponible",
                           f"No se pudo obtener la etiqueta #{order_id}. HTTP: {last_status}"), 200
    except Exception as e:
        return _html_error("Error al descargar", _e(str(e)[:200])), 200

# ═══════════════════════════════════════════════════════════════════════════════
# WEBHOOK MERCADOLIBRE
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/webhook/ml", methods=["POST","GET"])
def webhook_ml():
    if request.method == "GET":
        return jsonify({"ok": True, "msg": "Webhook ML activo"}), 200
    try:
        data    = request.get_json(silent=True) or {}
        topic   = data.get("topic", data.get("type",""))
        res_id  = data.get("resource","")
        user_id = str(data.get("user_id",""))
        logger.info(f"[WEBHOOK] topic={topic} resource={res_id} user={user_id}")
        if topic in ("orders_v2","orders"):
            order_id = res_id.strip("/").split("/")[-1]
            threading.Thread(target=_procesar_notificacion_orden,
                             args=(order_id, user_id), daemon=True).start()
        elif topic == "shipments":
            shipment_id = res_id.strip("/").split("/")[-1]
            threading.Thread(target=_procesar_notificacion_shipment,
                             args=(shipment_id, user_id), daemon=True).start()
        return jsonify({"ok": True}), 200
    except Exception as e:
        logger.error(f"[WEBHOOK] Error: {e}")
        return jsonify({"ok": True}), 200


def _procesar_notificacion_orden(order_id, user_id):
    import time as _time
    _time.sleep(2)
    cuenta_id = next((cid for cid, tok in _cuentas.items()
                      if str(tok.get("user_id","")) == str(user_id)), None)
    if not cuenta_id and not user_id and len(_cuentas) == 1:    # sin user_id y una sola tienda
        cuenta_id = list(_cuentas.keys())[0]                    # (un user_id ajeno NUNCA se asigna a una tienda)
    if not cuenta_id:
        return
    at = _cuentas.get(cuenta_id,{}).get("access_token","")
    if not at:
        return
    try:
        r = requests.get(f"{ML_API_URL}/orders/{order_id}",
                         headers={"Authorization": f"Bearer {at}"}, timeout=10)
        if r.status_code != 200:
            return
        order = r.json()
        if order.get("status") not in ("paid",):
            return
        items = []
        for it in order.get("order_items",[]):
            item_data = it.get("item",{})
            var_attrs = item_data.get("variation_attributes",[])
            sku = ""
            for attr in var_attrs:
                if attr.get("name","").lower() in ("sku","seller_sku"):
                    sku = str(attr.get("value_name","")).strip(); break
            if not sku:
                sku = str(item_data.get("seller_sku") or item_data.get("seller_custom_field") or "").strip()
            items.append({"item_id": item_data.get("id",""), "titulo": item_data.get("title",""),
                           "sku": sku.upper() if sku else "",
                           "cantidad": it.get("quantity",1), "unit_price": it.get("unit_price",0)})
        ship    = order.get("shipping") or {}
        ship_id = str(ship.get("id","")) if ship.get("id") else ""
        nick    = _cuentas.get(cuenta_id,{}).get("nickname", cuenta_id)
        pedido  = {
            "order_id": str(order_id), "pack_id": str(order.get("pack_id","")) if order.get("pack_id") else "",
            "fecha": order.get("date_created","")[:10], "fecha_cierre": order.get("date_closed","")[:10],
            # hora completa: el escritorio la compara con el corte del canal (18:00 Flex)
            "fecha_ts": order.get("date_created","") or "",
            "fecha_cierre_ts": order.get("date_closed","") or "",
            "comprador": (order.get("buyer") or {}).get("nickname",""),
            "total": order.get("total_amount",0), "moneda": order.get("currency_id","UYU"),
            "items": items, "shipping_id": ship_id, "logistica": "", "estado_envio": "",
            "impreso": False, "tags": order.get("tags",[]),
            "_cuenta": cuenta_id, "_nickname": nick, "_via_webhook": True,
        }
        estado_reg = _registrar_orden_webhook(cuenta_id, pedido)
        if estado_reg in ("nueva", "existente"):
            logger.info(f"[WEBHOOK] Orden {order_id} agregada ({nick}) — {len(items)} items")
        else:
            logger.info(f"[WEBHOOK] Orden {order_id} ({nick}) {estado_reg}: comparte envío {ship_id} "
                        f"con otra orden del listado")
        if ship_id and estado_reg in ("nueva", "existente"):
            def _fetch_ship_now():
                try:
                    rs = _ml_get_cuenta(f"/shipments/{ship_id}", cuenta_id)
                    if rs and rs.status_code == 200:
                        sd        = rs.json()
                        logistica = (sd.get("logistic") or {}).get("type","") or sd.get("logistic_type","")
                        status    = sd.get("status","")
                        substatus = sd.get("substatus","")
                        try:
                            _uds_ml = sum(int(x.get("quantity") or 0) for x in (sd.get("shipping_items") or []))
                        except Exception:
                            _uds_ml = 0
                        with _lock:
                            p = _pedidos_ml.get(str(order_id))
                            if p is None:     # ya fusionada en otro pedido del mismo envío
                                p = next((q for q in _pedidos_ml.values()
                                          if str(order_id) in (q.get("_orders_agrupadas") or [])), None)
                            if p:
                                p["logistica"] = logistica; p["estado_envio"] = status
                                p["substatus"] = substatus
                                p["tipo"] = _calcular_tipo(logistica, p.get("tags",[]), ship_id)
                                if _uds_ml:
                                    p["unidades_envio"] = _uds_ml
                except Exception as e:
                    logger.debug(f"[WEBHOOK] No se pudo consultar shipment {ship_id}: {e}")
            threading.Thread(target=_fetch_ship_now, daemon=True).start()
    except Exception as e:
        logger.error(f"[WEBHOOK] Error procesando orden {order_id}: {e}")


def _procesar_notificacion_shipment(shipment_id, user_id):
    cuenta_id = next((cid for cid, tok in _cuentas.items()
                      if str(tok.get("user_id","")) == str(user_id)), None)
    if not cuenta_id and not user_id and len(_cuentas) == 1:    # sin user_id y una sola tienda
        cuenta_id = list(_cuentas.keys())[0]                    # (un user_id ajeno NUNCA se asigna a una tienda)
    if not cuenta_id:
        return
    at = _cuentas.get(cuenta_id,{}).get("access_token","")
    if not at:
        return
    try:
        r = requests.get(f"{ML_API_URL}/shipments/{shipment_id}",
                         headers={"Authorization": f"Bearer {at}"}, timeout=10)
        if r.status_code != 200:
            return
        sd       = r.json()
        estado   = sd.get("status","")
        order_id = str(sd.get("order_id",""))
        logistic = sd.get("logistic_type","") or (sd.get("logistic") or {}).get("type","")
        logger.info(f"[WEBHOOK] Shipment {shipment_id} estado={estado} order={order_id}")
        with _lock:
            destino = _pedidos_ml.get(order_id) if order_id else None
            if destino is None:
                # La orden del aviso puede estar fusionada dentro de otro pedido del mismo envío
                destino = next((p for p in _pedidos_ml.values()
                                if p.get("_cuenta") == cuenta_id
                                and str(p.get("shipping_id", "")) == str(shipment_id)), None)
            if destino is not None:
                destino["estado_envio"] = estado
                destino["logistica"]    = logistic
                destino["shipping_id"]  = str(shipment_id)
    except Exception as e:
        logger.error(f"[WEBHOOK] Error procesando shipment {shipment_id}: {e}")

# ═══════════════════════════════════════════════════════════════════════════════
# API CACHE, TOKENS, PICKING
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/etiquetas/descargar-zip")
@requiere_api_key
def api_etiquetas_zip():
    """
    Genera un ZIP con todos los PDFs de etiquetas del canal seleccionado.
    Parámetros: ?canal=flex|colecta|todos
    """
    import zipfile, io, datetime as _dt
    canal_filtro = request.args.get("canal","todos").lower().strip()

    # Leer metadata de todas las etiquetas
    pdfs_incluidos = []
    try:
        for fname in sorted(os.listdir(ETIQUETAS_DIR)):
            if not fname.endswith(".json"):
                continue
            try:
                meta_path = os.path.join(ETIQUETAS_DIR, fname)
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
                canal = meta.get("canal","flex")
                if canal_filtro != "todos" and canal != canal_filtro:
                    continue
                if not _meta_etiqueta_ok(meta):
                    continue
                pdf_path = os.path.join(ETIQUETAS_DIR,
                                        f"{meta['order_id']}.pdf")
                if os.path.exists(pdf_path):
                    pdfs_incluidos.append({
                        "path":     pdf_path,
                        "order_id": meta["order_id"],
                        "canal":    canal,
                        "comprador":meta.get("comprador",""),
                        "ts":       meta.get("ts",""),
                    })
            except Exception:
                continue
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500

    if not pdfs_incluidos:
        return jsonify({"ok": False,
                        "msg": f"No hay etiquetas de {canal_filtro}"}), 404

    # Tope de seguridad — un ZIP gigante hace timeout en el browser
    MAX_PDFS = 200
    if len(pdfs_incluidos) > MAX_PDFS:
        logger.warning(f"[ETIQUETAS-ZIP] {len(pdfs_incluidos)} PDFs → "
                       f"limitando a los {MAX_PDFS} más recientes")
        pdfs_incluidos = sorted(pdfs_incluidos,
                                key=lambda x: x.get("ts",""),
                                reverse=True)[:MAX_PDFS]

    # Generar ZIP en memoria — ZIP_STORED es mucho más rápido que DEFLATED
    # y los PDFs ya vienen comprimidos, no se gana casi nada comprimiendo
    zip_buffer = io.BytesIO()
    _errores = 0
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_STORED) as zf:
        for item in pdfs_incluidos:
            try:
                # Nombre legible y seguro: canal_comprador_orderid.pdf
                comp = re.sub(r'[^A-Za-z0-9_.-]', '_',
                              (item["comprador"] or "sincomprador"))[:20]
                nombre_zip = f"{item['canal']}_{comp}_{item['order_id']}.pdf"
                with open(item["path"], "rb") as f:
                    zf.writestr(nombre_zip, f.read())
            except Exception as _ez:
                _errores += 1
                logger.debug(f"[ETIQUETAS-ZIP] Error con {item.get('order_id')}: {_ez}")

    if _errores:
        logger.warning(f"[ETIQUETAS-ZIP] {_errores} PDFs no se pudieron incluir")

    zip_buffer.seek(0)
    ts_now   = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3))).strftime("%Y-%m-%d_%H%M")
    zip_name = f"etiquetas_{canal_filtro}_{ts_now}.zip"
    logger.info(f"[ETIQUETAS-ZIP] {len(pdfs_incluidos)} PDFs → {zip_name}")

    return Response(
        zip_buffer.read(),
        status=200,
        mimetype="application/zip",
        headers={"Content-Disposition": f"attachment; filename={zip_name}"}
    )


@app.route("/api/etiquetas_cache")
def api_etiquetas_cache():
    with _lock:
        resultado = []; total_kb = 0.0; pdfs_activos = 0
        for oid, data in _etiquetas_cache.items():
            ped = _pedidos_ml.get(oid,{})
            if (ped and not _tn_pedido_ok(ped)) or (not ped and _tn().tid):
                continue
            kb  = round(len(data.get("pdf") or b"") / 1024, 1)
            total_kb += kb
            tiene_pdf = data.get("pdf") is not None
            if tiene_pdf: pdfs_activos += 1
            resultado.append({"order_id": oid, "comprador": ped.get("comprador",""),
                               "shipping_id": data.get("shipping_id",""),
                               "tiene_pdf": tiene_pdf, "tamanio_kb": kb,
                               "guardado_en": data.get("ts","")})
    return jsonify({"ok": True, "total_registros": len(_etiquetas_cache),
                    "pdfs_en_memoria": pdfs_activos, "en_cola_descarga": len(_cola_etiquetas),
                    "memoria_total_kb": round(total_kb,1), "etiquetas": resultado})


@app.route("/api/pedidos/impreso/<order_id>", methods=["GET"])
def chequear_impreso(order_id):
    order_id = str(order_id).strip()
    _tn_exigir_orden(order_id)
    impreso = False; fuente = None; ts = None
    # registro de Logibot por venta, envío (?ship=) y órdenes del grupo (estricto: ve el envío ya impreso
    # aunque se le haya sumado una orden → estado 'grupo_cambio', impreso false)
    _ship_q = str(request.args.get("ship", "") or "").strip()
    if not _oid_ok(_ship_q):
        _ship_q = ""
    reg = _impresa_info(order_id, _ship_q, estricto=True) if _oid_ok(order_id) else None
    _gc = bool(reg and reg.get("estado") == "confirmada" and reg.get("grupo_cambio"))
    ml_printed = False
    with _lock:
        for k in (order_id, str(order_id)):
            p = _pedidos_ml.get(k)
            if p and p.get("impreso"):
                if _solo_etiqueta_descargada(p) and _etiqueta_bajada_por_logibot(
                        order_id, p.get("_orders_agrupadas")):
                    ml_printed = True   # ML dice 'printed' porque se bajó la etiqueta: no prueba que se imprimió
                    continue
                impreso = True; fuente = "pedidos_ml"; ts = p.get("impreso_ts",""); break
        if not impreso and not _tn().tid:
            impresas = _estado.get("etiquetas_impresas",[])
            if order_id in impresas or str(order_id) in impresas:
                impreso = True; fuente = "etiquetas_impresas"
        if not impreso and reg and reg.get("estado") == "confirmada" and not _gc:
            impreso = True; fuente = "logibot"; ts = reg.get("ts")
        if not impreso:
            # lo que avisan las PCs al imprimir (por lote): cuenta aunque el refresco de ML todavía no lo sepa
            for _c, _e in _estados_canal.items():
                if _tn_clave_ok(_c) and str(order_id) in [str(x) for x in (_e.get("etiquetas_impresas") or [])]:
                    impreso = True; fuente = "lote"; break
        if not impreso:
            cache = _etiquetas_cache.get(order_id) or _etiquetas_cache.get(str(order_id))
            if cache and cache.get("impreso"):
                impreso = True; fuente = "etiquetas_cache"; ts = cache.get("impreso_ts","")
    # estado: 'confirmada' (impresa: bloquear) | 'entregada' (el servidor la entregó y no llegó la confirmación:
    # impreso false, solo avisar) | None
    # | 'grupo_cambio' (envío ya impreso al que se le sumó una orden: impreso false, solo con supervisor)
    estado = "confirmada" if impreso else ("grupo_cambio" if _gc else ((reg or {}).get("estado") or None))
    out = {"ok": True, "order_id": order_id, "impreso": impreso, "fuente": fuente, "ts": ts,
           "estado": estado, "hora": _hora_uy(reg.get("ts")) if reg else None,
           "usuario": (reg.get("usuario") or "") if reg else None,
           "shipping_id": (reg.get("ship") or "") if reg else None}
    if _gc and not impreso:
        out["nuevas"] = list(reg.get("grupo_nuevas") or [])
    if ml_printed and not impreso:
        out["ml_printed"] = True
        logger.info(f"[IMPRESO?] #{order_id}: ML la marca 'printed' (etiqueta descargada) y Logibot no la "
                    f"registró impresa → no se bloquea")
    return jsonify(out)


def _solo_etiqueta_descargada(p) -> bool:
    """Flex con substatus 'printed' y sin estado final: ML la pasa a 'printed' apenas se DESCARGA la etiqueta
    (la pre-descarga de Fase 2 lo hace con todo el lote), así que eso solo no prueba que se imprimió."""
    st = str(p.get("estado_envio") or p.get("shipping_status") or "").lower()
    if st in ("shipped", "delivered", "not_delivered", "cancelled"):
        return False
    sub = str(p.get("substatus_ml") or p.get("substatus") or "").lower()
    log = str(p.get("logistica") or "").lower()
    if log in ("self_service", "xd_drop_off", "drop_off"):
        return sub == "printed"
    # Colecta (30/11, alejandro): al bajar la etiqueta ML la pasa a 'printed' y enseguida a 'ready_for_pickup'
    # ("lista para que la retiren"; NO significa que ya la retiraron): tampoco prueba que se imprimió.
    return log == "cross_docking" and sub in ("printed", "ready_for_pickup")


def _etiqueta_bajada_por_logibot(oid, orders=None) -> bool:
    """¿Logibot descargó de ML la etiqueta de esta venta (o de alguna orden de su envío)? Queda en /data/etiquetas."""
    for o in [oid] + list(orders or []):
        o = re.sub(r"[^0-9A-Za-z_-]", "", str(o or ""))
        if o and os.path.exists(os.path.join(ETIQUETAS_DIR, f"{o}.pdf")):
            return True
    return False


def _en_lote_de_otro(oid, ship="", orders=None, usuario="") -> bool:
    """¿La venta está en un lote cargado de esta tienda que NO es del `usuario`? (sin usuario: cualquier lote)"""
    ords = {str(o) for o in (orders or []) if o} | {str(oid or "")}
    ords.discard("")
    ship = str(ship or "")
    suf = (":" + usuario.strip().lower()) if usuario and usuario.strip() else None
    with _lock:
        for c, est in list(_estados_canal.items()):
            if not _tn_clave_ok(c) or (suf and str(c).lower().endswith(suf)):
                continue
            for lp in list((est.get("pedidos") or {}).values()):
                if not isinstance(lp, dict):
                    continue
                lo = set(_impresas_lista(lp.get("_orders"))) | {str(lp.get("_order_id") or "")}
                if (lo & ords) or (ship and str(lp.get("_shipping_id") or "") == ship):
                    return True
    return False


def _etiqueta_descargada_sin_imprimir(p, usuario=None) -> bool:
    """Flex 'printed' en ML solo porque Logibot bajó la etiqueta (pre-descarga de Fase 2) y nadie la imprimió:
    sin registro de impresa y fuera del lote de otro colector (un lote abandonado). Hay que mostrarla pendiente."""
    if not p or not p.get("impreso") or not _solo_etiqueta_descargada(p):
        return False
    oid = str(p.get("order_id") or "")
    ords = list(p.get("_orders_agrupadas") or [])
    if not _etiqueta_bajada_por_logibot(oid, ords):
        return False
    r = _impresa_info(oid, p.get("shipping_id"), ords, resolver=False, log=False)
    if r and r.get("estado") == "confirmada":
        return False
    if usuario is None:
        usuario = _tn().usuario or ""
    return not _en_lote_de_otro(oid, p.get("shipping_id"), ords, usuario)


def _tn_ship_ok(ship) -> bool:
    """¿El envío es de la tienda de la llamada? Por su pedido o por su lote; desconocido: solo primaria."""
    ship = str(ship or "")
    with _lock:
        for p in list(_pedidos_ml.values()):
            if str(p.get("shipping_id") or "") == ship:
                return _tn_pedido_ok(p)
        for c, est in list(_estados_canal.items()):
            for lp in list((est.get("pedidos") or {}).values()):
                if isinstance(lp, dict) and str(lp.get("_shipping_id") or "") == ship:
                    return _tn_clave_ok(c)
    return not _tn().tid


def _registrar_confirmada_de_request(order_id, fuente, clave_lote=None):
    """La PC avisó que imprimió la etiqueta: registro 'confirmada'. Body opcional (4.1.40):
    {shipping_id, orders, lote_id, usuario}; las apps viejas mandan solo canal/usuario/cuenta_id y el
    envío y sus órdenes salen del pedido del lote (lo que se armó) o, si no está en ningún lote, solo la venta."""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            data = {}
        orders = data.get("orders") if isinstance(data.get("orders"), list) else None
        ship_body = str(data.get("shipping_id") or "").strip()
        lote_id = str(data.get("lote_id") or request.headers.get("X-Lote-Id", "") or "")
        ver = str(request.headers.get("X-Client-Version", "") or "")
        usuario = _tn().usuario or str(data.get("usuario") or request.args.get("usuario", "") or "")
        if clave_lote is None and (data.get("usuario") or data.get("canal")):
            try:
                clave_lote = _tn_clave(data.get("usuario", ""), data.get("cuenta_id", ""), data.get("canal", "default"))
            except Exception:
                clave_lote = None
        # solo órdenes y envío de ESTA tienda (de su lista o de sus lotes); lo demás se ignora
        if orders is not None:
            _gl = _grupo_de_lote(order_id, clave_lote) or {}
            _del_lote = set(_gl.get("orders") or [])
            _ign = [str(o) for o in orders if str(o) not in _del_lote and not (_oid_ok(o) and _tn_orden_ok(o))]
            orders = [o for o in orders if str(o) not in _ign]
            if _ign:
                logger.warning(f"[IMPRESAS] #{order_id}: órdenes ignoradas (no son de la tienda) {_ign[:5]}")
        if ship_body and not (_oid_ok(ship_body) and _tn_ship_ok(ship_body)):
            logger.warning(f"[IMPRESAS] #{order_id}: shipping_id {ship_body[:30]!r} ignorado (no es de la tienda)")
            ship_body = ""
        r = _impresas_registrar(order_id, ship=ship_body, orders=orders,
                                estado="confirmada", fuente=fuente, usuario=usuario, lote_id=lote_id, ver=ver,
                                cuenta=str(data.get("cuenta_id") or ""), clave_lote=clave_lote)
        if r:
            logger.info(f"[IMPRESAS] confirmada #{order_id} envío {r.get('ship') or '-'} órdenes {r.get('orders')} "
                        f"por {r.get('usuario') or '-'} lote {r.get('lote_id') or '-'} ver {ver or '-'} ({fuente})")
        return r
    except Exception as e:
        logger.error(f"[IMPRESAS] no se pudo registrar #{order_id}: {e}")
        return None


@app.route("/api/pedidos/marcar_impreso/<order_id>", methods=["POST"])
@requiere_auth
def marcar_impreso(order_id):
    _tn_exigir_orden(order_id)
    _reg = _registrar_confirmada_de_request(order_id, "marcar_impreso")
    _ocultar = _reg is None or _impresa_info(order_id, log=False) is not None
    with _lock:
        if order_id in _pedidos_ml and _ocultar:    # no si el envío tiene órdenes que no se armaron
            _pedidos_ml[order_id]["impreso"] = True
        borrado_kb = 0
        if order_id in _etiquetas_cache:
            pdf_size   = len(_etiquetas_cache[order_id].get("pdf", b""))
            borrado_kb = round(pdf_size / 1024, 1)
            _etiquetas_cache[order_id]["pdf"]        = None
            _etiquetas_cache[order_id]["impreso"]    = True
            _etiquetas_cache[order_id]["impreso_ts"] = _ts()
    logger.info(f"[CACHE] PDF borrado para {order_id} ({borrado_kb} KB liberados)")
    return jsonify({"ok": True, "liberado_kb": borrado_kb})


@app.route("/api/tokens_export")
@requiere_api_key
def api_tokens_export():
    # Devuelve los tokens de Mercado Libre: NO alcanza con la clave de los exe (es pública de hecho).
    # Solo con PLATAFORMA_KEY (variable aparte en el servidor); si no está definida, queda cerrada.
    _pk = os.environ.get("PLATAFORMA_KEY", "").strip()
    _dada = (request.headers.get("X-Plataforma-Clave") or "").strip()
    if not _pk or len(_pk) < 16 or not __import__('hmac').compare_digest(_dada.encode(), _pk.encode()):
        logger.warning(f"[SEGURIDAD] /api/tokens_export denegado ({request.headers.get('X-Forwarded-For', request.remote_addr or '')[:60]})")
        return jsonify({"ok": False, "msg": "Exportar tokens está deshabilitado."}), 403
    if not _cuentas:
        return jsonify({"ok": False, "msg": "No hay cuentas conectadas."}), 400
    tokens_json  = _serializar_cuentas()
    cuentas_info = []
    for cid, tok in [(c, _cuentas[c]) for c in _tn_cuentas()]:
        exp = tok.get("expires_at")
        exp_str = f"vence en {(exp - datetime.now()).total_seconds()/3600:.1f}h"                   if isinstance(exp, datetime) else "desconocido"
        cuentas_info.append({"cuenta_id": cid, "nickname": tok.get("nickname","?"), "expira": exp_str})
    return jsonify({"ok": True, "variable_name": "ML_TOKENS_JSON",
                    "ML_TOKENS_JSON": tokens_json, "cuentas": cuentas_info})


@app.route("/api/token_status")
def api_token_status():
    result = []
    for cid, tok in [(c, _cuentas[c]) for c in _tn_cuentas()]:
        exp = tok.get("expires_at")
        if isinstance(exp, datetime):
            horas = (exp - datetime.now()).total_seconds() / 3600
            estado = f"Vence en {horas:.1f}h" if horas > 0 else "EXPIRADO"
        else:
            estado = "Sin fecha"
        result.append({"cuenta_id": cid, "nickname": tok.get("nickname","?"),
                        "tiene_token": bool(tok.get("access_token")),
                        "tiene_refresh": bool(tok.get("refresh_token")),
                        "token_estado": estado})
    return jsonify({"ok": True, "cuentas": result, "total": len(result), "ts": _ts()})


# ═══════════════════════════════════════════════════════════════════════════════
# API PICKING — sync con app_deposito.py
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/ping")
def ping():
    return jsonify({
        "ok": True, "version": SERVER_VERSION, "ts": _ts(),
        "cargado": any(e.get("cargado") for c, e in _estados_canal.items() if _tn_clave_ok(c)),
        "canales": {c: {"cargado": e.get("cargado",False), "skus": e.get("total_skus",0)}
                    for c, e in _estados_canal.items() if _tn_clave_ok(c)},
        "skus": len(_sku_db) if not _tn().tid else 0, "autenticado": bool(_tn_cuentas()),
        "cuentas": [_cuentas[c].get("nickname","?") for c in _tn_cuentas()],
        "pedidos_ml": len(_pv_values()), "data_dir": DATA_DIR,
        "persistente": DATA_DIR != "/tmp",
    })


@app.route("/api/subir_estado", methods=["POST"])
@requiere_api_key
def subir_estado():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("grupos"), list):
        return jsonify({"ok": False, "msg": "Datos invalidos"}), 400
    canal  = data.get("canal","default")
    clave  = _tn_clave(data.get("usuario",""), data.get("cuenta_id",""), canal)
    est    = _get_estado(clave)
    with _lock:
        nueva_fase = _fase_int(data.get("fase",1))
        import datetime as _dt_est, hashlib as _hl_est, time as _t_lid

        # ── Huella determinística del contenido del lote (sku + req) ──────────
        # Dos lotes con el mismo nº de SKUs pero distinto contenido dan firmas
        # distintas → se detectan como lotes diferentes aunque total_skus coincida.
        try:
            _firma = _hl_est.sha1(repr(sorted(
                (str(it.get("sku","")), int(it.get("req",0) or 0))
                for g in data.get("grupos", [])
                for it in g.get("items", []))).encode()).hexdigest()
        except Exception:
            _firma = ""

        # Detectar si es un lote NUEVO:
        #   · el canal no tenía lote cargado, o
        #   · el desktop mandó un lote_id distinto al guardado, o
        #   · (desktop viejo sin lote_id) cambió la firma de contenido, o
        #   · cambió el conteo total_skus (fallback histórico)
        _lote_id_in = str(data.get("lote_id","") or "")
        es_lote_nuevo = (
            not est.get("cargado")
            or (_lote_id_in and _lote_id_in != est.get("lote_id",""))
            or (not _lote_id_in and _firma and _firma != est.get("_firma_lote",""))
            # El conteo de SKUs solo decide cuando el cliente NO manda lote_id: si
            # manda el mismo id y el lote creció ("➕ Agregar al lote") es el MISMO
            # lote y no se debe borrar lo ya colectado.
            or (not _lote_id_in and est.get("total_skus",0) != data.get("total_skus",0))
        )

        # Copia vieja del MISMO lote (otra ventana u otra PC con el lote de antes de "Agregar al lote"):
        # su contenido es una versión anterior que ya fue reemplazada. Se rechaza entera (grupos, colecta y
        # fase): si no, el lote alterna entre las dos versiones y la copia vieja lo pasa sola a Fase 2.
        _firmas_viejas = est.get("_firmas_previas") if isinstance(est.get("_firmas_previas"), list) else []
        # 4.1.41+: cada ventana de Logibot manda su 'instancia'. Una ventana que ya subió la versión
        # vigente del lote la conoce: si vuelve al contenido anterior es a propósito (p. ej. suspendió
        # justo el pedido que había agregado) y NO se rechaza.
        _inst = str(data.get("instancia") or "")[:64]
        _inst_vig = est.get("_inst_firma") if isinstance(est.get("_inst_firma"), list) else []
        # Mismo usuario en DOS PCs, cada una con SU lote: antes cada subida de la otra PC era "lote NUEVO" y
        # borraba la colecta (las dos se pisaban en bucle y se perdía lo buscado). Desde 4.1.41 un lote_id
        # distinto solo reemplaza al vigente si es un lote RECIÉN GENERADO (lote_nuevo) o una sesión retomada.
        _lid_srv = str(est.get("lote_id") or "")
        if (es_lote_nuevo and _inst and _lote_id_in and data.get("grupos") and _lid_srv
                and _lid_srv != _lote_id_in and est.get("grupos")
                and data.get("lote_nuevo") is not True and data.get("reanudar") is not True):
            logger.warning(f"[LOTE] '{clave}': subida RECHAZADA — lote {_lote_id_in} reemplazado por el lote "
                           f"{_lid_srv} ({est.get('total_skus',0)} SKUs) generado en otra PC con el mismo usuario")
            return jsonify({"ok": False, "lote_desactualizado": True, "motivo": "otro_lote",
                            "lote_id": _lid_srv, "total_skus": est.get("total_skus", 0),
                            "rev": int(est.get("rev", 0) or 0),
                            "msg": "Con este usuario se generó OTRO lote en otra PC. Este lote ya no se sube: "
                                   "seguí en esa PC, o generá un lote nuevo acá (reemplaza al de la otra PC)."})

        # Solo para apps 4.1.41+ (mandan 'instancia'; las viejas ya no pueden abrirse dos veces en la misma
        # PC y, sin instancia, no se distingue la copia vieja de "agregué y suspendí justo eso").
        # Una ventana que RETOMA su sesión guardada (reanudar) tampoco se rechaza: lo suyo es lo real.
        if (not es_lote_nuevo and _lote_id_in and _firma and data.get("grupos")
                and _inst and _inst not in _inst_vig and data.get("reanudar") is not True
                and _firma != est.get("_firma_lote") and _firma in _firmas_viejas
                and _lote_contenido_en(data.get("grupos"), est.get("grupos"))):
            logger.warning(f"[LOTE] '{clave}': subida RECHAZADA — versión vieja del lote {_lote_id_in} "
                           f"({data.get('total_skus',0)} SKUs, fase {data.get('fase')}); el lote vigente tiene "
                           f"{est.get('total_skus',0)} SKUs. ¿Logibot abierto dos veces o en dos PCs?")
            return jsonify({"ok": False, "lote_desactualizado": True, "lote_id": est.get("lote_id", ""),
                            "total_skus": est.get("total_skus", 0), "rev": int(est.get("rev", 0) or 0),
                            "msg": "Este lote se modificó en otra ventana o PC (se agregaron pedidos). "
                                   "Cerrá esta ventana de Logibot y usá la que tiene el lote actualizado."})

        _colecta_in = _colecta_limpia(data.get("colecta"))   # se procesa aparte del update()
        _colecta_antes = dict(est.get("colecta") or {})
        _rev_srv = int(est.get("rev", 0) or 0)
        try:
            _base_rev = int(data["base_rev"]) if data.get("base_rev") is not None else None
        except (TypeError, ValueError, OverflowError):
            _base_rev = None
        # PC con revisión vieja del mismo lote: NO se descarta lo suyo; solo gana el servidor en los
        # SKU que un celular cambió (escanear/deshacer) DESPUÉS de lo que la PC vio (sku_rev > base_rev).
        _stale = (_base_rev is not None and _base_rev < _rev_srv and not es_lote_nuevo
                  and bool(data.get("grupos")))
        # "Agregar al lote": mismo lote_id pero cambió el contenido (firma) -> el lote creció y ya no
        # está completo; fase y completitud se recalculan en vez de quedar fijas.
        _lote_crecio = (not es_lote_nuevo and bool(_firma) and bool(est.get("_firma_lote"))
                        and _firma != est.get("_firma_lote"))
        # Nunca retroceder fase / colecta_completa dentro del mismo lote (salvo que el lote haya crecido)
        if not es_lote_nuevo and not _lote_crecio:
            nueva_fase = max(_fase_int(est.get("fase",1)), nueva_fase)
            _completa_in = bool(data.get("colecta_completa",False)) or bool(est.get("colecta_completa"))
        else:
            _completa_in = data.get("colecta_completa",False)

        est.update({
            "fase": nueva_fase, "grupos": data.get("grupos",[]),
            "total_skus": data.get("total_skus",0), "total_uds": data.get("total_uds",0),
            "colecta_completa": _completa_in,
            "ultima_actualizacion": _ts(), "cargado": True, "canal": canal,
            "operario": data.get("operario","") or est.get("operario",""),
        })

        if es_lote_nuevo and data.get("grupos"):
            # Lote nuevo → arrancar la colecta de cero para que el móvil no
            # muestre como "ya buscado" lo que era del lote previo.
            # Diagnóstico: un lote recién generado NO debería traer colecta. Si la PC mandó
            # alguna, el arrastre nace en la PC; si la tenía el servidor, nace acá.
            _reanuda = data.get("reanudar") is True
            if _colecta_in and not _reanuda:
                logger.warning(f"[ARRASTRE?] '{clave}': la PC subió un lote NUEVO con colecta "
                               f"{dict(list(_colecta_in.items())[:8])} (ignorada)")
            if est.get("colecta"):
                logger.info(f"[LOTE] '{clave}': al abrir el lote nuevo se descartó la colecta anterior del "
                            f"servidor ({len(est.get('colecta') or {})} SKUs)")
            est["colecta"]          = {}
            est["sku_rev"]          = {}
            est["colecta_completa"] = False
            est["inicio_ts"]        = _dt_est.datetime.now().isoformat()
            est["ultimos_scans"]    = []
            est["_colecta_prev"]    = {}
            est["_firma_lote"]      = _firma
            est["_firmas_previas"]  = []
            est["_inst_firma"]      = [_inst] if _inst else []
            est["lote_id"]          = _lote_id_in or f"{clave}_{int(_t_lid.time())}_{_firma[:6]}"
            if _reanuda and _colecta_in and _lote_id_in:
                # La PC RETOMA una sesión guardada (mismo lote_id que ella generó) y el servidor ya no
                # tiene ese lote: su colecta es progreso real, no arrastre de otro lote.
                est["colecta"] = dict(_colecta_in)
                logger.info(f"[LOTE] '{clave}': lote {_lote_id_in} REANUDADO por la PC con "
                            f"{len(_colecta_in)} SKUs ya colectados")
            logger.info(f"[LOTE] '{clave}' (canal={canal}): lote NUEVO "
                        f"(id={est['lote_id']}, firma={_firma[:8]}) — colecta reseteada a 0")
        elif not data.get("grupos"):
            # "Lote vacío": el escritorio terminó el lote. Antes la colecta vieja quedaba en
            # el servidor y el escritorio/celular la mezclaban con el lote siguiente
            # ("ya buscaste este SKU" sin haberlo buscado). Se limpia todo.
            est["colecta"]          = {}
            est["sku_rev"]          = {}
            est["colecta_completa"] = False
            est["ultimos_scans"]    = []
            est["_colecta_prev"]    = {}
            est["_firma_lote"]      = ""
            est["_firmas_previas"]  = []
            est["_inst_firma"]      = []
            est["lote_id"]          = ""
            est["pedidos"]          = {}
            logger.info(f"[LOTE] '{clave}' (canal={canal}): lote vaciado — colecta limpiada")
        else:
            # Mismo lote → fusionar la colecta por MÁXIMO por SKU: nunca bajar
            # contadores (así no se pierde un escaneo hecho en un celular mientras
            # el desktop subía un estado más viejo).
            _prev = _colecta_limpia(est.get("colecta"))
            _skrev = est.get("sku_rev") if isinstance(est.get("sku_rev"), dict) else {}
            _merged = {}
            _gano_srv = []
            for s in set(_prev) | set(_colecta_in):
                pv, iv = int(_prev.get(s, 0) or 0), int(_colecta_in.get(s, 0) or 0)
                try:
                    cambio_srv = _stale and int(_skrev.get(s, 0) or 0) > _base_rev
                except (TypeError, ValueError, OverflowError):
                    cambio_srv = False
                if cambio_srv:
                    _merged[s] = pv           # un celular lo cambió después de lo que vio la PC
                    if iv != pv:
                        _gano_srv.append(s)
                else:
                    _merged[s] = max(pv, iv)  # fusión por MÁXIMO: nunca perder un escaneo
            if _stale:
                logger.info(f"[SYNC] '{clave}': subida con base_rev={_base_rev} < rev={_rev_srv} — "
                            f"fusión por SKU (el servidor gana en {_gano_srv or 'ninguno'})")
            est["colecta"] = {k: v for k, v in _merged.items() if v > 0}
            if _lote_crecio and est.get("_firma_lote"):
                est["_firmas_previas"] = (_firmas_viejas + [est["_firma_lote"]])[-20:]
            if _firma and (not est.get("_firma_lote") or _lote_crecio):
                est["_firma_lote"] = _firma
                est["_inst_firma"] = [_inst] if _inst else []
            elif _inst and _firma and _firma == est.get("_firma_lote") and _inst not in _inst_vig:
                est["_inst_firma"] = (_inst_vig + [_inst])[-10:]
            if _lote_crecio:
                est["colecta_completa"] = _todo_completo(data.get("grupos", []), est["colecta"])
                logger.info(f"[LOTE] '{clave}': el lote creció (Agregar al lote) — completitud recalculada: "
                            f"{est['colecta_completa']}")

        # ── Saneo: la colecta sólo puede contener SKUs presentes en los grupos
        # que se acaban de subir. Mata cualquier arrastre de un lote anterior.
        try:
            _skus_validos = {str(it.get("sku","")) for g in data.get("grupos",[])
                                                    for it in g.get("items",[])}
            if _skus_validos:
                est["colecta"] = {s: q for s, q in est.get("colecta",{}).items()
                                  if str(s) in _skus_validos}
        except Exception as _e_san:
            logger.debug(f"[LOTE] Error saneando colecta: {_e_san}")

        # Registrar últimos escaneos comparando la colecta anterior con la nueva
        try:
            colecta_ant = est.get("_colecta_prev", {})
            colecta_new = est.get("colecta", {}) or {}
            scans = est.get("ultimos_scans", [])
            for sku, qty in colecta_new.items():
                if int(qty) > int(colecta_ant.get(sku, 0)):
                    # Buscar el nombre del SKU en los grupos
                    nombre = sku
                    for g in data.get("grupos", []):
                        for it in g.get("items", []):
                            if it.get("sku") == sku:
                                nombre = it.get("nombre","") or sku
                                break
                    scans.insert(0, {
                        "sku":    sku,
                        "nombre": nombre[:40],
                        "qty":    qty,
                        "ts":     _dt_est.datetime.now(_dt_est.timezone(_dt_est.timedelta(hours=-3))).strftime("%H:%M:%S"),
                    })
            est["ultimos_scans"] = scans[:5]   # solo los últimos 5
            est["_colecta_prev"] = dict(colecta_new)
        except Exception as _e_scan:
            logger.debug(f"[LOTE] Error registrando scans: {_e_scan}")
        if "pedidos" in data and isinstance(data["pedidos"], dict):
            est["pedidos"] = data["pedidos"]
        if nueva_fase == 1 and not _colecta_in:
            est["etiquetas_impresas"] = []
        if es_lote_nuevo or not data.get("grupos") or dict(est.get("colecta") or {}) != _colecta_antes:
            _bump_rev(est)
        _actualizar_sync_estado(clave)
    try:
        _guardar_lotes()
    except Exception as e:
        logger.error(f"[LOTE] Error persistiendo: {e}")
    logger.info(f"[LOTE] '{clave}' (canal={canal}) cargado: {est['total_skus']} SKUs, fase {nueva_fase}")
    _resp = {"ok": True, "canal": canal, "clave": clave,
             "lote_id": est.get("lote_id",""), "rev": int(est.get("rev",0) or 0),
             "msg": f"Canal '{canal}': {est['total_skus']} SKUs"}
    if _stale:
        _resp["stale"] = True
        _resp["colecta"] = dict(est.get("colecta") or {})
        _resp["fase"] = est.get("fase",1)
        _resp["colecta_completa"] = bool(est.get("colecta_completa"))
    return jsonify(_resp)


@app.route("/api/lote-en-vivo")
@requiere_api_key
def api_lote_en_vivo():
    """
    Devuelve el estado del lote activo para el panel del supervisor.
    Incluye progreso, últimos escaneos y tiempo estimado basado en histórico.
    En modo descanso devuelve vacío sin procesar nada (ahorra CPU).
    """
    import datetime as _dt_lv

    # Modo descanso: no hay operación, devolver vacío sin procesar
    if _en_modo_descanso():
        return jsonify({"ok": True, "lotes": [], "descanso": True})

    lotes_activos = []
    for canal, est in list(_estados_canal.items()):
        if not _tn_clave_ok(canal):
            continue
        if not est.get("cargado") or est.get("total_skus", 0) == 0:
            continue

        colecta   = est.get("colecta", {})
        grupos    = est.get("grupos", [])
        fase      = est.get("fase", 1)

        # Contar SKUs completados
        total_skus = 0
        skus_ok    = 0
        faltantes  = []
        for g in grupos:
            for it in g.get("items", []):
                total_skus += 1
                sku = it.get("sku","")
                req = int(it.get("req", 1))
                col = int(colecta.get(sku, 0))
                if col >= req:
                    skus_ok += 1
                else:
                    faltantes.append({
                        "sku":    sku,
                        "nombre": (it.get("nombre","") or sku)[:35],
                        "falta":  req - col,
                    })

        pct = round(skus_ok / total_skus * 100) if total_skus else 0

        # Tiempo transcurrido
        inicio_ts = est.get("inicio_ts", "")
        mins_transcurridos = 0
        if inicio_ts:
            try:
                inicio = _dt_lv.datetime.fromisoformat(inicio_ts)
                mins_transcurridos = int(
                    (_dt_lv.datetime.now() - inicio).total_seconds() // 60)
            except Exception:
                pass

        # ── Tiempo estimado basado en histórico de métricas ──────────────
        est_mins  = 0
        est_fuente = "sin datos"
        try:
            metricas = _cargar_metricas_servidor()
            # Filtrar lotes del mismo canal con datos válidos
            similares = [
                m for m in metricas
                if m.get("canal") == canal
                and m.get("duracion_seg", 0) > 60
                and m.get("n_skus", 0) > 0
            ]
            if similares:
                # Calcular segundos promedio por SKU
                segs_por_sku = [
                    m["duracion_seg"] / m["n_skus"]
                    for m in similares[-20:]   # últimos 20 lotes
                ]
                promedio = sum(segs_por_sku) / len(segs_por_sku)
                est_mins = int((promedio * total_skus) // 60)
                est_fuente = f"basado en {len(similares[-20:])} lotes previos"
        except Exception as _e_est:
            logger.debug(f"[EN-VIVO] Error calculando estimado: {_e_est}")

        lotes_activos.append({
            "canal":              canal,
            "operario":           est.get("operario","") or "—",
            "fase":               fase,
            "total_skus":         total_skus,
            "skus_ok":            skus_ok,
            "pct":                pct,
            "total_uds":          est.get("total_uds", 0),
            "mins_transcurridos": mins_transcurridos,
            "mins_estimados":     est_mins,
            "est_fuente":         est_fuente,
            "ultimos_scans":      est.get("ultimos_scans", [])[:5],
            "faltantes":          faltantes[:8],
            "n_faltantes":        len(faltantes),
            "n_pedidos":          len(est.get("pedidos", {})),
            "ultima_act":         est.get("ultima_actualizacion",""),
        })

    return jsonify({"ok": True, "lotes": lotes_activos})


@app.route("/api/estado")
def get_estado():
    canal = request.args.get("canal","default")
    clave = _tn_clave(request.args.get("usuario",""), request.args.get("cuenta_id",""), canal)
    # Leer no crea lotes: antes cada usuario/canal consultado quedaba en memoria y se guardaba en disco.
    est   = _estados_canal.get((clave or "default").lower().strip()) or _estado_vacio()
    with _lock:
        estado = dict(est)
        if isinstance(estado.get("colecta"), dict):
            estado["colecta"] = dict(estado["colecta"])     # escanear la modifica en paralelo
        _canales_disp = {
            c: {"cargado": e.get("cargado",False), "total_skus": e.get("total_skus",0), "fase": e.get("fase",1)}
            for c, e in list(_estados_canal.items()) if _tn_clave_ok(c)
        }
    estado["rev"] = int(estado.get("rev",0) or 0)
    estado.pop("sku_rev", None)          # interno: no viaja a los clientes
    estado.pop("_firmas_previas", None)   # interno (versiones viejas del lote)
    estado.pop("_inst_firma", None); estado.pop("instancia", None)   # internos
    estado.setdefault("lote_id", "")
    estado["cargado"] = bool(estado.get("cargado",False))
    estado.setdefault("canal", canal)
    estado["canales_disponibles"] = _canales_disp
    return jsonify(estado)


def _pedidos_completos_segun_colecta(canal="default"):
    est      = _get_estado(canal)
    pedidos  = est.get("pedidos",{})
    colecta  = dict(est.get("colecta",{}))
    impresas = set(est.get("etiquetas_impresas",[]))
    disponible = {str(s).upper(): int(c) for s, c in colecta.items()}
    resultado  = []
    for oid in sorted(pedidos.keys()):
        ped   = pedidos[oid]
        items = ped.get("items",[])
        if not items: continue
        completo = all(disponible.get(str(it.get("sku","")).upper(),0) >= int(it.get("req", it.get("cantidad",1)))
                       for it in items)
        if completo:
            for it in items:
                s = str(it.get("sku","")).upper()
                need = int(it.get("req", it.get("cantidad",1)))
                disponible[s] = disponible.get(s,0) - need
            resultado.append({"order_id": oid, "comprador": ped.get("comprador",""),
                               "shipping_id": ped.get("shipping_id",""),
                               "_cuenta": ped.get("_cuenta","cuenta_0"),
                               "items": items, "recien_completado": oid not in impresas})
    return resultado


@app.route("/api/fase2/pedidos-completos", methods=["GET"])
def fase2_pedidos_completos():
    canal = request.args.get("canal","default")
    clave = _tn_clave(request.args.get("usuario",""), request.args.get("cuenta_id",""), canal)
    est   = _get_estado(clave)
    with _lock:
        completos = _pedidos_completos_segun_colecta(clave)
        fase      = est.get("fase",1)
        impresas  = list(est.get("etiquetas_impresas",[]))
    return jsonify({"ok": True, "fase": fase, "completos": completos, "ya_impresas": impresas})


@app.route("/api/fase2/marcar-impresa/<order_id>", methods=["POST"])
def fase2_marcar_impresa(order_id):
    data  = request.get_json(silent=True) or {}
    canal = data.get("canal", request.args.get("canal","default"))
    clave = _tn_clave(
        data.get("usuario", request.args.get("usuario","")),
        data.get("cuenta_id", request.args.get("cuenta_id","")),
        canal)
    est   = _get_estado(clave)
    nuevo_estado = "idle"
    _tn_exigir_orden(order_id)
    _reg = _registrar_confirmada_de_request(order_id, "fase2", clave)
    _ocultar = _reg is None or _impresa_info(order_id, log=False) is not None
    with _lock:
        if order_id not in est.get("etiquetas_impresas",[]):
            est.setdefault("etiquetas_impresas",[]).append(order_id)
        if order_id in _pedidos_ml and _ocultar:    # no si el envío tiene órdenes que no se armaron
            _pedidos_ml[order_id]["impreso"] = True
        _actualizar_sync_estado(clave)
        nuevo_estado = _sync_estado_canal.get(clave,"idle")
        if nuevo_estado == "casi_listo":
            logger.info(f"[SYNC] '{clave}' casi_listo — reactivando consultas ML")
        try:
            _guardar_lotes()
        except Exception:
            pass
    return jsonify({"ok": True, "order_id": order_id, "sync_estado": nuevo_estado})


@app.route("/api/escanear", methods=["POST"])
def escanear():
    data  = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("sku",""), (str, int)):
        return jsonify({"ok": False, "msg": "Datos invalidos"}), 400
    _crudo = str(data.get("sku",""))
    sku   = _sku_canon(_crudo)
    canal = data.get("canal","default")
    clave = _tn_clave(data.get("usuario",""), data.get("cuenta_id",""), canal)
    est   = _estados_canal.get((clave or "default").lower().strip()) or _estado_vacio()   # sin lote: no crear baldes
    if not sku:
        return jsonify({"ok": False, "msg": "SKU vacio"})
    with _lock:
        if not est["cargado"]:
            return jsonify({"ok": False, "msg": f"No hay lote cargado en '{clave}'"})
        colecta  = est["colecta"]
        _items = [it for g in est["grupos"] for it in g.get("items",[])]
        sku_info = (next((it for it in _items if it["sku"] == sku), None)
                    or next((it for it in _items if _sku_canon(it["sku"]) == sku), None))
        if not sku_info:
            try:
                _pista = sorted({it["sku"] for it in _items if _sku_alnum(it["sku"]) == _sku_alnum(_crudo)})
                logger.warning(f"[SCAN?] '{clave}': la lectora envió {_crudo!r} y no está en el lote"
                               + (f" — en la venta figura {_pista} (la lectora cambió símbolos o espacios)" if _pista else ""))
            except Exception:
                pass
            _vis = f" (la lectora envió {_crudo.strip()!r})" if re.search(r"[^0-9A-Za-z]", _crudo.strip()) else ""
            return jsonify({"ok": False, "tipo": "no_encontrado", "msg": f"'{sku}' no esta en ningun pedido{_vis}"})
        sku = sku_info["sku"]          # el SKU exactamente como está en la venta
        req = sku_info["req"]
        col = colecta.get(sku,0)
        if col >= req:
            try:
                _ini = est.get("inicio_ts") or ""
                if _ini:
                    import datetime as _dt_arr
                    _seg = (_dt_arr.datetime.now() - _dt_arr.datetime.fromisoformat(_ini)).total_seconds()
                    if 0 <= _seg < 90:
                        logger.warning(f"[ARRASTRE?] '{clave}': '{sku}' ya figura completo ({col}/{req}) a "
                                       f"los {int(_seg)} s de abrir el lote {est.get('lote_id','')}")
            except Exception:
                pass
            return jsonify({"ok": True, "tipo": "ya_completo",
                            "lote_id": est.get("lote_id",""), "rev": int(est.get("rev",0) or 0),
                            "msg": f"'{sku}' ya completo ({req}/{req})", "collected": col, "req": req})
        colecta[sku] = col + 1
        _bump_rev(est)
        _marcar_sku_rev(est, sku)
        est["ultima_actualizacion"] = _ts()
        todo = all(colecta.get(it["sku"],0) >= it["req"] for g in est["grupos"] for it in g["items"])
        est["colecta_completa"] = todo
        if todo and _fase_int(est.get("fase",1)) == 1:
            est["fase"] = 2
            logger.info(f"[FASE] '{clave}' (canal={canal}): Colecta completa -> Fase 2")
        nuevo = colecta[sku]
        _rev_out, _lote_out = est["rev"], est.get("lote_id","")
        try:
            _guardar_lotes()
        except Exception:
            pass
    return jsonify({"ok": True, "tipo": "completo" if nuevo >= req else "parcial",
                    "lote_id": _lote_out, "rev": _rev_out,
                    "sku": sku, "nombre": sku_info.get("nombre",""),
                    "pasillo": sku_info.get("pasillo",""), "estanteria": sku_info.get("estanteria",""),
                    "collected": nuevo, "req": req, "todo_completo": todo,
                    "msg": f"ok {nuevo}/{req}" if nuevo >= req else f"{nuevo}/{req}"})


@app.route("/api/reset_sku", methods=["POST"])
def reset_sku():
    data  = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("sku",""), (str, int)):
        return jsonify({"ok": False, "msg": "Datos invalidos"}), 400
    sku   = _sku_canon(data.get("sku",""))
    canal = data.get("canal","default")
    clave = _tn_clave(data.get("usuario",""), data.get("cuenta_id",""), canal)
    est   = _estados_canal.get((clave or "default").lower().strip()) or _estado_vacio()   # sin lote: no crear baldes
    with _lock:
        col = est["colecta"]
        sku = sku if sku in col else next((k for k in col if _sku_canon(k) == sku), sku)
        if sku in col and col[sku] > 0:
            col[sku] -= 1
            if col[sku] == 0: del col[sku]
            est["colecta_completa"] = False
            est["ultima_actualizacion"] = _ts()
            _bump_rev(est)
            _marcar_sku_rev(est, sku)
            try:
                _guardar_lotes()
            except Exception:
                pass
            return jsonify({"ok": True, "msg": f"Deshecho: {sku}",
                            "lote_id": est.get("lote_id",""), "rev": est["rev"]})
        _rev_out = int(est.get("rev",0) or 0)
    return jsonify({"ok": False, "msg": "Nada que deshacer",
                    "lote_id": est.get("lote_id",""), "rev": _rev_out})


@app.route("/api/limpiar", methods=["POST"])
@requiere_api_key
def limpiar():
    data  = request.get_json(silent=True) or {}
    canal = data.get("canal") or request.args.get("canal") or "default"
    clave = _tn_clave(
        data.get("usuario", request.args.get("usuario","")),
        data.get("cuenta_id", request.args.get("cuenta_id","")),
        canal)
    est   = _get_estado(clave)
    with _lock:
        est.update({"grupos":[],"colecta":{},"colecta_completa":False,
                    "cargado":False,"total_skus":0,"total_uds":0,
                    "ultimos_scans":[],"_colecta_prev":{},"inicio_ts":"",
                    "lote_id":"","_firma_lote":"","etiquetas_impresas":[],"sku_rev":{},
                    "ultima_actualizacion":_ts()})
        _bump_rev(est)
        _actualizar_sync_estado(clave)
    try:
        _guardar_lotes()
    except Exception as e:
        logger.error(f"[LOTE] Error persistiendo limpiar: {e}")
    logger.info(f"[LOTE] '{clave}' (canal={canal}) limpiado")
    return jsonify({"ok": True, "canal": canal, "clave": clave})

# ═══════════════════════════════════════════════════════════════════════════════
# API BASE DE SKUs
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/skus")
@requiere_auth
def api_skus_list():
    q = request.args.get("q","").strip().upper()
    if q:
        resultado = {k: v for k, v in _sku_db.items()
                     if q in k or q in v.get("nombre","").upper() or q in v.get("pasillo","").upper()}
    else:
        resultado = _sku_db
    return jsonify({"ok": True, "skus": resultado, "total": len(_sku_db)})


@app.route("/api/skus", methods=["POST"])
@requiere_auth
def api_sku_guardar():
    data = request.get_json(force=True)
    sku  = str(data.get("sku","")).strip().upper()
    if not sku:
        return jsonify({"ok": False, "msg": "SKU vacio"}), 400
    nombre     = str(data.get("nombre","")).strip()
    pasillo    = str(data.get("pasillo","")).strip()
    estanteria = str(data.get("estanteria","")).strip()
    if not nombre:
        return jsonify({"ok": False, "msg": "Nombre obligatorio"}), 400
    with _lock:
        _sku_db[sku] = {"nombre": nombre, "pasillo": pasillo, "estanteria": estanteria}
    return jsonify({"ok": True, "sku": sku, "msg": f"SKU '{sku}' guardado"})


@app.route("/api/skus/<sku>", methods=["DELETE"])
@requiere_auth
def api_sku_eliminar(sku):
    sku = sku.strip().upper()
    with _lock:
        if sku in _sku_db:
            del _sku_db[sku]
            return jsonify({"ok": True, "msg": f"'{sku}' eliminado"})
    return jsonify({"ok": False, "msg": "SKU no encontrado"}), 404


@app.route("/api/skus/importar", methods=["POST"])
@requiere_auth
def api_skus_importar():
    data   = request.get_json(force=True)
    nuevos = data.get("skus",{})
    if not isinstance(nuevos, dict):
        return jsonify({"ok": False, "msg": "Formato invalido"}), 400
    agregados = 0
    with _lock:
        for sku, info in nuevos.items():
            k = sku.strip().upper()
            if k and k not in _sku_db:
                _sku_db[k] = {"nombre": str(info.get("nombre","")).strip(),
                               "pasillo": str(info.get("pasillo","")).strip(),
                               "estanteria": str(info.get("estanteria","")).strip()}
                agregados += 1
    return jsonify({"ok": True, "agregados": agregados, "total": len(_sku_db),
                    "msg": f"{agregados} SKUs agregados ({len(_sku_db)} en total)"})


@app.route("/api/skus/exportar")
@requiere_auth
def api_skus_exportar():
    return app.response_class(
        response=json.dumps(_sku_db, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=skus_db.json"})


@app.route("/api/skus/limpiar_todo", methods=["POST"])
@requiere_auth
def api_skus_limpiar():
    with _lock:
        _sku_db.clear()
    return jsonify({"ok": True, "msg": "BD de SKUs limpiada"})


# ═══════════════════════════════════════════════════════════════════════════════
# API IMAGEN SKU
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/imagen-sku/<path:sku>")
def api_imagen_sku(sku):
    from urllib.parse import unquote
    sku = unquote(str(sku)).strip().upper()
    if not sku:
        return jsonify({"ok": False, "existe": False, "sku": sku, "imagen_url": None}), 400
    try:
        # item_id puede venir directo desde la app (más rápido y confiable)
        item_id_param = request.args.get("item_id","").strip()
        item_id = None; nombre_local = None; cuenta_id = _tn().tid or "cuenta_0"

        if item_id_param:
            # La app ya sabe el item_id — usarlo directo sin buscar en memoria
            item_id = item_id_param
            # Buscar la cuenta que tenga token válido para este item
            with _lock:
                for oid, ped in _pv_items():
                    for it in ped.get("items",[]):
                        if str(it.get("item_id","")) == item_id:
                            cuenta_id = ped.get("_cuenta","cuenta_0")
                            break
        else:
            # Buscar el item_id a partir del SKU en la memoria del servidor
            with _lock:
                for canal_name, canal_est in _estados_canal.items():
                    if not _tn_clave_ok(canal_name):
                        continue
                    for oid, ped in canal_est.get("pedidos",{}).items():
                        for item in ped.get("items",[]):
                            if str(item.get("sku","")).strip().upper() == sku:
                                item_id = item.get("item_id","")
                                nombre_local = item.get("nombre","")
                                cuenta_id = ped.get("_cuenta","cuenta_0")
                                if item_id: break
                        if item_id: break
                    if item_id: break
                if not item_id:
                    for canal_name, canal_est in _estados_canal.items():
                        if not _tn_clave_ok(canal_name):
                            continue
                        for grupo in canal_est.get("grupos",[]):
                            for item in grupo.get("items",[]):
                                if item.get("sku","").upper() == sku:
                                    item_id = item.get("item_id","")
                                    nombre_local = item.get("nombre","")
                                    if item_id: break
                            if item_id: break
                        if item_id: break
                if not item_id:
                    for oid, ped in _pv_items():
                        for it in ped.get("items",[]):
                            if str(it.get("sku","")).upper() == sku and it.get("item_id"):
                                item_id = it["item_id"]
                                cuenta_id = ped.get("_cuenta","cuenta_0")
                                break
                        if item_id: break

        if not item_id:
            return jsonify({"ok": True, "existe": False, "sku": sku, "imagen_url": None}), 200

        r_item = None
        for cid in [cuenta_id] + [c for c in _tn_cuentas() if c != cuenta_id]:
            try: _token_valido_cuenta(cid)
            except Exception: pass
            at = _cuentas.get(cid,{}).get("access_token","")
            if not at: continue
            try:
                r_item = requests.get(f"{ML_API_URL}/items/{item_id}",
                                      headers={"Authorization": f"Bearer {at}"}, timeout=10)
                if r_item.status_code == 200: break
            except Exception:
                continue

        if r_item is None or r_item.status_code != 200:
            return jsonify({"ok": True, "existe": False, "sku": sku, "imagen_url": None}), 200

        item_data  = r_item.json()
        titulo     = item_data.get("title", nombre_local or sku)
        precio     = item_data.get("price",0)
        disponible = item_data.get("available_quantity",0)

        def _https(u):
            if not u: return ""
            return u.replace("http://","https://") if u.startswith("http://") else u

        imagen_url = ""
        pictures   = item_data.get("pictures",[])
        if pictures:
            pic = pictures[0]
            imagen_url = _https(pic.get("secure_url") or pic.get("url") or "")
        if not imagen_url:
            imagen_url = _https(item_data.get("secure_thumbnail") or item_data.get("thumbnail") or "")
        if not imagen_url:
            return jsonify({"ok": True, "existe": True, "sku": sku, "item_id": item_id,
                            "titulo": titulo[:100], "imagen_url": None}), 200

        return jsonify({"ok": True, "existe": True, "sku": sku, "item_id": item_id,
                        "titulo": titulo[:100], "imagen_url": imagen_url,
                        "precio": precio, "disponible": disponible,
                        "ml_url": f"https://articulo.mercadolibre.com.uy/{item_id}"}), 200
    except requests.Timeout:
        return jsonify({"ok": True, "existe": False, "sku": sku, "imagen_url": None,
                        "msg": "Timeout descargando desde MercadoLibre"}), 200
    except Exception as e:
        logger.error(f"[IMAGEN-SKU] Error para {sku}: {e}")
        return jsonify({"ok": True, "existe": False, "sku": sku, "imagen_url": None,
                        "msg": f"Error interno: {str(e)[:100]}"}), 200


@app.route("/api/diag-imagen/<sku>")
def api_diag_imagen(sku):
    sku = str(sku).strip().upper()
    diag = {"sku": sku, "pasos": []}
    def paso(nombre, ok, detalle=""):
        diag["pasos"].append({"paso": nombre, "ok": ok, "detalle": str(detalle)[:300]})
    with _lock:
        cargado = bool(_estado.get("cargado"))
        n_grupos  = len(_estado.get("grupos",[]))
        n_pedidos = len(_estado.get("pedidos",{}))
    paso("lote_cargado", cargado, f"grupos={n_grupos}, pedidos={n_pedidos}")
    item_id = None; cuenta_id = "cuenta_0"; origen = None
    with _lock:
        for oid, ped in _estado.get("pedidos",{}).items():
            for item in ped.get("items",[]):
                if str(item.get("sku","")).strip().upper() == sku:
                    item_id = item.get("item_id",""); cuenta_id = ped.get("_cuenta","cuenta_0")
                    origen = "pedidos"; break
            if item_id: break
        if not item_id:
            for grupo in _estado.get("grupos",[]):
                for item in grupo.get("items",[]):
                    if str(item.get("sku","")).strip().upper() == sku:
                        item_id = item.get("item_id",""); origen = "grupos"; break
                if item_id: break
    paso("sku_en_lote", bool(item_id), f"item_id={item_id or '(vacio)'}, origen={origen}")
    if not item_id:
        diag["conclusion"] = "El SKU no tiene item_id en el lote. Regenera el lote."
        return jsonify(diag), 200
    cuentas_con_token = [c for c, t in _cuentas.items() if t.get("access_token")]
    paso("cuentas_con_token", bool(cuentas_con_token), f"cuentas={cuentas_con_token}")
    if not cuentas_con_token:
        diag["conclusion"] = "No hay cuentas ML con token. Reconecta MercadoLibre."
        return jsonify(diag), 200
    item_data = None
    for cid in [cuenta_id] + [c for c in _cuentas.keys() if c != cuenta_id]:
        try: _token_valido_cuenta(cid)
        except Exception: pass
        at = _cuentas.get(cid,{}).get("access_token","")
        if not at: continue
        try:
            r = requests.get(f"{ML_API_URL}/items/{item_id}",
                             headers={"Authorization": f"Bearer {at}"}, timeout=10)
            paso(f"ml_items_{cid}", r.status_code == 200, f"status={r.status_code}")
            if r.status_code == 200: item_data = r.json(); break
        except Exception as e:
            paso(f"ml_items_{cid}", False, f"excepcion: {e}")
    if not item_data:
        diag["conclusion"] = "ML rechazo la llamada a /items/{id}."
        return jsonify(diag), 200
    pics  = item_data.get("pictures",[])
    thumb = item_data.get("secure_thumbnail") or item_data.get("thumbnail")
    img   = (pics[0].get("secure_url") or pics[0].get("url") or "") if pics else (thumb or "")
    paso("imagen_extraida", bool(img), f"n_pictures={len(pics)}, url={img[:120]}")
    diag["resultado"] = {"titulo": item_data.get("title",""), "imagen_url": img,
                          "precio": item_data.get("price",0),
                          "disponible": item_data.get("available_quantity",0)}
    diag["conclusion"] = "OK Todo correcto" if img else "El item existe pero no tiene imagenes en ML."
    return jsonify(diag), 200

# ═══════════════════════════════════════════════════════════════════════════════
# STARTUP + FRONTEND + ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════


# ── Descarga automatica de etiquetas ─────────────────────────────────────────

def _descargar_etiqueta_bg(order_id, reintentos=3):
    """
    Descarga el PDF de una etiqueta en background y lo guarda en cache.
    Se llama automaticamente al recibir una nueva venta via webhook ML.
    """
    import time as _time
    for intento in range(reintentos):
        try:
            with _lock:
                pedido = _pedidos_ml.get(order_id)
            if not pedido:
                logger.debug(f"[ETIQUETA] Pedido {order_id} no encontrado, esperando...")
                _time.sleep(5)
                continue
            shipping_id = pedido.get("shipping_id","")
            if not shipping_id:
                logger.debug(f"[ETIQUETA] Pedido {order_id} sin shipping_id, esperando...")
                _time.sleep(8)
                continue
            cuenta_id = pedido.get("_cuenta", "cuenta_0")
            at = _cuentas.get(cuenta_id, {}).get("access_token","")
            if not at:
                logger.warning(f"[ETIQUETA] Sin token para {cuenta_id}")
                if order_id in _cola_etiquetas:
                    _cola_etiquetas.remove(order_id)
                return
            r_ship = requests.get(
                f"{ML_API_URL}/shipments/{shipping_id}",
                headers={"Authorization": f"Bearer {at}"},
                timeout=10)
            if r_ship.status_code != 200:
                logger.debug(f"[ETIQUETA] No se pudo obtener shipment {shipping_id}: {r_ship.status_code}")
                _time.sleep(10)
                continue
            ship_data  = r_ship.json()
            estado     = ship_data.get("status","")
            substatus  = ship_data.get("substatus","")
            logistic   = ship_data.get("logistic_type","") or \
                         (ship_data.get("logistic") or {}).get("type","")
            with _lock:
                if order_id in _pedidos_ml:
                    _pedidos_ml[order_id]["logistica"]    = logistic
                    _pedidos_ml[order_id]["estado_envio"] = estado
            if estado not in ("ready_to_ship", "handling", "pending", ""):
                logger.debug(f"[ETIQUETA] Pedido {order_id} en estado '{estado}' — no disponible")
                if estado in ("delivered", "shipped", "cancelled", "not_delivered"):
                    return
                _time.sleep(15)
                continue
            pdf_content = None
            for rtype in ["pdf2", "pdf"]:
                r = requests.get(
                    f"{ML_API_URL}/shipment_labels",
                    headers={"Authorization": f"Bearer {at}"},
                    params={"shipment_ids": shipping_id, "response_type": rtype},
                    timeout=15)
                if r.status_code == 200 and len(r.content) > 500:
                    pdf_content = r.content
                    logger.info(f"[ETIQUETA] PDF descargado para {order_id} ({len(pdf_content)} bytes)")
                    break
            if pdf_content:
                with _lock:
                    _etiquetas_cache[order_id] = {
                        "pdf":         pdf_content,
                        "shipping_id": shipping_id,
                        "logistica":   logistic,
                        "estado":      estado,
                        "ts":          _ts(),
                        "intentos":    intento + 1,
                    }
                if order_id in _cola_etiquetas:
                    _cola_etiquetas.remove(order_id)
                return
            logger.debug(f"[ETIQUETA] Intento {intento+1}/{reintentos} fallido para {order_id}")
            _time.sleep(20 * (intento + 1))
        except Exception as e:
            logger.debug(f"[ETIQUETA] Error en intento {intento+1} para {order_id}: {e}")
            _time.sleep(10)
    logger.warning(f"[ETIQUETA] No se pudo descargar etiqueta para {order_id} despues de {reintentos} intentos")


def _encolar_descarga_etiqueta(order_id):
    """Encola la descarga de una etiqueta en un thread separado."""
    if order_id not in _etiquetas_cache and order_id not in _cola_etiquetas:
        _cola_etiquetas.append(order_id)
        threading.Thread(
            target=_descargar_etiqueta_bg,
            args=(order_id,),
            daemon=True).start()
        logger.debug(f"[ETIQUETA] Encolada descarga para {order_id}")


def _descargar_etiquetas_lote(order_ids):
    """Descarga etiquetas de multiples pedidos en paralelo (max 5 simultaneos)."""
    from concurrent.futures import ThreadPoolExecutor
    ids_sin_cache = [oid for oid in order_ids if oid not in _etiquetas_cache]
    if not ids_sin_cache:
        return
    logger.info(f"[ETIQUETA] Descargando {len(ids_sin_cache)} etiquetas en paralelo...")
    with ThreadPoolExecutor(max_workers=5) as ex:
        ex.map(_descargar_etiqueta_bg, ids_sin_cache)


def api_diag_pedidos():
    """Diagnostico: lista cada pedido con su logistica y tipo calculado."""
    with _lock:
        pedidos = _pv_values()
    detalle    = []
    contadores = {"flex":0,"colecta":0,"me1":0,"full":0,"desconocido":0,"sin_logistica":0}
    for p in pedidos:
        log       = p.get("logistica","")
        tipo_calc = _calcular_tipo(log, p.get("tags",[]), p.get("shipping_id",""))
        if not log:
            contadores["sin_logistica"] += 1
        contadores[tipo_calc] = contadores.get(tipo_calc, 0) + 1
        detalle.append({
            "order_id":       str(p.get("order_id","")),
            "nick":           p.get("nickname",""),
            "logistica":      log or "(vacio)",
            "tipo_guardado":  p.get("tipo",""),
            "tipo_calculado": tipo_calc,
            "shipping_id":    p.get("shipping_id",""),
            "estado":         p.get("estado_envio",""),
            "impreso":        p.get("impreso", False),
        })
    return jsonify({"total": len(pedidos), "contadores": contadores, "pedidos": detalle})


# ── HTML del login del panel admin ────────────────────────────────────────────
_PANEL_LOGIN_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Logibot — Ingresar</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;display:grid;grid-template-columns:minmax(280px,5fr) 7fr}
.franja{background:var(--accent);color:#fff;padding:clamp(28px,5vw,64px);display:flex;flex-direction:column;
  justify-content:space-between;gap:40px}
.franja .marca{font-size:clamp(44px,7vw,88px);font-weight:800;letter-spacing:-.045em;line-height:.9}
.franja p{max-width:30ch;font-size:17px;line-height:1.5;color:#DCE5F0}
.franja small{color:#AFC0E0;font-size:13px}
.lado{display:flex;align-items:center;justify-content:center;padding:32px 20px}
form{width:100%;max-width:360px}
form h1{font-size:30px !important;margin-bottom:6px}
form .ayuda{color:var(--text-2);margin-bottom:26px;font-size:15px}
label{display:block;font-weight:600;margin:16px 0 6px}
input{width:100%;padding:13px 14px;border-radius:10px;font-size:16px;outline:none}
.btn{margin-top:26px;width:100%;padding:14px;border:none;font-size:16px;font-weight:700;cursor:pointer}
.err{margin-top:16px;background:var(--danger-soft);color:var(--danger-hover);border-radius:10px;
  padding:11px 14px;font-size:14px;display:none}
.err.show{display:block}
@media (max-width:720px){body{grid-template-columns:1fr}.franja{gap:14px}.franja p{display:none}}
</style>""" + _HEAD_PANEL + """
</head>
<body>
<section class="franja">
  <div class="marca">Logibot</div>
  <p>Usuarios, estadísticas del depósito, etiquetas y facturas de Mercado Libre, en un solo lugar.</p>
  <small>Acceso para supervisores y administradores</small>
</section>
<main class="lado">
  <form method="POST" action="/admin/usuarios">
    <h1>Ingresar</h1>
    <p class="ayuda">Con tu usuario de supervisor.</p>
    <label for="u">Usuario</label>
    <input id="u" type="text" name="usuario" autocomplete="username" required autofocus>
    <label for="c">Clave</label>
    <input id="c" type="password" name="clave" autocomplete="current-password" required>
    <button type="submit" class="btn">Ingresar</button>
    <div class="err {% if error %}show{% endif %}" role="alert">{{ error }}</div>
  </form>
</main>
</body>
</html>"""


@app.route("/admin")
def admin_redirect():
    """Redirige /admin a /admin/usuarios."""
    return redirect("/admin/usuarios")


@app.route("/admin/logout")
def admin_logout():
    """Cierra la sesión del panel admin."""
    session.pop("admin_panel_usuario", None)
    session.pop("admin_panel_rol", None)
    session.pop("admin_panel_cuenta_id", None)
    session.pop("admin_panel_login", None)
    return redirect("/admin/usuarios")


@app.route("/admin/usuarios", methods=["GET","POST"])
def admin_usuarios_panel():
    """
    Panel web para gestionar usuarios.
    Acceso: /admin/usuarios (muestra formulario de login)
    Login via POST con usuario + clave de rol supervisor.
    La key NO va en la URL — se valida contra los usuarios del sistema.
    """
    # ── Formulario de login ────────────────────────────────────────────────────
    # GET sin sesion → mostrar pantalla de login
    usuario_panel = session.get("admin_panel_usuario")
    if not usuario_panel:
        if request.method == "POST":
            u = request.form.get("usuario","").strip().lower()
            c = request.form.get("clave","").strip()
            if _login_bloqueado(_login_ip(), u):
                return render_template_string(_PANEL_LOGIN_HTML,
                    error="Demasiados intentos. Esperá unos minutos."), 429
            resultado = _verificar_credenciales(u, c)
            _tid_login = _tienda_de_cuenta((resultado or {}).get("cuenta_id"))
            if resultado and _tid_login and (_tiendas.get(_tid_login) or {}).get("estado") == "suspendida":
                return render_template_string(_PANEL_LOGIN_HTML,
                    error="La tienda está suspendida. Contactá al administrador.")
            # Panel accesible para admin y supervisor
            if resultado and resultado.get("rol") in ("supervisor", "admin"):
                session["admin_panel_usuario"]  = resultado.get("nombre", u)
                session["admin_panel_rol"]       = resultado.get("rol","supervisor")
                session["admin_panel_cuenta_id"] = resultado.get("cuenta_id","todas")
                session["admin_panel_login"]     = u
                logger.info(f"[ADMIN-PANEL] Login OK: {u} "
                            f"(rol={resultado.get('rol')} "
                            f"cuenta={resultado.get('cuenta_id')})")
                if _tid_login and _plan_de(_tid_login) == "facturacion":
                    return redirect("/facturacion")         # plan solo facturación: su pantalla
            else:
                logger.warning(f"[ADMIN-PANEL] Login fallido: {u}")
                _login_fallo(_login_ip(), u)
                return render_template_string(_PANEL_LOGIN_HTML,
                    error="Usuario o clave incorrectos, o no tenés permiso de supervisor/admin.")
        else:
            return render_template_string(_PANEL_LOGIN_HTML, error="")

    key            = _clave_para_panel(_tn_de_sesion())
    if not key:
        return "Servidor no configurado (PICKING_API_KEY vacío)", 503

    rol_sesion    = session.get("admin_panel_rol",      "supervisor")
    cuenta_sesion = session.get("admin_panel_cuenta_id","todas")
    es_admin      = (rol_sesion == "admin")

    # Supervisor solo ve usuarios de su tienda
    # Admin ve todos
    if es_admin and str(cuenta_sesion).lower() == "todas":
        usuarios_visibles = list(_usuarios)             # admin de la plataforma
    elif es_admin:                                       # admin de una tienda
        _tid_s = _tienda_de_cuenta(cuenta_sesion)
        usuarios_visibles = [u for u in _usuarios
                             if _tienda_de_cuenta(u.get("cuenta_id")) == _tid_s
                             and str(u.get("cuenta_id", "")).lower() != "todas"]
    else:
        usuarios_visibles = [u for u in _usuarios
                             if u.get("cuenta_id","") == cuenta_sesion]

    usuarios_html = ""
    for u in usuarios_visibles:
        rol = u.get("rol","operario")
        if rol == "admin":
            rol_color = "var(--warning)"; rol_emoji = "👑"; rol_label = "Admin"
        elif rol == "supervisor":
            rol_color = "var(--success)"; rol_emoji = "🏢"; rol_label = "Supervisor"
        else:
            rol_color = "var(--accent)"; rol_emoji = "👤"; rol_label = "Operario"

        # El supervisor no puede eliminar otros supervisores ni admins
        puede_editar   = es_admin or rol == "operario"
        puede_eliminar = es_admin or rol == "operario"
        uname_safe = u.get("usuario","")
        # Todo texto de usuario que se incrusta en el CÓDIGO de esta plantilla
        # (armada por concatenación) va escapado por _esc_tpl: sin eso, un
        # nombre como {{ ... }} se evaluaba como Jinja en el servidor.
        uname_js = _esc_tpl(json.dumps(uname_safe))

        btn_editar = (
            f"<button onclick=\"editar({uname_js})\" "
            "style='background:var(--info);color:white;border:none;"
            "padding:4px 10px;border-radius:6px;cursor:pointer;"
            "font-size:12px;margin-right:6px'>"
            "✏ Clave</button>"
        ) if puede_editar else ""

        if puede_eliminar:
            btn_eliminar = (
                f"<button onclick=\"eliminar({uname_js})\" "
                "style='background:var(--danger);color:white;border:none;"
                "padding:4px 12px;border-radius:6px;cursor:pointer;"
                "font-size:12px'>"
                "Eliminar</button>")
        else:
            btn_eliminar = "<span style='color:var(--border);font-size:11px'>—</span>"

        usuarios_html += f"""<tr>
          <td>{_esc_tpl(u.get('nombre',''))}</td>
          <td><code>{_esc_tpl(u.get('usuario',''))}</code></td>
          <td><code>{_esc_tpl(u.get('cuenta_id',''))}</code></td>
          <td><span style='color:{rol_color};font-weight:700'>{rol_emoji} {rol_label}</span></td>
          <td>{btn_editar}{btn_eliminar}</td></tr>"""

    nombre_admin = session.get("admin_panel_usuario", "Admin")

    return render_template_string("""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Logibot — Usuarios</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);padding:32px 20px}
h1{color:var(--accent);margin-bottom:4px}
.sub{color:var(--text-2);font-size:13px;margin-bottom:28px}
table{width:100%;border-collapse:collapse;background:var(--surface);border-radius:12px;
  overflow:hidden;margin-bottom:32px}
th{background:var(--accent-soft);padding:12px 16px;text-align:left;font-size:13px;
  color:var(--accent);font-weight:700}
td{padding:11px 16px;font-size:13px;border-bottom:1px solid var(--border)}
tr:last-child td{border-bottom:none}
tr:hover td{background:var(--accent-soft)}
code{background:var(--bg);padding:2px 6px;border-radius:4px;font-size:12px;color:var(--success)}
.card{background:var(--surface);border-radius:12px;padding:24px;max-width:520px}
.card h2{color:var(--text);font-size:16px;margin-bottom:16px}
label{display:block;color:var(--text-2);font-size:12px;margin-bottom:4px;margin-top:12px}
input,select{width:100%;padding:9px 12px;background:var(--bg);border:1px solid var(--border);
  color:var(--text);border-radius:8px;font-size:14px}
input:focus,select:focus{outline:none;border-color:var(--accent)}
.btn{margin-top:16px;width:100%;padding:11px;background:var(--accent);color:white;
  border:none;border-radius:8px;font-size:14px;font-weight:700;cursor:pointer}
.btn:hover{background:var(--colecta)}
#msg{margin-top:12px;font-size:13px;min-height:20px}
.ok{color:var(--success)}.err{color:var(--danger)}
</style>""" + _HEAD_PANEL + """</head><body>
""" + _barra_panel("usuarios") + """
<div class="topbar" style="display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap">
  <h1 style="margin:0">Usuarios</h1>
  <div style="display:flex;align-items:center;gap:14px">
    <span style="color:var(--text-2);font-size:14px">
      {% if "admin" in nombre_admin %}👑{% else %}🏢{% endif %}
      {{ nombre_admin }}
    </span>
    <a href="/estadisticas" id="bell-btn" class="bell-btn" title="Alertas sin stock">
      🔔
      <span id="bell-badge" class="bell-badge">0</span>
    </a>
  </div>
</div>
<p class="sub">Usuarios que pueden iniciar sesion en la app de escritorio.</p>
<div style="background:var(--accent-soft);border-radius:8px;padding:10px 14px;
     margin-bottom:20px;font-size:12px;color:var(--accent);line-height:1.8">
  👑 <b>Admin</b> — acceso total, puede agregar cuentas MercadoLibre<br>
  🏢 <b>Supervisor</b> — ve Inicio + estadísticas + Config, <b>no</b> puede agregar cuentas ML<br>
  👤 <b>Operario</b> — solo Pedidos ML y Picking/Packing de su tienda
</div>
<table><thead><tr>
  <th>Nombre</th><th>Usuario</th><th>cuenta_id ML</th>
  <th>Rol</th><th>Acciones</th>
</tr></thead><tbody>""" + usuarios_html + """</tbody></table>
<div class="card">
  <h2>Agregar usuario</h2>
  <label>Nombre visible</label>
  <input id="f-nombre" placeholder="Ej: Nombre y apellido">
  <label>Usuario (para el login)</label>
  <input id="f-usuario" placeholder="Ej: juan">
  <label>Clave</label>
  <input id="f-clave" type="password" placeholder="Minimo 4 caracteres">
  <label>cuenta_id ML</label>
  {% if es_admin %}
  <input id="f-cuenta" placeholder="Ej: cuenta_0 o cuenta_2 o todas">
  <small style="color:var(--text-3);font-size:11px">
    Ver /api/cuentas para los cuenta_id disponibles
  </small>
  {% else %}
  <input id="f-cuenta" value="{{ cuenta_sesion }}"
         readonly style="opacity:.6;cursor:not-allowed">
  <small style="color:var(--text-3);font-size:11px">
    Los operarios que agregues quedarán asignados a tu tienda automáticamente.
  </small>
  {% endif %}
  <label>Rol</label>
  <select id="f-rol">
    {% if plan_fact %}
    <option value="supervisor">🏢 Supervisor — usa Facturación</option>
    {% else %}
    <option value="operario">👤 Operario — solo Pedidos ML y Picking</option>
    {% endif %}
    {% if es_admin and not plan_fact %}
    <option value="supervisor">🏢 Supervisor de tienda — ve Inicio + Config</option>
    <option value="admin">👑 Admin — acceso total</option>
    {% endif %}
  </select>
  <button class="btn" onclick="crear()">Crear usuario</button>
  <div id="msg"></div>
</div>
<script>
const KEY = '""" + key + """';
const BASE = window.location.origin;
async function crear() {
  const msg = document.getElementById('msg');
  const body = {
    nombre:    document.getElementById('f-nombre').value.trim(),
    usuario:   document.getElementById('f-usuario').value.trim().toLowerCase(),
    clave:     document.getElementById('f-clave').value.trim(),
    cuenta_id: document.getElementById('f-cuenta').value.trim(),
    rol:       document.getElementById('f-rol').value,
  };
  if (!body.usuario || !body.clave || !body.cuenta_id) {
    msg.textContent='Completa usuario, clave y cuenta_id.';
    msg.className='err'; return;
  }
  try {
    const r = await fetch(BASE+'/api/auth/usuarios', {
      method:'POST',
      headers:{
        'Content-Type':'application/json',
        'X-API-Key':KEY,
        'X-Panel-Rol': '{{ "admin" if es_admin else "supervisor" }}',
        'X-Panel-Cuenta': '{{ cuenta_sesion }}'
      },
      body:JSON.stringify(body)
    });
    const d = await r.json();
    if (d.ok) { msg.textContent='OK: '+d.msg; msg.className='ok';
      setTimeout(()=>location.reload(),1200);
    } else { msg.textContent='Error: '+d.msg; msg.className='err'; }
  } catch(e) { msg.textContent='Error: '+e; msg.className='err'; }
}
async function eliminar(usuario) {
  if (!confirm('Eliminar usuario '+usuario+'?')) return;
  try {
    const r = await fetch(BASE+'/api/auth/usuarios/'+usuario,{
      method:'DELETE',
      headers:{
        'X-API-Key':KEY,
        'X-Panel-Rol': '{{ "admin" if es_admin else "supervisor" }}',
        'X-Panel-Cuenta': '{{ cuenta_sesion }}'
      }
    });
    const d = await r.json();
    if (d.ok) location.reload(); else alert('Error: '+d.msg);
  } catch(e) { alert('Error: '+e); }
}

async function editar(usuario, nombre_actual) {
  const nueva_clave = prompt('Nueva clave para ' + usuario + ' (mínimo 4 caracteres):');
  if (!nueva_clave) return;
  if (nueva_clave.length < 4) { alert('La clave debe tener al menos 4 caracteres'); return; }
  try {
    const r = await fetch(BASE+'/api/auth/usuarios/'+usuario+'/clave', {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': KEY,
        'X-Panel-Rol': '{{ "admin" if es_admin else "supervisor" }}',
        'X-Panel-Cuenta': '{{ cuenta_sesion }}'
      },
      body: JSON.stringify({ clave: nueva_clave })
    });
    const d = await r.json();
    if (d.ok) alert('✅ Clave actualizada para ' + usuario);
    else alert('Error: ' + d.msg);
  } catch(e) { alert('Error: ' + e); }
}
</script>

<style>
.bell-btn{position:relative;background:var(--surface);border:none;border-radius:8px;
  padding:7px 12px;cursor:pointer;color:var(--text-2);font-size:16px;
  transition:background .2s;text-decoration:none;display:inline-flex;
  align-items:center;gap:4px}
.bell-btn:hover{background:var(--border);color:var(--text)}
.bell-badge{position:absolute;top:-4px;right:-4px;background:var(--danger);
  color:white;border-radius:10px;font-size:10px;font-weight:800;
  min-width:18px;height:18px;display:flex;align-items:center;
  justify-content:center;padding:0 4px;display:none}
</style>
<script>
(function(){
  const K=""" + json.dumps(_clave_para_panel(_tn_de_sesion())) + """;   // la campana consulta alertas con la clave de su tienda
  const B=window.location.origin;
  let _ac=null;
  function beep(){
    try{
      if(!_ac)_ac=new(window.AudioContext||window.webkitAudioContext)();
      [440,550,660].forEach((f,i)=>{
        const o=_ac.createOscillator(),g=_ac.createGain();
        o.connect(g);g.connect(_ac.destination);o.frequency.value=f;o.type='sine';
        const t=_ac.currentTime+i*0.18;
        g.gain.setValueAtTime(0.4,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.15);
        o.start(t);o.stop(t+0.15);
      });
    }catch(e){}
  }
  let _prev=0;
  async function pollBell(){
    try{
      const r=await fetch(B+'/api/alertas/sin-stock',{headers:{'X-API-Key':K}});
      const d=await r.json();
      const nl=d.no_leidas||0;
      const badge=document.getElementById('bell-badge');
      const btn=document.getElementById('bell-btn');
      if(badge){
        if(nl>0){
          badge.textContent=nl;badge.style.display='flex';
          if(btn)btn.style.color='var(--danger)';
        } else {
          badge.style.display='none';
          if(btn)btn.style.color='';
        }
      }
      if(nl>_prev&&_prev>=0)beep();
      _prev=nl;
    }catch(e){}
  }
  document.addEventListener('DOMContentLoaded',()=>{
    pollBell();
    setInterval(pollBell,15000);
    document.addEventListener('click',()=>{
      if(!_ac)_ac=new(window.AudioContext||window.webkitAudioContext)();
    },{once:true});
  });
})();
</script>
</script></body></html>""", nombre_admin=nombre_admin,
                              es_admin=es_admin,
                              cuenta_sesion=cuenta_sesion,
                              plan_fact=_plan_de(_tienda_de_cuenta(cuenta_sesion)) == "facturacion")



# ═══════════════════════════════════════════════════════════════════════════════
# MÉTRICAS — recibe y sirve datos del logibot_dashboard.py
# ═══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
# CONFIG APP — Excel, etiqueta, código supervisor
# ══════════════════════════════════════════════════════════════════════════════

def _cargar_config_app(primaria: bool = False) -> dict:
    """Carga la configuración de la app (config_app.json). Cada tienda nueva tiene
    la suya; primaria=True fuerza la de la tienda primaria (marca por defecto)."""
    try:
        _ruta = CONFIG_APP_PATH if primaria else _tpath(CONFIG_APP_PATH)
        if os.path.exists(_ruta):
            with open(_ruta, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"[CONFIG-APP] Error cargando: {e}")
    return {}


def _guardar_config_app(data: dict):
    """Persiste la configuración en /data/config_app.json."""
    try:
        with open(_tpath(CONFIG_APP_PATH), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"[CONFIG-APP] Error guardando: {e}")


@app.route("/api/config-app", methods=["GET"])
@requiere_api_key
def api_config_app_get():
    """Devuelve la configuración de la app."""
    cfg = _cargar_config_app()
    # No devolver logo en base64 (puede ser grande) — solo metadata
    cfg_safe = {k: v for k, v in cfg.items()
                if k not in ("etiqueta_logo_b64", "tienda_logo_b64")}
    return jsonify({"ok": True, "config": cfg_safe})


@app.route("/api/config-app", methods=["POST"])
@requiere_api_key
def api_config_app_post():
    """Guarda la configuración de la app."""
    data = request.get_json(silent=True) or {}
    cfg  = _cargar_config_app()
    if _tn().tid:       # la marca de una tienda nueva solo la cambia el admin de la plataforma
        data = {k: v for k, v in data.items() if not k.startswith("tienda_")}
    # Actualizar campos permitidos
    campos = [
        "codigo_supervisor",
        "etiqueta_logo_b64", "etiqueta_logo_ext",
        "etiqueta_logo_pos", "etiqueta_logo_size",
        "etiqueta_texto",    "etiqueta_texto_pos",
        "excel_cache",       "excel_ts",
        "tienda_nombre", "tienda_subtitulo",
        "tienda_logo_b64", "tienda_logo_ext",
    ]
    for campo in campos:
        if campo in data:
            cfg[campo] = data[campo]
    if "tienda_logo_b64" in data:
        cfg["tienda_logo_ts"] = str(int(time.time()))
    _guardar_config_app(cfg)
    logger.info(f"[CONFIG-APP] Actualizado: {[k for k in data if k in campos]}")
    return jsonify({"ok": True, "msg": "Configuración guardada"})


@app.route("/api/config-app/excel", methods=["POST"])
@requiere_api_key
def api_config_app_excel():
    """
    Recibe el Excel de pasillos en base64 y lo almacena en Railway.
    La app lo descargará al generar cada lote.
    """
    import base64, io
    data     = request.get_json(silent=True) or {}
    b64      = data.get("excel_b64","")
    filename = data.get("filename","planilla.xlsx")
    if not b64:
        return jsonify({"ok": False, "msg": "Falta excel_b64"}), 400
    try:
        excel_bytes = base64.b64decode(b64)
        # Guardar en /data/
        excel_path = _tpath(os.path.join(DATA_DIR, "planilla_pasillos.xlsx"))
        with open(excel_path, "wb") as f:
            f.write(excel_bytes)
        cfg = _cargar_config_app()
        cfg["excel_filename"] = filename
        cfg["excel_ts"]       = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")   # con segundos: la app la baja solo si cambió
        cfg["excel_size"]     = len(excel_bytes)
        _guardar_config_app(cfg)
        logger.info(f"[CONFIG-APP] Excel subido: {filename} ({len(excel_bytes)//1024} KB)")
        return jsonify({"ok": True, "msg": f"Excel '{filename}' guardado",
                        "size_kb": len(excel_bytes)//1024,
                        "ts": cfg["excel_ts"]})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/config-app/excel/archivo", methods=["GET"])
@requiere_api_key
def api_config_app_excel_archivo():
    """La planilla tal cual (sin base64). La app 4.1.33+ manda ?ts= con la que ya tiene:
    si es la misma responde 304 y no viaja nada."""
    from urllib.parse import quote as _q
    from flask import send_file
    excel_path = _tpath(os.path.join(DATA_DIR, "planilla_pasillos.xlsx"))
    if not os.path.exists(excel_path):
        return jsonify({"ok": False, "msg": "No hay Excel subido aún"}), 404
    cfg = _cargar_config_app()
    ts  = cfg.get("excel_ts", "")
    if ts and request.args.get("ts", "") == ts:
        return "", 304
    resp = send_file(excel_path, conditional=False,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["X-Excel-Ts"]       = _q(ts)
    resp.headers["X-Excel-Filename"] = _q(cfg.get("excel_filename", "planilla.xlsx"))
    return resp


@app.route("/api/config-app/excel", methods=["GET"])
@requiere_api_key
def api_config_app_excel_get():
    """Devuelve el Excel en base64 para que la app lo descargue."""
    import base64
    excel_path = _tpath(os.path.join(DATA_DIR, "planilla_pasillos.xlsx"))
    if not os.path.exists(excel_path):
        return jsonify({"ok": False, "msg": "No hay Excel subido aún"}), 404
    try:
        with open(excel_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        cfg = _cargar_config_app()
        return jsonify({"ok": True, "excel_b64": b64,
                        "filename": cfg.get("excel_filename","planilla.xlsx"),
                        "ts": cfg.get("excel_ts","")})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
# FACTURAS — un supervisor sube PDFs de CFE (de a una o en lote) en /facturacion y cada
# una se carga en la venta de ML del mes elegido cuyo NOMBRE y MONTO coinciden. Si hay
# duda, queda pendiente hasta que el supervisor responde. "Modo prueba" hace todo menos
# subir a ML.
# ══════════════════════════════════════════════════════════════════════════════
import facturas_cfe as _fcfe

_FACT_MAX_REG     = 2000
_FACT_MAX_BILLING = 5000
_FACT_MAX_PEDIDO  = 60 * 1024 * 1024   # un lote en una sola llamada (la página manda de a uno)
_fact_locks       = {}                 # tienda -> Lock: un lote de una tienda no frena a las otras
_fact_locks_mx    = threading.Lock()
_fact_ventas_mem  = {}                 # (cuenta_id, mes) -> (ts, packs) — 10 min, para no rebajar todo en cada PDF
_FACT_MESES       = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                     "setiembre", "octubre", "noviembre", "diciembre"]


def _fact_lock():
    with _fact_locks_mx:
        return _fact_locks.setdefault(_tn().tid, threading.Lock())


def _fact_ahora(fmt="%Y-%m-%d %H:%M:%S"):
    return _hora_uruguay().strftime(fmt)


def _fact_mes(valor=None):
    """Mes en el que se buscan las ventas: '2026-05'. Vacío → mes actual (hora de Uruguay).
    Inválido, anterior a 2020 o futuro → None."""
    actual = _fact_ahora("%Y-%m")
    v = str(valor or "").strip() or actual
    m = re.fullmatch(r"(\d{4})-(\d{2})", v)
    if not m or not 1 <= int(m.group(2)) <= 12 or not "2020-01" <= v <= actual:
        return None
    return v


def _fact_mes_texto(mes):
    y, m = str(mes).split("-")
    return f"{_FACT_MESES[int(m) - 1]} {y}"


def _fact_rango_mes(mes):
    """Del 1 al último día del mes, en hora de Uruguay."""
    y, m = map(int, mes.split("-"))
    ultimo = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return f"{mes}-01T00:00:00.000-03:00", f"{mes}-{ultimo:02d}T23:59:59.999-03:00"


def _fact_nombre_archivo(nombre):
    """Nombre seguro para mostrar y para mandar a ML: sin carpetas ni caracteres raros, termina en .pdf."""
    base = os.path.basename(str(nombre or "").replace("\\", "/"))
    base = re.sub(r"[^\w.-]+", "_", base)[:80].strip("._") or "factura"
    return base if base.lower().endswith(".pdf") else base + ".pdf"


def _fact_ruta(nombre):
    return _tpath(os.path.join(DATA_DIR, nombre))


def _fact_registro() -> dict:
    try:
        with open(_fact_ruta("facturas_registro.json"), encoding="utf-8") as f:
            reg = json.load(f)
            if isinstance(reg.get("facturas"), dict):
                return reg
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"[FACTURAS] Error leyendo registro: {e}")
    return {"facturas": {}}


def _fact_guardar(reg: dict):
    fs = reg["facturas"]
    sobran = len(fs) - _FACT_MAX_REG
    if sobran > 0:      # nunca se recortan dudas pendientes ni subidas (son las que frenan repeticiones)
        viejas = sorted((k for k, e in fs.items() if e.get("estado") not in ("duda", "subida")),
                        key=lambda k: fs[k].get("ts", ""))
        for k in viejas[:sobran]:
            _fact_borrar_pdf(fs.pop(k))
    _escribir_atomico(_fact_ruta("facturas_registro.json"), json.dumps(reg))


def _fact_pdf_path(sha):
    d = _fact_ruta("facturas_pdf")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, re.sub(r"[^0-9a-f]", "", sha) + ".pdf")


def _fact_leer_pdf(entrada):
    try:
        with open(_fact_pdf_path(entrada.get("sha256", "")), "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _fact_borrar_pdf(entrada):
    try:
        os.remove(_fact_pdf_path(entrada.get("sha256", "")))
    except Exception:
        pass


def _fact_modo_prueba() -> bool:
    return bool(_cargar_config_app().get("facturas_modo_prueba", True))


def _ml_req_cuenta(metodo, ruta, cuenta_id, timeout=15, **kw):
    """POST/DELETE a ML con el token de la cuenta, con el mismo manejo de sesión que _ml_get_cuenta.
    Un POST no se reintenta solo (Retry de urllib3 no reintenta POST): nunca sube dos veces."""
    at = _cuentas.get(cuenta_id, {}).get("access_token", "")
    try:
        return _get_session(cuenta_id).request(metodo, ML_API_URL + ruta, timeout=timeout,
                                               headers={"Authorization": f"Bearer {at}"}, **kw)
    except Exception as e:
        if "Cannot assign" in str(e) or "Connection" in str(e):
            _ml_sessions.pop(cuenta_id, None)
        raise


def _fact_ventas(cuenta_id, mes):
    """Ventas pagadas del mes elegido ('2026-05') agrupadas por pack (no toca la caché del picking).
    None si Mercado Libre no respondió: un resultado incompleto no se guarda ni se usa."""
    ahora = time.time()
    for k in [k for k, (ts, _) in list(_fact_ventas_mem.items()) if ahora - ts >= 600]:
        _fact_ventas_mem.pop(k, None)
    if (cuenta_id, mes) in _fact_ventas_mem:
        return _fact_ventas_mem[(cuenta_id, mes)][1]
    uid = _cuentas.get(cuenta_id, {}).get("user_id")
    if not uid or not _token_valido_cuenta(cuenta_id):
        return None
    desde, hasta = _fact_rango_mes(mes)
    ordenes, offset = [], 0
    while True:
        if offset >= 10000:
            logger.warning(f"[FACTURAS] {cuenta_id}: más de 10000 órdenes en {mes}, se usan las primeras")
            break
        try:
            r = _ml_get_cuenta("/orders/search", cuenta_id, params={
                "seller": uid, "order.status": "paid",
                "order.date_created.from": desde, "order.date_created.to": hasta,
                "offset": offset, "limit": 50, "sort": "date_desc"})
        except Exception as e:
            logger.warning(f"[FACTURAS] /orders/search {cuenta_id}: {e}")
            return None
        if r.status_code != 200:
            logger.warning(f"[FACTURAS] /orders/search {cuenta_id} → {r.status_code}")
            return None
        data = r.json()
        res = data.get("results", [])
        ordenes += res
        offset += 50
        if not res or offset >= data.get("paging", {}).get("total", 0):
            break
    packs = _fcfe.agrupar_packs(ordenes, cuenta_id)
    _fact_ventas_mem[(cuenta_id, mes)] = (time.time(), packs)
    logger.info(f"[FACTURAS] {cuenta_id}: {len(ordenes)} órdenes / {len(packs)} ventas en {mes}")
    return packs


def _fact_cuentas_conectadas() -> list:
    return [c for c in _tn_cuentas() if _cuentas.get(c, {}).get("access_token")]


def _fact_todas_las_ventas(mes):
    """Ventas del mes de todas las cuentas de la tienda; None si alguna no se pudo consultar."""
    packs = []
    for cid in _fact_cuentas_conectadas():
        v = _fact_ventas(cid, mes)
        if v is None:
            return None
        packs += v
    return packs


def _fact_nombres_billing(cuenta_id, order_id) -> list:
    """Nombre que el comprador puso para facturar (+ el de su cuenta). Cacheado en disco."""
    ruta = _fact_ruta("facturas_billing_cache.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    oid = str(order_id)
    if oid in cache:
        return cache[oid]
    noms = []
    try:
        r = _ml_get_cuenta(f"/orders/{oid}", cuenta_id)
        if r.status_code != 200:
            return []
        b = r.json().get("buyer") or {}
        if b.get("first_name") or b.get("last_name"):
            noms.append({"nombre": b.get("first_name") or "", "apellido": b.get("last_name") or ""})
        bid = (b.get("billing_info") or {}).get("id")
        if bid:
            r2 = _ml_get_cuenta(f"/orders/billing-info/{ML_SITE_ID}/{bid}", cuenta_id)
            if r2.status_code == 200:
                bi = (r2.json().get("buyer") or {}).get("billing_info") or {}
                if bi.get("name") or bi.get("last_name"):
                    noms.append({"nombre": bi.get("name") or "", "apellido": bi.get("last_name") or ""})
        else:      # formato viejo de ML: /orders/{id}/billing_info con additional_info
            r3 = _ml_get_cuenta(f"/orders/{oid}/billing_info", cuenta_id)
            if r3.status_code == 200:
                adic = {a.get("type"): a.get("value") for a in
                        ((r3.json().get("billing_info") or {}).get("additional_info") or [])}
                if adic.get("BUSINESS_NAME"):
                    noms.append({"nombre": adic["BUSINESS_NAME"], "apellido": ""})
                elif adic.get("FIRST_NAME") or adic.get("LAST_NAME"):
                    noms.append({"nombre": adic.get("FIRST_NAME") or "", "apellido": adic.get("LAST_NAME") or ""})
    except Exception as e:
        logger.warning(f"[FACTURAS] billing_info {oid}: {e}")
        return noms
    cache[oid] = noms
    for k in list(cache)[:max(0, len(cache) - _FACT_MAX_BILLING)]:     # se van las más viejas
        cache.pop(k, None)
    try:
        _escribir_atomico(ruta, json.dumps(cache))
    except Exception:
        pass
    return noms


def _fact_pack_tiene_factura(cuenta_id, pack_id):
    """True/False según ML; None si no se pudo saber."""
    try:
        r = _ml_get_cuenta(f"/packs/{pack_id}/fiscal_documents", cuenta_id)
    except Exception:
        return None
    if r.status_code == 404:
        return False
    if r.status_code == 200:
        return bool((r.json() or {}).get("fiscal_documents"))
    return None


def _fact_completar_nombres(factura, packs):
    """Pide el nombre de facturación solo de las ventas con el mismo monto (pocas llamadas a ML)."""
    for p in [p for p in packs if _fcfe.monto_coincide(factura, p)][:30]:
        if not p.get("_billing"):
            for n in _fact_nombres_billing(p["cuenta"], p["order_ids"][0]):
                if n not in p["nombres"]:
                    p["nombres"].append(n)
            p["_billing"] = True


def _fact_ocupados(reg, modo_prueba) -> set:
    estados = {"subida"} | ({"simulada"} if modo_prueba else set())
    return {e.get("pack_id") for e in reg["facturas"].values()
            if e.get("estado") in estados and e.get("pack_id")}


def _fact_subir(entrada, pack, pdf, modo_prueba) -> str:
    """Sube el PDF al pack. Devuelve 'ok' | 'ocupado' | 'error' y deja el estado en la entrada."""
    pid, cid = str(pack["pack_id"]), pack.get("cuenta") or ""
    if not _tn_cuenta_ok(cid):
        entrada.update(estado="error", motivo="Venta de otra tienda")
        return "error"
    if not _token_valido_cuenta(cid):
        entrada.update(estado="error", motivo="La cuenta de Mercado Libre de esa venta no está conectada")
        return "error"
    if _fact_pack_tiene_factura(cid, pid) is True:
        return "ocupado"
    venta = _fcfe.resumen_pack(pack)
    if modo_prueba:
        entrada.update(estado="simulada", pack_id=pid, cuenta=cid, venta=venta,
                       motivo=f"Modo prueba: se subiría a la venta {pid}")
        return "ok"
    try:
        r = _ml_req_cuenta("POST", f"/packs/{pid}/fiscal_documents", cid, timeout=30,
                           files={"fiscal_document": (_fact_nombre_archivo(entrada.get("archivo")),
                                                      pdf, "application/pdf")})
    except requests.RequestException as e:
        # No se sabe si ML la guardó: queda anotada la venta. Al volver a subirla, si esa venta ya
        # tiene factura en ML pasa a duda (nunca se carga sola en otra venta del mismo comprador).
        logger.warning(f"[FACTURAS] POST fiscal_documents {pid}: {e}")
        entrada.update(estado="error", pack_id=pid, cuenta=cid, venta=venta,
                       motivo=f"Mercado Libre no respondió al cargarla en la venta {pid}: "
                              f"revisá esa venta antes de volver a subirla")
        return "error"
    if r.status_code in (200, 201):
        try:
            ids = r.json().get("ids") or []
        except Exception:
            ids = []
        entrada.update(estado="subida", pack_id=pid, cuenta=cid, venta=venta, fiscal_document_ids=ids,
                       subida_ts=_fact_ahora("%Y-%m-%d %H:%M"))
        _fact_borrar_pdf(entrada)
        logger.info(f"[FACTURAS] {entrada['clave']} subida a pack {pid} ({cid})")
        return "ok"
    if r.status_code == 409:
        return "ocupado"
    try:
        msg = r.json().get("message") or r.text[:200]
    except Exception:
        msg = r.text[:200]
    logger.warning(f"[FACTURAS] POST fiscal_documents {pid} → {r.status_code}: {msg}")
    entrada.update(estado="error", pack_id=pid, cuenta=cid, venta=venta,
                   motivo=f"Mercado Libre rechazó la factura ({r.status_code}): {msg}")
    return "error"


def _fact_motivo_ocupada(pid):
    return f"La venta que coincide (#{pid}) ya tiene una factura cargada en Mercado Libre"


def _fact_procesar(archivo, pdf, mes) -> dict:
    """Lee una factura, busca su venta entre las del mes elegido y la sube sola si nombre y monto
    coinciden; si no, deja una duda."""
    archivo = _fact_nombre_archivo(archivo)
    ahora = _fact_ahora()
    if len(pdf) > _fcfe.TAMANO_MAX_PDF:
        return {"archivo": archivo, "estado": "error", "ts": ahora,
                "motivo": "El PDF pesa más de 1 MB (Mercado Libre no lo acepta)"}
    if b"%PDF" not in pdf[:1024]:
        return {"archivo": archivo, "estado": "error", "ts": ahora, "motivo": "El archivo no es un PDF"}
    f = _fcfe.leer_cfe(pdf)
    with _fact_lock():
        reg = _fact_registro()
        modo = _fact_modo_prueba()
        prev = reg["facturas"].get(f["clave"])
        if prev and prev.get("estado") == "subida":
            return {**prev, "repetida": True,
                    "motivo": f"Esta factura ya estaba subida a la venta {prev.get('pack_id')}"}
        if prev and prev.get("estado") == "duda" and prev.get("mes") == mes:
            return {**prev, "repetida": True}      # con otro mes se vuelve a buscar
        entrada = {"clave": f["clave"], "sha256": f["sha256"], "archivo": archivo, "ts": ahora,
                   "factura": {k: f.get(k) for k in ("tipo", "serie", "numero", "nombre", "total",
                                                     "moneda", "fecha")},
                   "mes": mes, "candidatas": [], "pack_id": "", "cuenta": ""}
        if f.get("error"):
            entrada.update(estado="error", motivo=f["error"])
        elif not _fact_cuentas_conectadas():
            entrada.update(estado="error", motivo="No hay cuenta de Mercado Libre conectada")
        else:
            packs = _fact_todas_las_ventas(mes)
            if packs is None:
                entrada.update(estado="error", motivo=f"No se pudieron consultar las ventas de "
                               f"{_fact_mes_texto(mes)} en Mercado Libre. Probá de nuevo en unos minutos.")
            else:
                _fact_completar_nombres(f, packs)
                ocupados = _fact_ocupados(reg, modo)
                if prev:                                   # re-proceso de una simulada: su venta no cuenta
                    ocupados.discard(prev.get("pack_id"))
                pack, motivo, cands = _fcfe.elegir_pack(f, packs, ocupados)
                entrada.update(estado="duda", motivo=motivo, candidatas=cands)
                if pack and _fact_subir(entrada, pack, pdf, modo) == "ocupado":
                    # ya tiene factura en ML (cargada a mano o una subida sin respuesta): se pregunta
                    entrada.update(estado="duda", motivo=_fact_motivo_ocupada(pack["pack_id"]),
                                   candidatas=[c for c in cands if c["pack_id"] != str(pack["pack_id"])])
                elif not pack and not cands:
                    entrada["motivo"] += f" en las ventas de {_fact_mes_texto(mes)}"
        if prev and prev.get("sha256") != entrada["sha256"]:
            _fact_borrar_pdf(prev)
        if entrada["estado"] in ("duda", "simulada"):      # el PDF hace falta para responder o cargarla después
            with open(_fact_pdf_path(f["sha256"]), "wb") as fh:
                fh.write(pdf)
        reg["facturas"][f["clave"]] = entrada
        _fact_guardar(reg)
        return entrada


def _fact_es_supervisor() -> bool:
    """Supervisor o admin de la tienda de la llamada, por la sesión del panel o el token firmado.
    Con sesión, el rol y la tienda se vuelven a leer del registro de usuarios: un supervisor dado de
    baja o pasado a operario queda afuera aunque conserve la cookie."""
    idn = _identidad_gestion()
    if not idn or idn["rol"] not in ("admin", "supervisor"):
        return False
    if _tn().via != "token":
        u = _usuario_reg(session.get("admin_panel_login"))
        if (not u or u.get("rol") not in ("admin", "supervisor")
                or str(u.get("cuenta_id", "todas")).lower() != str(idn["cuenta"] or "todas").lower()):
            return False
    return idn["plataforma"] or idn["tid"] == _tn().tid


def requiere_supervisor(f):
    """Solo supervisores y admin de esta tienda. La clave de la app (la tienen todas las PCs) no alcanza."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _fact_es_supervisor():
            return jsonify({"ok": False, "msg": "Solo los supervisores pueden usar Facturación"}), 403
        return f(*args, **kwargs)
    return decorated


@app.route("/api/facturas/subir", methods=["POST"])
@requiere_api_key
@requiere_supervisor
def api_facturas_subir():
    if (request.content_length or 0) > _FACT_MAX_PEDIDO:
        return jsonify({"ok": False, "msg": "Demasiados archivos juntos: subilos en tandas más chicas"}), 413
    archivos = request.files.getlist("factura")
    if not archivos:
        return jsonify({"ok": False, "msg": "Falta el PDF de la factura"}), 400
    mes = _fact_mes(request.form.get("mes"))
    if not mes:
        return jsonify({"ok": False, "msg": "Mes inválido: elegí un mes entre 2020 y el actual"}), 400
    resultados = []
    for a in archivos:
        try:
            resultados.append(_fact_procesar(a.filename, a.read(_fcfe.TAMANO_MAX_PDF + 1), mes))
        except Exception as e:
            logger.exception(f"[FACTURAS] Error procesando {a.filename}")
            resultados.append({"archivo": _fact_nombre_archivo(a.filename), "estado": "error",
                               "motivo": f"Error interno: {e}"})
    return jsonify({"ok": True, "resultados": resultados, "modo_prueba": _fact_modo_prueba()})


@app.route("/api/facturas", methods=["GET"])
@requiere_api_key
@requiere_supervisor
def api_facturas_lista():
    """Todas las dudas pendientes (las más viejas primero) y las últimas 150 facturas del resto."""
    fs = sorted(_fact_registro()["facturas"].values(), key=lambda e: e.get("ts", ""), reverse=True)
    dudas = [e for e in reversed(fs) if e.get("estado") == "duda"]
    return jsonify({"ok": True, "modo_prueba": _fact_modo_prueba(),
                    "facturas": [e for e in fs if e.get("estado") != "duda"][:150],
                    "dudas_lista": dudas, "dudas": len(dudas),
                    "simuladas": sum(1 for e in fs if e.get("estado") == "simulada")})


@app.route("/api/facturas/responder", methods=["POST"])
@requiere_api_key
@requiere_supervisor
def api_facturas_responder():
    """Respuesta del supervisor a una duda: si (la propuesta) | otra (pack_id elegido o escrito) | no."""
    d = request.get_json(silent=True) or {}
    clave, accion = str(d.get("clave") or ""), str(d.get("accion") or "")
    with _fact_lock():
        reg = _fact_registro()
        e = reg["facturas"].get(clave)
        if not e or e.get("estado") not in ("duda", "error"):
            return jsonify({"ok": False, "msg": "Esa factura ya no está pendiente"}), 404
        if accion == "no":
            e.update(estado="descartada", motivo="Descartada por el supervisor")
            _fact_borrar_pdf(e)
            _fact_guardar(reg)
            return jsonify({"ok": True, "factura": e})
        if accion not in ("si", "otra"):
            return jsonify({"ok": False, "msg": "Acción inválida"}), 400
        if accion == "si":
            pid = str((e.get("candidatas") or [{}])[0].get("pack_id") or "")
            if not pid:
                return jsonify({"ok": False, "msg": "Esa factura no tiene una venta propuesta: elegí otra"}), 400
        else:
            pid = re.sub(r"\D", "", str(d.get("pack_id") or ""))
        mes = e.get("mes") or _fact_mes()
        ventas = _fact_todas_las_ventas(mes)
        if ventas is None:
            return jsonify({"ok": False, "msg": "No se pudieron consultar las ventas en Mercado Libre. "
                                                "Probá de nuevo en unos minutos."}), 502
        pack = next((p for p in ventas if pid and (p["pack_id"] == pid or pid in p["order_ids"])), None)
        if not pack:
            return jsonify({"ok": False, "msg": f"No encontré la venta {pid} en las ventas de "
                                                f"{_fact_mes_texto(mes)}"}), 404
        modo = _fact_modo_prueba()
        if pack["pack_id"] in _fact_ocupados(reg, modo):
            return jsonify({"ok": False, "msg": "Esa venta ya tiene una factura cargada"}), 409
        pdf = _fact_leer_pdf(e)
        if pdf is None:
            return jsonify({"ok": False, "msg": "No está el PDF guardado: volvé a subir la factura"}), 410
        res = _fact_subir(e, pack, pdf, modo)
        if res == "ocupado":
            return jsonify({"ok": False, "msg": "Esa venta ya tiene una factura en Mercado Libre"}), 409
        if res == "ok":
            e["motivo"] = "Confirmada por el supervisor" + (" (modo prueba)" if modo else "")
        _fact_guardar(reg)
        return jsonify({"ok": res == "ok", "factura": e, "msg": e.get("motivo", "")})


@app.route("/api/facturas/quitar", methods=["POST"])
@requiere_api_key
@requiere_supervisor
def api_facturas_quitar():
    """Saca la factura de la venta en ML (si se subió a la equivocada)."""
    clave = str((request.get_json(silent=True) or {}).get("clave") or "")
    with _fact_lock():
        reg = _fact_registro()
        e = reg["facturas"].get(clave)
        if not e or e.get("estado") not in ("subida", "simulada"):
            return jsonify({"ok": False, "msg": "Esa factura no está subida"}), 404
        if e["estado"] == "subida":
            if not _tn_cuenta_ok(e.get("cuenta")) or not _token_valido_cuenta(e.get("cuenta")):
                return jsonify({"ok": False, "msg": "La cuenta de esa venta no está conectada"}), 409
            try:
                r = _ml_req_cuenta("DELETE", f"/packs/{e['pack_id']}/fiscal_documents", e["cuenta"])
            except requests.RequestException:
                return jsonify({"ok": False, "msg": "Mercado Libre no respondió: probá de nuevo"}), 502
            if r.status_code not in (200, 204, 404):
                return jsonify({"ok": False, "msg": f"Mercado Libre no la quitó ({r.status_code})"}), 502
        e.update(estado="quitada", motivo=f"Quitada de la venta {e.get('pack_id')}")
        _fact_borrar_pdf(e)
        _fact_guardar(reg)
        return jsonify({"ok": True, "factura": e})


@app.route("/api/facturas/modo", methods=["POST"])
@requiere_api_key
@requiere_supervisor
def api_facturas_modo():
    prueba = bool((request.get_json(silent=True) or {}).get("prueba", True))
    cfg = _cargar_config_app()
    cfg["facturas_modo_prueba"] = prueba
    _guardar_config_app(cfg)
    logger.info(f"[FACTURAS] Modo prueba {'ON' if prueba else 'OFF'} (tienda '{_tn().tid or 'primaria'}')")
    return jsonify({"ok": True, "modo_prueba": prueba})


@app.route("/api/facturas/subir-simuladas", methods=["POST"])
@requiere_api_key
@requiere_supervisor
def api_facturas_subir_simuladas():
    """Con el modo prueba apagado: carga de verdad cada factura simulada en la MISMA venta que se
    decidió en modo prueba (automática o elegida por el supervisor)."""
    if _fact_modo_prueba():
        return jsonify({"ok": False, "msg": "Primero apagá el modo prueba"}), 409
    with _fact_lock():
        reg = _fact_registro()
        simuladas = sorted((e for e in reg["facturas"].values() if e.get("estado") == "simulada"),
                           key=lambda e: e.get("ts", ""))
        ventas_mes = {}
        for e in simuladas:
            pdf = _fact_leer_pdf(e)
            if pdf is None:
                e.update(estado="error", motivo="No está el PDF guardado: volvé a subir la factura")
                continue
            mes = e.get("mes") or _fact_mes()
            if mes not in ventas_mes:
                ventas_mes[mes] = _fact_todas_las_ventas(mes)
            if ventas_mes[mes] is None:
                e.update(estado="error", motivo="No se pudieron consultar las ventas en Mercado Libre. "
                                                "Probá de nuevo en unos minutos.")
                continue
            pack = next((p for p in ventas_mes[mes] if p["pack_id"] == e.get("pack_id")), None)
            if not pack:
                e.update(estado="duda", candidatas=[],
                         motivo=f"La venta {e.get('pack_id')} ya no está entre las ventas pagadas de "
                                f"{_fact_mes_texto(mes)}")
            elif pack["pack_id"] in _fact_ocupados(reg, False) or _fact_subir(e, pack, pdf, False) == "ocupado":
                e.update(estado="duda", motivo=_fact_motivo_ocupada(pack["pack_id"]), candidatas=[])
        _fact_guardar(reg)
        return jsonify({"ok": True, "resultados": simuladas})


# ══════════════════════════════════════════════════════════════════════════════
# MARCA DE LA TIENDA (white-label) — nombre, subtítulo, color y logo propios.
# Sin configurar nada, todo sigue mostrando "Logibot" exactamente como antes.
# ══════════════════════════════════════════════════════════════════════════════

def _marca_actual() -> dict:
    cfg    = _cargar_config_app(primaria=True)
    nombre = (cfg.get("tienda_nombre") or "").strip()
    tiene_logo = bool(cfg.get("tienda_logo_b64"))
    return {
        "personalizado": bool(nombre or tiene_logo),
        "nombre":        nombre,
        "subtitulo":     (cfg.get("tienda_subtitulo") or "").strip(),
        "tiene_logo":    tiene_logo,
        "logo_v":        cfg.get("tienda_logo_ts", ""),
    }


_nombre_tienda_cache = {"mtime": None, "nombre": ""}

def _nombre_tienda_html() -> str:
    """Nombre de la tienda ya saneado para incrustarlo en HTML/JS. Cacheado por
    fecha de modificación de config_app.json (se consulta en cada página)."""
    _tid = _tn().tid
    if not _tid and has_request_context() and request.path.startswith(("/admin", "/estadisticas", "/config", "/etiquetas", "/facturacion")):
        _s = _tn_de_sesion()    # panel: la sesión puede haberse creado en ESTA misma llamada (login)
        _tid = _s.tid if _s else ""
    if _tid:    # páginas de una tienda nueva: su propio nombre
        n = str((_tiendas.get(_tid) or {}).get("nombre", "")).strip()
        n = re.sub(r"[\\\r\n]", "", n).replace("'", "’").replace('"', "”")
        return n.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:60]
    try:
        mtime = os.path.getmtime(CONFIG_APP_PATH)
    except OSError:
        return ""
    if _nombre_tienda_cache["mtime"] != mtime:
        n = (_cargar_config_app(primaria=True).get("tienda_nombre") or "").strip()
        n = re.sub(r"[\\\r\n]", "", n).replace("'", "’").replace('"', "”")
        n = n.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        _nombre_tienda_cache.update(mtime=mtime, nombre=n[:60])
    return _nombre_tienda_cache["nombre"]


@app.after_request
def _aplicar_marca_html(resp):
    """Si la tienda configuró su nombre, lo pone en lugar de 'Logibot' en todas
    las páginas HTML (títulos, encabezados). Sin nombre configurado: no hace nada."""
    try:
        if resp.mimetype != "text/html" or resp.direct_passthrough:
            return resp
        nombre = _nombre_tienda_html()
        if not nombre:
            return resp
        cuerpo = resp.get_data(as_text=True)
        if "Logibot" in cuerpo:
            resp.set_data(cuerpo.replace("Logibot", nombre))
    except Exception as e:
        logger.debug(f"[MARCA] after_request: {e}")
    return resp


_RUTAS_SONDEO = ("/api/estado", "/api/pedidos", "/api/pedidos/estados")


@app.after_request
def _sondeo_condicional(resp):
    """Sondeos de PC y celular: ETag + 304 sin cuerpo si el cliente ya tiene esa misma respuesta
    (la mayoría de las veces nada cambió). Sin If-None-Match (exe viejos) la respuesta es la de siempre."""
    try:
        if (request.method == "GET" and request.path in _RUTAS_SONDEO and resp.status_code == 200
                and not resp.direct_passthrough and resp.mimetype == "application/json"):
            resp.headers["Cache-Control"] = "private, no-cache"   # el navegador guarda y revalida siempre
            datos = resp.get_data()
            if request.path == "/api/pedidos/estados":   # su "ts" es la hora actual: no cuenta para el ETag
                d = json.loads(datos); d.pop("ts", None)
                datos = json.dumps(d, sort_keys=True).encode()
            resp.set_etag(__import__("hashlib").sha1(datos).hexdigest())
            resp.make_conditional(request)
    except Exception as e:
        logger.debug(f"[SONDEO] etag: {e}")
    return resp


@app.route("/api/branding")
def api_branding():
    """Marca pública de la tienda (sin API key: la necesitan el login del
    escritorio y la página móvil antes de autenticarse)."""
    resp = jsonify(_marca_de(request.args.get("tienda") or None))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/brand/logo")
def brand_logo():
    import base64
    tid = request.args.get("tienda") or ""
    t = _tiendas.get(tid)
    if t and not t.get("primary"):
        try:
            with open(_logo_path(tid), "rb") as f:
                raw = f.read()
        except Exception:
            return ("", 404)
    else:
        b64 = _cargar_config_app(primaria=True).get("tienda_logo_b64", "")
        if not b64:
            return ("", 404)
        try:
            raw = base64.b64decode(b64)
        except Exception:
            return ("", 404)
    # Solo imágenes ráster (por el contenido real, no por la extensión): un SVG
    # subido como "logo" podría ejecutar scripts en el dominio del servidor.
    if raw.startswith(b"\x89PNG"):
        mime = "image/png"
    elif raw.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    elif raw.startswith(b"GIF8"):
        mime = "image/gif"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return ("", 404)
    return Response(raw, mimetype=mime, headers={
        "Cache-Control": "public, max-age=300",
        "X-Content-Type-Options": "nosniff"})


def _cargar_metricas_servidor():
    """Carga métricas desde /data/metricas.json."""
    try:
        _mp = _tpath(METRICAS_PATH)
        if os.path.exists(_mp):
            with open(_mp, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"[METRICAS] Error cargando: {e}")
    return []


def _guardar_metricas_servidor(data: list):
    """Persiste métricas en /data/metricas.json."""
    try:
        with open(_tpath(METRICAS_PATH), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"[METRICAS] Error guardando: {e}")


_VERIFICAR_TOPE_S = 12.0      # tope total de las consultas a ML en verificar-ahora (la app espera 25 s)


@app.route("/api/pedidos/verificar-ahora", methods=["POST"])
@requiere_api_key
def api_verificar_ahora():
    """
    Se usa antes de generar un lote para sacar las ventas que ya no hay que imprimir.

    Body: {"order_ids": ["2000017...", ...] (máx 30),
           "grupos": [{"order_id", "shipping_id", "orders": [...]}] (opcional, app 4.1.40)}
    1) Registro de impresas de Logibot (sin llamar a ML): impreso:true "ya impresa por Logibot HH:MM (usuario)".
    2) ML en el momento (tope ~12 s en total). Solo excluye (impreso:true) por motivos DEFINITIVOS: estado
       final, retirado por ML o Flex 'printed'. Todo lo demás (ready_to_print, Colecta 'buffered', sin
       substatus, error de ML, sin tiempo → sin_verificar_ml) queda impreso:false.
    No toca _pedidos_ml.
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    order_ids = data.get("order_ids", [])
    order_ids = order_ids[:30] if isinstance(order_ids, list) else []

    if not order_ids:
        return jsonify({"ok": False, "msg": "Sin order_ids"}), 400

    grupos = {}
    _gr = data.get("grupos")
    for gr in (_gr[:60] if isinstance(_gr, list) else []):
        if isinstance(gr, dict) and gr.get("order_id"):
            grupos[str(gr.get("order_id")).strip()] = gr

    FINS        = {"shipped", "delivered", "not_delivered", "cancelled"}
    # Substatus que indican que ML ya retiró — aplica a ambos canales
    YA_RETIRADO = ("ready_for_pickup", "in_packing_list", "in_hub",
                   "picked_up", "in_pickup_list", "ready_for_pkl_creation",
                   "ready_to_ship_wt_route")
    FLEX_LOG    = ("self_service", "xd_drop_off", "drop_off", "turbo")
    TOPE_S      = float(_VERIFICAR_TOPE_S)
    t0 = time.time()

    def _canal(log):
        log = (log or "").lower()
        return "flex" if log in FLEX_LOG else ("colecta" if log == "cross_docking" else "otro")

    resultados = {}
    excluidas = sin_verificar = 0
    for oid in order_ids:
        oid = str(oid).strip()
        if not _oid_ok(oid):
            resultados[oid] = {"existe": False}
            continue
        gr = grupos.get(oid) or {}
        with _lock:
            ped = _pedidos_ml.get(oid)
            if ped is None:           # venta fundida en otro pedido del mismo envío
                for _k, _p in _pedidos_ml.items():
                    if oid in [str(x) for x in (_p.get("_orders_agrupadas") or [])]:
                        ped = _p
                        break
        # orden de otra tienda: como siempre, sin datos del registro
        if (ped is not None and not _tn_pedido_ok(ped)) or (ped is None and not _tn_orden_ok(oid)):
            resultados[oid] = {"existe": False}
            continue
        ship = str((ped or {}).get("shipping_id") or "").strip()
        if not ship:
            _sg = str(gr.get("shipping_id") or "").strip()
            ship = _sg if _oid_ok(_sg) and _tn_ship_ok(_sg) else ""
        if isinstance(gr.get("orders"), list):
            ords = [str(o) for o in gr["orders"][:50] if _oid_ok(o) and _tn_orden_ok(o)]
        else:
            ords = (ped or {}).get("_orders_agrupadas")

        # 1) registro de Logibot: definitivo, sin preguntarle a ML
        reg = _impresa_info(oid, ship, ords)
        if reg and reg.get("estado") == "confirmada":
            motivo = f"ya impresa por Logibot {_hora_uy(reg.get('ts'))}" + (
                f" ({reg.get('usuario')})" if reg.get("usuario") else "")
            resultados[oid] = {"existe": True, "impreso": True, "disponible": False, "motivo": motivo,
                               "fuente": "logibot", "shipping_id": ship or reg.get("ship", ""),
                               "canal": _canal((ped or {}).get("logistica")) if ped else "?",
                               "status": (ped or {}).get("estado_envio", ""),
                               "substatus": (ped or {}).get("substatus", ""),
                               "impreso_por": reg.get("usuario", ""), "impreso_logibot": reg.get("ts")}
            excluidas += 1
            logger.info(f"[VERIFICAR] excluida {oid} {motivo}")
            continue

        if not ped:
            resultados[oid] = {"existe": False}
            continue
        if not ship:
            resultados[oid] = {"existe": True, "sin_shipping": True, "impreso": False}
            continue
        if time.time() - t0 > TOPE_S:
            resultados[oid] = {"existe": True, "impreso": False, "disponible": True, "sin_verificar_ml": True,
                               "canal": _canal(ped.get("logistica")),
                               "motivo": "sin verificar con ML (se acabó el tiempo)"}
            sin_verificar += 1
            continue

        cuenta = ped.get("_cuenta", "cuenta_0")
        try:
            r = _ml_get_cuenta(f"/shipments/{ship}", cuenta)
            cod = getattr(r, "status_code", None)
            sd = None
            if cod == 200:
                try:
                    sd = r.json()
                except Exception:
                    sd = None
            if not isinstance(sd, dict):
                resultados[oid] = {"existe": True, "impreso": False, "disponible": True, "sin_verificar_ml": True,
                                   "canal": _canal(ped.get("logistica")),
                                   "error": f"ML respondió {cod if cod is not None else 'sin respuesta'}"}
                sin_verificar += 1
            else:
                status    = (sd.get("status", "")    or "").lower()
                substatus = (sd.get("substatus", "") or "").lower()
                logistica = (((sd.get("logistic") or {}).get("type", "") or sd.get("logistic_type", "")
                              or ped.get("logistica", "") or "")).lower()
                es_flex = logistica in FLEX_LOG
                if status in FINS:
                    impreso, motivo = True, f"estado final: {status}"
                elif (logistica == "cross_docking" and substatus == "ready_for_pickup"
                      and _etiqueta_descargada_sin_imprimir(
                          dict(ped, impreso=True, substatus=substatus, estado_envio=status, logistica=logistica))):
                    impreso, motivo = False, "Colecta: etiqueta descargada por Logibot y sin imprimir ✓"
                    logger.info(f"[VERIFICAR] {oid}: ready_for_pickup en ML solo por la descarga de Logibot "
                                f"→ disponible")
                elif substatus in YA_RETIRADO:
                    impreso, motivo = True, f"ML ya retiró: {substatus}"
                elif substatus == "printed" and es_flex and _etiqueta_descargada_sin_imprimir(
                        dict(ped, impreso=True, substatus="printed", estado_envio=status, logistica=logistica)):
                    impreso, motivo = False, "Flex: etiqueta descargada por Logibot y sin imprimir (lote abandonado) ✓"
                    logger.info(f"[VERIFICAR] {oid}: printed en ML solo por la descarga de Logibot → disponible")
                elif substatus == "printed" and es_flex:
                    impreso, motivo = True, "Flex: etiqueta ya impresa (printed en ML)"
                elif substatus == "ready_to_print" and status == "ready_to_ship":
                    impreso, motivo = False, f"{'Flex' if es_flex else 'Colecta'}: listo para imprimir ✓"
                else:
                    impreso, motivo = False, (f"pendiente: status={status or '?'} "
                                              f"substatus={substatus or '?'}")
                resultados[oid] = {
                    "existe":       True,
                    "status":       status,
                    "substatus":    substatus,
                    "logistica":    logistica,
                    "canal":        _canal(logistica),
                    "impreso":      impreso,
                    "disponible":   not impreso,
                    "motivo":       motivo,
                }
                if impreso:
                    excluidas += 1
                    logger.info(f"[VERIFICAR] excluida {oid} {motivo}")
        except Exception as e:
            resultados[oid] = {"existe": True, "impreso": False, "disponible": True, "sin_verificar_ml": True,
                               "error": str(e)[:100]}
            sin_verificar += 1

        time.sleep(0.1)   # no saturar ML

    n_disponibles = sum(1 for r in resultados.values() if r.get("disponible"))
    logger.info(f"[VERIFICAR] {len(order_ids)} consultados → {n_disponibles} disponibles, "
                f"{excluidas} excluidas, {sin_verificar} sin verificar con ML ({time.time() - t0:.1f} s)")

    return jsonify({
        "ok": True,
        "resultados": resultados,
        "disponibles": n_disponibles,
        "consultados": len(order_ids),
    })


@app.route("/api/pedidos/estados")
@requiere_api_key
def api_pedidos_estados():
    """
    Devuelve SOLO el estado de impresos/substatus de cada pedido.
    Más liviano que el refresh completo — la app lo llama cada 30s
    para actualizar rápido si ML cambió el estado.
    """
    import datetime as _dt
    from datetime import timezone, timedelta
    _uy  = timezone(timedelta(hours=-3))
    _hoy = _dt.datetime.now(_uy).date()

    with _lock:
        pares = [
            ({
                "order_id":    k,
                "impreso":     v.get("impreso", False),
                "substatus":   v.get("substatus",""),
                "estado_envio":v.get("estado_envio",""),
            }, {"order_id": k, "shipping_id": v.get("shipping_id", ""), "logistica": v.get("logistica", ""),
                "_orders_agrupadas": list(v.get("_orders_agrupadas") or [])})
            for k, v in _pv_items()
        ]
    # ventas ya impresas por Logibot: solo en la respuesta (nunca en _pedidos_ml)
    pedidos = [_impresa_en_respuesta(clave, base=e) for e, clave in pares]
    return jsonify({"ok": True, "pedidos": pedidos,
                    "ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3))).strftime("%H:%M:%S")})


def _diagnostico_canales():
    """Cuenta pedidos por canal y estado — para verificar contra ML."""
    import datetime as _dc
    from datetime import timezone as _tzc, timedelta as _tdc
    _uy  = _tzc(_tdc(hours=-3))
    _hoy = _dc.datetime.now(_uy).date()

    def _fecha(v):
        v = (v or "").strip()
        if not v: return None
        try:
            if "T" in v:
                return _dc.datetime.fromisoformat(
                    v.replace("Z","+00:00")).astimezone(_uy).date()
            return _dc.date.fromisoformat(v[:10])
        except Exception:
            return None

    res = {
        "flex":    {"total":0,"ready_to_print":0,"printed":0,
                    "sin_substatus":0,"visibles_hoy":0,"otros_dias":0,
                    "ordenes_ml":0},
        "colecta": {"total":0,"ready_to_print":0,"printed":0,
                    "sin_substatus":0,"visibles_hoy":0,"otros_dias":0,
                    "ordenes_ml":0},
    }

    with _lock:
        # Copiar la lista para no mantener el lock durante todo el cálculo
        _snapshot = _pv_values()

    for p in _snapshot:
            log = (p.get("logistica","") or "").lower()
            if log in ("self_service","xd_drop_off","drop_off","turbo"):
                k = "flex"
            elif log == "cross_docking":
                k = "colecta"
            else:
                continue

            res[k]["total"] += 1
            # Contar órdenes reales de ML (los carritos agrupan varias)
            res[k]["ordenes_ml"] += max(1, len(p.get("_orders_agrupadas",[])))

            sub = (p.get("substatus","") or "").lower()
            est = (p.get("estado_envio","") or "").lower()
            if not sub:
                res[k]["sin_substatus"] += 1
            elif sub == "ready_to_print":
                res[k]["ready_to_print"] += 1
            elif sub == "printed":
                res[k]["printed"] += 1

            # ¿Sería visible hoy?
            if est in ("shipped","delivered","cancelled","not_delivered"):
                continue
            if sub and sub != "ready_to_print":
                continue
            fechas = [f for f in (
                _fecha(p.get("handling_limit","")),
                _fecha(p.get("delivery_time","")),
                _fecha(p.get("fecha_cierre","") or p.get("fecha","")),
            ) if f]
            if not fechas or any(f <= _hoy for f in fechas):
                res[k]["visibles_hoy"] += 1
            else:
                res[k]["otros_dias"] += 1

    res["hoy_uy"] = str(_hoy)
    return res


@app.route("/api/verificar-etiquetas")
@requiere_api_key
def api_verificar_etiquetas():
    """
    Verifica que cada pedido tenga UN shipping_id único.
    Lista los que agrupan varias órdenes para que puedas confirmar
    contra ML que efectivamente comparten etiqueta.
    """
    import datetime as _dve
    with _lock:
        snap = _pv_values()

    ships = {}
    for p in snap:
        s = p.get("shipping_id","")
        if s:
            ships.setdefault(s, []).append(str(p.get("order_id","")))

    # Pedidos que agrupan más de una orden
    agrupados = []
    for p in snap:
        ag = p.get("_orders_agrupadas", [])
        if len(ag) > 1:
            log = (p.get("logistica","") or "").lower()
            canal = "flex" if log in ("self_service","xd_drop_off",
                                      "drop_off","turbo") else (
                    "colecta" if log == "cross_docking" else "otro")
            agrupados.append({
                "order_id_principal": str(p.get("order_id","")),
                "shipping_id":        p.get("shipping_id",""),
                "pack_id":            p.get("pack_id",""),
                "canal":              canal,
                "comprador":          p.get("comprador",""),
                "ordenes":            ag,
                "n_ordenes":          len(ag),
                "n_items":            len(p.get("items",[])),
            })

    # Shipping_ids duplicados (no debería haber tras agrupar)
    duplicados = {s: o for s, o in ships.items() if len(o) > 1}

    return jsonify({
        "ok": True,
        "resumen": {
            "paquetes_totales":     len(snap),
            "shipping_ids_unicos":  len(ships),
            "sin_shipping_id":      sum(1 for p in snap if not p.get("shipping_id")),
            "pedidos_agrupados":    len(agrupados),
            "ordenes_ml_totales":   sum(max(1, len(p.get("_orders_agrupadas",[])))
                                        for p in snap),
        },
        "agrupados": agrupados[:20],
        "shipping_duplicados": duplicados,
        "ts": _dve.datetime.now(
            _dve.timezone(_dve.timedelta(hours=-3))).strftime("%H:%M:%S"),
    })


@app.route("/api/tokens-estado")
@requiere_api_key
def api_tokens_estado():
    """
    Endpoint ULTRALIVIANO — solo lee memoria, no llama a ML.
    Responde en milisegundos. Sirve para diagnosticar si los tokens
    están cargados sin esperar ninguna consulta externa.
    """
    import datetime as _dte
    info = {}
    for cid, t in [(c, _cuentas[c]) for c in _tn_cuentas()]:
        exp = t.get("expires_at")
        mins = None
        if isinstance(exp, datetime):
            mins = int((exp - datetime.now()).total_seconds() // 60)
        info[cid] = {
            "nickname":      t.get("nickname",""),
            "user_id":       t.get("user_id",""),
            "tiene_access":  bool(t.get("access_token")),
            "tiene_refresh": bool(t.get("refresh_token")),
            "expira_en_min": mins,
            "expirado":      (mins is not None and mins <= 0),
        }

    with _lock:
        n_ped = len(_pv_values())

    return jsonify({
        "ok":              True,
        "n_cuentas":       len(_tn_cuentas()),
        "cuentas":         info,
        "pedidos_memoria": n_ped,
        "modo_descanso":   _en_modo_descanso(),
        "ultimo_refresh":  (_ultimo_refresh_pedidos.strftime("%H:%M:%S")
                            if _ultimo_refresh_pedidos else "nunca"),
        "archivo_tokens":  os.path.exists(ML_TOKENS_PATH),
        "ts": _dte.datetime.now(
            _dte.timezone(_dte.timedelta(hours=-3))).strftime("%H:%M:%S"),
    })


@app.route("/api/forzar-carga", methods=["GET","POST"])
@requiere_api_key
def api_forzar_carga():
    """
    Fuerza la carga de pedidos desde ML inmediatamente.
    Útil tras un redeploy o si la memoria quedó vacía.
    Devuelve el resultado con detalle para diagnóstico.
    """
    import datetime as _dfc
    detalle = {
        "cuentas_conectadas": _tn_cuentas(),
        "tokens_validos":     {},
        "pedidos_antes":      0,
        "pedidos_despues":    0,
        "error":              None,
    }

    with _lock:
        detalle["pedidos_antes"] = len(_pv_values())

    if not _tn_cuentas():
        detalle["error"] = "No hay cuentas ML conectadas. Conectá desde /auth/login"
        return jsonify({"ok": False, "detalle": detalle}), 400

    # Verificar tokens
    for cid in _tn_cuentas():
        tok = _cuentas.get(cid, {})
        exp = tok.get("expires_at")
        valido = bool(tok.get("access_token"))
        expira_en = ""
        if exp and isinstance(exp, datetime):
            mins = int((exp - datetime.now()).total_seconds() // 60)
            expira_en = f"{mins} min"
            if mins < 5:
                valido = False
        detalle["tokens_validos"][cid] = {
            "tiene_token":   bool(tok.get("access_token")),
            "tiene_refresh": bool(tok.get("refresh_token")),
            "expira_en":     expira_en,
            "nickname":      tok.get("nickname",""),
            "valido":        valido,
        }

    # Lanzar la carga en BACKGROUND — no bloquear el request HTTP
    def _worker_carga():
        try:
            logger.info("[FORZAR-CARGA] Iniciando carga manual...")
            _refresh_pedidos_worker()
            with _lock:
                n = len(_pv_values())
            logger.info(f"[FORZAR-CARGA] ✅ {n} pedidos cargados")

            if n > 0:
                with _lock:
                    pend = [p for p in _pv_values()
                            if p.get("shipping_id") and not p.get("substatus")]
                if pend:
                    logger.info(f"[FORZAR-CARGA] Consultando "
                                f"{min(len(pend),100)} shipments...")
                    for i in range(0, min(len(pend), 100), 40):
                        _refrescar_estado_pedidos_bg(pend[i:i+40], limite=40)
                        time.sleep(2)
                    logger.info("[FORZAR-CARGA] ✅ Shipments actualizados")
        except Exception as e:
            import traceback
            logger.error(f"[FORZAR-CARGA] Error: {e}\n"
                         f"{traceback.format_exc()[:500]}")

    threading.Thread(target=_worker_carga, daemon=True,
                     name="ForzarCarga").start()

    return jsonify({
        "ok": True,
        "msg": "Carga iniciada en background. "
               "Consultá /api/diagnostico en 1-2 minutos para ver el resultado.",
        "detalle": detalle,
        "ts": _dfc.datetime.now(
            _dfc.timezone(_dfc.timedelta(hours=-3))).strftime("%Y-%m-%d %H:%M:%S"),
    })


@app.route("/api/diagnostico")
@requiere_api_key
def api_diagnostico():
    """Diagnóstico del servidor — verifica persistencia y métricas."""
    import datetime as _dt
    from datetime import timezone, timedelta
    metricas  = _cargar_metricas_servidor()
    alertas   = _cargar_alertas()
    usuarios  = len(_usuarios)
    es_persistente = DATA_DIR != "/tmp"
    ultima_metrica = metricas[-1] if metricas else {}

    # Contar pedidos de Colecta por estado para diagnóstico
    _uy   = timezone(timedelta(hours=-3))
    _hoy  = _dt.datetime.now(_uy).date()
    col_total = col_pend = col_hoy = col_futuro = col_sin_hl = 0
    with _lock:
        for p in _pv_values():
            if (p.get("logistica","") or "").lower() == "cross_docking":
                col_total += 1
                if not p.get("impreso"):
                    col_pend += 1
                    hl = (p.get("handling_limit","") or "").strip()
                    if not hl:
                        col_sin_hl += 1
                    else:
                        try:
                            hl_d = _dt.datetime.fromisoformat(
                                hl.replace("Z","+00:00")).astimezone(_uy).date()
                            if hl_d <= _hoy:
                                col_hoy += 1
                            else:
                                col_futuro += 1
                        except Exception:
                            col_sin_hl += 1

    return jsonify({
        "ok":             True,
        "data_dir":       DATA_DIR,
        "persistente":    es_persistente,
        "advertencia":    None if es_persistente else
                          "Usando /tmp — datos se pierden en cada redeploy.",
        "metricas": {
            "total":      len(metricas),
            "ultima_ts":  ultima_metrica.get("ts","nunca"),
            "ultimo_op":  ultima_metrica.get("operario","—"),
        },
        "alertas_pendientes": len([a for a in alertas if not a.get("leida")]),
        "usuarios":      usuarios,
        "pedidos_ml":    len(_pv_values()),
        "canales": _diagnostico_canales(),
        "ml_tokens": {
            cid: {
                "nickname":      t.get("nickname",""),
                "user_id":       t.get("user_id",""),
                "tiene_access":  bool(t.get("access_token")),
                "tiene_refresh": bool(t.get("refresh_token")),
                "expira_en_min": (
                    int((t["expires_at"] - datetime.now()).total_seconds() // 60)
                    if isinstance(t.get("expires_at"), datetime) else None),
            }
            for cid, t in [(c, _cuentas[c]) for c in _tn_cuentas()]
        },
        "n_cuentas_ml": len(_tn_cuentas()),
        "ultimo_refresh": (_ultimo_refresh_pedidos.strftime("%H:%M:%S")
                           if _ultimo_refresh_pedidos else "nunca"),
        "colecta_diagnostico": {
            "total":           col_total,
            "pendientes":      col_pend,
            "hoy_o_anterior":  col_hoy,
            "dia_futuro":      col_futuro,
            "sin_handling_limit": col_sin_hl,
            "hoy_uy":          str(_hoy),
        },
        "servidor_ts":   _dt.datetime.now(
            _dt.timezone(_dt.timedelta(hours=-3))).strftime("%Y-%m-%d %H:%M:%S"),
        "modo_descanso": _en_modo_descanso(),
    })


@app.route("/api/metricas/subir", methods=["POST"])
@requiere_api_key
def api_metricas_subir():
    """
    Recibe las métricas del día desde la app de escritorio.
    La app las sube automáticamente a las 5:50 PM hora Uruguay.
    """
    data    = request.get_json(silent=True) or {}
    nuevas  = data.get("metricas", [])
    if not nuevas or not isinstance(nuevas, list):
        return jsonify({"ok": False, "msg": "Sin métricas válidas"}), 400

    # Mergear con las existentes (evitar duplicados por ts+canal)
    existentes  = _cargar_metricas_servidor()
    keys_exist  = {(e.get("ts",""), e.get("canal","")) for e in existentes}
    agregadas   = 0
    for m in nuevas:
        key = (m.get("ts",""), m.get("canal",""))
        if key not in keys_exist:
            existentes.append(m)
            keys_exist.add(key)
            agregadas += 1

    # Ordenar por timestamp y conservar últimos 2000
    existentes.sort(key=lambda x: x.get("ts",""))
    if len(existentes) > 2000:
        existentes = existentes[-2000:]

    _guardar_metricas_servidor(existentes)
    logger.info(f"[METRICAS] Recibidas {len(nuevas)}, "
                f"agregadas {agregadas}, total {len(existentes)}")
    return jsonify({"ok": True, "agregadas": agregadas, "total": len(existentes)})


@app.route("/api/metricas", methods=["GET"])
@requiere_api_key
def api_metricas_lista():
    """Devuelve las métricas con filtros opcionales."""
    desde = request.args.get("desde","")
    hasta = request.args.get("hasta","")
    op    = request.args.get("operario","").strip().lower()
    canal = request.args.get("canal","").strip().lower()

    data = _cargar_metricas_servidor()

    if desde:
        data = [d for d in data if d.get("ts","") >= desde]
    if hasta:
        data = [d for d in data if d.get("ts","") <= hasta + " 23:59"]
    if op:
        data = [d for d in data if op in d.get("operario","").lower()]
    if canal:
        data = [d for d in data if d.get("canal","") == canal]

    return jsonify({"ok": True, "total": len(data), "metricas": data})


@app.route("/estadisticas")
def panel_estadisticas():
    """Panel web de estadísticas completo con filtros y gráficos."""
    usuario_panel = session.get("admin_panel_usuario")
    if not usuario_panel:
        return redirect("/admin/usuarios")

    rol_sesion    = session.get("admin_panel_rol",      "supervisor")
    cuenta_sesion = session.get("admin_panel_cuenta_id","todas")

    # Admin general (rol admin + cuenta "todas"): puede elegir de qué tienda ver las estadisticas.
    es_plataforma = (rol_sesion == "admin" and cuenta_sesion == "todas")
    tienda_ver = ""
    sel_tienda = ""
    if es_plataforma:
        _q = (request.args.get("tienda") or "").strip().lower()
        if _q in _tiendas and not _tiendas[_q].get("primary") and _tiendas[_q].get("estado") != "suspendida":
            tienda_ver = _q
            g.tn = _Tn(_q, "sesion", usuario_panel, rol_sesion)   # metricas/Excel de ESA tienda
        _ops = ['<option value="">Todas / Everest</option>']
        for _id, _t in _tiendas.items():
            if _id and not _t.get("primary"):
                _ops.append('<option value="%s"%s>%s</option>' % (
                    _esc_tpl(_id), " selected" if _id == tienda_ver else "",
                    _esc_tpl(str(_t.get("nombre") or _id))))
        if len(_ops) > 1:
            sel_tienda = '<div><label>Tienda</label><select name="tienda">' + "".join(_ops) + '</select></div>'

    desde   = request.args.get("desde", "")
    hasta   = request.args.get("hasta", "")
    op_fil  = request.args.get("operario","").strip().lower()
    canal_f = request.args.get("canal","").strip().lower()

    data_all = _cargar_metricas_servidor()

    # Filtrar por tienda según sesión
    if cuenta_sesion and cuenta_sesion != "todas":
        data_all = [d for d in data_all if d.get("cuenta_id","todas") == cuenta_sesion]

    import datetime as _dt
    # Por defecto: SOLO el día de hoy. Si el usuario elige "Desde/Hasta" en el
    # formulario, esos parámetros mandan y amplían el rango.
    if not desde:
        desde = _dt.date.today().strftime("%Y-%m-%d")
    if not hasta:
        hasta = _dt.date.today().strftime("%Y-%m-%d")

    data = [d for d in data_all if desde <= d.get("ts","")[:10] <= hasta]
    if op_fil:
        data = [d for d in data if op_fil in d.get("operario","").lower()]
    if canal_f:
        data = [d for d in data if d.get("canal","") == canal_f]

    # ── KPIs ──────────────────────────────────────────────────────────────────
    total_lotes   = len(data)
    total_pedidos = sum(d.get("n_pedidos",0) for d in data)
    total_uds     = sum(d.get("total_uds",0)  for d in data)
    flex_lotes    = len([d for d in data if d.get("canal")=="flex"])
    flex_peds     = sum(d.get("n_pedidos",0) for d in data if d.get("canal")=="flex")
    col_lotes     = len([d for d in data if d.get("canal")=="colecta"])
    col_peds      = sum(d.get("n_pedidos",0) for d in data if d.get("canal")=="colecta")
    durs          = [d["duracion_seg"] for d in data if d.get("duracion_seg",0)>0]
    prom_dur      = int(sum(durs)/len(durs)) if durs else 0
    prom_min      = prom_dur // 60

    hoy       = _dt.date.today().strftime("%Y-%m-%d")
    data_hoy  = [d for d in data_all if d.get("ts","").startswith(hoy)]
    lotes_hoy = len(data_hoy)
    peds_hoy  = sum(d.get("n_pedidos",0) for d in data_hoy)
    flex_hoy  = sum(d.get("n_pedidos",0) for d in data_hoy if d.get("canal")=="flex")
    col_hoy   = sum(d.get("n_pedidos",0) for d in data_hoy if d.get("canal")=="colecta")

    # ── Ranking operarios ──────────────────────────────────────────────────────
    ranking = {}
    ranking_flex = {}
    ranking_col  = {}
    for d in data:
        op = d.get("operario","—") or "—"
        p  = d.get("n_pedidos",0)
        ranking[op]      = ranking.get(op,0) + p
        if d.get("canal")=="flex":
            ranking_flex[op] = ranking_flex.get(op,0) + p
        elif d.get("canal")=="colecta":
            ranking_col[op]  = ranking_col.get(op,0) + p
    top_ops = sorted(ranking.items(), key=lambda x: x[1], reverse=True)[:10]

    # ── Top 5 productos ────────────────────────────────────────────────────────
    # Usa data_all (sin filtro de operario/canal) pero respetando el rango de fechas
    # para no mostrar datos de meses atrás como si fueran actuales
    conteo_skus = {}
    for d in data_all:
        # Solo dentro del rango de fechas seleccionado
        if not (desde <= d.get("ts","")[:10] <= hasta):
            continue
        skus_d = d.get("skus") or {}
        if not isinstance(skus_d, dict):
            continue
        for sku, qty in skus_d.items():
            try:
                conteo_skus[sku] = conteo_skus.get(sku, 0) + int(qty)
            except (TypeError, ValueError):
                pass

    top5_skus = sorted(conteo_skus.items(), key=lambda x: x[1], reverse=True)[:5]
    total_all  = sum(conteo_skus.values()) or 1

    # ── Por día ────────────────────────────────────────────────────────────────
    por_dia = {}
    for d in data:
        dia = d.get("ts","")[:10]
        if not dia: continue
        if dia not in por_dia:
            por_dia[dia] = {"flex":0,"colecta":0,"total":0,"lotes":0}
        c = d.get("canal","")
        por_dia[dia][c if c in ("flex","colecta") else "flex"] += d.get("n_pedidos",0)
        por_dia[dia]["total"] += d.get("n_pedidos",0)
        por_dia[dia]["lotes"] += 1

    # ── Operarios únicos para el filtro ───────────────────────────────────────
    ops_unicos = sorted({d.get("operario","—") or "—" for d in data_all})

    # ── Generar HTML ──────────────────────────────────────────────────────────
    MEDAL = ["🥇","🥈","🥉","4️⃣","5️⃣","6️⃣","7️⃣","8️⃣","9️⃣","🔟"]

    ranking_html = ""
    for i,(op,peds) in enumerate(top_ops):
        med     = MEDAL[i] if i < len(MEDAL) else str(i+1)
        fx      = ranking_flex.get(op,0)
        cl      = ranking_col.get(op,0)
        col     = "var(--warning)" if i==0 else "var(--text-2)" if i==1 else "#CD7F32" if i==2 else "var(--accent)"
        pct     = int(peds / (total_pedidos or 1) * 100)
        ranking_html += f"""
        <tr>
          <td style="color:{col};font-weight:800;font-size:20px;width:40px">{med}</td>
          <td style="font-weight:700;font-size:14px">{_e(op)}</td>
          <td><span style="color:var(--flex);font-weight:700">⚡ {fx}</span></td>
          <td><span style="color:var(--colecta);font-weight:700">🚚 {cl}</span></td>
          <td style="font-weight:800;color:{col};font-size:16px">{peds}</td>
          <td style="width:120px">
            <div style="background:var(--surface);border-radius:4px;height:8px">
              <div style="background:{col};height:8px;border-radius:4px;width:{pct}%"></div>
            </div>
            <span style="font-size:10px;color:var(--text-3)">{pct}%</span>
          </td>
        </tr>"""

    # Intentar cargar nombres de SKUs desde el Excel guardado en /data
    _sku_nombres_top5 = {}
    try:
        _cfg_xl = _cargar_config_app()
        _b64_xl = _cfg_xl.get("excel_b64","")
        if _b64_xl:
            import openpyxl as _opxl, io as _io2, base64 as _b64m
            _wb5 = _opxl.load_workbook(
                _io2.BytesIO(_b64m.b64decode(_b64_xl)), read_only=True)
            _hoja5 = next((s for s in _wb5.sheetnames
                           if s.strip().lower() == "productos"), None)
            if _hoja5:
                _ws5 = _wb5[_hoja5]
                _csku = 1; _cnom = 2
                for _fh in _ws5.iter_rows(max_row=5, values_only=True):
                    if not _fh: continue
                    _hh = [str(v).strip().upper() if v else "" for v in _fh]
                    if "SKU" in _hh:
                        _csku = _hh.index("SKU")
                        for _ni, _hn in enumerate(_hh):
                            if _hn in ("NOMBRE","PRODUCTO","TITULO","TÍTULO"):
                                _cnom = _ni; break
                        break
                for _fila5 in _ws5.iter_rows(min_row=2, values_only=True):
                    if not _fila5 or len(_fila5) <= _csku: continue
                    _sk5 = str(_fila5[_csku] or "").strip().upper()
                    _nm5 = str(_fila5[_cnom] if len(_fila5) > _cnom else "").strip()
                    if _sk5 and _nm5:
                        _sku_nombres_top5[_sk5] = _nm5[:40]
    except Exception:
        pass

    top5_html = ""
    COLORS5 = ["var(--warning)","var(--text-2)","#CD7F32","var(--accent)","var(--flex)"]
    for i,(sku,qty) in enumerate(top5_skus):
        pct = int(qty/total_all*100)
        col = COLORS5[i]
        nombre_sku = _sku_nombres_top5.get(sku.upper(), "")
        nom_html   = (f'<div style="font-size:11px;color:var(--text-2)">{_e(nombre_sku)}</div>'
                      if nombre_sku else "")
        top5_html += f"""
        <tr>
          <td style="color:{col};font-weight:800;font-size:20px;width:40px">{MEDAL[i]}</td>
          <td>
            <code style="background:var(--bg);padding:3px 8px;border-radius:4px;
                color:{col};font-size:13px">{_e(sku)}</code>
            {nom_html}
          </td>
          <td style="font-weight:700;font-size:15px">{qty:,}</td>
          <td style="width:150px">
            <div style="background:var(--surface);border-radius:4px;height:8px">
              <div style="background:{col};height:8px;border-radius:4px;width:{pct}%"></div>
            </div>
            <span style="font-size:10px;color:var(--text-3)">{pct}%</span>
          </td>
        </tr>"""

    # ── Tabla de lotes con order_ids ──────────────────────────────────────────
    lotes_html = ""
    for d in sorted(data, key=lambda x: x.get("ts",""), reverse=True)[:100]:
        canal     = d.get("canal","")
        canal_c   = "var(--flex)" if canal=="flex" else "var(--colecta)"
        canal_txt = "⚡ Flex" if canal=="flex" else "🚚 Colecta"
        op        = d.get("operario","—") or "—"
        dur_min   = int(d.get("duracion_seg",0)//60)
        orders    = d.get("order_ids",[]) or []
        # Compatibilidad: los lotes viejos guardaban strings, los nuevos dicts
        _norm = []
        for o in orders:
            if isinstance(o, dict):
                _norm.append(o)
            else:
                _norm.append({"order_id": str(o), "pack_id": "",
                              "shipping_id": "", "comprador": ""})
        orders = _norm

        # String para el buscador: incluye order_id, pack_id y shipping_id
        orders_str = " ".join(
            f"{o.get('order_id','')} {o.get('pack_id','')} "
            f"{o.get('shipping_id','')}" for o in orders)

        # Mostrar hasta 5 con order_id + shipping_id
        orders_disp = " ".join(
            f'<code style="background:var(--bg);padding:1px 5px;border-radius:3px;'
            f'font-size:10px;color:{canal_c}" '
            f'title="pack: {_e(o.get("pack_id","-"))} | envío: {_e(o.get("shipping_id","-"))}">'
            f'{_e(o.get("order_id",""))}</code>'
            for o in orders[:5]
        )
        if len(orders) > 5:
            orders_disp += f' <span style="color:var(--text-3);font-size:10px">+{len(orders)-5} más</span>'
        lotes_html += f"""<tr data-orders="{_e(orders_str)}"
              data-ts="{_e(d.get('ts',''))}"
              data-canal="{_e(canal)}"
              data-operario="{_e(op)}">
          <td style="font-size:12px">{_e(d.get('ts',''))}</td>
          <td><span style="color:{canal_c};font-weight:700">{canal_txt}</span></td>
          <td style="font-weight:600">{_e(op)}</td>
          <td style="font-weight:700">{_e(d.get('n_pedidos',0))}</td>
          <td>{_e(d.get('total_uds',0))}</td>
          <td>{dur_min} min</td>
          <td style="max-width:300px;overflow:hidden">{orders_disp if orders_disp else
            '<span style="color:var(--border);font-size:11px">Sin datos</span>'}</td>
        </tr>"""

    dias_html = ""
    for dia,vals in sorted(por_dia.items(), reverse=True)[:30]:
        tot  = vals["total"]
        fx   = vals.get("flex",0)
        cl   = vals.get("colecta",0)
        pct_f = int(fx/tot*100) if tot else 0
        dias_html += f"""
        <tr>
          <td style="font-weight:600">{_e(dia)}</td>
          <td style="color:var(--text-3)">{vals['lotes']}</td>
          <td style="color:var(--flex);font-weight:700">⚡ {fx}</td>
          <td style="color:var(--colecta);font-weight:700">🚚 {cl}</td>
          <td style="font-weight:800">{tot}</td>
          <td style="width:120px">
            <div style="background:var(--surface);border-radius:4px;height:8px;position:relative">
              <div style="background:var(--flex);height:8px;border-radius:4px 0 0 4px;
                   width:{pct_f}%;display:inline-block"></div><div style="background:var(--colecta);
                   height:8px;border-radius:0 4px 4px 0;
                   width:{100-pct_f}%;display:inline-block"></div>
            </div>
          </td>
        </tr>"""

    ops_opts = "".join(
        f'<option value="{_e(o)}" {"selected" if op_fil==o.lower() else ""}>{_e(o)}</option>'
        for o in ops_unicos)

    titulo_tienda = (f" — {_esc_tpl(cuenta_sesion)}" if cuenta_sesion != "todas"
                     else " — Todas las tiendas")
    if tienda_ver:
        titulo_tienda = " — " + _esc_tpl(str(_tiendas[tienda_ver].get("nombre") or tienda_ver))

    return render_template_string("""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Logibot — Estadísticas</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);padding:20px 16px}
.topbar{display:flex;justify-content:space-between;align-items:center;
  margin-bottom:20px;flex-wrap:wrap;gap:10px}
h1{color:var(--accent);font-size:22px;font-weight:900}
.sub{color:var(--text-3);font-size:12px;margin-top:2px}
.nav{display:flex;gap:8px}
.nav a{background:var(--surface);color:var(--text-2);text-decoration:none;
  padding:7px 14px;border-radius:8px;font-size:12px;font-weight:600;
  transition:background .2s}
.nav a:hover{background:var(--border);color:var(--text)}
.nav a.active{background:var(--accent);color:white}
/* Filtros */
.filters{background:var(--surface);border-radius:12px;padding:14px 16px;
  margin-bottom:20px;display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
.filters label{font-size:11px;color:var(--text-2);font-weight:700;
  text-transform:uppercase;display:block;margin-bottom:4px}
.filters input,.filters select{background:var(--bg);border:1px solid var(--border);
  color:var(--text);border-radius:8px;padding:8px 10px;font-size:13px;outline:none}
.filters input:focus,.filters select:focus{border-color:var(--accent)}
.btn-f{background:var(--accent);color:white;border:none;border-radius:8px;
  padding:9px 20px;font-size:13px;font-weight:700;cursor:pointer}
.btn-f:hover{background:var(--colecta)}
/* KPIs */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));
  gap:10px;margin-bottom:20px}
.kpi{background:var(--surface);border-radius:12px;padding:14px 16px;
  border-left:4px solid;position:relative;overflow:hidden}
.kpi .val{font-size:30px;font-weight:900;line-height:1}
.kpi .lbl{font-size:10px;color:var(--text-3);margin-top:3px;font-weight:700;
  text-transform:uppercase;letter-spacing:.05em}
.kpi .sub2{font-size:11px;color:var(--text-3);margin-top:2px}
/* Progreso hoy */
.hoy-bar{background:var(--surface);border-radius:12px;padding:16px;margin-bottom:20px}
.hoy-bar h2{font-size:13px;color:var(--text-2);font-weight:700;text-transform:uppercase;
  letter-spacing:.05em;margin-bottom:12px}
.canal-row{display:flex;align-items:center;gap:10px;margin-bottom:8px}
.canal-row .nombre{width:80px;font-size:12px;font-weight:700}
.canal-row .bar{flex:1;background:var(--bg);border-radius:6px;height:20px;
  overflow:hidden;position:relative}
.canal-row .fill{height:100%;border-radius:6px;transition:width .5s}
.canal-row .num{width:50px;text-align:right;font-size:13px;font-weight:800}
/* Cards */
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:20px}
@media(max-width:800px){.grid2{grid-template-columns:1fr}}
.card{background:var(--surface);border-radius:12px;padding:18px}
.card h2{font-size:13px;font-weight:700;color:var(--text-2);text-transform:uppercase;
  letter-spacing:.05em;margin-bottom:14px}
table{width:100%;border-collapse:collapse}
th{background:var(--bg);padding:9px 10px;text-align:left;font-size:10px;
  color:var(--text-3);font-weight:700;text-transform:uppercase;letter-spacing:.05em}
td{padding:10px;font-size:13px;border-bottom:1px solid var(--bg)}
tr:last-child td{border-bottom:none}
tr:hover td{background:rgba(30,58,138,.03)}
</style>""" + _HEAD_PANEL + """</head><body>

""" + _barra_panel("estadisticas") + """
<div class="topbar">
  <div>
    <h1>Estadísticas""" + titulo_tienda + """</h1>
    <div class="sub">{{ desde }} al {{ hasta }} · {{ total_lotes }} lotes · {{ "{:,}".format(total_pedidos) }} pedidos</div>
  </div>
</div>

<!-- ── AUTORIZACIONES PENDIENTES ────────────────────────────────────────── -->
<div id="auth-container" style="margin-bottom:16px;display:none">
  <div style="background:var(--flex-soft);border:2px solid var(--flex);border-radius:12px;
       padding:16px 20px">
    <div style="display:flex;justify-content:space-between;align-items:center;
         margin-bottom:12px;flex-wrap:wrap;gap:8px">
      <div style="display:flex;align-items:center;gap:10px">
        <span style="font-size:22px">🔐</span>
        <div>
          <div style="font-weight:800;font-size:15px;color:var(--accent)">
            Solicitudes de Autorización Pendientes
          </div>
          <div style="font-size:11px;color:var(--flex)">
            Un colector necesita tu aprobación para pasar a Fase 2
          </div>
        </div>
      </div>
    </div>
    <div id="auth-lista" style="display:flex;flex-wrap:wrap;gap:10px"></div>
  </div>
</div>

<!-- ── ALERTAS SIN STOCK ────────────────────────────────────────────────── -->
<div id="alertas-container" style="margin-bottom:20px;display:none">
  <div style="background:var(--warning-soft);border:2px solid var(--naranja);border-radius:12px;
       padding:16px 20px">
    <div style="display:flex;justify-content:space-between;align-items:center;
         margin-bottom:12px;flex-wrap:wrap;gap:8px">
      <div style="display:flex;align-items:center;gap:10px">
        <span style="font-size:24px">⚠️</span>
        <div>
          <div style="font-weight:800;font-size:16px;color:var(--naranja)">
            ⚠️ Alertas del Depósito
          </div>
          <div style="font-size:11px;color:var(--naranja);margin-top:2px">
            <span style="background:var(--naranja);padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700">SIN STOCK</span>
            = producto suspendido &nbsp;|&nbsp;
            <span style="background:var(--danger);padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700">FASE 2</span>
            = faltante al pasar a packing
          </div>
          <div id="alertas-ts" style="font-size:11px;color:var(--naranja)"></div>
        </div>
        <span id="alertas-badge" style="background:var(--danger);color:white;
              font-weight:800;font-size:13px;padding:4px 10px;
              border-radius:20px;min-width:28px;text-align:center"></span>
      </div>
      <div style="display:flex;gap:8px">
        <button onclick="marcarLeidas()" style="background:var(--naranja);color:white;
          border:none;padding:7px 14px;border-radius:8px;cursor:pointer;
          font-weight:700;font-size:12px">✅ Marcar como leídas</button>
        <button onclick="limpiarAlertas()" style="background:var(--surface-3);color:var(--text-3);
          border:none;padding:7px 14px;border-radius:8px;cursor:pointer;
          font-size:12px">🗑 Limpiar todas</button>
      </div>
    </div>
    <div id="alertas-lista" style="display:grid;
         grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px">
    </div>
  </div>
</div>

<!-- Filtros -->
<form method="GET" action="/estadisticas">
<div class="filters">
  """ + sel_tienda + """
  <div><label>Desde</label>
    <input type="date" name="desde" value="{{ desde }}"></div>
  <div><label>Hasta</label>
    <input type="date" name="hasta" value="{{ hasta }}"></div>
  <div><label>Operario</label>
    <select name="operario">
      <option value="">Todos</option>{{ ops_opts | safe }}
    </select></div>
  <div><label>Canal</label>
    <select name="canal">
      <option value="" {% if not canal_f %}selected{% endif %}>Todos</option>
      <option value="flex" {% if canal_f=="flex" %}selected{% endif %}>⚡ Flex</option>
      <option value="colecta" {% if canal_f=="colecta" %}selected{% endif %}>🚚 Colecta</option>
    </select></div>
  <button type="submit" class="btn-f">🔍 Filtrar</button>
</div>
</form>

<!-- KPIs -->
<div class="kpis">
  <div class="kpi" style="border-color:var(--flex)">
    <div class="val" style="color:var(--flex)">{{ total_lotes }}</div>
    <div class="lbl">Lotes</div>
    <div class="sub2">{{ lotes_hoy }} hoy</div>
  </div>
  <div class="kpi" style="border-color:var(--info)">
    <div class="val" style="color:var(--info)">{{ "{:,}".format(total_pedidos) }}</div>
    <div class="lbl">Pedidos</div>
    <div class="sub2">{{ peds_hoy }} hoy</div>
  </div>
  <div class="kpi" style="border-color:var(--success-hover)">
    <div class="val" style="color:var(--success-hover)">{{ "{:,}".format(total_uds) }}</div>
    <div class="lbl">Unidades</div>
  </div>
  <div class="kpi" style="border-color:var(--flex)">
    <div class="val" style="color:var(--flex)">{{ flex_peds }}</div>
    <div class="lbl">⚡ Flex</div>
    <div class="sub2">{{ flex_lotes }} lotes</div>
  </div>
  <div class="kpi" style="border-color:var(--colecta)">
    <div class="val" style="color:var(--colecta)">{{ col_peds }}</div>
    <div class="lbl">🚚 Colecta</div>
    <div class="sub2">{{ col_lotes }} lotes</div>
  </div>
  <div class="kpi" style="border-color:var(--warning)">
    <div class="val" style="color:var(--warning)">{{ prom_min }}</div>
    <div class="lbl">Min prom/lote</div>
  </div>
</div>

<!-- Progreso de hoy: Flex vs Colecta -->
<div class="hoy-bar">
  <h2>📅 Progreso de hoy — {{ lotes_hoy }} lotes · {{ peds_hoy }} pedidos</h2>
  {% set total_h = flex_hoy + col_hoy or 1 %}
  <div class="canal-row">
    <div class="nombre" style="color:var(--flex)">⚡ FLEX</div>
    <div class="bar">
      <div class="fill" style="background:var(--flex);
           width:{{ (flex_hoy/total_h*100)|int }}%"></div>
    </div>
    <div class="num" style="color:var(--flex)">{{ flex_hoy }}</div>
  </div>
  <div class="canal-row">
    <div class="nombre" style="color:var(--colecta)">🚚 COLECTA</div>
    <div class="bar">
      <div class="fill" style="background:var(--colecta);
           width:{{ (col_hoy/total_h*100)|int }}%"></div>
    </div>
    <div class="num" style="color:var(--colecta)">{{ col_hoy }}</div>
  </div>
</div>

<!-- Ranking + Top5 -->
<div class="grid2">
  <div class="card">
    <h2>🏅 Top Colectores</h2>
    <table>
      <thead><tr>
        <th>#</th><th>Operario</th>
        <th>⚡Flex</th><th>🚚Col</th>
        <th>Total</th><th>%</th>
      </tr></thead>
      <tbody>{{ ranking_html | safe }}</tbody>
    </table>
  </div>
  <div class="card">
    <h2>📦 Top 5 Productos más procesados</h2>
    <table>
      <thead><tr>
        <th>#</th><th>SKU</th>
        <th>Unidades</th><th>%</th>
      </tr></thead>
      <tbody>{{ top5_html | safe }}</tbody>
    </table>
  </div>
</div>

<!-- Flex vs Colecta por día -->
<div class="card" style="margin-bottom:20px">
  <h2>⚡ FLEX vs 🚚 COLECTA — por día{% if desde == hasta %} · {{ desde }} (hoy){% else %} · {{ desde }} → {{ hasta }}{% endif %}</h2>
  <table>
    <thead><tr>
      <th>Fecha</th><th>Lotes</th>
      <th>⚡ Flex</th><th>🚚 Colecta</th>
      <th>Total</th><th>Proporción</th>
    </tr></thead>
    <tbody>{{ dias_html | safe }}</tbody>
  </table>
</div>


<script>
const BASE = window.location.origin;
const KEY_ALERTAS = '""" + ("" if tienda_ver else (_clave_para_panel(_tn_de_sesion()) or "")) + """';
let _alertas_previas = 0;
let _audio_ctx = null;

function _beep_alerta() {
  try {
    if (!_audio_ctx) _audio_ctx = new (window.AudioContext||window.webkitAudioContext)();
    [440,550,660].forEach((f,i)=>{
      const o=_audio_ctx.createOscillator(),g=_audio_ctx.createGain();
      o.connect(g);g.connect(_audio_ctx.destination);
      o.frequency.value=f;o.type='sine';
      const t=_audio_ctx.currentTime+i*0.18;
      g.gain.setValueAtTime(0.4,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.15);
      o.start(t);o.stop(t+0.15);
    });
  } catch(e){}
}

function _card(a) {
  const leida=a.leida?'opacity:.5;':'';
  const esFase2=a.tipo==='faltante_fase2';
  const border=esFase2?'var(--danger)':'var(--naranja)';
  const bg=esFase2?'var(--danger-soft)':'var(--warning-soft)';
  const badge=esFase2
    ?`<span style="background:var(--danger);color:white;font-size:9px;font-weight:800;
        padding:2px 6px;border-radius:4px;margin-left:4px">FASE 2</span>`
    :`<span style="background:var(--naranja);color:white;font-size:9px;font-weight:800;
        padding:2px 6px;border-radius:4px;margin-left:4px">SIN STOCK</span>`;
  const img=a.img_url
    ?`<img src="${a.img_url}"
        onclick="abrirLightbox('${a.img_url}','${(a.nombre||a.sku).replace(/'/g,"")}')"
        style="width:56px;height:56px;object-fit:cover;border-radius:6px;
               cursor:zoom-in;transition:transform .15s"
        onmouseover="this.style.transform='scale(1.08)'"
        onmouseout="this.style.transform='scale(1)'"
        onerror="this.style.display='none'">`
    :`<div style="width:56px;height:56px;background:var(--surface-3);border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:22px">📦</div>`;
  return `<div style="background:${bg};border:1px solid ${border};border-radius:10px;padding:12px;${leida}">
    <div style="display:flex;gap:10px;align-items:flex-start">
      ${img}
      <div style="flex:1;min-width:0">
        <div style="display:flex;align-items:center;flex-wrap:wrap;gap:4px">
          <span style="font-weight:800;font-size:13px;color:var(--naranja);
            white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
            max-width:120px">${a.nombre||a.sku}</span>${badge}
        </div>
        <code style="background:var(--warning-soft);padding:2px 6px;border-radius:4px;
              font-size:11px;color:${border}">${a.sku}</code>
        <div style="font-size:11px;color:var(--text-3);margin-top:3px">
          Faltan: <b style="color:${border}">×${a.cantidad}</b>
          ${!esFase2&&a.order_id?'· #'+a.order_id:''}
        </div>
        ${(a.pedidos_afectados&&a.pedidos_afectados.length>0)?`
        <div style="margin-top:5px;font-size:10px">
          <div style="color:var(--text-2);margin-bottom:2px">Pedidos afectados:</div>
          ${a.pedidos_afectados.slice(0,3).map(p=>`
            <div style="background:rgba(0,0,0,.3);border-radius:4px;
                 padding:2px 5px;margin-bottom:2px;color:var(--text-3)">
              <b style="color:${border}">#${p.order_id}</b>
              <span style="color:var(--text-2);font-size:9px"> — ${p.contenido||''}</span>
            </div>`).join('')}
          ${a.pedidos_afectados.length>3?
            `<div style="color:var(--text-3);font-size:9px">+${a.pedidos_afectados.length-3} más</div>`:''}
        </div>`:''}
        <div style="font-size:10px;color:var(--text-3)">${a.operario?'👤 '+a.operario+' · ':''}${a.ts?a.ts.slice(11,16):''}</div>
      </div>
    </div>
  </div>`;
}

// ── AUTORIZACIONES — polling cada 5s ──────────────────────────────────────
async function _poll_auth() {
  // Ajustar intervalo según modo descanso (se setea abajo)
  try {
    const r = await fetch(BASE+'/api/auth/pendientes',
      {headers:{'X-API-Key':KEY_ALERTAS}});
    const d = await r.json();
    // Modo descanso: espaciar polling a 60s
    _int_auth = d.descanso ? 60000 : 5000;
    const ct = document.getElementById('auth-container');
    const li = document.getElementById('auth-lista');
    if (!ct||!li) return;
    const pend = d.pendientes||[];
    if (pend.length>0) {
      ct.style.display='block';
      li.innerHTML=pend.map(p=>`
        <div style="background:var(--flex-soft);border:1px solid var(--flex);border-radius:10px;
             padding:14px;min-width:220px;flex:1">
          <div style="font-size:22px;font-weight:900;color:var(--accent);
               letter-spacing:3px;text-align:center;margin-bottom:6px">
            🔑 ${p.token}
          </div>
          <div style="font-size:12px;color:var(--accent);margin-bottom:4px">
            👤 ${p.operario||'Operario'} · ${p.ts}
          </div>
          <div style="font-size:11px;color:var(--flex);margin-bottom:10px">
            ${p.incompletos&&p.incompletos.length>0
              ?p.incompletos.slice(0,3).map(i=>
                `<span style="background:var(--flex-soft);padding:1px 5px;border-radius:4px;
                 margin-right:3px">${i.sku} ${i.colectado}/${i.requerido}</span>`
              ).join(''):'Artículos incompletos'}
          </div>
          <button onclick="aprobarAuth('${p.token}')"
            style="width:100%;background:var(--accent);color:white;border:none;
                   padding:9px;border-radius:8px;cursor:pointer;
                   font-weight:700;font-size:13px;margin-bottom:6px">
            ✅ Autorizar paso a Fase 2
          </button>
          <button onclick="rechazarAuth('${p.token}')"
            style="width:100%;background:var(--surface);color:var(--text-2);border:1px solid var(--border);
                   padding:7px;border-radius:8px;cursor:pointer;
                   font-size:12px">
            ✕ Cerrar solicitud
          </button>
        </div>`).join('');
    } else {
      ct.style.display='none';
    }
  } catch(e){}
}

async function aprobarAuth(token) {
  try {
    const r=await fetch(BASE+'/api/auth/aprobar/'+token,
      {method:'POST',headers:{'X-API-Key':KEY_ALERTAS}});
    const d=await r.json();
    if(d.ok) _poll_auth();
  } catch(e){}
}

async function rechazarAuth(token) {
  try {
    await fetch(BASE+'/api/auth/rechazar/'+token,
      {method:'POST',headers:{'X-API-Key':KEY_ALERTAS}});
    _poll_auth();
  } catch(e){}
}

_poll_auth();
// Auth: 5s en horario laboral, 60s en descanso
let _int_auth = 5000;
function _ciclo_auth() {
  _poll_auth().finally(() => setTimeout(_ciclo_auth, _int_auth));
}
_ciclo_auth();

// ── ALERTAS SIN STOCK — polling cada 15s ──────────────────────────────────
async function _poll() {
  try {
    const r=await fetch(BASE+'/api/alertas/sin-stock',{headers:{'X-API-Key':KEY_ALERTAS}});
    const d=await r.json();
    if(!d.ok) return;
    const nl=d.no_leidas||0;
    const ct=document.getElementById('alertas-container');
    const li=document.getElementById('alertas-lista');
    const bg=document.getElementById('alertas-badge');
    const ts=document.getElementById('alertas-ts');
    const alertas_no_leidas = d.alertas ? d.alertas.filter(a=>!a.leida) : [];
    if(nl > 0){
      // Solo mostrar el container si hay alertas NO LEÍDAS
      ct.style.display='block';
      bg.textContent=nl+' nuevas';
      bg.style.display='inline-block';
      li.innerHTML=alertas_no_leidas.slice().reverse().slice(0,20).map(_card).join('');
      if(alertas_no_leidas.length>0&&alertas_no_leidas[alertas_no_leidas.length-1].ts)
        ts.textContent='Última: '+alertas_no_leidas[alertas_no_leidas.length-1].ts;
      if(nl>_alertas_previas&&_alertas_previas>=0){
        _beep_alerta();
        document.title='⚠️ ('+nl+') Sin Stock — Logibot';
      }
    } else {
      // No hay no-leídas → ocultar el container
      ct.style.display='none';
      bg.textContent='';
      bg.style.display='none';
      document.title='📊 Estadísticas — Logibot';
    }
    _alertas_previas=nl;
  } catch(e){}
}

async function marcarLeidas(){
  try {
    await fetch(BASE+'/api/alertas/sin-stock/leer',{method:'POST',headers:{'X-API-Key':KEY_ALERTAS}});
    _alertas_previas = 0;
    document.title = '📊 Estadísticas — Logibot';
    // Ocultar el container y el badge inmediatamente
    const ct = document.getElementById('alertas-container');
    const bg = document.getElementById('alertas-badge');
    if (ct) ct.style.display = 'none';
    if (bg) { bg.textContent=''; bg.style.display='none'; }
    // Actualizar el bell-badge también
    const bell = document.getElementById('bell-badge');
    if (bell) { bell.textContent=''; bell.style.display='none'; }
    const btn = document.getElementById('bell-btn');
    if (btn) btn.style.color = '';
  } catch(e) { console.error('Error al marcar leídas:', e); }
}
async function limpiarAlertas(){
  if(!confirm('¿Limpiar todas las alertas?'))return;
  await fetch(BASE+'/api/alertas/sin-stock/limpiar',{method:'POST',headers:{'X-API-Key':KEY_ALERTAS}});
  _alertas_previas=0;document.getElementById('alertas-container').style.display='none';
  document.title='📊 Estadísticas — Logibot';
}

_poll();
// Alertas: 15s en horario laboral, 120s en descanso
let _int_alertas = 15000;
function _ciclo_alertas() {
  _poll().finally(() => setTimeout(_ciclo_alertas, _int_alertas));
}
_ciclo_alertas();
document.addEventListener('click',()=>{
  if(!_audio_ctx)_audio_ctx=new(window.AudioContext||window.webkitAudioContext)();
},{once:true});

// ── LIGHTBOX — ampliar imagen al hacer clic ───────────────────────────────
function abrirLightbox(url, titulo) {
  // Crear overlay si no existe
  let lb = document.getElementById('lb-overlay');
  if (!lb) {
    lb = document.createElement('div');
    lb.id = 'lb-overlay';
    lb.style.cssText = [
      'position:fixed','top:0','left:0','width:100%','height:100%',
      'background:rgba(0,0,0,.88)','display:flex','flex-direction:column',
      'align-items:center','justify-content:center',
      'z-index:9999','cursor:zoom-out','padding:20px','box-sizing:border-box'
    ].join(';');
    lb.innerHTML = `
      <div id="lb-titulo" style="color:var(--text);font-size:14px;font-weight:700;
           margin-bottom:12px;text-align:center;max-width:90%"></div>
      <img id="lb-img" src="" alt=""
           style="max-width:90vw;max-height:80vh;border-radius:12px;
                  box-shadow:0 8px 40px rgba(0,0,0,.6);object-fit:contain">
      <div style="color:var(--text-3);font-size:12px;margin-top:12px">
        Clic o ESC para cerrar
      </div>`;
    lb.addEventListener('click', cerrarLightbox);
    document.body.appendChild(lb);
    document.addEventListener('keydown', function(e){
      if(e.key==='Escape') cerrarLightbox();
    });
  }
  document.getElementById('lb-img').src    = url;
  document.getElementById('lb-titulo').textContent = titulo || '';
  lb.style.display = 'flex';
  document.body.style.overflow = 'hidden';
}

function cerrarLightbox() {
  const lb = document.getElementById('lb-overlay');
  if (lb) lb.style.display = 'none';
  document.body.style.overflow = '';
}
</script>
<!-- ── LOTE EN VIVO — panel del supervisor ────────────────────────────────── -->
<div id="lote-vivo-container" style="margin-bottom:20px;display:none"></div>

<script>
async function _poll_lote_vivo() {
  try {
    const r = await fetch(BASE + '/api/lote-en-vivo', {
      headers: {'X-API-Key': KEY_ALERTAS}});
    const d = await r.json();
    const ct = document.getElementById('lote-vivo-container');
    // Modo descanso: espaciar el polling a 5 minutos
    if (d.descanso) {
      _intervalo_vivo = 300000;   // 5 min
      ct.style.display = 'none';
      return;
    }
    _intervalo_vivo = 5000;        // 5s en horario laboral
    if (!d.ok || !d.lotes || d.lotes.length === 0) {
      ct.style.display = 'none';
      return;
    }
    ct.style.display = 'block';
    ct.innerHTML = d.lotes.map(L => {
      const canalColor = L.canal === 'flex' ? 'var(--flex)' : 'var(--colecta)';
      const canalTxt   = L.canal === 'flex' ? '⚡ Flex' : '🚚 Colecta';
      const faseTxt    = L.fase === 1 ? 'FASE 1: COLECTA' : 'FASE 2: PACKING';
      const faseColor  = L.fase === 1 ? 'var(--warning)' : 'var(--success)';

      // Barra de progreso
      const barra = `
        <div style="background:var(--bg);border-radius:8px;height:22px;
             overflow:hidden;position:relative;margin:8px 0">
          <div style="background:linear-gradient(90deg,${canalColor},${faseColor});
               height:100%;width:${L.pct}%;transition:width .4s"></div>
          <div style="position:absolute;inset:0;display:flex;align-items:center;
               justify-content:center;font-size:12px;font-weight:800;color:var(--text);
               text-shadow:0 1px 3px rgba(0,0,0,.8)">
            ${L.skus_ok} / ${L.total_skus} SKUs  ·  ${L.pct}%
          </div>
        </div>`;

      // Tiempo estimado
      let tiempoTxt = '';
      if (L.mins_estimados > 0) {
        const restante = Math.max(0, L.mins_estimados - L.mins_transcurridos);
        const colorT = restante > 0 ? 'var(--text-2)' : 'var(--warning)';
        tiempoTxt = `
          <div style="font-size:12px;color:${colorT};margin-top:4px">
            ⏱ ${L.mins_transcurridos} min transcurridos
            &nbsp;·&nbsp; estimado ${L.mins_estimados} min
            ${restante > 0 ? `&nbsp;·&nbsp; <b>~${restante} min restantes</b>` :
                             '&nbsp;·&nbsp; <b>excedido</b>'}
          </div>
          <div style="font-size:10px;color:var(--text-3)">${L.est_fuente}</div>`;
      } else {
        tiempoTxt = `<div style="font-size:12px;color:var(--text-2);margin-top:4px">
          ⏱ ${L.mins_transcurridos} min transcurridos</div>`;
      }

      // Últimos escaneos
      const scans = (L.ultimos_scans || []).map(s => `
        <div style="display:flex;gap:8px;align-items:center;padding:3px 0;
             font-size:11px;color:var(--text-3)">
          <span style="color:var(--success)">✔</span>
          <code style="color:${canalColor};font-size:10px">${s.sku}</code>
          <span style="color:var(--text-2);flex:1;overflow:hidden;
                text-overflow:ellipsis;white-space:nowrap">${s.nombre}</span>
          <span style="color:var(--text-3);font-size:10px">${s.ts}</span>
        </div>`).join('') || '<div style="color:var(--text-3);font-size:11px">Sin escaneos aún</div>';

      // Faltantes
      const falt = (L.faltantes || []).slice(0,5).map(f => `
        <div style="font-size:11px;color:var(--text-2);padding:2px 0">
          <code style="color:var(--warning);font-size:10px">${f.sku}</code>
          &nbsp;${f.nombre}&nbsp;
          <b style="color:var(--danger)">×${f.falta}</b>
        </div>`).join('');
      const faltExtra = L.n_faltantes > 5 ?
        `<div style="color:var(--text-3);font-size:10px">+${L.n_faltantes-5} más</div>` : '';

      return `
      <div class="card" style="border-left:4px solid ${canalColor};padding:16px">
        <div style="display:flex;justify-content:space-between;
             align-items:flex-start;flex-wrap:wrap;gap:10px;margin-bottom:6px">
          <div>
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
              <span style="background:var(--danger);color:white;font-size:10px;
                    font-weight:800;padding:2px 8px;border-radius:10px;
                    animation:pulso 2s infinite">● EN VIVO</span>
              <span style="font-size:16px;font-weight:800;color:var(--text)">
                👤 ${L.operario}</span>
              <span style="color:${canalColor};font-weight:700">${canalTxt}</span>
              <span style="background:${faseColor};color:white;font-size:10px;
                    font-weight:700;padding:2px 8px;border-radius:6px">
                ${faseTxt}</span>
            </div>
            ${tiempoTxt}
          </div>
          <div style="text-align:right">
            <div style="font-size:22px;font-weight:800;color:${faseColor}">
              ${L.pct}%</div>
            <div style="font-size:11px;color:var(--text-3)">
              ${L.n_pedidos} pedidos · ${L.total_uds} uds</div>
          </div>
        </div>

        ${barra}

        <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;
             margin-top:10px">
          <div>
            <div style="font-size:10px;font-weight:700;color:var(--text-3);
                 margin-bottom:4px">ÚLTIMOS ESCANEADOS</div>
            ${scans}
          </div>
          <div>
            <div style="font-size:10px;font-weight:700;color:var(--text-3);
                 margin-bottom:4px">FALTAN (${L.n_faltantes})</div>
            ${falt || '<div style="color:var(--success);font-size:11px">✅ Todo colectado</div>'}
            ${faltExtra}
          </div>
        </div>
      </div>`;
    }).join('');
  } catch(e) {
    // silencioso
  }
}
_poll_lote_vivo();
// Polling adaptativo: 5s en horario laboral, 5min en descanso
let _intervalo_vivo = 5000;
function _ciclo_vivo() {
  _poll_lote_vivo().then(() => {
    setTimeout(_ciclo_vivo, _intervalo_vivo);
  }).catch(() => {
    setTimeout(_ciclo_vivo, _intervalo_vivo);
  });
}
_ciclo_vivo();
</script>
<style>
@keyframes pulso {
  0%,100% { opacity: 1; }
  50%     { opacity: .4; }
}
</style>

<!-- ── Buscador de ventas ML ──────────────────────────────────────────────── -->
<div class="card" style="margin-bottom:20px">
  <h2>🔍 Buscar número de venta MeLi</h2>
  <div style="display:flex;gap:10px;align-items:center;margin-bottom:14px;flex-wrap:wrap">
    <input type="text" id="buscar-venta"
           placeholder="Ej: 2000017587387720"
           style="background:var(--bg);border:1px solid var(--border);color:var(--text);
                  border-radius:8px;padding:10px 14px;font-size:14px;
                  flex:1;min-width:200px;outline:none"
           onkeydown="if(event.key==='Enter')buscarVenta()">
    <button onclick="buscarVenta()"
      style="background:var(--accent);color:white;border:none;padding:10px 20px;
             border-radius:8px;cursor:pointer;font-weight:700;font-size:13px">
      🔍 Buscar
    </button>
    <button onclick="limpiarBusquedaVenta()"
      style="background:var(--border);color:var(--text-2);border:none;padding:10px 14px;
             border-radius:8px;cursor:pointer;font-size:13px">
      ✕ Limpiar
    </button>
  </div>
  <div id="res-busqueda"></div>
</div>

<!-- ── Historial de lotes ─────────────────────────────────────────────────── -->
<div class="card" style="margin-bottom:20px">
  <h2>📋 Historial de lotes — quién preparó qué pedido{% if desde == hasta %} · {{ desde }} (hoy){% else %} · {{ desde }} → {{ hasta }}{% endif %}</h2>
  <div style="overflow-x:auto">
  <table id="tabla-lotes">
    <thead><tr>
      <th>Fecha/Hora</th><th>Canal</th><th>Operario</th>
      <th>Pedidos</th><th>Uds</th><th>Duración</th>
      <th>Números de venta MeLi</th>
    </tr></thead>
    <tbody>{{ lotes_html | safe }}</tbody>
  </table>
  </div>
</div>

<script>
function limpiarBusquedaVenta() {
  document.getElementById('buscar-venta').value = '';
  document.getElementById('res-busqueda').innerHTML = '';
  document.querySelectorAll('#tabla-lotes tbody tr[data-orders]')
    .forEach(f => f.style.display = '');
}

function buscarVenta() {
  const q = document.getElementById('buscar-venta').value.trim().replace(/ /g,'');
  const res = document.getElementById('res-busqueda');
  const filas = document.querySelectorAll('#tabla-lotes tbody tr[data-orders]');

  // Sin búsqueda: mostrar todas las filas de nuevo
  if (!q) { res.innerHTML=''; filas.forEach(f => f.style.display=''); return; }
  res.innerHTML = '<div style="color:var(--text-2);padding:8px">Buscando...</div>';

  // Buscar en la tabla de lotes y ocultar las filas que no coinciden
  const encontrados = [];
  filas.forEach(f => {
    const coincide = (f.dataset.orders||'').replace(/ /g,'').includes(q);
    f.style.display = coincide ? '' : 'none';
    if (coincide) {
      encontrados.push({
        ts:       f.dataset.ts       || '',
        canal:    f.dataset.canal    || '',
        operario: f.dataset.operario || '—',
      });
    }
  });

  if (encontrados.length === 0) {
    res.innerHTML = `<div style="background:var(--surface);border:1px solid var(--danger);
      border-radius:8px;padding:14px;color:var(--danger-hover)">
      ❌ Venta <b>#${q}</b> no encontrada en el rango de fechas actual.<br>
      <span style="font-size:11px;color:var(--text-3)">Ampliá el filtro Desde/Hasta arriba y volvé a buscar.</span>
    </div>`;
    return;
  }

  res.innerHTML = encontrados.map(r => {
    const cc = r.canal==='flex'?'var(--flex)':'var(--colecta)';
    const ct = r.canal==='flex'?'⚡ Flex':'🚚 Colecta';
    return `<div style="background:var(--success-soft);border:1px solid var(--success);
         border-radius:8px;padding:14px;margin-bottom:8px">
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
        <span style="font-size:28px">✅</span>
        <div>
          <div style="font-weight:800;color:var(--success);font-size:16px">
            Venta #${q} encontrada
          </div>
          <div style="font-size:13px;color:var(--text-2);margin-top:6px">
            👤 <b style="color:var(--text);font-size:15px">${r.operario}</b>
            &nbsp;·&nbsp;
            <span style="color:${cc};font-weight:700">${ct}</span>
            &nbsp;·&nbsp;
            📅 ${r.ts}
          </div>
        </div>
      </div>
    </div>`;
  }).join('');
}
</script>

</body></html>""",
        desde=desde, hasta=hasta, total_lotes=total_lotes,
        total_pedidos=total_pedidos, total_uds=total_uds,
        flex_peds=flex_peds, col_peds=col_peds,
        flex_lotes=flex_lotes, col_lotes=col_lotes,
        prom_min=prom_min, lotes_hoy=lotes_hoy,
        peds_hoy=peds_hoy, flex_hoy=flex_hoy, col_hoy=col_hoy,
        canal_f=canal_f, ops_opts=ops_opts,
        ranking_html=ranking_html, top5_html=top5_html,
        dias_html=dias_html,
        lotes_html=lotes_html)



@app.route("/config")
def panel_config():
    """Panel web de configuración de la app — Excel, etiqueta, código supervisor."""
    usuario_panel = session.get("admin_panel_usuario")
    if not usuario_panel:
        return redirect("/admin/usuarios")

    rol_sesion = session.get("admin_panel_rol","supervisor")
    cfg        = _cargar_config_app()
    key        = _clave_para_panel(_tn_de_sesion())

    excel_info = ""
    if cfg.get("excel_ts"):
        excel_info = (f"Archivo: <b>{_e(cfg.get('excel_filename','planilla.xlsx'))}</b> · "
                      f"{_e(cfg.get('excel_size',0)//1024)} KB · "
                      f"Subido: {_e(cfg.get('excel_ts',''))}")

    return render_template_string("""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Logibot — Configuración</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);padding:20px 16px}
.topbar{display:flex;justify-content:space-between;align-items:center;
  margin-bottom:24px;flex-wrap:wrap;gap:10px}
h1{color:var(--accent);font-size:22px;font-weight:900}
.sub{color:var(--text-3);font-size:12px;margin-top:2px}
.nav{display:flex;gap:8px}
.nav a{background:var(--surface);color:var(--text-2);text-decoration:none;
  padding:7px 14px;border-radius:8px;font-size:12px;font-weight:600}
.nav a.active{background:var(--accent);color:white}
.nav a:hover{background:var(--border);color:var(--text)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:20px}
@media(max-width:700px){.grid{grid-template-columns:1fr}}
.card{background:var(--surface);border-radius:12px;padding:20px}
.card h2{font-size:14px;font-weight:700;color:var(--text-2);text-transform:uppercase;
  letter-spacing:.05em;margin-bottom:16px}
label{display:block;color:var(--text-2);font-size:12px;font-weight:600;
  text-transform:uppercase;margin-bottom:5px;margin-top:12px}
input,select,textarea{width:100%;padding:9px 12px;background:var(--bg);
  border:1px solid var(--border);color:var(--text);border-radius:8px;
  font-size:13px;outline:none;font-family:inherit}
input:focus,select:focus,textarea:focus{border-color:var(--accent)}
.btn{padding:10px 20px;border:none;border-radius:8px;font-size:13px;
  font-weight:700;cursor:pointer;transition:background .2s}
.btn-blue{background:var(--accent);color:white}.btn-blue:hover{background:var(--colecta)}
.btn-green{background:var(--success);color:white}.btn-green:hover{background:var(--success-hover)}
.btn-row{display:flex;gap:8px;margin-top:14px;flex-wrap:wrap}
#msg-etiqueta,#msg-excel,#msg-supervisor{margin-top:10px;font-size:13px;
  min-height:20px;padding:6px 10px;border-radius:6px;display:none}
.ok-msg{background:rgba(16,185,129,.15);color:var(--success);border:1px solid var(--success-hover)}
.err-msg{background:rgba(239,68,68,.15);color:var(--danger-hover);border:1px solid var(--danger)}
.info{background:var(--accent-soft);border-radius:8px;padding:10px 14px;
  font-size:12px;color:var(--accent);margin-bottom:12px}
.pos-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px;margin-top:6px}
.pos-btn{padding:8px;background:var(--bg);border:2px solid var(--border);
  color:var(--text-2);border-radius:8px;cursor:pointer;font-size:11px;
  text-align:center;transition:all .2s}
.pos-btn.active{border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}
.pos-btn:hover{border-color:var(--accent);color:var(--accent)}
.preview-box{background:var(--bg);border:1px solid var(--border);border-radius:8px;
  padding:16px;margin-top:12px;min-height:80px;position:relative;
  font-size:11px;color:var(--text-3)}
</style>""" + _HEAD_PANEL + """</head><body>

""" + _barra_panel("config") + """
<div class="topbar">
  <div>
    <h1>Configuración de la app</h1>
    <div class="sub">Ajustes sincronizados con todas las PCs automáticamente</div>
  </div>
</div>

<div class="grid">

<!-- ── EXCEL DE PASILLOS ──────────────────────────────────────────────────── -->
<div class="card">
  <h2>📋 Excel de Pasillos</h2>
  <div class="info">{{ excel_info | safe if excel_info else "⚠ No hay Excel subido aún." }}</div>
  <label>Subir nuevo Excel de pasillos (.xlsx)</label>
  <input type="file" id="excel-file" accept=".xlsx,.xls">
  <div class="btn-row">
    <button class="btn btn-green" onclick="subirExcel()">⬆ Subir Excel</button>
  </div>
  <div id="msg-excel"></div>
</div>

<!-- ── CÓDIGO SUPERVISOR ──────────────────────────────────────────────────── -->
<div class="card">
  <h2>🔑 Código Supervisor</h2>
  <div class="info">
    El código se pide para pasar a Fase 2 y para imprimir etiquetas individuales.<br>
    <b>Mínimo 4 caracteres.</b>
  </div>
  <label>Código actual</label>
  <input type="password" id="cod-actual" placeholder="••••">
  <label>Código nuevo</label>
  <input type="password" id="cod-nuevo" placeholder="••••">
  <label>Confirmar nuevo</label>
  <input type="password" id="cod-confirmar" placeholder="••••">
  <div class="btn-row">
    <button class="btn btn-blue" onclick="cambiarCodigo()">💾 Cambiar código</button>
  </div>
  <div id="msg-supervisor"></div>
</div>

</div>

<!-- ── PERSONALIZACIÓN DE ETIQUETAS ──────────────────────────────────────── -->
<div class="card" style="margin-bottom:20px">
  <h2>🏷 Personalización de Etiquetas</h2>
  <div class="grid" style="margin-bottom:0">

    <div>
      <label>Logo (PNG/JPG)</label>
      <input type="file" id="logo-file" accept=".png,.jpg,.jpeg"
             onchange="previsualizarLogo(this)">
      <div id="logo-preview" style="margin-top:8px"></div>

      <label style="margin-top:12px">Posición del logo</label>
      <div class="pos-grid" id="pos-grid">
        <div class="pos-btn" data-pos="superior_izq" onclick="selPos(this)">↖ Sup. Izq</div>
        <div class="pos-btn" data-pos="superior_centro" onclick="selPos(this)">↑ Sup. Centro</div>
        <div class="pos-btn" data-pos="superior_der" onclick="selPos(this)">↗ Sup. Der</div>
        <div class="pos-btn" data-pos="inferior_izq" onclick="selPos(this)">↙ Inf. Izq</div>
        <div class="pos-btn" data-pos="inferior_centro" onclick="selPos(this)">↓ Inf. Centro</div>
        <div class="pos-btn" data-pos="inferior_der" onclick="selPos(this)">↘ Inf. Der</div>
      </div>

      <label>Tamaño del logo (% del ancho de la etiqueta)</label>
      <div style="font-size:11px;color:var(--text-2);margin-bottom:6px">
        Recomendado: <b>12-20%</b>. Máximo 35%. El logo se centra automáticamente arriba
        de la etiqueta y mantiene su proporción original sin distorsión.
      </div>
      <input type="number" id="logo-size" value="{{ cfg.get('etiqueta_logo_size', 18) }}"
             min="5" max="35" step="1">
    </div>

    <div>
      <label>Texto adicional en la etiqueta</label>
      <textarea id="etiqueta-texto" rows="3"
                placeholder="Ej: NOMBRE DE LA TIENDA · Tel: 099 000 000"
                >{{ cfg.get('etiqueta_texto','') }}</textarea>

      <label>Posición del texto</label>
      <select id="texto-pos">
        <option value="abajo" {{ 'selected' if cfg.get('etiqueta_texto_pos','abajo')=='abajo' else '' }}>
          Abajo de la etiqueta</option>
        <option value="arriba" {{ 'selected' if cfg.get('etiqueta_texto_pos','abajo')=='arriba' else '' }}>
          Arriba de la etiqueta</option>
      </select>

      <div class="preview-box" id="preview-etiqueta">
        <span style="color:var(--text-3);font-size:11px">Vista previa de la etiqueta</span>
      </div>
    </div>
  </div>

  <div class="btn-row" style="margin-top:16px">
    <button class="btn btn-blue" onclick="guardarEtiqueta()">💾 Guardar personalización</button>
  </div>
  <div id="msg-etiqueta"></div>
</div>

<script>
const KEY  = '""" + key + """';
const BASE = window.location.origin;
let _logob64 = ''; let _logoext = '';
let _logoPos = '""" + (cfg.get('etiqueta_logo_pos') if cfg.get('etiqueta_logo_pos') in
    ('superior_izq','superior_centro','superior_der','inferior_izq','inferior_centro',
     'inferior_der') else 'superior_izq') + """';

// Marcar posición actual
document.querySelectorAll('.pos-btn').forEach(b => {
  if (b.dataset.pos === _logoPos) b.classList.add('active');
});

function selPos(el) {
  document.querySelectorAll('.pos-btn').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  _logoPos = el.dataset.pos;
}

function previsualizarLogo(input) {
  const file = input.files[0]; if (!file) return;
  const reader = new FileReader();
  reader.onload = e => {
    _logob64 = e.target.result.split(',')[1];
    _logoext = '.' + file.name.split('.').pop().toLowerCase();
    document.getElementById('logo-preview').innerHTML =
      '<img src="' + e.target.result + '" style="max-height:60px;border-radius:6px;margin-top:4px">';
  };
  reader.readAsDataURL(file);
}

function mostrar(id, msg, ok) {
  const el = document.getElementById(id);
  el.textContent = msg; el.style.display = 'block';
  el.className = ok ? 'ok-msg' : 'err-msg';
  setTimeout(() => el.style.display = 'none', 4000);
}

async function guardarEtiqueta() {
  const body = {
    etiqueta_logo_pos:  _logoPos,
    etiqueta_logo_size: parseInt(document.getElementById('logo-size').value) || 18,
    etiqueta_texto:     document.getElementById('etiqueta-texto').value.trim(),
    etiqueta_texto_pos: document.getElementById('texto-pos').value,
  };
  if (_logob64) { body.etiqueta_logo_b64 = _logob64; body.etiqueta_logo_ext = _logoext; }
  try {
    const r = await fetch(BASE+'/api/config-app', {
      method:'POST', headers:{'Content-Type':'application/json','X-API-Key':KEY},
      body: JSON.stringify(body)
    });
    const d = await r.json();
    mostrar('msg-etiqueta', d.ok ? '✅ '+d.msg : '❌ '+d.msg, d.ok);
  } catch(e) { mostrar('msg-etiqueta', 'Error: '+e, false); }
}

async function subirExcel() {
  const file = document.getElementById('excel-file').files[0];
  if (!file) { mostrar('msg-excel','Seleccioná un archivo .xlsx primero', false); return; }
  const reader = new FileReader();
  reader.onload = async e => {
    const b64 = e.target.result.split(',')[1];
    try {
      const r = await fetch(BASE+'/api/config-app/excel', {
        method:'POST', headers:{'Content-Type':'application/json','X-API-Key':KEY},
        body: JSON.stringify({excel_b64: b64, filename: file.name})
      });
      const d = await r.json();
      if (d.ok) {
        mostrar('msg-excel', '✅ '+d.msg+' ('+d.size_kb+' KB · '+d.ts+')', true);
        setTimeout(() => location.reload(), 2000);
      } else mostrar('msg-excel', '❌ '+d.msg, false);
    } catch(e) { mostrar('msg-excel', 'Error: '+e, false); }
  };
  reader.readAsDataURL(file);
}

async function cambiarCodigo() {
  const actual    = document.getElementById('cod-actual').value.trim();
  const nuevo     = document.getElementById('cod-nuevo').value.trim();
  const confirmar = document.getElementById('cod-confirmar').value.trim();
  if (!actual) { mostrar('msg-supervisor','Ingresá el código actual',false); return; }
  if (!nuevo || nuevo.length < 4) { mostrar('msg-supervisor','Mínimo 4 caracteres',false); return; }
  if (nuevo !== confirmar) { mostrar('msg-supervisor','Los códigos nuevos no coinciden',false); return; }
  try {
    // Verificar código actual
    const r1 = await fetch(BASE+'/api/config-app', {
      headers:{'X-API-Key':KEY}});
    const d1 = await r1.json();
    const cod_actual_guardado = d1.config?.codigo_supervisor || '1234';
    if (actual !== cod_actual_guardado) {
      mostrar('msg-supervisor','❌ El código actual es incorrecto',false); return; }
    // Guardar nuevo
    const r2 = await fetch(BASE+'/api/config-app', {
      method:'POST', headers:{'Content-Type':'application/json','X-API-Key':KEY},
      body: JSON.stringify({codigo_supervisor: nuevo})
    });
    const d2 = await r2.json();
    if (d2.ok) {
      mostrar('msg-supervisor','✅ Código supervisor actualizado',true);
      document.getElementById('cod-actual').value='';
      document.getElementById('cod-nuevo').value='';
      document.getElementById('cod-confirmar').value='';
    } else mostrar('msg-supervisor','❌ '+d2.msg, false);
  } catch(e) { mostrar('msg-supervisor','Error: '+e, false); }
}
</script></body></html>""",
        cfg=cfg, excel_info=excel_info)


@app.route("/facturacion")
def panel_facturacion():
    """Panel web de facturación (solo supervisores): facturas CFE (PDF) → la venta de ML con el mismo
    nombre y monto. La página vive en templates/facturacion.html."""
    if not session.get("admin_panel_usuario") or not _fact_es_supervisor():
        return redirect("/admin/usuarios")
    html = _leer_template("facturacion.html")
    if isinstance(html, tuple):                 # plantilla faltante: el error que arma _leer_template
        return html
    return (html.replace("__CLAVE_PANEL__", json.dumps(_clave_para_panel(_tn_de_sesion())))
                .replace("__BARRA_PANEL__", _barra_panel("facturacion")))



# ══════════════════════════════════════════════════════════════════════════════
# ALERTAS SIN STOCK — notificaciones en tiempo real para el supervisor
# ══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
# AUTORIZACION REMOTA — supervisor aprueba desde el panel web
# ══════════════════════════════════════════════════════════════════════════════

_auth_pendientes = {}  # {token: {aprobado, ts, operario, incompletos}}


@app.route("/api/auth/solicitar", methods=["POST"])
@requiere_api_key
def api_auth_solicitar():
    """
    La app registra una solicitud de autorización cuando necesita código supervisor.
    Devuelve un token único que la app usa para hacer polling.
    """
    import uuid, datetime as _dt
    data      = request.get_json(silent=True) or {}
    token     = str(uuid.uuid4())[:8].upper()
    operario  = data.get("operario","")
    incompletos = data.get("incompletos", [])  # [{sku, colectado, requerido}]

    _auth_pendientes[token] = {
        "token":       token,
        "aprobado":    False,
        "ts":          _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3))).strftime("%H:%M:%S"),
        "operario":    operario,
        "incompletos": incompletos,
        "_tid":        _tn().tid,
    }
    logger.info(f"[AUTH-REMOTA] Solicitud {token} de {operario}")
    return jsonify({"ok": True, "token": token})


@app.route("/api/auth/estado/<token>", methods=["GET"])
@requiere_api_key
def api_auth_estado(token):
    """La app hace polling para saber si el supervisor aprobó."""
    sol = _auth_pendientes.get(token)
    if not sol or sol.get("_tid", "") != _tn().tid:
        return jsonify({"ok": False, "msg": "Token no encontrado"}), 404
    return jsonify({"ok": True, "aprobado": sol["aprobado"]})


@app.route("/api/auth/aprobar/<token>", methods=["POST"])
@requiere_api_key
def api_auth_aprobar(token):
    """El supervisor aprueba desde el panel web."""
    sol = _auth_pendientes.get(token)
    if not sol or sol.get("_tid", "") != _tn().tid:
        return jsonify({"ok": False, "msg": "Solicitud no encontrada"}), 404
    sol["aprobado"] = True
    logger.info(f"[AUTH-REMOTA] Token {token} aprobado por panel web")
    return jsonify({"ok": True, "msg": f"Autorización {token} aprobada"})


@app.route("/api/auth/pendientes", methods=["GET"])
@requiere_api_key
def api_auth_pendientes():
    """Lista de solicitudes pendientes para el panel web."""
    if _en_modo_descanso():
        return jsonify({"ok": True, "pendientes": [], "descanso": True})
    pendientes = [v for v in _auth_pendientes.values()
                  if not v["aprobado"] and v.get("_tid", "") == _tn().tid]
    return jsonify({"ok": True, "pendientes": pendientes})


@app.route("/api/auth/rechazar/<token>", methods=["POST"])
@requiere_api_key
def api_auth_rechazar(token):
    """El supervisor cierra/rechaza una solicitud desde el panel web."""
    if token in _auth_pendientes and _auth_pendientes[token].get("_tid", "") == _tn().tid:
        _auth_pendientes.pop(token, None)
        logger.info(f"[AUTH-REMOTA] Token {token} rechazado/cerrado por panel web")
    return jsonify({"ok": True})


def _cargar_alertas() -> list:
    try:
        _ap = _tpath(ALERTAS_PATH)
        if os.path.exists(_ap):
            with open(_ap, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _guardar_alertas(data: list):
    try:
        with open(_tpath(ALERTAS_PATH), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"[ALERTAS] Error guardando: {e}")


@app.route("/api/alertas/sin-stock", methods=["POST"])
@requiere_api_key
def api_alertas_sin_stock():
    """Recibe alertas de sin stock desde la app de escritorio."""
    import datetime as _dt
    data     = request.get_json(silent=True) or {}
    alertas  = data.get("alertas", [])
    operario = data.get("operario","")
    if not alertas:
        return jsonify({"ok": False, "msg": "Sin alertas"}), 400

    existentes = _cargar_alertas()
    ts   = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tipo = data.get("tipo","sin_stock")
    for a in alertas:
        existentes.append({
            "ts":               ts,
            "sku":              a.get("sku",""),
            "nombre":           a.get("nombre",""),
            "cantidad":         a.get("cantidad",1),
            "img_url":          a.get("img_url",""),
            "order_id":         a.get("order_id",""),
            "operario":         operario,
            "tipo":             a.get("tipo", tipo),
            "pedidos_afectados": a.get("pedidos_afectados",[]),
            "leida":            False,
        })
    # Conservar solo las últimas 200
    if len(existentes) > 200:
        existentes = existentes[-200:]
    _guardar_alertas(existentes)
    logger.info(f"[ALERTAS] {len(alertas)} sin stock de {operario}")
    return jsonify({"ok": True, "total": len(existentes)})


@app.route("/api/alertas/sin-stock", methods=["GET"])
@requiere_api_key
def api_alertas_get():
    """Devuelve alertas sin stock (no leídas primero)."""
    alertas  = _cargar_alertas()
    no_leidas = [a for a in alertas if not a.get("leida")]
    return jsonify({"ok": True, "alertas": alertas,
                    "no_leidas": len(no_leidas)})


@app.route("/api/alertas/sin-stock/leer", methods=["POST"])
@requiere_api_key
def api_alertas_marcar_leidas():
    """Marca todas las alertas como leídas."""
    alertas = _cargar_alertas()
    for a in alertas:
        a["leida"] = True
    _guardar_alertas(alertas)
    return jsonify({"ok": True})


@app.route("/api/alertas/sin-stock/limpiar", methods=["POST"])
@requiere_api_key
def api_alertas_limpiar():
    """Elimina todas las alertas (después de resolverlas)."""
    _guardar_alertas([])
    return jsonify({"ok": True})


def _startup():
    _cargar_sku_db()
    _cargar_usuarios()
    _cargar_tokens_persistidos()

    # ── Corrección automática: si "admin" tiene rol "supervisor", cambiarlo a "admin"
    # Esto corrige usuarios creados antes de que existiera el rol "admin"
    global _usuarios
    cambiado = False
    for u in _usuarios:
        if u.get("usuario","").lower() == "admin" and u.get("rol") != "admin":
            logger.info(f"[STARTUP] Corrigiendo rol de '{u['usuario']}': "
                        f"{u['rol']} → admin")
            u["rol"]       = "admin"
            u["cuenta_id"] = u.get("cuenta_id","todas") or "todas"
            cambiado = True
    if cambiado:
        _guardar_usuarios()
        logger.info("[STARTUP] usuarios.json actualizado con rol admin")
    # Siempre se leen ambas fuentes y se fusionan por cuenta (la más fresca
    # gana): antes el archivo solo se miraba si la variable de entorno estaba
    # vacía, y una tienda agregada en runtime se perdía en el siguiente deploy.
    _cargar_tokens_local()
    _tiendas_cargar()
    _asegurar_primaria()
    if _cuentas:
        nicks = [t.get("nickname","?") for t in _cuentas.values()]
        logger.info(f"[STARTUP] Tokens cargados: {nicks}")
        for cid in list(_cuentas.keys()):
            tok = _cuentas[cid]
            exp = tok.get("expires_at")
            if exp and isinstance(exp, str):
                try:
                    tok["expires_at"] = datetime.fromisoformat(exp)
                except Exception:
                    tok["expires_at"] = datetime.now() + timedelta(hours=1)
                _cuentas[cid] = tok
        threading.Thread(target=_refresh_pedidos_worker,    daemon=True).start()
        # Carga inicial — corre UNA VEZ aunque sea modo descanso
        threading.Thread(target=_carga_inicial_pedidos, daemon=True,
                         name="CargaInicial").start()
        threading.Thread(target=_sync_pedidos_ml_periodico, daemon=True).start()
        # Hilo de mantenimiento de tokens — corre SIEMPRE (incluso en descanso)
        threading.Thread(target=_mantener_tokens_vivos, daemon=True,
                         name="TokenKeepAlive").start()
        logger.info("[TOKEN] Hilo de mantenimiento de tokens iniciado (cada 30min)")
        threading.Thread(target=_warmup_matutino,           daemon=True).start()
        logger.info("[STARTUP] Threads activos: sync ML + warmup 6:45AM")
    else:
        logger.warning("[STARTUP] Sin tokens. Conectar ML desde la app.")

    def _lote_restaurable(est_data):
        """No revivir como 'activo' un lote ya completado o demasiado viejo
        (p.ej. el de ayer): eso hacía que el móvil arrastrara su colecta."""
        if not (est_data.get("cargado") and est_data.get("grupos")):
            return False
        if est_data.get("colecta_completa"):
            logger.info("[STARTUP] Lote omitido: colecta_completa")
            return False
        ini = est_data.get("inicio_ts") or ""
        if ini:
            try:
                edad_h = (datetime.now() - datetime.fromisoformat(ini)).total_seconds() / 3600
                if edad_h > 12:
                    logger.info(f"[STARTUP] Lote omitido: inicio_ts hace {edad_h:.1f} h")
                    return False
            except Exception:
                pass   # inicio_ts ilegible → restaurar igual (seguridad legacy)
        return True

    try:
        with open(LOTE_PATH) as f:
            data = json.load(f)
        if "canales" in data:
            for canal, est_data in data["canales"].items():
                if _lote_restaurable(est_data):
                    _estados_canal[canal] = est_data
                    logger.info(f"[STARTUP] Canal '{canal}' restaurado: {est_data.get('total_skus',0)} SKUs")
        elif _lote_restaurable(data):
            _estados_canal["default"] = data
            _estado.update(data)
            logger.info(f"[STARTUP] Lote legacy restaurado: {data.get('total_skus',0)} SKUs")
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"[STARTUP] Error restaurando lote: {e}")

    # Lotes de tiendas nuevas (tiendas/<id>/lote_estado.json)
    try:
        _base_t = os.path.join(DATA_DIR, "tiendas")
        for _tid in (os.listdir(_base_t) if os.path.isdir(_base_t) else []):
            _rt = os.path.join(_base_t, _tid, "lote_estado.json")
            if _tid.startswith("t_") and os.path.exists(_rt):
                with open(_rt) as f:
                    _dt = json.load(f)
                for canal, est_data in (_dt.get("canales") or {}).items():
                    if _lote_restaurable(est_data):
                        _estados_canal[canal] = est_data
                        logger.info(f"[STARTUP] Lote de tienda '{canal}' restaurado")
    except Exception as e:
        logger.error(f"[STARTUP] Error restaurando lotes de tiendas: {e}")

_startup()


@app.route("/")
def index():
    if not _token_valido():
        return redirect("/auth/login")
    return _leer_template("app.html")


@app.route("/panel.css")
def panel_css():
    """Estilos comunes de los paneles (públicos: solo colores y formas)."""
    css = _leer_template("panel.css")
    if isinstance(css, tuple):
        return css
    resp = app.response_class(css, mimetype="text/css")
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@app.route("/manifest.json")
def manifest():
    _n = (_cargar_config_app(primaria=True).get("tienda_nombre") or "").strip()[:30]
    return jsonify({"name": _n or "Picking App", "short_name": _n or "Picking",
                    "start_url": "/movil", "display": "standalone",
                    "background_color": "#0F172A", "theme_color": "#1E293B",
                    "icons": [{"src": "/static/icon.png", "sizes": "192x192", "type": "image/png"}]})


@app.route("/movil")
def movil():
    return _leer_template("movil.html")


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    port  = int(os.environ.get("PORT", 5050))
    debug = os.environ.get("DEBUG","false").lower() == "true"
    if debug:
        app.run(host="0.0.0.0", port=port, debug=True)
    else:
        try:
            from waitress import serve
            logger.info(f"Servidor iniciado (waitress) en http://0.0.0.0:{port} — threads=16")
            serve(app, host="0.0.0.0", port=port, threads=16,
                  channel_timeout=60,   # antes 120 — liberar conexiones colgadas más rápido
                  connection_limit=100, # antes 200 — Railway tiene límite de recursos
                  cleanup_interval=5)   # antes 10 — limpiar más seguido
        except ImportError:
            logger.info(f"Servidor iniciado (flask dev) en http://0.0.0.0:{port}")
            app.run(host="0.0.0.0", port=port, debug=False)