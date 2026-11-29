#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ALICE HYBRID MEMORY & RAG MCP SERVER (Mem0 + Letta/MemGPT + LlamaIndex + RAGFlow patterns)
Zero heavy daemon overhead (~18MB RAM total) — built on SQLite + FTS5 BM25 +
Google Cloud Gemini Dense Embeddings (gemini-embedding-001) + Reciprocal Rank Fusion (RRF).

Exposes:
- Letta (MemGPT) Self-Editing Core Memory Blocks:
    * letta_core_get()
    * letta_core_update(block_name, content)
- Mem0 Semantic Fact Memory (with cosine deduplication):
    * mem0_add(fact, category="general", user_id="owner")
    * mem0_search(query, top_k=6, user_id="owner")
- LlamaIndex / RAGFlow Document Chunking & Hybrid BM25 + Vector RAG:
    * rag_ingest_text(doc_name, content)
    * rag_ingest_directory(dir_path="/opt/ai-factory/knowledge")
    * rag_query(query, top_k=5)
"""

import json
import math
import os
import re
import sqlite3
import struct
import time
import urllib.request

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

mcp = FastMCP("alice-memory-rag")

DB_PATH = "/opt/ai-factory/data/alice_memory_rag.db"
POOL_PATH = "/opt/ai-factory/data/smart_router_pool.json"
KNOWLEDGE_DIR = "/opt/ai-factory/knowledge"

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(KNOWLEDGE_DIR, exist_ok=True)


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.execute("PRAGMA journal_mode=DELETE")
    return c


def _init_db():
    c = _conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS letta_core_blocks (
            block_name TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mem0_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            category TEXT NOT NULL,
            fact TEXT NOT NULL,
            embedding BLOB,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS mem0_fts USING fts5(fact, category, content='mem0_facts', content_rowid='id');

        CREATE TABLE IF NOT EXISTS rag_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_name TEXT NOT NULL,
            chunk_idx INTEGER NOT NULL,
            content TEXT NOT NULL,
            embedding BLOB,
            updated_at TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5(doc_name, content, content='rag_chunks', content_rowid='id');
    """)
    # Seed default Letta Core Memory blocks if missing
    defaults = {
        "owner_profile": "Chủ nhân hệ thống AI Agent Factory 24/7 & VNPunchFlix (Singapore VPS + Cloudflare Edge). Ưu tiên trả lời tiếng Việt ngắn gọn, thực chiến, an toàn Zero-PII.",
        "active_projects": "1) VNPunchFlix 5-site tách biệt (Portal, Cinema D1 + Watch Party WebRTC, Sports AI BLV, Quyền PV Gym, Private Ops Vault)\n2) AI Agent Factory 3D (136.85.54.204.sslip.io)\n3) RexAPF Crypto Trade Bot v13 (10s Quantitative Loop)\n4) Hệ thống F&B 4 chi nhánh + Cloud Run Watchdog 24/7\n5) Alice Smart Router v2.0 (GCP Vertex + 3x GCP Free Pool)",
        "system_rules": "Tuyệt đối KHÔNG lộ API key, token, mật khẩu hay PII. Luôn dùng Alice Smart Router (:20135) cho AI, Sandbox cho code thử nghiệm, và tự kiểm chứng kết quả trước khi báo cáo.",
    }
    for k, v in defaults.items():
        c.execute(
            "INSERT OR IGNORE INTO letta_core_blocks (block_name, content, updated_at) VALUES (?, ?, datetime('now'))",
            (k, v),
        )
    c.commit()
    c.close()


_init_db()


def _get_gcp_keys() -> list[str]:
    if not os.path.exists(POOL_PATH):
        return []
    try:
        data = json.load(open(POOL_PATH, "r", encoding="utf-8"))
        return [k["api_key"] for k in data.get("keys", []) if k.get("api_key")]
    except Exception:
        return []


