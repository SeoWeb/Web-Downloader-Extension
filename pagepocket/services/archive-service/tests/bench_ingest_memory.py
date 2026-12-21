#!/usr/bin/env python3
"""Memory benchmark for ArchiveServicer.IngestPage (fix-quota-meter-drift D8).

fix-quota-meter-drift tasks 3.1/3.6: measures the peak memory of the
IngestPage handler on a ~150 MB synthetic ingest. Task 3.1 recorded the
PRE-refactor baseline (296–303 MB one ingest / 490–491 MB two, direct
handler, see design.md Results); after the single-parse + byte-budget
refactor (tasks 3.3–3.5) the same script re-measures the handler so the
before/after comparison is apples-to-apples.

What it measures
----------------
The handler is called DIRECTLY (``ArchiveServicer().IngestPage(request, ctx)``
with a fake gRPC context — the same style as the unit tests), against a real
sqlite DB and a fake R2 that records only payload LENGTHS (never the bytes,
so the fake does not inflate RSS). No gRPC server/transport is involved: the
raw wire receive buffer (~150 MB in production, served with
``max_receive_message_length=256 MiB``) is NOT part of this measurement — the
parsed protobuf request object is.

Reported figures
----------------
- BASELINE_RSS_MB            RSS after imports + request construction, before
                             the ingest window (includes the resident request
                             objects, mirroring the production parsed-request
                             footprint).
- INGEST_WINDOW_PEAK_RSS_MB  peak RSS sampled inside the ingest window only
                             (background sampler thread reading /proc/self/
                             status VmRSS every ~2 ms).
- DELTA_RSS_MB               window peak − baseline ≈ handler-only growth.
- PEAK_RSS_MB                ru_maxrss — process-lifetime high-water mark
                             (Linux: kB). THE container-OOM-relevant number:
                             the kernel OOM killer sees total process RSS,
                             including request construction.
- VM_HWM_MB                  /proc VmHWM — kernel-side cross-check of the same
                             high-water mark (should match PEAK_RSS_MB).
- TRACEMALLOC_PEAK_MB        Python-level allocation peak (only with
                             --tracemalloc; adds overhead, off by default).

Targets from the change: <600 MB RSS for one ~150 MB ingest, <1 GB for two
concurrent ingests (production container limit is 1G; OOM kills today).

Usage
-----
    python3 tests/bench_ingest_memory.py --concurrency 1
    python3 tests/bench_ingest_memory.py --concurrency 2
    python3 tests/bench_ingest_memory.py --concurrency 1 --tracemalloc
    python3 tests/bench_ingest_memory.py --total-mb 30 --num-assets 60   # smoke

NOT collected by pytest: the repo has no pytest config, so default collection
patterns (``test_*.py`` / ``*_test.py``) apply and ``bench_*`` is skipped.

Pre-refactor note (measured): ``request.ByteSize()`` on the ~150 MB upb
message does a serialization-like pass and transiently allocates ~300 MB —
the bench avoids it so the cumulative peak reflects the handler, not a size
probe. Worth remembering for any production path that probes or copies whole
ingest requests.
"""

import argparse
import os
import platform
import random
import resource
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(_ROOT, "shared"))
sys.path.insert(0, os.path.join(_ROOT, "shared", "proto_generated"))
sys.path.insert(0, os.path.join(_ROOT, "services", "archive-service"))

# Stub boto3/botocore before servicer imports them (same convention as the
# test suite); servicer.R2Client is patched below, so nothing real is built.
sys.modules["boto3"] = MagicMock()
sys.modules["botocore"] = MagicMock()
sys.modules["botocore.config"] = MagicMock()

import archive_pb2
import models  # noqa: F401  -- register ORM tables on Base.metadata
import servicer
from db import Base

# ---------------------------------------------------------------------------
# Synthetic request construction
# ---------------------------------------------------------------------------

