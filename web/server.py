"""Interfaz web local para SupportOps, con cuentas de usuario (solo librería estándar).

- Registro e inicio de sesión (contraseñas con scrypt, sesión en cookie HttpOnly).
- El chatbot reconoce al usuario autenticado y cada ticket queda vinculado a su cuenta
  (el vínculo lo escribe el SERVIDOR, nunca el modelo).
- Cada usuario ve solo sus tickets y su estado; puede descargar o eliminar sus datos.
- La clave de la API vive solo en este servidor (variable de entorno).

PowerShell (desde la carpeta del proyecto):
    $env:GROQ_API_KEY="su_clave"
    py -3.12 -m web.server                 # agente optimizado
    py -3.12 -m web.server --mode baseline # versión original de la EP2
    py -3.12 -m web.server --fake          # prueba la interfaz sin llamar al modelo
Luego abrir  http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.supportops import BASELINE, OPTIMIZED, OPTIMIZED_RAG, SupportOpsAgent
from observability.tracer import Tracer
from web.auth import OwnerStore, RateLimiter, Sessions, UserStore

ROOT = Path(__file__).resolve().parent
MAX_BODY = 8_000
MAX_MSG = 2_000
CONV_RE = re.compile(r"^[A-Za-z0-9]{6,32}$")
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
CTX_RE = re.compile(r"el usuario autenticado es (.+?), del departamento (.+?)\.")

STATE: dict = {}


class _Msg:
    def __init__(self, content):
        self.content = content


class FakeAgent:
    """Agente simulado para probar la interfaz y las cuentas sin llamar a la API."""
    def __init__(self, tickets_path: Path):
        self.path = tickets_path

    def invoke(self, payload, config=None):
        text = payload["messages"][-1][1]
        q = text.lower()
        h = (config or {}).get("callbacks", [None])[0]
        if "ticket" in q and "prioridad" in q and h is not None:
            m = CTX_RE.search(text)
            tid = f"TCK-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []
            data.append({"ticket_id": tid, "usuario": m.group(1) if m else "?", "departamento": m.group(2) if m else "?",
                         "descripcion": "Ticket de prueba (simulado)", "prioridad": "Media", "estado": "Abierto"})
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            rid = uuid.uuid4()
            h.on_tool_start({"name": "registrar_ticket"}, "{}", run_id=rid)
            h.on_tool_end(f"ÉXITO: Ticket creado con ID {tid} y prioridad Media.", run_id=rid)
            return {"messages": [_Msg(f"Listo, registré tu ticket {tid} con prioridad Media. (simulado)")]}
        if "politic" in q or "vpn" in q:
            return {"messages": [_Msg("Políticas VPN: requiere MFA. Prioridad Alta. (respuesta simulada)")]}
        return {"messages": [_Msg("Respuesta simulada: para registrar un ticket necesito descripción y prioridad.")]}


def percentile(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    k = (len(s) - 1) * p
    f, c = int(k), min(int(k) + 1, len(s) - 1)
    return round(s[f] + (s[c] - s[f]) * (k - f), 1)


def metrics() -> dict:
    path: Path = STATE["log"]
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    lat = [r["latency_ms"] for r in rows if r["status"] != "blocked"]
    n = len(rows)
    return {"turnos": n, "errores": sum(r["status"] == "error" for r in rows),
            "bloqueados": sum(r["status"] == "blocked" for r in rows),
            "p50_ms": percentile(lat, .5), "p95_ms": percentile(lat, .95),
            "tokens_prom": round(sum(r["tokens_in"] + r["tokens_out"] for r in rows) / n) if n else None,
            "modo": STATE["mode"]}


def _read_tickets() -> list:
    p: Path = STATE["tickets"]
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def tickets_of(uid: str) -> list:
    mine = STATE["owners"].of(uid)
    out = [{k: t.get(k) for k in ("ticket_id", "departamento", "descripcion", "prioridad", "estado")}
           for t in _read_tickets() if t.get("ticket_id") in mine]
    return out[::-1]


def anonymize(ticket_ids: set) -> None:
    """Derecho de supresión: se quita el nombre de los tickets (el registro técnico se conserva sin datos personales).
    Nota: reescribe el archivo de tickets; en un sistema real esto sería una UPDATE en base de datos."""
    p: Path = STATE["tickets"]
    with STATE["tk_lock"]:
        data = _read_tickets()
        for t in data:
            if t.get("ticket_id") in ticket_ids:
                t["usuario"] = "[usuario eliminado]"
        if data:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)


def chat(user: dict, conv: str, message: str) -> dict:
    tracer: Tracer = STATE["tracer"]
    agent: SupportOpsAgent = STATE["agent"]
    t0 = time.perf_counter()
    # Contexto confiable: lo arma el servidor con los datos de la sesión (nombre y departamento, nunca el correo).
    query = (f"[Contexto del sistema: el usuario autenticado es {user['name']}, del departamento {user['department']}. "
             "Úsalos para el ticket sin volver a pedirlos; si faltan, pide solo la descripción y la prioridad.]\n" + message)
    reply, err, spans, status, tools, created = "", None, [], "ok", [], []
    t = None
    try:
        with tracer.trace(scenario="web", input_text=message) as t:
            reply = agent.run(t, query, f"web-{user['id']}-{conv}")      # memoria aislada por usuario y conversación
    except Exception as exc:
        err = type(exc).__name__
        reply = ("El servicio de IA está saturado o no respondió. Intenta de nuevo en unos segundos."
                 if "RateLimit" in err else "Ocurrió un error al procesar tu mensaje. Intenta de nuevo.")
    if t is not None:
        spans = [{"name": s["name"], "ms": s["ms"], "status": s["status"]} for s in t.spans]
        status, tools = t.status, list(t.tools_called)
        created = list(t.__dict__.get("created_tickets", []))
    if created:
        STATE["owners"].assign(created, user["id"])                        # el servidor vincula el ticket al usuario
    return {"reply": reply, "status": "error" if err else status, "error": err, "tools": tools, "spans": spans,
            "latency_ms": round((time.perf_counter() - t0) * 1000), "tickets_creados": created}


class Handler(BaseHTTPRequestHandler):
    server_version = "SupportOpsWeb"

    def log_message(self, *a):
        pass

    # ---------- utilidades
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200, cookie=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), cookie=cookie)

    def _token(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c["sid"].value if "sid" in c else None

    def _user(self):
        uid = STATE["sessions"].get(self._token())
        return STATE["users"].get(uid) if uid else None

    def _cookie(self, tok, max_age):
        return f"sid={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"

    def _body(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":
            self._json({"error": "tipo de contenido inválido"}, 415)
            return None
        origin = self.headers.get("Origin")                                  # protección CSRF (además de SameSite=Strict)
        if origin and origin not in STATE["origins"]:
            self._json({"error": "origen no permitido"}, 403)
            return None
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > MAX_BODY:
                self._json({"error": "tamaño inválido"}, 413)
                return None
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            return data
        except Exception:
            self._json({"error": "JSON inválido"}, 400)
            return None

    def _need_user(self):
        u = self._user()
        if not u:
            self._json({"error": "Debes iniciar sesión."}, 401)
        return u

    @staticmethod
    def _public(u):
        return {"name": u["name"], "email": u["email"], "department": u["department"]}

    # ---------- GET
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/me":
            u = self._user()
            return self._json(self._public(u)) if u else self._json({"error": "sin sesión"}, 401)
        u = self._need_user()
        if not u:
            return
        if self.path == "/api/tickets":
            return self._json(tickets_of(u["id"]))
        if self.path == "/api/metrics":
            return self._json(metrics())
        if self.path == "/api/export":
            return self._json({"perfil": self._public(u), "tickets": tickets_of(u["id"])})
        self._json({"error": "no encontrado"}, 404)

    # ---------- POST
    def do_POST(self):
        data = self._body()
        if data is None:
            return
        ip = self.client_address[0]
        p = self.path
        if p == "/api/register":
            key = f"reg|{ip}"
            if STATE["limiter"].blocked(key):
                return self._json({"error": "Demasiados intentos. Espera unos minutos."}, 429)
            STATE["limiter"].fail(key)                                       # cada registro cuenta (máx. 5 por ventana)
            try:
                u = STATE["users"].create(str(data.get("name", "")), str(data.get("email", "")),
                                          str(data.get("department", "")), str(data.get("password", "")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            tok = STATE["sessions"].create(u["id"])
            return self._json(self._public(u), 201, cookie=self._cookie(tok, 8 * 3600))
        if p == "/api/login":
            email = str(data.get("email", "")).strip().lower()
            key = f"login|{ip}|{email}"
            if STATE["limiter"].blocked(key):
                return self._json({"error": "Demasiados intentos fallidos. Espera 5 minutos."}, 429)
            u = STATE["users"].authenticate(email, str(data.get("password", "")))
            if not u:
                STATE["limiter"].fail(key)
                return self._json({"error": "Credenciales inválidas."}, 401)
            STATE["limiter"].reset(key)
            tok = STATE["sessions"].create(u["id"])
            return self._json(self._public(u), cookie=self._cookie(tok, 8 * 3600))
        if p == "/api/logout":
            STATE["sessions"].destroy(self._token())
            return self._json({"ok": True}, cookie=self._cookie("", 0))
        u = self._need_user()
        if not u:
            return
        if p == "/api/chat":
            conv, message = str(data.get("conv", "")), str(data.get("message", "")).strip()
            if not CONV_RE.match(conv):
                return self._json({"error": "conversación inválida"}, 400)
            if not message or len(message) > MAX_MSG:
                return self._json({"error": f"el mensaje debe tener entre 1 y {MAX_MSG} caracteres"}, 400)
            return self._json(chat(u, conv, message))
        if p == "/api/delete-account":
            if not STATE["users"].authenticate(u["email"], str(data.get("password", ""))):
                return self._json({"error": "Contraseña incorrecta."}, 403)
            mine = STATE["owners"].release(u["id"])
            anonymize(mine)
            STATE["sessions"].destroy_user(u["id"])
            STATE["users"].delete(u["id"])
            return self._json({"ok": True, "tickets_anonimizados": len(mine)}, cookie=self._cookie("", 0))
        self._json({"error": "no encontrado"}, 404)


def build_state(mode="optimized", fake=False, data_dir="data/web", port=8000) -> None:
    import threading
    out = Path(data_dir)
    out.mkdir(parents=True, exist_ok=True)
    STATE.clear()
    STATE["mode"] = "demo (simulado)" if fake else mode
    STATE["log"] = out / "chat.jsonl"
    STATE["tickets"] = out / f"tickets_{mode}.json"
    STATE["tk_lock"] = threading.Lock()
    STATE["users"] = UserStore(out / "users.json")
    STATE["owners"] = OwnerStore(out / "owners.json")
    STATE["sessions"] = Sessions()
    STATE["limiter"] = RateLimiter()
    STATE["origins"] = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    STATE["tracer"] = Tracer(STATE["log"], run_label=f"web-{mode}")
    STATE["agent"] = SupportOpsAgent({"baseline": BASELINE, "optimized": OPTIMIZED, "optimized_rag": OPTIMIZED_RAG}[mode], STATE["tickets"],
                                     agent=FakeAgent(STATE["tickets"]) if fake else None)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["baseline", "optimized", "optimized_rag"], default="optimized_rag")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--fake", action="store_true", help="no llama al modelo (solo para probar la interfaz)")
    a = ap.parse_args()
    if not a.fake and not os.environ.get("GROQ_API_KEY"):
        sys.exit('Falta GROQ_API_KEY. En PowerShell:  $env:GROQ_API_KEY="su_clave"   (o use --fake para probar)')
    build_state(a.mode, a.fake, "data/web", a.port)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)      # solo accesible desde este computador
    print(f"SupportOps web ({STATE['mode']}) en http://127.0.0.1:{a.port}   (Ctrl+C para salir)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
