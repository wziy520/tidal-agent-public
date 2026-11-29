"""E5-T4: DR drill orchestration and restore helpers (dry-run first)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from conftest import REPO_ROOT, SCRIPTS_DIR
from dr.drill import (
    DrillObservation,
    DrillPlan,
    DrillThresholds,
    run_drill,
)
from dr.drill import (
    main as drill_main,
)
from restore.restore_minio import (
    MinioRestorePlan,
    build_minio_commands,
    validate_minio_plan,
)
from restore.restore_pg import (
    RestorePlan,
    build_restore_commands,
    validate_restore_plan,
)
from restore.restore_pg import (
    main as restore_pg_main,
)


def _plan(tmp_path: Path, **overrides: object) -> DrillPlan:
    values: dict[str, object] = {
        "restore_namespace": "tidal-dr-restore",
        "evidence_dir": tmp_path / "evidence",
        "backup_bucket": "tidal-backup",
        "pg_dsn": "postgresql://tidal@pg:5432/tidal",
        "source_cluster": "tidal-pg",
        "backup_age_seconds": 120.0,
        "thresholds": DrillThresholds(rto_minutes=30, rpo_minutes=5),
        "dry_run": True,
        "run_id": "drill-test",
    }
    values.update(overrides)
    return DrillPlan(**values)  # type: ignore[arg-type]


def test_drill_dry_run_success_reports_rto_rpo(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    result = run_drill(
        plan,
        DrillObservation(rto_seconds=1200, rpo_seconds=120),
    )
    assert result.success is True
    assert result.exit_code == 0
    assert result.rto_seconds == 1200
    assert result.rpo_seconds == 120
    assert [step.name for step in result.steps] == [
        "preflight",
        "snapshot",
        "restore",
        "verify",
        "smoke",
    ]
    assert all(step.ok for step in result.steps)

    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["success"] is True
    assert report["rto_seconds"] == 1200
    assert report["rpo_seconds"] == 120
    assert report["thresholds"] == {"rto_seconds": 1800, "rpo_seconds": 300}
    assert report["run_id"] == "drill-test"
    assert report["steps"][0]["name"] == "preflight"
    markdown = result.report_path.with_suffix(".md").read_text(encoding="utf-8")
    assert "RTO" in markdown and "RPO" in markdown
    metrics = (result.report_path.parent / "dr_drill.prom").read_text(encoding="utf-8")
    assert "dr_drill_success 1" in metrics
    assert "dr_drill_duration_seconds 1200" in metrics


def test_drill_fails_when_rto_exceeds_threshold(tmp_path: Path) -> None:
    result = run_drill(
        _plan(tmp_path),
        DrillObservation(rto_seconds=2400, rpo_seconds=120),
    )
    assert result.success is False
    assert result.exit_code == 1
    restore_step = next(step for step in result.steps if step.name == "restore")
    assert restore_step.ok is False
    assert "rto" in restore_step.detail.lower()


def test_drill_fails_when_rpo_exceeds_threshold(tmp_path: Path) -> None:
    result = run_drill(
        _plan(tmp_path),
        DrillObservation(rto_seconds=600, rpo_seconds=900),
    )
    assert result.success is False
    assert result.exit_code == 1


def test_drill_fails_when_verification_fails(tmp_path: Path) -> None:
    result = run_drill(
        _plan(tmp_path),
        DrillObservation(
            rto_seconds=600,
            rpo_seconds=60,
            verification_failures=("audit_chain_mismatch", "row_count_mismatch"),
        ),
    )
    assert result.success is False
    assert result.exit_code == 1
    verify_step = next(step for step in result.steps if step.name == "verify")
    assert verify_step.ok is False
    assert "audit_chain_mismatch" in verify_step.detail


def test_drill_rejects_production_restore_namespace(tmp_path: Path) -> None:
    for namespace in ("tidal-system", "prod-drill", "production"):
        result = run_drill(
            _plan(tmp_path, restore_namespace=namespace),
            DrillObservation(rto_seconds=60, rpo_seconds=10),
        )
        assert result.success is False
        assert result.exit_code == 1
        preflight = next(step for step in result.steps if step.name == "preflight")
        assert preflight.ok is False


def test_drill_cli_dry_run_exit_codes(tmp_path: Path) -> None:
    evidence = tmp_path / "cli-evidence"
    code = drill_main(
        [
            "--dry-run",
            "--restore-namespace",
            "tidal-dr-restore",
            "--evidence-dir",
            str(evidence),
            "--backup-bucket",
            "tidal-backup",
            "--observed-rto-seconds",
            "1200",
            "--observed-rpo-seconds",
            "60",
            "--run-id",
            "cli-ok",
        ]
    )
    assert code == 0
    assert list(evidence.glob("*.json"))

    code = drill_main(
        [
            "--dry-run",
            "--restore-namespace",
            "tidal-dr-restore",
            "--evidence-dir",
            str(evidence),
            "--backup-bucket",
            "tidal-backup",
            "--observed-rto-seconds",
            "9999",
            "--observed-rpo-seconds",
            "60",
            "--run-id",
            "cli-fail",
        ]
    )
    assert code == 1


def test_restore_pg_commands_and_production_guard() -> None:
    plan = RestorePlan(
        backup_path="/backups/tidal.dump",
        target_namespace="tidal-dr-restore",
        pg_dsn="postgresql://tidal@pg:5432/tidal",
        jobs=4,
    )
    validate_restore_plan(plan)
    commands = build_restore_commands(plan)
    flattened = [" ".join(command) for command in commands]
    assert any("pg_restore" in command for command in flattened)
    assert any("--jobs 4" in command for command in flattened)
    assert any(command.startswith("psql ") for command in flattened)

    for namespace in ("tidal-system", "prod-restore", "production"):
        guarded = RestorePlan(
            backup_path="/backups/tidal.dump",
            target_namespace=namespace,
            pg_dsn="postgresql://tidal@pg:5432/tidal",
        )
        with pytest.raises(ValueError):
            validate_restore_plan(guarded)
    forced = RestorePlan(
        backup_path="/backups/tidal.dump",
        target_namespace="tidal-system",
        pg_dsn="postgresql://tidal@pg:5432/tidal",
        force_prod=True,
    )
    validate_restore_plan(forced)


def test_restore_pg_dry_run_masks_password(capsys: pytest.CaptureFixture[str]) -> None:
    code = restore_pg_main(
        [
            "--backup-path",
            "/backups/tidal.dump",
            "--target-namespace",
            "tidal-dr-restore",
            "--pg-dsn",
            "postgresql://tidal:super-secret@pg:5432/tidal",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert "super-secret" not in output
    assert "***" in output
    assert "pg_restore" in output


def test_restore_minio_commands_and_production_guard() -> None:
    plan = MinioRestorePlan(
        source="s3://tidal-backup/pg",
        target="s3://tidal-dr-restore",
        endpoint="https://s3.internal",
    )
    validate_minio_plan(plan)
    commands = build_minio_commands(plan)
    flattened = [" ".join(command) for command in commands]
    assert any(command.startswith("mc alias set") for command in flattened)
    assert any("mc mirror --preserve" in command for command in flattened)

    with pytest.raises(ValueError):
        validate_minio_plan(
            MinioRestorePlan(
                source="s3://tidal-backup/pg",
                target="s3://tidal-production",
                endpoint="https://s3.internal",
            )
        )


def test_drill_shell_entrypoint_is_executable() -> None:
    wrapper = REPO_ROOT / "scripts" / "dr_drill.sh"
    assert wrapper.is_file()
    assert os.stat(wrapper).st_mode & stat.S_IXUSR
    text = wrapper.read_text(encoding="utf-8")
    assert "dr.drill" in text


def test_script_packages_exist() -> None:
    assert (SCRIPTS_DIR / "dr" / "__init__.py").is_file()
    assert (SCRIPTS_DIR / "restore" / "__init__.py").is_file()