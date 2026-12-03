"""Instant MP4 metadata editor (Mutagen) with CSV & Excel import/export."""

from __future__ import annotations

import csv
import shutil
import threading
from pathlib import Path
from typing import Callable

from mutagen.mp4 import MP4
from openpyxl import Workbook, load_workbook

from .video_io import check_cancelled

# Standard iTunes MP4 atom mapping supported by Windows Explorer, VLC, FFprobe, and Mutagen
MP4_TAG_MAP: dict[str, str] = {
    "title": "\xa9nam",
    "artist": "\xa9ART",
    "album": "\xa9alb",
    "album_artist": "aART",
    "date": "\xa9day",
    "genre": "\xa9gen",
    "comment": "\xa9cmt",
    "description": "desc",
    "copyright": "cprt",
    "author": "\xa9wrt",
}

METADATA_FIELDS = list(MP4_TAG_MAP.keys())


def read_mp4_metadata(path: Path) -> dict[str, str]:
    """Read standard MP4 metadata atoms instantaneously via Mutagen."""
    audio = MP4(str(path))
    tags = audio.tags or {}
    result: dict[str, str] = {}
    for field, atom in MP4_TAG_MAP.items():
        val = tags.get(atom)
        if isinstance(val, list) and val:
            result[field] = str(val[0])
        elif val is not None:
            result[field] = str(val)
        else:
            result[field] = ""
    return result


def write_mp4_metadata(
    src_path: Path,
    tags_dict: dict[str, str],
    *,
    clear_existing: bool = False,
    dst_path: Path | None = None,
) -> Path:
    """
    Write or clear MP4 metadata atoms directly via Mutagen without re-encoding.
    If dst_path is provided, copies src_path to dst_path first so original remains intact.
    """
    target = src_path
    if dst_path is not None and dst_path.resolve() != src_path.resolve():
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst_path)
        target = dst_path

    mp4 = MP4(str(target))
    if mp4.tags is None:
        mp4.add_tags()

    assert mp4.tags is not None
    if clear_existing:
        mp4.tags.clear()

    for field, atom in MP4_TAG_MAP.items():
        if field not in tags_dict:
            continue
        val = str(tags_dict[field]).strip()
        if val == "":
            if atom in mp4.tags:
                del mp4.tags[atom]
        else:
            mp4.tags[atom] = [val]

    mp4.save()
    return target


def _relative_label(path: Path, base_root: Path | None) -> str:
    if base_root is not None:
        try:
            return str(path.resolve().relative_to(base_root.resolve())).replace("\\", "/")
        except ValueError:
            pass
    return str(path.resolve())


def export_metadata_table(
    files: list[Path],
    out_path: Path,
    *,
    base_root: Path | None = None,
) -> int:
    """Export selected MP4 files and their current tags to .xlsx or .csv."""
    headers = ["file_path", "file_name", "clear_existing"] + METADATA_FIELDS
    rows: list[list[str]] = []

    for f in files:
        current = read_mp4_metadata(f)
        rel = _relative_label(f, base_root)
        row = [rel, f.name, "0"] + [current.get(k, "") for k in METADATA_FIELDS]
        rows.append(row)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() == ".csv":
        with out_path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            writer.writerows(rows)
    else:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Metadata MP4"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        wb.save(str(out_path))

    return len(rows)


def import_metadata_table(
    table_path: Path,
    *,
    base_root: Path | None = None,
) -> list[dict]:
    """Import metadata rows from .xlsx or .csv and resolve target file paths."""
    ext = table_path.suffix.lower()
    raw_rows: list[dict[str, str]] = []

    if ext == ".csv":
        with table_path.open("r", newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            for rec in reader:
                raw_rows.append({str(k).strip().lower(): (str(v).strip() if v is not None else "") for k, v in rec.items() if k})
    elif ext in {".xlsx", ".xlsm"}:
        wb = load_workbook(str(table_path), read_only=True, data_only=True)
        ws = wb.active
        if ws is None:
            return []
        iter_rows = ws.iter_rows(values_only=True)
        header_row = next(iter_rows, None)
        if not header_row:
            return []
        headers = [str(h).strip().lower() if h is not None else "" for h in header_row]
        for vals in iter_rows:
            if not any(v is not None and str(v).strip() != "" for v in vals):
                continue
            item: dict[str, str] = {}
            for col_idx, col_name in enumerate(headers):
                if not col_name:
                    continue
                cell = vals[col_idx] if col_idx < len(vals) else None
                item[col_name] = str(cell).strip() if cell is not None else ""
            raw_rows.append(item)
        wb.close()
    else:
        raise ValueError(f"Format tabel tidak didukung: {ext} (gunakan .xlsx atau .csv)")

    parsed: list[dict] = []
    for row in raw_rows:
        raw_path = row.get("file_path") or row.get("path") or ""
        if not raw_path:
            continue

        candidate = Path(raw_path)
        if not candidate.is_absolute():
            if base_root is not None and (base_root / raw_path).exists():
                candidate = (base_root / raw_path).resolve()
            else:
                candidate = (table_path.parent / raw_path).resolve()
        else:
            candidate = candidate.resolve()

        clear_flag = row.get("clear_existing", "").lower() in {"1", "true", "ya", "yes", "y"}
        tags = {field: row[field] for field in METADATA_FIELDS if field in row}
        parsed.append({
            "path": candidate,
            "raw_path": raw_path,
            "clear_existing": clear_flag,
            "tags": tags,
        })

    return parsed


def apply_metadata_batch(
    records: list[dict],
    *,
    force_clear_existing: bool = False,
    output_root: Path | None = None,
    base_root: Path | None = None,
    cancel_event: threading.Event | None = None,
    on_log: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    """Apply metadata updates to a list of MP4 records instantaneously."""
    ok_count = 0
    fail_count = 0
    total = len(records)

    for idx, rec in enumerate(records, start=1):
        check_cancelled(cancel_event)
        src = Path(rec["path"])
        if not src.is_file():
            fail_count += 1
            if on_log:
                on_log(f"[{idx}/{total}] GAGAL (file tidak ditemukan): {src}")
            continue

        dst: Path | None = None
        if output_root is not None:
            if base_root is not None:
                try:
                    rel = src.resolve().relative_to(base_root.resolve())
                    dst = output_root / rel
                except ValueError:
                    dst = output_root / src.name
            else:
                dst = output_root / src.name

        try:
            clear_flag = force_clear_existing or bool(rec.get("clear_existing", False))
            out_file = write_mp4_metadata(
                src,
                rec.get("tags", {}),
                clear_existing=clear_flag,
                dst_path=dst,
            )
            ok_count += 1
            if on_log:
                on_log(f"[{idx}/{total}] OK: {out_file.name}")
        except Exception as exc:
            fail_count += 1
            if on_log:
                on_log(f"[{idx}/{total}] GAGAL {src.name}: {exc}")

    return ok_count, fail_count
