#!/usr/bin/env python3
"""
Pdf2Speech — Convert scientific PDFs to audio/MP4
Uses Kokoro TTS (high-quality, runs locally on CPU/GPU)

Usage:
  python pdf2speech.py paper.pdf
  python pdf2speech.py paper.pdf --speed 1.3 --voice af_bella
  python pdf2speech.py paper.pdf --audio-only
  python pdf2speech.py paper.pdf --no-references --speed 1.5
  python pdf2speech.py paper.pdf --podcast            # direct MP3 + podcast MP3
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path


# ---------------------------------------------------------------------------
# URL download
# ---------------------------------------------------------------------------

def download_pdf(url: str, dest_path: str):
    """Download a PDF from a URL to dest_path, showing a progress indicator."""
    print(f"Downloading PDF from:\n  {url}")

    def _progress(block_count, block_size, total_size):
        if total_size > 0:
            pct = min(100, block_count * block_size * 100 // total_size)
            print(f"  {pct}%", end="\r")

    req = urllib.request.Request(url, headers={"User-Agent": "Pdf2Speech/1.0"})
    with urllib.request.urlopen(req) as response, open(dest_path, "wb") as f:
        block_size = 65536
        total = int(response.headers.get("Content-Length", 0))
        downloaded = 0
        block_num = 0
        while True:
            chunk = response.read(block_size)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            block_num += 1
            _progress(block_num, block_size, total)
    print()  # newline after progress


# ---------------------------------------------------------------------------
# PDF extraction
# ---------------------------------------------------------------------------

_CAPTION_RE = re.compile(r'^\s*(figure|fig\.|table)\s*\d', re.IGNORECASE)


def _block_font_sizes(page) -> dict:
    """Map each text block's number to its largest span font size."""
    sizes = {}
    for blk in page.get_text("dict")["blocks"]:
        if blk.get("type") != 0:
            continue
        spans = [s["size"] for line in blk["lines"] for s in line["spans"]]
        if spans:
            sizes[blk["number"]] = max(spans)
    return sizes


def _detect_column_margins(pages_blocks, page_width: float) -> tuple[float, float] | None:
    """
    Find the two dominant left-margin x0 values (one per column) shared by real
    body-text blocks across a document, by clustering x0 to the nearest 5pt bucket.
    Returns (left_x, right_x) or None if no clear two-column pattern is found.
    """
    from collections import Counter

    mid_x = page_width / 2
    left_counts, right_counts = Counter(), Counter()
    for blocks in pages_blocks:
        for b in blocks:
            x0, x1 = b[0], b[2]
            if (x1 - x0) / page_width > 0.6:
                continue
            bucket = round(x0 / 5) * 5
            if (x0 + x1) / 2 < mid_x:
                left_counts[bucket] += 1
            else:
                right_counts[bucket] += 1

    if not left_counts or not right_counts:
        return None
    return left_counts.most_common(1)[0][0], right_counts.most_common(1)[0][0]


