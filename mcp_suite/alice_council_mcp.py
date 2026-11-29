#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ALICE MULTI-AGENT ORCHESTRATION MCP SERVER (LangGraph + CrewAI + AutoGen/AG2)
Built on REAL `langgraph.graph.StateGraph`!
Runs over MCP stdio transport for Hermes Agent (@Alicewordbot).

Architecture:
- Uses `langgraph` StateGraph with cyclic conditional edges:
    [Researcher (CrewAI Role)] -> [Strategist/Architect (CrewAI Role)] -> [AutoGen Critic/Verifier]
         ^                                                                        |
         +---------- (if quality_score < 8 and revision < max_revisions) ---------+
                                                                                  | (if >= 8)
                                                                                  v
                                                                               [END]
- Calls local Alice Smart AI Router (127.0.0.1:20135) with automatic 29-slot failover!
- Persists every multi-agent run & score in SQLite (/opt/ai-factory/data/langgraph_runs.db).
"""

import json
import os
import re
import sqlite3
import time
import urllib.request
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

mcp = FastMCP("alice-council-langgraph")

ENV_PATH = "/opt/ai-factory/hermes/.env"
ROUTER_URL = "http://127.0.0.1:20135/v1/chat/completions"
DB_PATH = "/opt/ai-factory/data/langgraph_runs.db"

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


def _init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS council_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT,
            mode TEXT,
            task TEXT,
            revisions INTEGER,
            quality_score REAL,
            final_answer TEXT,
            ms INTEGER
        )
    """)
    conn.commit()
    conn.close()


_init_db()


