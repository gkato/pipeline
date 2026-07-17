"""Optional visual plan-review stage (design §5 — the "human approves plan" gate).

`pipe plan-review <ID>` renders a plan (runs/<id>/plan.json) to a self-contained HTML view
— a Mermaid task-DAG + a task table + sizing stats — and opens it in a swappable annotator
(lavish by default) so a human can annotate tasks/edges before any local-model cycles are
spent. It is PURELY ADDITIVE: if never invoked, plan -> run is unchanged.

Two parts, cleanly separated:
  * render_plan_html — deterministic, no I/O, unit-tested. This is the substantive work.
  * open_review      — thin subprocess wrapper around the pinned annotator CLI.
"""

from __future__ import annotations

import html
import re
import subprocess
from pathlib import Path
from typing import Callable

from schemas import BacklogItem, Plan, Task

# lavish/mermaid are pinned via config (never float); these are the fallbacks.
_DEFAULT_LAVISH_VERSION = "0.1.36"
_DEFAULT_MERMAID_VERSION = "11"

# Files under these roots (or with these extensions) mark a task as frontend work.
_FRONTEND_ROOTS = ("apps/web/",)
_FRONTEND_EXTS = (".tsx", ".css")


def _node_id(task_id: str) -> str:
    """Mermaid-safe node id (alphanumeric/underscore)."""
    return re.sub(r"\W", "_", task_id)


def _mermaid(plan: Plan, cap: int) -> str:
    """A `flowchart TD` of the task DAG. Lavish makes each node a clickable annotation
    target, so labels carry the info a reviewer sizes a plan on (executor + est tokens)."""
    ids = {t.id for t in plan.tasks}
    lines = ["flowchart TD"]
    for t in plan.tasks:
        tokens = f"~{t.est_output_tokens}" if t.est_output_tokens is not None else "?"
        over = t.envelope_applies() and not t.fits_envelope(cap)
        flag = " ⚠" if over else ""
        label = html.escape(f"{t.id} · {t.title}").replace('"', "'")
        lines.append(f'    {_node_id(t.id)}["{label}<br/>{t.executor.value} · {tokens} tok{flag}"]')
    for t in plan.tasks:
        for dep in t.depends_on:
            if dep in ids:
                lines.append(f"    {_node_id(dep)} --> {_node_id(t.id)}")
    return "\n".join(lines)


def _task_rows(plan: Plan, cap: int) -> str:
    rows = []
    for t in plan.topo_order():
        over = t.envelope_applies() and not t.fits_envelope(cap)
        fit = "over ⚠" if over else "ok"
        deps = ", ".join(t.depends_on) or "—"
        files = ", ".join(t.target_files) or "—"
        tokens = t.est_output_tokens if t.est_output_tokens is not None else "?"
        cells = [t.id, t.title, t.executor.value, deps, files, str(tokens), fit]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells) + "</tr>")
    return "\n".join(rows)


def plan_touches_frontend(plan: Plan) -> bool:
    """True if any task writes frontend files (apps/web or .tsx/.css targets)."""
    for t in plan.tasks:
        for f in list(t.target_files) + ([t.test_file] if t.test_file else []):
            if f.startswith(_FRONTEND_ROOTS) or f.endswith(_FRONTEND_EXTS):
                return True
    return False


def _frontend_tasks(plan: Plan) -> list[Task]:
    return [
        t for t in plan.tasks
        if any(f.startswith(_FRONTEND_ROOTS) or f.endswith(_FRONTEND_EXTS)
               for f in t.target_files)
    ]


