"""Public posting descriptions retain structure needed by downstream evidence."""
import time
import unittest

from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.remotive import Remotive
from services.discovery.sources.remoteok import RemoteOK
from services.discovery.sources.structured_text import structured_text
from services.discovery.sources.wwr import WeWorkRemotely
from services.documents.cover_letter import _responsibilities


HTML = (
    "&lt;h2&gt;Responsibilities&lt;/h2&gt;"
    "&lt;ul&gt;&lt;li&gt;Maintain Python services.&lt;/li&gt;"
    "&lt;li&gt;Build SQL reports.&lt;/li&gt;&lt;/ul&gt;"
    "&lt;p&gt;Qualifications&lt;/p&gt;"
    "&lt;ul&gt;&lt;li&gt;Maintain current CCNA certification.&lt;/li&gt;&lt;/ul&gt;"
    "&lt;p&gt;Python and SQL experience.&lt;/p&gt;"
    "&lt;script&gt;script-sentinel&lt;/script&gt;"
    "&lt;style&gt;style-sentinel&lt;/style&gt;"
    "&lt;noscript&gt;noscript-sentinel&lt;/noscript&gt;"
)
EXPECTED = (
    "Responsibilities\n- Maintain Python services.\n- Build SQL reports.\n"
    "Qualifications\n- Maintain current CCNA certification.\nPython and SQL experience."
)


