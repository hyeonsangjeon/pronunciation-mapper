import copy
import pickle
import threading
import unicodedata
import unittest

from pronunciation_mapper.mapper import PronunciationMapper


class CountingMapper(PronunciationMapper):
    def _refresh_indexes(self, **kwargs):
        self.refresh_count = getattr(self, "refresh_count", 0) + 1
        return super()._refresh_indexes(**kwargs)


class LegacyPlainStateMapper(PronunciationMapper):
    """Pickle fixture that emits the unversioned v2.0.1 plain ``__dict__``."""

    def __getstate__(self):
        return dict(self.__dict__)


class TestCandidateRankingCache(unittest.TestCase):
    def test_rapidfuzz_distance_matches_legacy_levenshtein_semantics(self):
        mapper = PronunciationMapper([])
        cases = (
            ("", "", 0),
            ("kitten", "sitting", 3),
            ("고객", "고급", 1),
            ("👩‍💻", "👩‍🔧", 1),
        )

        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(
                    mapper._calculate_levenshtein_distance(left, right), expected
                )

    def test_cache_returns_copy_and_exposes_hits(self):
        mapper = PronunciationMapper(
            ["customer", "product", "transaction"], candidate_cache_size=2
        )

        first = mapper.rank_candidates("custmer", limit=2)
        first.append(("not-a-real-candidate", 0.0))
        second = mapper.rank_candidates("custmer", limit=2)

        self.assertNotIn(("not-a-real-candidate", 0.0), second)
        info = mapper.candidate_cache_info()
        self.assertEqual(info.hits, 1)
        self.assertEqual(info.misses, 1)
        self.assertEqual(info.currsize, 1)

        mapper.rank_candidates("prodct", limit=2)
        mapper.rank_candidates("transction", limit=2)
        self.assertLessEqual(mapper.candidate_cache_info().currsize, 2)

    def test_cache_can_be_disabled_and_cleared(self):
        mapper = PronunciationMapper(["customer"], candidate_cache_size=0)

        mapper.rank_candidates("custmer")
        mapper.rank_candidates("custmer")
        self.assertEqual(mapper.candidate_cache_info().currsize, 0)
        self.assertEqual(mapper.candidate_cache_info().hits, 0)

        mapper.clear_candidate_cache()
        self.assertEqual(mapper.candidate_cache_info().misses, 0)

    def test_refresh_clears_cached_result(self):
        mapper = PronunciationMapper(["customer"])
        mapper.rank_candidates("뉴텀")
        self.assertEqual(mapper.candidate_cache_info().currsize, 1)

        mapper.add_custom_mapping("뉴텀", "newterm")

        self.assertEqual(mapper.candidate_cache_info().currsize, 0)
        self.assertEqual(mapper.find_closest_term("뉴텀"), ("newterm", 0.0))

    def test_cache_size_validation(self):
        for value in (True, -1, 1.5, "10"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    PronunciationMapper(["customer"], candidate_cache_size=value)


class TestAtomicIndexSnapshots(unittest.TestCase):
    def test_reader_finishes_on_one_snapshot_during_mapping_refresh(self):
        mapper = PronunciationMapper(["customer", "product", "transaction"])
        entered_distance = threading.Event()
        release_distance = threading.Event()
        original_distance = mapper._normalized_distance

        def blocking_distance(left, right):
            if not entered_distance.is_set():
                entered_distance.set()
                if not release_distance.wait(timeout=5):
                    raise TimeoutError("test did not release candidate reader")
            return original_distance(left, right)

        mapper._normalized_distance = blocking_distance
        results = []
        errors = []

        def read_candidates():
            try:
                results.append(mapper.rank_candidates("custmer", limit=10))
            except Exception as error:  # pragma: no cover - regression signal
                errors.append(error)

        reader = threading.Thread(target=read_candidates)
        reader.start()
        self.assertTrue(entered_distance.wait(timeout=5))
        try:
            mapper.add_custom_mapping("신규", "newterm")
        finally:
            release_distance.set()
        reader.join(timeout=5)

        self.assertFalse(reader.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertNotIn("newterm", {term for term, _ in results[0]})
        self.assertEqual(mapper.find_closest_term("신규"), ("newterm", 0.0))

    def test_derived_indexes_remain_immutable(self):
        mapper = PronunciationMapper(["customer"], custom_mappings={"고객": "customer"})

        with self.assertRaises(TypeError):
            mapper.aliases_by_target["customer"] = ("사용자",)
        self.assertIsInstance(mapper.aliases_by_target["customer"], tuple)


class TestV1MutableCompatibilityViews(unittest.TestCase):
    def test_public_views_remain_real_list_and_dict_instances(self):
        mapper = PronunciationMapper(["customer"])

        self.assertIsInstance(mapper.db_terms, list)
        self.assertIsInstance(mapper.term_mappings, dict)

    def test_db_terms_mutations_refresh_candidate_indexes(self):
        mapper = PronunciationMapper(["customer"])
        original_view = mapper.db_terms

        mapper.db_terms.append("newterm")
        mapper.db_terms.extend(["server", "product"])
        mapper.db_terms.insert(0, "account")
        mapper.db_terms[1:2] = ["invoice"]
        mapper.db_terms += ["transaction"]

        self.assertIs(mapper.db_terms, original_view)
        self.assertEqual(mapper.find_closest_term("newterm"), ("newterm", 0.0))
        self.assertEqual(mapper.find_closest_term("invoice"), ("invoice", 0.0))
        self.assertEqual(mapper.find_closest_term("transaction"), ("transaction", 0.0))

        removed = mapper.db_terms.pop()
        del mapper.db_terms[0]
        mapper.db_terms.remove("server")
        mapper.db_terms.reverse()
        mapper.db_terms.sort()

        self.assertEqual(removed, "transaction")
        self.assertNotIn("account", mapper._index_snapshot.db_term_set)
        self.assertNotIn("server", mapper._index_snapshot.db_term_set)
        self.assertEqual(mapper.db_terms, sorted(mapper.db_terms))

    def test_term_mapping_mutations_refresh_alias_indexes(self):
        mapper = PronunciationMapper(["customer", "server", "product"])
        original_view = mapper.term_mappings

        mapper.term_mappings["고객"] = "customer"
        mapper.term_mappings.update({"서버스": "server"})
        mapper.term_mappings |= {"상품": "product"}
        mapper.term_mappings.setdefault("고객님", "customer")

        self.assertIs(mapper.term_mappings, original_view)
        self.assertEqual(mapper.find_closest_term("고객"), ("customer", 0.0))
        self.assertEqual(mapper.find_closest_term("서버스"), ("server", 0.0))
        self.assertEqual(mapper.find_closest_term("상품"), ("product", 0.0))
        self.assertIn("고객님", mapper.aliases_by_target["customer"])

        self.assertEqual(mapper.term_mappings.pop("고객"), "customer")
        del mapper.term_mappings["서버스"]
        self.assertIsNone(mapper._direct_target("고객"))
        self.assertIsNone(mapper._direct_target("서버스"))

    def test_invalid_direct_mutation_is_atomic(self):
        mapper = PronunciationMapper(["customer"], custom_mappings={"고객": "customer"})
        terms_before = list(mapper.db_terms)
        mappings_before = dict(mapper.term_mappings)
        snapshot_before = mapper._index_snapshot

        with self.assertRaises(ValueError):
            mapper.db_terms.append("")
        with self.assertRaises(ValueError):
            mapper.term_mappings["사용자"] = ""

        self.assertEqual(mapper.db_terms, terms_before)
        self.assertEqual(mapper.term_mappings, mappings_before)
        self.assertIs(mapper._index_snapshot, snapshot_before)

    def test_clear_and_multiply_refresh_indexes(self):
        mapper = PronunciationMapper(
            ["customer", "server"], custom_mappings={"고객": "customer"}
        )

        mapper.db_terms *= 0
        self.assertEqual(mapper.db_terms, [])
        self.assertEqual(mapper.rank_candidates("고객"), [])

        mapper.term_mappings.clear()
        self.assertEqual(mapper.term_mappings, {})
        self.assertEqual(dict(mapper._index_snapshot.term_mappings), {})

    def test_attribute_assignment_reuses_views_and_normalizes_unicode(self):
        mapper = CountingMapper(["customer"], unicode_normalization="NFKC")
        terms_view = mapper.db_terms
        mappings_view = mapper.term_mappings
        refreshes = mapper.refresh_count
        decomposed_customer = unicodedata.normalize("NFD", "고객")

        mapper.db_terms = (term for term in (decomposed_customer, "ｓｅｒｖｅｒ"))
        self.assertEqual(mapper.refresh_count, refreshes + 1)
        self.assertIs(mapper.db_terms, terms_view)
        self.assertEqual(mapper.db_terms, ["고객", "server"])

        mapper.term_mappings = {unicodedata.normalize("NFD", "사용자"): "ｓｅｒｖｅｒ"}
        self.assertEqual(mapper.refresh_count, refreshes + 2)
        self.assertIs(mapper.term_mappings, mappings_view)
        self.assertEqual(mapper.term_mappings, {"사용자": "server"})
        self.assertEqual(mapper.find_closest_term("사용자"), ("server", 0.0))

    def test_augmented_assignment_publishes_only_once(self):
        mapper = CountingMapper(["customer"])
        refreshes = mapper.refresh_count
        terms_view = mapper.db_terms
        mappings_view = mapper.term_mappings

        mapper.db_terms += ["server"]
        self.assertEqual(mapper.refresh_count, refreshes + 1)
        self.assertIs(mapper.db_terms, terms_view)

        mapper.term_mappings |= {"서버": "server"}
        self.assertEqual(mapper.refresh_count, refreshes + 2)
        self.assertIs(mapper.term_mappings, mappings_view)
        self.assertEqual(mapper.find_closest_term("서버"), ("server", 0.0))

    def test_invalid_attribute_assignment_is_atomic(self):
        mapper = PronunciationMapper(["customer"], custom_mappings={"고객": "customer"})
        terms_view = mapper.db_terms
        mappings_view = mapper.term_mappings
        terms_before = list(terms_view)
        mappings_before = dict(mappings_view)
        snapshot_before = mapper._index_snapshot

        for invalid in ("customer", None, ["customer", ""]):
            with self.subTest(db_terms=invalid):
                with self.assertRaises((TypeError, ValueError)):
                    mapper.db_terms = invalid
        for invalid in ([], None, {"고객": ""}):
            with self.subTest(term_mappings=invalid):
                with self.assertRaises((TypeError, ValueError)):
                    mapper.term_mappings = invalid

        self.assertIs(mapper.db_terms, terms_view)
        self.assertIs(mapper.term_mappings, mappings_view)
        self.assertEqual(mapper.db_terms, terms_before)
        self.assertEqual(mapper.term_mappings, mappings_before)
        self.assertIs(mapper._index_snapshot, snapshot_before)

    def test_add_custom_mapping_after_attribute_replacement(self):
        mapper = PronunciationMapper(["customer"])
        terms_view = mapper.db_terms
        mappings_view = mapper.term_mappings

        mapper.db_terms = ["server"]
        mapper.term_mappings = {}
        mapper.add_custom_mapping("청구", "invoice")

        self.assertIs(mapper.db_terms, terms_view)
        self.assertIs(mapper.term_mappings, mappings_view)
        self.assertEqual(mapper.find_closest_term("청구"), ("invoice", 0.0))
        self.assertIn("invoice", mapper.db_terms)


class TestMapperSerialization(unittest.TestCase):
    def test_pickle_and_deepcopy_rebuild_runtime_state(self):
        mapper = PronunciationMapper(
            ["customer", "server"],
            custom_mappings={"고객": "customer", "서버": "server"},
            candidate_cache_size=7,
            unicode_normalization="NFKC",
        )
        mapper.rank_candidates("custmer")

        for clone in (pickle.loads(pickle.dumps(mapper)), copy.deepcopy(mapper)):
            with self.subTest(clone=type(clone).__name__):
                self.assertIsInstance(clone.db_terms, list)
                self.assertIsInstance(clone.term_mappings, dict)
                self.assertEqual(clone.db_terms, mapper.db_terms)
                self.assertEqual(clone.term_mappings, mapper.term_mappings)
                self.assertEqual(clone.find_closest_term("고객"), ("customer", 0.0))
                self.assertEqual(clone.candidate_cache_info().maxsize, 7)

                clone.db_terms.append("invoice")
                clone.term_mappings["청구"] = "invoice"
                self.assertEqual(clone.find_closest_term("청구"), ("invoice", 0.0))
                self.assertNotIn("invoice", mapper.db_terms)
                self.assertNotIn("청구", mapper.term_mappings)

    def test_detached_public_views_pickle_as_plain_containers(self):
        mapper = PronunciationMapper(["customer"], custom_mappings={"고객": "customer"})

        terms = pickle.loads(pickle.dumps(mapper.db_terms))
        mappings = pickle.loads(pickle.dumps(mapper.term_mappings))

        self.assertIs(type(terms), list)
        self.assertIs(type(mappings), dict)
        self.assertEqual(terms, mapper.db_terms)
        self.assertEqual(mappings, mapper.term_mappings)

    def test_v201_plain_dict_pickle_migrates_and_rebuilds_runtime(self):
        template = PronunciationMapper([])
        decomposed_customer = unicodedata.normalize("NFD", "고객")
        decomposed_user = unicodedata.normalize("NFD", "사용자")
        legacy_state = {
            "db_terms": [decomposed_customer, "ｓｅｒｖｅｒ"],
            "threshold": 0.4,
            "eng_to_kor_sounds": dict(template.eng_to_kor_sounds),
            "term_mappings": {decomposed_user: decomposed_customer},
            "pronunciation_rules": list(template.pronunciation_rules),
            # v2.0.1 derived indexes and runtime-like values must not survive.
            "reverse_aliases": {"stale": "value"},
            "aliases_by_target": {"stale": ["value"]},
            "_alias_pairs": [("stale", "value")],
            "_canonical_terms_by_length": ["stale"],
            "db_term_pronunciations": {"stale": "value"},
            "pronunciations_by_target": {"stale": ("value",)},
            "_index_snapshot": "stale",
            "_rank_candidates_cached": "stale",
            "_candidate_cache_size": 1,
            "unicode_normalization": "NFKC",
            "tenant_label": "legacy-subclass-semantic-state",
            "version": "domain-v3",
        }

        legacy = LegacyPlainStateMapper.__new__(LegacyPlainStateMapper)
        legacy.__dict__.update(legacy_state)
        restored = pickle.loads(pickle.dumps(legacy))

        self.assertEqual(restored.unicode_normalization, "NFC")
        self.assertEqual(restored.candidate_cache_info().maxsize, 1024)
        self.assertEqual(restored.db_terms, ["고객", "ｓｅｒｖｅｒ"])
        self.assertEqual(restored.term_mappings, {"사용자": "고객"})
        self.assertEqual(restored.find_closest_term("사용자"), ("고객", 0.0))
        self.assertEqual(restored.reverse_aliases, {"고객": "사용자"})
        self.assertNotEqual(restored._index_snapshot, "stale")
        self.assertEqual(restored.tenant_label, "legacy-subclass-semantic-state")
        self.assertEqual(restored.version, "domain-v3")

        restored.add_custom_mapping("청구", "invoice")
        self.assertEqual(restored.find_closest_term("청구"), ("invoice", 0.0))

    def test_legacy_subclass_extra_state_is_preserved(self):
        template = PronunciationMapper([])
        legacy_state = {
            "db_terms": ["customer"],
            "threshold": 0.5,
            "eng_to_kor_sounds": dict(template.eng_to_kor_sounds),
            "term_mappings": {"고객": "customer"},
            "pronunciation_rules": list(template.pronunciation_rules),
            "refresh_count": 41,
            "custom_label": "keep-me",
        }

        restored = CountingMapper.__new__(CountingMapper)
        restored.__setstate__(legacy_state)

        self.assertEqual(restored.refresh_count, 41)
        self.assertEqual(restored.custom_label, "keep-me")
        restored.db_terms.append("server")
        self.assertEqual(restored.refresh_count, 42)

    def test_unknown_explicit_pickle_versions_remain_rejected(self):
        for version in (None, 0, 2, True, 1.0, "1"):
            with self.subTest(version=version):
                restored = PronunciationMapper.__new__(PronunciationMapper)
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    restored.__setstate__({"_pickle_version": version})

    def test_malformed_unversioned_state_is_rejected(self):
        restored = PronunciationMapper.__new__(PronunciationMapper)

        with self.assertRaisesRegex(ValueError, "legacy.*missing"):
            restored.__setstate__({"db_terms": ["customer"]})


class TestBulkMappings(unittest.TestCase):
    def test_bulk_add_validates_first_and_refreshes_once(self):
        mapper = CountingMapper(["customer"])
        initial_refreshes = mapper.refresh_count

        mapper.add_custom_mappings({"사용자": "user", "관리자": "admin"})

        self.assertEqual(mapper.refresh_count, initial_refreshes + 1)
        self.assertEqual(mapper.find_closest_term("사용자"), ("user", 0.0))
        self.assertEqual(mapper.find_closest_term("관리자"), ("admin", 0.0))

        before_terms = mapper.db_terms
        before_mappings = dict(mapper.term_mappings)
        with self.assertRaises(ValueError):
            mapper.add_custom_mappings({"valid": "term", "invalid": ""})
        self.assertEqual(mapper.db_terms, before_terms)
        self.assertEqual(dict(mapper.term_mappings), before_mappings)

    def test_single_add_delegates_to_one_bulk_refresh(self):
        mapper = CountingMapper(["customer"])
        initial_refreshes = mapper.refresh_count

        mapper.add_custom_mapping("사용자", "user")

        self.assertEqual(mapper.refresh_count, initial_refreshes + 1)

    def test_external_target_does_not_poison_pronunciation(self):
        mapper = PronunciationMapper(
            ["foo", "food"], custom_mappings={"foo": "outside-vocabulary"}
        )

        self.assertEqual(
            mapper._get_normalized_pronunciation("foo"),
            mapper._get_pronunciation("foo"),
        )
        self.assertIsNone(mapper._direct_target("foo"))
        self.assertEqual(mapper.find_closest_term("foo"), ("foo", 0.0))

        mapper.add_custom_mapping(
            "fooz", "another-external-target", add_to_db_terms=False
        )
        self.assertEqual(
            mapper._get_normalized_pronunciation("fooz"),
            mapper._get_pronunciation("fooz"),
        )
        self.assertIsNone(mapper._direct_target("fooz"))


class TestCanonicalSubstringProtection(unittest.TestCase):
    def test_single_letter_term_does_not_hide_transaction_typo(self):
        mapper = PronunciationMapper(["a", "transaction"])

        self.assertEqual(mapper.rank_candidates("tranzaction")[0][0], "transaction")
        self.assertEqual(mapper.map_sentence("tranzaction"), "transaction")

    def test_short_canonical_substring_does_not_hide_typo_candidate(self):
        mapper = PronunciationMapper(["id", "candidate", "a", "customer"])

        self.assertEqual(mapper.find_closest_term("candidte")[0], "candidate")
        self.assertEqual(mapper.map_sentence("candidte"), "candidate")
        self.assertEqual(mapper.find_closest_term("custamer")[0], "customer")
        self.assertEqual(mapper.canonical_ranges("candidte id만"), ((9, 11),))

    def test_ascii_case_and_one_syllable_hangul_do_not_hide_typo_candidate(self):
        cases = (
            (["R", "server"], "seRver", "server"),
            (["Id", "candidate"], "candIdte", "candidate"),
            (["비", "서비스"], "서비쓰", "서비스"),
            (["고", "고객"], "고갱", "고객"),
        )

        for terms, typo, expected in cases:
            with self.subTest(terms=terms, typo=typo):
                mapper = PronunciationMapper(terms)
                self.assertEqual(mapper.rank_candidates(typo)[0][0], expected)
                self.assertEqual(mapper.map_sentence(typo), expected)

    def test_embedded_short_term_is_not_itself_a_fuzzy_candidate(self):
        for terms, query in ((["id"], "idx"), (["a"], "an")):
            with self.subTest(terms=terms, query=query):
                mapper = PronunciationMapper(terms)
                self.assertEqual(mapper.rank_candidates(query), [])
                self.assertEqual(mapper.map_sentence(query), query)

    def test_short_terms_still_protect_exact_particle_and_punctuation_forms(self):
        mapper = PronunciationMapper(["R", "Id", "비", "server", "customer", "C++"])
        text = "R Id 비 R만 Id에서 비만 R, Id/ 비. C++만 account_id"

        self.assertEqual(mapper.map_sentence(text), text)

    def test_two_syllable_hangul_term_keeps_compound_protection(self):
        mapper = PronunciationMapper(["서버", "service"])

        self.assertEqual(mapper.map_sentence("서버실"), "서버실")

    def test_exact_terms_particles_and_identifiers_remain_protected(self):
        mapper = PronunciationMapper(
            [
                "a",
                "id",
                "customer",
                "account",
                "XPN36",
                "C++",
                "schema.table",
            ]
        )
        text = "a id id만 C++만 customer만 account_id accountId XPN36prod schema.table"

        self.assertEqual(mapper.map_sentence(text), text)


class TestPublicValidationAndUnicode(unittest.TestCase):
    def test_map_sentences_validates_then_preserves_order(self):
        mapper = PronunciationMapper(
            ["customer", "server"],
            custom_mappings={"고객": "customer", "서버": "server"},
        )

        self.assertEqual(
            mapper.map_sentences(("고객 조회", "서버 상태")),
            ["customer 조회", "server 상태"],
        )
        with self.assertRaises(TypeError):
            mapper.map_sentences(["고객", 42])

    def test_rank_limit_validation_preserves_zero_as_empty(self):
        mapper = PronunciationMapper(["customer"])
        self.assertEqual(mapper.rank_candidates("customer", limit=0), [])

        for value in (True, -1, 1.0, "1", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    mapper.rank_candidates("customer", limit=value)

    def test_nfc_matches_decomposed_hangul_alias_and_canonical(self):
        decomposed_customer = unicodedata.normalize("NFD", "고객")
        mapper = PronunciationMapper(
            ["customer", decomposed_customer],
            custom_mappings={decomposed_customer: "customer"},
        )

        self.assertEqual(
            mapper.find_closest_term(decomposed_customer), ("customer", 0.0)
        )
        self.assertEqual(mapper.find_closest_term("고객"), ("customer", 0.0))
        self.assertIn("고객", mapper.db_terms)
        self.assertNotIn(decomposed_customer, mapper.db_terms)

    def test_nfc_preserves_emoji_zwj_and_punctuation(self):
        mapper = PronunciationMapper([])
        text = "👩‍💻—API/v2, ✅"
        self.assertEqual(mapper.map_sentence(text), text)

    def test_nfkc_opt_in_normalizes_fullwidth_ascii(self):
        mapper = PronunciationMapper(["customer"], unicode_normalization="NFKC")
        self.assertEqual(
            mapper.find_closest_term("ｃｕｓｔｏｍｅｒ"),
            ("customer", 0.0),
        )

    def test_unicode_normalization_validation(self):
        for value in ("NFD", "nfkc", True, 1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    PronunciationMapper(["customer"], unicode_normalization=value)


if __name__ == "__main__":
    unittest.main()