_VOCAB = [
    "lorem", "ipsum", "dolor", "sit", "amet", "consectetur", "adipiscing",
    "elit", "sed", "do", "eiusmod", "tempor", "incididunt", "ut", "labore",
    "et", "dolore", "magna", "aliqua", "enim", "ad", "minim", "veniam",
    "quis", "nostrud", "exercitation", "ullamco", "laboris", "nisi",
    "aliquip", "ex", "ea", "commodo", "consequat", "duis", "aute", "irure",
    "in", "reprehenderit", "voluptate", "velit", "esse", "cillum", "eu",
    "fugiat", "nulla", "pariatur", "excepteur", "sint", "occaecat",
    "cupidatat", "non", "proident", "sunt", "culpa", "qui", "officia",
    "deserunt", "mollit", "anim", "id", "est", "laborum", "curabitur",
    "pretium", "tincidunt", "lacus", "nulla", "gravida", "orci", "a",
    "odio", "nullam", "varius", "turpis", "et", "commodo", "pharetra",
    "est", "eros", "bibendum", "elit", "nec", "luctus", "magna", "felis",
]

# Repeating tag pattern (20 entries): 12 imgs, 3 css, 2 js, 2 videos, 1 audio.
# 300 assets -> 180/45/30/15/15/15 exactly.
_TAG_PATTERN = ["img"] * 12 + ["css"] * 3 + ["js"] * 2 + ["vid_mp4", "vid_webm", "audio"]
_KIND_SPECS = {
    "img": ("img_{i:04d}.jpg", "images/img_{i:04d}.jpg", "image/jpeg"),
    "css": ("css_{i:04d}.css", "css/css_{i:04d}.css", "text/css"),
    "js": ("js_{i:04d}.js", "js/js_{i:04d}.js", "application/javascript"),
    "vid_mp4": ("vid_{i:04d}.mp4", "media/vid_{i:04d}.mp4", "video/mp4"),
    "vid_webm": ("vid_{i:04d}.webm", "media/vid_{i:04d}.webm", "video/webm"),
    "audio": ("snd_{i:04d}.mp3", "audio/snd_{i:04d}.mp3", "audio/mpeg"),
}

MIN_ASSET_BYTES = 100_000
MAX_ASSET_BYTES = 870_000


def _asset_spec(num_assets):
    """Deterministic [(filename, html_reference, content_type), ...]."""
    spec = []
    for i in range(num_assets):
        kind = _TAG_PATTERN[i % len(_TAG_PATTERN)]
        filename_tpl, ref_tpl, content_type = _KIND_SPECS[kind]
        spec.append((filename_tpl.format(i=i), ref_tpl.format(i=i), content_type))
    return spec


def _tag_for(kind, ref, i):
    if kind == "img":
        return f'<img src="{ref}" alt="figure {i}">'
    if kind == "css":
        return f'<link rel="stylesheet" href="{ref}">'
    if kind == "js":
        return f'<script src="{ref}"></script>'
    if kind == "vid_mp4":
        return f'<source src="{ref}">'
    if kind == "vid_webm":
        return f'<source src="{ref}" type="video/webm">'
    return f'<audio controls src="{ref}"></audio>'


def _filler_paragraph(budget, rng):
    """One <p>…</p> block of at most ``budget`` bytes (word-boundary trimmed)."""
    if budget < 40:
        return ""
    words = []
    used = 3  # "<p>" + "</p>"
    while used < budget:
        w = _VOCAB[rng.randrange(len(_VOCAB))]
        if used + len(w) + 2 > budget:
            break
        words.append(w)
        used += len(w) + 1
    return "<p>" + " ".join(words) + "</p>"


def build_html(spec, target_bytes, rng):
    """Deterministic HTML (~target_bytes) with one reference per asset.

    Asset references use subdirectory paths (``images/img_0001.jpg``) while
    the asset map keys are bare filenames, so sanitise_and_rewrite exercises
    its basename fallback match — the production extension pushes look like
    this. <script> tags are included deliberately: they are rewritten first,
    then stripped (the current code's behavior).
    """
    header = (
        "<html><head><meta charset=\"utf-8\">"
        "<title>Archive Memory Benchmark — Synthetic Page</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "</head><body>"
    )
    footer = "</body></html>"
    tags = [_tag_for(_TAG_PATTERN[i % len(_TAG_PATTERN)], ref, i)
            for i, (_fn, ref, _ct) in enumerate(spec)]
    overhead = len(header) + len(footer) + 20 * len(spec)  # 20 ≈ <h2>/section
    filler_budget = max(0, target_bytes - sum(len(t) for t in tags) - overhead)
    per_section = filler_budget // max(1, len(tags))

    parts = [header]
    for i, tag in enumerate(tags):
        parts.append(f"<h2>Section {i}</h2>")
        parts.append(_filler_paragraph(per_section, rng))
        parts.append(tag)
    parts.append(footer)
    return "".join(parts).encode("utf-8")


