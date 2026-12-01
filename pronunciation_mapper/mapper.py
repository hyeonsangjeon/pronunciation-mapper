"""결정적 발음 후보 생성기와 V1 호환 매퍼."""

import logging
import math
import re
import threading
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from jamo import h2j, j2hcj
from rapidfuzz.distance import Levenshtein

from .config import (
    DEFAULT_THRESHOLD,
    DB_TERM_MAPPINGS,
    ENG_TO_KOR_SOUNDS,
    PRONUNCIATION_RULES,
)
from .utils import convert_korean_numbers_correctly


logger = logging.getLogger(__name__)

KOREAN_PARTICLES = (
    "으로",
    "에서",
    "에게",
    "한테",
    "처럼",
    "같이",
    "보다",
    "께",
    "이",
    "가",
    "을",
    "를",
    "의",
    "에",
    "로",
    "과",
    "와",
    "은",
    "는",
    "도",
    "만",
)
LEXICAL_TOKEN_PATTERN = re.compile(r"[가-힣A-Za-z0-9_]+")


@dataclass(frozen=True, eq=False, slots=True)
class _IndexSnapshot:
    """A single immutable view of every lookup index used by readers."""

    db_terms: tuple[str, ...]
    db_term_set: frozenset[str]
    term_mappings: Mapping[str, str]
    reverse_aliases: Mapping[str, str]
    aliases_by_target: Mapping[str, tuple[str, ...]]
    alias_pairs: tuple[tuple[str, str], ...]
    canonical_terms_by_length: tuple[str, ...]
    db_term_pronunciations: Mapping[str, str]
    pronunciations_by_target: Mapping[str, tuple[str, ...]]


class _RefreshingTermList(list):
    """V1-compatible list whose mutations rebuild the owner's indexes."""

    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def _replace(self, values):
        list.clear(self)
        list.extend(self, values)

    def __setitem__(self, key, value):
        return self._owner._mutate_public_db_terms(
            lambda values: list.__setitem__(values, key, value)
        )

    def __delitem__(self, key):
        return self._owner._mutate_public_db_terms(
            lambda values: list.__delitem__(values, key)
        )

    def __iadd__(self, values):
        self._owner._mutate_public_db_terms(
            lambda current: list.__iadd__(current, values)
        )
        return self

    def __imul__(self, multiplier):
        self._owner._mutate_public_db_terms(
            lambda values: list.__imul__(values, multiplier)
        )
        return self

    def append(self, value):
        return self._owner._mutate_public_db_terms(
            lambda values: list.append(values, value)
        )

    def extend(self, values):
        return self._owner._mutate_public_db_terms(
            lambda current: list.extend(current, values)
        )

    def insert(self, index, value):
        return self._owner._mutate_public_db_terms(
            lambda values: list.insert(values, index, value)
        )

    def pop(self, index=-1):
        return self._owner._mutate_public_db_terms(
            lambda values: list.pop(values, index)
        )

    def remove(self, value):
        return self._owner._mutate_public_db_terms(
            lambda values: list.remove(values, value)
        )

    def clear(self):
        return self._owner._mutate_public_db_terms(list.clear)

    def reverse(self):
        return self._owner._mutate_public_db_terms(list.reverse)

    def sort(self, *, key=None, reverse=False):
        return self._owner._mutate_public_db_terms(
            lambda values: list.sort(values, key=key, reverse=reverse)
        )

    def __reduce__(self):
        # A detached public view should serialize like the legacy plain list.
        return list, (list(self),)


class _RefreshingMappingDict(dict):
    """V1-compatible dict whose mutations rebuild the owner's indexes."""

    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def _replace(self, values):
        dict.clear(self)
        dict.update(self, values)

    def __setitem__(self, key, value):
        return self._owner._mutate_public_term_mappings(
            lambda values: dict.__setitem__(values, key, value)
        )

    def __delitem__(self, key):
        return self._owner._mutate_public_term_mappings(
            lambda values: dict.__delitem__(values, key)
        )

    def __ior__(self, values):
        self._owner._mutate_public_term_mappings(
            lambda current: dict.__ior__(current, values)
        )
        return self

    def clear(self):
        return self._owner._mutate_public_term_mappings(dict.clear)

    def pop(self, key, *default):
        return self._owner._mutate_public_term_mappings(
            lambda values: dict.pop(values, key, *default)
        )

    def popitem(self):
        return self._owner._mutate_public_term_mappings(dict.popitem)

    def setdefault(self, key, default=None):
        return self._owner._mutate_public_term_mappings(
            lambda values: dict.setdefault(values, key, default)
        )

    def update(self, *args, **kwargs):
        return self._owner._mutate_public_term_mappings(
            lambda values: dict.update(values, *args, **kwargs)
        )

    def __reduce__(self):
        # A detached public view should serialize like the legacy plain dict.
        return dict, (dict(self),)


