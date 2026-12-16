"""A dated copy of what cannot be fetched again (DECISIONS D81).

On 1 December 2026 the old PC died and took ``~/osloquant-home`` with it: the judgement log, the research book and the
watchlist were rebuilt from chat transcripts. Prices, statements and the registers can be downloaded again; those files
cannot. ``oq backup`` packs them in one zip a day, reads the zip back before it counts, and keeps the last fourteen days
and then one a week for a year.

What is left out: ``data/`` (Yahoo's prices and statements, 170 MB, ``oq record`` fetches them again), ``keys/`` (a key
belongs in one place), logs, and temporary files. The copy holds the private book, so it goes to a folder on this PC
unless ``backup:`` in ``dashboard.yaml`` or ``OSLOQUANT_BACKUP`` names another; a copy on the same disk survives a
mistake and not a drowned PC, and the data-health page says which of the two this is.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

LEFT_OUT = ("data", "keys", "logs", "app", "testdata")          # top-level folders
LEFT_OUT_SUFFIX = (".tmp", ".log", ".lock")
MANIFEST = "MANIFEST.json"
NAME = re.compile(r"^osloquant-(\d{4}-\d{2}-\d{2})\.zip$")
KEEP_DAYS, KEEP_WEEKS = 14, 52
LATE_DAYS = 4                 # a long weekend without the PC is fine


def _home() -> Path:
    from osloquant import judgements as jg

    return jg.home()


def folder() -> Path:
    """OSLOQUANT_BACKUP, then ``backup:`` in dashboard.yaml, then ``osloquant-backup`` beside the home folder."""
    named = os.environ.get("OSLOQUANT_BACKUP")
    if not named:
        import yaml

        try:
            named = (yaml.safe_load((_home() / "dashboard.yaml").read_text(encoding="utf-8")) or {}).get("backup")
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            named = None
    return Path(named).expanduser() if named else _home().parent / "osloquant-backup"


def off_this_disk(dest: Path) -> bool:
    """A synced cloud folder or another drive: somewhere that is still there when this PC is not."""
    p = dest.resolve()
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(var)
        if root and p.is_relative_to(Path(root).resolve()):
            return True
    return p.anchor.lower() != _home().resolve().anchor.lower()


def members(home: Path) -> list[Path]:
    out = []
    for p in sorted(home.rglob("*")):
        rel = p.relative_to(home)
        if p.is_file() and rel.parts[0] not in LEFT_OUT and not p.name.endswith(LEFT_OUT_SUFFIX):
            out.append(rel)
    return out


def existing(dest: Path) -> list[tuple[datetime, Path]]:
    """(day, file), newest first."""
    if not dest.is_dir():
        return []
    return sorted(((datetime.strptime(m.group(1), "%Y-%m-%d"), p) for p in dest.iterdir() if (m := NAME.match(p.name))), reverse=True)


def create(dest: Path | None = None, now: datetime | None = None) -> dict:
    """Write today's copy (replacing an earlier one from today), read it back, and drop the copies past their time. The
    file gets its name only after it has been read back, so a half-written copy never looks like a whole one."""
    home, dest, now = _home(), dest or folder(), now or datetime.now()
    if dest.resolve().is_relative_to(home.resolve()):
        raise ValueError("the backup folder cannot lie inside the home folder")
    files = members(home)
    if not files:
        raise ValueError(f"nothing to back up in {home}")
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / f"osloquant-{now:%Y-%m-%d}.zip"
    part = final.with_suffix(".part")
    sums = {}
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for rel in files:
            try:
                blob = (home / rel).read_bytes()
            except OSError:                     # gone or locked since the listing: the manifest shows what is in
                continue
            sums[rel.as_posix()] = hashlib.sha256(blob).hexdigest()
            z.writestr(zipfile.ZipInfo.from_file(home / rel, rel.as_posix()), blob, zipfile.ZIP_DEFLATED)
        z.writestr(MANIFEST, json.dumps({"made": now.strftime("%Y-%m-%dT%H:%M:%S"), "files": sums}, ensure_ascii=False, indent=1))
    problems = check(part)
    if problems:
        part.unlink(missing_ok=True)
        raise RuntimeError("the copy did not read back: " + "; ".join(problems[:3]))
    part.replace(final)
    return {"path": final, "files": len(sums), "bytes": final.stat().st_size, "removed": prune(dest, now), "off_disk": off_this_disk(dest)}


def check(path: Path) -> list[str]:
    """What is wrong with a copy: a file that is missing or does not have the checksum in the manifest."""
    try:
        with zipfile.ZipFile(path) as z:
            want = json.loads(z.read(MANIFEST))["files"]
            names = set(z.namelist())
            return [f"{n}: {'mangler' if n not in names else 'feil innhold'}" for n, h in want.items()
                    if n not in names or hashlib.sha256(z.read(n)).hexdigest() != h]
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        return [f"{path.name}: {type(e).__name__}: {e}"]


def prune(dest: Path, now: datetime) -> list[str]:
    """Keep every copy from the last fortnight and the newest one of each earlier week for a year. Only files this module
    named are touched."""
    weeks, gone = set(), []
    for day, p in existing(dest):
        if now - day <= timedelta(days=KEEP_DAYS):
            continue
        week = day.isocalendar()[:2]
        if week in weeks or now - day > timedelta(weeks=KEEP_WEEKS):
            p.unlink()
            gone.append(p.name)
        weeks.add(week)
    return gone


def restore(path: Path, to: Path) -> int:
    """Unpack a copy into an empty folder, never over a home that is in use; comparing and moving is the owner's."""
    to = to.expanduser()
    if to.exists() and any(to.iterdir()):
        raise ValueError(f"{to} is not empty")
    problems = check(path)
    if problems:
        raise RuntimeError("; ".join(problems[:3]))
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n != MANIFEST]
        z.extractall(to, names)                     # noqa: S202 – our own file, checked against its manifest above
    return len(names)


def status(now: datetime | None = None) -> dict:
    now, dest = now or datetime.now(), folder()
    have = existing(dest)
    last = have[0] if have else None
    age = (now.date() - last[0].date()).days if last else None
    return {"folder": str(dest), "copies": len(have), "last": f"{last[0]:%Y-%m-%d}" if last else None, "age_days": age,
            "bytes": last[1].stat().st_size if last else None, "off_disk": off_this_disk(dest), "late": age is None or age > LATE_DAYS}


def problem_lines(st: dict | None) -> list[str]:
    from osloquant.dashboard.dates import dato

    if not st:
        return []
    if st["last"] is None:
        return ["sikkerhetskopi: ingen er tatt av vurderingsloggen og research book (oq backup)"]
    if st["late"]:
        return [f"sikkerhetskopi: den siste er fra {dato(st['last'])} (oq backup)"]
    return []