def asset_sizes(num_assets, target_bytes, rng):
    """Deterministic per-asset sizes summing to ~target_bytes (varied, so the
    pseudo-random payload bytes are NOT compressible — no zlib-friendly
    patterns that would deflate the measurement)."""
    if num_assets < 1:
        return []
    sizes = [rng.randrange(MIN_ASSET_BYTES, MAX_ASSET_BYTES)
             for _ in range(num_assets - 1)]
    remaining = target_bytes - sum(sizes)
    if remaining >= MIN_ASSET_BYTES:
        sizes.append(remaining)
        return sizes
    # Params force the remainder out of range: scale proportionally instead.
    scale = target_bytes / sum(sizes)
    sizes = [max(MIN_ASSET_BYTES, int(s * scale)) for s in sizes]
    sizes.append(max(MIN_ASSET_BYTES, target_bytes - sum(sizes)))
    return sizes


# ---------------------------------------------------------------------------
# Fakes (handler-in-isolation support)
# ---------------------------------------------------------------------------

class _FakeContext:
    """Mimics the gRPC context surface IngestPage uses (same as the tests)."""

    def __init__(self):
        self._code = None
        self._details = None

    def set_code(self, code):
        self._code = code

    def set_details(self, details):
        self._details = details


class _FakeR2:
    """Stand-in for R2Client recording only payload LENGTHS — never the bytes
    themselves, so the fake cannot inflate the RSS measurement (the real
    client streams to the network without retaining the payload either)."""

    def __init__(self):
        self.bucket = "bench-bucket"
        self.client = MagicMock()  # read-side RPCs only; IngestPage never touches it
        self.uploads = []          # (key, length, content_type)
        self.upload_bytes = 0

    def upload(self, key, data, content_type="application/octet-stream"):
        self.uploads.append((key, len(data), content_type))
        self.upload_bytes += len(data)

    def delete(self, key):
        pass

    def delete_prefix(self, prefix):
        pass


class _RssSampler(threading.Thread):
    """Samples /proc/self/status VmRSS inside the ingest window only."""

    def __init__(self, interval=0.002):
        super().__init__(daemon=True)
        self.interval = interval
        self._stop_evt = threading.Event()
        self.peak_kib = 0

    @staticmethod
    def _read_status_kib(field):
        try:
            with open("/proc/self/status", "rb") as fh:
                for line in fh:
                    if line.startswith(field):
                        return int(line.split()[1])  # Linux: kB
        except (OSError, ValueError):
            pass
        return 0

    def run(self):
        while not self._stop_evt.is_set():
            rss = self._read_status_kib(b"VmRSS:")
            self.peak_kib = max(self.peak_kib, rss)
            self._stop_evt.wait(self.interval)

    def stop(self):
        self._stop_evt.set()
        self.join(timeout=5)


def vm_hwm_kib():
    """Kernel-side process RSS high-water mark (cross-check of ru_maxrss)."""
    return _RssSampler._read_status_kib(b"VmHWM:")


def current_rss_kib():
    """Current process RSS (Linux kB)."""
    return _RssSampler._read_status_kib(b"VmRSS:")


# ---------------------------------------------------------------------------
# Benchmark driver
# ---------------------------------------------------------------------------

def _worker(svc, request, barrier, results, idx):
    barrier.wait()  # start together — overlap the two ingest windows
    ctx = _FakeContext()
    t0 = time.perf_counter()
    try:
        resp = svc.IngestPage(request, ctx)
        results[idx] = {
            "success": resp.success,
            "page_id": resp.page_id,
            "code": ctx._code,
            "details": ctx._details,
            "duration_s": time.perf_counter() - t0,
        }
    except Exception as exc:  # noqa: BLE001 — a failing worker must not kill the measurement window
        results[idx] = {
            "success": False, "page_id": "", "code": None,
            "details": f"{type(exc).__name__}: {exc}",
            "duration_s": time.perf_counter() - t0,
        }