def build_prototype_prompt(plan: Plan, item: BacklogItem | None, config: dict) -> str:
    """Prompt Claude to render the PLANNED UI as one self-contained static HTML mockup.

    The point is comprehension-checking, not pixel-perfection: the reviewer looks at the
    prototype and immediately sees whether the plan understood the screens, panels, and flows
    — before any coding tokens are spent. The design-system doc keeps it on-brand so drift
    from the tokens/components is also visible at review time.
    """
    design_doc = ""
    for doc in config.get("plan", {}).get("governing_docs", []):
        if "design-system" in doc.lower():
            p = Path(doc)
            if p.is_file():
                design_doc = p.read_text()[:15000]
            break

    tasks = _frontend_tasks(plan)
    task_lines = "\n".join(
        f"- {t.id} · {t.title}\n  files: {', '.join(t.target_files)}\n  instruction: {t.instruction[:400]}"
        for t in tasks
    )
    parts = [
        "You are producing a STATIC UI PROTOTYPE for a plan-review gate. A human will look at "
        "this mockup to judge whether the plan below understood the feature's UI correctly — "
        "BEFORE any code is written. Fidelity of UNDERSTANDING matters more than polish.",
        f"\nFeature: {plan.backlog_ref} — {plan.summary}",
        f"Item description:\n{item.description[:3000] if item and item.description else '(none)'}",
        f"\nPlanned frontend tasks:\n{task_lines}",
        "\nDesign system (follow its tokens/components — colors, spacing, type scale):\n"
        + (design_doc or "(design-system doc not found — use a clean, neutral admin-console style)"),
        "\nRules:",
        "- ONE self-contained HTML document: inline <style>, NO external assets/fonts/scripts.",
        "- Render every screen/panel/state the tasks above imply (use realistic sample data; "
        "NO real personal data — invented names only).",
        "- Annotate each region with a small gray label naming the task id it comes from "
        "(e.g. 'T3 — versions panel') so the reviewer can map UI back to the plan.",
        "- If the plan implies interactions (tabs, modals, toasts), show each state statically "
        "side-by-side rather than scripting them.",
        "\nReply with EXACTLY one fenced block:\n```html\n<!doctype html>...\n```",
    ]
    return "\n".join(parts)


_HTML_FENCE = re.compile(r"```html\s*(?P<body>.*?)```", re.DOTALL)

# https://www.figma.com/design/<file_key>/<name>?node-id=123-456  (also /file/, /proto/)
_FIGMA_URL = re.compile(
    r"figma\.com/(?:design|file|proto)/(?P<key>[A-Za-z0-9]+)[^?]*"
    r"(?:\?.*?node-id=(?P<node>[\w:-]+))?"
)


def parse_figma_ref(url: str) -> tuple[str, str | None] | None:
    """Extract (file_key, node_id) from a Figma URL. node-id URL form `123-456` is
    normalized to the API form `123:456`. Returns None if the URL isn't Figma."""
    m = _FIGMA_URL.search(url)
    if not m:
        return None
    node = m.group("node")
    return m.group("key"), (node.replace("-", ":") if node else None)


def build_figma_fetch_prompt(pending: list[tuple[str, str, Path]]) -> str:
    """Prompt the Claude CLI to render referenced Figma frames to PNGs via the Figma MCP.

    `pending` is [(url, label, out_path)]. The harness runs *inside* Claude Code (Claude is
    its "operating system"), so an authenticated Figma MCP session is reachable — no personal
    access token or REST call needed. Claude renders each frame with the MCP and writes the PNG
    to the exact absolute path we hand it; Python then base64-encodes whatever landed.
    """
    lines = [
        "You have the Figma MCP available. For EACH Figma frame below, render it to a PNG and "
        "save it to the EXACT absolute path given. Use the Figma MCP tools — get_screenshot "
        "(pass the frame's fileKey + nodeId; if it returns a short-lived URL + curl command, "
        "run the curl to write the PNG to the path) or download_assets. Use scale/maxDimension "
        "≈2x so the frame is legible. Do NOT use the Figma REST API or open a browser.",
        "",
        "Frames:",
    ]
    for url, _label, out in pending:
        lines.append(f"- url: {url}\n  save_to: {out}")
    lines += [
        "",
        "When done, reply with EXACTLY one fenced JSON block naming the frames you saved "
        "(each path must equal the save_to you were given). Omit any frame you could not "
        'render; if none succeeded, reply with {"saved": []}.',
        '```json\n{"saved": [{"url": "...", "path": "..."}]}\n```',
    ]
    return "\n".join(lines)