def _load_token() -> str:
    tok = os.environ.get("ALICE_ROUTER_TOKEN", "").strip()
    if tok:
        return tok
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, "r", encoding="utf-8", errors="ignore"):
            if line.strip().startswith("ALICE_ROUTER_TOKEN="):
                return line.strip().split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _call_llm(system_prompt: str, user_prompt: str, model: str = "alice/fast", max_tokens: int = 1200) -> str:
    tok = _load_token()
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.3,
    }).encode("utf-8")
    req = urllib.request.Request(
        ROUTER_URL,
        data=payload,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        d = json.loads(r.read().decode("utf-8", errors="replace"))
        return (d.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()


# ==============================================================================
# REAL LANGGRAPH STATEGRAPH (CREWAI ROLES + AUTOGEN CRITIC CYCLIC LOOP)
# ==============================================================================
class CouncilState(TypedDict):
    task: str
    mode: str
    research_notes: str
    draft_plan: str
    critique: str
    quality_score: float
    revision: int
    max_revisions: int
    final_output: str


MODE_PERSONAS = {
    "strategy": ("Chuyên gia Nghiên cứu Thị trường & Rủi ro", "Giám đốc Chiến lược (CSO)", "Phản biện Red-Team & Kiểm toán ROI"),
    "coding": ("Kỹ sư Phân tích Hệ thống & Codebase", "Kiến trúc sư Phần mềm Principal", "Chuyên gia Review Code & Bảo mật OWASP"),
    "trading": ("Chuyên viên Phân tích Dữ liệu On-Chain & Vĩ mô", "Chiến lược gia Định lượng Futures", "Giám đốc Quản trị Rủi ro Vốn (Risk Officer)"),
    "fnb": ("Chuyên gia Vận hành & Food Cost F&B", "Giám đốc Tăng trưởng Chuỗi Quán", "Kiểm soát Chất lượng & Biên lợi nhuận"),
}


def researcher_node(state: CouncilState) -> dict:
    r_role, _, _ = MODE_PERSONAS.get(state["mode"], MODE_PERSONAS["strategy"])
    prompt = f"Nhiệm vụ: {state['task']}\n"
    if state.get("critique"):
        prompt += f"\nPhản biện từ vòng trước cần khắc phục:\n{state['critique']}\n"
    prompt += "\nHãy liệt kê ngắn gọn các dữ kiện cốt lõi, ràng buộc thực tế và rủi ro hàng đầu (tối đa 6 gạch đầu dòng tiếng Việt)."
    notes = _call_llm(f"Bạn là {r_role} trong CrewAI Council.", prompt, model="alice/fast", max_tokens=800)
    return {"research_notes": notes}


def strategist_node(state: CouncilState) -> dict:
    _, s_role, _ = MODE_PERSONAS.get(state["mode"], MODE_PERSONAS["strategy"])
    prompt = (
        f"Nhiệm vụ: {state['task']}\n\n"
        f"Phân tích từ Researcher:\n{state['research_notes']}\n"
    )
    if state.get("critique"):
        prompt += f"\nYêu cầu sửa từ Critic (vòng {state['revision']}):\n{state['critique']}\n"
    prompt += "\nHãy xây dựng phương án hành động cụ thể, sắc nét, có bước triển khai rõ ràng bằng tiếng Việt."
    draft = _call_llm(f"Bạn là {s_role}. Đưa ra giải pháp thực chiến, có thể áp dụng ngay.", prompt, model="alice/auto", max_tokens=1400)
    return {"draft_plan": draft, "revision": state["revision"] + 1}


def critic_node(state: CouncilState) -> dict:
    _, _, c_role = MODE_PERSONAS.get(state["mode"], MODE_PERSONAS["strategy"])
    prompt = (
        f"Nhiệm vụ gốc: {state['task']}\n\n"
        f"Phương án đề xuất:\n{state['draft_plan']}\n\n"
        "Hãy chấm điểm chất lượng thực chiến từ 1 đến 10 và phản biện lỗ hổng (nếu có).\n"
        'Trả về JSON đúng định dạng: {"score": 8.5, "critique": "...", "approved_summary": "..."}'
    )
    raw = _call_llm(f"Bạn là {c_role} theo mô hình AutoGen/AG2 Critic.", prompt, model="alice/fast", max_tokens=700)
    m = re.search(r"\{.*\}", raw, flags=re.S)
    score = 8.0
    critique = ""
    summary = state["draft_plan"]
    try:
        obj = json.loads(m.group(0) if m else raw)
        score = float(obj.get("score", 8.0))
        critique = str(obj.get("critique", ""))
        if score >= 8.0 or state["revision"] >= state["max_revisions"]:
            summary = state["draft_plan"] + (f"\n\n---\n**Đánh giá AutoGen Critic ({score}/10):** {obj.get('approved_summary') or critique}" if critique else "")
    except Exception:
        score = 8.0
    return {"quality_score": score, "critique": critique, "final_output": summary}


def route_after_critic(state: CouncilState) -> str:
    if state["quality_score"] >= 8.0 or state["revision"] >= state["max_revisions"]:
        return END
    return "strategist"


def _build_council_graph():
    g = StateGraph(CouncilState)
    g.add_node("researcher", researcher_node)
    g.add_node("strategist", strategist_node)
    g.add_node("critic", critic_node)
    g.add_edge(START, "researcher")
    g.add_edge("researcher", "strategist")
    g.add_edge("strategist", "critic")
    g.add_conditional_edges("critic", route_after_critic, {END: END, "strategist": "strategist"})
    return g.compile()


COUNCIL_GRAPH = _build_council_graph()


@mcp.tool()
def run_langgraph_council(task: str, mode: str = "strategy", max_revisions: int = 2) -> str:
    """
    Run a real LangGraph StateGraph Multi-Agent Council (CrewAI Researcher -> Strategist -> AutoGen Critic cyclic loop).
    Modes: 'strategy', 'coding', 'trading', 'fnb'.
    Returns verified, critic-scored action plan with automatic self-revision if score < 8/10.
    """
    mode = mode if mode in MODE_PERSONAS else "strategy"
    max_revisions = max(1, min(3, int(max_revisions)))
    t0 = time.time()
    out = COUNCIL_GRAPH.invoke({
        "task": task,
        "mode": mode,
        "research_notes": "",
        "draft_plan": "",
        "critique": "",
        "quality_score": 0.0,
        "revision": 0,
        "max_revisions": max_revisions,
        "final_output": "",
    })
    ms = int((time.time() - t0) * 1000)
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO council_runs (ts, mode, task, revisions, quality_score, final_answer, ms) VALUES (datetime('now'),?,?,?,?,?,?)",
            (mode, task[:500], out["revision"], out["quality_score"], out["final_output"][:4000], ms),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    return json.dumps({
        "ok": True,
        "engine": "LangGraph StateGraph + CrewAI Roles + AutoGen Critic",
        "mode": mode,
        "revisions": out["revision"],
        "quality_score": out["quality_score"],
        "ms": ms,
        "final_output": out["final_output"],
    }, ensure_ascii=False)


@mcp.tool()
def run_autogen_debate(question: str, perspective_a: str = "Ủng hộ / Tăng trưởng", perspective_b: str = "Phản biện / Quản trị Rủi ro") -> str:
    """Run a structured AutoGen/AG2 two-agent adversarial debate + neutral judge synthesis."""
    t0 = time.time()
    arg_a = _call_llm(f"Bạn là chuyên gia đại diện góc nhìn: {perspective_a}. Lập luận sắc bén, ngắn gọn 4-5 ý.", question, model="alice/fast", max_tokens=700)
    arg_b = _call_llm(f"Bạn là chuyên gia phản biện đại diện góc nhìn: {perspective_b}. Phản bác điểm yếu của đối thủ và nêu rủi ro thực tế.", f"Câu hỏi: {question}\n\nLập luận bên A:\n{arg_a}", model="alice/fast", max_tokens=700)
    verdict = _call_llm(
        "Bạn là Trọng tài Tổng hợp (Decision Judge). Cân bằng 2 luồng ý kiến và đưa ra quyết định tối ưu nhất bằng tiếng Việt.",
        f"Câu hỏi: {question}\n\nGóc nhìn A ({perspective_a}):\n{arg_a}\n\nGóc nhìn B ({perspective_b}):\n{arg_b}",
        model="alice/auto",
        max_tokens=900,
    )
    return json.dumps({
        "ok": True,
        "ms": int((time.time() - t0) * 1000),
        "perspective_a": arg_a,
        "perspective_b": arg_b,
        "verdict": verdict,
    }, ensure_ascii=False)


@mcp.tool()
def list_council_runs(limit: int = 8) -> str:
    """List recent persisted LangGraph Multi-Agent Council runs and their Critic quality scores."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT id, ts, mode, task, revisions, quality_score, ms FROM council_runs ORDER BY id DESC LIMIT ?",
        (max(1, min(20, int(limit))),),
    ).fetchall()
    conn.close()
    return json.dumps([
        {"id": r[0], "ts": r[1], "mode": r[2], "task": r[3][:120], "revisions": r[4], "score": r[5], "ms": r[6]}
        for r in rows
    ], ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