def _sort_blocks_two_column(blocks, page_width: float, margins: tuple[float, float] | None = None) -> list:
    """
    Sort text blocks for a page that may have a two-column layout.
    Full-width blocks (title, abstract, headings) are interleaved by y-position;
    column blocks are read left-column-first, then right-column.
    Blocks that don't align to a known column margin (e.g. text labels embedded
    in figures/diagrams) are dropped unless they look like a figure/table caption.
    """
    mid_x = page_width / 2
    margin_tol = 12.0

    full_width, aligned_left, aligned_right, misaligned = [], [], [], []
    for b in blocks:
        x0, y0, x1, y1 = b[0], b[1], b[2], b[3]
        width_fraction = (x1 - x0) / page_width
        if width_fraction > 0.6:
            full_width.append(b)
        elif (x0 + x1) / 2 < mid_x:
            if margins is None or abs(x0 - margins[0]) <= margin_tol:
                aligned_left.append(b)
            else:
                misaligned.append((b, "left"))
        else:
            if margins is None or abs(x0 - margins[1]) <= margin_tol:
                aligned_right.append(b)
            else:
                misaligned.append((b, "right"))

    # Off-margin blocks are either legit content set in body-size type (a
    # centered title, an equation, a block quote) or small-font labels
    # embedded in a figure/diagram. Font size — not position — tells them
    # apart, since diagram labels are almost always smaller than body text.
    body_sizes = [b[7] for b in aligned_left + aligned_right if len(b) > 7]
    body_size = sorted(body_sizes)[len(body_sizes) // 2] if body_sizes else 0
    for b, side in misaligned:
        target = aligned_left if side == "left" else aligned_right
        size = b[7] if len(b) > 7 else body_size
        if _CAPTION_RE.match(b[4].strip()) or size >= body_size - 0.5:
            target.append(b)

    left_col, right_col = aligned_left, aligned_right

    # If there are almost no column blocks, fall back to plain y-sort
    if len(left_col) + len(right_col) < 2:
        return sorted(blocks, key=lambda b: (b[1], b[0]))

    left_col.sort(key=lambda b: b[1])
    right_col.sort(key=lambda b: b[1])
    full_width.sort(key=lambda b: b[1])

    # Interleave full-width sentinels with column text using y-position
    result = []
    fw_idx = 0
    for col_block in left_col + right_col:
        while fw_idx < len(full_width) and full_width[fw_idx][1] < col_block[1]:
            result.append(full_width[fw_idx])
            fw_idx += 1
        result.append(col_block)
    result.extend(full_width[fw_idx:])
    return result


def extract_text_from_pdf(pdf_path: str, skip_references: bool = True) -> tuple[str, str]:
    """
    Extract text from a PDF. Returns (title, body_text).
    Handles two-column academic layouts by reading left column before right.
    """
    import fitz  # PyMuPDF

    doc = fitz.open(pdf_path)

    pages_blocks = []
    for page in doc:
        # get_text("blocks") returns (x0, y0, x1, y1, text, block_no, block_type);
        # append each block's max font size as an 8th element for figure/diagram filtering.
        raw_blocks = page.get_text("blocks", sort=False)
        font_sizes = _block_font_sizes(page)
        pages_blocks.append([
            b + (font_sizes.get(b[5], 0),)
            for b in raw_blocks if b[6] == 0 and b[4].strip()
        ])

    page_width = doc[0].rect.width if len(doc) else 0
    margins = _detect_column_margins(pages_blocks, page_width) if page_width else None

    all_blocks = []
    for page, text_blocks in zip(doc, pages_blocks):
        if not text_blocks:
            continue
        for b in _sort_blocks_two_column(text_blocks, page.rect.width, margins):
            txt = b[4].strip()
            if txt:
                all_blocks.append(txt)

    doc.close()

    title = all_blocks[0][:120].strip() if all_blocks else "Scientific Paper"
    raw = "\n\n".join(all_blocks)

    if skip_references:
        patterns = [
            r'\n\s*References\s*\n',
            r'\n\s*REFERENCES\s*\n',
            r'\n\s*Bibliography\s*\n',
            r'\n\s*BIBLIOGRAPHY\s*\n',
        ]
        for pat in patterns:
            m = re.search(pat, raw)
            if m:
                raw = raw[:m.start()]
                break

    return title, raw


# ---------------------------------------------------------------------------
# Text preprocessing for TTS
# ---------------------------------------------------------------------------

def preprocess_text(text: str) -> str:
    """Clean extracted PDF text so it reads naturally as speech."""

    # Fix hyphenated line-breaks (e.g. "meth-\nod" → "method")
    text = re.sub(r'(\w)-\n(\w)', r'\1\2', text)

    # Join lines that are continuation of a sentence (lowercase start)
    text = re.sub(r'\n(?=[a-z,;])', ' ', text)

    # Remove URLs
    text = re.sub(r'https?://\S+|www\.\S+', '', text)

    # Remove numeric citations [1], [2,3], [1–4]
    text = re.sub(r'\[\d[\d,\s\-–]*\]', '', text)
    # Author-year citations  [Smith et al., 2020]
    text = re.sub(r'\[[A-Z][^]]{1,40}\d{4}\]', '', text)

    # LaTeX inline/display math → spoken placeholder
    text = re.sub(r'\$\$[^$]+\$\$', ' equation ', text, flags=re.DOTALL)
    text = re.sub(r'\$[^$\n]+\$', ' expression ', text)

    # Remove figure / table / equation cross-references
    text = re.sub(r'(?:Fig(?:ure)?|Table|Eq(?:uation)?|Algorithm)\.?\s*\d+', '', text, flags=re.IGNORECASE)

    # Remove lone page numbers
    text = re.sub(r'(?m)^\d{1,4}$', '', text)

    # Remove email addresses
    text = re.sub(r'\S+@\S+\.\S+', '', text)

    # Collapse excessive whitespace
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r' {2,}', ' ', text)

    # Announce section headings (ALL CAPS or Title Case on their own line)
    text = re.sub(
        r'(?m)^([A-Z][A-Z\s]{3,50})$',
        lambda m: f'\n\nSection: {m.group(1).title()}.\n\n',
        text
    )

    return text.strip()


