"""Shortcuts that save Claude many clicks: open a link or a file in the app
the user's system picks, find recent files (the PDF just downloaded), and
read a file into the conversation.

Only the user's own home folder is reachable, never a hidden folder in it
(.ssh, .config, browser profiles), and nothing that runs as a program is
opened: a link, a document, an image or a folder only.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

MAX_READ_BYTES = 50 << 20
MAX_TEXT_CHARS = 120_000
MAX_LISTED = 40
MAX_WALKED = 4000
PDF_MAX_PAGES = 80

# Opening these runs code, whatever the user's file associations say.
RUNS_CODE = {
    ".desktop", ".sh", ".bash", ".zsh", ".run", ".appimage", ".bin", ".exe", ".msi", ".bat", ".cmd",
    ".ps1", ".vbs", ".vbe", ".wsf", ".scr", ".com", ".lnk", ".jar", ".deb", ".rpm", ".py", ".pl",
    ".rb", ".reg", ".hta", ".cpl", ".msix", ".appx", ".flatpakref", ".snap", ".service",
}  # fmt: skip
TEXT = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".log", ".ini", ".yaml", ".yml",
    ".toml", ".srt", ".vtt", ".tex", ".rtf", ".py", ".js", ".ts", ".css", ".sql", ".sh",
}  # fmt: skip
# What freefall_write may create: plain text and data only, never something
# a double click would run or a browser would execute.
WRITABLE = {".txt", ".md", ".csv", ".tsv", ".json"}
MAX_WRITE_CHARS = 400_000
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# XDG user dirs (~/.config/user-dirs.dirs) by the name Claude passes.
FOLDER_KEYS = {
    "downloads": "XDG_DOWNLOAD_DIR",
    "desktop": "XDG_DESKTOP_DIR",
    "documents": "XDG_DOCUMENTS_DIR",
    "pictures": "XDG_PICTURES_DIR",
    "music": "XDG_MUSIC_DIR",
    "videos": "XDG_VIDEOS_DIR",
}
FOLDER_FALLBACK = {
    "downloads": ["Downloads", "Transferências", "Baixados"],
    "desktop": ["Desktop", "Área de Trabalho", "Área de trabalho"],
    "documents": ["Documents", "Documentos"],
    "pictures": ["Pictures", "Imagens"],
    "music": ["Music", "Música"],
    "videos": ["Videos", "Vídeos"],
}


def parse_user_dirs(text: str, home: Path) -> dict[str, Path]:
    """`XDG_DOWNLOAD_DIR="$HOME/Transferências"` lines -> {"XDG_DOWNLOAD_DIR": path}."""
    out = {}
    for line in text.splitlines():
        m = re.match(r'\s*(XDG_[A-Z]+_DIR)\s*=\s*"(.*)"\s*$', line)
        if not m:
            continue
        value = m.group(2).replace("$HOME", str(home))
        if not value.startswith("/"):
            value = str(home / value)
        out[m.group(1)] = Path(value)
    return out


@dataclass
class Files:
    home: Path
    platform: str = sys.platform
    launcher: Callable[[list[str]], None] | None = None
    which: Callable[[str], str | None] = shutil.which

    @classmethod
    def for_user(cls) -> Files:
        return cls(Path.home())

    # --- where ------------------------------------------------------------

    def folder(self, name: str) -> Path:
        """A named folder (downloads, desktop, documents, pictures, music,
        videos, home) or a path inside the home folder."""
        key = name.strip().lower()
        if key in ("home", "~", "pasta pessoal", "inicio", "início"):
            return self.home
        if key in FOLDER_KEYS:
            dirs = {}
            cfg = self.home / ".config" / "user-dirs.dirs"
            if self.platform == "linux" and cfg.is_file():
                dirs = parse_user_dirs(cfg.read_text(encoding="utf-8", errors="replace"), self.home)
            found = dirs.get(FOLDER_KEYS[key])
            if found and found.is_dir():
                return found
            for sub in FOLDER_FALLBACK[key]:
                if (self.home / sub).is_dir():
                    return self.home / sub
            raise ValueError(f"there is no {key} folder in the home folder")
        return self.inside(name)

    def inside(self, raw: str) -> Path:
        """`raw` as a real path inside the home folder, not in a hidden
        folder. Anything else is refused."""
        p = Path(os.path.expanduser(raw.strip()))
        if not p.is_absolute():
            p = self.home / p
        try:
            real = p.resolve(strict=False)
            rel = real.relative_to(self.home.resolve())
        except (OSError, ValueError):
            raise ValueError("only files in the user's home folder can be used") from None
        if any(part.startswith(".") for part in rel.parts):
            raise ValueError("hidden folders and files (names starting with a dot) are not reachable")
        if self.platform == "win32" and rel.parts and rel.parts[0].casefold() == "appdata":
            raise ValueError("program data (AppData) is not reachable")
        return real

    # --- list -------------------------------------------------------------

    def recent(self, folder: str = "downloads", query: str | None = None, limit: int = 20) -> dict:
        base = self.folder(folder)
        if not base.is_dir():
            raise ValueError(f"{base} is not a folder")
        q = (query or "").casefold()
        found = []
        walked = 0
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            depth = len(Path(root).relative_to(base).parts)
            if depth >= 2:
                dirs[:] = []
            for f in files:
                walked += 1
                if walked > MAX_WALKED or f.startswith(".") or f.endswith((".part", ".crdownload", ".tmp")):
                    continue
                if q and q not in f.casefold():
                    continue
                p = Path(root) / f
                try:
                    st = p.stat()
                except OSError:
                    continue
                found.append((st.st_mtime, p, st.st_size))
        found.sort(key=lambda t: t[0], reverse=True)
        limit = max(1, min(limit, MAX_LISTED))
        from datetime import datetime

        return dict(
            folder=str(base),
            files=[
                dict(
                    name=p.name,
                    path=str(p),
                    size_kb=round(size / 1024, 1),
                    modified=datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                )
                for mtime, p, size in found[:limit]
            ],
            more=max(0, len(found) - limit),
        )

    # --- read -------------------------------------------------------------

    def read(self, raw: str, pages: str | None = None) -> dict:
        """The file's content for the conversation: {"kind": "text", "text"}
        or {"kind": "image", "jpeg": bytes} or {"kind": "pdf", "data": bytes}
        when no text can be pulled out of a PDF here."""
        p = self.inside(raw)
        if not p.is_file():
            raise ValueError(f"{p} is not a file")
        size = p.stat().st_size
        if size > MAX_READ_BYTES:
            raise ValueError(f"{p.name} is {size >> 20} MB: too big to read (limit {MAX_READ_BYTES >> 20} MB)")
        ext = p.suffix.lower()
        if ext == ".pdf":
            text = self._pdf_text(p, pages)
            if text is not None:
                return dict(kind="text", name=p.name, text=_cut(text), format="pdf")
            return dict(kind="pdf", name=p.name, data=p.read_bytes())
        if ext in IMAGES:
            return dict(kind="image", name=p.name, jpeg=_jpeg(p))
        if ext in (".docx", ".odt", ".pptx", ".odp", ".xlsx", ".ods"):
            return dict(kind="text", name=p.name, text=_cut(_office_text(p)), format=ext[1:])
        if ext in TEXT or _looks_like_text(p):
            return dict(kind="text", name=p.name, text=_cut(p.read_text(encoding="utf-8", errors="replace")))
        raise ValueError(
            f"{p.name}: this kind of file cannot be read here (PDF, text, office documents and images can)"
        )

    def _pdf_text(self, p: Path, pages: str | None) -> str | None:
        first, last = _page_range(pages)
        tool = self.which("pdftotext")
        if tool:
            argv = [tool, "-layout", "-enc", "UTF-8", "-f", str(first), "-l", str(last), str(p), "-"]
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
            if done.returncode == 0:
                text = done.stdout.decode("utf-8", "replace")
                if text.strip():
                    return text
        try:
            from pypdf import PdfReader  # optional
        except ImportError:
            return None
        reader = PdfReader(str(p))
        chunks = []
        for i in range(first - 1, min(last, len(reader.pages))):
            chunks.append(reader.pages[i].extract_text() or "")
        text = "\n\f".join(chunks)
        return text if text.strip() else None

    # --- write ------------------------------------------------------------

    def write(self, raw: str, text: str) -> dict:
        """Save `text` as a new text file in the home folder. A bare file
        name goes to the documents folder. An existing file is never
        replaced: the new one gets a free name ("notas (2).txt")."""
        raw = raw.strip()
        if not raw:
            raise ValueError("give a file name, such as notas.txt")
        if not isinstance(text, str) or not text:
            raise ValueError("there is no text to save")
        if len(text) > MAX_WRITE_CHARS:
            raise ValueError(f"the text is too long to save here (limit {MAX_WRITE_CHARS} characters)")
        if "/" not in raw and "\\" not in raw and not raw.startswith("~"):
            try:
                p = self.inside(str(self.folder("documents") / raw))
            except ValueError:
                p = self.inside(raw)
        else:
            p = self.inside(raw)
        if not p.suffix:
            p = p.with_name(p.name + ".txt")
        if p.suffix.lower() not in WRITABLE:
            kinds = ", ".join(sorted(WRITABLE))
            raise ValueError(f"only text files can be saved here ({kinds}), not {p.suffix}")
        if not p.parent.is_dir():
            raise ValueError(f"the folder {p.parent} does not exist")
        stem, n, target = p.stem, 1, p
        while True:
            try:
                # "x": never over a file that is already there.
                with open(target, "x", encoding="utf-8", newline="\n") as f:
                    f.write(text if text.endswith("\n") else text + "\n")
                break
            except FileExistsError:
                n += 1
                if n > 99:
                    raise ValueError(f"too many files named like {p.name}") from None
                target = p.with_name(f"{stem} ({n}){p.suffix}")
        out = dict(saved=str(target), chars=len(text))
        if target != p:
            out["note"] = f"{p.name} already exists and was left as it is"
        return out

    # --- open -------------------------------------------------------------

    def open(self, target: str) -> dict:
        """Open a web link (http/https) in the default browser, or a file or
        folder of the home folder in its default app."""
        target = target.strip()
        url = urlparse(target)
        if url.scheme in ("http", "https"):
            if not url.netloc:
                raise ValueError("not a web address")
            self._launch(target)
            return dict(opened=target, kind="link")
        if url.scheme and len(url.scheme) > 1 and url.scheme != "file":
            raise ValueError("only http and https links, files and folders can be opened")
        if url.scheme == "file":
            target = url.path
        p = self.inside(target)
        if not p.exists():
            raise ValueError(f"{p} does not exist")
        if p.is_file():
            ext = p.suffix.lower()
            if ext in RUNS_CODE:
                raise ValueError(f"{p.name} is a program or script: Freefall does not run programs")
            if os.access(p, os.X_OK) and ext not in TEXT | IMAGES | {".pdf"} and self.platform != "win32":
                raise ValueError(f"{p.name} is marked as a program: Freefall does not run programs")
        self._launch(str(p))
        return dict(opened=str(p), kind="folder" if p.is_dir() else "file")

    def _launch(self, what: str) -> None:
        if self.platform == "win32":
            argv = ["explorer.exe", what]
        elif self.which("xdg-open"):
            argv = ["xdg-open", what]
        elif self.which("gio"):
            argv = ["gio", "open", what]
        else:
            raise RuntimeError("cannot open links or files: xdg-open is not installed")
        (self.launcher or _detach)(argv)


def _detach(argv: list[str]) -> None:
    kw: dict = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    subprocess.Popen(argv, **kw)


def _page_range(pages: str | None) -> tuple[int, int]:
    """ "3" -> (3, 3); "2-5" -> (2, 5); none -> the first PDF_MAX_PAGES."""
    if not pages:
        return 1, PDF_MAX_PAGES
    m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", pages)
    if not m:
        raise ValueError('pages: a page ("3") or a range ("2-5")')
    first = max(1, int(m.group(1)))
    last = int(m.group(2) or first)
    if last < first:
        raise ValueError("pages: the range ends before it starts")
    return first, min(last, first + PDF_MAX_PAGES - 1)


def _cut(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n\n[... cut: {len(text) - MAX_TEXT_CHARS} more characters; ask for pages]"


def _looks_like_text(p: Path) -> bool:
    try:
        head = p.read_bytes()[:4096]
    except OSError:
        return False
    if b"\0" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _office_text(p: Path) -> str:
    """Text of an Office Open XML or OpenDocument file, paragraphs on lines."""
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        if "content.xml" in names:  # OpenDocument
            parts = ["content.xml"]
        elif "word/document.xml" in names:
            parts = ["word/document.xml"]
        else:
            parts = sorted(n for n in names if re.match(r"(ppt/slides/slide\d+|xl/sharedStrings)\.xml$", n))
        chunks = []
        for name in parts:
            xml = z.read(name).decode("utf-8", "replace")
            xml = re.sub(r"</(w:p|text:p|text:h|a:p|si)>", "\n", xml)
            xml = re.sub(r"<(w:tab|text:tab)/>", "\t", xml)
            text = re.sub(r"<[^>]+>", "", xml)
            chunks.append(_unescape(text))
    return "\n".join(chunks).strip()


def _unescape(text: str) -> str:
    import html

    return html.unescape(text)


def _jpeg(p: Path, longest: int = 1568) -> bytes:
    from io import BytesIO

    from PIL import Image

    with Image.open(p) as im:
        im = im.convert("RGB")
        im.thumbnail((longest, longest))
        buf = BytesIO()
        im.save(buf, "JPEG", quality=85)
        return buf.getvalue()
