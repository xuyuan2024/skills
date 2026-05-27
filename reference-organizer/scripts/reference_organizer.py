#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_EXCLUDE_GLOBS = [
    "codex_review/**",
    "**/review.pdf",
    "**/*_review.pdf",
]

REQUIRED_COLUMNS = [
    "id",
    "relpath",
    "rel_dir",
    "filename",
    "title",
    "read",
    "recorded",
    "checked",
    "math_ocr",
    "compile_ok",
    "last_updated",
]


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "y", "t"}


def _posix_relpath(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_excluded(rel_posix: str, patterns: list[str]) -> bool:
    rel_posix = rel_posix.lstrip("./")
    for pattern in patterns:
        if fnmatch.fnmatch(rel_posix, pattern):
            return True
    return False


def _iter_pdf_paths(root: Path, exclude_globs: list[str]) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirpath_p = Path(dirpath)
        rel_dir = dirpath_p.relative_to(root).as_posix()
        if rel_dir == "codex_review" or rel_dir.startswith("codex_review/"):
            dirnames[:] = []
            continue

        dirnames[:] = [d for d in dirnames if d != "codex_review"]

        for filename in filenames:
            if not filename.lower().endswith(".pdf"):
                continue
            path = dirpath_p / filename
            rel_posix = _posix_relpath(root, path)
            if _is_excluded(rel_posix, exclude_globs):
                continue
            yield path


def _compute_quick_content_hash(path: Path, chunk_size: int = 1024 * 1024) -> str:
    stat = path.stat()
    size = stat.st_size
    hasher = hashlib.sha1()
    hasher.update(str(size).encode("utf-8"))
    with path.open("rb") as f:
        head = f.read(chunk_size)
        hasher.update(head)
        if size > chunk_size:
            try:
                f.seek(-chunk_size, os.SEEK_END)
            except OSError:
                f.seek(0)
            tail = f.read(chunk_size)
            hasher.update(tail)
    return hasher.hexdigest()


def _clean_title(value: str) -> str:
    value = "".join(ch for ch in value if ch.isprintable() or ch.isspace())
    value = re.sub(r"\s+", " ", value).strip()
    value = value.strip("-–—:：|")
    return value


def _guess_title_from_text(first_page_text: str) -> str | None:
    if not first_page_text.strip():
        return None

    lines = [_clean_title(line) for line in first_page_text.splitlines()]
    lines = [line for line in lines if line]

    stop_idx = None
    for i, line in enumerate(lines[:160]):
        if (
            re.search(r"\babstract\b", line, flags=re.IGNORECASE)
            or "摘要" in line
            or re.search(r"^key\s*words\b", line, flags=re.IGNORECASE)
            or re.search(r"^keywords\b", line, flags=re.IGNORECASE)
            or re.search(r"^\s*1\.?\s+introduction\b", line, flags=re.IGNORECASE)
        ):
            stop_idx = i
            break
    if stop_idx is not None:
        lines = lines[:stop_idx]

    discard_re = re.compile(
        r"("
        r"downloaded by|publisher|publication details|subscription information|terms and conditions|"
        r"may be used only|systematic downloading|robots|permissions?@|please scroll down|"
        r"does not warrant|does not warrant or guarantee|warrant or guarantee|guarantee|merchantability|"
        r"advertisement|endorsement|copyright\b|"
        r"to cite this article|"
        r"issn\b|eissn\b|\bvol\.|\bno\.|\bpp\.|\bdoi\b|"
        r"history\b|received\b|accepted\b"
        r")",
        flags=re.IGNORECASE,
    )

    def is_discard(line: str) -> bool:
        if not line:
            return True
        if discard_re.search(line):
            return True
        if "@" in line:
            return True
        ll = line.lower()
        if "http://" in ll or "https://" in ll:
            return True
        if re.search(r"\b(university|conference|proceedings)\b", line, flags=re.IGNORECASE):
            return True
        if re.search(r"\bdepartment of\b", line, flags=re.IGNORECASE):
            return True
        if re.search(r"\b(arxiv|doi)\b", line, flags=re.IGNORECASE):
            return True
        return False

    def score(line: str, idx: int) -> float:
        s = 0.0
        stripped = line.lstrip()
        if stripped:
            if stripped[0].isupper() or stripped[0].isdigit():
                s += 8.0
            elif stripped[0].islower():
                s -= 4.0

        words = [w.strip("[](){}<>.,;:!?'\"“”‘’") for w in line.split()]
        alpha_words = [w for w in words if w and any(ch.isalpha() for ch in w)]
        if alpha_words:
            titleish = sum(1 for w in alpha_words if w[0].isupper())
            ratio = titleish / max(1, len(alpha_words))
            s += ratio * 12.0

            # Penalize plain sentences / boilerplate.
            if len(alpha_words) >= 6 and ratio < 0.2:
                s -= 20.0
            if re.search(r"\b(is|are|was|were|be|been|being)\b", line, flags=re.IGNORECASE):
                s -= 4.0

        length = len(line)
        if 15 <= length <= 120:
            s += 4.0
        s += min(length, 120) / 10.0
        s -= line.count(",") * 1.5
        s -= line.count(";") * 2.0
        s -= line.count(".") * 2.0
        s -= line.count("|") * 2.0
        digit_ratio = sum(c.isdigit() for c in line) / max(1, length)
        s -= digit_ratio * 15.0
        s -= idx * 0.05
        return s

    candidates: list[tuple[int, str, float]] = []
    for idx, line in enumerate(lines[:120]):
        if len(line) < 8 or len(line) > 200:
            continue
        if is_discard(line):
            continue
        # Hard filter: obvious sentences/boilerplate
        if line and line[0].islower() and ("," in line or "." in line) and len(line) > 40:
            continue
        if line.endswith("."):
            continue
        words = [w.strip("[](){}<>.,;:!?'\"“”‘’") for w in line.split()]
        alpha_words = [w for w in words if w and any(ch.isalpha() for ch in w)]
        if alpha_words:
            titleish = sum(1 for w in alpha_words if w[0].isupper())
            ratio = titleish / max(1, len(alpha_words))
            if len(alpha_words) >= 6 and ratio < 0.2:
                continue
        candidates.append((idx, line, score(line, idx)))

    if not candidates:
        return None

    best_idx, best_line, _ = max(candidates, key=lambda t: t[2])

    # Try to merge multi-line titles (common in publisher PDFs).
    continuation_prefixes = {"to", "and", "with", "for", "in", "on", "of", "the", "a", "an"}
    continuation_suffixes = {"and", "with", "for", "in", "on", "of", "to"}

    parts: list[str] = [best_line]

    def looks_like_person_name(line: str) -> bool:
        words = [w for w in line.split() if w]
        if not (2 <= len(words) <= 4):
            return False
        if any(w.lower() in continuation_prefixes for w in words):
            return False
        if any(not w[0].isupper() for w in words if w):
            return False
        # Require at least 2 alphabetic words to avoid short acronyms.
        alpha_words = [w for w in words if any(ch.isalpha() for ch in w)]
        return len(alpha_words) >= 2

    for off in (1, 2):
        if best_idx + off >= len(lines):
            break
        nxt = lines[best_idx + off]
        if not nxt or is_discard(nxt):
            break
        if len(nxt) > 80:
            break
        if nxt.endswith("."):
            break
        if nxt.count(";") > 0 or nxt.count(",") > 1:
            break

        prev_last = parts[-1].split()[-1].strip("-–—:：|").lower() if parts[-1].split() else ""
        next_first = nxt.split()[0].strip("-–—:：|").lower() if nxt.split() else ""

        join_ok = False
        if prev_last in continuation_suffixes:
            join_ok = True
        elif next_first in continuation_prefixes:
            join_ok = True
        elif off == 1 and len(nxt) <= 40 and (nxt[0].isupper() or nxt[0].isdigit()) and not looks_like_person_name(nxt):
            join_ok = True

        if not join_ok:
            break

        if parts[-1].endswith("-"):
            parts[-1] = parts[-1][:-1] + nxt
        else:
            parts.append(nxt)

    merged = _clean_title(" ".join(parts))
    return merged or None


def _extract_title(path: Path) -> str:
    title = None

    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(path))
        meta = getattr(reader, "metadata", None)
        if meta is not None:
            raw = getattr(meta, "title", None) or meta.get("/Title") if hasattr(meta, "get") else None
            if isinstance(raw, str) and raw.strip():
                cleaned = _clean_title(raw)
                if cleaned and cleaned.lower() not in {"untitled", "title"}:
                    title = cleaned

        if title is None and reader.pages:
            first_text = reader.pages[0].extract_text() or ""
            title = _guess_title_from_text(first_text)
    except Exception:
        title = None

    if title is None:
        try:
            import fitz  # type: ignore

            doc = fitz.open(str(path))
            if doc.page_count > 0:
                first_text = doc.load_page(0).get_text("text") or ""
                title = _guess_title_from_text(first_text)
            doc.close()
        except Exception:
            title = None

    if title is None:
        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            cmds = [
                [pdftotext, "-f", "1", "-l", "1", "-enc", "UTF-8", "-layout", str(path), "-"],
                [pdftotext, "-f", "1", "-l", "1", "-layout", str(path), "-"],
            ]
            for cmd in cmds:
                try:
                    p = subprocess.run(cmd, text=True, capture_output=True)
                except Exception:
                    continue
                if p.returncode != 0:
                    continue
                candidate = _guess_title_from_text(p.stdout or "")
                if candidate:
                    title = candidate
                    break

    if title is None:
        gs = shutil.which("gs")
        if gs:
            cmd = [
                gs,
                "-q",
                "-dSAFER",
                "-dBATCH",
                "-dNOPAUSE",
                "-sDEVICE=txtwrite",
                "-dFirstPage=1",
                "-dLastPage=1",
                "-sOutputFile=-",
                str(path),
            ]
            try:
                p = subprocess.run(cmd, text=True, capture_output=True)
            except Exception:
                p = None
            if p and p.returncode == 0:
                candidate = _guess_title_from_text(p.stdout or "")
                if candidate:
                    title = candidate

    if title is None:
        title = path.stem

    return _clean_title(title) or path.stem


