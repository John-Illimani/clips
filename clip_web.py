import os
import re
import shutil
import subprocess
import tempfile
import time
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

MAX_VIDEO_BYTES = 60 * 1024 * 1024  # ~60 MB para pruebas de ~20s
MAX_LOGO_BYTES = 5 * 1024 * 1024
MAX_CLIP_SECONDS = 20.0
MIN_CLIP_SECONDS = 5.0
JOB_TTL_SECONDS = 900  # 15 min


def cleanup_old_jobs(max_age_seconds: int = JOB_TTL_SECONDS) -> None:
    now = time.time()
    try:
        for entry in OUT_DIR.iterdir():
            if not entry.is_dir():
                continue
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def save_upload_streaming(upload: UploadFile, dest: Path, max_bytes: int, label: str) -> int:
    total = 0
    chunk_size = 1024 * 1024
    try:
        with dest.open("wb") as out:
            while True:
                chunk = upload.file.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"{label} supera el límite permitido para Render ({max_bytes // (1024 * 1024)} MB).",
                    )
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"No se pudo guardar {label}: {exc}") from exc
    finally:
        try:
            upload.file.close()
        except Exception:
            pass
    return total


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
    # 720p en Render para reducir picos de RAM y tiempo de CPU
    w, h = (1280, 720) if aspect == "16:9" else (720, 1280)
    src_w, src_h = src_size
    fg_x, fg_y, fg_w, fg_h = compute_fg_rect(src_w, src_h, w, h)
    font_opt = f":fontfile='{escape_ffmpeg_path(font_path)}'" if font_path else ""

    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        "2",
        "-ss",
        f"{start:.2f}",
        "-t",
        f"{duration:.2f}",
        "-i",
        str(in_path),
    ]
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
            f"[vbg]scale={w // 2}:{h // 2}:force_original_aspect_ratio=increase,"
            f"crop={w // 2}:{h // 2},boxblur=8:2,eq=brightness=-0.15,"
            f"scale={w}:{h}:flags=fast_bilinear[bg];"
            f"[vfg]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vcur]"
        )

    filters = [base_chain]
    cur = "vcur"

    if title.strip():
        nxt = "vtitle"
        t_esc = escape_drawtext(title)
        title_y = max(140, fg_y - 115) if h > w else 58
        title_fs = 42 if h > w else 38
        filters.append(
            f"[{cur}]drawtext=text='{t_esc}'{font_opt}:x=(w-text_w)/2:y={title_y}:"
            f"fontsize={title_fs}:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=12[{nxt}]"
        )
        cur = nxt

    if has_logo:
        nxt = "vlogo"
        logo_src_w, logo_src_h = probe_media_size(logo_path)
        scaled_logo_w = max(80, min(logo_w, int(round(logo_w * (w / 1080)))))
        logo_scale = min(1.0, scaled_logo_w / logo_src_w)
        lg_w = max(2, int(round(logo_src_w * logo_scale)))
        lg_h = max(2, int(round(logo_src_h * logo_scale)))

        gap = 12
        pad = 14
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
        cmd += ["-map", "0:a?", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]

    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "27",
        "-maxrate",
        "2500k",
        "-bufsize",
        "5000k",
        "-r",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out_path),
    ]

    env = os.environ.copy()
    env.setdefault("FONTCONFIG_FILE", "")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    if proc.returncode != 0 or not out_path.exists():
        raise HTTPException(status_code=500, detail=(proc.stderr or "Error con FFmpeg")[-800:])


