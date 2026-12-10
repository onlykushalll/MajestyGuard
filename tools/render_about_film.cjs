// Offline, deterministic export of the provided 24-second WebGL film.
// Args: source.html three.module.js python.exe chrome.exe
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const { execFileSync } = require("node:child_process");
const { chromium } = require("playwright");

async function main() {
  const [source, three, python, executablePath] = process.argv.slice(2);
  if (![source, three, python, executablePath].every(Boolean)) throw new Error("Missing export input");
  const origin = "https://majestic-film.invalid";
  let html = await fs.readFile(source, "utf8");
  if (!html.includes("const DURATION = 24;") || !html.includes("requestAnimationFrame(frame);"))
    throw new Error("Unexpected film source");
  html = html.replace("https://cdn.jsdelivr.net/npm/three@0.164.1/build/three.module.js", "/three.js");
  html = html.replace("</head>", `<style>
    .cc-window { left: 65%; width: 59%; }
    .cc-body { grid-template-columns: 116px 1fr; }
    .cc-main { padding: 24px; }
    #copy.compact { max-width: 28%; left: 5.5%; bottom: 17%; }
    #copy.compact #headline { font-size: 38px; letter-spacing: 0; }
    #captions { bottom: 4.3%; font-size: 19px; width: 92%; }
    #captions span { background: #000b; }
    #limitation { bottom: 12%; font-size: 12px; color: #adb9bf; }
    #featureStrip { bottom: 12.5%; }
  </style></head>`);
  html = html.replace(/requestAnimationFrame\(frame\);\s*<\/script>/, `
    $("#launch").classList.add("hidden");
    $("#hud").style.display = "none";
    document.querySelectorAll("*").forEach(el => {
      el.style.transition = "none";
      el.style.animationPlayState = "paused";
    });
    window.exportFrame = t => { updateWebGL(t); updateDOM(t); };
    </script>`);
  html = html.replaceAll("Unknown face · input captured", "Unknown face · privacy overlay");
  const frames = await fs.mkdtemp(path.join(os.tmpdir(), "mg-about-film-"));
  let browser;
  try {
    browser = await chromium.launch({executablePath, args: ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]});
    const context = await browser.newContext({viewport: {width: 960, height: 540}, deviceScaleFactor: 1});
    await context.route("**/*", route => {
      const url = route.request().url();
      if (url === origin + "/") return route.fulfill({contentType: "text/html", body: html});
      if (url === origin + "/three.js") return route.fulfill({contentType: "text/javascript", path: three});
      return route.abort();
    });
    const page = await context.newPage();
    await page.goto(origin + "/");
    await page.waitForFunction(() => typeof window.exportFrame === "function", null, {timeout: 15000});
    for (let i = 0; i < 480; i++) {
      await page.evaluate(t => window.exportFrame(t), i / 20);
      await page.screenshot({path: path.join(frames, String(i).padStart(3, "0") + ".png")});
    }
    await browser.close();
    browser = undefined;
    const target = path.resolve(__dirname, "../assets/about-film.webp");
    execFileSync(python, ["-c", [
      "import sys",
      "from pathlib import Path",
      "from PIL import Image",
      "frames = [Image.open(p).convert('RGB').resize((640,360), Image.Resampling.LANCZOS) for p in sorted(Path(sys.argv[1]).glob('*.png'))]",
      "assert len(frames) == 480",
      "target = Path(sys.argv[2])",
      "temp = target.with_suffix('.tmp.webp')",
      "try:",
      "    frames[0].save(temp, save_all=True, append_images=frames[1:], duration=50, loop=1, quality=76, method=3)",
      "    temp.replace(target)",
      "finally:",
      "    temp.unlink(missing_ok=True)",
    ].join("\n"), frames, target], {stdio: "inherit"});
  } finally {
    if (browser) await browser.close();
    await fs.rm(frames, {recursive: true, force: true});
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