def _shorten_heading(text: str, max_chars: int = 60) -> str:
    text = _clean_title(text)
    if not text:
        return text

    # Remove bracketed clutter (often metadata, venues, etc.) for TOC/header safety.
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = re.sub(r"\([^)]*\)", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("[", "").replace("]", "")

    if len(text) <= max_chars:
        return text

    lowered = text.lower()
    for token in [" with application to ", " with applications to ", " with application in "]:
        if token in lowered:
            left = text[: lowered.index(token)].strip()
            if 12 <= len(left) <= max_chars:
                return left

    for sep in [":", " - ", " – ", " — ", "—", "–", "："]:
        if sep in text:
            left = text.split(sep, 1)[0].strip()
            if 12 <= len(left) <= max_chars:
                return left

    words = text.split()
    if len(words) > 10:
        candidate = " ".join(words[:10]).strip()
        if 12 <= len(candidate) <= max_chars:
            return candidate + "..."

    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def _rel_dir_for(relpath_posix: str, max_depth: int) -> str:
    parts = [p for p in relpath_posix.split("/")[:-1] if p and p != "."]
    if not parts:
        return "."
    if max_depth <= 0:
        return "."
    return "/".join(parts[:max_depth])


@dataclass(frozen=True)
class Library:
    columns: list[str]
    rows: list[dict[str, str]]


def _load_library(csv_path: Path) -> Library:
    if not csv_path.exists():
        return Library(columns=REQUIRED_COLUMNS[:], rows=[])

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        columns = reader.fieldnames[:] if reader.fieldnames else []
        rows = [dict(r) for r in reader]

    for col in REQUIRED_COLUMNS:
        if col not in columns:
            columns.append(col)
    return Library(columns=columns, rows=rows)


def _write_library(csv_path: Path, lib: Library) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=lib.columns)
        writer.writeheader()
        for row in lib.rows:
            out = {k: row.get(k, "") for k in lib.columns}
            writer.writerow(out)