def build_html(backend_url: str) -> str:
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="backend-url" content="{backend_url}" />
  <title>Illimani Clips Studio · (5–20s)</title>
  <style>
    :root {{
      --bg: #060811;
      --panel: rgba(15, 23, 42, 0.78);
      --panel-2: rgba(11, 16, 32, 0.9);
      --border: rgba(148, 163, 184, 0.2);
      --border-glow: rgba(34, 211, 238, 0.55);
      --text: #f8fafc;
      --muted: #94a3b8;
      --cyan: #22d3ee;
      --violet: #a855f7;
      --pink: #f43f5e;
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
      padding: 16px 22px;
      border-radius: 18px;
      background: var(--panel);
      backdrop-filter: blur(14px);
      border: 1px solid var(--border);
      box-shadow: 0 12px 36px rgba(0, 0, 0, 0.35);
    }}
    .brand-title {{
      margin: 0;
      font-size: clamp(1.35rem, 2.6vw, 1.9rem);
      font-weight: 800;
      letter-spacing: -0.02em;
      background: linear-gradient(90deg, var(--cyan), var(--violet), var(--pink));
      -webkit-background-clip: text;
      background-clip: text;
      color: transparent;
    }}
    .brand-sub {{ margin: 4px 0 0; color: var(--muted); font-size: 0.9rem; }}
    .vibe-badge {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 14px;
      border-radius: 999px;
      font-size: 0.82rem;
      font-weight: 700;
      color: #fff;
      background: linear-gradient(120deg, rgba(34, 211, 238, 0.22), rgba(168, 85, 247, 0.28), rgba(244, 63, 94, 0.24));
      border: 1px solid rgba(255, 255, 255, 0.22);
      box-shadow: 0 0 24px rgba(168, 85, 247, 0.25);
    }}
    .pulse-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--cyan);
      box-shadow: 0 0 10px var(--cyan);
      animation: pulse 1.6s ease-in-out infinite;
    }}
    @keyframes pulse {{
      0%, 100% {{ transform: scale(1); opacity: 1; }}
      50% {{ transform: scale(1.35); opacity: 0.65; }}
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
    <header class="topbar">
      <div>
        <h1 class="brand-title">Illimani Clips Studio</h1>
        <p class="brand-sub">Creado por John Limber Illimani Choqueta · (solo videos de 20 segundos o menos)</p>
      </div>
      <div class="vibe-badge">
        <span class="pulse-dot"></span>
        <span>Hecho con Vibe Coding</span>
      </div>
    </header>

    <div id="workspace" class="workspace">
      <form id="f" class="card">
        <div class="section-title">1. Archivos (arrastra o haz clic)</div>
        <div class="drop-grid">
          <div class="dropzone" data-input="videoInput">
            <input id="videoInput" type="file" name="video" accept="video/*" required />
            <div class="dz-title">Video base</div>
            <div class="dz-sub">MP4, MKV o MOV (hasta 60 MB)</div>
            <div class="dz-file" data-for="videoInput"></div>
          </div>
          <div class="dropzone" data-input="logoInput">
            <input id="logoInput" type="file" name="logo" accept="image/png,image/webp,image/jpeg" />
            <div class="dz-title">Logo / Marca</div>
            <div class="dz-sub">PNG, WEBP o JPG (hasta 5 MB)</div>
            <div class="dz-file" data-for="logoInput"></div>
          </div>
        </div>

        <div class="row-3">
          <div>
            <label>Cantidad de clips</label>
            <select name="clip_count">
              <option value="1" selected>1 clip</option>
              <option value="2">2 clips</option>
            </select>
          </div>
          <div>
            <label>Formato</label>
            <select name="aspect">
              <option value="9:16">9:16 Vertical (720p)</option>
              <option value="16:9">16:9 Horizontal (720p)</option>
            </select>
          </div>
          <div>
            <label>Fondo</label>
            <select name="bg_mode">
              <option value="black" selected>Negro puro (más ligero)</option>
              <option value="blur">Difuminado suave</option>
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
            <label>Duración clip (5–20s)</label>
            <input type="number" name="duration" value="5" min="5" max="20" step="1" />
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
              <input id="logoSize" type="range" name="logo_size" min="160" max="540" step="10" value="320" />
              <span id="logoSizeVal" class="range-val">320 px</span>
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
      const videoFile = document.getElementById("videoInput").files?.[0];
      if (videoFile && videoFile.size > 60 * 1024 * 1024) {{
        statusEl.classList.add("error");
        statusEl.textContent = "Error: El video supera los 60 MB permitidos.";
        return;
      }}

      btn.disabled = true;
      statusEl.classList.remove("error");
      statusEl.textContent = "Renderizando clip con FFmpeg (720p)...";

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


@app.get("/health")
def health():
    return {"ok": True}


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
    clip_count: int = Form(1),
    start: float = Form(0.0),
    duration: float = Form(5.0),
    starts_csv: str = Form(""),
    aspect: str = Form("9:16"),
    bg_mode: str = Form("black"),
    logo_pos: str = Form("top_right"),
    logo_size: int = Form(320),
    title: str = Form(""),
):
    cleanup_old_jobs()

    count = max(1, min(2, int(clip_count)))
    dur = max(MIN_CLIP_SECONDS, min(MAX_CLIP_SECONDS, float(duration)))
    logo_w = max(120, min(640, int(logo_size)))

    job_id = uuid.uuid4().hex[:10]
    job_dir = OUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(video.filename or "input.mp4").suffix.lower() or ".mp4"
    if ext not in {".mp4", ".mkv", ".mov", ".webm"}:
        ext = ".mp4"
    in_path = job_dir / f"in{ext}"
    save_upload_streaming(video, in_path, MAX_VIDEO_BYTES, "El video")

    logo_path: Path | None = None
    if logo and logo.filename:
        lext = Path(logo.filename).suffix.lower() or ".png"
        if lext not in {".png", ".webp", ".jpg", ".jpeg"}:
            lext = ".png"
        logo_path = job_dir / f"logo{lext}"
        save_upload_streaming(logo, logo_path, MAX_LOGO_BYTES, "El logo")

    total_dur = probe_duration_seconds(in_path)
    if total_dur is not None and total_dur > 25.0:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(
            status_code=400,
            detail="solo se aceptan videos de hasta ~20–25 segundos.",
        )

    starts = parse_starts(start, dur, count, starts_csv, total_dur)
    src_size = probe_media_size(in_path)
    has_audio = has_audio_stream(in_path)
    font_path = find_font_file()

    clips_meta = []
    out_files = []
    try:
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
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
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