def run_benchmark(args):
    os.environ.pop("REDIS_URL", None)  # cache disabled — no Redis on the bench path

    tmp = tempfile.mkdtemp(prefix="bench-ingest-")
    from sqlalchemy import create_engine as ce
    # File-backed sqlite (in-memory sqlite is per-thread with the default
    # pool, which would give each worker an EMPTY database). Shared across
    # threads for the --concurrency 2 mode.
    engine = ce(
        f"sqlite:///{tmp}/bench.db",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    fake_r2 = _FakeR2()

    n = args.concurrency
    html_bytes_target = int(args.html_mb * 1024 * 1024)
    assets_bytes_target = int(args.total_mb * 1024 * 1024) - html_bytes_target

    print(f"Building {n} synthetic request(s): ~{args.total_mb:.1f} MB total "
          f"(~{args.html_mb:.1f} MB HTML + ~{assets_bytes_target / 1024 / 1024:.1f} MB "
          f"across {args.num_assets} assets)...", flush=True)
    build_start = time.perf_counter()
    requests = []
    infos = []
    for i in range(n):
        req, info = build_incremental_request(
            user_id=f"bench-user-{i}",
            extension_job_id=str(uuid.uuid4()),
            html=html_for_seed(args, i),
            num_assets=args.num_assets,
            seed=args.seed + i,
            assets_bytes_target=assets_bytes_target,
            title=args.request_title,
        )
        requests.append(req)
        infos.append(info)
    build_s = time.perf_counter() - build_start
    request_bytes = sum(info["total_bytes"] for info in infos)
    print(f"Requests built in {build_s:.1f}s "
          f"(total payload {request_bytes / 1024 / 1024:.1f} MB).", flush=True)

    with patch("servicer.get_engine", return_value=engine), \
         patch("servicer.R2Client", return_value=fake_r2), \
         patch("servicer._get_search_stub", return_value=None):
        svc = servicer.ArchiveServicer()

        baseline_rss_kib = current_rss_kib()
        baseline_ru_maxrss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        if args.tracemalloc:
            import tracemalloc
            tracemalloc.start()

        sampler = _RssSampler()
        sampler.start()
        barrier = threading.Barrier(n)
        results = [None] * n
        threads = [
            threading.Thread(target=_worker, args=(svc, requests[i], barrier, results, i))
            for i in range(n)
        ]
        window_start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        window_s = time.perf_counter() - window_start
        sampler.stop()
        window_peak_kib = sampler.peak_kib

        py_peak = py_current = None
        if args.tracemalloc:
            import tracemalloc
            py_current, py_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    ru_maxrss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    # ---- sanity + result lines -------------------------------------------
    expected_uploads = args.num_assets * n + 2 * n  # assets + index.html + meta.json per ingest
    ok = all(r and r["success"] for r in results) and len(fake_r2.uploads) == expected_uploads

    def mib(kib):
        return kib / 1024.0

    print()
    print("---- BENCHMARK SUMMARY (machine-readable) ----")
    print(f"PYTHON={platform.python_version()}")
    import bs4
    import lxml.etree
    print(f"BS4={bs4.__version__} LXML={'.'.join(map(str, lxml.etree.LXML_VERSION))}")
    print(f"REQUEST_TOTAL_MB={request_bytes / 1024 / 1024:.1f}")
    print(f"HTML_MB={infos[0]['html_bytes'] / 1024 / 1024:.1f} (per request)")
    print(f"ASSETS={sum(i['asset_count'] for i in infos)} "
          f"ASSETS_MB={sum(i['assets_bytes'] for i in infos) / 1024 / 1024:.1f} (total)")
    print(f"CONCURRENCY={n}")
    print(f"TITLE_FALLBACK_EXERCISED={'no' if args.request_title else 'yes'}")
    print(f"BASELINE_RSS_MB={mib(baseline_rss_kib):.1f}")
    print(f"INGEST_WINDOW_PEAK_RSS_MB={mib(window_peak_kib):.1f}")
    print(f"DELTA_RSS_MB={mib(window_peak_kib - baseline_rss_kib):.1f}")
    print(f"PEAK_RSS_MB={mib(ru_maxrss_kib):.1f}")
    print(f"VM_HWM_MB={mib(vm_hwm_kib()):.1f}")
    print(f"BASELINE_RU_MAXRSS_MB={mib(baseline_ru_maxrss_kib):.1f}")
    if py_peak is not None:
        print(f"TRACEMALLOC_PEAK_MB={py_peak / 1024 / 1024:.1f}")
        print(f"TRACEMALLOC_CURRENT_MB={py_current / 1024 / 1024:.1f}")
    print(f"DURATION_S={window_s:.2f}")
    print(f"UPLOADS={len(fake_r2.uploads)} EXPECTED={expected_uploads} UPLOADED_MB={fake_r2.upload_bytes / 1024 / 1024:.1f}")
    for i, r in enumerate(results):
        status = "OK" if r and r["success"] else "FAILED"
        detail = "" if r and r["success"] else f" ({r['code']} {r['details']})"
        print(f"INGEST_{i}={status} duration_s={r['duration_s']:.2f}{detail}")
    print(f"RESULT={'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


def html_for_seed(args, i):
    """Deterministic HTML per request index (seeded independently)."""
    rng = random.Random(args.seed + i)
    spec = _asset_spec(args.num_assets)
    return build_html(spec, int(args.html_mb * 1024 * 1024), rng)


def build_incremental_request(*, user_id, extension_job_id, html, num_assets,
                              seed, assets_bytes_target, title=""):
    """Incremental request fill: one randbytes buffer at a time, released into
    the message immediately (never a second full 145 MB copy).

    Returns ``(request, size_info)``. Size info is accumulated during
    construction because ``request.ByteSize()`` must be avoided: the upb
    (C++ protobuf) implementation does a serialization-like pass over a
    ~150 MB message and transiently allocates ~300 MB, which would pollute
    the process RSS high-water mark before the ingest even runs.
    """
    rng = random.Random(seed)
    req = archive_pb2.IngestPageRequest(
        user_id=user_id,
        url="https://example.com/bench/synthetic-page",
        title=title,  # "" exercises the <title> fallback parse (worst case)
        html_content=html,
        extension_job_id=extension_job_id,
        plan="free",
    )
    spec = _asset_spec(num_assets)
    sizes = asset_sizes(num_assets, assets_bytes_target, rng)
    for (filename, _ref, content_type), size in zip(spec, sizes):
        data = rng.randbytes(size)
        asset = req.assets.add()
        asset.filename = filename
        asset.content_type = content_type
        asset.data = data
        del data  # release the temp copy immediately
    info = {
        "html_bytes": len(html),
        "assets_bytes": sum(sizes),
        "asset_count": len(sizes),
        "total_bytes": len(html) + sum(sizes),
    }
    return req, info


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--concurrency", type=int, default=1,
                   help="number of concurrent IngestPage calls in threads (1 or 2)")
    p.add_argument("--total-mb", type=float, default=150.0,
                   help="approximate total request size in MB (default 150)")
    p.add_argument("--html-mb", type=float, default=5.0,
                   help="approximate HTML document size in MB (default 5)")
    p.add_argument("--num-assets", type=int, default=300,
                   help="number of assets (default 300)")
    p.add_argument("--seed", type=int, default=42,
                   help="RNG seed (deterministic request payloads)")
    p.add_argument("--request-title", default="",
                   help="request title; empty (default) exercises the <title> fallback parse")
    p.add_argument("--tracemalloc", action="store_true",
                   help="also report the Python-level allocation peak (adds overhead)")
    args = p.parse_args()
    if args.concurrency < 1:
        p.error("--concurrency must be >= 1")
    if args.html_mb >= args.total_mb:
        p.error("--html-mb must be smaller than --total-mb")
    return args


if __name__ == "__main__":
    sys.exit(run_benchmark(parse_args()))
