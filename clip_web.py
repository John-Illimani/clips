import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

app = FastAPI(title="Illimani Clips Studio")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

OUT_DIR = Path(tempfile.gettempdir()) / "illimani_clips_web"
OUT_DIR.mkdir(parents=True, exist_ok=True)
PUBLIC_BACKEND_URL = os.getenv("PUBLIC_BACKEND_URL", "").rstrip("/")


def find_font_file() -> str | None:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "Montserrat-Bold.ttf",
        here / "Poppins-Bold.ttf",
        here / "fuente.ttf",
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def escape_drawtext(text: str) -> str:
    clean = re.sub(r"[\r\n]+", " ", text).strip()
    return (
        clean.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def escape_ffmpeg_path(path_str: str) -> str:
    p = path_str.replace("\\", "/").replace(":", "\\:")
    return p.replace("'", "\\'")


def has_audio_stream(media_path: Path) -> bool:
    if not shutil.which("ffprobe"):
        return True
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index",
                "-of",
                "csv=p=0",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return bool(proc.stdout.strip())
    except Exception:
        return True


def probe_media_size(media_path: Path) -> tuple[int, int]:
    if not shutil.which("ffprobe"):
        return (16, 9)
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0:s=x",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        parts = proc.stdout.strip().split("x")
        if len(parts) == 2:
            w, h = int(parts[0]), int(parts[1])
            if w > 0 and h > 0:
                return (w, h)
    except Exception:
        pass
    return (16, 9)


def probe_duration_seconds(media_path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        val = float(proc.stdout.strip())
        return val if val > 0 else None
    except Exception:
        return None


def compute_fg_rect(src_w: int, src_h: int, dst_w: int, dst_h: int) -> tuple[int, int, int, int]:
    scale = min(dst_w / src_w, dst_h / src_h)
    fg_w = max(2, int(round(src_w * scale)))
    fg_h = max(2, int(round(src_h * scale)))
    fg_x = int(round((dst_w - fg_w) / 2))
    fg_y = int(round((dst_h - fg_h) / 2))
    return (fg_x, fg_y, fg_w, fg_h)


def parse_starts(start: float, duration: float, count: int, starts_csv: str, total_dur: float | None) -> list[float]:
    parsed: list[float] = []
    if starts_csv.strip():
        for raw in starts_csv.split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                parsed.append(max(0.0, float(raw)))
            except ValueError:
                continue
    if not parsed:
        base = max(0.0, float(start))
        parsed = [base + i * duration for i in range(count)]
    parsed = parsed[:count]
    if total_dur is not None and total_dur > 1.0:
        filtered = [s for s in parsed if s < total_dur - 0.5]
        if filtered:
            parsed = filtered
    return parsed


def render_single_clip(
    in_path: Path,
    logo_path: Path | None,
    out_path: Path,
    start: float,
    duration: float,
    aspect: str,
    bg_mode: str,
    logo_pos: str,
    logo_w: int,
    title: str,
    src_size: tuple[int, int],
    has_audio: bool,
    font_path: str | None,
) -> None:
    w, h = (1920, 1080) if aspect == "16:9" else (1080, 1920)
    src_w, src_h = src_size
    fg_x, fg_y, fg_w, fg_h = compute_fg_rect(src_w, src_h, w, h)
    font_opt = f":fontfile='{escape_ffmpeg_path(font_path)}'" if font_path else ""

    cmd = ["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{duration:.2f}", "-i", str(in_path)]
    has_logo = bool(logo_path and logo_path.exists() and logo_path.stat().st_size > 0)
    if has_logo:
        cmd += ["-i", str(logo_path)]

    if bg_mode == "black":
        base_chain = (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[vcur]"
        )
    else:
        base_chain = (
            f"[0:v]split=2[vbg][vfg];"
            f"[vbg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=20:5,eq=brightness=-0.15[bg];"
            f"[vfg]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vcur]"
        )

    filters = [base_chain]
    cur = "vcur"

    if title.strip():
        nxt = "vtitle"
        t_esc = escape_drawtext(title)
        title_y = max(220, fg_y - 175) if h > w else 85
        title_fs = 58 if h > w else 54
        filters.append(
            f"[{cur}]drawtext=text='{t_esc}'{font_opt}:x=(w-text_w)/2:y={title_y}:"
            f"fontsize={title_fs}:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=16[{nxt}]"
        )
        cur = nxt

    if has_logo:
        nxt = "vlogo"
        logo_src_w, logo_src_h = probe_media_size(logo_path)
        logo_scale = min(1.0, logo_w / logo_src_w)
        lg_w = max(2, int(round(logo_src_w * logo_scale)))
        lg_h = max(2, int(round(logo_src_h * logo_scale)))

        gap = 14
        pad = 16
        top_y = max(pad, fg_y - lg_h - gap)
        bot_y = min(h - lg_h - pad, fg_y + fg_h + gap)
        left_x = max(pad, fg_x)
        right_x = min(w - lg_w - pad, fg_x + fg_w - lg_w)
        center_x = max(pad, int(round((w - lg_w) / 2)))

        coords = {
            "top_left": f"{left_x}:{top_y}",
            "top_center": f"{center_x}:{top_y}",
            "top_right": f"{right_x}:{top_y}",
            "bottom_left": f"{left_x}:{bot_y}",
            "bottom_center": f"{center_x}:{bot_y}",
            "bottom_right": f"{right_x}:{bot_y}",
        }.get(logo_pos, f"{right_x}:{top_y}")

        filters.append(f"[1:v]scale={lg_w}:{lg_h}[lg]")
        filters.append(f"[{cur}][lg]overlay={coords}[{nxt}]")
        cur = nxt

    cmd += ["-filter_complex", ";".join(filters), "-map", f"[{cur}]"]

    if has_audio:
        cmd += ["-map", "0:a?", "-c:a", "aac", "-b:a", "160k"]
    else:
        cmd += ["-an"]

    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out_path),
    ]

    env = os.environ.copy()
    env.setdefault("FONTCONFIG_FILE", "")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if proc.returncode != 0 or not out_path.exists():
        raise HTTPException(status_code=500, detail=(proc.stderr or "Error con FFmpeg")[-800:])


