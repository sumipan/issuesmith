import yaml


def _ci_jobs(pytestconfig):
    path = pytestconfig.rootpath / ".github" / "workflows" / "ci.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def test_ok_job_needs_every_other_job(pytestconfig):
    jobs = _ci_jobs(pytestconfig)
    expected = set(jobs) - {"ok"}
    actual = set(jobs["ok"]["needs"])
    missing = expected - actual
    assert actual == expected, f"ok.needs missing jobs: {', '.join(sorted(missing))}"


def test_ok_expression_checks_every_needed_job(pytestconfig):
    ok = _ci_jobs(pytestconfig)["ok"]
    text = "\n".join(step.get("run", "") for step in ok["steps"])
    missing = [j for j in ok["needs"] if f"needs.{j}.result" not in text]
    assert not missing, f"ok expression does not check: {', '.join(missing)}"


def test_no_step_name_mentions_a_coverage_floor(pytestconfig):
    jobs = _ci_jobs(pytestconfig)
    offenders = []
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            name = step.get("name", "")
            if "coverage floor" in name.lower():
                offenders.append(f"{job_name}/{name}")
    assert not offenders, f"steps mentioning coverage floor: {', '.join(offenders)}"


def test_every_workflow_declares_read_only_top_level_permissions(pytestconfig):
    workflows_dir = pytestconfig.rootpath / ".github" / "workflows"
    for path in sorted(workflows_dir.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "permissions" in data, f"{path.name}: missing top-level permissions"
        perms = data["permissions"]
        assert isinstance(perms, dict), f"{path.name}: permissions must be a mapping"
        assert perms.get("contents") == "read", f"{path.name}: contents must be read"
        for key, value in perms.items():
            assert value != "write", f"{path.name}: permissions.{key} must not be write"
            assert value != "write-all", (
                f"{path.name}: permissions must not use write-all"
            )