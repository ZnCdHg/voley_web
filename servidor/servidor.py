"""
Servidor del Marcador Voley (backend).

Hace dos trabajos:
 1. Sirve la web (los archivos index.html, app.js, etc. de la carpeta de arriba).
 2. Ofrece una API en /api/... : direcciones que no devuelven páginas,
    sino DATOS en formato JSON. La web (app.js) las llama con fetch().

Los usuarios viven en una base de datos SQLite con su rol:
 admin      -> todo: gestiona usuarios
 presidente -> ve y guarda partidos
 entrenador -> ve y guarda partidos (borra solo los suyos)
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from functools import wraps

from flask import Flask, abort, jsonify, request, send_from_directory, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash, generate_password_hash

from agenda_api import agenda
from agenda_api import iniciar_bd as iniciar_bd_agenda

# ---------- Rutas de archivos ----------
CARPETA = os.path.dirname(os.path.abspath(__file__))      # .../voley_web/servidor
CARPETA_WEB = os.path.dirname(CARPETA)                     # .../voley_web
# Los datos viven junto al código; las pruebas los mandan a una carpeta temporal.
CARPETA_DATOS = os.environ.get("VOLEY_DATOS", CARPETA)
RUTA_BD = os.path.join(CARPETA_DATOS, "voley.db")
RUTA_CLAVE = os.path.join(CARPETA_DATOS, "clave_secreta.txt")
RUTA_CLAVE_ADMIN = os.path.join(CARPETA_DATOS, "clave_admin_inicial.txt")

ROLES = ("admin", "presidente", "entrenador")

# Los ÚNICOS archivos que se entregan a quien visite la web. Si añades uno
# nuevo (un icono, otra página...), apúntalo aquí o dará 404.
FICHEROS_WEB = {"index.html", "style.css", "partido.js", "api.js", "app.js"}

# Freno a quien prueba contraseñas: fallos permitidos en los últimos 15 minutos.
VENTANA_INTENTOS_MS = 15 * 60 * 1000
MAX_FALLOS = 5             # del mismo usuario desde la misma conexión
MAX_FALLOS_USUARIO = 30    # del mismo usuario desde cualquier sitio

MAX_BYTES_PARTIDO = 100_000   # un partido real ocupa 1 o 2 KB


class SesionSegura(SecureCookieSessionInterface):
    """Si la visita llega por HTTPS, la cookie solo viajará por HTTPS.

    En tu ordenador se prueba con http:// normal, y ahí no se puede exigir.
    """
    def get_cookie_secure(self, app):
        return request.headers.get("X-Forwarded-Proto", request.scheme) == "https"


# static_folder=None: Flask NO publica ninguna carpeta por su cuenta
app = Flask(__name__, static_folder=None)
app.session_interface = SesionSegura()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 1_000_000   # nadie necesita enviar más de 1 MB

# La clave secreta firma las cookies de sesión para que nadie pueda
# falsificarlas. Se genera una vez y se guarda en un archivo que NO
# se sube a GitHub (está en .gitignore).
if not os.path.exists(RUTA_CLAVE):
    with open(RUTA_CLAVE, "w") as f:
        f.write(secrets.token_hex(32))
with open(RUTA_CLAVE) as f:
    app.secret_key = f.read().strip()


# ---------- Base de datos ----------

def bd():
    """Abre una conexión a la base de datos."""
    conexion = sqlite3.connect(RUTA_BD)
    conexion.row_factory = sqlite3.Row   # las filas se leen como diccionarios
    return conexion


def iniciar_bd():
    """Crea las tablas si no existen, y el usuario admin la primera vez."""
    conexion = bd()
    conexion.executescript("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id         INTEGER PRIMARY KEY,
            nombre     TEXT NOT NULL,
            usuario    TEXT NOT NULL UNIQUE,
            clave_hash TEXT NOT NULL,
            rol        TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS partidos (
            id         INTEGER PRIMARY KEY,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id),
            guardado_en INTEGER NOT NULL,
            datos      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS intentos_login (
            usuario  TEXT NOT NULL,
            conexion TEXT NOT NULL,
            momento  INTEGER NOT NULL
        );
    """)
    hay_usuarios = conexion.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0]
    if hay_usuarios == 0:
        # La contraseña inicial es aleatoria: este código es público en GitHub,
        # y una fija la conocería cualquiera. En la base de datos no va la
        # contraseña sino su "hash", una huella de la que no se puede recuperar.
        clave = secrets.token_urlsafe(12)
        conexion.execute(
            "INSERT INTO usuarios (nombre, usuario, clave_hash, rol) VALUES (?, ?, ?, ?)",
            ("Administrador", "admin", generate_password_hash(clave), "admin"),
        )
        with open(RUTA_CLAVE_ADMIN, "w") as f:
            f.write(clave + "\n")
        os.chmod(RUTA_CLAVE_ADMIN, 0o600)   # solo la lee el dueño del archivo
        print(f"*** Creado el usuario 'admin'. Su contraseña está en {RUTA_CLAVE_ADMIN}:"
              " entra, cámbiala y borra ese archivo ***")
    conexion.commit()
    conexion.close()


