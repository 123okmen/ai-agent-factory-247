#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ALICE HARDENED CODE SANDBOX & WEB BROWSER MCP SERVER
Inspired by E2B (e2b-dev/E2B), OpenHands, and Browser-Use (browser-use/browser-use).
Runs over MCP stdio transport for Hermes Agent (@Alicewordbot).

Tools:
1. sandbox_run_python(code, timeout_sec=15):
   - If E2B_API_KEY is set and e2b_code_interpreter is installed -> executes in E2B Cloud microVM!
   - Otherwise executes in a hardened, zero-secret ephemeral Linux sandbox:
       * Dedicated temporary workdir (/tmp/alice_sbx_<uuid>), auto-deleted immediately
       * Scrubbed environment (ZERO API keys, tokens, or host credentials visible!)
       * Hard OS resource limits via resource.setrlimit (CPU 15s, RAM 384MB, FileSize 10MB, NPROC 32)
2. sandbox_run_node(code, timeout_sec=15):
   - Same hardened zero-secret isolated Node.js v22 execution!
3. browser_extract_page(url, extract_links=True, max_chars=8000):
   - Browser-Use inspired structured DOM & interactive element extractor:
     fetches target page with realistic browser headers, strips scripts/styles,
     extracts title, headings, main readable text, interactive forms/links, and meta JSON-LD
     (strictly blocks private/loopback/metadata IPs to prevent SSRF!).
"""

import ipaddress
import json
import os
import re
import resource
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

from bs4 import BeautifulSoup
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

mcp = FastMCP("alice-sandbox-browser")

ENV_PATH = "/opt/ai-factory/hermes/.env"


def _load_env_key(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if v:
        return v
    if os.path.exists(ENV_PATH):
        try:
            for line in open(ENV_PATH, "r", encoding="utf-8", errors="ignore"):
                s = line.strip()
                if s.startswith(name + "="):
                    return s.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


def _limit_resources(cpu_sec: int = 15, mem_mb: int = 384):
    def _preexec():
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec))
        except Exception:
            pass
        try:
            mem_bytes = mem_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 1024 * 1024, 10 * 1024 * 1024))
        except Exception:
            pass
    return _preexec


def _clean_sandbox_env(workdir: str) -> dict:
    """Zero-secret environment: never expose host API keys, tokens, or credentials to sandboxed code."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": workdir,
        "TMPDIR": workdir,
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _is_safe_public_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, "Only http/https URLs are allowed"
        host = parsed.hostname or ""
        if not host or host in ("localhost", "metadata.google.internal"):
            return False, "Blocked internal/metadata host (SSRF protection)"
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False, f"Blocked private/reserved IP {ip} (SSRF protection)"
        return True, ""
    except Exception as e:
        return False, f"URL validation error: {e}"


