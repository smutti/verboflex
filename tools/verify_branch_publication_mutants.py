"""Run five deliberate publication faults against an isolated copy of the source.

Requires VERBOFLEX_TEST_POSTGRES_ADMIN_URL pointing to disposable PostgreSQL with
pg_trgm. Does not edit the checkout or contact a real provider.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / "backend/.venv/bin/python"
BRANCH = "verboflex/services/branch_jobs.py"
OVERLAY = "verboflex/localization/writing/branch_overlay.py"
WORKER = "tests/integration/test_branch_refresh_recovery.py"
UNIT = "tests/unit/localization/writing/test_branch_overlay_qt.py"
MUTANTS = (
    (
        "obsolete import identity blocks",
        BRANCH,
        "or scope.active_execution_id is None",
        "or scope.active_execution_id != m.execution_id",
        WORKER + "::test_queued_approval_survives_an_unchanged_import",
    ),
    (
        "overwrite conflicting text",
        OVERLAY,
        "expected = prior.get(identity, op.expected_text)",
        "expected = value.display_text",
        UNIT + "::test_overlay_rejects_conflicting_missing_changed_or_ambiguous_values",
    ),
    (
        "ignore selected structure",
        OVERLAY,
        "or _selected_structure(old) != _selected_structure(value)",
        "or False",
        UNIT + "::test_overlay_rejects_conflicting_missing_changed_or_ambiguous_values",
    ),
    (
        "replay unrelated history",
        OVERLAY,
        "for op in operations:\n",
        "for op in previous + operations:\n",
        UNIT + "::test_historical_edits_to_other_keys_are_not_replayed",
    ),
    (
        "block already published text",
        OVERLAY,
        "if value.display_text == op.replacement_text:\n            continue",
        "if False:\n            continue",
        WORKER
        + "::test_qt_already_present_after_import_releases_queue_without_empty_commit",
    ),
)


def main() -> None:
    assert os.environ.get("VERBOFLEX_TEST_POSTGRES_ADMIN_URL"), (
        "Disposable test database required"
    )
    results = []
    with tempfile.TemporaryDirectory(
        prefix="verboflex-publication-mutants-"
    ) as temporary:
        root = Path(temporary)
        source = root / "src"
        shutil.copytree(ROOT / "backend/src", source)
        environment = {**os.environ, "PYTHONPATH": str(source)}
        for index, (name, filename, before, after, selection) in enumerate(MUTANTS):
            path = source / filename
            original = path.read_text()
            assert original.count(before) == 1, (name, "mutation target changed")
            path.write_text(original.replace(before, after))
            report, log = root / f"{index}.xml", root / f"{index}.log"
            try:
                # Prove this process resolves the copied module, not editable-install code.
                module = filename.removesuffix(".py").replace("/", ".")
                subprocess.run(
                    [
                        str(PYTHON),
                        "-c",
                        f"import {module} as m; assert m.__file__ == {str(path)!r}",
                    ],
                    env=environment,
                    cwd=ROOT / "backend",
                    check=True,
                    timeout=30,
                )
                with log.open("w") as stream:
                    result = subprocess.run(
                        [
                            str(PYTHON),
                            "-m",
                            "pytest",
                            selection,
                            "-q",
                            "--randomly-seed=42",
                            "--junitxml=" + str(report),
                        ],
                        cwd=ROOT / "backend",
                        env=environment,
                        stdout=stream,
                        stderr=subprocess.STDOUT,
                        check=False,
                        timeout=120,
                    )
                tree = ElementTree.parse(report)
                failures = tree.findall(".//testcase/failure")
                errors = tree.findall(".//testcase/error")
                assert result.returncode == 1 and failures and not errors, (
                    log.read_text()
                )
                results.append(
                    {
                        "mutant": name,
                        "executed": True,
                        "killed": True,
                        "failing_tests": len(failures),
                    }
                )
            finally:
                path.write_text(original)
        print(json.dumps({"mutants": results, "killed": len(results)}, indent=2))


if __name__ == "__main__":
    main()
