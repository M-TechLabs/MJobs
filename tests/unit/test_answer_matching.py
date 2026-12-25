"""Local, bounded question matching for reusable application answers."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from services.documents import answers


class AnswerMatchingTests(unittest.TestCase):
    def matcher(self):
        matcher = getattr(answers, "match_answer_question", None)
        self.assertTrue(callable(matcher), "answer question matcher must be implemented")
        return matcher

    def test_skill_polarity_cannot_be_reversed_by_fuzzy_matching(self):
        match = self.matcher()
        for question, positive, negative in (
            ("Do you have experience administering Linux servers in production?", "have", "lack"),
            ("Are you able to administer Linux servers in a production environment?", "able", "unable"),
            ("Are you capable of administering Linux servers in production?", "capable", "incapable"),
        ):
            with self.subTest(negative=negative):
                opposite = question.replace(positive, negative)
                self.assertIsNone(match(question, opposite))
                self.assertIsNone(match(opposite, question))
                self.assertEqual(match(opposite, opposite)["method"], "EXACT_NORMALIZATION")
                self.assertIsNone(match(opposite, question.replace(positive, "not " + negative)))

    def test_neutral_place_name_does_not_signal_a_lack_of_experience(self):
        question = "Have you supported clients in Lackawanna County offices?"
        self.assertEqual(self.matcher()(question, question.upper()), {
            "method": "EXACT_NORMALIZATION", "score": 1.0,
        })
        self.assertEqual(self.matcher()(
            "What cloud providers have you used in Lackawanna County?",
            "Which cloud platforms have you worked with in Lackawanna County?",
        ), {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_exact_normalization_matches_only_case_and_punctuation_variants(self):
        result = self.matcher()("How many years of experience?", "HOW MANY YEARS OF EXPERIENCE!")

        self.assertEqual(result, {"method": "EXACT_NORMALIZATION", "score": 1.0})

    def test_symbols_and_non_ascii_letters_keep_different_subjects_apart(self):
        match = self.matcher()
        for question, saved in (
            # Exact normalization.
            ("Have you used C++?", "Have you used C#?"),
            ("Have you used C++?", "Have you used C?"),
            ("Have you used F#?", "Have you used F?"),
            ("Have you used .NET?", "Have you used NET?"),
            ("Do you speak fran\u00e7ais?", "Do you speak fran ais?"),
            ("\u0e01\u0e32 experience", "\u0e01\u0e35 experience"),
            # Curated semantic and filler-word fuzzy tiers.
            ("Do you have experience with C++?", "Have you used C#?"),
            ("Have you used the C++?", "Have you used C#?"),
        ):
            with self.subTest(question=question, saved=saved):
                self.assertIsNone(match(question, saved))
                self.assertIsNone(match(saved, question))

    def test_symbol_bearing_subjects_still_match_their_own_variants(self):
        match = self.matcher()
        for question, saved, method in (
            ("HAVE YOU USED C++ ?", "Have you used C++.", "EXACT_NORMALIZATION"),
            ("Do you have experience with C++?", "Have you used C++?", "CURATED_SEMANTIC"),
            ("Have you used the C#?", "Have you used C#?", "FUZZY"),
        ):
            with self.subTest(question=question):
                self.assertEqual(match(question, saved)["method"], method)

    def test_normalization_folds_equivalent_spellings_of_a_subject(self):
        for question, saved in (
            ("Have you used (C#)?", "Have you used C\u266f?"),
            ("Have you used .NET?", "have you used: .net"),
            ("Do you speak franc\u0327ais?", "Do you speak fran\u00e7ais?"),
        ):
            with self.subTest(question=question):
                self.assertEqual(answers.normalize_question(question),
                                 answers.normalize_question(saved))

    def test_shared_key_table(self):
        root = Path(__file__).resolve().parents[2]
        table = json.loads((root / "apps" / "web" / "src" / "answer-question-key-cases.json")
                           .read_text(encoding="utf-8"))
        for expected_same, name in ((False, "different"), (True, "same")):
            for left, right in table[name]:
                with self.subTest(left=left, right=right):
                    self.assertEqual(answers.normalize_question(left)
                                     == answers.normalize_question(right), expected_same)
                    if not expected_same:
                        self.assertIsNone(self.matcher()(left, right))
                        self.assertIsNone(self.matcher()(right, left))

    def test_empty_keys_never_match_anything(self):
        match = self.matcher()
        for question in ("", "?", " *", " -"):
            self.assertEqual(answers.normalize_question(question), "")
            with self.subTest(question=question):
                self.assertIsNone(match(question, "Something"))
                self.assertIsNone(match(question, question))

    def test_edge_keys_with_leading_separators_match_browser_and_exact_values(self):
        edges = {
            " *": "",
            "* ?": "*",
            " -": "",
            ":*": "",
            ":-": "",
            "*": "*",
            "-": "-",
        }
        for question, expected in edges.items():
            with self.subTest(question=question):
                self.assertEqual(answers.normalize_question(question), expected)
        match = self.matcher()
        self.assertIsNone(match(" *", "*"))
        self.assertIsNone(match(" -", "-"))
        self.assertIsNone(match("* ?", "?"))
        self.assertEqual(answers.normalize_question("* ?"), answers.normalize_question("*"))
        self.assertIsNone(match("* ?", "*"))
        self.assertEqual(match("Have you used C++?", "Have you used C++?"), {
            "method": "EXACT_NORMALIZATION", "score": 1.0,
        })

    def test_inserting_any_kept_character_changes_the_key(self):
        whitespace = set("\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000")
        whitespace.update(map(chr, range(0x2000, 0x200B)))
        quotes = set("\"'\xab\xbb\u2039\u203a\u300c\u300d\u300e\u300f\uff02\uff07")
        quotes.update(map(chr, range(0x2018, 0x2020)))
        ending = set(".?!\u2026\u3002\uff1f\uff01:,;\u2013\u2014\u2015")
        # Read as a space only in some positions; each rule keeps them elsewhere.
        # U+037E is canonically a semicolon, so NFC makes it one.
        separators = set(",:;()[]{}\u037e")
        hyphens = set("-\u2010\u2011")
        key = answers.normalize_question
        word, number = key("used c now"), key("used 50 now")
        unchanged = []
        for point in range(0x110000):
            char = chr(point)
            if 0xD800 <= point <= 0xDFFF or char in whitespace or char in quotes:
                continue
            between_digits = key(f"used 5{char}0 now") == number
            if char in separators:
                variants = []
            elif char in hyphens:
                variants = [f"used c{char} now", f"used {char}c now"]
            else:
                variants = [f"used c{char} now", f"used c {char} now", f"used {char}c now"]
                if char not in ending:
                    variants.append(f"used c now{char}")
            if between_digits or any(key(variant) == word for variant in variants):
                unchanged.append(hex(point))
        self.assertEqual(unchanged[:20], [])

    def test_characters_unknown_to_either_runtime_stay_distinct(self):
        # Assigned after Unicode 15.0 (CJK extension I, new emoji, new case
        # pair) or never assigned: none may fold two questions together.
        match = self.matcher()
        for left, right in (
            ("\U0002ebf0", "\U0002ebf1"),
            ("\U0001fa89", "\U0001fa8f"),
            ("\u1c89", "\u1c8a"),
            ("\u0378", "\u0379"),
            ("\U000e0080", "\U000e0081"),
        ):
            with self.subTest(left=ascii(left)):
                question = f"Have you used {left}?"
                saved = f"Have you used {right}?"
                self.assertIsNone(match(question, saved))
                self.assertIsNone(match(question, "Have you used?"))
                self.assertNotEqual(answers.normalize_question(question),
                                    answers.normalize_question(saved))

    def test_every_code_point_has_the_same_key_in_python_and_browser(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node unavailable for cross-language matcher parity")
        root = Path(__file__).resolve().parents[2]
        matcher_path = root / "apps" / "web" / "src" / "answer-matching.ts"
        script = (
            f"import {{normalizeAnswerQuestion}} from {json.dumps(matcher_path.as_uri())};\n"
            "const keys = [];\n"
            "for (let point = 0; point <= 0x10ffff; point++) {\n"
            "  if (point >= 0xd800 && point <= 0xdfff) continue;\n"
            "  const c = String.fromCodePoint(point); keys.push(['a' + c + 'b', 'a ' + c + ' b', 'a b' + c, '1' + c + '2'].map(normalizeAnswerQuestion));\n"
            "}\n"
            "process.stdout.write(JSON.stringify(keys));\n"
        )
        result = subprocess.run(
            [node, "--no-warnings", "--experimental-strip-types",
             "--input-type=module", "-e", script],
            cwd=root, capture_output=True, timeout=120, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        points = [point for point in range(0x110000) if not 0xD800 <= point <= 0xDFFF]
        different = [
            hex(point) for point, key in zip(points, json.loads(result.stdout.decode("utf-8")), strict=True)
            if [answers.normalize_question(text) for text in
                (f"a{chr(point)}b", f"a {chr(point)} b", f"a b{chr(point)}",
                 f"1{chr(point)}2")] != key
        ]
        self.assertEqual(different[:20], [])

    def test_edge_and_generated_question_keys_match_browser(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node unavailable for cross-language matcher parity")
        root = Path(__file__).resolve().parents[2]
        table = json.loads((root / "apps" / "web" / "src" / "answer-question-key-cases.json")
                           .read_text(encoding="utf-8"))
        cases = [text for group in table.values() for pair in group for text in pair]
        cases += [
            "", "*", "-", " *", "* ?", " -", ":*", ":-", ",*", ", -",
            "* Country", "Country *", "Country (required)", "Country (required):",
            "C*", "A*", "\t*", "*\t?", " Country * ",
        ]
        prefixes = ("", " ", " :", ",", ";", "(", " -")
        cores = ("Country", "C", "*")
        suffixes = ("", " ", " *", "*", " -", "-", "?", " ?", ":*", " (required)", "(required)")
        cases += sorted({prefix + core + suffix for prefix in prefixes
                         for core in cores for suffix in suffixes})
        cases = list(dict.fromkeys(cases))
        matcher_path = root / "apps" / "web" / "src" / "answer-matching.ts"
        script = (
            "import fs from 'node:fs';\n"
            f"import {{normalizeAnswerQuestion}} from {json.dumps(matcher_path.as_uri())};\n"
            "const cases=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "process.stdout.write(JSON.stringify(cases.map(normalizeAnswerQuestion)));\n"
        )
        result = subprocess.run(
            [node, "--no-warnings", "--experimental-strip-types",
             "--input-type=module", "-e", script],
            input=json.dumps(cases), cwd=root, capture_output=True, timeout=120, check=False,
            text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [answers.normalize_question(text) for text in cases],
            json.loads(result.stdout),
        )

    def test_fuzzy_matching_allows_only_filler_word_differences(self):
        cases = (
            (
                "How many years of professional experience have you had?",
                "How many years of professional experience have you had, please?",
                0.9,
            ),
            (
                "Please describe the tools and skills that you use.",
                "Describe tools and skills that you use.",
                0.778,
            ),
            (
                "Have you used a Python framework?",
                "Have you used Python framework?",
                0.833,
            ),
            (
                "Please describe the tools and skills that you have used in the "
                "modern web production environments.",
                "Describe tools and skills that you have used in modern web "
                "production environments.",
                0.813,
            ),
        )
        for question, saved_question, score in cases:
            with self.subTest(question=question):
                self.assertEqual(self.matcher()(question, saved_question), {
                    "method": "FUZZY", "score": score,
                })

    def test_fuzzy_matching_rejects_non_filler_token_changes(self):
        cases = (
            ("What is your current job title?", "What is your desired job title?"),
            ("Are you available to work weekends?",
             "Are you available to work weekdays?"),
            ("Have you used Python in production?",
             "Have you used Java in production?"),
            ("Do you have experience with Python in production?",
             "Do you have experience with Java in production?"),
            ("Do you have experience with cats and dogs?",
             "Do you have experience with cats or dogs?"),
            ("Have you delivered projects before launch?",
             "Have you delivered projects after launch?"),
            ("Did you migrate from SQLite?",
             "Did you migrate to SQLite?"),
            ("Can you work onsite five days a week?",
             "Must you work onsite five days a week?"),
            ("Have you tested all modules in production?",
             "Have you tested some modules in production?"),
            ("Have you not used Python in production?",
             "Have you never used Python in production?"),
            ("Are you available to work weekends and holidays?",
             "Are you available to work weekends?"),
            ("How many years of professional experience have you had?",
             "How many years of professional experience do you have?"),
            ("Have you supported clients in Lackawanna County offices?",
             "Have you supported clients in county offices?"),
        )
        matcher = self.matcher()
        for question, saved_question in cases:
            with self.subTest(question=question, saved_question=saved_question):
                self.assertIsNone(matcher(question, saved_question))
                self.assertIsNone(matcher(saved_question, question))

    def test_fuzzy_matching_rejects_opposite_positive_and_not_polarity(self):
        self.assertIsNone(self.matcher()(
            "Have you supported production systems?",
            "Have you not supported production systems?",
        ))
        self.assertIsNone(self.matcher()(
            "Can you support production systems?",
            "Can you not support production systems?",
        ))

    def test_fuzzy_matching_rejects_positive_and_never_verb_forms(self):
        self.assertIsNone(self.matcher()(
            "Have you managed Linux servers in production?",
            "Have you never managed Linux servers in production?",
        ))
        self.assertIsNone(self.matcher()(
            "Can you administer Linux servers?",
            "Can't you administer Linux servers?",
        ))

    def test_configured_match_confidence_threshold_filters_fuzzy_matches(self):
        question = "Please describe the tools and skills that you use."
        saved_question = "Describe tools and skills that you use."

        self.assertIsNone(self.matcher()(question, saved_question, minimum_confidence=0.80))
        self.assertEqual(self.matcher()(question, saved_question, minimum_confidence=0.75)["score"], 0.778)

    def test_match_threshold_boundary_uses_the_visible_rounded_score(self):
        result = self.matcher()(
            "Please describe the tools and skills that you use.",
            "Describe tools and skills that you use.",
            minimum_confidence=0.778,
        )

        self.assertEqual(result, {"method": "FUZZY", "score": 0.778})

    def test_half_up_rounding_matches_the_browser_at_threshold_boundary(self):
        question = (
            "Please describe the tools and skills that you have used in the modern "
            "web production environments."
        )
        saved_question = (
            "Describe tools and skills that you have used in modern web "
            "production environments."
        )

        self.assertEqual(self.matcher()(question, saved_question), {
            "method": "FUZZY", "score": 0.813,
        })
        self.assertEqual(self.matcher()(
            question, saved_question, minimum_confidence=0.813,
        ), {"method": "FUZZY", "score": 0.813})
        self.assertIsNone(self.matcher()(
            question, saved_question, minimum_confidence=0.814,
        ))

    def test_curated_semantic_synonyms_are_distinct_from_fuzzy_matching(self):
        result = self.matcher()(
            "What coding languages have you worked with?",
            "Which programming languages have you used?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_semantic_matching_normalizes_punctuation_before_curated_rewrites(self):
        cases = (
            ("Have you completed your bachelor\u2019s degree?",
             "Have you earned a bachelor's degree?"),
            ("Have you completed your bachelor\u2019s degree?",
             "Have you earned a bachelor\u2019s degree?"),
            ("What tech-stack have you worked with?",
             "Which technology stack have you used?"),
            ("What job-title do you currently have?",
             "What position do you currently have?"),
            ("Do you have experience, with Python in production?",
             "Have you used Python in production?"),
            ("Do you have experience, using Python in production?",
             "Have you used Python in production?"),
        )
        for question, saved_question in cases:
            with self.subTest(question=question):
                self.assertEqual(self.matcher()(question, saved_question), {
                    "method": "CURATED_SEMANTIC", "score": 0.95,
                })

    def test_python_and_browser_matchers_agree_across_languages(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node unavailable for cross-language matcher parity")
        root = Path(__file__).resolve().parents[2]
        matcher_path = root / "apps" / "web" / "src" / "answer-matching.ts"
        cases = [
            ["Have you completed your bachelor\u2019s degree?",
             "Have you earned a bachelor's degree?"],
            ["Have you completed your bachelor\u2019s degree?",
             "Have you earned a bachelor\u2019s degree?"],
            ["What tech-stack have you worked with?",
             "Which technology stack have you used?"],
            ["What job-title do you currently have?",
             "What position do you currently have?"],
            ["Do you have experience, with Python in production?",
             "Have you used Python in production?"],
            ["Do you have experience, using Python in production?",
             "Have you used Python in production?"],
            ["Are you available to work on weekends?", "Can you work weekends?"],
            ["Are you open to relocation?", "Are you willing to relocate?"],
            ["What CRM systems have you used?",
             "Which customer relationship management systems have you used?"],
            ["Which job titles have you held?", "Which positions have you held?"],
            ["What is your current job title?", "What is your desired job title?"],
            ["Are you available to work weekends?",
             "Are you available to work weekdays?"],
            ["Have you used Python in production?",
             "Have you used Java in production?"],
            ["Do you have experience with Python in production?",
             "Do you have experience with Java in production?"],
            ["Do you have experience with cats and dogs?",
             "Do you have experience with cats or dogs?"],
            ["Have you delivered projects before launch?",
             "Have you delivered projects after launch?"],
            ["Did you migrate from SQLite?", "Did you migrate to SQLite?"],
            ["Can you work onsite five days a week?",
             "Must you work onsite five days a week?"],
            ["Have you tested all modules in production?",
             "Have you tested some modules in production?"],
            ["Have you not used Python in production?",
             "Have you never used Python in production?"],
            ["Are you available to work weekends and holidays?",
             "Are you available to work weekends?"],
            ["How many years of professional experience have you had?",
             "How many years of professional experience do you have?"],
            ["Have you supported clients in Lackawanna County offices?",
             "Have you supported clients in county offices?"],
            ["How many years of professional experience have you had?",
             "How many years of professional experience have you had, please?"],
            ["Please describe the tools and skills that you use.",
             "Describe tools and skills that you use."],
            ["Have you used a Python framework?",
             "Have you used Python framework?"],
            ["Please describe the tools and skills that you have used in the modern "
             "web production environments.",
             "Describe tools and skills that you have used in modern web "
             "production environments."],
            ["How many years of experience?", "HOW MANY YEARS OF EXPERIENCE!"],
            ["Are you legally authorized for employment in the United States?",
             "Are you authorized to work in the US?"],
            ["Have you used C++?", "Have you used C#?"],
            ["Have you used .NET?", "Have you used NET?"],
            ["Have you used (C#)?", "Have you used C\u266f?"],
            ["Do you speak franc\u0327ais?", "Do you speak fran\u00e7ais?"],
            ["\u0e01\u0e32 experience", "\u0e01\u0e35 experience"],
            ["Do you have experience with C++?", "Have you used C++?"],
            ["Have you used the C#?", "Have you used C#?"],
            ["Have you used \U0002ebf0?", "Have you used \U0002ebf1?"],
            ["What CRM\u00e9 have you used?",
             "What customer relationship management\u00e9 have you used?"],
            ["What CRM\U0002ebf0 have you used?",
             "What customer relationship management\U0002ebf0 have you used?"],
            ["What \u0131tsm tools have you used?",
             "What it service management tools have you used?"],
        ]
        script = (
            "import fs from 'node:fs';\n"
            f"import {{matchAnswerQuestion}} from {json.dumps(matcher_path.as_uri())};\n"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "console.log(JSON.stringify(cases.map(([q, s]) => matchAnswerQuestion(q, s))));\n"
        )
        result = subprocess.run(
            [node, "--no-warnings", "--experimental-strip-types",
             "--input-type=module", "-e", script],
            cwd=root, input=json.dumps(cases), capture_output=True,
            text=True, encoding="utf-8", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        browser_results = json.loads(result.stdout)
        backend_results = [self.matcher()(question, saved) for question, saved in cases]
        self.assertEqual(backend_results, browser_results)

    def test_cloud_provider_and_platform_wording_is_a_curated_ordinary_match(self):
        result = self.matcher()(
            "What cloud providers have you used?",
            "Which cloud platforms have you worked with?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_weekend_availability_wording_is_a_curated_ordinary_match(self):
        for question in (
            "Are you available to work weekends?",
            "Are you available on weekends?",
            "Are you available to work on weekends?",
            "Are you available weekends?",
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matcher()(
                    question, "Can you work on weekends?"), {
                        "method": "CURATED_SEMANTIC", "score": 0.95,
                    })

    def test_weekend_availability_does_not_match_weekday_availability(self):
        self.assertIsNone(self.matcher()(
            "Are you available to work weekends?",
            "Can you work on weekdays?",
        ))

    def test_weekend_availability_does_not_match_opposite_polarity(self):
        self.assertIsNone(self.matcher()(
            "Are you available to work weekends?",
            "Are you unavailable to work weekends?",
        ))

    def test_weekend_semantics_do_not_expand_to_legal_or_sensitive_questions(self):
        matcher = self.matcher()
        weekend = "Are you available to work weekends?"
        for restricted in (
            "Are you legally authorized to work in the United States?",
            "Are you authorized to work in the US?",
            "What is your ethnic origin?",
            "Do you have a disability?",
        ):
            with self.subTest(restricted=restricted):
                self.assertIsNone(matcher(weekend, restricted))

    def test_itsm_acronym_and_expansion_are_a_curated_ordinary_match(self):
        result = self.matcher()(
            "Which ITSM tools have you used?",
            "Which IT service management tools have you used?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_technology_stack_shorthand_is_a_curated_ordinary_match(self):
        result = self.matcher()(
            "What tech stack have you worked with?",
            "Which technology stack have you used?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_technology_stack_rewrite_does_not_match_a_different_topic(self):
        result = self.matcher()(
            "What tech stack have you worked with?",
            "Which software license stack have you used?",
        )

        self.assertIsNone(result)

    def test_itsm_does_not_expand_to_the_near_miss_service_desk_term(self):
        result = self.matcher()(
            "Which ITSM tools have you used?",
            "Which IT service desk tools have you used?",
        )

        self.assertIsNone(result)

    def test_crm_acronym_and_expansion_are_a_curated_ordinary_match(self):
        result = self.matcher()(
            "What CRM systems have you used?",
            "Which customer relationship management systems have you used?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_crm_does_not_expand_to_a_different_phrase(self):
        result = self.matcher()(
            "What CRM systems have you used?",
            "Which customer response management systems have you used?",
        )

        self.assertIsNone(result)

    def test_held_job_title_and_position_wording_are_curated_equivalents(self):
        for question, saved_question in (
            ("Which job titles have you held?", "Which positions have you held?"),
            ("What job title do you currently have?", "What position do you currently have?"),
        ):
            with self.subTest(question=question):
                self.assertEqual(self.matcher()(question, saved_question), {
                    "method": "CURATED_SEMANTIC", "score": 0.95,
                })

    def test_job_title_equivalence_does_not_match_a_desired_position(self):
        result = self.matcher()(
            "Which job titles are you targeting?",
            "Which positions have you held?",
        )

        self.assertIsNone(result)

    def test_completed_bachelors_degree_wording_is_a_curated_equivalent(self):
        result = self.matcher()(
            "Have you completed your bachelor's degree?",
            "Have you earned a bachelor's degree?",
        )

        self.assertEqual(result, {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_bachelors_degree_equivalence_does_not_include_in_progress_study(self):
        result = self.matcher()(
            "Have you completed your bachelor's degree?",
            "Are you currently pursuing a bachelor's degree?",
        )

        self.assertIsNone(result)

    def test_skill_use_and_experience_stems_are_curated_equivalents(self):
        for saved_question in (
            "Do you have experience with Python in production?",
            "Do you have experience using Python in production?",
        ):
            with self.subTest(saved_question=saved_question):
                self.assertEqual(self.matcher()(
                    "Have you used Python in production?", saved_question), {
                        "method": "CURATED_SEMANTIC", "score": 0.95,
                    })

    def test_skill_experience_equivalence_requires_the_same_skill_and_context(self):
        matcher = self.matcher()
        question = "Have you used Python in production?"
        for different in (
            "Do you have experience with Linux in production?",
            "Do you have experience with Python in testing?",
            "Do you have experience teaching Python in production?",
        ):
            with self.subTest(different=different):
                self.assertIsNone(matcher(question, different))

    def test_skill_experience_equivalence_respects_negation(self):
        matcher = self.matcher()
        self.assertIsNone(matcher(
            "Have you used Python in production?",
            "Do you have no experience with Python in production?",
        ))

    def test_relocation_preference_paraphrases_are_curated_equivalents(self):
        self.assertEqual(self.matcher()(
            "Are you open to relocation?",
            "Are you willing to relocate?",
        ), {"method": "CURATED_SEMANTIC", "score": 0.95})

    def test_relocation_preference_does_not_match_travel_or_location_questions(self):
        matcher = self.matcher()
        question = "Are you open to relocation?"
        for different in (
            "Are you willing to travel?",
            "Are you willing to work in the office?",
        ):
            with self.subTest(different=different):
                self.assertIsNone(matcher(question, different))

    def test_unrelated_near_miss_does_not_match(self):
        result = self.matcher()(
            "How many years of education?",
            "How many years of professional experience do you have?",
        )

        self.assertIsNone(result)

    def test_sensitive_or_legal_prompts_are_never_reusable_matches(self):
        result = self.matcher()(
            "Are you legally authorized for employment in the United States?",
            "Are you authorized to work in the US?",
        )

        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
