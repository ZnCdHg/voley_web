"""
Pruebas de servidor.py: seguridad, sesiones y partidos.

Usan una carpeta temporal: no tocan voley.db ni agenda.db. Se lanzan con
    .venv/bin/python -m unittest test_servidor -v
desde la carpeta servidor.
"""

import os
import tempfile
import unittest

# Antes de importar servidor: al importarlo ya crea la base de datos.
CARPETA = tempfile.mkdtemp()
os.environ["VOLEY_DATOS"] = CARPETA

import agenda_api  # noqa: E402

agenda_api.RUTA_BD = os.path.join(CARPETA, "agenda.db")

import servidor  # noqa: E402

with open(servidor.RUTA_CLAVE_ADMIN) as f:
    CLAVE_INICIAL = f.read().strip()

PARTIDO = {
    "modalidad": "playa", "nombres": ["Local", "Visitante"], "colores": ["#2f81f7", "#000000"],
    "puntos": [21, 0], "sets": [2, 0], "setsCerrados": ["21-0", "21-0"],
    "eventosPorSet": [[0] * 21, [0] * 21], "eventosSetActual": [],
    "rachaActual": [21, 0], "rachaMax": [21, 0], "terminado": True, "guardado": False,
    "inicioMs": 1000, "finMs": 2000,
}