def _ensure_codex_review(root: Path) -> None:
    cr = root / "codex_review"
    (cr / "papers").mkdir(parents=True, exist_ok=True)
    (cr / "extracts").mkdir(parents=True, exist_ok=True)
    (cr / "figures").mkdir(parents=True, exist_ok=True)


def _skill_assets_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "assets"


def cmd_init(root: Path, force: bool, force_review: bool) -> None:
    _ensure_codex_review(root)
    cr = root / "codex_review"
    assets = _skill_assets_dir()

    def copy_asset(name: str, dest: Path, overwrite: bool) -> None:
        src = assets / name
        if not src.exists():
            raise SystemExit(f"Missing asset in skill: {src}")
        if dest.exists() and not overwrite:
            return
        shutil.copyfile(src, dest)

    copy_asset("topic.yaml", cr / "topic.yaml", overwrite=force)
    copy_asset("topic.tex", cr / "topic.tex", overwrite=force)
    copy_asset("review.tex", cr / "review.tex", overwrite=force or force_review)

    index_tex = cr / "papers" / "index.tex"
    if (not index_tex.exists()) or force:
        index_tex.write_text("% Auto-generated; see scripts/reference_organizer.py index\n", encoding="utf-8")

    library_csv = cr / "library.csv"
    if not library_csv.exists():
        _write_library(library_csv, Library(columns=REQUIRED_COLUMNS[:], rows=[]))

    print(f"Initialized: {cr}")


def cmd_scan(
    root: Path,
    exclude_globs: list[str],
    max_depth: int,
    hash_mode: str,
    refresh_titles: bool,
) -> None:
    cr = root / "codex_review"
    if not cr.exists():
        raise SystemExit("codex_review/ not found. Run: init --root <dir>")

    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    by_relpath: dict[str, int] = {}
    by_id: dict[str, list[int]] = {}
    for i, row in enumerate(lib.rows):
        relpath = (row.get("relpath") or "").strip()
        if relpath:
            by_relpath[relpath] = i
        rid = (row.get("id") or "").strip()
        if rid:
            by_id.setdefault(rid, []).append(i)

    def compute_id(pdf_path: Path) -> str:
        if hash_mode == "full":
            hasher = hashlib.sha1()
            with pdf_path.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    hasher.update(chunk)
            return hasher.hexdigest()
        return _compute_quick_content_hash(pdf_path)

    discovered = 0
    added = 0
    updated = 0

    for pdf_path in _iter_pdf_paths(root, exclude_globs):
        discovered += 1
        relpath = _posix_relpath(root, pdf_path)
        filename = pdf_path.name
        file_id = compute_id(pdf_path)
        rel_dir = _rel_dir_for(relpath, max_depth=max_depth)

        row_idx = None
        if relpath in by_relpath:
            row_idx = by_relpath[relpath]
        elif file_id in by_id and len(by_id[file_id]) == 1:
            row_idx = by_id[file_id][0]

        if row_idx is None:
            title = _extract_title(pdf_path)
            row = {c: "" for c in lib.columns}
            row.update(
                {
                    "id": file_id,
                    "relpath": relpath,
                    "rel_dir": rel_dir,
                    "filename": filename,
                    "title": title,
                    "read": "0",
                    "recorded": "0",
                    "checked": "0",
                    "math_ocr": "1",
                    "compile_ok": "0",
                    "last_updated": _now_iso(),
                }
            )
            lib.rows.append(row)
            added += 1
            by_relpath[relpath] = len(lib.rows) - 1
            by_id.setdefault(file_id, []).append(len(lib.rows) - 1)
            continue

        row = lib.rows[row_idx]
        changed = False
        if row.get("id", "") != file_id:
            row["id"] = file_id
            changed = True
        if row.get("relpath", "") != relpath:
            row["relpath"] = relpath
            changed = True
        if row.get("rel_dir", "") != rel_dir:
            row["rel_dir"] = rel_dir
            changed = True
        if row.get("filename", "") != filename:
            row["filename"] = filename
            changed = True
        if refresh_titles or not (row.get("title") or "").strip():
            row["title"] = _extract_title(pdf_path)
            changed = True
        if not (row.get("math_ocr") or "").strip():
            row["math_ocr"] = "1"
            changed = True
        if changed:
            row["last_updated"] = _now_iso()
            updated += 1

    lib.rows.sort(key=lambda r: (r.get("rel_dir", ""), r.get("relpath", "")))
    _write_library(library_csv, lib)

    print(
        f"Scan complete. discovered={discovered} added={added} updated={updated} total={len(lib.rows)} -> {library_csv}"
    )


def cmd_next(root: Path, stage: str, all_rows: bool, limit: int) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    def needs(row: dict[str, str], field: str) -> bool:
        return not _truthy(row.get(field))

    stage_fields = {
        "read": "read",
        "record": "recorded",
        "check": "checked",
        "any": None,
    }
    if stage not in stage_fields:
        raise SystemExit(f"Unknown stage: {stage}. Use: read|record|check|any")

    target_field = stage_fields[stage]

    rows = sorted(lib.rows, key=lambda r: (r.get("rel_dir", ""), r.get("relpath", "")))
    candidates = []
    for row in rows:
        if target_field is None:
            if needs(row, "read") or needs(row, "recorded") or needs(row, "checked"):
                candidates.append(row)
        else:
            if needs(row, target_field):
                candidates.append(row)

    if not candidates:
        print("All done.")
        return

    if not all_rows:
        _print_next(candidates[0])
        return

    if limit > 0:
        candidates = candidates[:limit]
    for row in candidates:
        _print_next(row)


