"""Script and style bodies are dropped whatever the case or spacing of their tags.

`_strip_html_tags` matched lowercase tags only, so the body of an uppercase <SCRIPT>
block stayed in the extracted text. A browser also accepts `</script >`.
"""

import pytest

from src.extract.attachment_extractors import _strip_html_tags


@pytest.mark.parametrize(
    "block",
    [
        "<script>hidden()</script>",
        "<SCRIPT>hidden()</SCRIPT>",
        "<Script type='a'>\nhidden()\n</sCRIPT >",
        "<script>hidden()</script\tx='1'>",
        "<STYLE>hidden</STYLE>",
        "<style>hidden</style >",
    ],
)
def test_the_body_is_dropped(block):
    assert _strip_html_tags(f"<p>before</p>{block}<p>after</p>") == "before after"


def test_text_outside_the_blocks_is_kept():
    assert _strip_html_tags("<p>the script &amp; style guide</p>") == "the script & style guide"


@pytest.mark.parametrize("fake", ["</script-x>", "</script.>", "</script:a>", "</ſcript>"])
def test_a_tag_browsers_do_not_accept_does_not_end_the_block(fake):
    html = f"<script>a{fake}hidden</script>shown"
    assert _strip_html_tags(html) == "shown"
    html = html.replace("script", "style").replace("ſcript", "ſtyle")
    assert _strip_html_tags(html) == "shown"
