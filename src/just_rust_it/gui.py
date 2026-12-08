"""Offline localhost web GUI for inspecting migration analysis, graphs, and validation."""

from __future__ import annotations

import html
import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from just_rust_it.io_utils import read_json


def _load_bundle_json(output_dir: Path) -> dict[str, Any]:
    def safe_read(rel: str, default: Any) -> Any:
        p = output_dir / rel
        if p.exists():
            try:
                return read_json(p)
            except Exception:
                return default
        return default

    return {
        "snapshot": safe_read("original_project/project_snapshot.json", {}),
        "manifest": safe_read("migration/migration_manifest.json", {}),
        "dependencies": safe_read("analysis/dependency_graph.json", {}),
        "calls": safe_read("analysis/function_call_graph.json", {}),
        "symbols": safe_read("migration/symbol_mapping.json", []),
        "unresolved": safe_read("migration/unresolved_items.json", []),
        "coverage": safe_read("validation/migration_coverage.json", {}),
    }


def render_dashboard_html(output_dir: Path) -> str:
    data_json = json.dumps(_load_bundle_json(output_dir), ensure_ascii=False)
    safe_dir = html.escape(str(output_dir))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Just Rust It — Offline Migration Dashboard</title>
<style>
  :root {{ --bg:#0f172a; --panel:#1e293b; --text:#e2e8f0; --muted:#94a3b8; --accent:#f97316; --ok:#22c55e; --warn:#eab308; --err:#ef4444; --border:#334155; }}
  * {{ box-sizing: border-box; font-family: system-ui, -apple-system, Segoe UI, sans-serif; }}
  body {{ margin:0; background:var(--bg); color:var(--text); }}
  header {{ padding:16px 24px; background:#020617; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; }}
  header h1 {{ margin:0; font-size:1.2rem; color:var(--accent); }}
  nav {{ display:flex; gap:8px; padding:12px 24px; background:var(--panel); border-bottom:1px solid var(--border); flex-wrap:wrap; }}
  nav button {{ background:#0f172a; color:var(--text); border:1px solid var(--border); padding:8px 14px; border-radius:6px; cursor:pointer; }}
  nav button.active {{ background:var(--accent); color:#020617; font-weight:600; border-color:var(--accent); }}
  main {{ padding:24px; max-width:1280px; margin:0 auto; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(190px, 1fr)); gap:14px; margin-bottom:24px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:16px; }}
  .card .label {{ font-size:0.8rem; color:var(--muted); text-transform:uppercase; }}
  .card .val {{ font-size:1.6rem; font-weight:700; margin-top:6px; }}
  table {{ width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--border); border-radius:8px; overflow:hidden; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid var(--border); text-align:left; font-size:0.9rem; }}
  th {{ background:#0f172a; color:var(--muted); }}
  code {{ background:#0f172a; padding:2px 6px; border-radius:4px; font-size:0.85em; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:0.75rem; font-weight:600; }}
  .b-ok {{ background:rgba(34,197,94,.2); color:var(--ok); }}
  .b-warn {{ background:rgba(234,179,8,.2); color:var(--warn); }}
  .b-err {{ background:rgba(239,68,68,.2); color:var(--err); }}
  .hidden {{ display:none; }}
</style>
</head>
<body>
<header>
  <h1>Just Rust It — Offline Rust Migration Explorer</h1>
  <span style="color:var(--muted);font-size:0.85rem;">Output: <code>{safe_dir}</code></span>
</header>
<nav>
  <button class="active" onclick="showTab('overview', this)">Overview</button>
  <button onclick="showTab('files', this)">Migration Plan & Files</button>
  <button onclick="showTab('symbols', this)">Symbol Mapping</button>
  <button onclick="showTab('graphs', this)">Dependency & Call Graph</button>
  <button onclick="showTab('unresolved', this)">Unresolved Items</button>
</nav>
<main>
  <section id="overview">
    <div class="grid" id="summary-cards"></div>
    <div class="card">
      <h3>Validation Summary</h3>
      <pre id="val-json" style="white-space:pre-wrap;font-size:0.85rem;color:var(--muted);"></pre>
    </div>
  </section>
  <section id="files" class="hidden">
    <table><thead><tr><th>Order</th><th>Tier</th><th>Status</th><th>Source Path</th><th>Rust Path</th><th>Module</th></tr></thead><tbody id="files-body"></tbody></table>
  </section>
  <section id="symbols" class="hidden">
    <table><thead><tr><th>Source Symbol</th><th>Kind</th><th>Rust Symbol</th><th>Strategy</th><th>Preserved</th></tr></thead><tbody id="symbols-body"></tbody></table>
  </section>
  <section id="graphs" class="hidden">
    <div class="card" style="margin-bottom:16px;"><h3>File Dependency Edges</h3><pre id="dep-edges" style="white-space:pre-wrap;font-size:0.85rem;"></pre></div>
    <div class="card"><h3>Function Call Edges</h3><pre id="call-edges" style="white-space:pre-wrap;font-size:0.85rem;"></pre></div>
  </section>
  <section id="unresolved" class="hidden">
    <table><thead><tr><th>Severity</th><th>File</th><th>Category</th><th>Reason</th><th>Suggested Strategy</th></tr></thead><tbody id="unres-body"></tbody></table>
  </section>
</main>
<script>
const DATA = {data_json};
function showTab(id, btn) {{
  document.querySelectorAll('main section').forEach(s => s.classList.add('hidden'));
  document.getElementById(id).classList.remove('hidden');
  document.querySelectorAll('nav button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}}
const sum = (DATA.manifest && DATA.manifest.summary) || {{}};
const cov = DATA.coverage || {{}};
const cards = [
  ['Project', (DATA.snapshot && DATA.snapshot.project_name) || 'N/A'],
  ['Total Files', sum.total_files ?? 0],
  ['Total Symbols', sum.total_symbols ?? 0],
  ['Unresolved', sum.unresolved_items ?? (DATA.unresolved||[]).length],
  ['Symbol Coverage', (cov.symbol_coverage_pct ?? 0) + '%'],
  ['Validation Status', cov.honest_status || 'not_run'],
];
document.getElementById('summary-cards').innerHTML = cards.map(c =>
  `<div class="card"><div class="label">${{c[0]}}</div><div class="val">${{c[1]}}</div></div>`
).join('');
document.getElementById('val-json').textContent = JSON.stringify(cov, null, 2);

document.getElementById('files-body').innerHTML = ((DATA.manifest && DATA.manifest.files) || []).map(f => {{
  const cls = f.status === 'validated' || f.status === 'generated' ? 'b-ok' : (f.status === 'partial' ? 'b-warn' : 'b-err');
  return `<tr><td>${{f.migration_order}}</td><td>${{f.tier}}</td><td><span class="badge ${{cls}}">${{f.status}}</span></td><td><code>${{f.source_path}}</code></td><td><code>${{f.rust_path}}</code></td><td><code>${{f.module_path}}</code></td></tr>`;
}}).join('');

document.getElementById('symbols-body').innerHTML = (DATA.symbols || []).slice(0, 500).map(s =>
  `<tr><td><code>${{s.source_qualified_name}}</code></td><td>${{s.source_kind}}</td><td><code>${{s.rust_qualified_name}}</code></td><td>${{s.strategy}}</td><td>${{s.preserved_name ? 'Yes' : 'Adapted'}}</td></tr>`
).join('');

const fEdges = ((DATA.dependencies && DATA.dependencies.file_dependency_graph && DATA.dependencies.file_dependency_graph.edges) || []);
document.getElementById('dep-edges').textContent = fEdges.map(e => `${{e.from}} -> ${{e.to}} (${{e.kind}})`).join('\\n') || 'No internal file edges.';
const cEdges = ((DATA.calls && DATA.calls.edges) || []);
document.getElementById('call-edges').textContent = cEdges.map(e => `${{e.caller}} -> ${{e.callee}} [${{e.resolution}}]`).join('\\n') || 'No call edges.';

document.getElementById('unres-body').innerHTML = (DATA.unresolved || []).map(u =>
  `<tr><td><span class="badge ${{u.severity === 'high' ? 'b-err' : 'b-warn'}}">${{u.severity}}</span></td><td><code>${{u.file_path}}:${{u.line_number}}</code></td><td>${{u.category}}</td><td>${{u.reason}}</td><td>${{u.suggested_strategy}}</td></tr>`
).join('');
</script>
</body>
</html>"""


def serve_gui(output_dir: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("GUI binds strictly to localhost/loopback for offline security.")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/data":
                body = json.dumps(_load_bundle_json(output_dir)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return
            body = render_dashboard_html(output_dir).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{server.server_port}"
    print(f"Serving offline Just Rust It dashboard at {url} (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
