import io
import json
import re
from issuesmith.mcp import serve
def test_readme_and_llms_list_exactly_the_mcp_tools(pytestconfig):
    out = io.StringIO()
    serve(io.StringIO('{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n'), out)
    tools = {tool["name"] for tool in json.loads(out.getvalue())["result"]["tools"]}
    readme = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    section = readme.split("### MCP (read-only tools)", 1)[1].split("\n### ", 1)[0]
    readme_names = [m.group(1) for line in section.splitlines() if (m := re.match(r"\| `(issuesmith_\w+)`", line))]
    llms = (pytestconfig.rootpath / "llms.txt").read_text(encoding="utf-8")
    llms_names = re.findall(r"`(issuesmith_\w+)`", next(line for line in llms.splitlines() if "`issuesmith mcp`" in line))
    assert set(readme_names) == tools
    assert set(llms_names) == tools
    assert readme_names == llms_names


def _slug(heading: str) -> str:
    return re.sub(r"[^a-z0-9 _-]", "", heading.lower()).replace(" ", "-")


def missing_readme_anchors(llms: str, headings: list[str]) -> list[str]:
    anchors = {_slug(h) for h in headings}
    targets = re.findall(r"README\.md#([^)\s]+)", llms)
    return [t for t in targets if t not in anchors]


def test_llms_readme_links_have_matching_headings(pytestconfig):
    root = pytestconfig.rootpath
    readme = (root / "README.md").read_text(encoding="utf-8")
    llms = (root / "llms.txt").read_text(encoding="utf-8")
    headings = [m.group(1) for m in re.finditer(r"^#+ (.+)$", readme, re.M)]
    assert missing_readme_anchors(llms, headings) == []


def test_missing_readme_anchor_is_reported():
    llms = "- [A](README.md#gates)\n- [B](README.md#nowhere)\n"
    assert missing_readme_anchors(llms, ["Gates", "Extending"]) == ["nowhere"]
