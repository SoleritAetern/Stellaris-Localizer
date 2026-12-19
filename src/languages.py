"""Stellaris language identifiers for project configuration.

The registry describes potential targets; translation processing currently
supports Russian only. UI language settings are independent of this module.
"""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Language:
    id: str
    name: str
    short_label: str
    english_name: str

    @property
    def file_pattern(self):
        return f"*_l_{self.id}.yml"

    @property
    def header(self):
        return f"l_{self.id}:"


SOURCE_LANGUAGE = "english"
DEFAULT_TARGET_LANGUAGE = "russian"

LANGUAGES = MappingProxyType({language.id: language for language in (
    Language("english", "Английский", "EN", "English"),
    Language("russian", "Русский", "RU", "Russian"),
    Language("german", "Немецкий", "DE", "German"),
    Language("french", "Французский", "FR", "French"),
    Language("spanish", "Испанский", "ES", "Spanish"),
    Language("polish", "Польский", "PL", "Polish"),
    Language("braz_por", "Португальский (Бразилия)", "PT", "Brazilian Portuguese"),
    Language("simp_chinese", "Китайский (упрощённый)", "ZH", "Simplified Chinese"),
    Language("japanese", "Японский", "JA", "Japanese"),
    Language("korean", "Корейский", "KO", "Korean"),
)})

TARGET_LANGUAGES = tuple(language for language in LANGUAGES.values() if language.id != SOURCE_LANGUAGE)


def is_valid_language(identifier):
    return isinstance(identifier, str) and identifier in LANGUAGES


def is_valid_target_language(identifier):
    return is_valid_language(identifier) and identifier != SOURCE_LANGUAGE


def get_language(identifier):
    if not is_valid_language(identifier):
        raise ValueError(f"Unknown Stellaris language: {identifier!r}")
    return LANGUAGES[identifier]


def get_target_language(identifier):
    language = get_language(identifier)
    if language.id == SOURCE_LANGUAGE:
        raise ValueError("English is reserved for source localization")
    return language


def get_language_labels(target_language=DEFAULT_TARGET_LANGUAGE):
    return get_language(SOURCE_LANGUAGE).short_label, get_target_language(target_language).short_label
