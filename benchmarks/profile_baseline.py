"""Measurement-only baseline profiler for platen-document.

Nothing here changes engine behavior: counters are installed by wrapping
public/internal callables *in a child process only*, never in committed
engine code.

Sub-commands
------------
run       Matrix of operations x fixtures. One fresh child process per cell
          (clean peak memory, clean engine-load counts). Writes
          ``output/performance-baseline-01/baseline.json`` and prints a table.
profile   cProfile + RSS-phase sampling for selected cells; prints the top
          hotspots by cumulative time and by peak-RSS phase.
parity    Runs the *unmodified* ``benchmarks/run_parity.py`` from a temporary
          directory layout (its path constants assume a sibling checkout
          layout) and compares the safe-metadata result with the saved
          baseline. ``--save`` stores the baseline.

Only safe metadata is persisted (no OCR text).
"""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import json
import os
import pstats
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output" / "performance-baseline-01"
INPUTS = ROOT / "output" / "extraction-parity-01" / "inputs"
APPROVED_ROOT = Path("/home/gimesha/pdfnest-tests")
NATIVE_CANDIDATES = (
    ROOT.parent / "pdfnest" / "tests" / "fixtures" / "normal_text.pdf",
    ROOT / "tests" / "fixtures" / "normal_text.pdf",
)
PAGE_BYTES = os.sysconf("SC_PAGE_SIZE")

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _native_fixture() -> Path:
    for candidate in NATIVE_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise SystemExit("native fixture normal_text.pdf not found")


def fixtures(workdir: Path) -> dict[str, tuple[Path, str]]:
    """name -> (pdf, language). Derived multi-page PDF is built in ``workdir``."""
    import pymupdf as fitz

    multi = workdir / "scanned-3page.pdf"
    if not multi.exists():
        with fitz.open() as out:
            for name in ("approved-english.pdf", "approved-bilingual.pdf", "approved-sinhala.pdf"):
                with fitz.open(str(INPUTS / name)) as src:
                    out.insert_pdf(src)
            out.save(str(multi), garbage=3, deflate=True)
    return {
        "native": (_native_fixture(), "eng"),
        "scanned-english": (INPUTS / "approved-english.pdf", "eng"),
        "sinhala": (INPUTS / "approved-sinhala.pdf", "sin"),
        "bilingual": (INPUTS / "approved-bilingual.pdf", "eng+sin"),
        "mixed": (INPUTS / "approved-mixed-native-bilingual.pdf", "eng+sin"),
        "scanned-3page": (multi, "eng+sin"),
    }


# op -> fixtures it runs on (kept modest: OCR dominates wall time)
FULL = ("native", "scanned-english", "mixed", "scanned-3page")
MATRIX: dict[str, tuple[str, ...]] = {
    "extract_text": FULL + ("sinhala", "bilingual"),
    "extract_text_auto": ("bilingual", "scanned-english"),
    "extract_document": FULL,
    "to_markdown": FULL,
    "make_searchable_pdf": ("scanned-english", "bilingual", "mixed", "scanned-3page"),
    "apply_markup": ("native", "scanned-english", "mixed"),
    "apply_markup_regions": ("native", "scanned-english", "mixed"),
    # hypothesis 6: calling twice without / with the existing result
    "scn_text_then_searchable_noreuse": ("scanned-english", "scanned-3page"),
    "scn_text_then_searchable_reuse": ("scanned-english", "scanned-3page"),
    "scn_text_then_regions_noreuse": ("scanned-english",),
    "scn_text_then_regions_reuse": ("scanned-english",),
}

# --------------------------------------------------------------------------
# Child-side instrumentation
# --------------------------------------------------------------------------