# ---------- Protección de rutas ----------

def cuerpo_json():
    """El JSON recibido, o {} si no es un objeto."""
    cuerpo = request.get_json(silent=True)
    return cuerpo if isinstance(cuerpo, dict) else {}


def texto(cuerpo, campo):
    """Un campo de texto del JSON, o "" si falta o es de otro tipo."""
    valor = cuerpo.get(campo)
    return valor if isinstance(valor, str) else ""


def sello(fila):
    """Marca que ata la sesión a la contraseña actual.

    Al cambiar la contraseña cambia el hash, el sello deja de coincidir y
    todas las sesiones abiertas con la anterior se quedan fuera.
    """
    return hmac.new(app.secret_key.encode(), fila["clave_hash"].encode(), hashlib.sha256).hexdigest()


def abrir_sesion(fila):
    session["uid"] = fila["id"]     # esto crea la cookie de sesión
    session["sello"] = sello(fila)


def usuario_por_id(uid):
    conexion = bd()
    fila = conexion.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
    conexion.close()
    return fila


def usuario_actual():
    """Devuelve la fila del usuario con sesión abierta, o None."""
    uid = session.get("uid")
    if uid is None:
        return None
    fila = usuario_por_id(uid)
    if fila is None or not hmac.compare_digest(session.get("sello", ""), sello(fila)):
        return None
    return fila


def requiere_sesion(funcion):
    """Decorador: la ruta solo funciona con sesión iniciada."""
    @wraps(funcion)
    def envoltura(*args, **kwargs):
        usuario = usuario_actual()
        if usuario is None:
            return jsonify(error="Hace falta iniciar sesión"), 401
        return funcion(usuario, *args, **kwargs)
    return envoltura


def requiere_admin(funcion):
    """Decorador: la ruta solo funciona para el administrador."""
    @wraps(funcion)
    def envoltura(*args, **kwargs):
        usuario = usuario_actual()
        if usuario is None:
            return jsonify(error="Hace falta iniciar sesión"), 401
        if usuario["rol"] != "admin":
            return jsonify(error="Solo el administrador puede hacer esto"), 403
        return funcion(usuario, *args, **kwargs)
    return envoltura


def datos_publicos(usuario):
    """Lo que la web puede saber de un usuario (sin el hash de la clave)."""
    return {"id": usuario["id"], "nombre": usuario["nombre"],
            "usuario": usuario["usuario"], "rol": usuario["rol"]}


# ---------- La web ----------

# Seguridad: solo se entrega lo que está en FICHEROS_WEB. Antes se publicaba la
# carpeta entera y se prohibían /servidor y /.git, pero una dirección como
# /x/../servidor/voley.db se colaba. Es más seguro decir qué SÍ se puede
# descargar que intentar adivinar todo lo que no.
@app.get("/")
@app.get("/<path:nombre>")
def archivo_web(nombre="index.html"):
    if nombre not in FICHEROS_WEB:
        abort(404)
    return send_from_directory(CARPETA_WEB, nombre)


@app.errorhandler(413)
def demasiado_grande(_error):
    return jsonify(error="El envío es demasiado grande"), 413


# ---------- API: sesión ----------

def demasiados_fallos(conexion, usuario, origen):
    """¿Ha fallado ya demasiadas veces hace poco? De paso, olvida los fallos viejos."""
    conexion.execute("DELETE FROM intentos_login WHERE momento < ?",
                     (int(time.time() * 1000) - VENTANA_INTENTOS_MS,))
    total, desde_aqui = conexion.execute(
        "SELECT COUNT(*), COALESCE(SUM(conexion = ?), 0) FROM intentos_login WHERE usuario = ?",
        (origen, usuario),
    ).fetchone()
    return desde_aqui >= MAX_FALLOS or total >= MAX_FALLOS_USUARIO