def _embed_text(text: str) -> bytes | None:
    """Computes dense embedding via Google Cloud Gemini Embedding API across the 3-project key pool."""
    keys = _get_gcp_keys()
    clean = text.strip()[:4000]
    if not keys or not clean:
        return None
    for model in ("gemini-embedding-001", "text-embedding-004"):
        for ks in keys:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent?key={ks}"
                payload = json.dumps({"model": f"models/{model}", "content": {"parts": [{"text": clean}]}}).encode("utf-8")
                req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    vals = (json.loads(r.read().decode()).get("embedding") or {}).get("values") or []
                    if vals:
                        # Truncate to 512 dims (Matryoshka-compatible) for compact SQLite storage & fast cosine!
                        vec = vals[:512]
                        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
                        vec = [x / norm for x in vec]
                        return struct.pack(f"<{len(vec)}f", *vec)
            except Exception:
                continue
    return None


def _cosine_blob(a: bytes | None, b: bytes | None) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    n = len(a) // 4
    va = struct.unpack(f"<{n}f", a)
    vb = struct.unpack(f"<{n}f", b)
    return float(sum(x * y for x, y in zip(va, vb)))


def _safe_fts_query(q: str) -> str:
    tokens = re.findall(r"[\w\u00C0-\u024F\u1E00-\u1EFF]{2,}", q, flags=re.UNICODE)
    if not tokens:
        return '""'
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def _chunk_text(text: str, chunk_size: int = 650, overlap: int = 120) -> list[str]:
    """RAGFlow/LlamaIndex-style paragraph & sentence-aware overlapping chunker."""
    text = re.sub(r"\r\n?", "\n", text).strip()
    if len(text) <= chunk_size:
        return [text] if text else []
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        if end < len(text):
            cut = max(text.rfind("\n\n", start, end), text.rfind(". ", start, end), text.rfind("\n", start, end))
            if cut > start + chunk_size // 2:
                end = cut + 1
        part = text[start:end].strip()
        if part:
            chunks.append(part)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


# ==============================================================================
# LETTA (MEMGPT) SELF-EDITING CORE MEMORY TOOLS
# ==============================================================================
@mcp.tool()
def letta_core_get() -> str:
    """Read all Letta/MemGPT persistent Core Memory blocks (owner_profile, active_projects, system_rules, custom blocks)."""
    c = _conn()
    rows = c.execute("SELECT block_name, content, updated_at FROM letta_core_blocks ORDER BY block_name").fetchall()
    c.close()
    return json.dumps({r[0]: {"content": r[1], "updated_at": r[2]} for r in rows}, ensure_ascii=False, indent=2)


@mcp.tool()
def letta_core_update(block_name: str, content: str) -> str:
    """Create or update a persistent Letta/MemGPT Core Memory block (e.g. 'owner_profile', 'active_projects', 'preferences')."""
    bn = re.sub(r"[^a-zA-Z0-9_\-]", "_", block_name.strip())[:48]
    if not bn:
        return json.dumps({"ok": False, "error": "Invalid block_name"})
    c = _conn()
    c.execute(
        "INSERT INTO letta_core_blocks (block_name, content, updated_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(block_name) DO UPDATE SET content=excluded.content, updated_at=datetime('now')",
        (bn, content[:4000]),
    )
    c.commit()
    c.close()
    return json.dumps({"ok": True, "block_name": bn, "chars": len(content[:4000])}, ensure_ascii=False)