def fetch_figma_frames(
    refs: list[str], cache_dir: Path, *, client=None, config: dict | None = None
) -> list[tuple[str, str]]:
    """Render the referenced Figma frames to PNG via the Figma MCP and return [(label, data_uri)].

    The harness runs *inside* Claude Code (Claude is its operating system), so the Figma MCP
    session is reachable: we drive the Claude CLI to render each uncached frame with the MCP
    tools and write the PNG into `cache_dir`, then base64-encode it here. PNGs are cached keyed
    by file+node, so a re-open is offline/instant and never re-invokes Claude. Failures skip
    that ref — the Figma panel is a review aid, never a blocker.
    """
    import base64

    # Parse every ref up front so caching + labels are deterministic; drop non-Figma URLs.
    entries: list[tuple[str, str, Path]] = []  # (url, label, cache_path)
    for ref in refs:
        parsed = parse_figma_ref(ref)
        if not parsed:
            continue
        key, node = parsed
        label = f"{key}/{node or 'page'}"
        cache = cache_dir / f"figma-{key}-{(node or 'page').replace(':', '-')}.png"
        entries.append((ref, label, cache))

    pending = [(url, label, cache.resolve()) for url, label, cache in entries if not cache.is_file()]
    if pending:
        try:
            import coder

            # Headless `claude -p` can't prompt for permission, so the Figma-fetch call must be
            # handed an explicit --allowedTools allowlist or every MCP/Bash call is denied. Scope
            # it to exactly what the fetch needs (Figma render tools + curl/write for the PNG) so
            # the coder's broad, shared cli_cmd permissions are left untouched.
            allowed = (config or {}).get("plan_review", {}).get(
                "figma_allowed_tools",
                [
                    "mcp__figma__get_screenshot",
                    "mcp__figma__download_assets",
                    "mcp__figma__get_metadata",
                    "Bash",
                    "Write",
                    "Read",
                ],
            )
            client = client or coder.build_claude_client(
                config or {}, extra_args=["--allowedTools", ",".join(allowed)]
            )
            # Best-effort: the PNGs that land in cache are the source of truth, not the reply —
            # we read the files back below regardless of how Claude phrased its manifest.
            client.complete(build_figma_fetch_prompt(pending))
        except Exception:
            pass

    frames: list[tuple[str, str]] = []
    for _url, label, cache in entries:
        try:
            if cache.is_file():
                b64 = base64.b64encode(cache.read_bytes()).decode()
                frames.append((label, f"data:image/png;base64,{b64}"))
        except Exception:
            continue
    return frames


def generate_prototype(
    plan: Plan, item: BacklogItem | None, config: dict, *, client=None
) -> str | None:
    """Call Claude to build the prototype HTML. Returns None on any failure — the
    prototype is an aid to the review, never a blocker for it."""
    import coder

    try:
        client = client or coder.build_claude_client(config)
        raw = client.complete(build_prototype_prompt(plan, item, config))
    except Exception:
        return None
    m = _HTML_FENCE.search(raw)
    if m:
        return m.group("body").strip()
    # Tolerate an unfenced reply that is still a full document.
    stripped = raw.strip()
    if stripped.lower().startswith("<!doctype") or stripped.lower().startswith("<html"):
        return stripped
    return None


def _prior_task_rows(prior: Plan) -> str:
    """Rows for a re-plan's already-built previous tasks (no envelope column — informational)."""
    rows = []
    for t in prior.tasks:
        files = ", ".join(t.target_files) or "—"
        cells = [t.id, t.title, t.executor.value, files]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells) + "</tr>")
    return "\n".join(rows)