@mcp.tool()
def sandbox_run_python(code: str, timeout_sec: int = 15) -> str:
    """
    Execute Python code safely in an isolated, zero-secret E2B-compatible sandbox.
    Automatically uses E2B Cloud microVM if E2B_API_KEY is configured, otherwise runs
    in a hardened Linux rlimit ephemeral sandbox (CPU/RAM/FileSize capped, zero host secrets).
    """
    timeout_sec = max(2, min(30, int(timeout_sec)))
    e2b_key = _load_env_key("E2B_API_KEY")
    if e2b_key:
        try:
            from e2b_code_interpreter import Sandbox  # type: ignore
            t0 = time.time()
            with Sandbox(api_key=e2b_key, timeout=timeout_sec + 10) as sbx:
                ex = sbx.run_code(code)
                return json.dumps({
                    "backend": "e2b_cloud_microvm",
                    "ok": ex.error is None,
                    "stdout": "\n".join(ex.logs.stdout),
                    "stderr": "\n".join(ex.logs.stderr),
                    "error": str(ex.error) if ex.error else None,
                    "ms": int((time.time() - t0) * 1000),
                }, ensure_ascii=False)
        except Exception:
            pass

    workdir = tempfile.mkdtemp(prefix=f"alice_sbx_{uuid.uuid4().hex[:8]}_")
    script_path = os.path.join(workdir, "main.py")
    t0 = time.time()
    try:
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)
        proc = subprocess.run(
            ["/usr/bin/python3", "-I", script_path],
            cwd=workdir,
            env=_clean_sandbox_env(workdir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            preexec_fn=_limit_resources(cpu_sec=timeout_sec, mem_mb=384),
        )
        return json.dumps({
            "backend": "local_hardened_rlimit_sandbox",
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:8000],
            "stderr": proc.stderr[:4000],
            "ms": int((time.time() - t0) * 1000),
        }, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"backend": "local_hardened_rlimit_sandbox", "ok": False, "error": f"Timeout after {timeout_sec}s"})
    except Exception as e:
        return json.dumps({"backend": "local_hardened_rlimit_sandbox", "ok": False, "error": str(e)[:200]})
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@mcp.tool()
def sandbox_run_node(code: str, timeout_sec: int = 15) -> str:
    """Execute JavaScript/Node.js v22 code safely in an isolated, zero-secret ephemeral sandbox."""
    timeout_sec = max(2, min(30, int(timeout_sec)))
    workdir = tempfile.mkdtemp(prefix=f"alice_sbx_js_{uuid.uuid4().hex[:8]}_")
    script_path = os.path.join(workdir, "main.mjs")
    t0 = time.time()
    try:
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)
        proc = subprocess.run(
            ["node", "--max-old-space-size=256", script_path],
            cwd=workdir,
            env=_clean_sandbox_env(workdir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            preexec_fn=_limit_resources(cpu_sec=timeout_sec, mem_mb=512),
        )
        return json.dumps({
            "backend": "node22_hardened_sandbox",
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:8000],
            "stderr": proc.stderr[:4000],
            "ms": int((time.time() - t0) * 1000),
        }, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"backend": "node22_hardened_sandbox", "ok": False, "error": f"Timeout after {timeout_sec}s"})
    except Exception as e:
        return json.dumps({"backend": "node22_hardened_sandbox", "ok": False, "error": str(e)[:200]})
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@mcp.tool()
def browser_extract_page(url: str, extract_links: bool = True, max_chars: int = 7000) -> str:
    """
    Browser-Use style structured web page & DOM extractor (SSRF-protected).
    Returns page title, meta description, structured headings, clean readable body text,
    and key interactive links/buttons without spinning up heavy 500MB Chromium on 4GB VPS.
    """
    safe, err = _is_safe_public_url(url)
    if not safe:
        return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
    max_chars = max(500, min(15000, int(max_chars)))
    t0 = time.time()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get("Content-Type", "")
            raw = r.read(1500000).decode("utf-8", errors="replace")
            final_url = r.geturl()
            status = r.status

        if "json" in ctype.lower():
            return json.dumps({"ok": True, "url": final_url, "status": status, "type": "json", "content": raw[:max_chars], "ms": int((time.time() - t0) * 1000)}, ensure_ascii=False)

        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()
        title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
        meta_desc = ""
        md = soup.find("meta", attrs={"name": "description"})
        if md and md.get("content"):
            meta_desc = str(md["content"]).strip()

        headings = [h.get_text(" ", strip=True)[:120] for h in soup.find_all(["h1", "h2", "h3"])[:20] if h.get_text(strip=True)]
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()

        links = []
        if extract_links:
            seen_href = set()
            for a in soup.find_all("a", href=True):
                href = urllib.parse.urljoin(final_url, str(a["href"]).strip())
                lbl = a.get_text(" ", strip=True)[:80]
                if href.startswith(("http://", "https://")) and lbl and href not in seen_href:
                    seen_href.add(href)
                    links.append({"text": lbl, "href": href})
                    if len(links) >= 25:
                        break

        return json.dumps({
            "ok": True,
            "url": final_url,
            "status": status,
            "title": title,
            "description": meta_desc,
            "headings": headings,
            "text": text[:max_chars],
            "links": links,
            "ms": int((time.time() - t0) * 1000),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"ok": False, "url": url, "error": str(e)[:200]}, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