def cmd_mark(
    root: Path,
    paper_id: str,
    relpath: str | None,
    read: str | None,
    recorded: str | None,
    checked: str | None,
    math_ocr: str | None,
    compile_ok: str | None,
) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    updates = {
        "read": read,
        "recorded": recorded,
        "checked": checked,
        "math_ocr": math_ocr,
        "compile_ok": compile_ok,
    }
    updates = {k: v for k, v in updates.items() if v is not None}
    if not updates:
        raise SystemExit("No fields to update. Provide at least one of: --read/--recorded/--checked/--math-ocr/--compile-ok")

    matches = []
    for row in lib.rows:
        if (row.get("id") or "").strip() != paper_id:
            continue
        if relpath and (row.get("relpath") or "").strip() != relpath:
            continue
        matches.append(row)

    if not matches:
        raise SystemExit(f"No entry found for id={paper_id} relpath={relpath or ''}")
    if relpath and len(matches) > 1:
        raise SystemExit(f"Multiple entries share id={paper_id} and relpath={relpath}; CSV may be corrupted.")

    changed = 0
    for row in matches:
        row_changed = False
        for k, v in updates.items():
            if (row.get(k) or "").strip() != v:
                row[k] = v
                row_changed = True
        if row_changed:
            row["last_updated"] = _now_iso()
            changed += 1

    if changed:
        _write_library(library_csv, lib)
    print(f"Marked: rows={changed} -> {library_csv}")


def cmd_show(root: Path, paper_id: str, relpath: str | None, page: int) -> None:
    cr = root / "codex_review"
    extract_path = cr / "extracts" / f"{paper_id}.txt"
    if not extract_path.exists():
        cmd_extract(root, paper_id=paper_id, relpath=relpath, overwrite=False)
    if not extract_path.exists():
        raise SystemExit(f"Extract not found: {extract_path}")

    marker = re.compile(r"^=== page (\d+) ===\s*$")
    found = False
    buf: list[str] = []
    with extract_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = marker.match(line)
            if m:
                n = int(m.group(1))
                if found:
                    break
                found = n == page
                continue
            if found:
                buf.append(line)

    if not found:
        raise SystemExit(f"Page not found in extract: id={paper_id} page={page} ({extract_path})")

    text = "".join(buf).rstrip()
    if text:
        print(text)
    else:
        print("(empty page text)")


def _print_next(row: dict[str, str]) -> None:
    out = {
        "id": row.get("id", ""),
        "relpath": row.get("relpath", ""),
        "title": row.get("title", ""),
        "rel_dir": row.get("rel_dir", ""),
        "read": row.get("read", ""),
        "recorded": row.get("recorded", ""),
        "checked": row.get("checked", ""),
        "math_ocr": row.get("math_ocr", ""),
    }
    print(out)


def _extract_pages_text(pdf_path: Path) -> tuple[list[str], str]:
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(pdf_path))
        pages: list[str] = []
        for i in range(doc.page_count):
            pages.append(doc.load_page(i).get_text("text") or "")
        doc.close()
        return pages, "pymupdf"
    except Exception:
        pass

    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(pdf_path))
        pages = []
        for page in reader.pages:
            pages.append(page.extract_text() or "")
        return pages, "pypdf"
    except Exception:
        pass

    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        cmds = [
            [pdftotext, "-enc", "UTF-8", "-layout", str(pdf_path), "-"],
            [pdftotext, "-layout", str(pdf_path), "-"],
        ]
        for cmd in cmds:
            try:
                p = subprocess.run(cmd, text=True, capture_output=True)
            except Exception:
                continue
            if p.returncode != 0:
                continue
            raw = p.stdout or ""
            pages = [page.rstrip() for page in raw.split("\f")]
            while pages and not pages[-1].strip():
                pages.pop()
            if pages:
                return pages, "pdftotext"

    gs = shutil.which("gs")
    if gs:
        with tempfile.TemporaryDirectory(prefix="reference-organizer-txtwrite.") as tmpdir:
            out_pattern = str(Path(tmpdir) / "page-%04d.txt")
            cmd = [
                gs,
                "-q",
                "-dSAFER",
                "-dBATCH",
                "-dNOPAUSE",
                "-sDEVICE=txtwrite",
                f"-sOutputFile={out_pattern}",
                str(pdf_path),
            ]
            p = subprocess.run(cmd, text=True, capture_output=True)
            if p.returncode == 0:
                page_files = sorted(Path(tmpdir).glob("page-*.txt"))
                if page_files:
                    pages = [pf.read_text(encoding="utf-8", errors="replace") for pf in page_files]
                    return pages, "ghostscript-txtwrite"

    raise SystemExit(
        "No PDF text extractor available. Install `pymupdf` (recommended) or `pypdf`, or install `pdftotext`/`gs`."
    )


def cmd_extract(root: Path, paper_id: str, relpath: str | None, overwrite: bool) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    matches = []
    for row in lib.rows:
        if (row.get("id") or "").strip() != paper_id:
            continue
        if relpath and (row.get("relpath") or "").strip() != relpath:
            continue
        matches.append(row)

    if not matches:
        raise SystemExit(f"No entry found for id={paper_id} relpath={relpath or ''}")
    if len(matches) > 1:
        raise SystemExit(f"Multiple entries share id={paper_id}; rerun with --relpath to disambiguate.")

    row = matches[0]
    pdf_rel = (row.get("relpath") or "").strip()
    if not pdf_rel:
        raise SystemExit("Missing relpath in CSV row.")
    pdf_path = root / Path(pdf_rel)
    if not pdf_path.exists():
        raise SystemExit(f"PDF not found: {pdf_path}")

    out_path = cr / "extracts" / f"{paper_id}.txt"
    if out_path.exists() and not overwrite:
        print(f"Exists (skip): {out_path}")
        return

    pages, method = _extract_pages_text(pdf_path)
    header = [
        f"# id: {paper_id}",
        f"# relpath: {pdf_rel}",
        f"# title: {row.get('title', '').strip()}",
        f"# extracted_by: {method}",
        f"# extracted_at: {_now_iso()}",
        "",
    ]
    chunks = header[:]
    for i, text in enumerate(pages, start=1):
        chunks.append(f"=== page {i} ===")
        chunks.append(text.rstrip())
        chunks.append("")
    out_path.write_text("\n".join(chunks).rstrip() + "\n", encoding="utf-8")

    print(f"Wrote: {out_path} (pages={len(pages)} via {method})")


