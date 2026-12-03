"""Cuentas, sesiones y límites de intentos (solo librería estándar).

- Contraseñas: scrypt con sal aleatoria por usuario (nunca se guarda la contraseña).
- Sesiones: token aleatorio de 256 bits en cookie HttpOnly + SameSite=Strict; expira a las 8 h.
- Anti fuerza bruta: máx. 5 intentos fallidos por (IP, correo) cada 5 minutos.
- Respuestas de login genéricas ("credenciales inválidas"): no revelan si el correo existe.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from pathlib import Path

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,200}\.[A-Za-z]{2,}$")
TEXT_RE = re.compile(r"^[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ .'\-]{1,59}$")   # solo letras: evita inyectar texto raro al prompt
SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)
SESSION_TTL = 8 * 3600


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT)


def _atomic_write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


class JsonStore:
    def __init__(self, path: Path, default):
        self.path, self.default, self.lock = Path(path), default, threading.RLock()

    def read(self):
        with self.lock:
            if not self.path.exists():
                return json.loads(json.dumps(self.default))
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                return json.loads(json.dumps(self.default))

    def write(self, data) -> None:
        with self.lock:
            _atomic_write(self.path, data)


class UserStore(JsonStore):
    def __init__(self, path):
        super().__init__(path, [])
        self._dummy_salt = secrets.token_bytes(16)

    def create(self, name: str, email: str, department: str, password: str) -> dict:
        name, department, email = name.strip(), department.strip(), email.strip().lower()
        if not TEXT_RE.match(name):
            raise ValueError("El nombre debe tener solo letras (2 a 60 caracteres).")
        if not TEXT_RE.match(department):
            raise ValueError("El departamento debe tener solo letras (2 a 60 caracteres).")
        if not EMAIL_RE.match(email):
            raise ValueError("Correo inválido.")
        if not (8 <= len(password) <= 128):
            raise ValueError("La contraseña debe tener entre 8 y 128 caracteres.")
        with self.lock:
            users = self.read()
            if any(u["email"] == email for u in users):
                raise ValueError("Ya existe una cuenta con ese correo.")
            salt = secrets.token_bytes(16)
            user = {"id": uuid.uuid4().hex[:12], "name": name, "email": email, "department": department,
                    "salt": salt.hex(), "pw": _hash(password, salt).hex(), "created": int(time.time())}
            users.append(user)
            self.write(users)
            return user

    def authenticate(self, email: str, password: str) -> dict | None:
        email = (email or "").strip().lower()
        user = next((u for u in self.read() if u["email"] == email), None)
        salt = bytes.fromhex(user["salt"]) if user else self._dummy_salt      # mismo costo exista o no el usuario
        calc = _hash(password or "", salt)
        if user and hmac.compare_digest(calc, bytes.fromhex(user["pw"])):
            return user
        return None

    def get(self, uid: str) -> dict | None:
        return next((u for u in self.read() if u["id"] == uid), None)

    def delete(self, uid: str) -> None:
        with self.lock:
            self.write([u for u in self.read() if u["id"] != uid])


class OwnerStore(JsonStore):
    """ticket_id -> id del usuario dueño. Lo escribe SOLO el servidor (el modelo nunca decide el dueño)."""
    def __init__(self, path):
        super().__init__(path, {})

    def assign(self, ticket_ids, uid: str) -> None:
        with self.lock:
            m = self.read()
            for t in ticket_ids:
                m[t] = uid
            self.write(m)

    def of(self, uid: str) -> set:
        return {t for t, u in self.read().items() if u == uid}

    def release(self, uid: str) -> set:
        with self.lock:
            m = self.read()
            mine = {t for t, u in m.items() if u == uid}
            self.write({t: u for t, u in m.items() if u != uid})
            return mine


class Sessions:
    def __init__(self):
        self._d: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def create(self, uid: str) -> str:
        tok = secrets.token_urlsafe(32)
        with self._lock:
            self._d[tok] = (uid, time.time() + SESSION_TTL)
        return tok

    def get(self, tok: str | None) -> str | None:
        if not tok:
            return None
        with self._lock:
            v = self._d.get(tok)
            if not v:
                return None
            if v[1] < time.time():
                self._d.pop(tok, None)
                return None
            return v[0]

    def destroy(self, tok: str | None) -> None:
        with self._lock:
            self._d.pop(tok or "", None)

    def destroy_user(self, uid: str) -> None:
        with self._lock:
            for k in [k for k, v in self._d.items() if v[0] == uid]:
                self._d.pop(k, None)


class RateLimiter:
    def __init__(self, max_fail: int = 5, window: int = 300):
        self.max_fail, self.window = max_fail, window
        self._d: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str) -> list[float]:
        now = time.time()
        v = [x for x in self._d.get(key, []) if now - x < self.window]
        self._d[key] = v
        return v

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._prune(key)) >= self.max_fail

    def fail(self, key: str) -> None:
        with self._lock:
            self._prune(key).append(time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._d.pop(key, None)
