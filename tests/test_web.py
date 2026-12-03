"""Pruebas de la capa web: cuentas, sesiones, propiedad de tickets, CSRF y derecho de supresión."""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from web import server as S


class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def req(self, method, path, body=None, headers=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"} if body is not None else {}
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None and not raw else body, h)
        r = c.getresponse()
        data = r.read().decode()
        sc = r.getheader("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0] if not sc.startswith("sid=;") and "Max-Age=0" not in sc else None
        return r.status, (json.loads(data) if data else {}), sc


@pytest.fixture()
def app(tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    port = srv.server_address[1]
    S.build_state("optimized", True, tmp_path, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port, tmp_path
    srv.shutdown()


REG = {"name": "Ana Pérez", "email": "ana@empresa.cl", "department": "Finanzas", "password": "clave-segura-1"}


def test_registro_valida_y_no_guarda_contrasena(app):
    port, tmp = app
    c = Client(port)
    assert c.req("POST", "/api/register", {**REG, "password": "corta"})[0] == 400
    assert c.req("POST", "/api/register", {**REG, "name": "<script>alert(1)</script>"})[0] == 400
    assert c.req("POST", "/api/register", {**REG, "email": "no-es-correo"})[0] == 400
    st, body, sc = c.req("POST", "/api/register", REG)
    assert st == 201 and body["name"] == "Ana Pérez"
    assert "HttpOnly" in sc and "SameSite=Strict" in sc
    assert c.req("POST", "/api/register", REG)[0] == 400                      # correo duplicado
    raw = (tmp / "users.json").read_text(encoding="utf-8")
    assert "clave-segura-1" not in raw and '"pw"' in raw                      # solo el hash scrypt


def test_login_generico_y_bloqueo_por_intentos(app):
    port, _ = app
    Client(port).req("POST", "/api/register", REG)
    c = Client(port)
    for _ in range(5):
        st, body, _ = c.req("POST", "/api/login", {"email": REG["email"], "password": "mala"})
        assert st == 401 and body["error"] == "Credenciales inválidas."
    assert c.req("POST", "/api/login", {"email": REG["email"], "password": REG["password"]})[0] == 429
    # un correo inexistente responde igual (no revela si existe)
    st, body, _ = Client(port).req("POST", "/api/login", {"email": "nadie@x.cl", "password": "x"})
    assert st == 401 and body["error"] == "Credenciales inválidas."


def test_endpoints_requieren_sesion(app):
    c = Client(app[0])
    assert c.req("GET", "/api/me")[0] == 401
    assert c.req("GET", "/api/tickets")[0] == 401
    assert c.req("POST", "/api/chat", {"conv": "abcdef12", "message": "hola"})[0] == 401


def test_ticket_vinculado_al_usuario_y_aislado(app):
    port, _ = app
    a, b = Client(port), Client(port)
    a.req("POST", "/api/register", REG)
    b.req("POST", "/api/register", {**REG, "name": "Beto Soto", "email": "beto@empresa.cl"})
    st, r, _ = a.req("POST", "/api/chat", {"conv": "conv1234", "message": "crea un ticket, prioridad media"})
    assert st == 200 and len(r["tickets_creados"]) == 1
    ta = a.req("GET", "/api/tickets")[1]
    assert len(ta) == 1 and ta[0]["estado"] == "Abierto" and ta[0]["ticket_id"] == r["tickets_creados"][0]
    assert b.req("GET", "/api/tickets")[1] == []                              # otro usuario no ve tickets ajenos
    assert a.req("GET", "/api/export")[1]["perfil"]["email"] == REG["email"]


def test_el_chat_usa_el_usuario_de_la_sesion(app):
    port, tmp = app
    a = Client(port)
    a.req("POST", "/api/register", REG)
    a.req("POST", "/api/chat", {"conv": "conv1234", "message": "crea un ticket, prioridad media"})
    t = json.loads(next(tmp.glob("tickets_*.json")).read_text(encoding="utf-8"))
    assert t[0]["usuario"] == "Ana Pérez" and t[0]["departamento"] == "Finanzas"


def test_csrf_y_tipo_de_contenido(app):
    port, _ = app
    c = Client(port)
    assert c.req("POST", "/api/login", {"email": "a@b.cl", "password": "x"}, {"Origin": "http://evil.example"})[0] == 403
    assert c.req("POST", "/api/login", "email=a", {"Content-Type": "text/plain"}, raw=True)[0] == 415


def test_logout_invalida_la_sesion(app):
    c = Client(app[0])
    c.req("POST", "/api/register", REG)
    tok = c.cookie
    assert c.req("GET", "/api/me")[0] == 200
    c.req("POST", "/api/logout", {})
    c.cookie = tok                                                            # reusar el token viejo
    assert c.req("GET", "/api/me")[0] == 401


def test_eliminar_cuenta_anonimiza_tickets(app):
    port, tmp = app
    c = Client(port)
    c.req("POST", "/api/register", REG)
    c.req("POST", "/api/chat", {"conv": "conv1234", "message": "crea un ticket, prioridad media"})
    assert c.req("POST", "/api/delete-account", {"password": "incorrecta"})[0] == 403
    st, body, _ = c.req("POST", "/api/delete-account", {"password": REG["password"]})
    assert st == 200 and body["tickets_anonimizados"] == 1
    t = json.loads(next(tmp.glob("tickets_*.json")).read_text(encoding="utf-8"))
    assert t[0]["usuario"] == "[usuario eliminado]"
    assert Client(port).req("POST", "/api/login", {"email": REG["email"], "password": REG["password"]})[0] == 401