@app.post("/api/login")
def login():
    cuerpo = cuerpo_json()
    usuario = texto(cuerpo, "usuario")[:100]
    # En PythonAnywhere todas las visitas llegan a través de su proxy, que
    # apunta la dirección verdadera en X-Real-IP.
    origen = request.headers.get("X-Real-IP", request.remote_addr or "")[:100]
    conexion = bd()
    try:
        if demasiados_fallos(conexion, usuario, origen):
            conexion.commit()
            return jsonify(error="Demasiados intentos. Espera 15 minutos y vuelve a probar"), 429
        fila = conexion.execute(
            "SELECT * FROM usuarios WHERE usuario = ?", (usuario,)
        ).fetchone()
        if fila is None or not check_password_hash(fila["clave_hash"], texto(cuerpo, "clave")):
            conexion.execute("INSERT INTO intentos_login (usuario, conexion, momento) VALUES (?, ?, ?)",
                             (usuario, origen, int(time.time() * 1000)))
            conexion.commit()
            return jsonify(error="Usuario o contraseña incorrectos"), 401
        conexion.execute("DELETE FROM intentos_login WHERE usuario = ? AND conexion = ?", (usuario, origen))
        conexion.commit()
    finally:
        conexion.close()
    abrir_sesion(fila)
    return jsonify(datos_publicos(fila))


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/yo")
@requiere_sesion
def yo(usuario):
    return jsonify(datos_publicos(usuario))


@app.post("/api/cambiar_clave")
@requiere_sesion
def cambiar_clave(usuario):
    cuerpo = cuerpo_json()
    if not check_password_hash(usuario["clave_hash"], texto(cuerpo, "actual")):
        return jsonify(error="La contraseña actual no es correcta"), 403
    nueva = texto(cuerpo, "nueva")
    if len(nueva) < 6:
        return jsonify(error="La nueva contraseña debe tener al menos 6 caracteres"), 400
    conexion = bd()
    conexion.execute("UPDATE usuarios SET clave_hash = ? WHERE id = ?",
                     (generate_password_hash(nueva), usuario["id"]))
    conexion.commit()
    conexion.close()
    abrir_sesion(usuario_por_id(usuario["id"]))   # las demás sesiones se cierran; esta sigue
    return jsonify(ok=True)


# ---------- API: partidos ----------

def es_entero(v):
    return isinstance(v, int) and not isinstance(v, bool)   # en Python, True también es un int


def lista_de(v, valido, minimo, maximo):
    return isinstance(v, list) and minimo <= len(v) <= maximo and all(valido(x) for x in v)


def partido_valido(p):
    """Comprueba todo lo que la web necesita para pintar un partido.

    El historial es común: uno mal formado lo estropearía para todo el club.
    """
    def eventos(v):   # quién anotó cada punto: 0 = local, 1 = visitante
        return lista_de(v, lambda e: es_entero(e) and e in (0, 1), 0, 500)
    return (
        isinstance(p, dict) and p.get("terminado") is True
        and p.get("modalidad") in ("4v4", "6v6", "playa")
        and lista_de(p.get("nombres"), lambda n: isinstance(n, str) and 0 < len(n) <= 40, 2, 2)
        and lista_de(p.get("colores"), lambda c: isinstance(c, str)
                     and re.fullmatch("#[0-9a-fA-F]{6}", c) is not None, 2, 2)
        and lista_de(p.get("sets"), es_entero, 2, 2)
        and lista_de(p.get("rachaMax"), es_entero, 2, 2)
        and lista_de(p.get("setsCerrados"), lambda x: isinstance(x, str) and len(x) <= 10, 1, 5)
        and lista_de(p.get("eventosPorSet"), eventos, len(p["setsCerrados"]), len(p["setsCerrados"]))
        and eventos(p.get("eventosSetActual"))
        and es_entero(p.get("inicioMs")) and es_entero(p.get("finMs"))
    )


@app.get("/api/partidos")
@requiere_sesion
def listar_partidos(usuario):
    conexion = bd()
    filas = conexion.execute("""
        SELECT partidos.id, partidos.guardado_en, partidos.datos,
               partidos.usuario_id, usuarios.nombre AS autor
        FROM partidos JOIN usuarios ON usuarios.id = partidos.usuario_id
        ORDER BY partidos.guardado_en DESC
    """).fetchall()
    conexion.close()
    return jsonify([{
        "id": f["id"],
        "guardadoEn": f["guardado_en"],
        "autor": f["autor"],
        "autorId": f["usuario_id"],
        "partido": json.loads(f["datos"]),
    } for f in filas])