def split_into_chunks(text: str, max_chars: int = 400) -> list[str]:
    """
    Split text into sentence-aligned chunks suitable for TTS inference.
    Kokoro works best with chunks under ~500 chars.
    """
    # Split at sentence boundaries
    sentences = re.split(r'(?<=[.!?])\s+', text)

    chunks, current, cur_len = [], [], 0
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if cur_len + len(sent) > max_chars and current:
            chunks.append(' '.join(current))
            current, cur_len = [sent], len(sent)
        else:
            current.append(sent)
            cur_len += len(sent)

    if current:
        chunks.append(' '.join(current))

    return [c for c in chunks if c.strip()]


# ---------------------------------------------------------------------------
# TTS — Kokoro
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Google Drive upload
# ---------------------------------------------------------------------------

GDRIVE_FOLDER_ID = "1VdPiHKs4U0MfcsnwMeX0BGt-d9vqdUhZ"
_GDRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
_GDRIVE_TOKEN_PATH = Path(__file__).parent / ".gdrive_token.json"
_GDRIVE_CREDS_PATH = Path(__file__).parent / "gdrive_credentials.json"


def _gdrive_service():
    """Return an authenticated Google Drive service, running OAuth flow if needed."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if _GDRIVE_TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(_GDRIVE_TOKEN_PATH), _GDRIVE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not _GDRIVE_CREDS_PATH.exists():
                raise FileNotFoundError(
                    f"Google Drive credentials not found at {_GDRIVE_CREDS_PATH}\n"
                    "Download OAuth 2.0 credentials from Google Cloud Console and save as gdrive_credentials.json"
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(_GDRIVE_CREDS_PATH), _GDRIVE_SCOPES)
            creds = flow.run_local_server(port=0)
        _GDRIVE_TOKEN_PATH.write_text(creds.to_json())

    return build("drive", "v3", credentials=creds)


def upload_to_gdrive(file_path: str, folder_id: str = GDRIVE_FOLDER_ID) -> str:
    """Upload a file to Google Drive and return its shareable URL."""
    from googleapiclient.http import MediaFileUpload
    import mimetypes

    path = Path(file_path)
    mime_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"

    print(f"\nUploading to Google Drive...")
    service = _gdrive_service()

    file_metadata = {"name": path.name, "parents": [folder_id]}
    media = MediaFileUpload(str(path), mimetype=mime_type, resumable=True)

    uploaded = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, name, webViewLink",
    ).execute()

    url = uploaded.get("webViewLink", f"https://drive.google.com/file/d/{uploaded['id']}/view")
    print(f"Uploaded: {uploaded['name']}")
    print(f"  → {url}")
    return url


VOICES = {
    # American English
    'af_heart':   'American Female — warm (default)',
    'af_bella':   'American Female — expressive',
    'af_nicole':  'American Female — calm',
    'af_sarah':   'American Female — clear',
    'af_sky':     'American Female — bright',
    'am_adam':    'American Male — deep',
    'am_michael': 'American Male — natural',
    # British English
    'bf_emma':    'British Female — crisp',
    'bf_isabella':'British Female — soft',
    'bm_george':  'British Male — authoritative',
    'bm_lewis':   'British Male — casual',
}


def generate_audio(text: str, out_wav: str, voice: str = 'af_heart', speed: float = 1.0):
    """
    Synthesise speech with Kokoro TTS and write a WAV file.
    speed: 0.5 = half speed, 2.0 = double speed
    """
    import numpy as np
    import soundfile as sf
    from kokoro import KPipeline

    # lang_code: 'a' = American English, 'b' = British English
    lang = 'b' if voice.startswith('b') else 'a'
    print(f"Loading Kokoro TTS (lang={lang}, voice={voice}, speed={speed}x)...")
    pipeline = KPipeline(lang_code=lang)

    chunks = split_into_chunks(text)
    total = len(chunks)
    audio_parts = []

    print(f"Synthesising {total} chunks...")
    for i, chunk in enumerate(chunks, 1):
        print(f"  [{i:>4}/{total}] {chunk[:60]}...", end='\r')
        for _, _, audio in pipeline(chunk, voice=voice, speed=speed):
            audio_parts.append(audio)

    print()  # newline after \r progress

    if not audio_parts:
        raise RuntimeError("No audio generated — check that the text is non-empty.")

    full_audio = np.concatenate(audio_parts)
    sf.write(out_wav, full_audio, samplerate=24000)
    duration = len(full_audio) / 24000
    print(f"Audio: {duration/60:.1f} min  →  {out_wav}")


# ---------------------------------------------------------------------------
# MP4 creation (audio + static cover image)
# ---------------------------------------------------------------------------

FFMPEG_PATHS = [
    # Try pactenv first, then known locations
    "/mnt/lustre/work/kuehne/kqr828/.conda/pactenv/bin/ffmpeg",
    "/mnt/lustre/work/kuehne/kqr828/.conda/eduvid/bin/ffmpeg",
    "ffmpeg",
]


def find_ffmpeg() -> str:
    for path in FFMPEG_PATHS:
        try:
            subprocess.run([path, "-version"], capture_output=True, check=True)
            return path
        except (FileNotFoundError, subprocess.CalledProcessError):
            continue
    raise RuntimeError(
        "ffmpeg not found. Install it with:\n"
        "  conda install -n pactenv -c conda-forge ffmpeg\n"
        "or point FFMPEG_PATH env var to the binary."
    )


def make_cover_image(title: str, tmp_path: str):
    """Create a simple 1920×1080 cover image with PIL."""
    from PIL import Image, ImageDraw
    import textwrap

    W, H = 1920, 1080
    img = Image.new("RGB", (W, H), color=(12, 12, 28))
    draw = ImageDraw.Draw(img)

    # Background gradient effect (simple rectangles)
    for i in range(0, H, 4):
        shade = int(12 + 10 * (i / H))
        draw.rectangle([(0, i), (W, i + 4)], fill=(shade, shade, shade + 16))

    # Title lines
    title_clean = re.sub(r'[^\w\s\-:,.()\[\]]', '', title)
    lines = textwrap.wrap(title_clean, width=55)[:5]

    line_h = 60
    y_start = H // 2 - (len(lines) * line_h) // 2 - 40

    for j, line in enumerate(lines):
        draw.text((W // 2, y_start + j * line_h), line,
                  fill=(210, 210, 255), anchor="mm")

    draw.text((W // 2, H // 2 + 120), "Pdf2Speech — audio paper",
              fill=(90, 90, 180), anchor="mm")

    img.save(tmp_path)


def create_mp4(audio_wav: str, output_mp4: str, title: str):
    """Combine audio + cover image into an MP4 using ffmpeg."""
    ffmpeg = find_ffmpeg()

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        img_path = f.name

    try:
        try:
            make_cover_image(title, img_path)
            video_input = ["-loop", "1", "-i", img_path]
        except ImportError:
            # Pillow not available — use ffmpeg solid color
            img_path = None
            video_input = ["-f", "lavfi", "-i", "color=c=0x0C0C1C:size=1920x1080:rate=1"]

        # Try libx264 first; fall back to mpeg4 for environments without x264
        def _build_cmd(vcodec_args):
            return [
                ffmpeg, "-y",
                *video_input,
                "-i", audio_wav,
                *vcodec_args,
                "-c:a", "aac", "-b:a", "192k",
                "-pix_fmt", "yuv420p",
                "-shortest",
                output_mp4,
            ]

        cmd = _build_cmd(["-c:v", "libx264", "-tune", "stillimage", "-preset", "fast"])
        probe = subprocess.run(cmd, capture_output=True, text=True)
        if probe.returncode != 0 and "libx264" in probe.stderr or "preset" in probe.stderr:
            # libx264 not available — use built-in mpeg4
            cmd = _build_cmd(["-c:v", "mpeg4", "-q:v", "5"])
        print("Encoding MP4...")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print("ffmpeg stderr:\n", result.stderr[-2000:])
            raise RuntimeError("ffmpeg failed — see above.")
        print(f"MP4: {output_mp4}")
    finally:
        if img_path and os.path.exists(img_path):
            os.unlink(img_path)


# ---------------------------------------------------------------------------
# Audio export helpers
# ---------------------------------------------------------------------------

def wav_to_mp3(wav_path: str, out_path: str, bitrate: str = "192k"):
    """Convert a WAV file to MP3 using ffmpeg."""
    ffmpeg = find_ffmpeg()
    cmd = [ffmpeg, "-y", "-i", wav_path, "-c:a", "libmp3lame", "-b:a", bitrate, out_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("ffmpeg stderr:\n", result.stderr[-2000:])
        raise RuntimeError("ffmpeg MP3 conversion failed — see above.")
    print(f"MP3: {out_path}")


def wav_to_m4a(wav_path: str, out_path: str, bitrate: str = "192k"):
    """Convert a WAV file to M4A (AAC) using ffmpeg — best for macOS/iOS."""
    ffmpeg = find_ffmpeg()
    cmd = [ffmpeg, "-y", "-i", wav_path, "-c:a", "aac", "-b:a", bitrate, out_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("ffmpeg stderr:\n", result.stderr[-2000:])
        raise RuntimeError("ffmpeg M4A conversion failed — see above.")
    print(f"M4A: {out_path}")


# ---------------------------------------------------------------------------
# Podcast: LLM script generation + two-voice synthesis
# ---------------------------------------------------------------------------

_PODCAST_SYSTEM = (
    "You are an expert podcast script writer for science communication. "
    "Your podcasts make complex research accessible and engaging to a broad audience."
)

_PODCAST_PROMPT = """\
Create an engaging podcast episode about this scientific paper.
Write a natural conversation between HOST (a curious science journalist) \
and GUEST (the paper's lead researcher).
Cover the key ideas, methodology, surprising findings, and real-world implications.

STRICT FORMAT — every line must be exactly one of:
HOST: <text>
GUEST: <text>

Rules:
- 13 to 15 exchanges total, alternating HOST then GUEST
- Each turn: 2–4 sentences, conversational and jargon-free
- No markdown, asterisks, stage directions, or blank lines between turns
- Open with HOST welcoming the audience and introducing the paper topic

Paper content:
{text}

Begin the transcript now:"""


def generate_podcast_script(text: str,
                             model_name: str = "Qwen/Qwen2.5-7B-Instruct") -> str:
    """Use a Qwen instruct model to convert paper text into a HOST/GUEST podcast script."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    print(f"\n  Model : {model_name}")
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForCausalLM.from_pretrained(
        model_name,
        torch_dtype=torch.float16 if torch.cuda.is_available() else torch.float32,
        device_map="auto",
    )

    # Limit input to ~12 k chars to stay well within context budget
    paper_excerpt = text[:12000]
    if len(text) > 12000:
        paper_excerpt += "\n\n[... paper continues ...]"

    messages = [
        {"role": "system", "content": _PODCAST_SYSTEM},
        {"role": "user",   "content": _PODCAST_PROMPT.format(text=paper_excerpt)},
    ]
    input_text = tokenizer.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=True
    )
    inputs = tokenizer(input_text, return_tensors="pt").to(model.device)

    print("  Generating podcast script (this may take a minute)...")
    with torch.no_grad():
        output_ids = model.generate(
            **inputs,
            max_new_tokens=2048,
            temperature=0.7,
            top_p=0.9,
            do_sample=True,
            pad_token_id=tokenizer.eos_token_id,
        )

    generated = tokenizer.decode(
        output_ids[0][inputs.input_ids.shape[1]:],
        skip_special_tokens=True,
    )
    return generated.strip()


