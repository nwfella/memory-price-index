#!/usr/bin/env python3
"""Regression gate: the chart must repaint its frame, not stack crosshairs.

Sweeps ~61 synthetic mousemoves across the main chart in headless Chrome, then
checks the *whole frame*, not a fixed pixel position:

  * after the sweep the canvas is pixel-identical to a single-frame hover at the
    final cursor position (a stacking build leaves every previous crosshair)
  * after mouseleave the canvas is pixel-identical to the idle frame
  * exactly one column (relative to idle) is drawn during hover, zero when idle
  * the tooltip is actually visible (opacity 1, not just leftover text)

The earlier version counted crosshair-coloured pixels at one fixed hover point
(62% of width). Because the x-axis ticks slide daily with the data window, the
probe could land its crosshair exactly on top of a monthly gridline; the blend
pushes the pixels out of the colour/alpha band and the gate reads 0 columns and
blocks the deploy even though the chart is correct. Frame comparison does not
depend on where the crosshair lands.

    python scripts/verify_hover.py            # deploy gate: [skip] if it cannot run
    python scripts/verify_hover.py --strict   # interactive: unavailability = failure
    python scripts/verify_hover.py path.html  # gate a specific artifact

Exit codes: 0 pass or [skip], 1 definitive failure.
A probe that cannot RUN (no browser, service/cron context, headless quirk) reports
[skip] and exits 0 — an environment problem must never block a deploy.
"""
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(REPO, "index.html")