class ServidorTest(unittest.TestCase):
    def setUp(self):
        conexion = servidor.bd()
        conexion.executescript("DELETE FROM intentos_login; DELETE FROM partidos;")
        conexion.execute("UPDATE usuarios SET clave_hash = ? WHERE usuario = 'admin'",
                         (servidor.generate_password_hash(CLAVE_INICIAL),))
        conexion.commit()
        conexion.close()
        self.c = servidor.app.test_client()

    def entrar(self, clave=CLAVE_INICIAL, usuario="admin", cliente=None, ip="1.1.1.1", **extra):
        return (cliente or self.c).post("/api/login", json={"usuario": usuario, "clave": clave},
                                        headers={"X-Real-IP": ip, **extra})

    # ----- archivos -----

    def test_la_web_se_sirve(self):
        self.assertIn(b"Marcador Voley", self.c.get("/").data)
        for nombre in servidor.FICHEROS_WEB:
            self.assertEqual(self.c.get("/" + nombre).status_code, 200, nombre)

    def test_todo_lo_que_pide_la_portada_esta_permitido(self):
        import re
        html = self.c.get("/").get_data(as_text=True)
        pedidos = set(re.findall(r'(?:src|href)="([^"]+)"', html))
        self.assertTrue(pedidos)
        self.assertLessEqual(pedidos, servidor.FICHEROS_WEB)

    def test_lo_privado_no_se_descarga(self):
        for ruta in ("/servidor/servidor.py", "/x/../servidor/servidor.py", "/./servidor/servidor.py",
                     "/servidor%2Fservidor.py", "/.git/config", "/x/../.git/config", "/.gitignore"):
            self.assertEqual(self.c.get(ruta).status_code, 404, ruta)

    # ----- login -----

    def test_la_clave_inicial_no_es_conocida(self):
        self.assertEqual(self.entrar("admin123").status_code, 401)
        self.assertEqual(self.entrar().status_code, 200)

    def test_bloquea_tras_cinco_fallos_aunque_luego_acierte(self):
        for _ in range(servidor.MAX_FALLOS):
            self.assertEqual(self.entrar("mala").status_code, 401)
        self.assertEqual(self.entrar().status_code, 429)
        self.assertEqual(self.entrar(ip="2.2.2.2").status_code, 200)  # a los demás no les afecta

    def test_cambiar_de_conexion_no_da_intentos_infinitos(self):
        for i in range(servidor.MAX_FALLOS_USUARIO):
            self.assertEqual(self.entrar("mala", ip=f"9.9.9.{i}").status_code, 401)
        self.assertEqual(self.entrar(ip="8.8.8.8").status_code, 429)

    def test_el_bloqueo_caduca(self):
        for _ in range(servidor.MAX_FALLOS):
            self.entrar("mala")
        conexion = servidor.bd()
        conexion.execute("UPDATE intentos_login SET momento = momento - ?", (servidor.VENTANA_INTENTOS_MS + 1000,))
        conexion.commit()
        conexion.close()
        self.assertEqual(self.entrar().status_code, 200)

    def test_acertar_pone_el_contador_a_cero(self):
        for _ in range(3):
            for _ in range(servidor.MAX_FALLOS - 1):
                self.entrar("mala")
            self.assertEqual(self.entrar().status_code, 200)

    def test_datos_raros_no_rompen_el_login(self):
        for cuerpo in ([1], "x", {"usuario": ["a"], "clave": "x"}, {"usuario": "admin", "clave": 5}):
            self.assertEqual(self.c.post("/api/login", json=cuerpo).status_code, 401, cuerpo)

    def test_cookie_solo_https_cuando_se_entra_por_https(self):
        self.assertNotIn("Secure", self.entrar().headers["Set-Cookie"])
        self.assertIn("Secure", self.entrar(**{"X-Forwarded-Proto": "https"}).headers["Set-Cookie"])

    # ----- sesiones -----

    def test_cambiar_la_clave_cierra_las_otras_sesiones(self):
        otra = servidor.app.test_client()
        self.entrar()
        self.entrar(cliente=otra)
        self.assertEqual(otra.get("/api/yo").status_code, 200)
        r = self.c.post("/api/cambiar_clave", json={"actual": CLAVE_INICIAL, "nueva": "nueva-clave"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get("/api/yo").status_code, 200)
        self.assertEqual(otra.get("/api/yo").status_code, 401)

    # ----- partidos -----

    def test_guarda_y_lista_un_partido(self):
        self.entrar()
        self.assertEqual(self.c.post("/api/partidos", json={"partido": PARTIDO}).status_code, 200)
        self.assertEqual(self.c.get("/api/partidos").json[0]["partido"], PARTIDO)

    def test_rechaza_partidos_mal_formados(self):
        self.entrar()
        malos = [{"terminado": True}, dict(PARTIDO, terminado=False), dict(PARTIDO, nombres=["A"]),
                 dict(PARTIDO, nombres=["A", 3]), dict(PARTIDO, colores=["red", "#000000"]),
                 dict(PARTIDO, sets=[2, True]), dict(PARTIDO, eventosPorSet=[[0]]),
                 dict(PARTIDO, eventosPorSet=[[0], [7]]), dict(PARTIDO, setsCerrados=None),
                 dict(PARTIDO, modalidad=["playa"]), dict(PARTIDO, finMs=None), dict(PARTIDO, relleno="x" * 200_000)]
        for malo in malos:
            r = self.c.post("/api/partidos", json={"partido": malo})
            self.assertEqual(r.status_code, 400, str(malo)[:80])
        self.assertEqual(self.c.get("/api/partidos").json, [])

    def test_envio_enorme(self):
        self.entrar()
        r = self.c.post("/api/partidos", json={"partido": dict(PARTIDO, relleno="x" * 2_000_000)})
        self.assertEqual(r.status_code, 413)
        self.assertIn("error", r.json)

    # ----- usuarios y agenda siguen igual -----

    def test_alta_permisos_y_baja_de_usuario(self):
        self.entrar()
        alta = {"nombre": "Ana", "usuario": "Ana", "clave": "secreta1", "rol": "entrenador"}
        self.assertEqual(self.c.post("/api/usuarios", json=alta).status_code, 200)
        self.assertEqual(self.c.post("/api/usuarios", json=alta).status_code, 400)
        ana = servidor.app.test_client()
        uid = self.entrar("secreta1", "ana", ana).json["id"]
        self.assertEqual(ana.get("/api/usuarios").status_code, 403)
        self.assertEqual(self.c.delete(f"/api/usuarios/{uid}").status_code, 200)
        self.assertEqual(ana.get("/api/yo").status_code, 401)

    def test_la_agenda_sigue_respondiendo(self):
        r = self.c.post("/agenda/api/familias", json={"datos": {}})
        self.assertEqual(r.status_code, 201)
        cabecera = {"Authorization": "Bearer " + r.json["secreto"]}
        self.assertEqual(self.c.get("/agenda/api/familias/" + r.json["id"], headers=cabecera).status_code, 200)


if __name__ == "__main__":
    unittest.main()