def _generate_index_tex(root: Path, include_unrecorded: bool = False) -> Path:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    papers_dir = cr / "papers"
    papers_dir.mkdir(parents=True, exist_ok=True)
    index_path = papers_dir / "index.tex"

    def eligible(row: dict[str, str]) -> bool:
        if include_unrecorded:
            return True
        return _truthy(row.get("recorded"))

    rows = [r for r in lib.rows if eligible(r)]
    rows.sort(key=lambda r: (r.get("rel_dir", ""), r.get("relpath", "")))

    def relpath_dir_parts(row: dict[str, str]) -> list[str]:
        relpath = (row.get("relpath") or "").replace("\\", "/").strip().lstrip("./")
        parts = [p for p in relpath.split("/") if p]
        if len(parts) <= 1:
            return []
        return parts[:-1]

    lines: list[str] = ["% Auto-generated. Do not edit by hand.", ""]
    current_sec: str | None = None

    seen_ids: set[str] = set()

    for row in rows:
        paper_id = (row.get("id") or "").strip()
        if not paper_id:
            continue
        if paper_id in seen_ids:
            continue
        seen_ids.add(paper_id)
        paper_tex = papers_dir / f"{paper_id}.tex"
        if not paper_tex.exists():
            continue

        title = (row.get("title") or "").strip() or paper_id
        dir_parts = relpath_dir_parts(row)

        # 规则：
        # - 根目录 PDF：以论文标题作为 \section
        # - 子目录 PDF：以子目录名作为 \section，论文标题作为下一级（通常 \subsection）
        # - 更深目录：仍以第一层目录作为 \section；剩余目录折叠进论文标题，仍用 \subsection（保持最多两层章节）
        if not dir_parts:
            short = _shorten_heading(title, max_chars=60)
            if short and short != title:
                lines.append(f"\\section[{_tex_escape(short)}]{{{_tex_escape(title)}}}")
            else:
                lines.append(f"\\section{{{_tex_escape(title)}}}")
            lines.append("")
            lines.append(f"\\input{{papers/{paper_id}.tex}}")
            lines.append("")
            current_sec = None
            continue

        sec = dir_parts[0]
        subpath = "/".join(dir_parts[1:]) if len(dir_parts) > 1 else ""

        if sec != current_sec:
            lines.append(f"\\section{{{_tex_escape(sec)}}}")
            current_sec = sec
            lines.append("")

        subsection_title = f"{subpath} — {title}" if subpath else title
        subsection_short = _shorten_heading(title, max_chars=70)
        if subsection_short and subsection_short != subsection_title:
            lines.append(f"\\subsection[{_tex_escape(subsection_short)}]{{{_tex_escape(subsection_title)}}}")
        else:
            lines.append(f"\\subsection{{{_tex_escape(subsection_title)}}}")
        lines.append("")
        lines.append(f"\\input{{papers/{paper_id}.tex}}")
        lines.append("")

    index_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return index_path


def _tex_escape(text: str) -> str:
    return (
        text.replace("\\", r"\textbackslash{}")
        .replace("&", r"\&")
        .replace("%", r"\%")
        .replace("$", r"\$")
        .replace("#", r"\#")
        .replace("_", r"\_")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("~", r"\textasciitilde{}")
        .replace("^", r"\textasciicircum{}")
    )


def cmd_index(root: Path, include_unrecorded: bool) -> None:
    cr = root / "codex_review"
    if not cr.exists():
        raise SystemExit("codex_review/ not found. Run: init --root <dir>")
    index_path = _generate_index_tex(root, include_unrecorded=include_unrecorded)
    print(f"Wrote: {index_path}")


def cmd_compile(root: Path, include_unrecorded: bool) -> None:
    cr = root / "codex_review"
    review_tex = cr / "review.tex"
    if not review_tex.exists():
        raise SystemExit("Missing codex_review/review.tex. Run: init --root <dir>")

    _generate_index_tex(root, include_unrecorded=include_unrecorded)

    engine = shutil.which("xelatex")
    if not engine:
        raise SystemExit("xelatex not found in PATH.")

    def run_once() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [engine, "-interaction=nonstopmode", "-halt-on-error", review_tex.name],
            cwd=str(cr),
            text=True,
            capture_output=True,
        )

    p1 = run_once()
    if p1.returncode != 0:
        sys.stdout.write(p1.stdout)
        sys.stderr.write(p1.stderr)
        raise SystemExit("xelatex failed (pass 1). See output above.")

    p2 = run_once()
    if p2.returncode != 0:
        sys.stdout.write(p2.stdout)
        sys.stderr.write(p2.stderr)
        raise SystemExit("xelatex failed (pass 2). See output above.")

    print(f"Compiled OK: {cr / 'review.pdf'}")


def cmd_render(root: Path, paper_id: str, relpath: str | None, page: int, dpi: int, out: Path) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    matches = []
    for row in lib.rows:
        if (row.get("id") or "").strip() != paper_id:
            continue
        if relpath and (row.get("relpath") or "").strip() != relpath:
            continue
        matches.append(row)

    if not matches:
        raise SystemExit(f"No entry found for id={paper_id} relpath={relpath or ''}")
    if len(matches) > 1:
        raise SystemExit(f"Multiple entries share id={paper_id}; rerun with --relpath to disambiguate.")

    pdf_rel = (matches[0].get("relpath") or "").strip()
    pdf_path = root / Path(pdf_rel)
    if not pdf_path.exists():
        raise SystemExit(f"PDF not found: {pdf_path}")

    out.parent.mkdir(parents=True, exist_ok=True)

    try:
        import fitz  # type: ignore

        doc = fitz.open(str(pdf_path))
        if page < 1 or page > doc.page_count:
            doc.close()
            raise SystemExit(f"Invalid page: {page}. PDF has {doc.page_count} pages.")
        p = doc.load_page(page - 1)
        mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        pix = p.get_pixmap(matrix=mat, alpha=False)
        pix.save(str(out))
        doc.close()
        print(f"Wrote: {out}")
        return
    except Exception:
        pass

    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        pdftoppm = None

    if pdftoppm:
        tmp_prefix = out.with_suffix("")
        p = subprocess.run(
            [pdftoppm, "-f", str(page), "-l", str(page), "-r", str(dpi), "-png", str(pdf_path), str(tmp_prefix)],
            text=True,
            capture_output=True,
        )
        if p.returncode != 0:
            sys.stdout.write(p.stdout)
            sys.stderr.write(p.stderr)
            raise SystemExit("pdftoppm failed.")

        produced = out.parent / f"{tmp_prefix.name}-{page}.png"
        if not produced.exists():
            produced = out.parent / f"{tmp_prefix.name}-{page:02d}.png"
        if not produced.exists():
            raise SystemExit("pdftoppm succeeded but output file not found.")

        if produced != out:
            produced.replace(out)
        print(f"Wrote: {out}")
        return

    gs = shutil.which("gs")
    if not gs:
        raise SystemExit("Need `pymupdf`, `pdftoppm`, or `gs` to render pages.")

    p = subprocess.run(
        [
            gs,
            "-q",
            "-dSAFER",
            "-dBATCH",
            "-dNOPAUSE",
            f"-dFirstPage={page}",
            f"-dLastPage={page}",
            f"-r{dpi}",
            "-sDEVICE=pngalpha",
            f"-sOutputFile={out}",
            str(pdf_path),
        ],
        text=True,
        capture_output=True,
    )
    if p.returncode != 0:
        sys.stdout.write(p.stdout)
        sys.stderr.write(p.stderr)
        raise SystemExit("gs render failed.")

    if not out.exists():
        raise SystemExit("gs render succeeded but output file not found.")
    print(f"Wrote: {out}")