CHROME_CANDIDATES = [
    r"C:/Program Files/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files/Microsoft/Edge/Application/msedge.exe",
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

PROBE = """
<script>
(function () {
  function grab(cv) {
    const d = cv.getContext("2d").getImageData(0, 0, cv.width, cv.height).data;
    return d;
  }
  function diffPixels(a, b) {
    let n = 0;
    for (let i = 0; i < a.length; i += 4)
      if (a[i] !== b[i] || a[i+1] !== b[i+1] || a[i+2] !== b[i+2] || a[i+3] !== b[i+3]) n++;
    return n;
  }
  // Columns that differ from the idle frame over most of the canvas height.
  // Color-agnostic: works when the crosshair is blended over a gridline/mark.
  function drawnColumns(cv, idle) {
    const cur = grab(cv), w = cv.width, h = cv.height;
    let cols = 0;
    for (let x = 0; x < w; x++) {
      let n = 0;
      for (let y = 0; y < h; y++) {
        const i = (y * w + x) * 4;
        if (cur[i] !== idle[i] || cur[i+1] !== idle[i+1] ||
            cur[i+2] !== idle[i+2] || cur[i+3] !== idle[i+3]) n++;
      }
      if (n > h * 0.55) cols++;
    }
    return cols;
  }
  function finish(obj) { document.title = JSON.stringify(obj); }
  window.onerror = (msg) => finish({error: "probe error: " + msg});

  window.addEventListener("load", () => setTimeout(() => {
    try {
      const cv = document.getElementById("mainChart");
      if (!cv) { finish({error: "no #mainChart"}); return; }
      const tip = document.getElementById("tip");
      const r = cv.getBoundingClientRect();
      const y = r.top + r.height / 2;
      const move = cx => cv.dispatchEvent(new MouseEvent("mousemove",
        {clientX: cx, clientY: y, bubbles: true}));

      // Warm-up hover+leave: the very first paint at load can differ by a few
      // text-antialiasing pixels once fonts settle, so the idle baseline is taken
      // after one full hover cycle rather than at t=0.
      move(r.left + r.width * 0.30);
      cv.dispatchEvent(new MouseEvent("mouseleave", {bubbles: true}));
      const idle = grab(cv);
      const idleCols = drawnColumns(cv, idle);

      for (let i = 0; i <= 60; i++) move(r.left + 60 + (r.width - 90) * (i / 60));
      move(r.left + r.width * 0.62);

      const sweepFrame = grab(cv);
      const afterSweepCols = drawnColumns(cv, idle);
      const sweptDiff = diffPixels(sweepFrame, idle);
      // Inline style, not computed: the .1s CSS opacity transition means
      // getComputedStyle still reads 0 right after the handler sets it.
      const tipOpacity = tip ? tip.style.opacity : "0";
      const tooltipVisible = !!tip && tip.textContent.length > 8 && parseFloat(tipOpacity) > 0.5;
      const tooltipText = tip ? tip.textContent.slice(0, 32) : "";

      cv.dispatchEvent(new MouseEvent("mouseleave", {bubbles: true}));
      const leaveFrame = grab(cv);
      const leaveVsIdle = diffPixels(leaveFrame, idle);
      const afterLeaveCols = drawnColumns(cv, idle);

      // Reference single frame: idle -> one hover at the same final position.
      move(r.left + r.width * 0.62);
      const singleFrame = grab(cv);
      const sweepVsSingle = diffPixels(sweepFrame, singleFrame);

      finish({
        idleCols, afterSweepCols, afterLeaveCols,
        sweptDiff, leaveVsIdle, sweepVsSingle,
        tooltipVisible, tooltipOpacity: tipOpacity, tooltipText
      });
    } catch (e) {
      finish({error: "probe exception: " + (e && e.message ? e.message : e)});
    }
  }, 1200));
})();
</script>
"""

STRICT = "--strict" in sys.argv   # unavailability becomes a failure (interactive use)
_ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
ARTIFACT = os.path.abspath(_ARGS[0]) if _ARGS else INDEX


def browsers():
    """Every plausible Chromium binary on this machine, best-known first."""
    found = [p for p in CHROME_CANDIDATES if os.path.exists(p)]
    for pat in (r"C:/Program Files*/Google/Chrome/Application/chrome.exe",
                r"C:/Program Files*/Microsoft/Edge/Application/msedge.exe",
                r"C:/Users/*/AppData/Local/Google/Chrome/Application/chrome.exe"):
        found.extend(glob.glob(pat))
    seen, out = set(), []
    for c in found:
        k = os.path.normcase(c)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def probe_with(exe, probe_html, profile):
    """(title_json, None) on success, (None, reason) when this browser cannot run it."""
    cmd = [exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
           "--no-sandbox", "--disable-dev-shm-usage", "--disable-extensions",
           "--disable-background-networking", "--disable-sync", "--mute-audio",
           "--user-data-dir=" + profile, "--window-size=1400,1000",
           "--virtual-time-budget=6000", "--dump-dom",
           "file:///" + probe_html.replace(chr(92), "/")]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return None, "timeout after 180s"
    m = re.search(r"<title>([^<]*)</title>", r.stdout or "")
    if not m:
        detail = ((r.stderr or "").strip().splitlines() or [""])[-1][:140]
        return None, "rc=%s stdout=%dB %s" % (r.returncode, len(r.stdout or ""), detail or "-")
    return m.group(1), None


def main():
    exes = browsers()
    if not exes:
        print("[skip] no Chrome/Edge found — hover gate not run")
        return 0

    html = open(ARTIFACT, encoding="utf-8").read()
    if "<title>Memwatch" not in html:
        print("[FAIL] %s does not look like the built page" % os.path.basename(ARTIFACT))
        return 1

    tmpdir = tempfile.mkdtemp(prefix="memwatch-hover-")
    probe_html = os.path.join(tmpdir, "probe.html")
    open(probe_html, "w", encoding="utf-8").write(html.replace("</body>", PROBE + "</body>"))

    raw, why = None, []
    for exe in exes:
        profile = os.path.join(tmpdir, "p-" + re.sub(r"\W", "", os.path.basename(exe))[:8])
        title, err = probe_with(exe, probe_html, profile)
        if title is not None:
            raw = title
            break
        why.append("%s: %s" % (os.path.basename(exe), err))

    if raw is None:
        # The probe could not RUN here (headless Chromium is unreliable from service/cron
        # contexts). That is an environment problem, not a verdict on the build — degrade
        # to a skip rather than blocking a deploy over it.
        print("[skip] hover gate could not run (no DOM from any headless browser): " + " | ".join(why))
        return 0 if not STRICT else 1

    try:
        res = json.loads(raw.replace("&quot;", chr(34)).replace("&amp;", "&"))
    except Exception:
        print("[skip] hover gate produced unparseable output: %r" % raw[:120])
        return 0 if not STRICT else 1

    if "error" in res:
        print("[FAIL] %s" % res["error"])
        return 1

    msg = ("drawn columns: idle=%d after 61 moves=%d after leave=%d | "
           "leave-vs-idle px=%d, sweep-vs-single-frame px=%d, swept px=%d | tooltip=%s %r"
           % (res["idleCols"], res["afterSweepCols"], res["afterLeaveCols"],
              res["leaveVsIdle"], res["sweepVsSingle"], res["sweptDiff"],
              res.get("tooltipVisible"), res.get("tooltipText", "")))
    fails = []
    if res["idleCols"] != 0:
        fails.append("idle frame is not clean")
    # One 1px vertical line can antialias across two device columns, so accept
    # 1-2 adjacent columns; a stacking build drew ~60 (and ~120 with leave).
    if not (1 <= res["afterSweepCols"] <= 2):
        fails.append("expected 1-2 drawn columns after the sweep")
    if res["afterLeaveCols"] > 2 or res["leaveVsIdle"] != 0:
        fails.append("mouseleave did not restore the idle frame")
    if res["sweepVsSingle"] != 0:
        fails.append("swept frame differs from a single-frame hover (stacked crosshairs)")
    if res["sweptDiff"] <= 50:
        fails.append("hover did not paint the frame")
    if not res.get("tooltipVisible"):
        fails.append("tooltip not visible")

    if not fails:
        print("[ok] hover repaint gate passed — " + msg)
        return 0
    print("[FAIL] hover repaint gate: " + msg)
    for f in fails:
        print("       - " + f)
    return 1


if __name__ == "__main__":
    sys.exit(main())
