"""Build irsmith-demo.svg, an animated terminal view of the demo transcript.

Every line shown is copied from the transcript in demo/README.md, and each
step appears at its real elapsed time, sped up by SPEED. Usage:

    python3 -I demo/make_demo_svg.py demo/README.md demo/irsmith-demo.svg [--at SECONDS]

--at freezes the animation at one moment, for checking a still render.
"""

import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

md_path, out_path = sys.argv[1], sys.argv[2]
freeze = float(sys.argv[sys.argv.index("--at") + 1]) if "--at" in sys.argv else None

md = Path(md_path).read_text(encoding="utf-8")
transcript = re.search(r"```\n(input: .*?)\n```", md, re.DOTALL).group(1).split("\n")

# Layout.
W, FS, CW, LH = 860, 13, 7.8, 18
PAD = 16
TOP = 34
ROWS = 29
BODY_Y = TOP + 10
BODY_H = ROWS * LH + 14
FOOT_Y = BODY_Y + BODY_H
H = FOOT_Y + 34
COLS = int((W - 2 * PAD) // CW)
D = 24.0                     # loop length in seconds
SPEED = 4                    # real seconds per animation second

C_BG, C_BAR, C_EDGE = "#0d1117", "#161b22", "#30363d"
C_DIM, C_TXT, C_HEAD = "#6e7681", "#e6edf3", "#8b949e"
C_TOOL, C_SIG, C_OK, C_WARN = "#79c0ff", "#d2a8ff", "#3fb950", "#e3b341"

CMD = "uv run python demo/run_demo.py --build /path/to/llvm-project/build"
assert CMD in md


def find(prefix):
    """The one transcript line that starts with prefix."""
    hits = [ln for ln in transcript if ln.startswith(prefix)]
    assert len(hits) == 1, (prefix, hits)
    return hits[0]


def secs(line):
    return float(re.match(r"\[\w+\] ([\d.]+)s", line).group(1))


def fit(line):
    """Cut a line that is too wide at a word boundary and end it with '...'."""
    if len(line) <= COLS:
        return line
    return line[: COLS - 3].rsplit(" ", 1)[0] + "..."


def wrap(line, indent):
    """Split a line too wide for the terminal after the last sentence that fits."""
    if len(line) <= COLS:
        return [line]
    cut = line[:COLS].rindex(". ") + 1
    return [line[:cut], " " * indent + line[cut + 1:]]


def runs(line, rules):
    """Colour a line: rules are (regex, colour), the first match wins per span."""
    out, pos = [], 0
    spans = []
    for pat, col in rules:
        for m in re.finditer(pat, line):
            if all(m.end() <= a or m.start() >= b for a, b, _ in spans):
                spans.append((m.start(), m.end(), col))
    for a, b, col in sorted(spans):
        if a > pos:
            out.append((line[pos:a], C_TXT))
        out.append((line[a:b], col))
        pos = b
    if pos < len(line):
        out.append((line[pos:], C_TXT))
    return out


HL = [
    (r"^\[\w+\]", C_TOOL),
    (r"(?<=^\[)\w+(?=\])", C_TOOL),
    (r"(?<=\] )[\d.]+s", C_WARN),
    (r"^total [\d.]+s", C_WARN),
    (r"sig:[0-9a-f]+", C_SIG),
    (r"\d+ -> \d+ lines", C_OK),
    (r"succeeded|crashes, same signature", C_OK),
    (r"(?<=^  )#\d+ [\d.]+", C_SIG),
    (r"^  (message|signature|note|crash|matched):|^      matched:", C_DIM),
    (r"^(input|command):", C_DIM),
    (r"SIGABRT", C_WARN),
]

# The steps, with the transcript's elapsed times. The total also counts
# server start and stop, which the transcript does not time separately.
doctor = find("[doctor]")
run = find("[run]")
reduce_ = find("[reduce]")
diff = find("[diff_passes]")
dups = find("[find_duplicates]")
total = find("total ")
steps = [secs(x) for x in (doctor, run, reduce_, diff, dups)]
real_total = float(total.split()[1].rstrip("s"))
lead = round(real_total - sum(steps), 1)   # put before the first call
assert lead >= 0

i_dups = transcript.index(dups)
cands = [ln for ln in transcript[i_dups:] if re.match(r"  #\d+ ", ln)][:2]
matched = [transcript[transcript.index(c) + 1] for c in cands]

T_TYPE, CPS = 0.6, 40.0
t_typed = T_TYPE + len(CMD) / CPS
T0 = t_typed + 0.4


def at(real):
    return T0 + real / SPEED


ends = []
acc = lead
for s in steps:
    acc += s
    ends.append(round(acc, 1))
starts = [lead] + ends[:-1]

# Terminal lines: (appear, hide or None, [(text, colour)]).
term = []


def line(t, text):
    term.append((t, None, runs(text, HL) if text else []))


def block(t, lines):
    for k, ln in enumerate(lines):
        line(t + 0.04 * k, ln)


term.append((0.0, None, [("$ ", C_OK), (CMD, C_TXT)]))
block(at(lead), [find("input: "), find("command: "), ""])
block(at(ends[0]), [doctor, find("  llvm: "), ""])
block(at(ends[1]), [run] + transcript[transcript.index(run) + 1: transcript.index(run) + 4] + [""])
pending = [(len(term), at(starts[2]), at(ends[2]), "[reduce]")]
i = transcript.index(reduce_)
block(at(ends[2]), [reduce_, transcript[i + 1], transcript[i + 2], ""])
i = transcript.index(diff)
note = next(ln for ln in transcript[i:] if ln.startswith("  note: opt crashed"))
block(at(ends[3]), [diff, transcript[i + 1]] + wrap(note, 8) + [""])
pending.append((len(term), at(starts[4]), at(ends[4]), "[find_duplicates]"))
block(at(ends[4]), [dups, fit(cands[0]), matched[0], fit(cands[1]), matched[1], ""])
line(at(real_total) + 0.1, total)
T_PROMPT = at(real_total) + 0.5
term.append((T_PROMPT, None, [("$ ", C_OK)]))
assert len(term) == ROWS, len(term)

# Every shown line is a transcript line, or a cut of one.
for _, _, parts in term[1:-1]:
    text = "".join(p[0] for p in parts).removesuffix("...")
    n = sum(len(p[0]) for p in parts)
    assert n <= COLS, (n, text)
    assert not text.strip() or text.strip() in "\n".join(transcript), text


def pct(x):
    return f"{x / D * 100:.3f}".rstrip("0").rstrip(".") + "%"


def eps(x):
    return pct(x + 0.01)


classes = {}


def vis(start, end=None):
    """Class for an element shown from start, and hidden again at end if given."""
    key = (round(start, 3), None if end is None else round(end, 3))
    if key not in classes:
        classes[key] = f"a{len(classes)}"
    return classes[key]


base = BODY_Y + 7


def ytop(r):
    return base + r * LH


def text_runs(row, parts, col0=0):
    # One <text> per coloured run, each with a fixed textLength, so columns
    # line up whatever monospace font the viewer has.
    col, out = col0, []
    for tx, c in parts:
        core = tx.strip(" ")
        if core:
            lead_sp = len(tx) - len(tx.lstrip(" "))
            out.append(
                f'<text x="{PAD + (col + lead_sp) * CW:.1f}" y="{ytop(row) + 14}" '
                f'textLength="{len(core) * CW:.1f}" fill="{c}">{escape(core)}</text>'
            )
        col += len(tx)
    return "".join(out)


body = []
for r, (t, hide, parts) in enumerate(term):
    if not parts:
        continue
    svg_runs = text_runs(r, parts)
    if t == 0.0:
        body.append(svg_runs)
    else:
        body.append(f'<g class="{vis(t, hide)}">{svg_runs}</g>')

# While a long call runs, its row shows the tool name and dots that grow.
for r, start, end, label in pending:
    dots = "".join(
        f'<text class="d{k}" x="{PAD + (len(label) + 1 + k) * CW:.1f}" y="{ytop(r) + 14}" fill="{C_DIM}">.</text>'
        for k in range(3)
    )
    body.append(f'<g class="{vis(start, end)}">{text_runs(r, [(label, C_TOOL)])}{dots}</g>')

# Typing the command: a cover with the cursor on its left edge slides right.
n = len(CMD)
x0, w = PAD + 2 * CW, n * CW
typing = (
    f"@keyframes ty{{0%,{pct(T_TYPE)}{{transform:translateX(0);animation-timing-function:steps({n},end)}}"
    f"{pct(t_typed)},100%{{transform:translateX({w:.1f}px)}}}}.ty{{animation:ty {D}s linear infinite}}"
)
body.append(
    f'<g class="ty"><rect x="{x0:.1f}" y="{ytop(0) + 1}" width="{w + CW:.1f}" height="{LH}" fill="{C_BG}"/>'
    f'<rect class="{vis(0, t_typed + 0.3)}" x="{x0:.1f}" y="{ytop(0) + 2}" width="{CW - 0.8:.1f}" '
    f'height="{LH - 3}" fill="{C_TXT}"/></g>'
)
body.append(
    f'<g class="{vis(T_PROMPT)}"><rect class="blink" x="{x0:.1f}" y="{ytop(ROWS - 1) + 2}" '
    f'width="{CW - 0.8:.1f}" height="{LH - 3}" fill="{C_TXT}"/></g>'
)

# Footer: a bar for real time, one segment per call, filled as the run goes.
BX0, BX1 = W - PAD - 250, W - PAD - 44
BY = FOOT_Y + 13


def bx(real):
    return BX0 + real / real_total * (BX1 - BX0)


seg_cols = [C_DIM, C_DIM, C_TOOL, C_DIM, C_SIG]
segs = "".join(
    f'<rect x="{bx(a):.1f}" y="{BY}" width="{max(bx(b) - bx(a), 1):.1f}" height="8" fill="{c}"/>'
    for a, b, c in zip(starts, ends, seg_cols)
)
bar_kf = (
    f"@keyframes bar{{0%,{pct(T0)}{{transform:translateX(0)}}"
    f"{pct(at(real_total))},100%{{transform:translateX({BX1 - BX0 + 1:.1f}px)}}}}"
    f".bar{{animation:bar {D}s linear infinite}}"
)

css = []
for (s, e), name in classes.items():
    if e is None:
        kf = f"0%,{pct(s)}{{opacity:0}}{eps(s)},100%{{opacity:1}}"
    else:
        kf = f"0%,{pct(s)}{{opacity:0}}{eps(s)},{pct(e)}{{opacity:1}}{eps(e)},100%{{opacity:0}}"
    css.append(f"@keyframes {name}{{{kf}}}.{name}{{animation:{name} {D}s linear infinite}}")
dots_css = "".join(
    f"@keyframes d{k}{{0%,{k * 25}%{{opacity:0}}{k * 25 + 1}%,100%{{opacity:1}}}}"
    f".d{k}{{animation:d{k} .8s step-end infinite}}"
    for k in range(3)
)

style = (
    "text{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace;"
    f"font-size:{FS}px;white-space:pre}}"
    ".ui{font-size:12px}"
    f"@keyframes fo{{0%,{pct(D - 0.6)}{{opacity:1}}100%{{opacity:0}}}}.fo{{animation:fo {D}s linear infinite}}"
    "@keyframes bl{0%,49%{opacity:1}50%,100%{opacity:0}}.blink{animation:bl 1s step-end infinite}"
    + typing + bar_kf + dots_css + "".join(css)
)
# Viewers who ask for reduced motion get the final frame.
style += f"@media (prefers-reduced-motion:reduce){{*{{animation-delay:-{D - 1}s!important;animation-play-state:paused!important}}}}"
if freeze is not None:
    style += f"*{{animation-delay:-{freeze}s!important;animation-play-state:paused!important}}"

after = transcript.index(reduce_)
lines_in = re.search(r"\((\d+) lines\)", find("input: ")).group(1)
lines_out = re.search(r"-> (\d+) lines", transcript[after + 1]).group(1)
title = "irsmith over MCP: an InstCombine crash from llvm/llvm-project#248279"
caption = f"Real run from demo/README.md, played {SPEED}x faster"
label = (
    f"Animated rendering of the session transcript of irsmith debugging llvm/llvm-project#248279 over MCP: run "
    f"finds an InstCombine assertion, reduce shrinks the input from {lines_in} to {lines_out} lines in {steps[2]} s, diff_passes "
    f"shows the passes before the crash and find_duplicates ranks matching GitHub issues"
)

svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" xml:space="preserve" role="img" aria-label="{escape(label)}">
<title>irsmith debugging llvm/llvm-project#248279 (real run, sped up)</title>
<style>{style}</style>
<defs><clipPath id="p"><rect width="{W}" height="{H}" rx="10"/></clipPath></defs>
<g clip-path="url(#p)">
<rect width="{W}" height="{H}" fill="{C_BG}"/>
<rect width="{W}" height="{TOP}" fill="{C_BAR}"/>
<rect y="{FOOT_Y}" width="{W}" height="{H - FOOT_Y}" fill="{C_BAR}"/>
<path d="M0 {TOP}.5H{W}M0 {FOOT_Y}.5H{W}" stroke="{C_EDGE}"/>
<circle cx="20" cy="17" r="6" fill="#ff5f57"/><circle cx="40" cy="17" r="6" fill="#febc2e"/><circle cx="60" cy="17" r="6" fill="#28c840"/>
<text class="ui" x="{W / 2}" y="21" text-anchor="middle" fill="{C_HEAD}">{escape(title)}</text>
<g class="fo">
{chr(10).join(body)}
</g>
<text class="ui" x="{PAD}" y="{FOOT_Y + 21}" fill="{C_DIM}">{escape(caption)}</text>
<text class="ui" x="{BX0 - 8}" y="{FOOT_Y + 21}" text-anchor="end" fill="{C_DIM}">real time</text>
{segs}
<rect class="bar" x="{BX0 - 1}" y="{FOOT_Y + 2}" width="{BX1 - BX0 + 2}" height="30" fill="{C_BAR}"/>
<text class="ui {vis(at(real_total) + 0.1)}" x="{BX1 + 6}" y="{FOOT_Y + 21}" fill="{C_WARN}">{real_total}s</text>
</g>
<rect x=".5" y=".5" width="{W - 1}" height="{H - 1}" rx="10" fill="none" stroke="{C_EDGE}"/>
</svg>
"""
Path(out_path).write_text(svg, encoding="utf-8")
print(f"{out_path}: {len(svg.encode())} bytes, {len(term)} rows, loop {D}s, run ends at {at(real_total):.2f}s")