def render_plan_html(
    plan: Plan, item: BacklogItem | None = None, config: dict | None = None,
    prototype_html: str | None = None,
    figma_frames: list[tuple[str, str]] | None = None,
    prior_plan: Plan | None = None,
) -> str:
    """Render a plan to a standalone HTML document for annotation review (deterministic).

    When `prior_plan` is given (a re-plan), the page also shows the previous attempt's tasks so the
    reviewer sees the full picture — what was already built + the corrective delta this plan adds —
    beside the prototype and figma frames."""
    config = config or {}
    cap = config.get("envelope", {}).get("output_tokens_min", 4000)
    mermaid_ver = config.get("plan_review", {}).get("mermaid_version", _DEFAULT_MERMAID_VERSION)

    is_replan = prior_plan is not None or plan.replan_of is not None
    title = html.escape(item.title if item else plan.summary)
    status = html.escape(item.status.value if item else "—")
    itype = html.escape(item.type.value if item else "—")
    over_count = sum(1 for t in plan.tasks if t.envelope_applies() and not t.fits_envelope(cap))
    total_tokens = sum(t.est_output_tokens or 0 for t in plan.tasks)
    criteria = html.escape(item.description) if item and item.description else ""

    replan_section = ""
    if is_replan:
        prior_rows = (
            f"""<table>
<thead><tr><th>ID</th><th>Title</th><th>Executor</th><th>Target files</th></tr></thead>
<tbody>
{_prior_task_rows(prior_plan)}
</tbody>
</table>"""
            if prior_plan is not None and prior_plan.tasks
            else '<p class="meta">(previous plan unavailable)</p>'
        )
        replan_section = f"""
<div class="replan">
<h2>Re-plan — building on <code>{html.escape(plan.replan_of or "?")}</code></h2>
<p class="meta">This plan CORRECTS a previous attempt. The tasks below were already built; the
<b>Corrective tasks</b> section further down is only the delta this re-plan adds or changes. The
guidance driving the correction is in the acceptance-criteria block at the bottom.</p>
{prior_rows}
</div>
"""

    tasks_heading = "Corrective tasks (this re-plan)" if is_replan else "Tasks"
    dag_heading = "Corrective task DAG" if is_replan else "Task DAG"

    proto_section = ""
    if prototype_html or figma_frames:
        # srcdoc keeps the page fully self-contained (single file for lavish to serve) while
        # sandboxing the prototype's own styles away from this document's.
        proto_iframe = (
            f'<iframe class="proto" srcdoc="{html.escape(prototype_html, quote=True)}"'
            ' sandbox="" title="UI prototype"></iframe>'
            if prototype_html else '<p class="meta">(no prototype generated)</p>'
        )
        figma_imgs = "\n".join(
            f'<figure><img src="{uri}" alt="Figma {html.escape(lbl)}">'
            f"<figcaption>{html.escape(lbl)}</figcaption></figure>"
            for lbl, uri in (figma_frames or [])
        ) or '<p class="meta">(no Figma reference — add figma_refs to the backlog item)</p>'
        if figma_frames:
            # Both sides available -> the actual comprehension check: intended vs understood.
            proto_section = f"""
<h2>Intended (Figma) vs understood (prototype)</h2>
<p class="meta">Left: the design frames referenced by the backlog item. Right: what Claude
believes the plan builds. Divergence here means the plan misunderstood the UI — annotate it.</p>
<div class="compare">
  <div><h3>Intended — Figma</h3>{figma_imgs}</div>
  <div><h3>Understood — prototype</h3>{proto_iframe}</div>
</div>
"""
        else:
            proto_section = f"""
<h2>UI prototype (Claude's understanding of the planned frontend)</h2>
<p class="meta">Generated from the plan's frontend tasks + the design-system doc. Judge whether
the screens/panels/flows below match what you intended — annotate anything misunderstood.</p>
{proto_iframe}
"""

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Plan review — {html.escape(plan.backlog_ref)}</title>
<style>
  body {{ font: 15px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem auto; max-width: 60rem; padding: 0 1rem; color: #1a1a1a; }}
  h1 {{ font-size: 1.4rem; margin-bottom: .25rem; }}
  .meta {{ color: #555; margin-bottom: 1.5rem; }}
  .stats {{ display: flex; gap: 1.5rem; flex-wrap: wrap; margin: 1rem 0; }}
  .stats b {{ font-size: 1.3rem; display: block; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: .9rem; }}
  th, td {{ border: 1px solid #ddd; padding: .4rem .6rem; text-align: left; vertical-align: top; }}
  th {{ background: #f5f5f5; }}
  .diagram {{ overflow-x: auto; border: 1px solid #eee; border-radius: 6px; padding: 1rem; }}
  .warn {{ color: #b45309; }}
  h2 {{ font-size: 1.1rem; margin-top: 2rem; }}
  .proto {{ width: 100%; height: 70vh; border: 1px solid #ddd; border-radius: 6px; background: #fff; }}
  .compare {{ display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; align-items: start; }}
  .compare figure {{ margin: 0 0 1rem; }}
  .compare img {{ max-width: 100%; border: 1px solid #ddd; border-radius: 6px; }}
  .compare figcaption {{ color: #555; font-size: .8rem; margin-top: .25rem; }}
  .compare h3 {{ font-size: .95rem; margin: 0 0 .5rem; }}
  .replan {{ border-left: 4px solid #6366f1; background: #f5f5ff; padding: .5rem 1rem; border-radius: 0 6px 6px 0; margin: 1.5rem 0; }}
  .replan h2 {{ margin-top: .75rem; }}
</style>
<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@{mermaid_ver}/dist/mermaid.esm.min.mjs";
  mermaid.initialize({{ startOnLoad: true, securityLevel: "loose" }});
</script>
</head>
<body>
<h1>{html.escape(plan.backlog_ref)} — {title}</h1>
<div class="meta">{itype} / {status} · branch <code>{html.escape(plan.branch)}</code> · {html.escape(plan.summary)}</div>

<div class="stats">
  <div><b>{len(plan.tasks)}</b> {"corrective tasks" if is_replan else "tasks"}</div>
  <div><b>{plan.critical_path_depth()}</b> critical-path depth</div>
  <div><b>{total_tokens}</b> est. output tokens</div>
  <div class="{"warn" if over_count else ""}"><b>{over_count}</b> over envelope</div>
</div>
{replan_section}
<h2>{dag_heading}</h2>
<div class="diagram"><pre class="mermaid">
{_mermaid(plan, cap)}
</pre></div>

<h2>{tasks_heading}</h2>
<table>
<thead><tr><th>ID</th><th>Title</th><th>Executor</th><th>Depends on</th><th>Target files</th><th>Est. tokens</th><th>Envelope</th></tr></thead>
<tbody>
{_task_rows(plan, cap)}
</tbody>
</table>

{proto_section}
<h2>Acceptance criteria</h2>
<pre>{criteria or "(none provided)"}</pre>
</body>
</html>
"""


def stop_review(
    html_path: str,
    config: dict,
    *,
    runner: Callable[..., object] = subprocess.run,
) -> None:
    """Tear down the plan-review annotator: end the session and stop the lavish server.

    Called when the review concludes / before dispatch, so the server is never left running
    (it otherwise persists as a detached daemon). Uses lavish's native `end <html>` (ends this
    artifact's session) + `stop` (shuts the background server). Idempotent and quiet — safe to
    call when nothing is running or when npx/lavish is absent.
    """
    review = config.get("plan_review", {})
    if review.get("tool", "lavish") != "lavish":
        return
    version = review.get("version", _DEFAULT_LAVISH_VERSION)
    base = ["npx", "--yes", f"lavish-axi@{version}"]
    try:
        runner([*base, "end", html_path], check=False, capture_output=True, text=True)
        runner([*base, "stop"], check=False, capture_output=True, text=True)
    except FileNotFoundError:
        pass  # npx/lavish not present -> nothing to stop


def open_review(
    html_path: str,
    config: dict,
    *,
    runner: Callable[..., object] = subprocess.run,
) -> None:
    """Open the rendered HTML in the configured annotator (lavish) for feedback.

    The version is PINNED from config (never floats) — an unpinned `npx` fetch is a
    supply-chain surface (design §10 review checklist). Local-only: we never invoke lavish's
    `share`/cloud publish, which would be data egress from the codebase.
    """
    review = config.get("plan_review", {})
    tool = review.get("tool", "lavish")
    if tool != "lavish":
        raise NotImplementedError(f"plan_review.tool {tool!r} not supported (use 'lavish')")
    version = review.get("version", _DEFAULT_LAVISH_VERSION)
    argv = ["npx", "--yes", f"lavish-axi@{version}", html_path]
    try:
        runner(argv, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "npx not found — the lavish annotator needs Node.js (see .tool-versions: nodejs 22)"
        ) from exc