def parse_podcast_script(script: str) -> list[tuple[str, str]]:
    """Parse HOST:/GUEST: lines into (speaker, text) tuples."""
    turns = []
    for line in script.splitlines():
        line = line.strip()
        upper = line.upper()
        if upper.startswith("HOST:"):
            txt = line[5:].strip()
            if txt:
                turns.append(("HOST", txt))
        elif upper.startswith("GUEST:"):
            txt = line[6:].strip()
            if txt:
                turns.append(("GUEST", txt))
    return turns


def synthesize_podcast(script: str, out_mp3: str,
                        host_voice: str = "af_bella",
                        guest_voice: str = "am_michael",
                        speed: float = 1.0):
    """Synthesise a two-voice podcast from a HOST/GUEST script and save as MP3."""
    import numpy as np
    import soundfile as sf
    from kokoro import KPipeline

    turns = parse_podcast_script(script)
    if not turns:
        raise RuntimeError(
            "No HOST:/GUEST: lines found in the generated script.\n"
            "Raw output:\n" + script[:800]
        )

    print(f"  {len(turns)} turns  (host={host_voice}, guest={guest_voice})")

    # One KPipeline per lang_code (American vs British)
    _pipe_cache: dict[str, KPipeline] = {}

    def _pipeline(voice: str) -> KPipeline:
        lang = "b" if voice.startswith("b") else "a"
        if lang not in _pipe_cache:
            _pipe_cache[lang] = KPipeline(lang_code=lang)
        return _pipe_cache[lang]

    silence = np.zeros(int(0.45 * 24000), dtype=np.float32)
    audio_parts: list[np.ndarray] = []

    for i, (speaker, text) in enumerate(turns, 1):
        voice = host_voice if speaker == "HOST" else guest_voice
        print(f"  [{i:>2}/{len(turns)}] {speaker}: {text[:70]}...")
        turn_chunks = [chunk for _, _, chunk in _pipeline(voice)(text, voice=voice, speed=speed)]
        if turn_chunks:
            audio_parts.append(np.concatenate(turn_chunks))
            audio_parts.append(silence)

    if not audio_parts:
        raise RuntimeError("No audio synthesised for podcast.")

    full_audio = np.concatenate(audio_parts)
    duration = len(full_audio) / 24000
    print(f"  Podcast audio: {duration / 60:.1f} min")

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        tmp_wav = f.name
    try:
        sf.write(tmp_wav, full_audio, samplerate=24000)
        wav_to_mp3(tmp_wav, out_mp3)
    finally:
        if os.path.exists(tmp_wav):
            os.unlink(tmp_wav)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Convert a scientific PDF to an MP4 audio file (listen like a podcast).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples
