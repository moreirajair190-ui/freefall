"""Shortcuts that save Claude many clicks: open a link or a file in the app
the user's system picks, find recent files (the PDF just downloaded), and
read a file into the conversation.

Only the user's own home folder is reachable, never a hidden folder in it
(.ssh, .config, browser profiles), and nothing that runs as a program is
opened: a link, a document, an image or a folder only.
"""

from __future__ import annotations

import html.parser
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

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
MAX_PAGE_BYTES = 4 << 20
PAGE_TIMEOUT_S = 20
PAGE_REDIRECTS = 5
# A page with less text than this was probably drawn by scripts.
PAGE_THIN_CHARS = 200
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

    # --- web pages --------------------------------------------------------

    def read_url(self, url: str, fetch: Callable[[str], tuple[str, str, bytes]] | None = None) -> dict:
        """The whole text of a public web page (or the text of a PDF or text
        file at a link) in one go: headings, paragraphs, lists and links,
        without scripts or styling. Nothing of the user's browser is used:
        no cookies, no login."""
        final, kind, body = (fetch or fetch_public)(url.strip())
        name = urlparse(final).netloc
        if "pdf" in kind or final.lower().split("?")[0].endswith(".pdf"):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                pdf = Path(tmp) / "page.pdf"
                pdf.write_bytes(body)
                text = self._pdf_text(pdf, None)
            if text is None:
                raise ValueError("this PDF has no text that can be pulled out here: freefall_open shows it")
            return dict(kind="text", name=name, text=_cut(text), format="pdf", url=final)
        if not any(k in kind for k in ("html", "text", "json", "xml")) and kind:
            raise ValueError(f"this link is a {kind} file, not a page with text: freefall_open shows it")
        raw = body.decode(_charset(kind, body), "replace")
        if "html" in kind or "<html" in raw[:2000].lower():
            title, text = page_text(raw, final)
        else:
            title, text = "", raw
        out = dict(kind="text", name=title or name, text=_cut(text), format="web", url=final)
        if len(text.strip()) < PAGE_THIN_CHARS:
            out["note"] = (
                "this page came with almost no text: it is probably drawn by scripts or needs a login. "
                "Open it with freefall_open and look at the screen, or use the browser's own tools."
            )
        return out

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


def check_public(host: str, resolve=socket.getaddrinfo) -> None:
    """Refuse a host that is, or resolves to, this computer or its local
    network: a page must not be a way to reach the router, a printer or a
    service that only listens here."""
    if not host:
        raise ValueError("not a web address")
    try:
        found = {info[4][0] for info in resolve(host, None)}
    except OSError:
        raise ValueError(f"{host} was not found") from None
    for address in found:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            raise ValueError("only pages on the public internet can be read, not this computer or its network")


def fetch_public(url: str) -> tuple[str, str, bytes]:
    """GET a public http(s) page: (final address, content type, body). Every
    redirect is checked like the first address; at most MAX_PAGE_BYTES."""
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(PAGE_REDIRECTS + 1):
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("only http and https links can be read")
        if parts.username or parts.password:
            raise ValueError("links with a user name or password in them are not read")
        check_public(parts.hostname)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) FreefallParaClaude/1.0",
                "Accept": "text/html,application/xhtml+xml,application/pdf,text/plain;q=0.9,*/*;q=0.5",
                "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.7",
            },
        )
        try:
            with opener.open(request, timeout=PAGE_TIMEOUT_S) as reply:
                body = reply.read(MAX_PAGE_BYTES + 1)
                if len(body) > MAX_PAGE_BYTES:
                    raise ValueError(f"this page is too big to read here (limit {MAX_PAGE_BYTES >> 20} MB)")
                return url, (reply.headers.get("Content-Type") or "").lower(), body
        except urllib.error.HTTPError as exc:
            target = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
            if not target:
                raise ValueError(f"the site answered {exc.code} for this page") from None
            url = urljoin(url, target)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ValueError(f"the page could not be reached: {getattr(exc, 'reason', exc)}") from None
    raise ValueError("this link redirects too many times")


def _charset(kind: str, body: bytes) -> str:
    m = re.search(r"charset=([\w-]+)", kind) or re.search(
        r'charset=["\']?([\w-]+)', body[:2048].decode("ascii", "replace")
    )
    name = m.group(1) if m else "utf-8"
    try:
        "".encode(name)
        return name
    except LookupError:
        return "utf-8"


class _PageText(html.parser.HTMLParser):
    """HTML to plain reading text: headings as "# ", list items as "- ",
    links as [text](address); scripts, styles and hidden parts dropped."""

    SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "canvas", "object"}
    BLOCK = {
        "p", "div", "section", "article", "header", "footer", "main", "nav", "aside", "ul", "ol", "table",
        "tr", "form", "blockquote", "pre", "figure", "figcaption", "details", "summary", "dl", "dt", "dd",
        "address", "fieldset", "hr", "br",
    }  # fmt: skip

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.out: list[str] = []
        self.skip = 0
        self.title = ""
        self.in_title = False
        self.link: str | None = None
        self.link_at = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        # Hidden parts are dropped, but only for tags that are always closed:
        # a <p hidden> or <li hidden> may have no end tag to stop at.
        closed = tag not in ("p", "li", "td", "th", "tr", "dt", "dd", "option")
        if tag in self.SKIP or (closed and ("hidden" in a or a.get("aria-hidden") == "true")):
            if tag not in ("br", "hr", "img", "input", "meta", "link"):
                self.skip += 1
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "a" and a.get("href") and not a["href"].startswith(("#", "javascript:")):
            self.link, self.link_at = urljoin(self.base, a["href"]), len(self.out)
            self.out.append("[")
        elif tag == "img" and a.get("alt"):
            self.out.append(f"[imagem: {a['alt'].strip()}] ")
        elif (
            tag == "input" and a.get("type") not in ("hidden", "password") and (a.get("placeholder") or a.get("value"))
        ):
            self.out.append(f"[campo: {(a.get('placeholder') or a.get('value')).strip()}] ")

    def handle_endtag(self, tag):
        if self.skip:
            if tag not in ("br", "hr", "img", "input", "meta", "link"):
                self.skip -= 1
            return
        if tag == "title":
            self.in_title = False
        elif tag == "a" and self.link is not None:
            label = "".join(self.out[self.link_at + 1 :]).strip()
            del self.out[self.link_at :]
            if label:
                self.out.append(f"[{' '.join(label.split())}]({self.link}) ")
            self.link = None
        elif tag in self.BLOCK or tag in ("h1", "h2", "h3", "h4", "h5", "h6", "li"):
            self.out.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def page_text(source: str, base: str) -> tuple[str, str]:
    """(title, text) of an HTML page."""
    parser = _PageText(base)
    try:
        parser.feed(source)
        parser.close()
    except Exception:  # broken markup: keep what was read
        pass
    text = "".join(parser.out).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    return " ".join(parser.title.split()), "\n".join(kept).strip()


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