def build_html(backend_url: str) -> str:
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="backend-url" content="{backend_url}" />
  <title>Illimani Clips Studio · 1 a 3 clips (30–40s)</title>
  <style>
    :root {{
      --bg: #060811;
      --panel: rgba(15, 23, 42, 0.78);
      --panel-2: rgba(11, 16, 32, 0.9);
      --border: rgba(148, 163, 184, 0.2);
      --border-glow: rgba(34, 211, 238, 0.55);
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent-a: #22d3ee;
      --accent-b: #8b5cf6;
      --accent-c: #ec4899;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      color: var(--text);
      background:
        radial-gradient(circle at 10% 8%, rgba(34, 211, 238, 0.16), transparent 38%),
        radial-gradient(circle at 90% 18%, rgba(139, 92, 246, 0.2), transparent 42%),
        radial-gradient(circle at 50% 100%, rgba(236, 72, 153, 0.12), transparent 45%),
        var(--bg);
      padding: 24px;
    }}
    .shell {{ max-width: 1240px; margin: 0 auto; }}
    .topbar {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
      margin-bottom: 20px;
    }}
    .brand h1 {{ margin: 0; font-size: 1.5rem; letter-spacing: -0.02em; }}
    .brand p {{ margin: 4px 0 0; color: var(--muted); font-size: 0.9rem; }}
    .pill {{
      padding: 7px 14px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 700;
      background: linear-gradient(90deg, rgba(34, 211, 238, 0.14), rgba(139, 92, 246, 0.2));
      border: 1px solid rgba(148, 163, 184, 0.3);
      color: #e2e8f0;
    }}
    .workspace {{
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 20px;
      align-items: start;
      transition: grid-template-columns 0.35s ease;
    }}
    .workspace.has-result {{
      grid-template-columns: minmax(0, 1.12fr) minmax(350px, 0.88fr);
    }}
    .card {{
      background: var(--panel);
      backdrop-filter: blur(14px);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 22px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
    }}
    .section-title {{
      font-size: 0.82rem;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--accent-a);
      font-weight: 700;
      margin: 18px 0 10px;
    }}
    .section-title:first-child {{ margin-top: 0; }}
    .drop-grid {{ display: grid; grid-template-columns: 1.25fr 1fr; gap: 12px; }}
    .dropzone {{
      border: 1.5px dashed rgba(148, 163, 184, 0.32);
      border-radius: 15px;
      padding: 16px;
      background: var(--panel-2);
      text-align: center;
      cursor: pointer;
      transition: border-color 0.2s ease, transform 0.2s ease, background 0.2s ease;
      min-height: 112px;
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 6px;
    }}
    .dropzone:hover, .dropzone.dragover {{
      border-color: var(--border-glow);
      background: rgba(34, 211, 238, 0.08);
      transform: translateY(-1px);
    }}
    .dropzone input[type="file"] {{ display: none; }}
    .dz-title {{ font-weight: 700; font-size: 0.94rem; }}
    .dz-sub {{ color: var(--muted); font-size: 0.78rem; }}
    .dz-file {{ color: #34d399; font-size: 0.8rem; font-weight: 600; word-break: break-all; }}
    .row {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 12px; }}
    .row-3 {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 12px; }}
    label {{ display: block; font-size: 0.82rem; color: var(--muted); margin-bottom: 5px; }}
    input[type="text"], input[type="number"], select {{
      width: 100%;
      padding: 10px 12px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--panel-2);
      color: var(--text);
      font-size: 0.92rem;
      outline: none;
    }}
    input:focus, select:focus {{ border-color: var(--accent-a); }}
    .range-wrap {{
      display: flex;
      align-items: center;
      gap: 10px;
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 8px 12px;
    }}
    .range-wrap input[type="range"] {{ flex: 1; accent-color: var(--accent-a); }}
    .range-val {{ font-size: 0.84rem; font-weight: 700; min-width: 62px; text-align: right; }}
    .btn-submit {{
      margin-top: 18px;
      width: 100%;
      padding: 13px 16px;
      border: none;
      border-radius: 14px;
      color: #fff;
      font-weight: 800;
      font-size: 0.98rem;
      cursor: pointer;
      background: linear-gradient(90deg, var(--accent-a), var(--accent-b), var(--accent-c));
      box-shadow: 0 10px 28px rgba(139, 92, 246, 0.35);
    }}
    .btn-submit:disabled {{ opacity: 0.6; cursor: not-allowed; }}
    .status {{ margin-top: 12px; font-size: 0.88rem; color: var(--accent-a); white-space: pre-wrap; }}
    .status.error {{ color: #fb7185; }}
    .result-panel {{
      display: none;
      opacity: 0;
      transform: translateX(28px);
      transition: opacity 0.32s ease, transform 0.32s ease;
      position: sticky;
      top: 24px;
    }}
    .result-panel.visible {{ display: block; opacity: 1; transform: translateX(0); }}
    .result-header {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }}
    .result-header h3 {{ margin: 0; font-size: 1.08rem; }}
    .btn-close {{
      background: rgba(148, 163, 184, 0.14);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 6px 10px;
      font-size: 0.8rem;
      cursor: pointer;
    }}
    .clip-tabs {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }}
    .tab-btn {{
      padding: 6px 12px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--panel-2);
      color: var(--text);
      font-size: 0.8rem;
      font-weight: 700;
      cursor: pointer;
    }}
    .tab-btn.active {{ border-color: var(--accent-a); background: rgba(34, 211, 238, 0.18); }}
    video {{ width: 100%; max-height: 64vh; border-radius: 14px; background: #000; border: 1px solid var(--border); }}
    .actions {{ display: flex; gap: 10px; margin-top: 12px; flex-wrap: wrap; }}
    .btn-dl {{
      flex: 1;
      min-width: 140px;
      text-align: center;
      text-decoration: none;
      padding: 11px 14px;
      border-radius: 12px;
      font-weight: 700;
      color: #041016;
      background: linear-gradient(90deg, #34d399, #22d3ee);
    }}
    .btn-dl.zip {{
      background: linear-gradient(90deg, #a78bfa, #f472b6);
      color: #fff;
      display: none;
    }}
    @media (max-width: 960px) {{
      .workspace.has-result {{ grid-template-columns: minmax(0, 1fr); }}
      .result-panel {{ position: static; transform: translateY(16px); }}
      .result-panel.visible {{ transform: translateY(0); }}
    }}
    @media (max-width: 640px) {{ .drop-grid, .row, .row-3 {{ grid-template-columns: 1fr; }} }}
  </style>
</head>
<body>
  <div class="shell">
    <div class="topbar">
      <div class="brand">
        <h1>Illimani Clips Studio</h1>
        <p>Videos menores a 2 min </p>
      </div>
     
    </div>

    <div id="workspace" class="workspace">
      <form id="f" class="card">
        <div class="section-title">1. Archivos (arrastra o haz clic)</div>
        <div class="drop-grid">
          <div class="dropzone" data-input="videoInput">
            <input id="videoInput" type="file" name="video" accept="video/*" required />
            <div class="dz-title">Video base</div>
            <div class="dz-sub">Arrastra MP4, MKV o MOV</div>
            <div class="dz-file" data-for="videoInput"></div>
          </div>
          <div class="dropzone" data-input="logoInput">
            <input id="logoInput" type="file" name="logo" accept="image/png,image/webp,image/jpeg" />
            <div class="dz-title">Logo / Marca</div>
            <div class="dz-sub">Arrastra PNG, WEBP o JPG</div>
            <div class="dz-file" data-for="logoInput"></div>
          </div>
        </div>

        <div class="row-3">
          <div>
            <label>Cantidad de clips</label>
            <select name="clip_count">
              <option value="1">1 clip</option>
              <option value="2" selected>2 clips</option>
              <option value="3">3 clips</option>
            </select>
          </div>
          <div>
            <label>Formato</label>
            <select name="aspect">
              <option value="9:16">9:16 Vertical</option>
              <option value="16:9">16:9 Horizontal</option>
            </select>
          </div>
          <div>
            <label>Fondo</label>
            <select name="bg_mode">
              <option value="blur">Difuminado</option>
              <option value="black">Negro puro</option>
            </select>
          </div>
        </div>

        <div class="section-title">2. Tiempos y logo</div>
        <div class="row-3">
          <div>
            <label>Inicio base (seg)</label>
            <input type="number" name="start" value="0" min="0" step="0.5" />
          </div>
          <div>
            <label>Duración clip (30–40s)</label>
            <input type="number" name="duration" value="35" min="10" max="40" step="1" />
          </div>
          <div>
            <label>Inicios manuales (opcional)</label>
            <input type="text" name="starts_csv" placeholder="Ej. 0, 35, 70" />
          </div>
        </div>

        <div class="row-3">
          <div>
            <label>Posición del logo</label>
            <select name="logo_pos">
              <option value="top_left">Arriba izquierda</option>
              <option value="top_center">Arriba centro</option>
              <option value="top_right" selected>Arriba derecha</option>
              <option value="bottom_left">Abajo izquierda</option>
              <option value="bottom_center">Abajo centro</option>
              <option value="bottom_right">Abajo derecha</option>
            </select>
          </div>
          <div>
            <label>Tamaño del logo</label>
            <div class="range-wrap">
              <input id="logoSize" type="range" name="logo_size" min="180" max="640" step="10" value="420" />
              <span id="logoSizeVal" class="range-val">420 px</span>
            </div>
          </div>
          <div>
            <label>Título superior (opcional)</label>
            <input type="text" name="title" placeholder="Ej. Garou vs Saitama" />
          </div>
        </div>

        <button id="btn" class="btn-submit" type="submit">Generar clips y mostrar a la derecha</button>
        <div id="status" class="status">Listo para procesar.</div>
      </form>

      <aside id="resultPanel" class="card result-panel" aria-live="polite">
        <div class="result-header">
          <h3>Clips generados</h3>
          <button id="closeResult" class="btn-close" type="button">Ocultar</button>
        </div>
        <div id="clipTabs" class="clip-tabs"></div>
        <video id="out" controls playsinline></video>
        <div class="actions">
          <a id="dl" class="btn-dl" download="illimani_clip_1.mp4">Descargar clip actual</a>
          <a id="dlZip" class="btn-dl zip" download="illimani_clips.zip">Descargar ZIP</a>
        </div>
      </aside>
    </div>
  </div>

  <script>
    const metaBackend = document.querySelector('meta[name="backend-url"]')?.content?.trim() || "";
    const apiBase = metaBackend || window.location.origin;
    const workspace = document.getElementById("workspace");
    const resultPanel = document.getElementById("resultPanel");
    const closeResult = document.getElementById("closeResult");
    const form = document.getElementById("f");
    const btn = document.getElementById("btn");
    const statusEl = document.getElementById("status");
    const clipTabs = document.getElementById("clipTabs");
    const videoEl = document.getElementById("out");
    const dlEl = document.getElementById("dl");
    const dlZipEl = document.getElementById("dlZip");
    const logoSize = document.getElementById("logoSize");
    const logoSizeVal = document.getElementById("logoSizeVal");
    let objectUrls = [];

    logoSize.addEventListener("input", () => {{
      logoSizeVal.textContent = `${{logoSize.value}} px`;
    }});

    function setFileLabel(input) {{
      const label = document.querySelector(`[data-for="${{input.id}}"]`);
      if (!label) return;
      label.textContent = input.files && input.files[0] ? input.files[0].name : "";
    }}

    document.querySelectorAll(".dropzone").forEach((zone) => {{
      const input = document.getElementById(zone.dataset.input);
      zone.addEventListener("click", () => input.click());
      input.addEventListener("change", () => setFileLabel(input));
      ["dragenter", "dragover"].forEach((ev) => {{
        zone.addEventListener(ev, (e) => {{ e.preventDefault(); zone.classList.add("dragover"); }});
      }});
      ["dragleave", "drop"].forEach((ev) => {{
        zone.addEventListener(ev, (e) => {{ e.preventDefault(); zone.classList.remove("dragover"); }});
      }});
      zone.addEventListener("drop", (e) => {{
        const files = e.dataTransfer?.files;
        if (!files || !files.length) return;
        const dt = new DataTransfer();
        dt.items.add(files[0]);
        input.files = dt.files;
        setFileLabel(input);
      }});
    }});

    closeResult.addEventListener("click", () => {{
      resultPanel.classList.remove("visible");
      setTimeout(() => {{
        if (!resultPanel.classList.contains("visible")) workspace.classList.remove("has-result");
      }}, 280);
    }});

    function selectClip(index, items) {{
      const item = items[index];
      videoEl.src = item.url;
      dlEl.href = item.url;
      dlEl.download = item.filename;
      [...clipTabs.children].forEach((b, i) => b.classList.toggle("active", i === index));
      videoEl.play().catch(() => {{}});
    }}

    form.addEventListener("submit", async (e) => {{
      e.preventDefault();
      btn.disabled = true;
      statusEl.classList.remove("error");
      statusEl.textContent = "Renderizando clips con FFmpeg...";

      try {{
        const res = await fetch(`${{apiBase}}/api/clips`, {{ method: "POST", body: new FormData(form) }});
        if (!res.ok) throw new Error((await res.text()) || `HTTP ${{res.status}}`);
        const data = await res.json();

        objectUrls.forEach((u) => URL.revokeObjectURL(u));
        objectUrls = [];
        clipTabs.innerHTML = "";

        const items = [];
        for (const c of data.clips) {{
          const clipRes = await fetch(`${{apiBase}}${{c.url}}`);
          const blob = await clipRes.blob();
          const url = URL.createObjectURL(blob);
          objectUrls.push(url);
          items.push({{ url, filename: c.filename, label: c.label }});
        }}

        items.forEach((item, idx) => {{
          const b = document.createElement("button");
          b.type = "button";
          b.className = "tab-btn";
          b.textContent = item.label;
          b.addEventListener("click", () => selectClip(idx, items));
          clipTabs.appendChild(b);
        }});

        if (data.zip_url) {{
          const zipRes = await fetch(`${{apiBase}}${{data.zip_url}}`);
          const zipBlob = await zipRes.blob();
          const zipUrl = URL.createObjectURL(zipBlob);
          objectUrls.push(zipUrl);
          dlZipEl.href = zipUrl;
          dlZipEl.style.display = "inline-block";
        }} else {{
          dlZipEl.style.display = "none";
        }}

        workspace.classList.add("has-result");
        requestAnimationFrame(() => resultPanel.classList.add("visible"));
        if (items.length) selectClip(0, items);
        statusEl.textContent = `${{items.length}} clip(s) listos en el panel derecho.`;
      }} catch (err) {{
        statusEl.classList.add("error");
        statusEl.textContent = "Error: " + err.message;
      }} finally {{
        btn.disabled = false;
      }}
    }});
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return build_html(PUBLIC_BACKEND_URL)


@app.get("/api/files/{job_id}/{filename}")
def get_file(job_id: str, filename: str):
    if not re.fullmatch(r"[a-f0-9]{10}", job_id) or not re.fullmatch(r"[\w.-]+", filename):
        raise HTTPException(status_code=400, detail="Ruta inválida")
    path = OUT_DIR / job_id / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    media_type = "application/zip" if path.suffix == ".zip" else "video/mp4"
    return FileResponse(path, media_type=media_type, filename=filename)


@app.post("/api/clips")
async def make_clips(
    video: UploadFile = File(...),
    logo: UploadFile | None = File(default=None),
    clip_count: int = Form(2),
    start: float = Form(0.0),
    duration: float = Form(35.0),
    starts_csv: str = Form(""),
    aspect: str = Form("9:16"),
    bg_mode: str = Form("blur"),
    logo_pos: str = Form("top_right"),
    logo_size: int = Form(420),
    title: str = Form(""),
):
    count = max(1, min(3, int(clip_count)))
    dur = max(10.0, min(40.0, float(duration)))
    logo_w = max(120, min(900, int(logo_size)))

    job_id = uuid.uuid4().hex[:10]
    job_dir = OUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(video.filename or "input.mp4").suffix or ".mp4"
    in_path = job_dir / f"in{ext}"
    in_path.write_bytes(await video.read())

    logo_path: Path | None = None
    if logo and logo.filename:
        lext = Path(logo.filename).suffix or ".png"
        logo_path = job_dir / f"logo{lext}"
        logo_path.write_bytes(await logo.read())

    total_dur = probe_duration_seconds(in_path)
    starts = parse_starts(start, dur, count, starts_csv, total_dur)
    src_size = probe_media_size(in_path)
    has_audio = has_audio_stream(in_path)
    font_path = find_font_file()

    clips_meta = []
    out_files = []
    for idx, st in enumerate(starts, start=1):
        fname = f"illimani_clip_{idx}.mp4"
        out_path = job_dir / fname
        render_single_clip(
            in_path=in_path,
            logo_path=logo_path,
            out_path=out_path,
            start=st,
            duration=dur,
            aspect=aspect,
            bg_mode=bg_mode,
            logo_pos=logo_pos,
            logo_w=logo_w,
            title=title,
            src_size=src_size,
            has_audio=has_audio,
            font_path=font_path,
        )
        out_files.append(out_path)
        clips_meta.append(
            {
                "label": f"Clip {idx} ({st:.0f}s)",
                "filename": fname,
                "url": f"/api/files/{job_id}/{fname}",
            }
        )

    in_path.unlink(missing_ok=True)
    if logo_path:
        logo_path.unlink(missing_ok=True)

    zip_url = None
    if len(out_files) > 1:
        zip_name = f"illimani_clips_{job_id}.zip"
        zip_path = job_dir / zip_name
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for p in out_files:
                zf.write(p, arcname=p.name)
        zip_url = f"/api/files/{job_id}/{zip_name}"

    return {"job_id": job_id, "clips": clips_meta, "zip_url": zip_url}