--------
  # Default — generate MP4 at 1× speed
  python pdf2speech.py paper.pdf

  # 30% faster, British male voice
  python pdf2speech.py paper.pdf --speed 1.3 --voice bm_george

  # Skip references, output only WAV (no video)
  python pdf2speech.py paper.pdf --no-references --audio-only

  # Custom output name
  python pdf2speech.py paper.pdf -o ~/Desktop/paper_audio.mp4

  # List available voices
  python pdf2speech.py --list-voices

  # Download directly from a URL
  python pdf2speech.py https://arxiv.org/pdf/2506.10947.pdf

  # Save as MP3 (great for Mac / phones)
  python pdf2speech.py paper.pdf --mp3

  # Save as M4A (native Apple format, plays in QuickTime)
  python pdf2speech.py paper.pdf --m4a

  # Generate direct MP3 + AI podcast MP3 (Q&A format, two voices)
  python pdf2speech.py paper.pdf --podcast
  python pdf2speech.py https://arxiv.org/pdf/2506.10947.pdf --podcast --speed 1.2
        """
    )
    parser.add_argument("pdf", nargs="?", help="Input PDF file path or URL (http/https)")
    parser.add_argument("-o", "--output", help="Output file (default: <pdf_stem>.mp4 or .wav)")
    parser.add_argument(
        "--speed", type=float, default=1.0, metavar="X",
        help="Speech speed multiplier (0.5–2.5, default: 1.0). Try 1.2–1.4 for comfortable listening."
    )
    parser.add_argument(
        "--voice", default="af_heart",
        help="Kokoro voice ID (default: af_heart). See --list-voices."
    )
    parser.add_argument(
        "--no-references", action="store_true",
        help="Stop before the References / Bibliography section."
    )
    parser.add_argument(
        "--audio-only", action="store_true",
        help="Save WAV audio only; skip MP4 encoding."
    )
    parser.add_argument(
        "--mp3", action="store_true",
        help="Save as MP3 audio (universally compatible, recommended for Mac/mobile)."
    )
    parser.add_argument(
        "--m4a", action="store_true",
        help="Save as M4A/AAC audio (native Apple format, plays in QuickTime/iTunes)."
    )
    parser.add_argument(
        "--list-voices", action="store_true",
        help="Print available voices and exit."
    )
    # Podcast mode
    parser.add_argument(
        "--podcast", action="store_true",
        help=(
            "Generate TWO MP3 files: a direct transcription (<stem>.mp3) "
            "and a Q&A podcast version (<stem>_podcast.mp3) written by an LLM."
        ),
    )
    parser.add_argument(
        "--podcast-model", default="Qwen/Qwen2.5-7B-Instruct", metavar="MODEL",
        help="HuggingFace model for podcast script generation (default: Qwen/Qwen2.5-7B-Instruct).",
    )
    parser.add_argument(
        "--host-voice", default="af_bella", metavar="VOICE",
        help="Kokoro voice for the podcast HOST (default: af_bella).",
    )
    parser.add_argument(
        "--guest-voice", default="am_michael", metavar="VOICE",
        help="Kokoro voice for the podcast GUEST (default: am_michael).",
    )
    parser.add_argument(
        "--no-upload", action="store_true",
        help="Skip automatic Google Drive upload after generation.",
    )
    parser.add_argument(
        "--gdrive-folder", default=GDRIVE_FOLDER_ID, metavar="FOLDER_ID",
        help=f"Google Drive folder ID to upload to (default: {GDRIVE_FOLDER_ID}).",
    )

    args = parser.parse_args()

    if args.list_voices:
        print("\nAvailable Kokoro voices:")
        for vid, desc in VOICES.items():
            marker = " (default)" if vid == "af_heart" else ""
            print(f"  {vid:<14}  {desc}{marker}")
        print()
        return

    if not args.pdf:
        parser.print_help()
        sys.exit(1)

    is_url = args.pdf.startswith("http://") or args.pdf.startswith("https://")
    _tmp_pdf = None  # holds NamedTemporaryFile when downloading

    if is_url:
        url = args.pdf
        # Derive a stem from the URL filename (e.g. "2506.10947")
        url_filename = Path(urllib.parse.urlparse(url).path).name  # e.g. "2506.10947.pdf"
        url_stem = url_filename.rsplit(".", 1)[0] if "." in url_filename else url_filename or "downloaded"
        _tmp_pdf = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        _tmp_pdf.close()
        try:
            download_pdf(url, _tmp_pdf.name)
        except Exception as e:
            os.unlink(_tmp_pdf.name)
            sys.exit(f"Error downloading PDF: {e}")
        pdf_path = Path(_tmp_pdf.name)
        pdf_display_name = url_stem + ".pdf"
    else:
        pdf_path = Path(args.pdf).expanduser().resolve()
        if not pdf_path.exists():
            sys.exit(f"Error: file not found — {pdf_path}")
        pdf_display_name = pdf_path.name
        url_stem = pdf_path.stem

    if args.voice not in VOICES:
        print(f"Warning: unknown voice '{args.voice}'. Run --list-voices to see options.")

    if not (0.3 <= args.speed <= 3.0):
        sys.exit("Error: --speed must be between 0.3 and 3.0")

    # Determine output format and path
    if sum([args.audio_only, args.mp3, args.m4a]) > 1:
        sys.exit("Error: --audio-only, --mp3, and --m4a are mutually exclusive.")

    def _stem_path(suffix):
        # suffix may be ".mp3" or "_podcast.mp3" — always append to stem
        if is_url:
            return Path(url_stem + suffix)
        return pdf_path.parent / (pdf_path.stem + suffix)

    if args.output:
        out_path = Path(args.output).expanduser().resolve()
    elif args.mp3 or args.podcast:
        out_path = _stem_path(".mp3")
    elif args.m4a:
        out_path = _stem_path(".m4a")
    elif args.audio_only:
        out_path = _stem_path(".wav")
    else:
        out_path = _stem_path(".mp4")

    podcast_out = _stem_path("_podcast.mp3") if args.podcast else None

    print(f"\n{'='*60}")
    print(f"  PDF  : {pdf_display_name}")
    if args.podcast:
        print(f"  Out  : {out_path.name}  +  {podcast_out.name}")
        print(f"  Mode : direct transcription  +  AI podcast (Q&A)")
    else:
        print(f"  Out  : {out_path.name}")
    print(f"  Voice: {args.voice}  |  Speed: {args.speed}x")
    print(f"  Skip references: {args.no_references}")
    print(f"{'='*60}\n")

    # 1. Extract
    print("Step 1/3  Extracting text from PDF...")
    title, raw_text = extract_text_from_pdf(str(pdf_path), skip_references=args.no_references)
    print(f"  Title : {title[:70]}")
    print(f"  Length: {len(raw_text):,} chars  (~{len(raw_text.split()):,} words)\n")

    # 2. Clean
    print("Step 2/3  Preprocessing text...")
    clean_text = preprocess_text(raw_text)
    word_count = len(clean_text.split())
    est_min = word_count / (150 * args.speed)
    print(f"  {word_count:,} words  →  estimated audio length: ~{est_min:.0f} min\n")

    # 3. TTS — direct transcription
    print("Step 3/3  Synthesising speech (direct transcription)...")
    if args.audio_only:
        generate_audio(clean_text, str(out_path), voice=args.voice, speed=args.speed)
    elif args.mp3 or args.m4a or args.podcast:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            tmp_wav = f.name
        try:
            generate_audio(clean_text, tmp_wav, voice=args.voice, speed=args.speed)
            print()
            if args.m4a:
                wav_to_m4a(tmp_wav, str(out_path))
            else:
                wav_to_mp3(tmp_wav, str(out_path))
        finally:
            if os.path.exists(tmp_wav):
                os.unlink(tmp_wav)
    else:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            tmp_wav = f.name
        try:
            generate_audio(clean_text, tmp_wav, voice=args.voice, speed=args.speed)
            print()
            create_mp4(tmp_wav, str(out_path), title=title)
        finally:
            if os.path.exists(tmp_wav):
                os.unlink(tmp_wav)

    print(f"\n  Direct transcription  →  {out_path}" if args.podcast else f"\nDone!  →  {out_path}")

    # Upload direct output (skip WAV — upload MP3/M4A/MP4 only)
    if not args.no_upload and not args.audio_only:
        try:
            upload_to_gdrive(str(out_path), folder_id=args.gdrive_folder)
        except Exception as e:
            print(f"Warning: Google Drive upload failed — {e}")

    # 4. Podcast mode — LLM script + two-voice TTS
    if args.podcast:
        print("\nStep 4/4  Generating podcast version...")
        print(f"  Loading Qwen model for script generation...")
        podcast_script = generate_podcast_script(clean_text, model_name=args.podcast_model)

        print("\n--- Generated podcast script (preview) ---")
        for line in podcast_script.splitlines()[:10]:
            print(" ", line)
        print("  ...")
        print("-------------------------------------------\n")

        print("  Synthesising podcast audio (two voices)...")
        synthesize_podcast(
            podcast_script,
            str(podcast_out),
            host_voice=args.host_voice,
            guest_voice=args.guest_voice,
            speed=args.speed,
        )
        print(f"\n  Podcast (Q&A)         →  {podcast_out}")

        if not args.no_upload:
            try:
                upload_to_gdrive(str(podcast_out), folder_id=args.gdrive_folder)
            except Exception as e:
                print(f"Warning: Google Drive upload failed for podcast — {e}")

    print(f"\nDone!\n")

    # Clean up temp downloaded PDF if applicable
    if _tmp_pdf and os.path.exists(_tmp_pdf.name):
        os.unlink(_tmp_pdf.name)


if __name__ == "__main__":
    main()