class StructuredPostingDescriptionTests(unittest.TestCase):
    def test_structured_text_preserves_boundaries_and_removes_noncontent_elements(self):
        result = structured_text(HTML)

        self.assertEqual(result, EXPECTED)
        for sentinel in ("script-sentinel", "style-sentinel", "noscript-sentinel"):
            self.assertNotIn(sentinel, result)

    def test_structured_text_handles_malformed_lists_breaks_entities_and_unicode(self):
        result = structured_text(
            "<h2>Responsibilities</h2><ul><li>Maintain <strong>Python</strong> services"
            "<li>Build SQL reports</ul><p>Caf&eacute; &amp; APIs<br>Support teams</p>"
            "<!-- comment-sentinel --><script>script-sentinel</script>"
        )

        self.assertEqual(
            result,
            "Responsibilities\n- Maintain Python services\n- Build SQL reports\n"
            "Café & APIs\nSupport teams",
        )
        self.assertNotIn("comment-sentinel", result)
        self.assertNotIn("script-sentinel", result)

    def test_structured_text_omits_hidden_content_from_evidence(self):
        result = structured_text(
            "<p>Visible duty</p><p hidden>Hidden duty</p>"
            "<p aria-hidden='true'>Aria-hidden duty</p>"
            "<div style='display: none'><p>Display-hidden duty</p></div>"
            "<div style='color:red; visibility:hidden !important'>"
            "<p>Visibility-hidden duty</p></div>"
        )

        self.assertEqual(result, "Visible duty")

    def test_structured_text_omits_commented_and_collapsed_hidden_content(self):
        result = structured_text(
            "<p>Visible duty</p>"
            "<div style='display:/*comment*/none'>"
            "<p>Commented display sentinel</p></div>"
            "<div style='/*comment*/visibility : hidden !important'>"
            "<p>Commented visibility sentinel</p></div>"
            "<table><tr style='visibility:collapse'>"
            "<td>Collapsed row sentinel</td></tr>"
            "<tr><td>Visible row</td></tr></table>"
        )

        self.assertEqual(result, "Visible duty\nVisible row")

    def test_structured_text_omits_closed_dialog_and_details_content(self):
        result = structured_text(
            "<p>Visible duty</p>"
            "<dialog><p>Closed dialog sentinel</p></dialog>"
            "<details><summary>Role summary</summary>"
            "<p>Closed details sentinel</p></details>"
            "<dialog open><p>Open dialog duty</p></dialog>"
            "<details open><summary>Expanded summary</summary>"
            "<p>Expanded details duty</p></details>"
        )

        self.assertEqual(
            result,
            "Visible duty\nRole summary\nOpen dialog duty\nExpanded summary\n"
            "Expanded details duty",
        )
        for sentinel in ("Closed dialog sentinel", "Closed details sentinel"):
            self.assertNotIn(sentinel, result)

    def test_structured_text_omits_content_visibility_and_document_metadata(self):
        result = structured_text(
            "<html><head><title>Head title sentinel</title></head>"
            "<body><p>Visible duty</p>"
            "<div style='content-visibility: hidden !important'>"
            "Content visibility sentinel</div>"
            "<p>Visible tail</p></body></html>"
        )

        self.assertEqual(result, "Visible duty\nVisible tail")
        self.assertNotIn("Head title sentinel", result)
        self.assertNotIn("Content visibility sentinel", result)

    def test_structured_text_preserves_visible_sibling_under_visibility_hidden_ancestor(self):
        result = structured_text(
            "<p>Visible lead</p>"
            "<div style='visibility:hidden'>"
            "<span>Inherited hidden sibling sentinel</span>"
            "<span style='visibility:visible'>Visible sibling duty</span>"
            "<div><span style='visibility:visible'>Nested visible duty</span></div>"
            "</div>"
            "<div style='visibility:hidden'><p>Fully hidden sentinel</p></div>"
            "<p>Visible tail</p>"
        )

        self.assertEqual(
            result,
            "Visible lead\nVisible sibling duty\nNested visible duty\nVisible tail",
        )
        for sentinel in ("Inherited hidden sibling sentinel", "Fully hidden sentinel"):
            self.assertNotIn(sentinel, result)

    def test_structured_text_uses_last_winning_style_declaration(self):
        result = structured_text(
            "<p>Visible lead</p>"
            "<div style='display:none; display:block'>Visible display override</div>"
            "<div style='visibility:hidden; visibility:visible'>"
            "Visible visibility override</div>"
            "<div style='display:block !important; display:none'>"
            "Visible important display</div>"
            "<div style='visibility:hidden !important; visibility:visible'>"
            "Hidden important sentinel</div>"
            "<p>Visible tail</p>"
        )

        self.assertEqual(
            result,
            "Visible lead\nVisible display override\nVisible visibility override\n"
            "Visible important display\nVisible tail",
        )
        self.assertNotIn("Hidden important sentinel", result)

    def test_structured_text_handles_comments_and_quoted_style_values(self):
        result = structured_text(
            "<p>Visible lead</p>"
            "<div style=\"font-family:'/*'; display:none\">"
            "Quoted comment hidden sentinel</div>"
            "<div style=\"content:'display:none;'\">Visible quoted value</div>"
            "<p>Visible tail</p>"
        )

        self.assertEqual(
            result,
            "Visible lead\nVisible quoted value\nVisible tail",
        )
        self.assertNotIn("Quoted comment hidden sentinel", result)

    def test_structured_text_collapses_source_whitespace_around_inline_formatting(self):
        result = structured_text(
            "<p>\n"
            "  Build\n"
            "  <strong>reliable\n"
            "    <em>nested</em></strong>\n"
            "  services for teams.\n"
            "</p>"
        )

        self.assertEqual(result, "Build reliable nested services for teams.")

    def test_structured_text_preserves_spacing_between_visible_siblings_in_hidden_ancestor(self):
        result = structured_text(
            "<p>Alpha "
            "<span style='visibility:hidden'>"
            "<span style='visibility:visible'><strong>Beta</strong></span>\n"
            "<span>hidden sibling sentinel</span>\n"
            "<span style='visibility:visible'><em>Delta</em></span>"
            "</span> Epsilon</p>"
        )

        self.assertEqual(result, "Alpha Beta Delta Epsilon")
        self.assertNotIn("hidden sibling sentinel", result)

    def test_structured_text_preserves_inline_formatting_and_hidden_sibling_in_nested_list(self):
        result = structured_text(
            "<ul>\n"
            "  <li>\n"
            "    <strong>Build</strong> <span hidden>secret sentinel</span>\n"
            "    <em>reliable</em> systems.\n"
            "  </li>\n"
            "  <li>Mentor <span style='visibility:hidden'><span>hidden</span> "
            "<span style='visibility:visible'>teams</span></span>.</li>\n"
            "</ul>"
        )

        self.assertEqual(result, "- Build reliable systems.\n- Mentor teams.")
        self.assertNotIn("secret sentinel", result)

    def test_structured_text_preserves_preformatted_whitespace_at_inline_boundary(self):
        result = structured_text(
            "<div>Lead <pre>  indented line\n\n    code  block  </pre> Tail</div>"
        )

        self.assertEqual(
            result,
            "Lead\n  indented line\n\n    code  block  \nTail",
        )

    def test_structured_text_preserves_visible_inline_preformatted_code_whitespace(self):
        result = structured_text(
            "<p>Run <code style='white-space: pre'>  npm  test  </code> now.</p>"
        )

        self.assertEqual(result, "Run   npm  test   now.")

    def test_structured_text_preserves_preformatted_whitespace_without_hidden_content(self):
        result = structured_text(
            "<pre>  visible  <span hidden>hidden attr sentinel</span>tail  \n"
            "  <span style='visibility:hidden'><span>visibility hidden sentinel</span>"
            "<span style='visibility:visible'>shown</span></span>  end</pre>"
        )

        self.assertEqual(result, "  visible  tail  \n  shown  end")
        self.assertNotIn("hidden attr sentinel", result)
        self.assertNotIn("visibility hidden sentinel", result)

    def test_structured_text_preserves_placeholder_like_ordinary_text_across_tags(self):
        result = structured_text(
            "<p>Literal \ue000mj173<span>pre0\ue001</span> marker</p>"
            "<pre>  preformatted  </pre>"
            "<p><span hidden>hidden content sentinel</span>Visible tail</p>"
        )

        self.assertEqual(
            result,
            "Literal \ue000mj173pre0\ue001 marker\n  preformatted  \nVisible tail",
        )
        self.assertNotIn("hidden content sentinel", result)

    def test_structured_text_preserves_placeholder_markers_with_multiple_pre_blocks(self):
        result = structured_text(
            "<p>\ue000mj173<!--split-->pre0\ue001 and \ue000mj173<span>pre1\ue001</span></p>"
            "<pre>  first  </pre><pre>  second  </pre>"
        )

        self.assertEqual(
            result,
            "\ue000mj173pre0\ue001 and \ue000mj173pre1\ue001\n  first  \n  second  ",
        )

    def test_structured_text_bounds_placeholder_fallback_on_private_use_input(self):
        private_use = "".join(chr(code_point) for code_point in range(0xE000, 0xF900))
        payload = (
            private_use
            + "\ue000mj173pre"
            + "x" * 100_000
            + " literal \ue000mj173pre0\ue001 "
            + "<pre>  preformatted  </pre>"
        )

        started = time.perf_counter()
        result = structured_text(payload)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 2.0)
        self.assertEqual(
            result,
            private_use
            + "\ue000mj173pre"
            + "x" * 100_000
            + " literal \ue000mj173pre0\ue001\n  preformatted  ",
        )

    def test_structured_text_handles_deeply_nested_markup_without_recursion_error(self):
        depth = 2_000
        result = structured_text(
            "<div>" * depth
            + "<span style='visibility:hidden'>"
            "<span style='visibility:visible'>Deep visible duty</span>"
            " deep hidden sentinel</span>"
            + "</div>" * depth
        )

        self.assertEqual(result, "Deep visible duty")
        self.assertNotIn("deep hidden sentinel", result)

    def test_structured_text_omits_clipped_words_inside_preformatted_content(self):
        result = structured_text(
            "<pre>  visible <span style='visibility:hidden'>"
            "<span style='visibility:visible'>shown</span> hidden</span>  "
            "<span style='clip: rect(0, 0, 0, 0)'>clipped rect sentinel</span>tail  </pre>"
            "<p>Normal <span style='clip-path: inset(50%)'>clipped path sentinel</span> "
            "<span style='clip: rect(1px, 1px, 1px, 1px)'>clipped pixel sentinel</span>"
            "text.</p>"
        )

        self.assertEqual(result, "  visible shown  tail  \nNormal text.")
        for sentinel in (
            "hidden",
            "clipped rect sentinel",
            "clipped path sentinel",
            "clipped pixel sentinel",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_omits_clipped_overflow_and_circle_words(self):
        result = structured_text(
            "<div>Before "
            "<span style='height: 0; overflow: hidden'>overflow clipped sentinel</span> "
            "<span style='clip-path: inset(0 50% 0 50%)'>inset edge sentinel</span> "
            "<span style='clip-path: circle(0)'>circle clipped sentinel</span> "
            "<span style='max-width: 0; overflow-x: hidden'>width clipped sentinel</span>"
            "After</div>"
        )

        self.assertEqual(result, "Before After")
        for sentinel in (
            "overflow clipped sentinel",
            "inset edge sentinel",
            "circle clipped sentinel",
            "width clipped sentinel",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_honors_nested_white_space_overrides(self):
        result = structured_text(
            "<pre style='white-space: normal'>  a   b\n c  </pre>"
            "<p style='white-space: pre-line'>  line  one\n    line two  </p>"
            "<pre>  outer  <span style='white-space: normal'>  inner   text  </span>"
            "  tail  </pre>"
        )

        self.assertEqual(
            result,
            "a b c\nline one\nline two\n  outer   inner text   tail  ",
        )

    def test_structured_text_decodes_css_escapes_for_hidden_and_preformatted_styles(self):
        result = structured_text(
            "<p>Visible "
            "<span style='clip-path: \\69 nset(50%)'>escape clip sentinel</span>"
            "text</p>"
            "<div style='display: n\\6f ne'>escape display sentinel</div>"
            "<div style='visibility: h\\69 dden'>escape visibility sentinel</div>"
            "<div style='dis\\70 lay: none'>escape property sentinel</div>"
            "<div style='display:none !\\69mportant'>escape important sentinel</div>"
            "<p style='white-space: p\\72 e'>  kept  </p>"
        )

        self.assertEqual(result, "Visible text\n  kept  ")
        for sentinel in (
            "escape clip sentinel",
            "escape display sentinel",
            "escape visibility sentinel",
            "escape property sentinel",
            "escape important sentinel",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_matches_first_duplicate_attribute_semantics(self):
        result = structured_text(
            "<pre style='white-space: normal' style='white-space: pre'>"
            "  collapsed  dup  </pre>"
            "<div style='visibility:hidden' style='visibility:visible'>"
            "hidden visibility dup sentinel</div>"
            "<div style='clip-path: inset(50%)' style='clip-path: none'>"
            "clipped dup sentinel</div>"
            "<div style='display:block' style='display:none'>Visible first display dup</div>"
            "<span aria-hidden='true' aria-hidden='false'>aria hidden dup sentinel</span>"
        )

        self.assertEqual(result, "collapsed dup\nVisible first display dup")
        for sentinel in (
            "hidden visibility dup sentinel",
            "clipped dup sentinel",
            "aria hidden dup sentinel",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_understands_white_space_shorthand_and_prefixed_clip(self):
        result = structured_text(
            "<pre style='white-space: preserve nowrap'>  kept  two  </pre>"
            "<p style='white-space: preserve-breaks wrap'>  line  one\n    line two  </p>"
            "<p style='white-space: preserve-spaces wrap'>  spaced   kept\nnext  </p>"
            "<p>Before <span style='-webkit-clip-path: inset(50%)'>webkit clip sentinel</span>"
            " <span style='clip: rect(auto, 0, auto, 0)'>auto rect sentinel</span>after</p>"
        )

        self.assertEqual(
            result,
            "  kept  two  \nline one\nline two\n  spaced   kept next  \nBefore after",
        )
        for sentinel in ("webkit clip sentinel", "auto rect sentinel"):
            self.assertNotIn(sentinel, result)

    def test_structured_text_matches_cascade_precedence_for_shorthand_declarations(self):
        result = structured_text(
            "<p style='white-space: pre; white-space-collapse: collapse'>  a   b\n c  </p>"
            "<p style='white-space-collapse: preserve'>  kept   spaces\n next  </p>"
            "<p style='white-space-collapse: preserve-breaks'>  line  one\n  line two  </p>"
            "<p style='white-space-collapse: preserve-spaces'>  space   kept\nnext  </p>"
            "<p>Before <span style='width:0; overflow:hidden; overflow-x:visible'>"
            "Visible x overflow</span> "
            "<span style='width:0; overflow-x:hidden'>Hidden x overflow</span>after</p>"
            "<p>Before <span style='display:none; all:initial'>Visible all reset</span> after</p>"
            "<p>Before <span style='all:initial; display:none'>Hidden all then none</span>"
            " after</p>"
        )

        self.assertEqual(
            result,
            "a b c\n  kept   spaces\n next  \nline one\nline two\n"
            "  space   kept next  \nBefore Visible x overflow after\n"
            "Before Visible all reset after\nBefore after",
        )
        self.assertNotIn("Hidden x overflow", result)
        self.assertNotIn("Hidden all then none", result)

    def test_structured_text_resolves_inherited_overflow_and_box_dimensions(self):
        result = structured_text(
            "<div style='overflow:hidden'>"
            "<span style='overflow:inherit; height:0'>Hidden inherited overflow</span>"
            "</div>"
            "<div style='overflow-x:hidden'>"
            "<span style='overflow-x:inherit; width:0'>Hidden inherited overflow x</span>"
            "</div>"
            "<div style='width:0'>"
            "<span style='width:inherit; height:10px; overflow:hidden'>"
            "Hidden inherited width</span>"
            "</div>"
            "<div style='overflow:hidden'>"
            "<span style='overflow:inherit; height:10px'>Visible inherited overflow tall</span>"
            "</div>"
            "<div style='overflow:hidden'>"
            "<span style='all:inherit; height:0'>Hidden all inherit overflow</span>"
            "</div>"
            "<p>Visible tail</p>"
        )

        self.assertEqual(result, "Visible inherited overflow tall\nVisible tail")
        for sentinel in (
            "Hidden inherited overflow",
            "Hidden inherited overflow x",
            "Hidden inherited width",
            "Hidden all inherit overflow",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_resolves_calculated_and_percentage_zero_sizes(self):
        result = structured_text(
            "<p>Label <span style='width: calc(0px); overflow: hidden'>"
            "Hidden calc width</span> "
            "<span style='height: min(0px, 10px); overflow: hidden'>"
            "Hidden min height</span> Tail</p>"
            "<div style='height: calc(0px)'>"
            "<span style='height: inherit; overflow: hidden'>"
            "Hidden inherited calc height</span></div>"
            "<div style='width: 0'>"
            "<span style='width: 100%; overflow: hidden; height: 10px'>"
            "Hidden percentage width</span></div>"
            "<div style='width: 0; overflow: visible'>"
            "<span style='max-width: 100%; overflow: hidden'>"
            "Hidden max percentage width</span></div>"
            "<div style='width: calc(0px)'>"
            "<span style='width: inherit; overflow: hidden; height: 10px'>"
            "Hidden inherited calc width</span></div>"
            "<pre>  Label <span style='width: calc(0px); overflow: hidden'>"
            "Hidden pre calc</span>  Tail  </pre>"
            "<p>Visible <span style='width: calc(10px); overflow: hidden'>"
            "calc width</span> label</p>"
            "<p>Visible near label</p>"
        )

        self.assertEqual(
            result,
            "Label Tail\n  Label   Tail  \nVisible calc width label\n"
            "Visible near label",
        )
        for sentinel in (
            "Hidden calc width",
            "Hidden min height",
            "Hidden inherited calc height",
            "Hidden percentage width",
            "Hidden max percentage width",
            "Hidden inherited calc width",
            "Hidden pre calc",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_handles_nested_axis_calculated_sizes_and_exponents(self):
        result = structured_text(
            "<p>Label <span style='width:0e0px; overflow-x:hidden'>"
            "Hidden exponent zero</span> Tail</p>"
            "<p>Label <span style='width:calc(0px+0px); overflow-x:hidden'>"
            "Visible invalid calc syntax</span> Tail</p>"
            "<div style='width:calc(0px + 0px)'>"
            "<div style='width:inherit'><div style='width:100%; overflow-x:hidden; height:10px'>"
            "Hidden nested percentage x</div></div></div>"
            "<div style='width:calc(0px)'>"
            "<div style='width:inherit; overflow-y:hidden; height:10px'>"
            "Visible axis y label</div></div>"
            "<div style='width:calc(200px)'>"
            "<div style='width:inherit'><div style='width:100%; overflow-x:hidden; height:10px'>"
            "Visible nested label</div></div></div>"
            "<div style='height:calc(0px)'>"
            "<div style='height:inherit; overflow-y:hidden'>"
            "Hidden inherited height axis y</div></div>"
            "<pre>  Label <span style='width:calc(0px * 2); overflow-x:hidden'>"
            "Hidden pre calc product</span>  Tail  </pre>"
        )

        self.assertEqual(
            result,
            "Label Tail\nLabel Visible invalid calc syntax Tail\nVisible axis y label\n"
            "Visible nested label\n  Label   Tail  ",
        )
        for sentinel in (
            "Hidden exponent zero",
            "Hidden nested percentage x",
            "Hidden inherited height axis y",
            "Hidden pre calc product",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_resolves_nested_auto_width_and_calc_unary_syntax(self):
        result = structured_text(
            "<div style='width:calc(0px)'><div>Visible label before "
            "<div style='width:100%; overflow-x:hidden; height:10px'>"
            "Hidden auto wrapper pct</div> after label</div></div>"
            "<div style='width:calc(0px)'><div style='width:auto'>"
            "<div style='max-width:100%; overflow-x:hidden'>"
            "Hidden explicit auto wrapper</div></div></div>"
            "<div style='width:calc(200px)'><div>"
            "<div style='width:100%; overflow-x:hidden; height:10px'>"
            "Visible nested auto label</div></div></div>"
            "<p>Unary <span style='width:calc(- 0px); overflow-x:hidden'>"
            "Visible spaced unary</span> label</p>"
            "<p>Unary <span style='width:calc(+ 0px); overflow-x:hidden'>"
            "Visible spaced plus</span> label</p>"
            "<p>Unary <span style='width:calc(--0px); overflow-x:hidden'>"
            "Visible double sign</span> label</p>"
            "<p>Unary <span style='width:calc(-0px); overflow-x:hidden'>"
            "Hidden valid unary</span> label</p>"
        )

        self.assertEqual(
            result,
            "Visible label before after label\nVisible nested auto label\n"
            "Unary Visible spaced unary label\nUnary Visible spaced plus label\n"
            "Unary Visible double sign label\nUnary label",
        )
        for sentinel in ("Hidden auto wrapper pct", "Hidden explicit auto wrapper",
                         "Hidden valid unary"):
            self.assertNotIn(sentinel, result)

    def test_structured_text_resolves_flex_and_grid_zero_child_visibility(self):
        result = structured_text(
            "<div style='display:flex'>"
            "<span style='flex:0 0 0px; overflow:hidden'>"
            "Hidden flex basis child</span>"
            "<span style='flex-basis:0px; flex-grow:0; flex-shrink:0; "
            "overflow:hidden'>Hidden flex basis long</span>"
            "<span>Visible flex label</span></div>"
            "<div style='display:flex; width:200px'>"
            "<span style='width:0; flex:1 1 auto; overflow:hidden'>"
            "Visible grown flex</span> <span>Visible grow label</span></div>"
            "<div style='display:grid; grid-template-columns:0px 1fr; width:200px'>"
            "<span style='overflow:hidden'>Hidden grid track zero</span>"
            "<span>Visible grid label</span></div>"
            "<div style='display:grid; grid-template-columns:0px 1fr; width:200px'>"
            "<span style='overflow:hidden'><span style='width:100%; "
            "overflow-x:hidden; height:10px'>Hidden grid nested</span></span>"
            "<span>Visible grid nested label</span></div>"
            "<div style='display:flex; width:calc(0px)'><div>"
            "<div style='width:100%; overflow-x:hidden; height:20px'>"
            "Visible flex auto label</div></div></div>"
            "<div style='display:flex; width:calc(0px)'>"
            "<div style='overflow:hidden'><div style='width:100%; "
            "overflow-x:hidden; height:20px'>Hidden flex auto label</div>"
            "</div></div>"
            "<div style='display:grid; width:calc(0px)'><div>"
            "<div style='width:100%; overflow-x:hidden; height:20px'>"
            "Visible grid auto label</div></div></div>"
            "<div style='display:grid; grid-template-columns:calc(0px+0px) 1fr; "
            "width:200px'><span style='overflow:hidden'>"
            "Visible invalid grid calc</span> "
            "<span>Visible invalid grid label</span></div>"
            "<p style='display:flex'>"
            "<span style='flex:0 0 calc(0px + 0px); overflow:hidden'>"
            "Hidden flex calc basis</span>"
            "<span>Visible calc basis label</span></p>"
            "<p style='display:flex'>"
            "<span style='flex:0 0 calc(0px+0px); overflow:hidden'>"
            "Visible invalid flex calc</span> <span>Visible invalid label</span></p>"
        )

        self.assertEqual(
            result,
            "Visible flex label\n"
            "Visible grown flex Visible grow label\n"
            "Visible grid label\n"
            "Visible grid nested label\n"
            "Visible flex auto label\n"
            "Visible grid auto label\n"
            "Visible invalid grid calc Visible invalid grid label\n"
            "Visible calc basis label\n"
            "Visible invalid flex calc Visible invalid label",
        )
        for sentinel in (
            "Hidden flex basis child",
            "Hidden flex basis long",
            "Hidden grid track zero",
            "Hidden grid nested",
            "Hidden flex auto label",
            "Hidden flex calc basis",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_preserves_visible_labels_around_zero_grid_track_child(self):
        result = structured_text(
            "<div style='display:grid; grid-template-columns:0px "
            "minmax(0px, 100%); width:200px'>"
            "<span style='overflow:hidden'>Hidden zero grid child</span>"
            "<span style='overflow:hidden'>Visible percentage grid label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(0px, 100%) 0px; "
            "width:200px'>"
            "<span style='width:0; overflow:hidden'>Hidden explicit zero child</span>"
            "<span style='overflow:hidden'>Hidden zero track label</span>"
            "<span>Visible wrapped label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(0px, 100%) 0px "
            "minmax(0px, 100%); width:200px'>"
            "<span>Visible first label</span>"
            "<span style='width:0; overflow:hidden'>Hidden middle zero child</span>"
            "<span style='overflow:hidden'>Visible last label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(0px, 100%) 0px; "
            "width:200px'><span style='display:none'>Hidden no box child</span>"
            "<span style='overflow:hidden'>Visible label after no box child</span>"
            "<span>Visible wraps label</span></div>"
        )

        self.assertEqual(
            result,
            "Visible percentage grid label\n"
            "Visible wrapped label\n"
            "Visible first labelVisible last label\n"
            "Visible label after no box childVisible wraps label",
        )
        for sentinel in (
            "Hidden zero grid child",
            "Hidden explicit zero child",
            "Hidden zero track label",
            "Hidden middle zero child",
            "Hidden no box child",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_distinguishes_grid_track_minimum_and_clip_visibility(self):
        hidden_child = "Hidden fr percentage child"
        visible_label = "Visible fr neighbor label"
        controls = (
            # (name, html, child retained)
            (
                "bare fr with visible sibling",
                "<div style='display:grid; grid-template-columns:1fr; width:0'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span>"
                f"<span>{visible_label}</span></div>",
                True,
            ),
            (
                "minmax zero fr track",
                "<div style='display:grid; grid-template-columns:minmax(0px, 1fr); width:calc(0px)'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span>"
                f"<span>{visible_label}</span></div>",
                False,
            ),
            (
                "bare fr without sibling",
                "<div style='display:grid; grid-template-columns:1fr; width:0'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span></div>",
                False,
            ),
            (
                "196px grid track",
                "<div style='display:grid; grid-template-columns:1fr; width:196px'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span>"
                f"<span>{visible_label}</span></div>",
                True,
            ),
            (
                "zero px track",
                "<div style='display:grid; grid-template-columns:0px; width:0'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span>"
                f"<span>{visible_label}</span></div>",
                False,
            ),
            (
                "adjacent fr tracks with visible sibling",
                "<div style='display:grid; grid-template-columns:1fr 1fr; width:0'>"
                f"<span style='width:50%; overflow:hidden'>{hidden_child}</span>"
                f"<span>{visible_label}</span></div>",
                False,
            ),
            (
                "overflow clip keeps non-scrolling child in nonzero track",
                "<div style='display:grid; grid-template-columns:1fr; width:0'>"
                f"<span style='width:50%; overflow:clip'>{hidden_child}</span></div>",
                True,
            ),
        )
        for name, html, retained in controls:
            with self.subTest(control=name):
                result = structured_text(html)
                if retained:
                    self.assertIn(hidden_child, result)
                else:
                    self.assertNotIn(hidden_child, result)

    def test_structured_text_resolves_percentage_grid_track_minimum_constraints(self):
        result = structured_text(
            "<div style='display:grid; grid-template-columns:minmax(0px, 100%); "
            "width:calc(0px)'><span style='overflow:hidden'>"
            "Hidden percentage track child</span>"
            "<span>Visible percentage neighbor label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(10px, 100%); "
            "width:calc(0px)'><span style='width:0; overflow:hidden'>"
            "Hidden explicit zero child</span>"
            "<span style='width:100%; overflow:hidden'>"
            "Visible minimum track label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(0px, 100%); "
            "width:200px'><span style='width:0; overflow:hidden'>"
            "Hidden percentage container zero child</span>"
            "<span style='width:100%; overflow:hidden'>"
            "Visible percentage container label</span></div>"
            "<div style='display:grid; grid-template-columns:minmax(10%, 100%); "
            "width:calc(0px)'><span style='overflow:hidden'>"
            "Hidden percentage min zero child</span>"
            "<span>Visible percentage min neighbor</span></div>"
            "<div style='display:grid; grid-template-columns:"
            "minmax(calc(0px+0px), 100%); width:200px'>"
            "<span style='overflow:hidden'>Visible invalid calc track label</span> "
            "<span>Visible invalid calc neighbor</span></div>"
        )

        self.assertEqual(
            result,
            "Visible percentage neighbor label\n"
            "Visible minimum track label\n"
            "Visible percentage container label\n"
            "Visible percentage min neighbor\n"
            "Visible invalid calc track label Visible invalid calc neighbor",
        )
        for sentinel in (
            "Hidden percentage track child",
            "Hidden explicit zero child",
            "Hidden percentage container zero child",
            "Hidden percentage min zero child",
        ):
            self.assertNotIn(sentinel, result)

    def test_structured_text_ignores_invalid_repeat_counts_in_empty_grids(self):
        for count in ("\N{SUPERSCRIPT TWO}", "\N{ARABIC-INDIC DIGIT ONE}", "9" * 5000):
            with self.subTest(count_length=len(count), first_character=count[0]):
                result = structured_text(
                    f"<div style='display:grid; grid-template-columns:repeat({count}, 0px)'>"
                    "</div><p>Visible description</p>"
                )
                self.assertEqual(result, "Visible description")

        result = structured_text(
            "<div style='display:grid; grid-template-columns:repeat(02, 0px 120px)'>"
            "<span style='overflow:hidden'>Clipped label</span> "
            "<span style='overflow:hidden'>Visible label</span></div>"
        )
        self.assertEqual(result, "Visible label")

    def test_structured_text_keeps_grid_labels_when_placement_is_uncertain(self):
        for prefix, placement in (
            ("", "grid-column:2;"),
            ("", "grid-column-start:2;"),
            ("Anonymous grid item ", ""),
            ("<span style='grid-row:2; grid-column:1'>Later item</span>", "grid-column:2;"),
        ):
            with self.subTest(prefix=prefix, placement=placement):
                result = structured_text(
                    "<div style='display:grid; width:0; "
                    "grid-template-columns:minmax(0px, 1fr) 120px'>"
                    f"{prefix}<span style='{placement} overflow:hidden'>Visible label</span>"
                    "</div>"
                )
                self.assertIn("Visible label", result)

    def test_structured_text_honors_grid_container_minimum_width(self):
        result = structured_text(
            "<div style='display:grid; width:0; min-width:240px; grid-template-columns:50%'>"
            "<span style='width:100%; overflow:hidden'>Visible percentage label</span></div>"
        )
        self.assertEqual(result, "Visible percentage label")

    def test_structured_text_honors_scrolling_grid_item_minimum_contribution(self):
        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:1fr'>"
            "<span style='min-width:120px; overflow:hidden'>Visible minimum label</span> "
            "<span style='width:100%; overflow:hidden'>Visible next row label</span></div>"
        )
        self.assertEqual(result, "Visible minimum label Visible next row label")

    def test_structured_text_clips_percentage_children_with_no_grid_free_space(self):
        for track in ("minmax(0px, 120px)", "minmax(10%, 1fr)"):
            with self.subTest(track=track):
                result = structured_text(
                    f"<div style='display:grid; width:0; grid-template-columns:{track}'>"
                    "<span style='width:50%; overflow:hidden'>Clipped percentage label</span> "
                    "<span>Visible next row label</span></div>"
                )
                self.assertEqual(result, "Visible next row label")

    def test_structured_text_ignores_invalid_flexible_grid_maximum(self):
        for maximum in ("-1fr", "bogusfr", "1.fr"):
            with self.subTest(maximum=maximum):
                result = structured_text(
                    "<div style='display:grid; width:0; "
                    f"grid-template-columns:minmax(0px, {maximum})'>"
                    "<span style='width:50%; overflow:hidden'>Visible percentage label</span> "
                    "<span>Visible implicit track label</span></div>"
                )
                self.assertEqual(result, "Visible percentage label Visible implicit track label")

    def test_structured_text_keeps_fit_content_labels_for_non_stretch_grid_items(self):
        for alignment in ("justify-items:start", "justify-self:start"):
            with self.subTest(alignment=alignment):
                container_alignment = alignment if alignment.startswith("justify-items") else ""
                item_alignment = alignment if alignment.startswith("justify-self") else ""
                result = structured_text(
                    "<div style='display:grid; width:0; "
                    "grid-template-columns:minmax(0px, 1fr) 120px; "
                    f"{container_alignment}'>"
                    f"<span style='overflow:hidden; {item_alignment}'>"
                    "Visible unbreakable label</span>"
                    "</div>"
                )
                self.assertEqual(result, "Visible unbreakable label")

    def test_structured_text_clips_auto_minimum_in_zero_flex_track_with_free_space(self):
        result = structured_text(
            "<div style='display:grid; width:200px; "
            "grid-template-columns:0fr 120px'>"
            "<span style='overflow:hidden'>Hidden zero flex label</span>"
            "<span>Visible fixed track label</span></div>"
        )
        self.assertEqual(result, "Visible fixed track label")

    def test_structured_text_resolves_grid_alignment_shorthands_and_cascade(self):
        for declaration in (
            "place-items:start",
            "place-items:safe start",
            "place-self:start",
            "place-self:auto start",
            "place-items:unsafe center safe start",
            "justify-items:start; place-items:left stretch",
            "justify-items:inherit",
        ):
            with self.subTest(declaration=declaration):
                if declaration == "justify-items:inherit":
                    html = (
                        "<div style='justify-items:start'><div style='display:grid; width:0; "
                        "grid-template-columns:minmax(0px, 1fr) 120px; justify-items:inherit'><span "
                        "style='overflow:hidden'>Visible inherited alignment</span></div></div>"
                    )
                else:
                    target = "" if declaration.startswith("place-self:") else declaration
                    item = declaration if declaration.startswith("place-self:") else ""
                    html = (
                        "<div style='display:grid; width:0; grid-template-columns:minmax(0px, 1fr) 120px; "
                        f"{target}'><span style='overflow:hidden; {item}'>"
                        "Visible non-stretched alignment</span></div>"
                    )
                self.assertEqual(structured_text(html), "Visible inherited alignment" if declaration == "justify-items:inherit" else "Visible non-stretched alignment")

        for override in (
            "justify-self:stretch", "justify-self:normal", "place-self:auto stretch",
            "justify-self:stretch; justify-self:safe bogus",
        ):
            with self.subTest(override=override):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:0px; justify-items:start'>"
                    f"<span style='overflow:hidden; {override}'>Clipped explicit zero</span></div>"
                )
                self.assertNotIn("Clipped explicit zero", result)

        result = structured_text(
            "<div style='display:grid; grid-template-columns:0px; justify-items:start'>"
            "<span style='overflow:hidden; justify-self:bogus'>Visible parent alignment</span></div>"
        )
        self.assertEqual(result, "Visible parent alignment")

    def test_structured_text_uses_cascaded_grid_order(self):
        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:minmax(0px, 1fr) 120px'>"
            "<span style='width:50%; overflow:hidden; order:1 !important; order:0'>FirstLabel</span>"
            "<span style='width:50%; overflow:hidden'>SecondLabel</span></div>"
        )
        self.assertEqual(result, "FirstLabelSecondLabel")

        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px'>"
            "<span style='width:50%; overflow:hidden; order:1; order:bogus'>"
            "Clipped uncertain order</span></div>"
        )
        self.assertEqual(result, "")

        for order in ("order:calc(1)",):
            with self.subTest(order=order):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:minmax(0px, 1fr) 120px'>"
                    f"<span style='width:50%; overflow:hidden; {order}'>FirstLabel</span>"
                    "<span style='width:50%; overflow:hidden'>SecondLabel</span></div>"
                )
                # When order changes, the extractor conservatively retains both labels.
                self.assertEqual(result, "FirstLabelSecondLabel")

        for order in ("00", "-000", "+00", "0; order:bogus", "calc(0)"):
            with self.subTest(order=order):
                result = structured_text(
                    "<div style='display:grid; grid-template-columns:0px'>"
                    f"<span style='width:50%; overflow:hidden; order:{order}'>Clipped zero order</span></div>"
                )
                self.assertEqual(result, "")

    def test_structured_text_preserves_valid_unresolved_minimum_constraints(self):
        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px'>"
            "<span style='width:0; overflow:hidden; min-width:120px; min-width:0'>"
            "Clipped unitless zero</span></div>"
            "<div style='display:grid; width:0; grid-template-columns:fit-content(120px)'>"
            "<span style='width:100%; overflow:hidden'>Visible fit content</span></div>"
            "<div style='display:grid; width:0; grid-template-columns:0px'>"
            "<span style='width:100%; overflow:hidden; min-width:calc(10px + 10%)'>"
            "Visible unresolved minimum</span></div>"
        )
        self.assertEqual(result, "Visible fit content\nVisible unresolved minimum")

    def test_structured_text_retains_valid_grid_item_fit_content_minimum(self):
        for limit in ("120px", "calc(10px + 10%)"):
            with self.subTest(limit=limit):
                result = structured_text(
                    "<div style='display:grid; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; min-width:fit-content({limit})'>"
                    "Visible item minimum</span></div>"
                )
                self.assertEqual(result, "Visible item minimum")

    def test_structured_text_rejects_invalid_math_in_minimum_width_cascade(self):
        for minimum in (
            "calc(bogus 10px)", "calc(10)", "calc(0 + 10px)", "calc(10px+10%)",
            "calc(10px * 10px)", "clamp(0px, 10%)", "fit-content(-120px)",
        ):
            with self.subTest(minimum=minimum):
                result = structured_text(
                    "<div style='width:0; overflow:hidden; min-width:0; "
                    f"min-width:{minimum}'>Clipped after invalid minimum</div>"
                )
                self.assertEqual(result, "")

    def test_structured_text_keeps_default_order_grid_placement_snapshot(self):
        result = structured_text(
            "<div style='display:grid; width:120px; "
            "grid-template-columns:120px 0px'>"
            "<span style='order:0'>Visible first cell label</span>"
            "<span style='overflow:hidden'>Hidden clipped second child</span></div>"
        )
        self.assertEqual(result, "Visible first cell label")

    def test_structured_text_ignores_invalid_min_width_and_clamps_negative_math(self):
        for minimum in ("bogus", "calc(-1px)"):
            with self.subTest(minimum=minimum):
                result = structured_text(
                    "<div style='width:0; overflow:hidden; "
                    f"min-width:{minimum}'>Visible clipped block label</div>"
                )
                self.assertEqual(result, "")

    def test_structured_text_tokenizes_grid_alignment_with_css_whitespace(self):
        result = structured_text(
            "<div style='display:grid; grid-template-columns:0px'>"
            "<span style='overflow:hidden; justify-self:stretch; "
            "place-self:auto\u00a0start'>First</span></div>"
        )
        self.assertEqual(result, "")

    def test_structured_text_preserves_non_css_whitespace_in_alignment_values(self):
        for declaration in ("place-self:auto\u00a0", "place-self:\u00a0auto"):
            with self.subTest(declaration=declaration):
                result = structured_text(
                    "<div style='display:grid; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; justify-self:start; {declaration}'>"
                    "First</span></div>"
                )
                self.assertEqual(result, "First")

    def test_structured_text_skips_grid_placement_for_non_literal_order(self):
        for order in ("order:calc(pi)",):
            with self.subTest(order=order):
                result = structured_text(
                    "<div style='display:grid; width:0; "
                    "grid-template-columns:minmax(0px, 1fr) 120px'>"
                    f"<span style='overflow:hidden; {order}'>First</span>"
                    "<span>Second</span></div>"
                )
                self.assertEqual(result, "FirstSecond")

        for order in ("calc(pi)", "calc(e)", "calc(infinity)"):
            with self.subTest(single_zero_order=order):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; order:{order}'>First</span></div>"
                )
                self.assertEqual(result, "")

        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px 0px'>"
            "<span style='overflow:hidden; order:calc(pi)'>First</span>"
            "<span style='overflow:hidden'>Second</span></div>"
        )
        self.assertEqual(result, "")

        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px 120px'>"
            "<span style='overflow:hidden; order:calc(pi)'>First</span></div>"
        )
        self.assertEqual(result, "")

        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px 120px'>"
            "<span style='overflow:hidden; order:calc(pi)'>First</span>"
            "<span>Second</span></div>"
        )
        self.assertEqual(result, "FirstSecond")

        result = structured_text(
            "<div style='display:grid; width:0; grid-template-columns:0px'>"
            "<span style='overflow:hidden; order:0; "
            "order:var(--this+is-not-a-property)'>First</span></div>"
        )
        self.assertEqual(result, "")

    def test_structured_text_retains_label_for_valid_literal_minimum_width(self):
        for declaration in ("min-width:calc(pi * 20px)",):
            with self.subTest(declaration=declaration):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; {declaration}'>First</span></div>"
                )
                self.assertEqual(result, "First")

    def test_structured_text_matches_main_behavior_for_var_declarations(self):
        def zero_track(declaration):
            return (
                "<div style='display:grid; width:0; grid-template-columns:0px'>"
                f"<span style='overflow:hidden; {declaration}'>First</span></div>"
            )

        nested = "var(--a," * 9 + "stretch" + ")" * 9
        cases = (
            (
                "case-sensitive visibility",
                "<p style='--a:visible; --A:hidden; visibility:var(--a)'>Visible text</p>",
                "Visible text",
            ),
            (
                "case-sensitive width",
                "<p style='--x:200px; --X:0px; width:var(--x)'>Visible text</p>",
                "Visible text",
            ),
            (
                "case-sensitive alignment",
                zero_track("--a:stretch; --A:start; justify-self:var(--a)"),
                "",
            ),
            ("inline alignment variable", zero_track("--a:start; justify-self:var(--a)"), ""),
            ("place-self variable", zero_track("--a:stretch; place-self:var(--a)"), ""),
            ("alignment variable fallback", zero_track("justify-self:var(--a, stretch)"), ""),
            (
                "inherited width variable",
                "<div style='--x:200px; display:grid; width:0; grid-template-columns:0px'>"
                "<span style='overflow:hidden; width:var(--x)'>First</span></div>",
                "First",
            ),
            (
                "inherited alignment variable",
                "<div style='--a:stretch; justify-items:start; display:grid; width:0; "
                "grid-template-columns:0px'>"
                "<span style='overflow:hidden; justify-self:var(--a)'>First</span></div>",
                "",
            ),
            (
                "inherited case-sensitive alignment variable",
                "<div style='--a:stretch; --A:start; justify-items:start; display:grid; "
                "width:0; grid-template-columns:0px'>"
                "<span style='overflow:hidden; justify-self:var(--a)'>First</span></div>",
                "",
            ),
            ("unset custom property alignment", zero_track("--a:unset; justify-self:var(--a)"), ""),
            ("inherit custom property alignment", zero_track("--a:inherit; justify-self:var(--a)"), ""),
            ("deep alignment variable fallback", zero_track(f"justify-self:{nested}"), ""),
            ("minimum width variable zero", zero_track("--m:0px; min-width:var(--m)"), ""),
            ("undefined minimum width variable", zero_track("min-width:var(--m)"), ""),
            ("minimum width variable fallback", zero_track("min-width:var(--m, 0px)"), ""),
            ("minimum width variable positive", zero_track("--m:20px; min-width:var(--m)"), ""),
            ("order variable", zero_track("--rank:1; order:var(--rank)"), ""),
            (
                "grid track variable",
                "<div style='display:grid; width:0; grid-template-columns:0px var(--x)'>"
                "<span style='overflow:hidden'>First</span><span>Second</span></div>",
                "Second",
            ),
        )
        for label, html, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(structured_text(html), expected)

    def test_structured_text_handles_deeply_nested_var_declarations(self):
        nested = "var(--a," * 500 + "0px" + ")" * 500
        result = structured_text(
            f"<p style='min-width:{nested}'>Visible description</p>"
        )
        self.assertEqual(result, "Visible description")

        for declaration in (
            f"min-width:{nested}",
            f"justify-self:{nested}",
            f"place-self:{nested}",
            f"min-width:fit-content({nested})",
            f"order:{nested}",
        ):
            with self.subTest(declaration=declaration[:16]):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; {declaration}'>Visible description</span></div>"
                )
                self.assertEqual(result, "")

    def test_structured_text_uses_zero_track_as_minimum_width_percentage_basis(self):
        for minimum in (
            "min(50%, 20px)",
            "clamp(0px, 50%, 20px)",
            "max(0px, -10%)",
            "calc(50% - 10px)",
        ):
            with self.subTest(minimum=minimum):
                result = structured_text(
                    "<div style='display:grid; width:0; grid-template-columns:0px'>"
                    f"<span style='overflow:hidden; min-width:{minimum}'>First</span></div>"
                )
                self.assertEqual(result, "")

    def test_responsibility_parser_excludes_action_text_after_qualification_heading(self):
        description = (
            "Responsibilities\n- Maintain Python services.\n"
            "Qualifications\n- Maintain current CCNA certification."
        )

        self.assertEqual(_responsibilities(description), ["Maintain Python services."])

    def test_responsibility_parser_excludes_action_text_after_inline_qualification_heading(self):
        self.assertEqual(
            _responsibilities(
                "Qualifications: Required credentials\n- Maintain current CCNA certification."
            ),
            [],
        )

    def test_responsibility_parser_recognizes_common_qualification_heading_prefixes(self):
        for heading in ("Basic Qualifications", "Minimum Qualifications", "Minimum Requirements"):
            with self.subTest(heading=heading):
                self.assertEqual(
                    _responsibilities(f"{heading}\n- Maintain current CCNA certification."),
                    [],
                )

    def test_responsibility_parser_keeps_action_line_fallback_without_section_headings(self):
        description = "Build Python services.\nMaintain SQL reports."

        self.assertEqual(
            _responsibilities(description),
            ["Build Python services.", "Maintain SQL reports."],
        )

    def test_responsibility_parser_does_not_fallback_from_qualification_only_section(self):
        self.assertEqual(
            _responsibilities("Qualifications\nMaintain current CCNA certification."),
            [],
        )

    def test_responsibility_parser_fallback_survives_section_words_in_duty_prose(self):
        for duty in (
            "Build compliance tools for customer requirements.",
            "Build tools to manage customer responsibilities.",
        ):
            with self.subTest(duty=duty):
                self.assertEqual(_responsibilities(duty), [duty])

    def test_responsibility_section_action_text_can_mention_requirements(self):
        description = (
            "Responsibilities\nBuild compliance tools for customer requirements.\n"
            "Qualifications\nMaintain current CCNA certification."
        )

        self.assertEqual(
            _responsibilities(description),
            ["Build compliance tools for customer requirements."],
        )

    def test_source_adapters_use_structured_text_only_for_descriptions(self):
        adapters_and_payloads = (
            (Greenhouse("example"), {
                "id": 1, "title": "  Senior   Python Engineer  ",
                "location": {"name": "  Remote   USA  "}, "content": HTML,
                "absolute_url": "https://boards.greenhouse.io/example/jobs/1",
            }, "content"),
            (Remotive(), {
                "id": 1, "title": "  Senior   Python Engineer  ",
                "company_name": "  Example   Company  ",
                "candidate_required_location": "  Remote   USA  ",
                "description": HTML,
            }, "description"),
            (RemoteOK(), {
                "id": 1, "position": "  Senior   Python Engineer  ",
                "company": "  Example   Company  ", "location": "  Remote   USA  ",
                "description": HTML,
            }, "description"),
            (WeWorkRemotely(), {
                "title": "Example Company: Senior Python Engineer",
                "guid": "https://weworkremotely.com/remote-jobs/example-1",
                "link": "https://weworkremotely.com/remote-jobs/example-1",
                "description": HTML,
            }, "description"),
        )

        for adapter, raw, description_key in adapters_and_payloads:
            with self.subTest(adapter=type(adapter).__name__):
                original = dict(raw)
                normalized = adapter.normalize(raw)
                self.assertEqual(normalized["description"], EXPECTED)
                self.assertEqual(raw, original)
                self.assertNotIn("script-sentinel", normalized["description"])
                self.assertNotIn("style-sentinel", normalized["description"])
                self.assertNotIn("noscript-sentinel", normalized["description"])
                self.assertIsInstance(raw[description_key], str)

        greenhouse = adapters_and_payloads[0][0].normalize(adapters_and_payloads[0][1])
        remotive = adapters_and_payloads[1][0].normalize(adapters_and_payloads[1][1])
        remoteok = adapters_and_payloads[2][0].normalize(adapters_and_payloads[2][1])
        self.assertEqual(greenhouse["title"], "Senior   Python Engineer")
        self.assertEqual(greenhouse["location"], "Remote   USA")
        self.assertEqual(remotive["title"], "Senior   Python Engineer")
        self.assertEqual(remotive["attributes"]["company_name"], "Example   Company")
        self.assertEqual(remoteok["title"], "Senior   Python Engineer")
        self.assertEqual(remoteok["attributes"]["company_name"], "Example   Company")
        self.assertEqual(remoteok["location"], "Remote   USA")
        wwr = adapters_and_payloads[3][0].normalize(adapters_and_payloads[3][1])
        self.assertEqual(wwr["title"], "Senior Python Engineer")
        self.assertEqual(wwr["attributes"]["company_name"], "Example Company")


if __name__ == "__main__":
    unittest.main()