@app.post("/api/partidos")
@requiere_sesion
def guardar_partido(usuario):
    partido = cuerpo_json().get("partido")
    if not isinstance(partido, dict) or not partido.get("terminado"):
        return jsonify(error="Solo se guardan partidos terminados"), 400
    datos = json.dumps(partido)
    if len(datos) > MAX_BYTES_PARTIDO or not partido_valido(partido):
        return jsonify(error="Los datos del partido no son correctos"), 400
    conexion = bd()
    conexion.execute(
        "INSERT INTO partidos (usuario_id, guardado_en, datos) VALUES (?, ?, ?)",
        (usuario["id"], int(time.time() * 1000), datos),
    )
    conexion.commit()
    conexion.close()
    return jsonify(ok=True)


@app.delete("/api/partidos/<int:partido_id>")
@requiere_sesion
def borrar_partido(usuario, partido_id):
    conexion = bd()
    fila = conexion.execute("SELECT usuario_id FROM partidos WHERE id = ?",
                            (partido_id,)).fetchone()
    if fila is None:
        conexion.close()
        return jsonify(error="Ese partido no existe"), 404
    # Un entrenador solo borra lo suyo; el admin, cualquier cosa
    if fila["usuario_id"] != usuario["id"] and usuario["rol"] != "admin":
        conexion.close()
        return jsonify(error="Solo puedes borrar tus propios partidos"), 403
    conexion.execute("DELETE FROM partidos WHERE id = ?", (partido_id,))
    conexion.commit()
    conexion.close()
    return jsonify(ok=True)


# ---------- API: gestión de usuarios (solo admin) ----------

@app.get("/api/usuarios")
@requiere_admin
def listar_usuarios(_admin):
    conexion = bd()
    filas = conexion.execute("SELECT * FROM usuarios ORDER BY nombre").fetchall()
    conexion.close()
    return jsonify([datos_publicos(f) for f in filas])


@app.post("/api/usuarios")
@requiere_admin
def crear_usuario(_admin):
    cuerpo = cuerpo_json()
    nombre = texto(cuerpo, "nombre").strip()
    usuario = texto(cuerpo, "usuario").strip().lower()
    clave = texto(cuerpo, "clave")
    rol = texto(cuerpo, "rol")
    if not nombre or not usuario:
        return jsonify(error="Faltan el nombre o el usuario"), 400
    if len(clave) < 6:
        return jsonify(error="La contraseña debe tener al menos 6 caracteres"), 400
    if rol not in ROLES:
        return jsonify(error="El rol debe ser admin, presidente o entrenador"), 400
    conexion = bd()
    try:
        conexion.execute(
            "INSERT INTO usuarios (nombre, usuario, clave_hash, rol) VALUES (?, ?, ?, ?)",
            (nombre, usuario, generate_password_hash(clave), rol),
        )
        conexion.commit()
    except sqlite3.IntegrityError:
        return jsonify(error="Ya existe un usuario con ese nombre de acceso"), 400
    finally:
        conexion.close()
    return jsonify(ok=True)


@app.delete("/api/usuarios/<int:usuario_id>")
@requiere_admin
def borrar_usuario(admin, usuario_id):
    if usuario_id == admin["id"]:
        return jsonify(error="No puedes borrarte a ti mismo"), 400
    conexion = bd()
    # Sus partidos se borran con él, para no dejar datos de un usuario inexistente
    conexion.execute("DELETE FROM partidos WHERE usuario_id = ?", (usuario_id,))
    borrado = conexion.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,)).rowcount
    conexion.commit()
    conexion.close()
    if borrado == 0:
        return jsonify(error="Ese usuario no existe"), 404
    return jsonify(ok=True)


# ---------- Arranque ----------

# La BD se prepara al IMPORTAR el módulo, no solo al ejecutarlo:
# en tu ordenador esto corre con "python servidor.py", pero en el
# host (PythonAnywhere) el módulo se importa y este if de abajo
# nunca se ejecuta.
iniciar_bd()

# La API de la app Agenda Familiar vive en agenda_api.py, con su propia BD.
app.register_blueprint(agenda)
iniciar_bd_agenda()

if __name__ == "__main__":
    # host 0.0.0.0 = acepta conexiones de otros aparatos de tu red (el móvil)
    app.run(host="0.0.0.0", port=5000, debug=False)