class Probe:
    """Counters + RSS phase sampler installed by wrapping callables."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.seconds: defaultdict[str, float] = defaultdict(float)
        self.rasters: list[dict[str, Any]] = []
        self.spawns: list[str] = []
        self.live_tess = 0
        self.max_live_tess = 0
        self._stack: list[str] = ["(other)"]
        self.phase_peak: dict[str, int] = defaultdict(int)
        self.phase_time: defaultdict[str, float] = defaultdict(float)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self.peak_rss = 0

    # -- sampler ---------------------------------------------------------
    @staticmethod
    def rss() -> int:
        with open("/proc/self/statm") as handle:
            return int(handle.read().split()[1]) * PAGE_BYTES

    def _sample(self) -> None:
        last = time.perf_counter()
        while not self._stop.wait(0.005):
            now = time.perf_counter()
            value = self.rss()
            label = self._stack[-1]
            self.peak_rss = max(self.peak_rss, value)
            self.phase_peak[label] = max(self.phase_peak[label], value)
            self.phase_time[label] += now - last
            last = now

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    # -- wrapping helpers -----------------------------------------------
    def wrap(self, owner: Any, name: str, label: str, *, phase: bool = True, hook=None) -> None:
        original = getattr(owner, name)
        probe = self

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            probe.counts[label] += 1
            if hook:
                hook(args, kwargs)
            if phase:
                probe._stack.append(label)
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                probe.seconds[label] += time.perf_counter() - started
                if phase:
                    probe._stack.pop()

        wrapper.__wrapped__ = original  # type: ignore[attr-defined]
        setattr(owner, name, wrapper)


def install(probe: Probe) -> None:
    import pymupdf
    import pdfplumber
    from platen_document.engine import geometry, native, normalization, orchestration, structured
    from platen_document.engine.adapters import tesseract as tess_mod
    from platen_document.engine.adapters import ppocrv6_medium as ppocr_mod
    from platen_document.engine.renderers import searchable_pdf

    probe.wrap(pymupdf, "open", "pymupdf.open", phase=False)
    probe.wrap(pdfplumber, "open", "pdfplumber.open", phase=False)

    def pixmap_hook(args: tuple, kwargs: dict) -> None:
        matrix = kwargs.get("matrix")
        probe.counts["get_pixmap.scale%.3f" % (getattr(matrix, "a", 0.0) * 72.0)] += 1

    probe.wrap(pymupdf.Page, "get_pixmap", "Page.get_pixmap", hook=pixmap_hook)

    def raster_hook(args: tuple, kwargs: dict) -> None:
        probe.counts["raster_prepare.dpi%s" % getattr(args[0], "dpi", "?")] += 1

    probe.wrap(geometry.RasterPreparer, "prepare", "RasterPreparer.prepare", hook=raster_hook)
    probe.wrap(native.NativeExtractor, "extract", "NativeExtractor.extract")
    probe.wrap(orchestration, "normalize_page_output", "normalize_page_output")
    probe.wrap(orchestration, "_language_detection_sample", "language_detection_sample")
    probe.wrap(structured, "_native_elements", "structured._native_elements")
    probe.wrap(structured, "_table_elements", "structured._table_elements(pdfplumber)")
    probe.wrap(structured, "_ocr_structured_elements", "structured._ocr_structured_elements")
    probe.wrap(structured, "calculate_document_base_font_size", "structured.base_font_size")
    probe.wrap(searchable_pdf.SearchablePdfRenderer, "render", "SearchablePdfRenderer.render")
    probe.wrap(searchable_pdf, "_font_file_for_text", "searchable._font_file_for_text")

    # Tesseract: adapter-level calls and subprocesses.
    probe.wrap(tess_mod.TesseractAdapter, "__init__", "TesseractAdapter.__init__", phase=False)
    probe.wrap(tess_mod.TesseractAdapter, "initialize", "TesseractAdapter.initialize")
    probe.wrap(tess_mod.TesseractAdapter, "probe", "TesseractAdapter.probe")
    probe.wrap(tess_mod.TesseractAdapter, "_recognize_page", "TesseractAdapter._recognize_page")
    probe.wrap(ppocr_mod.PPOCRv6MediumAdapter, "__init__", "PPOCRv6MediumAdapter.__init__", phase=False)
    probe.wrap(ppocr_mod.PPOCRv6MediumAdapter, "initialize", "PPOCRv6MediumAdapter.initialize")
    probe.wrap(orchestration.OCRV2Worker, "__init__", "OCRV2Worker.__init__", phase=False)
    probe.wrap(orchestration.OCRV2Worker, "process_document", "OCRV2Worker.process_document", phase=False)

    original_run = tess_mod.run_hardened_subprocess

    def counted_run(command: Any, *args: Any, **kwargs: Any) -> Any:
        probe.counts["tesseract.subprocess"] += 1
        probe.live_tess += 1
        probe.max_live_tess = max(probe.max_live_tess, probe.live_tess)
        probe._stack.append("tesseract.subprocess(wait)")
        started = time.perf_counter()
        try:
            return original_run(command, *args, **kwargs)
        finally:
            probe.seconds["tesseract.subprocess"] += time.perf_counter() - started
            probe._stack.pop()
            probe.live_tess -= 1

    tess_mod.run_hardened_subprocess = counted_run

    # Every process spawn (tesseract, fc-match, anything else).
    original_init = subprocess.Popen.__init__

    def popen_init(self: Any, args: Any, *a: Any, **k: Any) -> None:
        exe = args[0] if isinstance(args, (list, tuple)) and args else str(args)
        probe.spawns.append(Path(str(exe)).name)
        original_init(self, args, *a, **k)

    subprocess.Popen.__init__ = popen_init  # type: ignore[method-assign]


def _page_raster_sizes(probe: Probe) -> None:
    import pymupdf

    original = pymupdf.Page.get_pixmap

    def sized(self: Any, *args: Any, **kwargs: Any) -> Any:
        pix = original(self, *args, **kwargs)
        probe.rasters.append({"w": pix.width, "h": pix.height, "bytes": pix.width * pix.height * pix.n})
        return pix

    pymupdf.Page.get_pixmap = sized  # type: ignore[method-assign]


def build_ops(processor: Any, pdf: Path, language: str, workdir: Path) -> dict[str, Any]:
    from platen_document.engine.contracts import Rect
    from platen_document.engine.markup import MarkupRegion

    def region_list() -> list[Any]:
        return [MarkupRegion(page_number=1, rect=Rect(x=10.0, y=10.0, width=300.0, height=200.0))]

    out = workdir / f"out-{pdf.stem}.pdf"
    marked = workdir / f"marked-{pdf.stem}.pdf"

    def searchable(result: Any = None) -> Any:
        return processor.make_searchable_pdf(pdf, out, language=language, result=result)

    def regions(result: Any = None) -> Any:
        return processor.apply_markup_regions(
            pdf, marked, action="highlight", regions=region_list(), mode="smart", language=language, result=result
        )

    def text_then(finisher: Any, reuse: bool) -> Any:
        from platen_document.engine.validation import OCRProfile

        profile = OCRProfile.SEARCHABLE_PDF_V2 if finisher is searchable else OCRProfile.OCR_TEXT_V2
        first = processor.extract_text(pdf, language=language, profile=profile)
        return finisher(first if reuse else None)

    return {
        "extract_text": lambda: processor.extract_text(pdf, language=language),
        "extract_text_auto": lambda: processor.extract_text(
            pdf, language="auto", language_mode="AUTO", languages=("eng", "sin")),
        "extract_document": lambda: processor.extract_document(pdf, language=language),
        "to_markdown": lambda: processor.to_markdown(pdf),
        "make_searchable_pdf": lambda: searchable(),
        "apply_markup": lambda: processor.apply_markup(pdf, marked, action="highlight", query="the", language=language),
        "apply_markup_regions": lambda: regions(),
        "scn_text_then_searchable_noreuse": lambda: text_then(searchable, False),
        "scn_text_then_searchable_reuse": lambda: text_then(searchable, True),
        "scn_text_then_regions_noreuse": lambda: text_then(regions, False),
        "scn_text_then_regions_reuse": lambda: text_then(regions, True),
    }


def run_cell(op: str, fixture: str, profile: bool) -> dict[str, Any]:
    probe = Probe()
    workdir = Path(tempfile.mkdtemp(prefix="platen-bench-"))
    try:
        import platen_document  # noqa: F401  (import cost excluded from op metrics)
        from platen_document import DocumentProcessor
        from platen_document.engine import adapters  # noqa: F401

        pdf, language = fixtures(workdir)[fixture]
        install(probe)
        _page_raster_sizes(probe)

        baseline_rss = probe.rss()
        t0, c0 = time.perf_counter(), time.process_time()
        processor = DocumentProcessor()
        ctor = {"wall_s": time.perf_counter() - t0, "cpu_s": time.process_time() - c0}
        ctor_counts = dict(probe.counts)
        probe.counts.clear()
        probe.seconds.clear()
        probe.spawns.clear()
        probe.rasters.clear()

        runner = build_ops(processor, pdf, language, workdir)[op]
        children0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        self0 = resource.getrusage(resource.RUSAGE_SELF)
        probe.start()
        profiler = cProfile.Profile() if profile else None
        wall0, cpu0 = time.perf_counter(), time.process_time()
        if profiler:
            profiler.enable()
        error = None
        try:
            runner()
        except Exception as exc:  # recorded, never hidden
            error = f"{type(exc).__name__}: {exc}"[:300]
        if profiler:
            profiler.disable()
        wall = time.perf_counter() - wall0
        cpu = time.process_time() - cpu0
        probe.stop()
        children1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        self1 = resource.getrusage(resource.RUSAGE_SELF)

        result: dict[str, Any] = {
            "op": op,
            "fixture": fixture,
            "pdf_bytes": pdf.stat().st_size,
            "error": error,
            "wall_s": round(wall, 3),
            "cpu_python_s": round(cpu, 3),
            "cpu_children_s": round(
                (children1.ru_utime + children1.ru_stime) - (children0.ru_utime + children0.ru_stime), 3
            ),
            "peak_rss_mb": round(self1.ru_maxrss / 1024, 1),
            "baseline_rss_mb": round(baseline_rss / 1024 / 1024, 1),
            "peak_rss_delta_mb": round(max(0, probe.peak_rss - baseline_rss) / 1024 / 1024, 1),
            "child_peak_rss_mb": round(children1.ru_maxrss / 1024, 1),
            "ctor": {k: round(v, 3) for k, v in ctor.items()} | {"counts": ctor_counts},
            "counts": dict(probe.counts),
            "seconds": {k: round(v, 3) for k, v in probe.seconds.items()},
            "spawns": dict(Counter(probe.spawns)),
            "max_concurrent_tesseract": probe.max_live_tess,
            "rasters": {
                "count": len(probe.rasters),
                "total_mb": round(sum(r["bytes"] for r in probe.rasters) / 1024 / 1024, 1),
                "largest": max(probe.rasters, key=lambda r: r["bytes"], default=None),
            },
            "phase_peak_rss_mb": {
                k: round(v / 1024 / 1024, 1) for k, v in sorted(probe.phase_peak.items(), key=lambda kv: -kv[1])
            },
            "phase_wall_s": {k: round(v, 3) for k, v in sorted(probe.phase_time.items(), key=lambda kv: -kv[1])},
            "page_loop_sequential": True if probe.max_live_tess <= 1 else False,
        }
        del self0
        if profiler:
            result["hotspots"] = hotspots(profiler, wall)
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def hotspots(profiler: cProfile.Profile, wall: float, limit: int = 25) -> dict[str, Any]:
    stats = pstats.Stats(profiler)
    rows = []
    for (filename, line, name), (cc, nc, tt, ct, _callers) in stats.stats.items():  # type: ignore[attr-defined]
        short = filename
        for marker in ("platen_document/", "site-packages/"):
            if marker in filename:
                short = filename.split(marker, 1)[1] if marker != "platen_document/" else "platen_document/" + filename.split(marker, 1)[1]
                break
        rows.append({"fn": f"{short}:{name}", "calls": nc, "tottime_s": round(tt, 4), "cumtime_s": round(ct, 4)})
    by_cum = sorted(rows, key=lambda r: -r["cumtime_s"])[:limit]
    by_tot = sorted(rows, key=lambda r: -r["tottime_s"])[:limit]
    for row in by_cum + by_tot:
        row["share_of_wall_pct"] = round(100 * row["cumtime_s"] / wall, 1) if wall else 0.0
        row["tot_share_pct"] = round(100 * row["tottime_s"] / wall, 1) if wall else 0.0
    return {"by_cumulative": by_cum, "by_tottime": by_tot}


# --------------------------------------------------------------------------
# Parent-side drivers
# --------------------------------------------------------------------------


def _child(op: str, fixture: str, profile: bool, timeout: int = 900) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env.setdefault("OMP_THREAD_LIMIT", "1")  # keep tesseract CPU attribution simple
    command = [sys.executable, str(Path(__file__).resolve()), "--cell", op, fixture] + (["--profile"] if profile else [])
    completed = subprocess.run(command, capture_output=True, text=True, env=env, timeout=timeout)
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"op": op, "fixture": fixture, "error": "CHILD_FAILED: " + completed.stderr[-300:]}


def cmd_run(args: argparse.Namespace) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    cells = [(op, fx) for op, fxs in MATRIX.items() for fx in fxs if not args.only or args.only in op]
    if args.fixture:
        cells = [(op, fx) for op, fx in cells if fx == args.fixture]
    results = []
    print(f"{'operation':36} {'fixture':16} {'wall':>7} {'cpuPy':>7} {'cpuTess':>8} {'peakΔMB':>8} {'rast':>4} {'tessSp':>6} {'probe':>5} {'open':>4} {'plumb':>5}")
    for op, fixture in cells:
        result = _child(op, fixture, profile=False)
        results.append(result)
        c = result.get("counts", {})
        print(
            f"{op:36} {fixture:16} {result.get('wall_s', 0):7.2f} {result.get('cpu_python_s', 0):7.2f} "
            f"{result.get('cpu_children_s', 0):8.2f} {result.get('peak_rss_delta_mb', 0):8.1f} "
            f"{result.get('rasters', {}).get('count', 0):4} {c.get('tesseract.subprocess', 0):6} "
            f"{c.get('TesseractAdapter.probe', 0):5} {c.get('pymupdf.open', 0):4} {c.get('pdfplumber.open', 0):5}"
            + (f"  ERROR {result['error'][:60]}" if result.get("error") else "")
        )
    (OUT / "baseline.json").write_text(json.dumps({"results": results}, indent=2, sort_keys=True) + "\n")
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    cells = [tuple(item.split(":", 1)) for item in args.cells]
    merged: dict[str, Any] = {}
    for op, fixture in cells:
        result = _child(op, fixture, profile=True)
        merged[f"{op}:{fixture}"] = result
        print(f"\n=== {op} on {fixture}: wall {result.get('wall_s')}s  cpu(py) {result.get('cpu_python_s')}s  "
              f"cpu(tesseract) {result.get('cpu_children_s')}s  peakΔ {result.get('peak_rss_delta_mb')}MB")
        hs = result.get("hotspots", {})
        print("-- top by cumulative time --")
        for row in hs.get("by_cumulative", [])[: args.top]:
            print(f"  {row['share_of_wall_pct']:5.1f}%  cum {row['cumtime_s']:7.3f}s  tot {row['tottime_s']:7.3f}s  calls {row['calls']:6}  {row['fn']}")
        print("-- top by own time --")
        for row in hs.get("by_tottime", [])[: args.top]:
            print(f"  {row['tot_share_pct']:5.1f}%  tot {row['tottime_s']:7.3f}s  calls {row['calls']:6}  {row['fn']}")
        print("-- peak RSS by phase (MB; baseline %.0f) --" % result.get("baseline_rss_mb", 0))
        for name, value in list(result.get("phase_peak_rss_mb", {}).items())[:8]:
            print(f"  {value:8.1f}  {name}")
    (OUT / "profile.json").write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n")
    return 0


def _behavioral(value: Any, in_artifact: bool = False) -> Any:
    if isinstance(value, dict):
        return {k: _behavioral(v, in_artifact or k == "artifact") for k, v in value.items()
                if not (in_artifact and k == "byte_length")}
    if isinstance(value, list):
        return [_behavioral(v, in_artifact) for v in value]
    return value


def _parity_projection(summary: dict[str, Any]) -> dict[str, Any]:
    # Input hashes of derived PDFs are not behavioural; compare outputs only.
    return {case["case"]: {"internal": _behavioral(case.get("internal")), "sdk": _behavioral(case.get("sdk"))}
            for case in summary["cases"]}


def cmd_parity(args: argparse.Namespace) -> int:
    """Run the unmodified run_parity.py from a temp layout and compare to the saved baseline."""
    layout = Path(tempfile.mkdtemp(prefix="platen-parity-"))
    try:
        sdk = layout / "platen-document"
        (sdk / "benchmarks").mkdir(parents=True)
        shutil.copy2(ROOT / "benchmarks" / "run_parity.py", sdk / "benchmarks" / "run_parity.py")
        (sdk / "src").symlink_to(ROOT / "src")
        # run_parity expects ../platen/{pdfnest-worker, pdfnest/tests/fixtures}
        (layout / "platen").symlink_to(ROOT.parent)
        completed = subprocess.run(
            [args.python or sys.executable, str(sdk / "benchmarks" / "run_parity.py")], capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, timeout=1800,
        )
        print(completed.stdout.strip()[-400:])
        summary_path = sdk / "output" / "extraction-parity-01" / "parity-summary.json"
        if not summary_path.exists():
            print("parity run produced no summary:\n" + completed.stderr[-600:])
            return 2
        summary = json.loads(summary_path.read_text())
        projection = _parity_projection(summary)
        for case in summary["cases"]:
            if not case.get("match"):
                print(f"  case {case['case']}: internal={case['internal'].get('error')} sdk={case['sdk'].get('error')} {case.get('mismatches')}")
        OUT.mkdir(parents=True, exist_ok=True)
        baseline = OUT / "parity-baseline.json"
        if args.save:
            baseline.write_text(json.dumps(projection, indent=2, sort_keys=True) + "\n")
            print(f"saved baseline: {baseline} (sha256 {hashlib.sha256(baseline.read_bytes()).hexdigest()[:16]})")
            return 0 if summary.get("all_cases_matched") else 1
        if not baseline.exists():
            print("no saved baseline; run with --save first")
            return 2
        saved = json.loads(baseline.read_text())
        diffs = [case for case in sorted(set(saved) | set(projection)) if saved.get(case) != projection.get(case)]
        print(f"internal-vs-sdk all_cases_matched={summary.get('all_cases_matched')}  "
              f"cases={len(projection)}  changed_vs_baseline={diffs or 'none'}")
        return 0 if summary.get("all_cases_matched") and not diffs else 1
    finally:
        shutil.rmtree(layout, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cell", nargs=2, metavar=("OP", "FIXTURE"), help=argparse.SUPPRESS)
    parser.add_argument("--profile", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run")
    run.add_argument("--only", help="substring filter on operation name")
    run.add_argument("--fixture")
    prof = sub.add_parser("profile")
    prof.add_argument("cells", nargs="+", help="op:fixture, e.g. extract_text:scanned-3page")
    prof.add_argument("--top", type=int, default=12)
    par = sub.add_parser("parity")
    par.add_argument("--python", default=str(ROOT.parent / "pdfnest-worker" / ".venv" / "bin" / "python"),
                     help="interpreter for run_parity.py; the frozen internal engine needs the pdfnest-worker venv")
    par.add_argument("--save", action="store_true", help="store the current result as the baseline")
    args = parser.parse_args(argv)
    if args.cell:
        print(json.dumps(run_cell(args.cell[0], args.cell[1], args.profile)))
        return 0
    return {"run": cmd_run, "profile": cmd_profile, "parity": cmd_parity}.get(args.command or "run", cmd_run)(
        args if args.command else argparse.Namespace(only=None, fixture=None)
    )


if __name__ == "__main__":
    raise SystemExit(main())
