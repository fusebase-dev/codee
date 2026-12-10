import unittest

from codee_tasks_abstract.comment_html import convert_comment


def _body(source: str) -> str:
    return convert_comment(source)[1]


class CommentHtmlTest(unittest.TestCase):
    def test_a_comment_keeps_its_structure(self) -> None:
        body = _body(
            "<h3>Result</h3><p>The <b>button </b>is <em>too</em> small.<br/>"
            "See <tt>a_b</tt>.</p>"
            "<ol><li>First<ul><li>Inner</li></ul></li><li>Second</li></ol>"
            "<blockquote><p>One</p><p>Two</p></blockquote>")

        self.assertEqual(body, (
            "#### Result\n\n"
            "The **button** is *too* small\\.  \nSee `a_b`\\.\n\n"
            "1. First\n   - Inner\n2. Second\n\n"
            "> One\n> \n> Two"))

    def test_html_never_reaches_the_result(self) -> None:
        summary, body = convert_comment(
            '<p onclick="steal()">Hi<script>steal()</script> '
            '<a href="javascript:steal()">open</a> '
            "&lt;img src=x onerror=steal()&gt; <unknown>text</unknown></p>")

        self.assertEqual(summary,
                         "Hi open <img src=x onerror=steal()> text")
        self.assertEqual(
            body, "Hi open \\<img src\\=x onerror\\=steal\\(\\)\\> text")

    def test_markdown_characters_stay_text(self) -> None:
        self.assertEqual(_body("<p># a *b* [c](d) ![e](f)</p><p>1. g</p>"),
                         "\\# a \\*b\\* \\[c\\]\\(d\\) \\!\\[e\\]\\(f\\)"
                         "\n\n1\\. g")

    def test_only_web_links_stay_links(self) -> None:
        self.assertEqual(_body('<a href="https://example.com/a_(b)">Look</a>'),
                         "[Look](https\\:\\/\\/example\\.com\\/a\\_\\(b\\))")
        self.assertEqual(_body('<a href="/file/1">file</a>'), "file")
        self.assertEqual(_body('<a href="data:text/html,x">data</a>'), "data")

    def test_a_link_address_cannot_end_the_link(self) -> None:
        self.assertEqual(
            _body('<a href="https://example.com/ <b>|">x</a>'),
            "[x](https\\:\\/\\/example\\.com\\/\\%20\\%3Cb\\%3E\\%7C)")

    def test_an_image_becomes_its_file_name(self) -> None:
        self.assertEqual(
            _body('<img src="/thumbnail/1" data-attachment-name="one.png"/>'),
            "one\\.png")
        self.assertEqual(_body('<img src="https://example.com/a/two.png?x=1">'),
                         "two\\.png")
        self.assertEqual(
            _body('<img src="https://example.com/attachments/0a1b'
                  '?fileName=my%20screen.png&amp;v=1">'), "my screen\\.png")
        self.assertEqual(_body('<img src="/icon.gif" alt="">'), "")

    def test_an_attached_video_is_not_an_empty_comment(self) -> None:
        self.assertEqual(convert_comment(
            '<object type="video/mp4"><param name="src" value="/1"/>'
            '<embed src="/1"/></object>'), ("attached video", "attached video"))

    def test_an_issue_link_of_jira_has_no_icon_and_no_status(self) -> None:
        self.assertEqual(convert_comment(
            'See <span class="jira-issue-macro">\n  '
            '<a href="https://example.com/DEMO-1">\n  '
            '<img class="icon" src="/avatar/1" />\n  DEMO-1\n  </a>\n  '
            '<span class="aui-lozenge jira-macro-single-issue-export-pdf">'
            "Done</span>\n  </span>\n now"),
            ("See DEMO-1 now",
             "See [DEMO\\-1](https\\:\\/\\/example\\.com\\/DEMO\\-1) now"))

    def test_code_cannot_end_its_own_block(self) -> None:
        self.assertEqual(_body("<pre>a\n\n```\n![x](y)</pre>"),
                         "````\na\n\n```\n![x](y)\n````")
        self.assertEqual(_body("<tt>a`b</tt>"), "`` a`b ``")
        # Without the space, both would be one broken mark.
        self.assertEqual(_body("<tt>a</tt><tt>b</tt>"), "`a` `b`")
        # Bold marks on the same line would break the block.
        self.assertEqual(_body("<b><pre>![x](y)</pre></b>"),
                         "```\n![x](y)\n```")

    def test_code_in_a_list_item_stays_in_the_item(self) -> None:
        self.assertEqual(_body("<ul><li>Run<pre>a\n  b</pre></li></ul>"),
                         "- Run\n  \n  ```\n  a\n    b\n  ```")

    def test_a_table_shows_every_cell(self) -> None:
        # The head of this table has fewer cells than its second row.
        self.assertEqual(_body(
            "<table><tbody>\n<tr><th>Name</th></tr>\n"
            "<tr><td><p>a</p><p>b</p></td><td><tt>c|d</tt></td></tr>\n"
            "</tbody></table>"),
            "| Name |  |\n| --- | --- |\n| a b | c\\|d |")

    def test_a_table_in_a_cell_becomes_text(self) -> None:
        self.assertEqual(_body(
            "<table><tr><td><table><tr><td>a</td><td>b</td></tr></table>"
            "</td></tr></table>"), "| a b |\n| --- |")

    def test_the_summary_is_one_short_line_of_plain_text(self) -> None:
        summary, _ = convert_comment(
            "<p>The <b>menu</b> is_open.</p><ul><li>one</li><li>two</li></ul>"
            f"<p>{'long ' * 100}</p>")

        self.assertTrue(summary.startswith("The menu is_open. one two long"))
        self.assertEqual(len(summary), 300)

    def test_broken_html_keeps_its_text(self) -> None:
        self.assertEqual(_body("a & <b>b <i>c</b> d</p>"), "a \\& **b *c*** d")
        self.assertEqual(convert_comment(""), ("", ""))


if __name__ == "__main__":
    unittest.main()
