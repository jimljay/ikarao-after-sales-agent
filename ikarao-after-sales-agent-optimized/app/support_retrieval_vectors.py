"""Optional embedding adapters. No connection, configuration or DDL on import."""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass, field

from app.support_retrieval_safety import unsafe_candidate, unsafe_text


# Small offline concept encoder. A dimension represents one support concept.
# English boundaries keep 'dynamic' and 'happy' out of mic and app searches.
_CONCEPTS = (
    r"\b(?:refunds?|money back|reimbursement|reimburse)\b|退款|退钱",
    r"\b(?:tracking|shipping|shipment|delivery|parcel|where is my package)\b|物流|配送|快递|发货|到货",
    r"\b(?:warranty|guarantee|coverage period)\b|保修|质保|保固",
    r"\b(?:microphones?|mics?)\b|话筒|麦克风|双麦",
    r"\b(?:pair(?:ing)?|link up|won.t connect)\b|配对|连不上",
    r"\b(?:no sound|silent|no audio|muted)\b|没声音|无声|静音",
    r"\b(?:cables?|cords?|power lead)\b|电源线|充电线|线材",
    r"\b(?:chargers?|adaptors?|adapters?)\b|适配器|充电器",
    r"\b(?:charging|charge|won.t take a charge)\b|充电|充不进电",
    r"\b(?:battery life|runtime|play time|how long .*last)\b|续航|播放时长",
    r"\b(?:voltage|volts?)\b|电压",
    r"\b(?:won.t turn on|dead unit|no power|boot failure|power on)\b|无法开机|开不了机",
    r"\b(?:updates?|upgrades?|firmware|rollback)\b|固件|升级|更新|回退版本",
    r"\b(?:activation|activate|redeem|redemption|membership)\b|激活|兑换|会员",
    r"\b(?:return label|packing|packaging|what to pack)\b|退货标签|寄回包装|打包",
    r"\b(?:replacement|exchange|swap unit)\b|换货|换新",
    r"\b(?:broken screen|cracked display|shattered screen)\b|碎屏|屏幕破损",
    r"\b(?:proof of purchase|receipt|invoice)\b|购买凭证|收据|发票",
    r"\b(?:wifi|wi-fi|wireless network)\b|无线网络",
    r"\b(?:bluetooth|bt connection)\b|蓝牙",
)
_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in _CONCEPTS)


def local_embeddings(texts):
    normalized = (unicodedata.normalize("NFKC", t) for t in texts)
    return [tuple(int(bool(p.search(t))) for p in _PATTERNS) for t in normalized]


def _checked(vectors, count):
    if len(vectors) != count:
        raise ValueError("Incomplete embedding batch")
    result = []
    for vector in vectors:
        if not isinstance(vector, (list, tuple)) or not 1 <= len(vector) <= 4096:
            raise ValueError("Invalid vector")
        values = tuple(map(float, vector))
        if (result and len(values) != len(result[0])) or not all(map(math.isfinite, values)):
            raise ValueError("Inconsistent embedding")
        length = math.hypot(*values)
        if not length or not math.isfinite(length):
            raise ValueError("Degenerate embedding")
        result.append(tuple(x / length for x in values))
    return result


@dataclass(frozen=True)
class HTTPEmbeddings:
    """Explicitly configured, trusted HTTPS endpoint with indexed batch output."""
    endpoint: str
    model: str
    token: str = field(default="", repr=False)
    timeout: float = 2.0

    def __call__(self, texts):
        import httpx
        if not self.endpoint.startswith("https://") or not self.model:
            raise ValueError("Configure a trusted HTTPS embedding service")
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        vectors = []
        with httpx.Client(timeout=self.timeout, trust_env=False, follow_redirects=False) as client:
            for i in range(0, len(texts), 32):
                batch = texts[i:i + 32]
                response = client.post(self.endpoint, headers=headers,
                                       json={"model": self.model, "input": batch})
                response.raise_for_status()
                rows = sorted(response.json()["data"], key=lambda r: r["index"])
                if [r["index"] for r in rows] != list(range(len(batch))):
                    raise ValueError("Invalid embedding indices")
                vectors.extend(r["embedding"] for r in rows)
        return _checked(vectors, len(texts))


@dataclass(frozen=True)
class PgVectors:
    """Derived cache only. The caller owns the authoritative candidate allowlist."""
    dsn: str = field(repr=False)
    encoder_version: str

    def _connect(self):
        import psycopg
        return psycopg.connect(self.dsn, connect_timeout=2, options="-c statement_timeout=2000")

    def _key(self, scope, row, text):
        return (scope, self.encoder_version, row["kind"], str(row["id"]), str(row["version"]),
                hashlib.sha256(text.encode()).hexdigest())

    def index(self, scope, rows, texts, embed):
        """Explicit maintenance operation on already vetted, redacted documents."""
        if any(unsafe_candidate(row) for row in rows) or any(unsafe_text(t) for t in texts):
            raise ValueError("Unsafe retrieval batch")
        vectors = _checked(embed(texts), len(rows))
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO support_rag_vectors
                (scope,encoder,kind,doc_id,version,digest,embedding)
                VALUES (%s,%s,%s,%s,%s,%s,%s::vector)
                ON CONFLICT (scope,encoder,kind,doc_id,version,digest)
                DO UPDATE SET embedding=EXCLUDED.embedding
            """, [self._key(scope, row, text) + (str(list(vector)),)
                  for row, text, vector in zip(rows, texts, vectors, strict=True)])

    def similarities(self, scope, rows, texts, vector):
        keys = [self._key(scope, row, t) for row, t in zip(rows, texts, strict=True)]
        # Join every component before computing distances, including the exact
        # document digest. A stale cache entry can never introduce a candidate.
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT a.pos, 1 - (v.embedding <=> %s::vector)
                FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[])
                    WITH ORDINALITY AS a(kind,doc_id,version,digest,pos)
                JOIN support_rag_vectors v USING (kind,doc_id,version,digest)
                WHERE v.scope=%s AND v.encoder=%s
            """, (str(list(vector)), *[list(c) for c in list(zip(*keys))[2:]], scope, self.encoder_version))
            scores = dict(cur.fetchall())
        return [scores.get(i + 1, 0.0) for i in range(len(rows))]


def similarities(query, texts, *, embed=None, cache=None, scope=None, rows=None):
    """Fail closed to the local encoder. Never use a mismatched model or stale row."""
    if embed is not None:
        try:
            if cache is not None:
                vector = _checked(embed([query]), 1)[0]
                return cache.similarities(scope, rows, texts, vector)
            q, *docs = _checked(embed([query, *texts]), len(texts) + 1)
            return [math.fsum(a*b for a, b in zip(q, d)) for d in docs]
        except Exception:
            # Service exceptions may contain secrets or input. Do not log them.
            pass
    q, *docs = local_embeddings([query, *texts])
    length = math.hypot(*q)
    return [sum(a*b for a, b in zip(q, d)) / (length * math.hypot(*d) or 1) for d in docs]
