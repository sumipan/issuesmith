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


def test_no_step_name_mentions_a_coverage_floor(pytestconfig):
    jobs = _ci_jobs(pytestconfig)
    offenders = []
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            name = step.get("name", "")
            if "coverage floor" in name.lower():
                offenders.append(f"{job_name}/{name}")
    assert not offenders, f"steps mentioning coverage floor: {', '.join(offenders)}"