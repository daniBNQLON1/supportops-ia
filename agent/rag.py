"""RAG mínimo y trazable: recuperación léxica BM25 sobre fuentes internas (políticas) y externas (normativa).

Sin dependencias externas. Cada pasaje devuelto lleva su fuente, para que el agente cite y el log registre
qué documentos influyeron en la respuesta (trazabilidad de datos, IL1.4).
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

STOP = set("el la los las un una de del y o en a que por para con se su al es lo no si como mas más ya muy".split())


def _norm(s: str) -> str:
    return unicodedata.normalize("NFD", s.lower()).encode("ascii", "ignore").decode()


def tokenize(s: str) -> list[str]:
    return [w[:4] for w in re.findall(r"[a-z0-9]+", _norm(s)) if w not in STOP and len(w) > 1]   # raíz = 4 primeras letras


@dataclass
class Passage:
    source: str      # nombre del archivo
    kind: str        # 'interna' | 'externa'
    text: str
    score: float = 0.0


class Retriever:
    def __init__(self, kb_dir: str | Path, k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.passages: list[Passage] = []
        for kind, sub in (("interna", "internal"), ("externa", "externo")):
            for f in sorted((Path(kb_dir) / sub).glob("*.md")):
                for line in f.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("- "):          # un pasaje = una regla/afirmación
                        self.passages.append(Passage(f.name, kind, line[2:]))
        self._toks = [tokenize(p.source.replace("_", " ") + " " + p.text) for p in self.passages]
        self._avg = sum(map(len, self._toks)) / max(1, len(self._toks))
        df = Counter(w for t in self._toks for w in set(t))
        n = len(self._toks)
        self._idf = {w: math.log(1 + (n - d + .5) / (d + .5)) for w, d in df.items()}

    def search(self, query: str, k: int = 3, kind: str | None = None) -> list[Passage]:
        q = tokenize(query)
        out = []
        for p, toks in zip(self.passages, self._toks):
            if kind and p.kind != kind:
                continue
            tf = Counter(toks)
            s = 0.0
            for w in q:
                if w in tf:
                    f = tf[w]
                    s += self._idf.get(w, 0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(toks) / self._avg))
            if s > 0:
                out.append(Passage(p.source, p.kind, p.text, round(s, 3)))
        return sorted(out, key=lambda x: -x.score)[:k]

    def answer_context(self, query: str, k: int = 3) -> str:
        """Texto para el LLM: pasajes internos primero y, si aplica, normativa externa, siempre con fuente."""
        hits = self.search(query, k)
        if not hits:
            return "Sin información en las políticas. Genera ticket con prioridad Media."
        return "\n".join(f"[{h.kind}: {h.source}] {h.text}" for h in hits)
