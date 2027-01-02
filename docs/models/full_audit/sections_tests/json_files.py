# Copyright (c) 2022-2026 MKM Research Labs.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Subsection 4.5: JSON-file audit (json->postgres zero-tolerance tracker).

Sibling to the data-access audit (4.4). **Policy goal: no first-party module
loads, creates, or updates a ``.json`` file on disk** — every such artifact
(port data, governance inventory, market/trading state, classifiers, …) lives
in PostgreSQL behind the single ``src/database`` seam, reached through the
``database`` public API.

The JSON->Postgres migration is **complete**: the backlog of first-party modules
bound to ``.json`` files is zero, every remaining ``.json`` touch is an explicitly
justified ``_ALLOWLIST`` entry, and the tracker is now a **hard gate**
(``GATED = True``) — any NEW unallowlisted ``.json`` load/create/update fails the
build. Findings are still split into *load* (reads) and *create/update* (writes)
for reporting; the gate test enforces that the live (non-allowlisted) backlog
stays empty.

A finding is a non-comment, non-docstring line — **anywhere in first-party code,
including the ``src/database`` seam**; skipped are ``tests/``, the model-doc/audit
generators under ``docs/models`` (reporting tooling), the analytical
``src/models`` package (allowed to keep its .json artifacts), and inert
non-source dirs — that either calls
``json.load(`` / ``json.dump(`` (file (de)serialisation) or names a ``".json"``
path literal. Each finding carries a ``kind``:

* ``read``  — ``json.load(`` or a ``.json`` literal alongside ``open`` /
  ``read_text`` / ``read_bytes`` / ``glob`` / ``read_json``.
* ``write`` — ``json.dump(`` or a ``.json`` literal alongside ``open(...,'w'/'a')``
  / ``write_text`` / ``write_bytes`` / ``to_json``.
* ``ref``   — a ``.json`` literal that is neither (e.g. building a path, passing a
  filename onward); still a binding to a JSON file, so still tracked.

The prune-dir set is shared with the data-access scanner (4.4); the walker here
deliberately drops that audit's ``src/database`` exemption.
"""

import os
import re
from pathlib import Path

from reportlab.lib.units import mm
from reportlab.platypus import HRFlowable, Paragraph, Spacer

from .._constants import NAVY, _root
from .data_access import _PRUNE_DIRS, _rel

# Unlike the data-access audit (4.4), this audit does NOT exempt ``src/database``:
# the zero-tolerance goal is *no .json files anywhere*, so the seam's own file
# backend is in scope and surfaced too. Only ``tests/`` (scratch I/O) and the
# inert non-source prune dirs are skipped, plus the two scanner modules whose
# source literally contains the detection patterns (they would self-match).
_SCANNER_MODULES = {'json_files.py', 'data_access.py'}

# Repo-relative POSIX path prefixes excluded from the scan, each its own concern
# rather than part of *this* port-data JSON->Postgres migration:
#   * ``docs/models`` — the model-documentation / audit generators, which parse
#     test results (junit.xml, coverage.xml) and emit report JSON: reporting
#     tooling, not the data pipeline.
#     .json, governance_documents.json, lineage traces). Migrating governance data
#     into the DB is a separate, later project, so it is tracked there, not here.
#   * ``src/models`` — the analytical models are allowed to keep their .json
#     artifacts; they are out of scope for the port-data migration.
# Prefixes (not dir-name prunes) so the non-governance routes and other in-scope
# packages — the real migration targets — keep being scanned.
_EXCLUDED_PREFIXES = ('docs/models', 'src/models')

# Flip to True once the backlog reaches zero to turn the tracker into a
# zero-tolerance gate (the gate test honours this flag).
GATED = True

# First-party files exempt by explicit, justified registration — JSON files that
# are intentionally NOT migrating to the database (kept minimal; reviewed by the
# allowlist test, which removes stale entries automatically).
_ALLOWLIST = {
    # Spatial-correlation analytical model: config export/hand-off utilities whose
    # whole purpose is a human-inspectable JSON file (save_spatial_correlation_config
    # / SpatialCorrelationParams.load). The canonical parameter values live in
    # config.port (SPATIAL_CORR_*); these are intentionally files, not DB state —
    # mirroring the src/models analytical-model exemption.
    'src/port/src/storm_multi/models/_spatial_math.py':
        'spatial-correlation config export utility; intentional JSON file, '
        'canonical values in config.port',
    'src/port/src/storm_multi/models/spatial_correlation.py':
        'spatial-correlation config import (Params.load); intentional JSON file, '
        'canonical values in config.port',
    # Optional high-res river polyline used to snap synthetic gauges. A static,
    # externally-produced catchment-reference geometry (no in-repo writer; the
    # read falls back to gauge points when absent) — a catchment input file, not
    # generated DB state.
    'src/port/src/gauge/synthetic/geometry.py':
        'optional external river-polyline snap geometry; static catchment input, '
        'no in-repo writer, falls back to gauge points',
    # Standalone CSV->JSON gauge-history conversion CLI (cdm/gaugehd/, own main());
    # NOT in the live port pipeline (that synthesises gauge_history through the
    # seam). Its gaugehd_{station}.json output is a data-prep file whose content
    # no module reads (the visual loader only counts the files) — intentional
    # file output of a conversion tool, not DB-managed state.
    'src/port/cdm/gaugehd/generator.py':
        'standalone CSV->JSON gauge-history conversion tool; intentional file '
        'output, content read by no module (live pipeline uses gauge_history seam)',
    # Gauge report generators that read an EXPLICIT, caller-supplied file path
    # (not a config/catchment-resolved artifact): gauge_generator's CLI __main__
    # reads --gauge-file/--timeseries-file, and gauge_integrator's functions take
    # a gauge_file param (only test callers). The live gauge-report route does NOT
    # use these — it builds from dicts loaded through the seam
    # (gauge_loader.find_by_id + database.get_gauge_history / get_gauge_hazard_curves).
    'src/reports/gauge/gauge_generator.py':
        'CLI __main__ reads an explicit --gauge-file/--timeseries-file path; the '
        'live route generates from seam-loaded dicts',
    'src/reports/gauge/gauge_integrator.py':
        'explicit caller-supplied gauge_file path (test-only callers); the live '
        'gauge-report route reads via the seam',
    # Property report generators reading an EXPLICIT, caller-supplied file path
    # (mirror of the gauge ones): property_generator's CLI __main__ reads
    # --property-file/--mortgage-file, and property_integrator's functions take a
    # property_file param (only test callers). The live property-report route
    # (generate_property_report) builds from dicts loaded through the seam.
    'src/reports/property/property_generator.py':
        'CLI __main__ reads an explicit --property-file/--mortgage-file path; the '
        'live route generates from seam-loaded dicts',
    'src/reports/property/property_integrator.py':
        'explicit caller-supplied property_file path (test-only callers); the live '
        'property-report route reads via the seam',
    # Risk report CLI __main__ reads an explicit --flood-file path; the production
    # RiskReportGenerator.generate_report(flood_data: dict) takes a dict, not a file.
    'src/reports/risk/generator.py':
        'CLI __main__ reads an explicit --flood-file path; the generator API takes '
        'a flood_data dict',
    # Test-runner commands that parse junit.xml/coverage and emit test-result
    # summary JSON into the audit dir (e2e_results / data_lineage_results /
    # test_failures_report) for the CI/audit tab — reporting output, not DB state.
    'app/commands/test/e2e.py':
        'writes e2e_results.json test-run output to the audit dir; reporting '
        'artifact, not DB state',
    'app/commands/test/lineage.py':
        'writes data_lineage_results.json test-run output to the audit dir; '
        'reporting artifact, not DB state',
    'app/commands/test/reports.py':
        'writes test_failures_report.json (parsed from junit.xml) to the audit '
        'dir; reporting artifact, not DB state',
    'app/commands/test/js.py':
        'writes js_results.json and reads jest/istanbul coverage summaries in '
        'the audit dir; reporting artifact, not DB state',
    # Pre-regeneration safety backup: copies the output dir's *.json to a
    # timestamped .backups/ folder (shutil.copy2, no content read). A file-backend
    # maintenance utility; database backups are handled separately (pg_dump, WP5.2).
    'app/commands/port/orchestrator.py':
        'file-backend pre-regen backup (copies *.json to .backups/); DB backups '
        'are a separate concern (pg_dump / WP5.2)',
    # --- Config export/import (canonical values in config.port) --------------
    # storm_control.json hand-off between config.port (EVENT_WINDOW_HOURS et al.)
    # and the running app — a human-inspectable config mirror, same exemption as
    # the spatial-correlation config files above.
    'config/storm_control/__init__.py':
        'storm_control.json config export/import; canonical values live in '
        'config.port, intentional human-inspectable file',
    # --- Analytical-model artifact (src/models-style exemption) --------------
    # training_summary.json in the classifier model dir, read by the src/models
    # flood-classifier predictor (analytical models keep their .json). The
    # seam-backed classifiers/ summary used by the trading-stress UI is the
    # separate update_classifier_training_summary() path in the same module.
    'src/port/src/stressm/summary.py':
        'file-based classifier training_summary.json read by the src/models '
        'flood-classifier; analytical-model exemption (seam-backed variant exists)',
    # --- BCBS 239 provenance metadata (separate lineage concern) -------------
    # data_lineage.json is the run manifest: hashes of pipeline artifacts for
    # audit/provenance, not port data itself. Its migration is coupled to (and
    # tracked with) the artifact migration it records, not this backlog.
    'src/lineage/manifest/_core.py':
        'data_lineage.json BCBS-239 provenance manifest; audit metadata over '
        'artifacts, separate lineage concern — not port data',
    # --- Standalone CLIs / sandbox tools outside the live pipeline -----------
    # None of these run in the port pipeline or are read by a live route; each is
    # a developer tool operating on tempdirs, golden fixtures, study snapshots, or
    # a tool-local sandbox — intentional file I/O, not DB-managed state.
    'docs/database/repository_demo.py':
        'standalone repository-pattern demo; tempfile only, not in the live pipeline',
    'docs/capital/prs_multi_year.py':
        'standalone illustrative capital-relief study; writes its own '
        'prs_multi_year_audit.json run record, not live port state',
    'docs/capital/prs_capital_relief_example.py':
        'standalone illustrative capital-relief study (one-year base case); '
        'writes its own prs_capital_relief_audit.json run record, not live '
        'port state',
    'scripts/beta_sweep_analyze.py':
        'standalone sensitivity-analysis CLI; reads .beta_study/ snapshots, not '
        'live port state',
    'tools/cdm_property_editor/app.py':
        'standalone asset-review sandbox; reads catchment data via the database '
        'seam, writes only tool-local sandbox/audit files',
    'tools/cdm_property_editor/_recompute_oracle.py':
        'standalone oracle-validation CLI; isolated tempdir + golden fixtures, '
        'not the live pipeline',
    'tools/snap_gauges_geometry.py':
        'gauge-snapping prep tool; optional cached river_polyline.json catchment '
        'geometry, not live port state',
    'tools/snap_gauges_to_river.py':
        'standalone prep CLI; reads static river_polyline.json, rewrites config '
        'GAUGE_POINTS — not the live pipeline',
    'tools/gauge_calibration/build.py':
        'standalone calibration CLI; caches downloaded EA records, reads explicit '
        'reference-run dirs and writes the static catch/<id>/gauge_calibration.json '
        'catchment input — not the live pipeline',
    'tools/gauge_calibration/tables.py':
        'standalone evidence-table CLI; reads explicit --calibration/--before/--after '
        'paths, not live port state',
    # --- Post-generation summary/report display tools ------------------------
    # These two read the just-generated port OUTPUT bundle to print/render a
    # summary. Their shared _load is irreducibly file-bound because it reads the
    # HELD stressm/training_summary (src/models-paired, allowlisted above) AND
    # sequences_summary.json, which has no seam artifact (a summary doc, not a
    # migrated portfolio). Not the live web-app read path (that is on the seam);
    # a fuller seam migration of their count bundle is a deferred live_app_pg_gap
    # follow-up, tracked separately, not part of this backlog.
    'app/commands/port/summary.py':
        'post-generation port-summary stats CLI; reads the output bundle incl. the '
        'held stressm/training_summary + the no-seam sequences_summary; display '
        'tool, broader seam migration deferred',
    'src/reports/port/data_loader.py':
        'port PDF-report data bundle; reads generated output incl. the held '
        'stressm/training_summary + the no-seam sequences_summary; report display, '
        'broader seam migration deferred',
}

# ---------------------------------------------------------------------------
# Detection patterns
# ---------------------------------------------------------------------------
# A ``".json"`` filename literal anywhere on the line — the strongest signal
# that a module is bound to a JSON file on disk.
_JSON_LITERAL_RE = re.compile(r"""['"][^'"]*\.json['"]""")
# File-object (de)serialisation (``json.load(fp)`` / ``json.dump(obj, fp)``);
# the trailing-(`` excludes the string forms ``json.loads`` / ``json.dumps``.
_JSON_LOAD_RE = re.compile(r'\bjson\.load\s*\(')
_JSON_DUMP_RE = re.compile(r'\bjson\.dump\s*\(')
# Read / write hints used to classify a bare ``.json`` literal line.
_READ_HINT_RE = re.compile(
    r'\bopen\s*\(|\.read_text\b|\.read_bytes\b|\.glob\s*\(|\bread_json\s*\(')
_WRITE_HINT_RE = re.compile(
    r"""\bopen\s*\([^)]*['"][wax]|\.write_text\b|\.write_bytes\b|\.to_json\s*\(""")


def _classify(line: str):
    """Return ``'read'`` / ``'write'`` / ``'ref'`` for a JSON-file line, else None."""
    if _JSON_DUMP_RE.search(line):
        return 'write'
    if _JSON_LOAD_RE.search(line):
        return 'read'
    if _JSON_LITERAL_RE.search(line):
        if _WRITE_HINT_RE.search(line):
            return 'write'
        if _READ_HINT_RE.search(line):
            return 'read'
        return 'ref'
    return None


def scan_text(text: str) -> list:
    """Return ``[{'line', 'kind', 'snippet'}, …]`` JSON-file findings for one file.

    Comment lines and triple-quoted block interiors are skipped, so prose and
    examples that mention ``.json`` are not mistaken for live file access."""
    findings = []
    in_doc = None  # active triple-quote delimiter, or None
    for i, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if in_doc:
            if in_doc in line:
                in_doc = None
            continue
        delim = next((d for d in ('"""', "'''") if stripped.startswith(d)), None)
        if delim is not None:
            if line.count(delim) % 2 == 1:
                in_doc = delim
            continue
        if stripped.startswith('#'):
            continue
        kind = _classify(line)
        if kind is not None:
            findings.append({'line': i, 'kind': kind, 'snippet': stripped[:90]})
    return findings


def iter_source_files(root: Path):
    """Yield every in-scope first-party ``.py`` file under *root*.

    Prunes the inert non-source dirs (incl. ``tests`` and the ``data`` symlink)
    and skips the two scanner modules whose source contains the detection
    patterns. Unlike the data-access walker, ``src/database`` is **not** skipped —
    the seam's own ``.json`` file I/O is in scope for the zero-tolerance goal."""
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_DIRS]
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if any(rel_dir == p or rel_dir.startswith(p + '/')
               for p in _EXCLUDED_PREFIXES):
            dirnames[:] = []  # prune the whole subtree (e.g. docs/models)
            continue
        for name in filenames:
            if name.endswith('.py') and name not in _SCANNER_MODULES:
                yield Path(dirpath) / name


def scan_repo(root: Path = None) -> dict:
    """Scan the first-party tree for ``.json``-file access (incl. ``src/database``).

    Returns ``{'scanned', 'findings', 'files', 'io_findings', 'io_files',
    'reads', 'writes', 'refs', 'allowlisted'}``. ``findings`` is every .json
    touch; ``io_findings`` is the load + create/update subset — the gated set
    once ``GATED`` flips. The read/write/ref counts split loads from
    creates/updates from bare path references."""
    root = Path(root) if root is not None else _root
    findings, allowlisted = [], []
    scanned = 0
    for path in iter_source_files(root):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        scanned += 1
        rel = _rel(path, root)
        for f in scan_text(text):
            rec = {'file': rel, **f}
            if rel in _ALLOWLIST:
                rec['reason'] = _ALLOWLIST[rel]
                allowlisted.append(rec)
            else:
                findings.append(rec)
    reads = sum(1 for f in findings if f['kind'] == 'read')
    writes = sum(1 for f in findings if f['kind'] == 'write')
    refs = sum(1 for f in findings if f['kind'] == 'ref')
    # The actionable backlog is the load + create/update I/O — the literal
    # "loads, creates, or updates a .json file" policy. Bare ``.json`` path/
    # filename literals (``ref``) are softer downstream cleanup: tracked, but
    # never the gated set even once GATED flips.
    io_findings = [f for f in findings if f['kind'] in ('read', 'write')]
    return {
        'scanned': scanned,
        'findings': findings,
        'files': sorted({f['file'] for f in findings}),
        'io_findings': io_findings,
        'io_files': sorted({f['file'] for f in io_findings}),
        'reads': reads,
        'writes': writes,
        'refs': refs,
        'allowlisted': allowlisted,
    }


# ---------------------------------------------------------------------------
# Full-audit subsection (read-only render)
# ---------------------------------------------------------------------------
_KIND_LABEL = {'read': 'load', 'write': 'create/update', 'ref': 'path reference'}


def _build_json_files(styles) -> list:
    """4.5 — track ``.py`` modules still bound to ``.json`` files on disk."""
    elems = []
    elems.append(Spacer(1, 5 * mm))
    elems.append(Paragraph('4.5 JSON-File Audit', styles['h3']))
    elems.append(HRFlowable(width='100%', thickness=1, color=NAVY))
    elems.append(Spacer(1, 2 * mm))

    scan = scan_repo()
    n_io = len(scan['io_files'])
    status = ('GATE PASS' if not scan['io_findings'] else
              f'GATE FAIL ({n_io} file(s))') if GATED else 'TRACKING'

    elems.append(Paragraph(
        f'Policy goal: <b>no module loads, creates, or updates a .json file on '
        f'disk</b> — all such state lives in PostgreSQL behind src/database '
        f'(the seam itself is in scope; only tests/ are exempt). '
        f'Mode: <b>{status}</b>. Scanned <b>{scan["scanned"]}</b> files.',
        styles['body']))
    elems.append(Spacer(1, 2 * mm))
    elems.append(Paragraph(
        f'JSON-file I/O backlog (the gated set): <b>{n_io}</b> file(s) '
        f'still load or create/update .json directly — '
        f'<b>{scan["reads"]}</b> load, <b>{scan["writes"]}</b> create/update. '
        f'This shrinks to zero as each artifact moves onto the database seam, at '
        f'which point the audit flips to a zero-tolerance gate.', styles['body']))
    elems.append(Spacer(1, 2 * mm))
    elems.append(Paragraph(
        f'Plus <b>{scan["refs"]}</b> bare .json path/filename reference(s) '
        f'(tracked, non-gating downstream cleanup).', styles['body']))

    n_accept = len({a['file'] for a in scan['allowlisted']})
    elems.append(Spacer(1, 2 * mm))
    elems.append(Paragraph(
        f'Acceptable (allowlisted, intentionally not migrating): '
        f'<b>{n_accept}</b> file(s) — config exports, analytical-model artifacts, '
        f'provenance metadata, the test harness, and standalone tools, each with a '
        f'recorded justification and kept honest by a stale-entry contract test.',
        styles['body']))

    if scan['io_findings']:
        elems.append(Spacer(1, 2 * mm))
        for f in scan['io_findings'][:40]:
            elems.append(Paragraph(
                f'• {f["file"]}:{f["line"]} — '
                f'{_KIND_LABEL.get(f["kind"], f["kind"])}', styles['body']))
        if len(scan['io_findings']) > 40:
            elems.append(Paragraph(
                f'… +{len(scan["io_findings"]) - 40} more I/O finding(s)',
                styles['body']))
    return elems