def cmd_paper(root: Path, paper_id: str, relpath: str | None, overwrite: bool) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    lib = _load_library(library_csv)

    matches = []
    for row in lib.rows:
        if (row.get("id") or "").strip() != paper_id:
            continue
        if relpath and (row.get("relpath") or "").strip() != relpath:
            continue
        matches.append(row)

    if not matches:
        raise SystemExit(f"No entry found for id={paper_id} relpath={relpath or ''}")
    if relpath and len(matches) > 1:
        raise SystemExit(f"Multiple entries share id={paper_id} and relpath={relpath}; CSV may be corrupted.")

    assets = _skill_assets_dir()
    template = assets / "paper.tex"
    if not template.exists():
        raise SystemExit(f"Missing asset in skill: {template}")

    titles = [(row.get("title") or "").strip() for row in matches]
    title = max((t for t in titles if t), key=len, default=paper_id)
    relpaths = sorted({(row.get("relpath") or "").strip() for row in matches if (row.get("relpath") or "").strip()})
    if not relpaths:
        raise SystemExit(f"Missing relpath for id={paper_id} in CSV row(s).")

    out_tex = cr / "papers" / f"{paper_id}.tex"
    if out_tex.exists() and not overwrite:
        print(f"Exists (skip): {out_tex}")
        return

    def fmt_path(p: str) -> str:
        p = p.replace("\\", "/").strip().lstrip("./")
        return p

    file_lines = "\n".join([f"\\filepath{{{fmt_path(p)}}}\\\\"
                            for p in relpaths])

    content = template.read_text(encoding="utf-8")
    content = content.replace("<TITLE>", _tex_escape(title))
    content = content.replace("<ID>", paper_id)
    content = content.replace("<FILE_LINES>", file_lines)
    out_tex.write_text(content, encoding="utf-8")
    print(f"Wrote: {out_tex}")


def cmd_format(root: Path, paper_id: str | None, apply_changes: bool) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    if not library_csv.exists():
        raise SystemExit("codex_review/library.csv not found. Run: init + scan first.")

    lib = _load_library(library_csv)

    def fmt_path(p: str) -> str:
        return p.replace("\\", "/").strip().lstrip("./")

    by_id: dict[str, list[dict[str, str]]] = {}
    for row in lib.rows:
        pid = (row.get("id") or "").strip()
        if not pid:
            continue
        if paper_id and pid != paper_id:
            continue
        by_id.setdefault(pid, []).append(row)

    if paper_id and paper_id not in by_id:
        raise SystemExit(f"No entry found for id={paper_id}")

    pattern = re.compile(r"(\\noindent\s+\\textbf\{文件：\}\\\\\s*)(.*?)(\\noindent\s+\\textbf\{标题：\})", re.S)

    scanned = 0
    changed = 0
    for pid, rows in sorted(by_id.items()):
        paper_tex = cr / "papers" / f"{pid}.tex"
        if not paper_tex.exists():
            continue
        scanned += 1

        relpaths = sorted({(r.get("relpath") or "").strip() for r in rows if (r.get("relpath") or "").strip()})
        if not relpaths:
            continue
        file_lines = "\n".join([f"\\filepath{{{fmt_path(p)}}}\\\\"
                                for p in relpaths])

        text = paper_tex.read_text(encoding="utf-8", errors="replace")
        if not pattern.search(text):
            print(f"Skip (no file block found): {paper_tex}")
            continue

        def repl(m: re.Match[str]) -> str:
            return m.group(1) + "{\\small\n" + file_lines + "\n}\n" + m.group(3)

        new_text = pattern.sub(repl, text, count=1)
        if new_text == text:
            continue
        changed += 1
        if apply_changes:
            paper_tex.write_text(new_text, encoding="utf-8")
            print(f"Updated: {paper_tex}")
        else:
            print(f"Would update: {paper_tex}")

    print(f"Format summary: scanned={scanned} changed={changed} apply={int(apply_changes)}")


