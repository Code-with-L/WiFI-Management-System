"""Template context shared by every portal page."""

from django.utils.functional import SimpleLazyObject

from .translations import DEFAULT_LANGUAGE, LANGUAGE_NAMES, LANGUAGES, translate

# Session key holding the visitor's chosen language.
LANG_SESSION_KEY = "portal_lang"


def get_language(request):
    """Return the language for this request: session first, then ?lang=, then default.

    A `?lang=` switch is only honoured on GET so that a stray query string on a
    POST cannot silently change the language mid-transaction.
    """
    chosen = request.session.get(LANG_SESSION_KEY)
    if chosen in LANGUAGES:
        return chosen

    requested = request.GET.get("lang")
    if requested in LANGUAGES:
        request.session[LANG_SESSION_KEY] = requested
        return requested

    return DEFAULT_LANGUAGE


class Translator:
    """Attribute access returns the translated string.

    Templates use `{{ t.some_key }}`, which resolves by attribute lookup, so a
    plain function would render as empty text: Django swallows the resulting
    AttributeError. Returning a string from `__getattr__` keeps the templates
    readable and typo-safe.
    """

    def __init__(self, language):
        self.language = language

    def __getattr__(self, key):
        # Never invent dunder/private attributes: copy, pickle and the template
        # engine all probe for them.
        if key.startswith("_"):
            raise AttributeError(key)
        return translate(key, self.language)


def portal(request):
    """Expose `t` (translator), `lang` and the language switch options."""
    language = get_language(request)

    return {
        "lang": language,
        "t": SimpleLazyObject(lambda: Translator(language)),
        "languages": [{"code": code, "label": LANGUAGE_NAMES[code]} for code in LANGUAGES],
        # The shop's own welcome copy, in the language this visitor picked.
        # Deliberately here rather than in the global branding processor: the
        # project-level LANGUAGE_CODE is the default, not the session choice, so
        # reading it globally would ignore the language switch entirely.
        "welcome_text": SimpleLazyObject(lambda: welcome_copy(language)),
    }


def welcome_copy(language):
    """The business's welcome text for `language`, falling back to the other one.

    Showing English to a Kiswahili visitor beats showing nothing at all when only
    one of the two has been written.
    """
    from core import branding

    field = "welcome_sw" if language.startswith("sw") else "welcome_en"
    other = "welcome_en" if field == "welcome_sw" else "welcome_sw"
    return branding.profile_value(field, "") or branding.profile_value(other, "")