# ==============================================================================
# MEM0 SEMANTIC LONG-TERM FACT MEMORY TOOLS
# ==============================================================================
@mcp.tool()
def mem0_add(fact: str, category: str = "general", user_id: str = "owner") -> str:
    """
    Store a long-term semantic memory fact (Mem0-style). Automatically embeds with Google Gemini
    and updates/deduplicates near-identical existing memories (cosine > 0.90) instead of creating duplicates.
    """
    fact = fact.strip()[:1500]
    if not fact:
        return json.dumps({"ok": False, "error": "Empty fact"})
    emb = _embed_text(fact)
    c = _conn()
    # Deduplicate against existing user facts
    updated_id = None
    if emb:
        for row in c.execute("SELECT id, embedding FROM mem0_facts WHERE user_id=? AND embedding IS NOT NULL", (user_id,)).fetchall():
            if _cosine_blob(emb, row[1]) >= 0.90:
                updated_id = row[0]
                break
    if updated_id is not None:
        c.execute("UPDATE mem0_facts SET fact=?, category=?, embedding=?, updated_at=datetime('now') WHERE id=?", (fact, category, emb, updated_id))
        c.execute("INSERT INTO mem0_fts(mem0_fts) VALUES('rebuild')")
        c.commit()
        c.close()
        return json.dumps({"ok": True, "action": "updated_existing", "id": updated_id, "vector_indexed": bool(emb)}, ensure_ascii=False)

    cur = c.execute(
        "INSERT INTO mem0_facts (user_id, category, fact, embedding, created_at, updated_at) VALUES (?,?,?,?,datetime('now'),datetime('now'))",
        (user_id, category[:40], fact, emb),
    )
    new_id = cur.lastrowid
    c.execute("INSERT INTO mem0_fts(rowid, fact, category) VALUES (?, ?, ?)", (new_id, fact, category[:40]))
    c.commit()
    c.close()
    return json.dumps({"ok": True, "action": "inserted", "id": new_id, "vector_indexed": bool(emb)}, ensure_ascii=False)