def cmd_validate(root: Path, strict: bool) -> None:
    cr = root / "codex_review"
    library_csv = cr / "library.csv"
    if not library_csv.exists():
        raise SystemExit("codex_review/library.csv not found. Run: init + scan first.")

    lib = _load_library(library_csv)
    errors = 0
    warnings = 0

    def err(msg: str) -> None:
        nonlocal errors
        print(f"error: {msg}", file=sys.stderr)
        errors += 1

    def warn(msg: str) -> None:
        nonlocal warnings
        print(f"warning: {msg}", file=sys.stderr)
        warnings += 1

    seen_relpaths: set[str] = set()
    id_counts: dict[str, int] = {}
    for row in lib.rows:
        pid = (row.get("id") or "").strip()
        if pid:
            id_counts[pid] = id_counts.get(pid, 0) + 1

    count_total = 0
    count_read = 0
    count_recorded = 0
    count_checked = 0

    for i, row in enumerate(lib.rows, start=2):
        count_total += 1
        pid = (row.get("id") or "").strip()
        relpath = (row.get("relpath") or "").strip()
        title = (row.get("title") or "").strip()

        if not pid:
            err(f"row {i}: id is empty")
            continue
        if not relpath:
            err(f"row {i}: relpath is empty (id={pid})")
        if relpath:
            if relpath in seen_relpaths:
                err(f"row {i}: duplicate relpath: {relpath}")
            seen_relpaths.add(relpath)
        if not title:
            warn(f"row {i}: title is empty (id={pid})")

        pdf_path = root / Path(relpath) if relpath else None
        if pdf_path is not None and not pdf_path.exists():
            msg = f"row {i}: PDF not found: {relpath}"
            if strict:
                err(msg)
            else:
                warn(msg)

        def bool_field(name: str) -> bool:
            val = (row.get(name) or "").strip()
            if val and val not in {"0", "1", "true", "false", "yes", "no", "y", "n", "t", "f"}:
                msg = f"row {i}: unexpected value for {name}={val!r} (id={pid})"
                if strict:
                    err(msg)
                else:
                    warn(msg)
            return _truthy(val)

        read = bool_field("read")
        recorded = bool_field("recorded")
        checked = bool_field("checked")
        compile_ok = bool_field("compile_ok")

        if read:
            count_read += 1
        if recorded:
            count_recorded += 1
        if checked:
            count_checked += 1

        if checked and (not read or not recorded):
            err(f"row {i}: checked=1 requires read=1 and recorded=1 (id={pid})")

        paper_tex = cr / "papers" / f"{pid}.tex"
        if recorded or checked:
            if not paper_tex.exists():
                err(f"row {i}: missing paper tex: {paper_tex} (id={pid})")
            else:
                text = paper_tex.read_text(encoding="utf-8", errors="replace")
                loc_count = len(re.findall(r"\\loc\{", text))
                if loc_count < 1:
                    msg = f"row {i}: paper tex has no \\\\loc{{..}}{{..}} markers: {paper_tex}"
                    if strict:
                        err(msg)
                    else:
                        warn(msg)
                if checked and loc_count < 4:
                    warn(
                        f"row {i}: checked=1 but paper tex has few location markers (count={loc_count}): {paper_tex}"
                    )
                if "TODO" in text:
                    msg = f"row {i}: paper tex still contains TODO: {paper_tex}"
                    if checked or strict:
                        err(msg)
                    else:
                        warn(msg)

        if recorded and not compile_ok:
            msg = f"row {i}: recorded=1 but compile_ok=0 (id={pid})"
            if strict:
                err(msg)
            else:
                warn(msg)

        if id_counts.get(pid, 0) > 1 and not relpath:
            warn(f"row {i}: duplicate id={pid}; consider de-duplicating PDFs or keep only one copy.")

    if errors:
        print(f"\nValidation failed with {errors} error(s), {warnings} warning(s).", file=sys.stderr)
        raise SystemExit(1)

    print("Validation passed!")
    print(
        f"Summary: total={count_total} read={count_read} recorded={count_recorded} checked={count_checked}"
        f" (warnings={warnings})"
    )


def cmd_bootstrap(
    root: Path,
    exclude_globs: list[str],
    max_depth: int,
    hash_mode: str,
    overwrite_papers: bool,
    compile_pdf: bool,
    refresh_titles: bool,
) -> None:
    if not (root / "codex_review").exists():
        cmd_init(root, force=False, force_review=False)

    cmd_scan(
        root,
        exclude_globs=exclude_globs,
        max_depth=max_depth,
        hash_mode=hash_mode,
        refresh_titles=refresh_titles,
    )

    cr = root / "codex_review"
    lib = _load_library(cr / "library.csv")

    seen_ids: set[str] = set()
    for row in lib.rows:
        pid = (row.get("id") or "").strip()
        if not pid or pid in seen_ids:
            continue
        cmd_paper(root, paper_id=pid, relpath=None, overwrite=overwrite_papers)
        seen_ids.add(pid)

    _generate_index_tex(root, include_unrecorded=True)

    if compile_pdf:
        cmd_compile(root, include_unrecorded=True)

    print(f"Bootstrap complete: {cr}")

