"""Regression tests for the path from a folder of photos to a print-ready book.

Synthetic images only, everything under tmp_path. No exiftool needed, except for the
one test that skips without it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from PIL import Image

from photobook import chapter, daterepair, db, decisions, export_book, ingest, paths
from photobook.bookdef import aspect_layout
from photobook.bookmodel import TITLE_H, make_cell
from photobook.cli import cli
from photobook.editor_server import ServerState

ROOT = Path(__file__).resolve().parents[1]
CHAPTERS = """
chapters:
  - {id: one, title: One, start: "2021-01-01", end: "2021-12-31"}
  - {id: two, title: Two, start: "2022-01-01", end: "2022-12-31"}
  - {id: three, title: Three, start: "2023-01-01", end: "2023-12-31"}
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Point every path the pipeline writes to at a throwaway folder."""
    for name in ("LOGS_DIR", "REVIEW_DIR", "STAGING_DIR", "ORIGINALS_DIR", "DERIVATIVES_DIR", "EXPORT_DIR"):
        monkeypatch.setattr(paths, name, tmp_path / name.lower())
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(paths, "MANIFEST_DB", tmp_path / "manifest.db")
    monkeypatch.setattr(paths, "DATE_AUDIT_LOG", tmp_path / "logs_dir" / "date_audit.txt")
    monkeypatch.setattr(paths, "FUNNEL_LOG", tmp_path / "logs_dir" / "funnel.txt")
    for attr, name, text in (("CHAPTERS_YAML", "chapters.yaml", CHAPTERS), ("SOURCES_YAML", "sources.yaml", "{}")):
        (tmp_path / name).write_text(text, encoding="utf-8")
        monkeypatch.setattr(paths, attr, tmp_path / name)
    db.init_db()
    return tmp_path


def photo(path: Path, size=(400, 300), color=(200, 30, 30), taken=None, orientation=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    exif = Image.Exif()
    if taken:
        exif.get_ifd(0x8769)[0x9003] = taken
    if orientation:
        exif[0x0112] = orientation
    Image.new("RGB", size, color).save(path, exif=exif)
    return path


def add_asset(aid: str, path: Path, size, **cols) -> None:
    row = {"asset_id": aid, "src": "mine", "orig_path": str(path), "staged_original_path": str(path),
           "derivative_path": str(path), "w": size[0], "h": size[1], "review_status": "accept", **cols}
    with db.session() as conn:
        conn.execute(f"INSERT INTO assets ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def one_photo_book(aid: str, cell=(1.0, 1.0, 2.0, 2.0), **meta) -> dict:
    return {
        "meta": {"schema_version": "2.0", "book_revision": 1, "page_in": 12.0, **meta},
        "templates": {"one": {"cells": [list(cell)]}, "none": {"cells": []}},
        "spreads": [{"left": {"template": "one", "cells": [make_cell(aid)]},
                     "right": {"template": "none", "cells": []}}],
    }


# --- camera dates -------------------------------------------------------------
def _chapters_by_photo() -> dict[str, str]:
    with db.session() as conn:
        return {Path(r["orig_path"]).stem: r["chapter"]
                for r in conn.execute("SELECT orig_path, chapter FROM assets")}


def _ingest_dated_photos(home: Path) -> None:
    for i, year in enumerate((2021, 2022, 2023)):
        photo(home / "in" / f"p{year}.jpg", color=(80 * i, 9, 9), taken=f"{year}:06:15 10:00:00")
    ingest.ingest_dir(home / "in", "mine")


def test_camera_dates_reach_the_right_chapters(home, monkeypatch):
    """exiftool ignores -d when it is given -n; this stand-in does the same."""
    _ingest_dated_photos(home)

    def fake_exiftool(cmd, **kwargs):
        rows = []
        for f in cmd:
            if str(f).endswith(".jpg"):
                raw = Image.open(f).getexif().get_ifd(0x8769)[0x9003]
                iso = raw.replace(":", "-", 2).replace(" ", "T")
                rows.append({"SourceFile": f, "DateTimeOriginal": raw if "-n" in cmd else iso})
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows))

    monkeypatch.setattr(paths, "resolve_exiftool", lambda: "exiftool")
    monkeypatch.setattr(daterepair.subprocess, "run", fake_exiftool)
    daterepair.repair()
    chapter.assign()
    assert _chapters_by_photo() == {"p2021": "one", "p2022": "two", "p2023": "three"}


@pytest.mark.skipif(not paths.resolve_exiftool(), reason="exiftool is not installed")
def test_camera_dates_with_the_real_exiftool(home):
    _ingest_dated_photos(home)
    daterepair.repair()
    chapter.assign()
    assert _chapters_by_photo() == {"p2021": "one", "p2022": "two", "p2023": "three"}


def test_daterepair_without_exiftool_says_how_to_install_it(home, monkeypatch):
    monkeypatch.setattr(paths, "resolve_exiftool", lambda: None)
    result = CliRunner().invoke(cli, ["daterepair"])
    assert result.exit_code != 0
    assert "needs exiftool" in result.output and "winget install" in result.output


# --- picks --------------------------------------------------------------------
def test_a_small_set_of_picks_imports(home):
    add_asset("a1", home / "a1.jpg", (10, 10), review_status="pending")
    picks = home / "decisions_one.json"
    picks.write_text(json.dumps({"decisions": {"a1": "accept"}}), encoding="utf-8")
    result = CliRunner().invoke(cli, ["decisions", "--import", str(picks)])
    assert result.exit_code == 0, result.output
    with pytest.raises(decisions.BoundError):       # a range you ask for still applies
        decisions.import_decisions(picks, min_accept=2)


# --- demo -> own photos -------------------------------------------------------
def _demo(home: Path, extra_ids=()) -> Path:
    p = photo(home / "demo" / "_work" / "originals" / "demo_00.jpg")
    add_asset("demo1", p, (400, 300), src="demo")
    book = one_photo_book("demo1")
    book["spreads"][0]["right"]["cells"] = [make_cell(a) for a in extra_ids]
    book_path = home / "book.json"
    book_path.write_text(json.dumps(book), encoding="utf-8")
    return book_path


def test_ingesting_your_photos_clears_the_demo(home):
    book_path = _demo(home)
    photo(home / "in" / "mine.jpg")
    result = CliRunner().invoke(cli, ["ingest", "--src", str(home / "in"), "--source-name", "mine"])
    assert result.exit_code == 0, result.output
    with db.session() as conn:
        assert db.counts_by_source(conn) == [("mine", 1)]
    assert not book_path.exists()
    assert (home / "demo" / "_work" / "book.json").exists()


def test_a_book_holding_your_own_photos_is_left_alone(home):
    book_path = _demo(home, extra_ids=["mine1"])
    assert ingest.clear_demo() is False
    assert book_path.exists()


# --- editor -------------------------------------------------------------------
def test_editor_starts_without_a_book(home):
    state = ServerState(home / "book.json", None, home / "thumbs")
    book = state.book_payload()["book"]
    assert len(book["spreads"]) == 1 and (home / "book.json").exists()
    code, _ = state.save_book(0, book)
    assert code == 200


# --- export -------------------------------------------------------------------
def _export(home: Path, book: dict) -> dict:
    (home / "book.json").write_text(json.dumps(book), encoding="utf-8")
    return export_book.export_book(home / "book.json", home / "out")


def _photo_pixel(home: Path) -> tuple:
    with Image.open(home / "out" / "pages" / "page-002.png") as page:   # page 1 is the blank leaf
        return page.getpixel((600, 600))


def test_export_never_reuses_pages_from_a_different_book(home):
    colors = {"red": (200, 0, 0), "blue": (0, 0, 200)}
    for name, color in colors.items():
        add_asset(name, photo(home / f"{name}.png", (700, 700), color), (700, 700), tags="upscaled")
    for name, color in colors.items():              # same revision number both times
        _export(home, one_photo_book(name))
        assert _photo_pixel(home) == color


def test_export_warns_about_the_default_spine(home):
    add_asset("p", photo(home / "p.png", (700, 700)), (700, 700), tags="upscaled")
    args = ["export_book", "--book-path", str(home / "book.json"), "--output-dir", str(home / "out")]
    for cover, warned in (({}, True), ({"spine_in": 0.4}, False)):
        (home / "book.json").write_text(json.dumps(one_photo_book("p", cover=cover)), encoding="utf-8")
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert ("[warn] the cover uses the default" in result.output) is warned


def test_chapter_title_stays_clear_of_the_photos(home):
    from scripts import make_demo

    white = photo(home / "white.png", (300, 300), (255, 255, 255))
    source = export_book.ResolvedSource("w", white, white, "staged", False)
    cells = {
        "draft": aspect_layout([1.0], title=True)[0],
        "demo": make_demo.TEMPLATES["chapter_full"]["cells"][0],
        "fill": [0.0, TITLE_H, 12.0, 12.0 - TITLE_H],     # scripts/smart_fill.py starts here
    }
    for name, cell in cells.items():
        out = home / name
        out.mkdir()
        page = {"template": "t", "title": "Happy Jigging", "cells": [make_cell("w")]}
        book = {"templates": {"t": {"title": True, "cells": [list(cell)]}}}
        [png] = export_book._render_pages([(0, "left", page)], book, {"w": source}, {}, out, out)
        with Image.open(png) as im:
            top = export_book.BLEED_PX + round(cell[1] * 300)
            below = im.convert("L").crop((0, top, im.width, im.height))
        assert below.getextrema()[0] > 200, f"{name}: the title runs into the photo"


# --- upscale script -----------------------------------------------------------
def test_upscale_script_runs_as_documented_and_unlocks_export(tmp_path):
    """Runs the documented command in a copy of the repo, on a sideways phone photo."""
    repo = tmp_path / "repo"
    for folder in ("photobook", "scripts"):
        shutil.copytree(ROOT / folder, repo / folder, ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PHOTOBOOK_DATA_ROOT")}

    def run(*args):
        return subprocess.run([sys.executable, *args], cwd=repo, env=env, capture_output=True, text=True)

    small = repo / "small.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6                                # stored sideways: 200 wide x 300 tall once upright
    Image.effect_noise((300, 200), 90).convert("RGB").save(small, exif=exif)
    db.init_db(repo / "manifest.db")
    with db.session(repo / "manifest.db") as conn:
        conn.execute("INSERT INTO assets (asset_id, staged_original_path, derivative_path, w, h, review_status) "
                     "VALUES ('p', ?, ?, 200, 300, 'accept')", (str(small), str(small)))
    book = one_photo_book("p", cell=(1.0, 1.0, 2.0, 3.0), print_ready=False)    # 100 DPI as placed
    (repo / "book.json").write_text(json.dumps(book), encoding="utf-8")

    assert run("-m", "photobook", "export_book").returncode != 0
    fixed = run("scripts/fix_lowdpi_reliable.py")
    assert fixed.returncode == 0, fixed.stderr
    with Image.open(small) as im:
        assert im.size == (600, 900)
    exported = run("-m", "photobook", "export_book")
    assert exported.returncode == 0, exported.stderr
    assert (repo / "export_book" / "book.pdf").exists()