def _is_unit_interval_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return 0.0 <= value <= 1.0


def split_korean_particle(word):
    """단어 끝의 대표적인 한국어 조사를 ``(어간, 조사)``로 분리합니다."""
    for particle in KOREAN_PARTICLES:
        if word.endswith(particle) and len(word) > len(particle):
            return word[: -len(particle)], particle
    return word, ""


class PronunciationMapper:
    """V1 공개 API를 유지하는 로컬 발음 기반 매퍼.

    V2에서는 이 클래스가 네트워크 호출 전에 exact mapping과 top-k 후보를
    만드는 결정적 안전망으로 사용됩니다.
    """

    @property
    def db_terms(self):
        """Mutable V1-compatible vocabulary view backed by atomic snapshots."""
        return self._db_terms_view

    @db_terms.setter
    def db_terms(self, values):
        current = getattr(self, "_db_terms_view", None)
        if values is current:
            # Augmented assignment writes the result of ``__iadd__``/``__imul__``
            # back to the attribute after the wrapper has already refreshed it.
            return
        self._assign_public_db_terms(values)

    @property
    def term_mappings(self):
        """Mutable V1-compatible mapping view backed by atomic snapshots."""
        return self._term_mappings_view

    @term_mappings.setter
    def term_mappings(self, values):
        current = getattr(self, "_term_mappings_view", None)
        if values is current:
            # ``dict.__ior__`` already published the new snapshot.
            return
        self._assign_public_term_mappings(values)

    def __init__(
        self,
        db_terms,
        threshold=None,
        custom_mappings=None,
        candidate_cache_size=1024,
        unicode_normalization="NFC",
    ):
        if isinstance(db_terms, (str, bytes)):
            raise TypeError("db_terms must be an iterable of strings, not a string")
        raw_terms = list(db_terms)
        if any(not isinstance(term, str) or not term for term in raw_terms):
            raise ValueError("db_terms must contain only non-empty strings")
        if not _is_unit_interval_number(
            DEFAULT_THRESHOLD if threshold is None else threshold
        ):
            raise ValueError("threshold must be between 0 and 1")
        if custom_mappings is not None:
            if not isinstance(custom_mappings, Mapping):
                raise TypeError("custom_mappings must be a mapping")
            if any(
                not isinstance(source, str)
                or not source
                or not isinstance(target, str)
                or not target
                for source, target in custom_mappings.items()
            ):
                raise ValueError("custom_mappings must contain non-empty string pairs")
        if (
            isinstance(candidate_cache_size, bool)
            or not isinstance(candidate_cache_size, int)
            or candidate_cache_size < 0
        ):
            raise ValueError("candidate_cache_size must be a non-negative integer")
        if unicode_normalization not in (None, "NFC", "NFKC"):
            raise ValueError("unicode_normalization must be None, 'NFC', or 'NFKC'")

        self.threshold = DEFAULT_THRESHOLD if threshold is None else threshold
        self.unicode_normalization = unicode_normalization
        self.eng_to_kor_sounds = ENG_TO_KOR_SOUNDS.copy()
        self.pronunciation_rules = PRONUNCIATION_RULES["korean"]
        self._initialize_runtime(candidate_cache_size)

        raw_terms = [self._normalize_unicode(term) for term in raw_terms]
        term_mappings = {
            self._normalize_unicode(source): self._normalize_unicode(target)
            for source, target in DB_TERM_MAPPINGS.items()
        }
        if custom_mappings:
            term_mappings.update(
                {
                    self._normalize_unicode(source): self._normalize_unicode(target)
                    for source, target in custom_mappings.items()
                }
            )

        self._refresh_indexes(
            db_terms=tuple(dict.fromkeys(raw_terms)),
            term_mappings=term_mappings,
        )

    def _initialize_runtime(self, candidate_cache_size):
        self._candidate_cache_size = candidate_cache_size
        self._index_write_lock = threading.RLock()
        self._rank_candidates_cached = lru_cache(maxsize=candidate_cache_size)(
            self._rank_candidates_from_snapshot
        )
        self._db_terms_view = _RefreshingTermList(self)
        self._term_mappings_view = _RefreshingMappingDict(self)

    def normalize_unicode(self, value):
        """Apply the configured Unicode policy without removing any symbols."""
        if not isinstance(value, str):
            raise TypeError("value must be a string")
        if self.unicode_normalization is None:
            return value
        return unicodedata.normalize(self.unicode_normalization, value)

    def _normalize_unicode(self, value):
        return self.normalize_unicode(value)

    def _refresh_indexes(self, *, db_terms=None, term_mappings=None):
        """Build all indexes locally and atomically publish one frozen snapshot."""
        with self._index_write_lock:
            current = getattr(self, "_index_snapshot", None)
            if db_terms is None:
                db_terms = current.db_terms
            else:
                db_terms = tuple(db_terms)
            if term_mappings is None:
                term_mappings = dict(current.term_mappings)
            else:
                term_mappings = dict(term_mappings)

            db_term_set = frozenset(db_terms)
            frozen_term_mappings = MappingProxyType(term_mappings)

            reverse_aliases = {}
            for source, target in term_mappings.items():
                if target in db_term_set and source != target:
                    reverse_aliases.setdefault(target, source)

            mutable_aliases = {term: [] for term in db_terms}
            for source, target in term_mappings.items():
                if target in mutable_aliases and source != target:
                    mutable_aliases[target].append(source)

            aliases_by_target = {
                term: tuple(sorted(aliases, key=lambda value: (-len(value), value)))
                for term, aliases in mutable_aliases.items()
            }
            alias_pairs = tuple(
                sorted(
                    (
                        (source, target)
                        for source, target in term_mappings.items()
                        if source and source != target and target in aliases_by_target
                    ),
                    key=lambda item: (-len(item[0]), item[0], item[1]),
                )
            )
            canonical_terms_by_length = tuple(
                sorted(db_terms, key=lambda value: (-len(value), value))
            )
            db_term_pronunciations = {
                term: self._get_normalized_pronunciation_from(
                    term,
                    term_mappings=frozen_term_mappings,
                    db_term_set=db_term_set,
                )
                for term in db_terms
            }
            # 하나의 canonical term에 여러 전사가 있을 수 있습니다. 첫 reverse
            # alias 하나만 대표로 쓰면 사용자 alias의 작은 ASR 오차를 놓치므로,
            # canonical 표기와 모든 alias 발음 중 최소 거리를 사용합니다.
            pronunciations_by_target = {}
            for term in db_terms:
                pronunciations = [self._get_pronunciation(term)]
                pronunciations.extend(
                    self._get_pronunciation(alias) for alias in aliases_by_target[term]
                )
                pronunciations_by_target[term] = tuple(dict.fromkeys(pronunciations))

            snapshot = _IndexSnapshot(
                db_terms=db_terms,
                db_term_set=db_term_set,
                term_mappings=frozen_term_mappings,
                reverse_aliases=MappingProxyType(reverse_aliases),
                aliases_by_target=MappingProxyType(aliases_by_target),
                alias_pairs=alias_pairs,
                canonical_terms_by_length=canonical_terms_by_length,
                db_term_pronunciations=MappingProxyType(db_term_pronunciations),
                pronunciations_by_target=MappingProxyType(pronunciations_by_target),
            )

            # Publish one immutable internal view, then synchronize the stable
            # V1-compatible list/dict wrappers without invoking their callbacks.
            self._index_snapshot = snapshot
            self.db_terms._replace(snapshot.db_terms)
            self.term_mappings._replace(snapshot.term_mappings)
            self.reverse_aliases = snapshot.reverse_aliases
            self.aliases_by_target = snapshot.aliases_by_target
            self._alias_pairs = snapshot.alias_pairs
            self._canonical_terms_by_length = snapshot.canonical_terms_by_length
            self.db_term_pronunciations = snapshot.db_term_pronunciations
            self.pronunciations_by_target = snapshot.pronunciations_by_target
            self.clear_candidate_cache()

    def _mutate_public_db_terms(self, operation):
        """Apply one legacy list mutation and atomically rebuild all indexes."""
        with self._index_write_lock:
            values = list(self._index_snapshot.db_terms)
            result = operation(values)
            if any(not isinstance(term, str) or not term for term in values):
                raise ValueError("db_terms must contain only non-empty strings")
            normalized = tuple(self._normalize_unicode(term) for term in values)
            self._refresh_indexes(db_terms=normalized)
            return result

    def _assign_public_db_terms(self, values):
        """Replace the complete public vocabulary while retaining its wrapper."""
        if isinstance(values, (str, bytes)):
            raise TypeError("db_terms must be an iterable of strings, not a string")
        try:
            replacement = tuple(values)
        except TypeError as error:
            raise TypeError("db_terms must be an iterable of strings") from error
        if any(not isinstance(term, str) or not term for term in replacement):
            raise ValueError("db_terms must contain only non-empty strings")
        normalized = tuple(self._normalize_unicode(term) for term in replacement)
        with self._index_write_lock:
            self._refresh_indexes(db_terms=normalized)

    def _mutate_public_term_mappings(self, operation):
        """Apply one legacy dict mutation and atomically rebuild all indexes."""
        with self._index_write_lock:
            values = dict(self._index_snapshot.term_mappings)
            result = operation(values)
            if any(
                not isinstance(source, str)
                or not source
                or not isinstance(target, str)
                or not target
                for source, target in values.items()
            ):
                raise ValueError("term_mappings must contain non-empty string pairs")
            normalized = {
                self._normalize_unicode(source): self._normalize_unicode(target)
                for source, target in values.items()
            }
            self._refresh_indexes(term_mappings=normalized)
            return result

    def _assign_public_term_mappings(self, values):
        """Replace all public mappings while retaining the compatibility wrapper."""
        if not isinstance(values, Mapping):
            raise TypeError("term_mappings must be a mapping")
        replacement = dict(values)
        if any(
            not isinstance(source, str)
            or not source
            or not isinstance(target, str)
            or not target
            for source, target in replacement.items()
        ):
            raise ValueError("term_mappings must contain non-empty string pairs")
        normalized = {
            self._normalize_unicode(source): self._normalize_unicode(target)
            for source, target in replacement.items()
        }
        with self._index_write_lock:
            self._refresh_indexes(term_mappings=normalized)

    def __getstate__(self):
        """Serialize semantic state while excluding runtime synchronization state."""
        snapshot = self._index_snapshot
        runtime_keys = {
            "_pickle_version",
            "_candidate_cache_size",
            "_index_write_lock",
            "_rank_candidates_cached",
            "_index_snapshot",
            "_db_terms_view",
            "_term_mappings_view",
            "db_terms",
            "term_mappings",
            "reverse_aliases",
            "aliases_by_target",
            "_alias_pairs",
            "_canonical_terms_by_length",
            "db_term_pronunciations",
            "pronunciations_by_target",
            "threshold",
            "unicode_normalization",
            "eng_to_kor_sounds",
            "pronunciation_rules",
        }
        return {
            "_pickle_version": 1,
            "db_terms": list(snapshot.db_terms),
            "term_mappings": dict(snapshot.term_mappings),
            "threshold": self.threshold,
            "unicode_normalization": self.unicode_normalization,
            "candidate_cache_size": self._candidate_cache_size,
            "eng_to_kor_sounds": dict(self.eng_to_kor_sounds),
            "pronunciation_rules": list(self.pronunciation_rules),
            "extra": {
                key: value
                for key, value in self.__dict__.items()
                if key not in runtime_keys
            },
        }

    @staticmethod
    def _migrate_legacy_pickle_state(state):
        """Convert the v2.0.1 plain ``__dict__`` state to the versioned shape."""
        semantic_keys = {
            "db_terms",
            "term_mappings",
            "threshold",
            "eng_to_kor_sounds",
            "pronunciation_rules",
        }
        missing = semantic_keys.difference(state)
        if missing:
            fields = ", ".join(sorted(missing))
            raise ValueError(f"legacy PronunciationMapper state is missing: {fields}")

        derived_or_runtime_keys = {
            *semantic_keys,
            "unicode_normalization",
            "candidate_cache_size",
            "_candidate_cache_size",
            "_index_write_lock",
            "_index_snapshot",
            "_rank_candidates_cached",
            "_db_terms_view",
            "_term_mappings_view",
            "db_term_set",
            "reverse_aliases",
            "aliases_by_target",
            "_alias_pairs",
            "_canonical_terms_by_length",
            "db_term_pronunciations",
            "pronunciations_by_target",
        }
        extra = {
            key: value
            for key, value in state.items()
            if key not in derived_or_runtime_keys
        }
        return {
            "_pickle_version": 1,
            "db_terms": state["db_terms"],
            "term_mappings": state["term_mappings"],
            "threshold": state["threshold"],
            "unicode_normalization": "NFC",
            "candidate_cache_size": 1024,
            "eng_to_kor_sounds": state["eng_to_kor_sounds"],
            "pronunciation_rules": state["pronunciation_rules"],
            "extra": extra,
        }

    def __setstate__(self, state):
        """Recreate locks, cache and immutable indexes after unpickling/copying."""
        if not isinstance(state, dict):
            raise ValueError("PronunciationMapper pickle state must be a dictionary")
        if "_pickle_version" not in state:
            state = self._migrate_legacy_pickle_state(state)
        elif type(state["_pickle_version"]) is not int or state["_pickle_version"] != 1:
            raise ValueError("unsupported PronunciationMapper pickle state")

        threshold = state["threshold"]
        if not _is_unit_interval_number(threshold):
            raise ValueError("threshold must be between 0 and 1")
        unicode_normalization = state["unicode_normalization"]
        if unicode_normalization not in (None, "NFC", "NFKC"):
            raise ValueError("unicode_normalization must be None, 'NFC', or 'NFKC'")
        candidate_cache_size = state["candidate_cache_size"]
        if (
            isinstance(candidate_cache_size, bool)
            or not isinstance(candidate_cache_size, int)
            or candidate_cache_size < 0
        ):
            raise ValueError("candidate_cache_size must be a non-negative integer")

        raw_terms = state["db_terms"]
        if isinstance(raw_terms, (str, bytes)):
            raise TypeError("db_terms must be an iterable of strings, not a string")
        try:
            db_terms = tuple(raw_terms)
        except TypeError as error:
            raise TypeError("db_terms must be an iterable of strings") from error
        if any(not isinstance(term, str) or not term for term in db_terms):
            raise ValueError("db_terms must contain only non-empty strings")

        raw_mappings = state["term_mappings"]
        if not isinstance(raw_mappings, Mapping):
            raise TypeError("term_mappings must be a mapping")
        term_mappings = dict(raw_mappings)
        if any(
            not isinstance(source, str)
            or not source
            or not isinstance(target, str)
            or not target
            for source, target in term_mappings.items()
        ):
            raise ValueError("term_mappings must contain non-empty string pairs")
        if not isinstance(state["eng_to_kor_sounds"], Mapping):
            raise TypeError("eng_to_kor_sounds must be a mapping")
        raw_rules = state["pronunciation_rules"]
        if isinstance(raw_rules, (str, bytes)):
            raise TypeError("pronunciation_rules must be an iterable")
        try:
            pronunciation_rules = list(raw_rules)
        except TypeError as error:
            raise TypeError("pronunciation_rules must be an iterable") from error
        extra = state["extra"]
        if not isinstance(extra, Mapping):
            raise TypeError("pickle extra state must be a mapping")

        self.threshold = threshold
        self.unicode_normalization = unicode_normalization
        db_terms = tuple(self._normalize_unicode(term) for term in db_terms)
        term_mappings = {
            self._normalize_unicode(source): self._normalize_unicode(target)
            for source, target in term_mappings.items()
        }
        self.eng_to_kor_sounds = dict(state["eng_to_kor_sounds"])
        self.pronunciation_rules = pronunciation_rules
        self._initialize_runtime(candidate_cache_size)
        self._refresh_indexes(
            db_terms=db_terms,
            term_mappings=term_mappings,
        )
        self.__dict__.update(extra)

    def _get_normalized_pronunciation_from(
        self,
        word,
        *,
        term_mappings,
        db_term_set,
    ):
        mapped = term_mappings.get(word)
        if mapped in db_term_set:
            return self._get_pronunciation(mapped)
        return self._get_pronunciation(word)

    def _get_normalized_pronunciation(self, word, *, _snapshot=None):
        snapshot = self._index_snapshot if _snapshot is None else _snapshot
        return self._get_normalized_pronunciation_from(
            word,
            term_mappings=snapshot.term_mappings,
            db_term_set=snapshot.db_term_set,
        )

    def _get_pronunciation(self, word):
        if any("가" <= char <= "힣" for char in word):
            return self._get_korean_pronunciation(word)
        return self._convert_eng_to_kor_sound(word.lower())

    def _get_korean_pronunciation(self, word):
        try:
            jamo_sequence = j2hcj(h2j(word))
            for pattern, replacement in self.pronunciation_rules:
                jamo_sequence = re.sub(pattern, replacement, jamo_sequence)
            return jamo_sequence
        except Exception:
            logger.exception("한글 자모 분리에 실패했습니다: %r", word)
            return word

    def _convert_eng_to_kor_sound(self, word):
        return "".join(self.eng_to_kor_sounds.get(char, char) for char in word)

    def _calculate_levenshtein_distance(self, s1, s2):
        return Levenshtein.distance(s1, s2)

    def _normalized_distance(self, s1, s2):
        max_len = max(len(s1), len(s2))
        if max_len == 0:
            return 0.0
        return self._calculate_levenshtein_distance(s1, s2) / max_len

    def _direct_target(self, source, *, _snapshot=None):
        snapshot = self._index_snapshot if _snapshot is None else _snapshot
        target = snapshot.term_mappings.get(source)
        return target if target in snapshot.db_term_set else None

    def replace_known_aliases(self, text, *, _snapshot=None):
        """명시적 alias만 부분 치환하고 나머지 문자는 그대로 보존합니다.

        연속된 두 alias는 검색어가 합쳐지지 않도록 공백으로 구분합니다.
        예: ``신규커스터머정보`` -> ``신규customer정보``,
        ``클라우드서버`` -> ``cloud server``.

        반환값은 ``(치환 문자열 또는 None, canonical term tuple)``입니다.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        snapshot = self._index_snapshot if _snapshot is None else _snapshot

        parts = []
        canonical_terms = []
        position = 0
        previous_was_known_term = False
        changed = False

        while position < len(text):
            matched = next(
                (
                    (alias, target)
                    for alias, target in snapshot.alias_pairs
                    if text.startswith(alias, position)
                ),
                None,
            )
            if matched is None:
                canonical = next(
                    (
                        term
                        for term in snapshot.canonical_terms_by_length
                        if text.startswith(term, position)
                    ),
                    None,
                )
                if canonical is not None:
                    if previous_was_known_term:
                        parts.append(" ")
                    parts.append(canonical)
                    canonical_terms.append(canonical)
                    position += len(canonical)
                    previous_was_known_term = True
                    continue
                parts.append(text[position])
                position += 1
                previous_was_known_term = False
                continue

            alias, target = matched
            if previous_was_known_term:
                parts.append(" ")
            parts.append(target)
            canonical_terms.append(target)
            position += len(alias)
            previous_was_known_term = True
            changed = True

        if not changed:
            return None, ()
        return "".join(parts), tuple(canonical_terms)

    @staticmethod
    def _is_lexical_character(char):
        return bool(char and LEXICAL_TOKEN_PATTERN.fullmatch(char))

    @staticmethod
    def _is_ambiguous_short_term(term):
        """Return whether ``term`` is prone to accidental substring matches."""
        is_short_ascii_word = len(term) <= 2 and term.isascii() and term.isalpha()
        is_single_hangul_syllable = len(term) == 1 and "가" <= term <= "힣"
        return is_short_ascii_word or is_single_hangul_syllable

    def _is_protected_canonical_occurrence(self, text, term, start, end):
        """Return whether a canonical occurrence should block fuzzy rewriting.

        Very short words such as ``a``, ``Id``, or the one-syllable Korean term
        ``비`` are often accidental substrings of a typo. They protect only
        standalone occurrences (including a directly attached Korean particle);
        longer and identifier-like terms keep the historical substring protection.
        """
        if not self._is_ambiguous_short_term(term):
            return True

        before_is_lexical = start > 0 and self._is_lexical_character(text[start - 1])
        after_is_lexical = end < len(text) and self._is_lexical_character(text[end])
        if not before_is_lexical and not after_is_lexical:
            return True

        if before_is_lexical:
            return False
        for particle in KOREAN_PARTICLES:
            particle_end = end + len(particle)
            if not text.startswith(particle, end):
                continue
            if particle_end == len(text) or not self._is_lexical_character(
                text[particle_end]
            ):
                return True
        return False

    def _canonical_occurrences(self, text, snapshot):
        occurrences = []
        for term in snapshot.canonical_terms_by_length:
            position = 0
            while True:
                start = text.find(term, position)
                if start < 0:
                    break
                end = start + len(term)
                if self._is_protected_canonical_occurrence(text, term, start, end):
                    occurrences.append((start, end, term))
                position = end
        return occurrences

    def canonical_ranges(self, text, *, _snapshot=None):
        """이미 canonical인 DB term이 차지하는 비중첩 문자 범위를 반환합니다.

        punctuation을 포함한 식별자(``customer-id``, ``schema.table``)가
        lexical tokenizer에서 여러 조각으로 나뉘더라도 각 조각을 다시 fuzzy
        치환하지 않기 위한 보호 범위입니다.
        """
        snapshot = self._index_snapshot if _snapshot is None else _snapshot
        ranges = [
            (start, end)
            for start, end, _ in self._canonical_occurrences(text, snapshot)
        ]

        merged = []
        for start, end in sorted(ranges):
            if merged and start < merged[-1][1]:
                if end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end)
                continue
            merged.append((start, end))
        return tuple(merged)

    def rank_candidates(self, query_term, limit=5):
        """DB vocabulary 안에서 발음상 가까운 후보를 거리 오름차순으로 반환합니다.

        반환값은 ``[(replacement, distance), ...]``이며 조사가 있으면 replacement에
        보존됩니다. ``distance``는 V1과 동일하게 0이 가장 가깝습니다.
        """
        self._validate_candidate_limit(limit)
        normalized = convert_korean_numbers_correctly(
            self._normalize_unicode(query_term)
        )
        return self._rank_candidates_normalized(normalized, limit=limit)

    @staticmethod
    def _validate_candidate_limit(limit):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")

    def _rank_candidates_normalized(self, normalized, limit=5, *, _snapshot=None):
        """이미 숫자 정규화된 토큰의 발음 후보를 반환합니다."""
        self._validate_candidate_limit(limit)
        if limit == 0:
            return []
        snapshot = self._index_snapshot if _snapshot is None else _snapshot
        ranking = self._rank_candidates_cached(snapshot, normalized, limit)
        if snapshot is not self._index_snapshot:
            # A read that started before an index refresh may complete after the
            # refresh cleared the cache. Do not leave that retired snapshot cached.
            self.clear_candidate_cache()
        return list(ranking)

    def _rank_candidates_from_snapshot(self, snapshot, normalized, limit):
        """Return an immutable cached ranking for one immutable index snapshot."""

        scores = {}

        direct = self._direct_target(normalized, _snapshot=snapshot)
        if direct:
            scores[direct] = 0.0

        if normalized in snapshot.db_term_pronunciations:
            scores[normalized] = 0.0

        # identifier 또는 canonical term을 이미 포함한 토큰은 전체를 발음
        # 후보로 덮어쓰지 않습니다. explicit alias 부분 치환은 별도 계층에서
        # 처리하므로 account_id/XPN36prod 같은 suffix가 사라지지 않습니다.
        contains_canonical_substring = any(
            term != normalized
            for _, _, term in self._canonical_occurrences(normalized, snapshot)
        )
        is_ascii_alphanumeric_identifier = (
            normalized.isascii()
            and any(char.isalpha() for char in normalized)
            and any(char.isdigit() for char in normalized)
        )
        if (
            "_" in normalized
            or contains_canonical_substring
            or is_ascii_alphanumeric_identifier
        ):
            return tuple(
                sorted(scores.items(), key=lambda item: (item[1], item[0]))[:limit]
            )

        whole_pronunciation = self._get_normalized_pronunciation(
            normalized, _snapshot=snapshot
        )
        # A short canonical substring must not block other useful candidates, but
        # it is not itself evidence that the whole token should collapse to that
        # substring (``an`` -> ``a`` or ``idx`` -> ``id``).
        embedded_short_terms = {
            term
            for term in snapshot.canonical_terms_by_length
            if term != normalized
            and self._is_ambiguous_short_term(term)
            and term in normalized
        }
        for term, pronunciations in snapshot.pronunciations_by_target.items():
            if term in embedded_short_terms:
                continue
            distance = min(
                self._normalized_distance(whole_pronunciation, pronunciation)
                for pronunciation in pronunciations
            )
            scores[term] = min(distance, scores.get(term, 1.0))

        # 단어 끝이 조사처럼 보이더라도 전체 토큰 후보를 버리지 않습니다.
        # 조사 분리 후보에는 작은 penalty를 주어 ``엠에쓰아이``가 ``MSI이``로
        # 오염되는 것을 막고, 문맥 resolver에는 두 가능성을 모두 제공합니다.
        base, particle = split_korean_particle(normalized)
        if particle:
            base_direct = self._direct_target(base, _snapshot=snapshot)
            if base_direct:
                scores[base_direct + particle] = 0.0
            if base in snapshot.db_term_pronunciations:
                scores[base + particle] = 0.0

            base_pronunciation = self._get_normalized_pronunciation(
                base, _snapshot=snapshot
            )
            particle_penalty = 0.15
            for term, pronunciations in snapshot.pronunciations_by_target.items():
                if term in embedded_short_terms:
                    continue
                distance = min(
                    self._normalized_distance(base_pronunciation, pronunciation)
                    for pronunciation in pronunciations
                )
                replacement = term + particle
                distance = min(1.0, distance + particle_penalty)
                scores[replacement] = min(distance, scores.get(replacement, 1.0))

        return tuple(
            sorted(scores.items(), key=lambda item: (item[1], item[0]))[:limit]
        )

    def clear_candidate_cache(self):
        """Clear all cached candidate rankings."""
        self._rank_candidates_cached.cache_clear()

    def candidate_cache_info(self):
        """Return ``functools.lru_cache`` hit/miss and size statistics."""
        return self._rank_candidates_cached.cache_info()

    def find_closest_term(self, query_term, threshold=None):
        """쿼리 용어와 가장 가까운 DB 용어를 ``(문자열, 거리)``로 반환합니다."""
        threshold = self.threshold if threshold is None else threshold
        if not _is_unit_interval_number(threshold):
            raise ValueError("threshold must be between 0 and 1")
        normalized = convert_korean_numbers_correctly(
            self._normalize_unicode(query_term)
        )
        return self._find_closest_normalized(normalized, threshold)

    def _find_closest_normalized(self, normalized, threshold):
        """이미 숫자 정규화된 토큰에서 가장 가까운 DB 용어를 찾습니다."""
        snapshot = self._index_snapshot
        return self._find_closest_from_snapshot(normalized, threshold, snapshot)

    def _find_closest_from_snapshot(self, normalized, threshold, snapshot):
        direct = self._direct_target(normalized, _snapshot=snapshot)
        if direct:
            return direct, 0.0
        if normalized in snapshot.db_term_set:
            return normalized, 0.0

        base, particle = split_korean_particle(normalized)
        base_direct = self._direct_target(base, _snapshot=snapshot)
        if base_direct:
            return base_direct + particle, 0.0
        if base in snapshot.db_term_set:
            return base + particle, 0.0

        alias_replacement, _ = self.replace_known_aliases(
            normalized, _snapshot=snapshot
        )
        if alias_replacement is not None:
            return alias_replacement, 0.1

        ranked = self._rank_candidates_normalized(
            normalized, limit=1, _snapshot=snapshot
        )
        if ranked and ranked[0][1] <= threshold:
            return ranked[0]
        return normalized, 1.0

    def map_sentence(self, sentence):
        """공백과 구두점을 보존하며 문장 안의 lexical token을 매핑합니다."""
        normalized = convert_korean_numbers_correctly(self._normalize_unicode(sentence))
        snapshot = self._index_snapshot
        canonical_ranges = self.canonical_ranges(normalized, _snapshot=snapshot)

        def replace(match):
            overlaps_canonical = any(
                match.start() < end and match.end() > start
                for start, end in canonical_ranges
            )
            alias_replacement, _ = self.replace_known_aliases(
                match.group(0), _snapshot=snapshot
            )
            if overlaps_canonical and alias_replacement is None:
                return match.group(0)
            mapped, _ = self._find_closest_from_snapshot(
                match.group(0), self.threshold, snapshot
            )
            return mapped

        return LEXICAL_TOKEN_PATTERN.sub(replace, normalized)

    def map_sentences(self, sentences):
        """Map multiple local sentences after validating the complete batch."""
        if isinstance(sentences, (str, bytes)):
            raise TypeError(
                "sentences must be an iterable of strings, not str or bytes"
            )
        try:
            batch = tuple(sentences)
        except TypeError as error:
            raise TypeError("sentences must be an iterable of strings") from error
        if any(not isinstance(sentence, str) for sentence in batch):
            raise TypeError("sentences must contain only strings")
        return [self.map_sentence(sentence) for sentence in batch]

    def add_custom_mapping(self, source_term, target_term, add_to_db_terms=True):
        """사용자 매핑을 추가하고 후보 인덱스를 즉시 갱신합니다."""
        if not isinstance(source_term, str) or not source_term:
            raise ValueError("source_term must be a non-empty string")
        if not isinstance(target_term, str) or not target_term:
            raise ValueError("target_term must be a non-empty string")
        self.add_custom_mappings(
            {source_term: target_term}, add_to_db_terms=add_to_db_terms
        )

    def add_custom_mappings(self, mappings, add_to_db_terms=True):
        """Atomically validate and add multiple mappings with one index refresh."""
        if not isinstance(mappings, Mapping):
            raise TypeError("mappings must be a mapping")
        if not isinstance(add_to_db_terms, bool):
            raise TypeError("add_to_db_terms must be a boolean")

        items = tuple(mappings.items())
        if any(
            not isinstance(source, str)
            or not source
            or not isinstance(target, str)
            or not target
            for source, target in items
        ):
            raise ValueError("mappings must contain non-empty string pairs")
        if not items:
            return

        items = tuple(
            (self._normalize_unicode(source), self._normalize_unicode(target))
            for source, target in items
        )

        with self._index_write_lock:
            current = self._index_snapshot
            term_mappings = dict(current.term_mappings)
            term_mappings.update(items)
            db_terms = list(current.db_terms)
            if add_to_db_terms:
                known_terms = set(db_terms)
                for _, target in items:
                    if target not in known_terms:
                        db_terms.append(target)
                        known_terms.add(target)
            self._refresh_indexes(db_terms=tuple(db_terms), term_mappings=term_mappings)