def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="reference_organizer.py")
    p.add_argument("--root", default=".", help="Literature root folder (the one containing PDFs)")

    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize codex_review/ skeleton under root")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing template files")
    p_init.add_argument(
        "--force-review",
        action="store_true",
        help="Overwrite codex_review/review.tex only (keeps topic.* unless --force is also set).",
    )

    p_scan = sub.add_parser("scan", help="Recursively scan PDFs and update codex_review/library.csv")
    p_scan.add_argument("--max-depth", type=int, default=2, help="Max directory depth for rel_dir categorization")
    p_scan.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Add an exclude glob (POSIX style). Can be provided multiple times.",
    )
    p_scan.add_argument("--hash", choices=["quick", "full"], default="quick", help="ID hash mode")
    p_scan.add_argument(
        "--refresh-titles",
        action="store_true",
        help="Re-extract titles even if title column is non-empty (overwrites existing title values).",
    )

    p_next = sub.add_parser("next", help="Print next paper(s) to process based on CSV status")
    p_next.add_argument("--stage", choices=["read", "record", "check", "any"], default="read")
    p_next.add_argument(
        "--all",
        action="store_true",
        help="Print all pending papers (one per line) instead of only the next one.",
    )
    p_next.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Limit output lines when using --all (0 means no limit).",
    )

    p_extract = sub.add_parser("extract", help="Extract per-page text cache for a paper id")
    p_extract.add_argument("--id", required=True, help="Paper id (from library.csv)")
    p_extract.add_argument("--relpath", help="Disambiguate if same id appears multiple times")
    p_extract.add_argument("--overwrite", action="store_true")

    p_index = sub.add_parser("index", help="(Re)generate codex_review/papers/index.tex")
    p_index.add_argument("--include-unrecorded", action="store_true")

    p_compile = sub.add_parser("compile", help="Compile codex_review/review.tex with xelatex (2 passes)")
    p_compile.add_argument("--include-unrecorded", action="store_true")

    p_render = sub.add_parser("render", help="Render a PDF page to an image (for evidence/formula OCR)")
    p_render.add_argument("--id", required=True, help="Paper id (from library.csv)")
    p_render.add_argument("--relpath", help="Disambiguate if same id appears multiple times")
    p_render.add_argument("--page", type=int, required=True, help="PDF page number (1-based)")
    p_render.add_argument("--dpi", type=int, default=200)
    p_render.add_argument("--out", required=True, help="Output image path (png)")

    p_paper = sub.add_parser("paper", help="Create/overwrite a papers/<id>.tex stub from template")
    p_paper.add_argument("--id", required=True, help="Paper id (from library.csv)")
    p_paper.add_argument("--relpath", help="Disambiguate if same id appears multiple times")
    p_paper.add_argument("--overwrite", action="store_true")

    p_mark = sub.add_parser("mark", help="Update status fields in codex_review/library.csv")
    p_mark.add_argument("--id", required=True, help="Paper id (from library.csv)")
    p_mark.add_argument("--relpath", help="Disambiguate if same id appears multiple times")
    p_mark.add_argument("--read", choices=["0", "1"], help="Set read flag")
    p_mark.add_argument("--recorded", choices=["0", "1"], help="Set recorded flag")
    p_mark.add_argument("--checked", choices=["0", "1"], help="Set checked flag")
    p_mark.add_argument("--math-ocr", choices=["0", "1"], help="Set math_ocr flag")
    p_mark.add_argument("--compile-ok", choices=["0", "1"], help="Set compile_ok flag")

    p_show = sub.add_parser("show", help="Show extracted text for a single page (from extracts/<id>.txt)")
    p_show.add_argument("--id", required=True, help="Paper id (from library.csv)")
    p_show.add_argument("--relpath", help="Disambiguate if same id appears multiple times")
    p_show.add_argument("--page", type=int, required=True, help="PDF page number (1-based)")

    p_format = sub.add_parser("format", help="Format existing papers/<id>.tex (e.g., wrap long filenames)")
    p_format.add_argument("--id", help="Only format a specific paper id")
    p_format.add_argument(
        "--apply",
        action="store_true",
        help="Write changes to disk (default is dry-run).",
    )

    p_validate = sub.add_parser("validate", help="Validate codex_review/library.csv and TeX stubs")
    p_validate.add_argument("--strict", action="store_true")

    p_bootstrap = sub.add_parser("bootstrap", help="Init + scan + paper stubs + index (optional compile)")
    p_bootstrap.add_argument("--max-depth", type=int, default=2, help="Max directory depth for rel_dir categorization")
    p_bootstrap.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Add an exclude glob (POSIX style). Can be provided multiple times.",
    )
    p_bootstrap.add_argument("--hash", choices=["quick", "full"], default="quick", help="ID hash mode")
    p_bootstrap.add_argument(
        "--refresh-titles",
        action="store_true",
        help="Re-extract titles even if title column is non-empty (overwrites existing title values).",
    )
    p_bootstrap.add_argument("--overwrite-papers", action="store_true")
    p_bootstrap.add_argument("--compile", action="store_true")

    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    root = Path(args.root).expanduser().resolve()

    if args.cmd == "init":
        cmd_init(root, force=bool(args.force), force_review=bool(getattr(args, "force_review", False)))
        return 0

    if args.cmd == "scan":
        exclude_globs = DEFAULT_EXCLUDE_GLOBS[:] + list(args.exclude or [])
        cmd_scan(
            root,
            exclude_globs=exclude_globs,
            max_depth=int(args.max_depth),
            hash_mode=str(args.hash),
            refresh_titles=bool(args.refresh_titles),
        )
        return 0

    if args.cmd == "next":
        cmd_next(root, stage=str(args.stage), all_rows=bool(args.all), limit=int(args.limit))
        return 0

    if args.cmd == "extract":
        cmd_extract(root, paper_id=str(args.id), relpath=args.relpath, overwrite=bool(args.overwrite))
        return 0

    if args.cmd == "index":
        cmd_index(root, include_unrecorded=bool(args.include_unrecorded))
        return 0

    if args.cmd == "compile":
        cmd_compile(root, include_unrecorded=bool(getattr(args, "include_unrecorded", False)))
        return 0

    if args.cmd == "render":
        cmd_render(
            root,
            paper_id=str(args.id),
            relpath=args.relpath,
            page=int(args.page),
            dpi=int(args.dpi),
            out=Path(str(args.out)).expanduser(),
        )
        return 0

    if args.cmd == "paper":
        cmd_paper(root, paper_id=str(args.id), relpath=args.relpath, overwrite=bool(args.overwrite))
        return 0

    if args.cmd == "mark":
        cmd_mark(
            root,
            paper_id=str(args.id),
            relpath=args.relpath,
            read=args.read,
            recorded=args.recorded,
            checked=args.checked,
            math_ocr=getattr(args, "math_ocr", None),
            compile_ok=getattr(args, "compile_ok", None),
        )
        return 0

    if args.cmd == "show":
        cmd_show(root, paper_id=str(args.id), relpath=args.relpath, page=int(args.page))
        return 0

    if args.cmd == "format":
        cmd_format(root, paper_id=getattr(args, "id", None), apply_changes=bool(getattr(args, "apply", False)))
        return 0

    if args.cmd == "validate":
        cmd_validate(root, strict=bool(args.strict))
        return 0

    if args.cmd == "bootstrap":
        exclude_globs = DEFAULT_EXCLUDE_GLOBS[:] + list(args.exclude or [])
        cmd_bootstrap(
            root,
            exclude_globs=exclude_globs,
            max_depth=int(args.max_depth),
            hash_mode=str(args.hash),
            overwrite_papers=bool(args.overwrite_papers),
            compile_pdf=bool(args.compile),
            refresh_titles=bool(args.refresh_titles),
        )
        return 0

    raise SystemExit(f"Unhandled cmd: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
