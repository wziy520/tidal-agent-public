"""Documentation deliverables: deploy README + production runbook."""

from __future__ import annotations

from conftest import REPO_ROOT

DEPLOY = REPO_ROOT / "deploy"
RUNBOOK = REPO_ROOT / "plans" / "specs" / "07-runbook.md"


def test_deploy_readme_only_markdown() -> None:
    assert (DEPLOY / "README.md").is_file()
    markdown = list(DEPLOY.rglob("*.md"))
    assert markdown == [DEPLOY / "README.md"], markdown


def test_deploy_readme_contents() -> None:
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    for keyword in (
        "helm",
        "kustomize",
        "docker compose",
        "memory",
        "loadgen",
        "HELM_BIN",
        "bootstrap.sh",
    ):
        assert keyword.lower() in text.lower(), keyword


def test_runbook_exists() -> None:
    assert RUNBOOK.is_file()


def test_runbook_required_sections() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    required = (
        "安装顺序",
        "Phase 0",
        "Phase 7",
        "1%",
        "10%",
        "全量",
        "回滚",
        "故障预案",
        "PostgreSQL",
        "资源预算",
        "etcd",
        "cpuset",
        "density",
        "PG 集成",
        "K8s e2e",
        "helm",
        "promtool",
    )
    for keyword in required:
        assert keyword in text, keyword


def test_runbook_notes_helm_binary_requirement() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "helm 渲染" in text or "HELM_BIN" in text


def test_runbook_five_questions() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "apiserver" in text and "etcd fsync" in text
    assert "Kueue 准入" in text
    assert "TPOT" in text
    assert "Job 状态回写" in text