"""What an app is told as it connects has to arrive whole."""

from types import SimpleNamespace

from mayinsa.interfaces import instructions, mcp_server


def _local(**more):
    bound = SimpleNamespace(project="a-project-with-a-rather-long-name-of-sixty-four-characters-here", error=None)
    return SimpleNamespace(**{"locate": lambda: bound, "agent": "a" * 40, "niche": "b" * 60} | more)


def test_nothing_is_cut_off_by_an_app():
    assert len(instructions.SERVER_INSTRUCTIONS) < instructions.MOST_CHARS
    assert len(instructions.hosted("https://a-rather-long-name.example.com/connect")) < instructions.MOST_CHARS
    assert len(mcp_server._local_instructions(_local())) < instructions.MOST_CHARS


def test_a_local_server_names_the_project_before_anything_else():
    text = mcp_server._local_instructions(_local())
    assert text.index("a-project-with") < 200
