#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ALICE SELF-IMPROVING OPTIMIZER MCP SERVER (DSPy + OpenHands Plan-Verify-Repair patterns)
Programmatically compiles, benchmarks, and persists optimal prompt signatures using
metric-driven judge scoring via local Alice Smart AI Router (127.0.0.1:20135).
"""

import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone, timedelta

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

mcp = FastMCP("alice-self-improve-dspy")

ENV_PATH = "/opt/ai-factory/hermes/.env"
ROUTER_URL = "http://127.0.0.1:20135/v1/chat/completions"
ROUTER_STATUS_URL = "http://127.0.0.1:20135/status"
COMPILED_PATH = "/opt/ai-factory/data/dspy_compiled_prompts.json"

os.makedirs(os.path.dirname(COMPILED_PATH), exist_ok=True)
VN_TZ = timezone(timedelta(hours=7))


def _load_token() -> str:
    tok = os.environ.get("ALICE_ROUTER_TOKEN", "").strip()
    if tok:
        return tok
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, "r", encoding="utf-8", errors="ignore"):
            if line.strip().startswith("ALICE_ROUTER_TOKEN="):
                return line.strip().split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _llm(system_p: str, user_p: str, model: str = "alice/fast", max_tokens: int = 900) -> str:
    tok = _load_token()
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system_p}, {"role": "user", "content": user_p}],
        "max_tokens": max_tokens,
        "temperature": 0.35,
    }).encode("utf-8")
    req = urllib.request.Request(ROUTER_URL, data=payload, headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=35) as r:
        d = json.loads(r.read().decode("utf-8", errors="replace"))
        return (d.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()


def _load_compiled() -> dict:
    if os.path.exists(COMPILED_PATH):
        try:
            return json.load(open(COMPILED_PATH, "r", encoding="utf-8"))
        except Exception:
            pass
    return {}


@mcp.tool()
def dspy_optimize_prompt(task_type: str, base_instruction: str, sample_input: str, criteria: str = "Chính xác, súc tích, thực chiến, cấu trúc rõ ràng") -> str:
    """
    DSPy-style programmatic prompt compiler:
    1) Generates 2 improved candidate prompt signatures from base_instruction.
    2) Runs base + candidates against sample_input.
    3) Evaluates all 3 outputs against criteria using a strict Judge metric (0-10).
    4) Persists the highest-scoring compiled signature to /opt/ai-factory/data/dspy_compiled_prompts.json.
    """
    t0 = time.time()
    key = re.sub(r"[^a-zA-Z0-9_\-]", "_", task_type.strip().lower())[:48] or "general"

    # Step 1: Propose 2 stronger instruction variants (MIPRO/COPRO-style)
    prop_raw = _llm(
        "Bạn là DSPy Prompt Optimizer. Tạo đúng 2 phiên bản System Prompt tối ưu hơn bản gốc (v1: cấu trúc sắc gọn, v2: suy luận từng bước + kiểm chứng lỗi). Trả về JSON: {\"v1\":\"...\", \"v2\":\"...\"}",
        f"Task: {task_type}\nCriteria: {criteria}\nBase prompt:\n{base_instruction}",
        model="alice/fast",
        max_tokens=800,
    )
    m = re.search(r"\{.*\}", prop_raw, flags=re.S)
    variants = {"base": base_instruction}
    try:
        j = json.loads(m.group(0) if m else prop_raw)
        if j.get("v1"):
            variants["dspy_v1"] = str(j["v1"])
        if j.get("v2"):
            variants["dspy_v2"] = str(j["v2"])
    except Exception:
        variants["dspy_v1"] = base_instruction + "\nHãy suy luận có cấu trúc, loại bỏ dư thừa và kiểm chứng trước khi kết luận."

    # Step 2 & 3: Execute & Score each candidate
    evals = []
    for name, instr in variants.items():
        ans = _llm(instr, sample_input, model="alice/fast", max_tokens=700)
        judge_raw = _llm(
            'Bạn là Metric Judge nghiêm khắc (thang điểm 0-10). Trả về JSON: {"score": 8.5, "reason": "..."}',
            f"Tiêu chí: {criteria}\nĐề bài: {sample_input}\nCâu trả lời:\n{ans}",
            model="alice/fast",
            max_tokens=300,
        )
        jm = re.search(r"\{.*\}", judge_raw, flags=re.S)
        score, reason = 7.0, ""
        try:
            jj = json.loads(jm.group(0) if jm else judge_raw)
            score = float(jj.get("score", 7.0))
            reason = str(jj.get("reason", ""))[:160]
        except Exception:
            pass
        evals.append({"variant": name, "score": score, "reason": reason, "instruction": instr, "sample_preview": ans[:240]})

    evals.sort(key=lambda x: x["score"], reverse=True)
    winner = evals[0]

    store = _load_compiled()
    store[key] = {
        "task_type": key,
        "updated_at": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S ICT"),
        "winning_variant": winner["variant"],
        "score": winner["score"],
        "criteria": criteria,
        "compiled_instruction": winner["instruction"],
    }
    with open(COMPILED_PATH, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)

    return json.dumps({
        "ok": True,
        "task_type": key,
        "winner": winner["variant"],
        "best_score": winner["score"],
        "ms": int((time.time() - t0) * 1000),
        "compiled_instruction": winner["instruction"],
        "leaderboard": [{"variant": e["variant"], "score": e["score"], "reason": e["reason"]} for e in evals],
    }, ensure_ascii=False)


@mcp.tool()
def dspy_get_compiled_prompts() -> str:
    """Retrieve all DSPy-compiled high-scoring prompt signatures saved on the VPS."""
    return json.dumps(_load_compiled(), ensure_ascii=False, indent=2)


@mcp.tool()
def router_self_diagnostics() -> str:
    """Inspect Alice Smart Router v2.0 live health, Thought-Signature Vault, adaptive EWMA scores, and cooldowns."""
    try:
        with urllib.request.urlopen(ROUTER_STATUS_URL, timeout=5) as r:
            st = json.loads(r.read().decode("utf-8"))
        return json.dumps({
            "ok": True,
            "version": st.get("version"),
            "healthy_slots": f"{st.get('healthy_slots')}/{st.get('total_slots')}",
            "total_requests": st.get("total_requests"),
            "total_failovers": st.get("total_failovers"),
            "total_400_healed": st.get("total_400_healed"),
            "thought_signature_vault": st.get("thought_signature_vault"),
            "active_cooldowns": st.get("active_cooldowns"),
            "last_route": st.get("last_route"),
            "top_models": sorted(
                [{"slot": k, **v} for k, v in (st.get("per_model_stats") or {}).items()],
                key=lambda x: x.get("score", 0),
                reverse=True,
            )[:8],
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        return json.dumps({"ok": False, "error": str(e)[:150]})


if __name__ == "__main__":
    mcp.run()