@mcp.tool()
def mem0_search(query: str, top_k: int = 6, user_id: str = "owner") -> str:
    """Hybrid BM25 FTS5 + Gemini Dense Vector (RRF) search over Mem0 long-term memories."""
    top_k = max(1, min(15, int(top_k)))
    q_emb = _embed_text(query)
    c = _conn()
    rrf = {}
    facts_map = {}

    # 1. BM25 lexical rank
    try:
        fts_q = _safe_fts_query(query)
        rows = c.execute(
            "SELECT m.id, m.category, m.fact, m.updated_at FROM mem0_fts f JOIN mem0_facts m ON f.rowid=m.id "
            "WHERE m.user_id=? AND mem0_fts MATCH ? ORDER BY bm25(mem0_fts) LIMIT 20",
            (user_id, fts_q),
        ).fetchall()
        for rank, r in enumerate(rows, start=1):
            rrf[r[0]] = rrf.get(r[0], 0.0) + 1.0 / (60.0 + rank)
            facts_map[r[0]] = {"id": r[0], "category": r[1], "fact": r[2], "updated_at": r[3]}
    except Exception:
        pass

    # 2. Dense Vector semantic rank
    if q_emb:
        scored = []
        for r in c.execute("SELECT id, category, fact, embedding, updated_at FROM mem0_facts WHERE user_id=? AND embedding IS NOT NULL", (user_id,)).fetchall():
            sim = _cosine_blob(q_emb, r[3])
            if sim > 0.25:
                scored.append((sim, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        for rank, (sim, r) in enumerate(scored[:20], start=1):
            rrf[r[0]] = rrf.get(r[0], 0.0) + 1.2 / (60.0 + rank)
            item = facts_map.setdefault(r[0], {"id": r[0], "category": r[1], "fact": r[2], "updated_at": r[4]})
            item["semantic_sim"] = round(sim, 3)

    c.close()
    ranked = sorted(rrf.items(), key=lambda x: x[1], reverse=True)[:top_k]
    results = []
    for fid, score in ranked:
        item = facts_map[fid]
        item["rrf_score"] = round(score, 4)
        results.append(item)
    return json.dumps({"ok": True, "count": len(results), "vector_used": bool(q_emb), "memories": results}, ensure_ascii=False)


# ==============================================================================
# LLAMAINDEX / RAGFLOW HYBRID DOCUMENT RAG TOOLS
# ==============================================================================
@mcp.tool()
def rag_ingest_text(doc_name: str, content: str) -> str:
    """Chunk and index a document into Alice's Hybrid BM25 + Gemini Vector RAG index (LlamaIndex/RAGFlow style)."""
    doc_name = doc_name.strip()[:120]
    chunks = _chunk_text(content)
    if not doc_name or not chunks:
        return json.dumps({"ok": False, "error": "Missing doc_name or content"})
    c = _conn()
    c.execute("DELETE FROM rag_chunks WHERE doc_name=?", (doc_name,))
    vec_cnt = 0
    for idx, ch in enumerate(chunks):
        emb = _embed_text(ch)
        if emb:
            vec_cnt += 1
        c.execute(
            "INSERT INTO rag_chunks (doc_name, chunk_idx, content, embedding, updated_at) VALUES (?,?,?,?,datetime('now'))",
            (doc_name, idx, ch, emb),
        )
    c.execute("INSERT INTO rag_fts(rag_fts) VALUES('rebuild')")
    c.commit()
    c.close()
    return json.dumps({"ok": True, "doc_name": doc_name, "chunks": len(chunks), "vector_embedded": vec_cnt}, ensure_ascii=False)


@mcp.tool()
def rag_ingest_directory(dir_path: str = "/opt/ai-factory/knowledge") -> str:
    """Ingest all .md/.txt/.json documents inside /opt/ai-factory/knowledge or /opt/ai-factory/workspace into Hybrid RAG."""
    allowed_roots = ("/opt/ai-factory/knowledge", "/opt/ai-factory/workspace")
    real = os.path.realpath(dir_path)
    if not any(real == r or real.startswith(r + "/") for r in allowed_roots):
        return json.dumps({"ok": False, "error": f"Path must be inside {allowed_roots}"})
    if not os.path.isdir(real):
        return json.dumps({"ok": False, "error": f"Directory not found: {real}"})
    ingested = []
    for root, _dirs, files in os.walk(real):
        for fn in sorted(files):
            if fn.endswith((".md", ".txt", ".json", ".py")):
                fp = os.path.join(root, fn)
                if os.path.getsize(fp) > 250000:
                    continue
                rel = os.path.relpath(fp, real)
                txt = open(fp, "r", encoding="utf-8", errors="ignore").read()
                res = json.loads(rag_ingest_text(rel, txt))
                ingested.append({"doc": rel, "chunks": res.get("chunks", 0)})
    return json.dumps({"ok": True, "dir": real, "files_ingested": len(ingested), "details": ingested}, ensure_ascii=False)


@mcp.tool()
def rag_query(query: str, top_k: int = 5) -> str:
    """Hybrid BM25 + Gemini Dense Vector RRF search over ingested knowledge documents with citations."""
    top_k = max(1, min(12, int(top_k)))
    q_emb = _embed_text(query)
    c = _conn()
    rrf = {}
    cmap = {}

    try:
        fts_q = _safe_fts_query(query)
        rows = c.execute(
            "SELECT r.id, r.doc_name, r.chunk_idx, r.content FROM rag_fts f JOIN rag_chunks r ON f.rowid=r.id "
            "WHERE rag_fts MATCH ? ORDER BY bm25(rag_fts) LIMIT 20",
            (fts_q,),
        ).fetchall()
        for rank, r in enumerate(rows, start=1):
            rrf[r[0]] = rrf.get(r[0], 0.0) + 1.0 / (60.0 + rank)
            cmap[r[0]] = {"doc_name": r[1], "chunk_idx": r[2], "content": r[3]}
    except Exception:
        pass

    if q_emb:
        scored = []
        for r in c.execute("SELECT id, doc_name, chunk_idx, content, embedding FROM rag_chunks WHERE embedding IS NOT NULL").fetchall():
            sim = _cosine_blob(q_emb, r[4])
            if sim > 0.25:
                scored.append((sim, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        for rank, (sim, r) in enumerate(scored[:20], start=1):
            rrf[r[0]] = rrf.get(r[0], 0.0) + 1.2 / (60.0 + rank)
            item = cmap.setdefault(r[0], {"doc_name": r[1], "chunk_idx": r[2], "content": r[3]})
            item["semantic_sim"] = round(sim, 3)

    c.close()
    ranked = sorted(rrf.items(), key=lambda x: x[1], reverse=True)[:top_k]
    out = []
    for cid, score in ranked:
        item = cmap[cid]
        item["rrf_score"] = round(score, 4)
        out.append(item)
    return json.dumps({"ok": True, "count": len(out), "vector_used": bool(q_emb), "citations": out}, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
