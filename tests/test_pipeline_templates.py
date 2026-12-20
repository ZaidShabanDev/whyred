"""Text checks on the Azure DevOps YAML templates, so they don't drift from the code (no YAML parser needed)."""

import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
TEMPLATES_DIR = ROOT / "templates" / "azure-devops"
JOB_TEMPLATE = TEMPLATES_DIR / "whyred-job.yml"
STAGE_TEMPLATE = TEMPLATES_DIR / "whyred-stage.yml"


def parameter_names(template: Path) -> list[str]:
    return re.findall(r"^  - name: (\w+)$", template.read_text(encoding="utf-8"), flags=re.MULTILINE)


def test_every_whyred_variable_the_job_sets_is_read_by_whyred():
    template_names = set(re.findall(r"\b(WHYRED_\w+):", JOB_TEMPLATE.read_text(encoding="utf-8")))
    source = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "src" / "whyred").rglob("*.py"))

    assert template_names
    assert {name for name in template_names if f'"{name}"' not in source} == set()


def test_the_job_maps_the_job_token_and_runs_whyred():
    text = JOB_TEMPLATE.read_text(encoding="utf-8")

    assert "SYSTEM_ACCESSTOKEN: $(System.AccessToken)" in text
    assert "continueOnError: true" in text
    assert "--all-extras whyred run --dry-run" in text
    assert re.search(r"--all-extras whyred run$", text, flags=re.MULTILINE)


def test_the_stage_template_passes_on_every_job_parameter():
    job_only = {"dependsOn", "condition", "jobName"}
    stage_text = STAGE_TEMPLATE.read_text(encoding="utf-8")

    for name in set(parameter_names(JOB_TEMPLATE)) - job_only:
        assert name in parameter_names(STAGE_TEMPLATE), name
        assert f"{name}: ${{{{ parameters.{name} }}}}" in stage_text, name


def test_templates_have_no_tabs():
    # YAML does not allow tabs for indentation.
    for template in TEMPLATES_DIR.rglob("*.yml"):
        assert "\t" not in template.read_text(encoding="utf-8"), template.name
